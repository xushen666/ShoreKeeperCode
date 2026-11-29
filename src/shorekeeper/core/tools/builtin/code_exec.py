from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import BaseModel, ConfigDict, Field

from shorekeeper.core.retrieval.base import content_hash
from shorekeeper.core.tools.base import BaseTool, ToolResult

_SENSITIVE_ENV = re.compile(r"API_KEY|TOKEN|SECRET|PASSWORD|PASSWD|PRIVATE_KEY|CREDENTIAL", re.I)
_MAX_INLINE_CHARS = 4000


# 构建剥离敏感环境变量的隔离执行环境。
def _sanitized_env() -> dict[str, str]:
    return {
        k: v for k, v in os.environ.items()
        if not _SENSITIVE_ENV.search(k)
    }


class CodeExecParams(BaseModel):
    model_config = ConfigDict(extra="ignore")
    code: str = Field(min_length=1, max_length=20000)
    timeout: int = Field(default=30, ge=1, le=90)


class CodeExecTool(BaseTool):
    params_model = CodeExecParams
    name = "code_exec"
    description = (
        "Execute Python code in an isolated temporary directory with sensitive environment "
        "variables stripped. Returns exit code, output summary, and artifact handle."
    )
    input_schema = CodeExecParams.model_json_schema()

    # 绑定可选运行目录用于落盘超长执行输出。
    def __init__(self, artifact_dir: Path | None = None) -> None:
        self._artifact_dir = artifact_dir

    # 在临时隔离目录运行 Python 代码并捕获退出码和受限输出。
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        parsed = CodeExecParams.model_validate(params)
        with TemporaryDirectory() as tmpdir:
            script = Path(tmpdir) / "snippet.py"
            script.write_text(parsed.code, encoding="utf-8")
            try:
                proc = await asyncio.create_subprocess_exec(
                    sys.executable,
                    str(script),
                    cwd=tmpdir,
                    env=_sanitized_env(),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
                try:
                    raw_out, _ = await asyncio.wait_for(
                        proc.communicate(), timeout=parsed.timeout,
                    )
                except TimeoutError:
                    proc.kill()
                    await proc.communicate()
                    return ToolResult(
                        content=f"code_exec timed out after {parsed.timeout}s",
                        is_error=True,
                        error_type="timeout",
                        status="error",
                    )
            except Exception as exc:
                return ToolResult(
                    content=str(exc),
                    is_error=True,
                    error_type="runtime_error",
                    status="error",
                )

        output = raw_out.decode("utf-8", errors="replace")
        exit_code = proc.returncode or 0
        offload_path = ""
        display = output
        if len(output) > _MAX_INLINE_CHARS:
            if self._artifact_dir is not None:
                self._artifact_dir.mkdir(parents=True, exist_ok=True)
                out_file = self._artifact_dir / f"code_exec_{content_hash(parsed.code)[:8]}.log"
                out_file.write_text(output, encoding="utf-8")
                offload_path = str(out_file)
            head = output[:1500]
            tail = output[-1000:]
            display = (
                f"{head}\n...[omitted {len(output) - 2500} chars; "
                f"full={offload_path}]...\n{tail}"
            )

        summary = json.dumps(
            {
                "exit_code": exit_code,
                "output": display or "[no output]",
                "artifact_path": offload_path,
            },
            ensure_ascii=False,
        )
        if exit_code != 0:
            return ToolResult(
                content=summary,
                is_error=True,
                error_type="deterministic_error",
                status="error",
            )
        return ToolResult(
            content=summary,
            status="ok",
            evidence=[{
                "source_type": "code_exec",
                "uri": f"code_exec://{content_hash(parsed.code)[:12]}",
                "title": "code_exec",
                "locator": f"exit={exit_code}",
                "snippet": (display or "[no output]")[:1200],
                "content_hash": content_hash(output),
                "trust_level": "primary_tool",
                "retrieved_at": datetime.now(UTC).isoformat(),
                "scope": "sandbox",
            }],
        )
