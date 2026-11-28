from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from shorekeeper.core.retrieval.base import content_hash
from shorekeeper.core.tools.base import BaseTool, ToolResult
from shorekeeper.core.workspace_paths import ensure_not_sensitive_path, resolve_workspace_path

_MAX_BYTES = 512 * 1024  # 512 KB


class ReadFileParams(BaseModel):
    model_config = ConfigDict(extra="ignore")
    path: str
    start_line: int | None = Field(default=None, ge=1)
    end_line: int | None = Field(default=None, ge=1)


class ReadFileTool(BaseTool):
    params_model = ReadFileParams
    name = "read_file"
    description = (
        "Read the text content of a file (optionally bounded by start_line and end_line). "
        "Path must be relative to the current working directory. "
        "Files larger than 512 KB are truncated."
    )
    input_schema: dict[str, object] = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Relative path to the file (relative to current working directory).",
            },
            "start_line": {
                "type": "integer",
                "description": "Optional 1-based start line number.",
            },
            "end_line": {
                "type": "integer",
                "description": "Optional 1-based inclusive end line number.",
            },
        },
        "required": ["path"],
    }

    # 保存本次运行的项目目录
    def __init__(self, workspace_root: Path | None = None) -> None:
        self._workspace_root = workspace_root

    # 读取文件内容或行范围并附带文件证据元数据
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        parsed = ReadFileParams.model_validate(params)
        path = resolve_workspace_path(Path(parsed.path), self._workspace_root)
        ensure_not_sensitive_path(path)
        raw = path.read_bytes()  # raises FileNotFoundError if absent
        truncated = len(raw) > _MAX_BYTES
        text = raw[:_MAX_BYTES].decode("utf-8", errors="replace")

        lines = text.splitlines()
        total_lines = len(lines)
        start = parsed.start_line or 1
        end = min(parsed.end_line, total_lines) if parsed.end_line is not None else total_lines
        if parsed.start_line is not None or parsed.end_line is not None:
            if start > end and total_lines > 0:
                return ToolResult(
                    content="start_line cannot exceed end_line or file line count",
                    is_error=True,
                    error_type="schema_error",
                    status="error",
                )
            selected = lines[start - 1 : end]
            text = "\n".join(selected)
        elif truncated:
            text += "\n[truncated]"

        locator = f"{parsed.path} · 第 {start}–{max(start, end)} 行"
        return ToolResult(
            content=text,
            status="ok",
            evidence=[{
                "source_type": "file",
                "uri": f"file://{parsed.path}#L{start}-L{max(start, end)}",
                "title": path.name,
                "locator": locator,
                "snippet": text[:1500],
                "content_hash": content_hash(text),
                "trust_level": "primary_tool",
                "retrieved_at": datetime.now(UTC).isoformat(),
                "scope": "workspace",
            }],
        )
