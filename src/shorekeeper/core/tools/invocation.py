from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from shorekeeper.core.bus.events import (
    PermissionDeniedEvent,
    PermissionGrantedEvent,
    PermissionRequestedEvent,
    ToolCallFailedEvent,
    ToolCallFinishedEvent,
    ToolCallStartedEvent,
)
from shorekeeper.core.events.bus import EventBus
from shorekeeper.core.llm.types import ToolCallBlock
from shorekeeper.core.tools.base import ToolResult
from shorekeeper.core.tools.builtin.write_file import WriteFileTool
from shorekeeper.core.tools.errors import RateLimitedError
from shorekeeper.core.tools.guard import (
    ToolRuntimeGuard,
    diagnostic_hint,
    is_deterministic_error,
)
from shorekeeper.core.tools.registry import ToolRegistry
from shorekeeper.core.workbench import Edit, current_turn

if TYPE_CHECKING:
    from shorekeeper.core.permissions.manager import PermissionManager

_DEFAULT_TIMEOUT: float = 120.0
_MAX_RETRIES: int = 2
_RETRY_BASE_S: float = 2.0  # backoff base; tests can monkeypatch to 0
_RETRYABLE: frozenset[str] = frozenset({"runtime_error", "rate_limited"})


def _now() -> str:
    return datetime.now(UTC).isoformat()


# 发布 ToolCallFailedEvent 并返回对应 ToolResult
async def _fail(
    bus: EventBus,
    run_id: str,
    tool_call: ToolCallBlock,
    error_class: str,
    error_message: str,
    elapsed_ms: int,
    *,
    attempt: int = 1,
    status: str = "error",
) -> ToolResult:
    await bus.publish(
        ToolCallFailedEvent(
            run_id=run_id,
            tool_use_id=tool_call.id,
            tool_name=tool_call.name,
            error_class=error_class,
            error_message=error_message,
            elapsed_ms=elapsed_ms,
            attempt=attempt,
            ts=_now(),
        )
    )
    return ToolResult(
        content=error_message, is_error=True, error_type=error_class, status=status,
    )


