from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from shorekeeper.core.evidence import EvidenceRun
from shorekeeper.core.memory.base import MemoryCategory
from shorekeeper.core.tools.base import BaseTool, ToolResult
from shorekeeper.core.tools.builtin.evidence_search import EvidenceSearchTool


class MemorySearchTool(EvidenceSearchTool):
    # 注册允许查询已审核语义与主题记忆的工具。
    def __init__(self, run: EvidenceRun) -> None:
        super().__init__(run, "memory")


class EpisodeSearchParams(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)
    query: str = Field(min_length=1, max_length=1200)
    limit: int = Field(default=5, ge=1, le=10)


class EpisodeSearchTool(BaseTool):
    params_model = EpisodeSearchParams
    name = "episode_search"
    description = (
        "Search past verified task episodes and troubleshooting lessons across sessions."
    )
    input_schema = EpisodeSearchParams.model_json_schema()

    # 绑定当前运行证据实例以按授权查询历史经历。
    def __init__(self, run: EvidenceRun) -> None:
        self._run = run

    # 查询历史情景记忆并登记为本轮可引用证据。
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        parsed = EpisodeSearchParams.model_validate(params)
        return await self._run.search_episodes(parsed.query, limit=parsed.limit)


class MemoryRememberParams(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)
    text: str = Field(min_length=1, max_length=4096)
    memory_type: Literal["semantic", "episodic", "procedural"] = "semantic"
    category: MemoryCategory = "fact"
    scope: Literal["project", "personal"] | None = None
    durable: bool = True
    reusable: bool = True
    confirmed: bool = True
    is_conflict: bool = False
    reason: str = "用户确认记录"


class MemoryRememberTool(BaseTool):
    params_model = MemoryRememberParams
    name = "memory_remember"
    description = (
        "Propose or save a durable long-term memory after passing the 4-item write gate "
        "(durable, reusable, confirmed, no credentials). Procedural entries are stored as "
        "confirmed memory notes under the procedural category."
    )
    input_schema = MemoryRememberParams.model_json_schema()

    # 绑定当前运行证据实例以执行授权作用域内的记忆写入。
    def __init__(self, run: EvidenceRun) -> None:
        self._run = run

    # 执行写入门禁检查并按分级规则写入或提交待审核建议。
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        parsed = MemoryRememberParams.model_validate(params)
        return await self._run.remember(
            parsed.text,
            memory_type=parsed.memory_type,
            category=parsed.category,
            scope=parsed.scope,
            durable=parsed.durable,
            reusable=parsed.reusable,
            confirmed=parsed.confirmed,
            is_conflict=parsed.is_conflict,
            reason=parsed.reason,
        )
