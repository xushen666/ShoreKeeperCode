from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from kama_claude.core.session.state import SessionStateStore
from kama_claude.core.session.store import SessionStore
from kama_claude.core.tools.base import BaseTool, ToolResult


class NoteSaveParams(BaseModel):
    model_config = ConfigDict(extra="ignore")
    content: str
    slot: str = "facts"
    key: str | None = None


class NoteSaveTool(BaseTool):
    params_model = NoteSaveParams
    name = "note_save"
    description = (
        "Save a concise fact or decision to this session's structured state and notes. "
        "These notes are visible in future turns of the same session."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "content": {
                "type": "string",
                "description": "The durable fact or decision to remember.",
            },
            "slot": {
                "type": "string",
                "enum": ["goal", "facts", "decisions", "todos", "failed_attempts"],
                "description": "Optional structured slot name (default: facts).",
            },
            "key": {
                "type": "string",
                "description": "Optional key to update in-place instead of appending.",
            },
        },
        "required": ["content"],
    }

    # 绑定当前 session 与 run，同时写入结构化状态和兼容 notes.md。
    def __init__(
        self,
        store: SessionStore,
        session_id: str,
        run_id: str,
        *,
        state_store: SessionStateStore | None = None,
    ) -> None:
        self._store = store
        self._session_id = session_id
        self._run_id = run_id
        self._state_store = state_store

    # 将非空 content 写入结构化会话状态，并兼容追加 notes.md。
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        parsed = NoteSaveParams.model_validate(params)
        content = parsed.content.strip()
        if not content:
            return ToolResult(
                content="empty content",
                is_error=True,
                error_type="schema_error",
            )
        if self._state_store is not None:
            slot = parsed.slot if parsed.slot in (
                "goal", "facts", "decisions", "todos", "failed_attempts"
            ) else "facts"
            self._state_store.upsert(
                self._session_id,
                slot,  # type: ignore[arg-type]
                content,
                key=parsed.key,
            )
        self._store.append_note(self._session_id, content, self._run_id)
        return ToolResult(content="saved")
