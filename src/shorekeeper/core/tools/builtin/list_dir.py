from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from shorekeeper.core.tools.base import BaseTool, ToolResult
from shorekeeper.core.workspace_paths import resolve_workspace_path

_MAX_DEPTH = 4
_MAX_ENTRIES = 200


class ListDirParams(BaseModel):
    model_config = ConfigDict(extra="ignore")
    path: str = "."
    max_depth: int = Field(default=2, ge=1, le=_MAX_DEPTH)


class ListDirTool(BaseTool):
    params_model = ListDirParams
    name = "list_dir"
    description = (
        "List the contents of a directory as a tree. "
        "Path must be relative to the current working directory. "
        "Hidden entries (starting with .) are included. "
        f"Maximum depth is {_MAX_DEPTH}, maximum total entries is {_MAX_ENTRIES}."
    )
    input_schema: dict[str, object] = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Relative path to the directory (default '.').",
            },
            "max_depth": {
                "type": "integer",
                "description": f"How many levels deep to recurse (default 2, max {_MAX_DEPTH}).",
            },
        },
        "required": [],
    }

    # 保存本次运行的项目目录
    def __init__(self, workspace_root: Path | None = None) -> None:
        self._workspace_root = workspace_root

    # 在深度和条数上限内列出项目目录
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        p = ListDirParams.model_validate(params)
        path_str = p.path
        max_depth = p.max_depth

        workspace = self._workspace_root
        root = resolve_workspace_path(Path(path_str), workspace)
        if workspace is not None:
            workspace = workspace.resolve(strict=True)
        if not root.exists():
            raise FileNotFoundError(f"no such directory: {path_str}")
        if not root.is_dir():
            raise NotADirectoryError(f"not a directory: {path_str}")

        lines: list[str] = [str(Path(path_str)) + "/"]
        count = 0

        # 跳过指向已登记目录之外的条目，并隔离单个受限子目录的权限异常
        def _walk(directory: Path, depth: int, prefix: str) -> None:
            nonlocal count
            if depth > max_depth or count >= _MAX_ENTRIES:
                return
            try:
                raw_entries = list(directory.iterdir())
            except (PermissionError, OSError):
                lines.append(f"{prefix}└── [permission denied]")
                count += 1
                return
            entries: list[Path] = []
            for entry in raw_entries:
                try:
                    if workspace is None or entry.resolve().is_relative_to(workspace):
                        entries.append(entry)
                except (PermissionError, OSError):
                    continue
            entries.sort(key=lambda entry: (not entry.is_dir(), entry.name))
            for i, entry in enumerate(entries):
                if count >= _MAX_ENTRIES:
                    lines.append(f"{prefix}... (truncated)")
                    return
                connector = "└── " if i == len(entries) - 1 else "├── "
                is_dir = False
                try:
                    is_dir = entry.is_dir()
                except OSError:
                    pass
                suffix = "/" if is_dir else ""
                lines.append(f"{prefix}{connector}{entry.name}{suffix}")
                count += 1
                if is_dir and depth < max_depth:
                    extension = "    " if i == len(entries) - 1 else "│   "
                    _walk(entry, depth + 1, prefix + extension)

        _walk(root, 1, "")
        return ToolResult(content="\n".join(lines))
