from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

log = logging.getLogger(__name__)
SlotName = Literal["goal", "facts", "decisions", "todos", "failed_attempts"]
_MAX_ITEMS_PER_SLOT = 10
_MAX_STATE_BYTES = 8 * 1024


class SessionState(BaseModel):
    goal: str = ""
    facts: dict[str, str] = Field(default_factory=dict)
    decisions: dict[str, str] = Field(default_factory=dict)
    todos: dict[str, str] = Field(default_factory=dict)
    failed_attempts: dict[str, str] = Field(default_factory=dict)
    updated_at: str = ""


class SessionStateStore:
    # 在每个会话目录下管理结构化任务状态 state.json，控制条数与字节上限。
    def __init__(self, sessions_root: Path) -> None:
        self._root = sessions_root.expanduser()

    # 返回指定会话的状态文件路径。
    def _state_path(self, session_id: str) -> Path:
        return self._root / session_id / "state.json"

    # 读取当前会话结构化状态，不存在或损坏时安全回退为空状态。
    def read(self, session_id: str) -> SessionState:
        path = self._state_path(session_id)
        if not path.is_file():
            return SessionState()
        try:
            return SessionState.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, ValidationError, ValueError) as exc:
            log.warning("损坏的 state.json，回退空状态 session=%s error=%s", session_id, exc)
            return SessionState()

    # 原子持久化会话状态并检查字节上限。
    def _write(self, session_id: str, state: SessionState) -> SessionState:
        state.updated_at = datetime.now(UTC).isoformat()
        payload = state.model_dump_json(indent=2) + "\n"
        if len(payload.encode("utf-8")) > _MAX_STATE_BYTES:
            raise ValueError("会话状态超过 8 KiB 上限，请清理旧条目后再写入")
        directory = self._root / session_id
        directory.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=directory) as pending:
            staged = Path(pending) / "state.json"
            staged.write_text(payload, encoding="utf-8")
            staged.replace(directory / "state.json")
        return state

    # 新增或更新指定槽位中的键或当前目标。
    def upsert(
        self, session_id: str, slot: SlotName, value: str, *, key: str | None = None,
    ) -> SessionState:
        clean_val = value.strip()
        if not clean_val:
            raise ValueError("状态内容不能为空")
        state = self.read(session_id)
        if slot == "goal":
            state.goal = clean_val[:500]
            return self._write(session_id, state)
        bucket: dict[str, str] = getattr(state, slot)
        item_key = (key or "").strip()
        if not item_key:
            used_nums = [
                int(k[5:]) for k in bucket if k.startswith("item_") and k[5:].isdigit()
            ]
            item_key = f"item_{(max(used_nums) + 1) if used_nums else 1}"
        if item_key not in bucket and len(bucket) >= _MAX_ITEMS_PER_SLOT:
            oldest = next(iter(bucket))
            del bucket[oldest]
        bucket[item_key] = clean_val[:600]
        return self._write(session_id, state)

    # 删除指定槽位中的某个键值或清空目标。
    def delete(self, session_id: str, slot: SlotName, *, key: str | None = None) -> SessionState:
        state = self.read(session_id)
        if slot == "goal":
            state.goal = ""
            return self._write(session_id, state)
        bucket: dict[str, str] = getattr(state, slot)
        if key and key in bucket:
            del bucket[key]
        return self._write(session_id, state)

    # 渲染供系统提示词使用的紧凑结构化文本视图。
    def render_prompt(self, session_id: str) -> str:
        state = self.read(session_id)
        parts: list[str] = []
        if state.goal:
            parts.append(f"Goal: {state.goal}")
        for label, slot_name in (
            ("Decisions", "decisions"),
            ("VerifiedFacts", "facts"),
            ("Todos", "todos"),
            ("FailedAttempts", "failed_attempts"),
        ):
            items: dict[str, str] = getattr(state, slot_name)
            if items:
                lines = [f"  - [{k}] {v}" for k, v in items.items()]
                parts.append(f"{label}:\n" + "\n".join(lines))
        return "\n".join(parts)

    # 导出当前状态的只读 JSON 文本。
    def dump_json(self, session_id: str) -> str:
        return json.dumps(self.read(session_id).model_dump(mode="json"), ensure_ascii=False)
