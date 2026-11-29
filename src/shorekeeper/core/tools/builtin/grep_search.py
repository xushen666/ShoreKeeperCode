from __future__ import annotations

import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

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
_MAX_FILE_BYTES = 512 * 1024
_MAX_MATCHES = 50


class GrepSearchParams(BaseModel):
    model_config = ConfigDict(extra="ignore")
    pattern: str = Field(min_length=1, max_length=400)
    path: str = "."
    case_sensitive: bool = True
    limit: int = Field(default=20, ge=1, le=_MAX_MATCHES)


class GrepSearchTool(BaseTool):
    params_model = GrepSearchParams
    name = "grep_search"
    description = (
        "Search text or regex pattern across files inside the workspace and return "
        "matching file paths and line numbers."
    )
    input_schema = GrepSearchParams.model_json_schema()

    # 保存本次运行的工作区根目录。
    def __init__(self, workspace_root: Path | None = None) -> None:
        self._workspace_root = workspace_root

    # 在工作区文件内执行正则检索并附加文件证据元数据。
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        parsed = GrepSearchParams.model_validate(params)
        flags = 0 if parsed.case_sensitive else re.IGNORECASE
        try:
            regex = re.compile(parsed.pattern, flags)
        except re.error as exc:
            return ToolResult(
                content=f"invalid regex pattern: {exc}",
                is_error=True,
                error_type="schema_error",
                status="error",
            )
        target = resolve_workspace_path(Path(parsed.path), self._workspace_root)
        ensure_not_sensitive_path(target)
        root = self._workspace_root.resolve() if self._workspace_root else Path.cwd().resolve()
        target_abs = target.resolve()
        if target_abs.is_file():
            files = [target_abs]
        else:
            files = []
            for dirpath, dirnames, filenames in os.walk(target_abs, followlinks=False):
                dirnames[:] = sorted(
                    d for d in dirnames
                    if d not in _SKIP_DIRS
                    and not d.startswith(".venv")
                    and not is_sensitive_path(Path(dirpath) / d)
                )
                for fname in sorted(filenames):
                    files.append(Path(dirpath) / fname)
        matches: list[dict[str, Any]] = []
        evidence: list[dict[str, Any]] = []
        now = datetime.now(UTC).isoformat()

        for file_path in files:
            if len(matches) >= parsed.limit:
                break
            try:
                rel_parts = file_path.relative_to(target_abs).parts
            except ValueError:
                rel_parts = file_path.parts
            if any(part in _SKIP_DIRS or part.startswith(".venv") for part in rel_parts):
                continue
            if not file_path.is_file() or is_sensitive_path(file_path):
                continue
            try:
                resolved = file_path.resolve(strict=True)
                if not resolved.is_relative_to(root) or is_sensitive_path(resolved):
                    continue
                if resolved.stat().st_size > _MAX_FILE_BYTES:
                    continue
                text = resolved.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            rel = resolved.relative_to(root).as_posix()
            for lineno, line in enumerate(text.splitlines(), start=1):
                if regex.search(line):
                    snippet = line.strip()[:240]
                    matches.append({"path": rel, "line": lineno, "text": snippet})
                    evidence.append({
                        "source_type": "file",
                        "uri": f"file://{rel}#L{lineno}",
                        "title": resolved.name,
                        "locator": f"{rel} · 第 {lineno} 行",
                        "snippet": snippet,
                        "content_hash": content_hash(snippet),
                        "trust_level": "primary_tool",
                        "retrieved_at": now,
                        "scope": "workspace",
                    })
                    if len(matches) >= parsed.limit:
                        break
        if not matches:
            return wrap_empty_result("grep_search", "empty", detail=parsed.pattern)
        lines = [f"{m['path']}:{m['line']}: {m['text']}" for m in matches]
        return ToolResult(content="\n".join(lines), status="ok", evidence=evidence[:10])
