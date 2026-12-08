from __future__ import annotations

import dataclasses
import time
from copy import deepcopy
from datetime import UTC, datetime
from functools import partial
from typing import Any

from shorekeeper.core.events.bus import EventBus
from shorekeeper.core.llm.base import LLMProvider
from shorekeeper.core.llm.types import LlmResponse
from shorekeeper.core.trace.record import TraceRecord
from shorekeeper.core.trace.writer import TraceWriter


# 返回当前 UTC 时间。
def _now() -> str:
    return datetime.now(UTC).isoformat()


# 复制安全调试消息，剔除只用于模型续调的推理与签名。
def _trace_snapshot(messages: list[dict[str, object]]) -> list[dict[str, object]]:
    snapshot = deepcopy(messages)
    for message in snapshot:
        content = message.get("content")
        if message["role"] == "assistant" and isinstance(content, list):
            message["content"] = [
                block for block in content
                if not isinstance(block, dict)
                or block.get("type") not in ("thinking", "redacted_thinking")
            ]
    return snapshot


class TracingProvider:
    # 包裹真实 LLMProvider，记录每次模型调用的请求与响应。
    def __init__(
        self,
        inner: LLMProvider,
        trace: TraceWriter,
        *,
        include_payload: bool = True,
    ) -> None:
        self._inner = inner
        self._trace = trace
        self._include_payload = include_payload

    # 透传被包装 Provider 的模型名称
    @property
    def model_name(self) -> str:
        return str(getattr(self._inner, "model_name", "unknown"))

    # 透传关闭底层模型客户端（若内部 Provider 支持 close）
    async def close(self) -> None:
        close_fn = getattr(self._inner, "close", None)
        if callable(close_fn):
            await close_fn()

    # 记录留存版请求，向模型发送当轮实际请求，再记录响应与耗时。
    async def chat(
        self,
        messages: list[dict[str, object]],
        tool_schemas: list[dict[str, object]],
        bus: EventBus,
        run_id: str,
        *,
        step: int = 0,
        system: str | None = None,
        allow_tools: bool = True,
        trace_messages: list[dict[str, object]] | None = None,
    ) -> LlmResponse:
        call_data: dict[str, Any]
        if self._include_payload:
            call_data = {
                "messages": _trace_snapshot(messages if trace_messages is None else trace_messages),
                "tool_schemas": tool_schemas,
                "system": system,
            }
        else:
            call_data = {
                "message_count": len(messages),
                "tool_count": len(tool_schemas),
            }
        if not allow_tools:
            call_data["allow_tools"] = False

        self._trace.emit(
            TraceRecord(
                ts=_now(),
                direction="CORE→LLM",
                layer="llm",
                kind="api_call",
                run_id=run_id,
                step=step,
                data=call_data,
            )
        )

        t0 = time.monotonic()
        chat = self._inner.chat
        if not allow_tools:
            chat = partial(chat, allow_tools=False)
        try:
            result = await chat(messages, tool_schemas, bus, run_id, step=step, system=system)
        except Exception as exc:
            latency_ms = int((time.monotonic() - t0) * 1000)
            self._trace.emit(
                TraceRecord(
                    ts=_now(),
                    direction="LLM→CORE",
                    layer="llm",
                    kind="api_error",
                    run_id=run_id,
                    step=step,
                    latency_ms=latency_ms,
                    data={"error_type": type(exc).__name__, "error": str(exc)},
                )
            )
            raise
        latency_ms = int((time.monotonic() - t0) * 1000)

        resp_data: dict[str, Any]
        if self._include_payload:
            resp_data = {
                "stop_reason": result.stop_reason,
                "text": result.text,
                "tool_calls": [dataclasses.asdict(tc) for tc in result.tool_calls],
                "usage": dataclasses.asdict(result.usage) if result.usage else {},
                "latency_ms": latency_ms,
            }
        else:
            resp_data = {
                "stop_reason": result.stop_reason,
                "usage": dataclasses.asdict(result.usage) if result.usage else {},
                "latency_ms": latency_ms,
            }

        self._trace.emit(
            TraceRecord(
                ts=_now(),
                direction="LLM→CORE",
                layer="llm",
                kind="api_response",
                run_id=run_id,
                step=step,
                latency_ms=latency_ms,
                data=resp_data,
            )
        )

        return result
