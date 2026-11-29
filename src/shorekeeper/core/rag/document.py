from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Iterator, Sequence
from hashlib import sha256
from io import BytesIO
from pathlib import Path

from pydantic import BaseModel, TypeAdapter

from shorekeeper.core.retrieval.base import StoreError

_MAX_FILE_BYTES = 12 * 1024 * 1024
_MAX_TEXT_BYTES = 768 * 1024
_MAX_PAGE_COUNT = 500
_CHUNK_BYTES = 1400
_OVERLAP_LINES = 2
_PARSE_TIMEOUT_SECONDS = 25
_CODE_FORMATS = {
    ".py", ".ts", ".tsx", ".js", ".go", ".rs", ".java", ".sql", ".json", ".toml", ".yaml", ".yml",
}
_FORMATS = {".md", ".markdown", ".txt", ".pdf", *_CODE_FORMATS}
_SENTENCE_SPLIT = re.compile(r"(?<=[。！？.!?])\s+|\n{2,}")


class DocumentRecord(BaseModel):
    document_id: str
    scope: str
    name: str
    path: str
    content_hash: str
    revision: int
    updated_at: str
    chunk_count: int


class DocumentChunk(BaseModel):
    text: str
    locator: str
    parent_locator: str = ""


_CHUNKS = TypeAdapter(list[DocumentChunk])


# 核对导入文件的真实路径及工作区边界。
def _import_path(scope: str, path: Path, project_root: Path | None) -> Path:
    try:
        root = project_root.resolve(strict=True) if project_root is not None else None
        path = path.expanduser()
        if scope != "personal" and root is None:
            raise StoreError("项目文档需要已登记的项目目录")
        if not path.is_absolute():
            if root is None:
                raise StoreError("请输入个人文档的绝对路径")
            path = root / path
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise StoreError("文档路径不存在或无法访问") from exc
    if os.name == "nt" and resolved.drive.startswith("\\\\"):
        raise StoreError("请选择本地磁盘上的文件")
    if root is not None and not resolved.is_relative_to(root):
        raise StoreError("文档的实际路径超出项目目录")
    if not resolved.is_file():
        raise StoreError("请选择普通文档文件")
    if resolved.suffix.lower() not in _FORMATS:
        raise StoreError("支持导入 Markdown、TXT、文本型 PDF 及常见代码配置文件")
    return resolved


# 在时限内解析文件快照，返回实际路径、文件指纹和正文片段。
def read_document(
    scope: str, path: Path, project_root: Path | None = None,
) -> tuple[Path, str, list[DocumentChunk]]:
    target = _import_path(scope, path, project_root)
    try:
        with target.open("rb") as stream:
            data = stream.read(_MAX_FILE_BYTES + 1)
    except OSError as exc:
        raise StoreError("无法读取文档") from exc
    if not data or len(data) > _MAX_FILE_BYTES:
        raise StoreError("文档大小必须在 1 字节至 12 MiB 之间")
    creationflags = 0
    if sys.platform == "win32":
        creationflags = subprocess.CREATE_NO_WINDOW
    try:
        result = subprocess.run(
            [sys.executable, "-m", "shorekeeper.core.rag.document", target.suffix.lower()],
            input=data, capture_output=True, timeout=_PARSE_TIMEOUT_SECONDS, check=False,
            creationflags=creationflags,
        )
    except subprocess.TimeoutExpired as exc:
        raise StoreError("文档解析超过 25 秒") from exc
    if result.returncode == 2:
        raise StoreError(result.stdout.decode("utf-8"))
    if result.returncode:
        raise StoreError("文档解析进程异常终止")
    return target, sha256(data).hexdigest(), _CHUNKS.validate_json(result.stdout)


# 按 UTF-8 字符边界切分超长单行文本。
def _pieces(text: str, max_bytes: int = _CHUNK_BYTES) -> Iterator[str]:
    data = text.encode("utf-8")
    offset = 0
    while offset < len(data):
        part = data[offset:offset + max_bytes].decode("utf-8", errors="ignore")
        yield part
        offset += len(part.encode("utf-8"))


