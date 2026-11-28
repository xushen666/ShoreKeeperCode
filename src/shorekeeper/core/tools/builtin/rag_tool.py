from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from shorekeeper.core.evidence import EvidenceRun
from shorekeeper.core.tools.base import BaseTool, ToolResult


class KnowledgeSearchParams(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    query: str = Field(min_length=1, max_length=1200)
    mode: Literal["basic", "smart"] = "basic"
    limit: int = Field(default=5, ge=1, le=10)


class KnowledgeSearchTool(BaseTool):
    params_model = KnowledgeSearchParams
    name = "knowledge_search"
    description = (
        "Search the user's imported documents. Use mode='basic' for exact terms or "
        "mode='smart' for complex conceptual questions needing query rewrite and reranking."
    )
    input_schema = KnowledgeSearchParams.model_json_schema()

    # 绑定运行期证据管理器。
    def __init__(self, run: EvidenceRun) -> None:
        self._run = run

    # 按模型选择的模式与上限执行文档自主检索。
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        parsed = KnowledgeSearchParams.model_validate(params)
        return await self._run.search(
            "knowledge", parsed.query, mode=parsed.mode, limit=parsed.limit,
        )


class DocumentReadSectionParams(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    document_id: str = Field(min_length=1, max_length=128)
    locator: str = Field(default="", max_length=240)
    window: int = Field(default=1, ge=0, le=3)


class DocumentReadSectionTool(BaseTool):
    params_model = DocumentReadSectionParams
    name = "document_read_section"
    description = (
        "Read neighboring chunks around a previously retrieved document locator "
        "when you need fuller context."
    )
    input_schema = DocumentReadSectionParams.model_json_schema()

    # 绑定运行期证据管理器以读取邻近章节。
    def __init__(self, run: EvidenceRun) -> None:
        self._run = run

    # 读取同文档相邻片段并纳入本轮证据台账。
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        parsed = DocumentReadSectionParams.model_validate(params)
        return await self._run.read_section(
            parsed.document_id, parsed.locator, window=parsed.window,
        )
