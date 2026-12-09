from __future__ import annotations

import asyncio
import logging
import os
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from shorekeeper.core.bus.events import LlmModelSelectedEvent, LlmTokenEvent, LlmUsageEvent
from shorekeeper.core.compact.budget import estimate_usage_cost_usd
from shorekeeper.core.events.bus import EventBus
from shorekeeper.core.llm.types import LlmResponse, ToolCallBlock, UsageStats

_MODEL_CONTEXT_WINDOWS: dict[str, int] = {
    "claude-sonnet-4-6": 200_000,
    "claude-haiku-4-5-20251001": 200_000,
    "claude-opus-4-7": 200_000,
}

_MAX_STREAM_RETRIES = 3
_RETRY_BACKOFF_S = (1.0, 2.0, 4.0)

log = logging.getLogger(__name__)


# 返回指定模型的最大 context window token 数
def _context_window(model: str) -> int:
    return _MODEL_CONTEXT_WINDOWS.get(model, 200_000)


_SYSTEM_PROMPT = (
    "You are a helpful AI assistant. "
    "Use the available tools to complete the user's goal. "
    "When the goal is fully achieved, respond with a final answer and do not call any more tools."
)


# 返回当前 UTC 时间的 ISO 8601 字符串
def _now() -> str:
    return datetime.now(UTC).isoformat()


# 校验模型接收端并生成用于显示和授权的地址
def anthropic_endpoint(base_url: str = "") -> str:
    raw = base_url or os.environ.get("SK_LLM_BASE_URL") or os.environ.get("ANTHROPIC_BASE_URL")
    endpoint = (raw or "https://api.anthropic.com").rstrip("/")
    parsed = urlsplit(endpoint)
    if (
        parsed.scheme not in {"http", "https"} or not parsed.hostname
        or parsed.username is not None or parsed.query or parsed.fragment
    ):
        raise ValueError("模型接收端需要使用不含凭据、查询参数或片段的 HTTP 地址")
    return endpoint


# 模型授权同时绑定接收地址和模型名称
def anthropic_recipient(model: str, base_url: str = "") -> str:
    return f"{anthropic_endpoint(base_url)} · {model}"