# 保护代码块与表格完整，按完整行切分并保留尾部重叠行与原始行号。
def _line_groups(
    lines: Sequence[str], start: int, *, overlap_lines: int = _OVERLAP_LINES,
) -> Iterator[tuple[int, int, str]]:
    if not lines:
        return
    blocks: list[tuple[int, int, str]] = []
    idx = 0
    total = len(lines)
    while idx < total:
        line = lines[idx]
        stripped = line.lstrip()
        # 保护 fenced code block 不被拆散（不超过 2 倍块大小时保持完整）
        if stripped.startswith("```") or stripped.startswith("~~~"):
            fence = stripped[:3]
            end_idx = idx + 1
            while end_idx < total and not lines[end_idx].lstrip().startswith(fence):
                end_idx += 1
            if end_idx < total:
                end_idx += 1
            block_text = "".join(lines[idx:end_idx])
            if len(block_text.encode("utf-8")) <= _CHUNK_BYTES * 2:
                blocks.append((start + idx, start + end_idx - 1, block_text))
                idx = end_idx
                continue
        # 保护 Markdown 表格连续行（不超过 2 倍块大小时保持完整）
        if stripped.startswith("|"):
            end_idx = idx + 1
            while end_idx < total and lines[end_idx].lstrip().startswith("|"):
                end_idx += 1
            block_text = "".join(lines[idx:end_idx])
            if len(block_text.encode("utf-8")) <= _CHUNK_BYTES * 2:
                blocks.append((start + idx, start + end_idx - 1, block_text))
                idx = end_idx
                continue
        for piece in _pieces(line):
            blocks.append((start + idx, start + idx, piece))
        idx += 1

    group: list[tuple[int, int, str]] = []
    group_bytes = 0
    for block in blocks:
        b_bytes = len(block[2].encode("utf-8"))
        if group and group_bytes + b_bytes > _CHUNK_BYTES:
            body = "".join(item[2] for item in group).strip()
            if body:
                yield group[0][0], group[-1][1], body
            overlap: list[tuple[int, int, str]] = []
            overlap_bytes = 0
            if overlap_lines > 0:
                max_overlap = _CHUNK_BYTES // 3
                for item in reversed(group[-overlap_lines:]):
                    item_bytes = len(item[2].encode("utf-8"))
                    if overlap and overlap_bytes + item_bytes > max_overlap:
                        break
                    if item_bytes > max_overlap:
                        break
                    overlap.append(item)
                    overlap_bytes += item_bytes
                overlap.reverse()
            group = overlap
            group_bytes = overlap_bytes
        group.append(block)
        group_bytes += b_bytes
    if group:
        body = "".join(item[2] for item in group).strip()
        if body:
            yield group[0][0], group[-1][1], body


# 用 CommonMark 标题提取层级面包屑路径与起始行号。
def _sections(text: str, markdown: bool) -> list[tuple[int, str, str]]:
    if not markdown:
        return [(0, "", "")]
    from markdown_it import MarkdownIt

    tokens = MarkdownIt("commonmark").parse(text)
    stack: list[tuple[int, str]] = []
    headings: list[tuple[int, str, str]] = []
    for index, token in enumerate(tokens):
        if token.type == "heading_open" and token.map is not None:
            level = int(token.tag[1:]) if len(token.tag) > 1 and token.tag[1:].isdigit() else 1
            title = tokens[index + 1].content.strip()[:80]
            while stack and stack[-1][0] >= level:
                stack.pop()
            parent = " > ".join(item[1] for item in stack)
            stack.append((level, title))
            breadcrumb = " > ".join(item[1] for item in stack)
            headings.append((token.map[0], breadcrumb, parent))
    if headings and headings[0][0] == 0:
        return headings
    return [(0, "", ""), *headings]


# 生成带标题面包屑、父定位和行号的文本片段。
def _text_chunks(data: bytes, markdown: bool) -> list[DocumentChunk]:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise StoreError("Markdown 和 TXT 文件必须使用 UTF-8 编码") from exc
    if len(data) > _MAX_TEXT_BYTES:
        raise StoreError("提取的文本超过 768 KiB")
    lines = text.splitlines(keepends=True)
    sections = _sections(text, markdown)
    chunks: list[DocumentChunk] = []
    counts: Counter[str] = Counter()
    boundaries = [(s[0], s[1], s[2]) for s in sections]
    ends = [s[0] for s in sections[1:]] + [len(lines)]
    for (start, title, parent), end in zip(boundaries, ends, strict=True):
        overlap = _OVERLAP_LINES if end - start > 4 else 0
        for first, last, body in _line_groups(lines[start:end], start + 1, overlap_lines=overlap):
            locator = f"第 {first} 行" if first == last else f"第 {first}–{last} 行"
            if title:
                locator = f"{title} · {locator}"
            counts[locator] += 1
            if counts[locator] > 1:
                locator = f"{locator} · 片段 {counts[locator]}"
            chunks.append(DocumentChunk(text=body, locator=locator, parent_locator=parent))
    return chunks


