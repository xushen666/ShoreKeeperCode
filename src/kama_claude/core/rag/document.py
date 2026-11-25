from __future__ import annotations

import os
import subprocess
import sys
from collections import Counter
from collections.abc import Iterator, Sequence
from hashlib import sha256
from io import BytesIO
from pathlib import Path

from pydantic import BaseModel, TypeAdapter

from kama_claude.core.retrieval.base import StoreError

_MAX_FILE_BYTES = 12 * 1024 * 1024
_MAX_TEXT_BYTES = 768 * 1024
_MAX_PAGE_COUNT = 500
_CHUNK_BYTES = 900
_PARSE_TIMEOUT_SECONDS = 25
_FORMATS = {".md", ".markdown", ".txt", ".pdf"}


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
        raise StoreError("支持导入 Markdown、TXT 和文本型 PDF")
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
    try:
        result = subprocess.run(
            [sys.executable, "-m", "kama_claude.core.rag.document", target.suffix.lower()],
            input=data, capture_output=True, timeout=_PARSE_TIMEOUT_SECONDS, check=False,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except subprocess.TimeoutExpired as exc:
        raise StoreError("文档解析超过 25 秒") from exc
    if result.returncode == 2:
        raise StoreError(result.stdout.decode("utf-8"))
    if result.returncode:
        raise StoreError("文档解析进程异常终止")
    return target, sha256(data).hexdigest(), _CHUNKS.validate_json(result.stdout)


# 按 UTF-8 字符边界切分超长行或文本块。
def _pieces(text: str) -> Iterator[str]:
    data = text.encode("utf-8")
    offset = 0
    while offset < len(data):
        part = data[offset:offset + _CHUNK_BYTES].decode("utf-8", errors="ignore")
        yield part
        offset += len(part.encode("utf-8"))


# 优先在完整行之间切分，并保留原始行号。
def _line_groups(lines: Sequence[str], start: int) -> Iterator[tuple[int, int, str]]:
    first, last, body = start, start, ""
    for number, line in enumerate(lines, start=start):
        for piece in _pieces(line):
            if body and len((body + piece).encode("utf-8")) > _CHUNK_BYTES:
                if body.strip():
                    yield first, last, body.strip()
                body = ""
            if not body:
                first = number
            body += piece
            last = number
    if body.strip():
        yield first, last, body.strip()


# 用 CommonMark 的标题定位划分 Markdown 区段。
def _sections(text: str, markdown: bool) -> list[tuple[int, str]]:
    if not markdown:
        return [(0, "")]
    from markdown_it import MarkdownIt

    tokens = MarkdownIt("commonmark").parse(text)
    headings = [
        (token.map[0], tokens[index + 1].content[:120])
        for index, token in enumerate(tokens)
        if token.type == "heading_open" and token.map is not None
    ]
    if headings and headings[0][0] == 0:
        return headings
    return [(0, ""), *headings]


# 生成具有标题和原始行号的文本片段。
def _text_chunks(data: bytes, markdown: bool) -> list[DocumentChunk]:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise StoreError("Markdown 和 TXT 文件必须使用 UTF-8 编码") from exc
    if len(data) > _MAX_TEXT_BYTES:
        raise StoreError("提取的文本超过 768 KiB")
    lines = text.splitlines(keepends=True)
    sections = _sections(text, markdown)
    chunks = []
    counts: Counter[str] = Counter()
    for (start, title), (end, _) in zip(sections, [*sections[1:], (len(lines), "")], strict=True):
        for first, last, body in _line_groups(lines[start:end], start + 1):
            locator = f"第 {first} 行" if first == last else f"第 {first}–{last} 行"
            if title:
                locator = f"{title} · {locator}"
            counts[locator] += 1
            if counts[locator] > 1:
                locator = f"{locator} · 片段 {counts[locator]}"
            chunks.append(DocumentChunk(text=body, locator=locator))
    return chunks


# 从可读取的 PDF 文本层提取片段，并使用从 1 起算的物理页码。
def _pdf_chunks(data: bytes) -> list[DocumentChunk]:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    chunks = []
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
            for number, piece in enumerate(_pieces(text), start=1):
                if piece.strip():
                    locator = f"第 {page} 页" if number == 1 else f"第 {page} 页 · 片段 {number}"
                    chunks.append(DocumentChunk(text=piece, locator=locator))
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
