from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, ClassVar

from pydantic import BaseModel


@dataclass
class ToolResult:
    content: str
    is_error: bool = False
    # "runtime_error" | "timeout" | "schema_error" | "permission_denied" | "not_found" |
    # "invalid_sql" | "deterministic_error" | "loop_detected" | "circuit_open"
    error_type: str | None = None
    status: str = "ok"  # "ok" | "empty" | "all_duplicates" | "budget_exhausted" | "error"
    evidence: list[dict[str, Any]] = field(default_factory=list)


class BaseTool(ABC):
    name: str
    description: str
    input_schema: dict[str, object]
    params_model: ClassVar[type[BaseModel] | None] = None

    # 执行工具调用，返回结果或错误
    @abstractmethod
    async def invoke(self, params: dict[str, object]) -> ToolResult: ...
