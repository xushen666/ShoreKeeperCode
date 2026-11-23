from __future__ import annotations

from pathlib import Path


class ToolConfigError(ValueError):
    pass


# 读取工具名单，区分省略字段和空列表，并报告无效名单的文件位置
def read_allowed_tools(config: dict[str, object], path: Path) -> list[str] | None:
    if "allowed_tools" not in config:
        return None
    value = config["allowed_tools"]
    if not isinstance(value, list) or not all(
        isinstance(name, str) and name.strip() for name in value
    ):
        raise ToolConfigError(f"{path}: allowed_tools must be a list of nonempty tool names")
    return value