# 校验参数、检查守卫与权限、限时调用工具并发布进度事件，仅对瞬时错误重试
async def invoke_tool(
    registry: ToolRegistry,
    tool_call: ToolCallBlock,
    bus: EventBus,
    run_id: str,
    timeout: float = _DEFAULT_TIMEOUT,
    *,
    permission_manager: PermissionManager | None = None,
    session_id: str = "",
    private: bool = False,
    hide_parameters: bool = False,
    guard: ToolRuntimeGuard | None = None,
) -> ToolResult:
    t0 = time.monotonic()

    await bus.publish(
        ToolCallStartedEvent(
            run_id=run_id,
            tool_use_id=tool_call.id,
            tool_name=tool_call.name,
            params=dict(tool_call.input),
            ts=_now(),
        )
    )

    def elapsed() -> int:
        return int((time.monotonic() - t0) * 1000)

    tool = registry.get(tool_call.name)
    if tool is None:
        res = await _fail(
            bus, run_id, tool_call,
            "runtime_error", f"unknown tool: {tool_call.name}", elapsed(),
        )
        if guard is not None:
            guard.after_call(tool_call.name, dict(tool_call.input), res)
        return res

    if tool.params_model is not None:
        try:
            tool.params_model.model_validate(dict(tool_call.input))
        except ValidationError as exc:
            res = await _fail(
                bus, run_id, tool_call,
                "schema_error",
                str(exc),
                elapsed(),
            )
            if guard is not None:
                guard.after_call(tool_call.name, dict(tool_call.input), res)
            return res

    if guard is not None:
        blocked = guard.before_call(tool_call.name, dict(tool_call.input))
        if blocked is not None:
            res = await _fail(
                bus, run_id, tool_call,
                blocked.error_type or "loop_detected", blocked.content, elapsed(),
            )
            guard.after_call(tool_call.name, dict(tool_call.input), res)
            return res

    turn = current_turn.get()
    edit = None
    if (
        turn and isinstance(tool, WriteFileTool) and tool.workspace_root
        and turn.mode != "read_only"
    ):
        try:
            edit = Edit.prepare(
                tool.workspace_root, str(tool_call.input["path"]), str(tool_call.input["content"]),
            )
        except (OSError, ValueError) as exc:
            return await _fail(bus, run_id, tool_call, "deterministic_error", str(exc), elapsed())

    if permission_manager is not None:
        # 将审批管理器生成的请求发布到运行事件总线
        async def _emit_permission(raw: dict[str, Any]) -> None:
            await bus.publish(PermissionRequestedEvent.model_validate(raw))

        allowed, decision = await permission_manager.check_and_wait(
            tool_use_id=tool_call.id,
            tool_name=tool_call.name,
            params=dict(tool_call.input),
            session_id=session_id,
            event_emitter=_emit_permission,
            run_id=run_id,
            private=private,
            hide_parameters=hide_parameters,
            force_ask=bool(getattr(tool, "requires_approval", False)),
            edit=edit,
        )
        if allowed:
            if decision not in ("auto_allow",):
                await bus.publish(
                    PermissionGrantedEvent(
                        run_id=run_id,
                        tool_use_id=tool_call.id,
                        decision=decision,
                        ts=_now(),
                    )
                )
        else:
            if decision != "auto_deny":
                await bus.publish(
                    PermissionDeniedEvent(
                        run_id=run_id,
                        tool_use_id=tool_call.id,
                        decision=decision,
                        ts=_now(),
                    )
                )
            res = await _fail(
                bus, run_id, tool_call,
                "permission_denied",
                "Permission denied by user. You may not execute this command. "
                "Try an alternative approach or ask the user what to do.",
                elapsed(),
            )
            if guard is not None:
                guard.after_call(tool_call.name, dict(tool_call.input), res)
            return res

    for attempt in range(1, _MAX_RETRIES + 2):
        error_class: str | None = None
        error_message: str | None = None

        try:
            if turn and edit:
                try:
                    turn.commit(edit)
                except (OSError, ValueError) as exc:
                    return await _fail(
                        bus, run_id, tool_call, "deterministic_error", str(exc), elapsed(),
                    )
                result = ToolResult(content=f"wrote {len(edit.after)} bytes to {edit.name}")
            else:
                result = await asyncio.wait_for(
                    tool.invoke(dict(tool_call.input)), timeout=timeout
                )
            ms = elapsed()

            if result.is_error:
                error_class = result.error_type or "runtime_error"
                error_message = result.content
            else:
                if guard is not None:
                    guard.after_call(tool_call.name, dict(tool_call.input), result)
                await bus.publish(
                    ToolCallFinishedEvent(
                        run_id=run_id,
                        tool_use_id=tool_call.id,
                        tool_name=tool_call.name,
                        elapsed_ms=ms,
                        output=result.content,
                        ts=_now(),
                    )
                )
                return result

        except RateLimitedError as exc:
            error_class = "rate_limited"
            error_message = str(exc)
        except TimeoutError:
            res = await _fail(
                bus, run_id, tool_call,
                "timeout", f"tool timed out after {timeout}s", elapsed(),
                attempt=attempt,
            )
            if guard is not None:
                guard.after_call(tool_call.name, dict(tool_call.input), res)
            return res
        except FileNotFoundError as exc:
            error_class = "not_found"
            error_message = diagnostic_hint("not_found", str(exc))
        except PermissionError as exc:
            error_class = "permission_denied"
            error_message = diagnostic_hint("permission_denied", str(exc))
        except (ValueError, NotADirectoryError, IsADirectoryError) as exc:
            error_class = "deterministic_error"
            error_message = diagnostic_hint("deterministic_error", str(exc))
        except Exception as exc:
            error_class = "runtime_error"
            error_message = str(exc)

        assert error_class is not None and error_message is not None
        ms = elapsed()

        if (
            error_class in _RETRYABLE
            and not is_deterministic_error(error_class)
            and attempt <= _MAX_RETRIES
        ):
            await bus.publish(
                ToolCallFailedEvent(
                    run_id=run_id,
                    tool_use_id=tool_call.id,
                    tool_name=tool_call.name,
                    error_class=error_class,
                    error_message=error_message,
                    elapsed_ms=ms,
                    attempt=attempt,
                    ts=_now(),
                )
            )
            await asyncio.sleep(_RETRY_BASE_S * (2 ** (attempt - 1)))
            continue

        res = await _fail(
            bus, run_id, tool_call,
            error_class, error_message, ms,
            attempt=attempt,
        )
        if guard is not None:
            guard.after_call(tool_call.name, dict(tool_call.input), res)
        return res

    # unreachable, but keeps mypy happy
    return ToolResult(content="internal error", is_error=True, error_type="runtime_error")
