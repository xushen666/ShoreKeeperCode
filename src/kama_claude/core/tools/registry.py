from __future__ import annotations

from kama_claude.core.tools.base import BaseTool


class ToolRegistry:
    # 创建注册表并保存本轮允许与禁止注册的工具名称
    def __init__(
        self,
        allowed_tools: list[str] | None = None,
        *,
        disallowed_tools: list[str] | None = None,
    ) -> None:
        self._allowed_tools = frozenset(allowed_tools) if allowed_tools is not None else None
        self._disallowed_tools = frozenset(disallowed_tools) if disallowed_tools else frozenset()
        self._tools: dict[str, BaseTool] = {}

    # 注册名单允许且未被禁止的工具，同名工具覆盖已有定义
    def register(self, tool: BaseTool) -> None:
        if tool.name in self._disallowed_tools:
            return
        if self._allowed_tools is None or tool.name in self._allowed_tools:
            self._tools[tool.name] = tool

    # 按名称查找工具，不存在返回 None
    def get(self, name: str) -> BaseTool | None:
        return self._tools.get(name)

    # 返回所有工具的 Anthropic 格式 schema 列表
    def tool_schemas(self) -> list[dict[str, object]]:
        return [
            {
                "name": tool.name,
                "description": tool.description,
                "input_schema": tool.input_schema,
            }
            for tool in self._tools.values()
        ]
