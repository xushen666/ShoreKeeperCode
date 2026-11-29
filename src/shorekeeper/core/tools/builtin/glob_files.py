from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from shorekeeper.core.retrieval.base import content_hash
from shorekeeper.core.tools.base import BaseTool, ToolResult
from shorekeeper.core.tools.guard import wrap_empty_result
from shorekeeper.core.workspace_paths import (
    ensure_not_sensitive_path,
    is_sensitive_path,
    resolve_workspace_path,
)

_SKIP_DIRS = frozenset({
    ".git", ".venv", "venv", "node_modules", "__pycache__",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", "dist", "build",
    "runs", "workspace",
})


class GlobFilesParams(BaseModel):
    model_config = ConfigDict(extra="ignore")
    pattern: str = Field(min_length=1, max_length=240)
    path: str = "."
    limit: int = Field(default=50, ge=1, le=200)


class GlobFilesTool(BaseTool):
    params_model = GlobFilesParams
    name = "glob_files"
    description = "Find files inside the workspace matching a glob pattern (e.g. '**/*.py')."
    input_schema = GlobFilesParams.model_json_schema()

    # 保存工作区根目录。
    def __init__(self, workspace_root: Path | None = None) -> None:
        self._workspace_root = workspace_root

    # 按通配符列出工作区边界内的文件路径并登记证据。
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        parsed = GlobFilesParams.model_validate(params)
        target = resolve_workspace_path(Path(parsed.path), self._workspace_root)
        ensure_not_sensitive_path(target)
        root = self._workspace_root.resolve() if self._workspace_root else Path.cwd().resolve()
        target_abs = target.resolve()
        found: list[str] = []
        for candidate in sorted(target_abs.glob(parsed.pattern)):
            try:
                rel_parts = candidate.relative_to(target_abs).parts
            except ValueError:
                rel_parts = candidate.parts
            if any(part in _SKIP_DIRS or part.startswith(".venv") for part in rel_parts):
                continue
            try:
                resolved = candidate.resolve(strict=True)
            except OSError:
                continue
            if not resolved.is_relative_to(root):
                continue
            if is_sensitive_path(resolved):
                continue
            if resolved.is_file():
                found.append(resolved.relative_to(root).as_posix())
                if len(found) >= parsed.limit:
                    break
        if not found:
            return wrap_empty_result("glob_files", "empty", detail=parsed.pattern)
        listing = "\n".join(found)
        return ToolResult(
            content=listing,
            status="ok",
            evidence=[{
                "source_type": "file",
                "uri": f"glob://{parsed.pattern}",
                "title": f"glob:{parsed.pattern}",
                "locator": f"匹配 {len(found)} 个文件",
                "snippet": listing[:1000],
                "content_hash": content_hash(listing),
                "trust_level": "primary_tool",
                "retrieved_at": datetime.now(UTC).isoformat(),
                "scope": "workspace",
            }],
        )
