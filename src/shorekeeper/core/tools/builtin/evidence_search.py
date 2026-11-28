from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from shorekeeper.core.evidence import EvidenceRun
from shorekeeper.core.tools.base import BaseTool, ToolResult


class SearchParameters(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    query: str = Field(min_length=1, max_length=1200)


class EvidenceSearchTool(BaseTool):
    params_model = SearchParameters
    input_schema = SearchParameters.model_json_schema()

    # 绑定工具检索类型及所属 Run。
    def __init__(self, run: EvidenceRun, kind: Literal["memory", "knowledge"]) -> None:
        self._run = run
        self._kind = kind
        self.name = "memory_search" if kind == "memory" else "knowledge_search"
        self.description = (
            "Search confirmed memories and themes for evidence."
            if kind == "memory"
            else "Search the user's imported documents for evidence."
        )

    # 校验搜索参数并对当前 Run 提交证据检索。
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        return await self._run.search(self._kind, SearchParameters.model_validate(params).query)