class AnthropicProvider:
    # 初始化 Anthropic 客户端；client 可在测试时注入以跳过 API key 检查
    def __init__(
        self,
        model: str,
        client: Any = None,
        *,
        private: bool = False,
        max_tokens: int = 8192,
        disable_thinking: bool = False,
        api_key: str = "",
        base_url: str = "",
        timeout_s: float = 90.0,
    ) -> None:
        if client is None:
            resolved_key = (
                api_key
                or os.environ.get("SK_LLM_API_KEY")
                or os.environ.get("ANTHROPIC_API_KEY")
                or ""
            ).strip()
            if not resolved_key:
                raise SystemExit("ANTHROPIC_API_KEY or SK_LLM_API_KEY not set")
            resolved_base = (
                base_url
                or os.environ.get("SK_LLM_BASE_URL")
                or os.environ.get("ANTHROPIC_BASE_URL")
                or ""
            ).strip()
            import anthropic

            if private:
                self._client: Any = anthropic.AsyncAnthropic(
                    api_key=resolved_key,
                    base_url=anthropic_endpoint(resolved_base),
                    timeout=timeout_s,
                    max_retries=0,
                    http_client=anthropic.DefaultAsyncHttpxClient(follow_redirects=False),
                )
            else:
                client_kwargs: dict[str, Any] = {
                    "api_key": resolved_key,
                    "timeout": timeout_s,
                    "max_retries": 0,
                }
                if resolved_base:
                    client_kwargs["base_url"] = resolved_base
                self._client = anthropic.AsyncAnthropic(**client_kwargs)
        else:
            self._client = client
        self._model = model
        self._private = private
        self._max_tokens = max_tokens
        self._disable_thinking = disable_thinking

    # 返回当前 Provider 使用的模型名称
    @property
    def model_name(self) -> str:
        return self._model

    # 关闭本次运行或后台任务持有的模型客户端
    async def close(self) -> None:
        await self._client.close()

    # 流式调用 Anthropic API，逐 token 发布事件并返回 LlmResponse；网络中断时自动重试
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
    ) -> LlmResponse:
        import anthropic

        await bus.publish(
            LlmModelSelectedEvent(run_id=run_id, model=self._model, strategy="static", ts=_now())
        )

        system_blocks: list[dict[str, object]] = [
            {
                "type": "text",
                "text": system or _SYSTEM_PROMPT,
                "cache_control": {"type": "ephemeral"},
            },
        ]

        tools: list[dict[str, object]] = list(tool_schemas)
        if tools:
            last = dict(tools[-1])
            last["cache_control"] = {"type": "ephemeral"}
            tools = tools[:-1] + [last]

        kwargs: dict[str, object] = {
            "model": self._model,
            "max_tokens": self._max_tokens,
            "system": system_blocks,
            "messages": messages,
        }
        if self._disable_thinking:
            kwargs["thinking"] = {"type": "disabled"}
        if tools:
            kwargs["tools"] = tools
            if not allow_tools:
                kwargs["tool_choice"] = {"type": "none"}

        text_parts: list[str] = []
        final_message: Any = None
        prior_emitted = False

        for attempt in range(1, _MAX_STREAM_RETRIES + 1):
            text_parts = []
            attempt_emitted = False
            try:
                async with self._client.messages.stream(**kwargs) as stream:
                    async for text in stream.text_stream:
                        # 仅当此前尚未推送过文本时发布 token，避免重试导致 TUI 重复渲染
                        if not prior_emitted:
                            await bus.publish(
                                LlmTokenEvent(
                                    run_id=run_id,
                                    token=text,
                                    ts=_now(),
                                    transient=False,
                                )
                            )
                            attempt_emitted = True
                        text_parts.append(text)
                    final_message = await stream.get_final_message()
                break
            except (
                anthropic.APIConnectionError,
                anthropic.APITimeoutError,
                anthropic.RateLimitError,
                anthropic.InternalServerError,
                httpx.RemoteProtocolError,
                httpx.ReadError,
                httpx.ConnectError,
                httpx.ReadTimeout,
            ) as exc:
                if attempt_emitted:
                    prior_emitted = True
                if prior_emitted:
                    raise
                if attempt == _MAX_STREAM_RETRIES:
                    log.error(
                        "stream failed after %d attempts run_id=%s step=%d: %s",
                        _MAX_STREAM_RETRIES, run_id, step, exc,
                    )
                    raise
                delay = _RETRY_BACKOFF_S[attempt - 1]
                log.warning(
                    "stream dropped (attempt %d/%d) run_id=%s step=%d: %s — retrying in %.0fs",
                    attempt, _MAX_STREAM_RETRIES, run_id, step, exc, delay,
                )
                await asyncio.sleep(delay)

        assert final_message is not None

        usage = final_message.usage
        cache_read: int = getattr(usage, "cache_read_input_tokens", 0) or 0
        cache_create: int = getattr(usage, "cache_creation_input_tokens", 0) or 0
        total_in = usage.input_tokens + cache_read + cache_create
        context_pct = total_in / _context_window(self._model)
        usage_stats = UsageStats(
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_read_input_tokens=cache_read,
            cache_creation_input_tokens=cache_create,
            context_pct=context_pct,
        )
        cost_usd = estimate_usage_cost_usd(self._model, usage_stats)

        await bus.publish(
            LlmUsageEvent(
                run_id=run_id,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cache_read_input_tokens=cache_read,
                cache_creation_input_tokens=cache_create,
                context_pct=context_pct,
                cost_usd=cost_usd,
                ts=_now(),
            )
        )

        tool_calls: list[ToolCallBlock] = []
        thinking_blocks: list[dict[str, object]] = []
        for block in final_message.content:
            if block.type == "tool_use":
                tool_calls.append(
                    ToolCallBlock(id=block.id, name=block.name, input=dict(block.input))
                )
            elif block.type == "thinking":
                # thinking blocks must be passed back verbatim in subsequent requests
                thinking_blocks.append({
                    "type": "thinking", "thinking": block.thinking, "signature": block.signature,
                })
            elif block.type == "redacted_thinking":
                thinking_blocks.append({
                    "type": "redacted_thinking", "data": getattr(block, "data", ""),
                })

        return LlmResponse(
            stop_reason=final_message.stop_reason or "end_turn",
            tool_calls=tool_calls,
            text="".join(text_parts),
            thinking_blocks=thinking_blocks,
            usage=usage_stats,
        )