# 对 Python 文件按 AST 类/函数切分，其余代码文件按行段重叠切分。
def _code_chunks(data: bytes, extension: str) -> list[DocumentChunk]:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise StoreError("代码文件必须使用 UTF-8 编码") from exc
    if len(data) > _MAX_TEXT_BYTES:
        raise StoreError("提取的文本超过 768 KiB")
    lines = text.splitlines(keepends=True)
    counts: Counter[str] = Counter()

    def _dedup_locator(base: str) -> str:
        counts[base] += 1
        return base if counts[base] == 1 else f"{base} · 片段 {counts[base]}"

    if extension != ".py":
        return [
            DocumentChunk(
                text=body,
                locator=_dedup_locator(
                    f"第 {first} 行" if first == last else f"第 {first}–{last} 行"
                ),
            )
            for first, last, body in _line_groups(lines, 1)
        ]
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return _text_chunks(data, False)
    spans: list[tuple[int, int, str]] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            end_lineno = getattr(node, "end_lineno", node.lineno) or node.lineno
            spans.append((node.lineno - 1, end_lineno, node.name))
    if not spans:
        return _text_chunks(data, False)
    chunks: list[DocumentChunk] = []
    cursor = 0
    for start, end, symbol in spans:
        if start > cursor:
            for first, last, body in _line_groups(lines[cursor:start], cursor + 1):
                loc = _dedup_locator(
                    f"第 {first} 行" if first == last else f"第 {first}–{last} 行"
                )
                chunks.append(DocumentChunk(text=body, locator=loc))
        for first, last, body in _line_groups(lines[start:end], start + 1):
            base_loc = (
                f"{symbol} · 第 {first} 行"
                if first == last else f"{symbol} · 第 {first}–{last} 行"
            )
            chunks.append(
                DocumentChunk(text=body, locator=_dedup_locator(base_loc), parent_locator=symbol)
            )
        cursor = end
    if cursor < len(lines):
        for first, last, body in _line_groups(lines[cursor:], cursor + 1):
            loc = _dedup_locator(f"第 {first} 行" if first == last else f"第 {first}–{last} 行")
            chunks.append(DocumentChunk(text=body, locator=loc))
    return chunks


# 从可读取的 PDF 文本层按句子边界切分提取片段，并使用从 1 起算的物理页码。
def _pdf_chunks(data: bytes) -> list[DocumentChunk]:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    chunks: list[DocumentChunk] = []
    total = 0
    try:
        reader = PdfReader(BytesIO(data), strict=True)
        if reader.is_encrypted:
            raise StoreError("无法导入加密 PDF")
        if len(reader.pages) > _MAX_PAGE_COUNT:
            raise StoreError("PDF 页数超过 500 页")
        for page, item in enumerate(reader.pages, start=1):
            text = item.extract_text().strip()
            total += len(text.encode("utf-8"))
            if total > _MAX_TEXT_BYTES:
                raise StoreError("提取的文本超过 768 KiB")
            if not text:
                continue
            segments = [seg.strip() for seg in _SENTENCE_SPLIT.split(text) if seg.strip()]
            grouped: list[str] = []
            current: list[str] = []
            cur_bytes = 0
            for seg in segments:
                for piece in _pieces(seg):
                    p_bytes = len(piece.encode("utf-8"))
                    if current and cur_bytes + p_bytes > _CHUNK_BYTES:
                        grouped.append(" ".join(current))
                        current = current[-1:]
                        cur_bytes = sum(len(x.encode("utf-8")) for x in current)
                    current.append(piece)
                    cur_bytes += p_bytes
            if current:
                grouped.append(" ".join(current))
            for number, piece in enumerate(grouped, start=1):
                if piece.strip():
                    locator = f"第 {page} 页" if number == 1 else f"第 {page} 页 · 片段 {number}"
                    chunks.append(
                        DocumentChunk(text=piece, locator=locator, parent_locator=f"第 {page} 页")
                    )
    except PdfReadError as exc:
        raise StoreError("PDF 已损坏或文本层无法解析") from exc
    if not chunks:
        raise StoreError("PDF 没有可读文本层，扫描件需要先做 OCR")
    return chunks


# 只处理给定的内存文件快照，将结构化片段送回父进程。
def _main(extension: str) -> int:
    data = sys.stdin.buffer.read(_MAX_FILE_BYTES + 1)
    try:
        if extension not in _FORMATS or not 0 < len(data) <= _MAX_FILE_BYTES:
            raise StoreError("文件类型或大小不受支持")
        if extension == ".pdf":
            chunks = _pdf_chunks(data)
        elif extension in _CODE_FORMATS:
            chunks = _code_chunks(data, extension)
        else:
            chunks = _text_chunks(data, extension != ".txt")
        if not chunks:
            raise StoreError("文档不含可导入文本")
    except StoreError as exc:
        sys.stdout.buffer.write(str(exc).encode("utf-8"))
        return 2
    sys.stdout.buffer.write(_CHUNKS.dump_json(chunks))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1]))
