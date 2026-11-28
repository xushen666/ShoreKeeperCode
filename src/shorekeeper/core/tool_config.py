from __future__ import annotations

from pathlib import Path


class ToolConfigError(ValueError):
    pass


# 读取工具名单（允许或禁止列表），区分省略字段和空列表，并报告无效名单的文件位置
def read_tool_list(
    config: dict[str, object], key: str, path: Path
) -> list[str] | None:
    if key not in config:
        return None
    value = config[key]
    if not isinstance(value, list) or not all(
        isinstance(name, str) and name.strip() for name in value
    ):
        raise ToolConfigError(f"{path}: {key} must be a list of nonempty tool names")
    return value


# 读取允许的工具名单，区分省略字段和空列表，并报告无效名单的文件位置
def read_allowed_tools(config: dict[str, object], path: Path) -> list[str] | None:
    return read_tool_list(config, "allowed_tools", path)


# 读取禁止的工具名单，区分省略字段和空列表，并报告无效名单的文件位置
def read_disallowed_tools(config: dict[str, object], path: Path) -> list[str] | None:
    return read_tool_list(config, "disallowed_tools", path)
