from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from shorekeeper.core.session.model import Session

logger = logging.getLogger(__name__)

MessageContent = str | list[dict[str, Any]]


# 返回当前 UTC 时间的 ISO 8601 字符串
def _now() -> str:
    return datetime.now(UTC).isoformat()


class SessionStore:
    # 初始化 session 文件存储根目录并记录工具结果截断配置
    def __init__(
        self,
        root: Path,
        *,
        tool_result_limit: int | None = None,
        tool_result_keep: int | None = None,
    ) -> None:
        self._root = root.expanduser()
        self._root.mkdir(parents=True, exist_ok=True)
        self._tool_result_limit = tool_result_limit
        self._tool_result_keep = tool_result_keep

    # 返回指定 session 的目录路径
    def session_dir(self, sid: str) -> Path:
        return self._root / sid

    # 返回指定 session 下的 runs 目录路径
    def runs_dir(self, sid: str) -> Path:
        return self.session_dir(sid) / "runs"

    # 枚举带有会话元数据的目录
    def session_ids(self) -> list[str]:
        return [
            path.name for path in self._root.iterdir()
            if path.is_dir() and not path.is_symlink() and (path / "meta.json").is_file()
        ]

    # 原子替换 meta.json，保留写入中断前的版本
    def write_meta(self, session: Session) -> None:
        path = self.session_dir(session.id)
        path.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=path) as pending:
            staged = Path(pending) / "meta.json"
            staged.write_text(
                json.dumps(session.to_dict(), ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            staged.replace(path / "meta.json")

    # 从 meta.json 读取 session meta
    def read_meta(self, sid: str) -> Session:
        data = json.loads((self.session_dir(sid) / "meta.json").read_text(encoding="utf-8"))
        if (
            not isinstance(data, dict)
            or data.get("id") != sid
            or data.get("mode") not in ("chat", "one_shot")
            or data.get("status") not in ("active", "waiting_for_input", "closed")
            or not isinstance(data.get("run_ids", []), list)
        ):
            raise ValueError(f"会话 {sid} 的元数据格式无效")
        return Session.from_dict(data)

    # 追加一条 Anthropic API 消息到 thread.jsonl
    def append_message(
        self,
        sid: str,
        role: str,
        content: MessageContent,
        run_id: str | None = None,
    ) -> None:
        row: dict[str, Any] = {"ts": _now(), "role": role, "content": content}
        if run_id is not None:
            row["run_id"] = run_id
        path = self.session_dir(sid)
        path.mkdir(parents=True, exist_ok=True)
        with (path / "thread.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    # 批量追加一次 run 新产生的消息到 thread.jsonl
    def append_messages(
        self,
        sid: str,
        messages: list[dict[str, Any]],
        run_id: str,
    ) -> None:
        for msg in messages:
            self.append_message(
                sid,
                role=str(msg["role"]),
                content=msg["content"],
                run_id=run_id,
            )

    # 按保存顺序读取全部消息，并报告无法读取的记录
    def read_history(self, sid: str, *, require_file: bool = False) -> list[dict[str, Any]]:
        path = self.session_dir(sid) / "thread.jsonl"
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            if require_file:
                raise
            return []

        return [
            {"role": row["role"], "content": row["content"]}
            for row in self._parse_history(sid, text)
        ]

    # 读取线程文件末尾有限范围内的完整消息，保留 Run 归属。
    def read_transcript_history(self, sid: str, *, max_bytes: int) -> list[dict[str, Any]]:
        path = self.session_dir(sid) / "thread.jsonl"
        try:
            with path.open("rb") as thread:
                position = max(0, thread.seek(0, 2) - max_bytes)
                if position > 0:
                    thread.seek(position - 1)
                else:
                    thread.seek(0)
                data = thread.read(max_bytes + bool(position))
        except FileNotFoundError:
            return []

        if position > 0:
            data = data.partition(b"\n")[2]
        if not data.endswith(b"\n"):
            data = data.rpartition(b"\n")[0]
        return self._parse_history(sid, data.decode("utf-8"))

    # 解析并校验 JSONL 的消息字段，保留记录附带的元数据。
    def _parse_history(self, sid: str, text: str) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        for line_no, line in enumerate(text.split("\n"), start=1):
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"会话 {sid} 的 thread.jsonl 第 {line_no} 行格式无效") from exc
            if not isinstance(row, dict) or row.get("role") not in ("user", "assistant"):
                raise ValueError(f"会话 {sid} 的 thread.jsonl 第 {line_no} 行角色无效")
            content = row.get("content")
            if not isinstance(content, str) and (
                not isinstance(content, list)
                or any(
                    not isinstance(block, dict)
                    or not isinstance(block.get("type"), str)
                    or (block["type"] == "text" and not isinstance(block.get("text"), str))
                    for block in content
                )
            ):
                raise ValueError(f"会话 {sid} 的 thread.jsonl 第 {line_no} 行消息内容无效")
            messages.append(row)
        return messages

    # 读取 thread 并结合非破坏性压缩检查点清理孤儿与超长工具记录
    def read_messages(self, sid: str) -> list[dict[str, Any]]:
        from shorekeeper.core.compact.budget import truncate_tool_results

        raw = self.read_history(sid)
        checkpoint = self._read_checkpoint(sid)
        if checkpoint is not None:
            offset, summary_msgs = checkpoint
            if 0 <= offset <= len(raw):
                raw = [*summary_msgs, *raw[offset:]]
        messages = self._trim_orphan_tool_use(raw)
        kwargs: dict[str, int] = {}
        if self._tool_result_limit is not None:
            kwargs["limit"] = self._tool_result_limit
        if self._tool_result_keep is not None:
            kwargs["keep"] = self._tool_result_keep
        return truncate_tool_results(messages, **kwargs)

    # 读取非破坏性压缩检查点（消息偏移量和摘要消息对）
    def _read_checkpoint(self, sid: str) -> tuple[int, list[dict[str, Any]]] | None:
        path = self.session_dir(sid) / "compaction_checkpoint.json"
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            offset = int(data["source_message_count"])
            msgs = data["messages"]
            if not isinstance(msgs, list):
                return None
            return offset, msgs
        except (OSError, ValueError, KeyError, TypeError):
            return None

    # 写入非破坏性压缩检查点，保留原始 thread.jsonl 供情景回溯
    def write_compaction_checkpoint(
        self, sid: str, messages: list[dict[str, Any]], source_message_count: int,
    ) -> None:
        directory = self.session_dir(sid)
        directory.mkdir(parents=True, exist_ok=True)
        payload = {
            "ts": _now(),
            "source_message_count": source_message_count,
            "messages": messages,
        }
        with TemporaryDirectory(dir=directory) as pending:
            staged = Path(pending) / "compaction_checkpoint.json"
            staged.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            staged.replace(directory / "compaction_checkpoint.json")

    # 移除未配对的 tool_use 与孤儿 tool_result，并规范化相邻同角色消息
    def _trim_orphan_tool_use(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        seen_uses: set[str] = set()
        paired_uses: set[str] = set()
        orphan_results: set[str] = set()
        for msg in messages:
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            role = msg.get("role")
            if role == "assistant":
                for block in content:
                    if block.get("type") == "tool_use":
                        seen_uses.add(str(block.get("id", "")))
            elif role == "user":
                for block in content:
                    if block.get("type") == "tool_result":
                        tid = str(block.get("tool_use_id", ""))
                        if tid in seen_uses:
                            paired_uses.add(tid)
                        else:
                            orphan_results.add(tid)

        orphan_uses = seen_uses - paired_uses
        if not orphan_uses and not orphan_results:
            return messages

        logger.warning("trim orphan tool_use/tool_result blocks from thread")
        cleaned: list[dict[str, Any]] = []
        for msg in messages:
            role = msg.get("role", "user")
            content = msg["content"]
            if role == "assistant" and isinstance(content, list) and orphan_uses:
                content = [
                    block for block in content
                    if (
                        block.get("type") != "tool_use"
                        or str(block.get("id", "")) not in orphan_uses
                    )
                ]
                if not content:
                    continue
            elif role == "user" and isinstance(content, list) and orphan_results:
                content = [
                    block for block in content
                    if (
                        block.get("type") != "tool_result"
                        or str(block.get("tool_use_id", "")) not in orphan_results
                    )
                ]
                if not content:
                    continue
            if cleaned and cleaned[-1]["role"] == role:
                prev = cleaned[-1]["content"]
                if isinstance(prev, str) and isinstance(content, str):
                    merged = f"{prev}\n\n{content}" if prev and content else (prev or content)
                    cleaned[-1]["content"] = merged
                else:
                    prev_blocks = (
                        [{"type": "text", "text": prev}] if isinstance(prev, str) else list(prev)
                    )
                    cur_blocks = (
                        [{"type": "text", "text": content}]
                        if isinstance(content, str) else list(content)
                    )
                    cleaned[-1]["content"] = [*prev_blocks, *cur_blocks]
                continue
            cleaned.append({"role": role, "content": content})
        return cleaned

    # 将压缩后的消息对覆盖写入 thread.jsonl，原文件备份为 thread_<ts>.jsonl.bak
    def write_compacted(self, sid: str, messages: list[dict[str, Any]]) -> None:
        path = self.session_dir(sid) / "thread.jsonl"
        ts_str = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
        bak = self.session_dir(sid) / f"thread_{ts_str}.jsonl.bak"
        if path.exists():
            path.rename(bak)
        with path.open("w", encoding="utf-8") as f:
            for msg in messages:
                row: dict[str, Any] = {"ts": _now(), "role": msg["role"], "content": msg["content"]}
                f.write(json.dumps(row, ensure_ascii=False) + "\n")

    # 读取 notes.md 全文，文件不存在时返回空字符串
    def read_notes(self, sid: str) -> str:
        path = self.session_dir(sid) / "notes.md"
        if not path.exists():
            return ""
        return path.read_text(encoding="utf-8")

    # 将一条主动笔记追加到 notes.md
    def append_note(self, sid: str, content: str, run_id: str) -> None:
        path = self.session_dir(sid)
        path.mkdir(parents=True, exist_ok=True)
        with (path / "notes.md").open("a", encoding="utf-8") as f:
            f.write(f"## Note ({_now()}, {run_id})\n{content}\n\n")
