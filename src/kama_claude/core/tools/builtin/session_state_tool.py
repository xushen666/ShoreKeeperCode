from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from kama_claude.core.session.state import SessionStateStore, SlotName
from kama_claude.core.tools.base import BaseTool, ToolResult


class SessionStateParams(BaseModel):
    model_config = ConfigDict(extra="ignore")
    action: Literal["upsert", "delete", "list"]
    slot: SlotName = "facts"
    key: str | None = None
    value: str = Field(default="")


class SessionStateTool(BaseTool):
    params_model = SessionStateParams
    name = "session_state"
    description = (
        "Manage structured working state for the current session "
        "(goal, facts, decisions, todos, failed_attempts)."
    )
    input_schema: dict[str, object] = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["upsert", "delete", "list"]},
            "slot": {
                "type": "string",
                "enum": ["goal", "facts", "decisions", "todos", "failed_attempts"],
            },
            "key": {"type": "string", "description": "Short key for non-goal slots."},
            "value": {"type": "string", "description": "Concise state text for upsert."},
        },
        "required": ["action"],
    }

    # 绑定结构化会话状态存储和当前会话 ID。
    def __init__(self, state_store: SessionStateStore, session_id: str) -> None:
        self._state_store = state_store
        self._session_id = session_id

    # 执行结构化会话状态的增删查操作。
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        parsed = SessionStateParams.model_validate(params)
        if parsed.action == "list":
            return ToolResult(content=self._state_store.dump_json(self._session_id))
        if parsed.action == "delete":
            self._state_store.delete(self._session_id, parsed.slot, key=parsed.key)
            return ToolResult(content="deleted")
        if not parsed.value.strip():
            return ToolResult(
                content="empty value for session_state upsert",
                is_error=True,
                error_type="schema_error",
            )
        self._state_store.upsert(
            self._session_id, parsed.slot, parsed.value, key=parsed.key,
        )
        return ToolResult(content="saved")
