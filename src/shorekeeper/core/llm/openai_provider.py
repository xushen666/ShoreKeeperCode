from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from shorekeeper.core.bus.events import LlmModelSelectedEvent, LlmTokenEvent, LlmUsageEvent
from shorekeeper.core.compact.budget import (
    estimate_messages_tokens,
    estimate_tokens,
    estimate_usage_cost_usd,
)
from shorekeeper.core.events.bus import EventBus
from shorekeeper.core.llm.types import LlmResponse, ToolCallBlock, UsageStats

_DEFAULT_CONTEXT_WINDOW = 128_000
_MAX_STREAM_RETRIES = 3
_RETRY_BACKOFF_S = (1.0, 2.0, 4.0)
_SYSTEM_PROMPT = (
    "You are a helpful AI assistant. "
    "Use the available tools to complete the user's goal. "
    "When the goal is fully achieved, respond with a final answer and do not call any more tools."
)

log = logging.getLogger(__name__)


# 返回当前 UTC 时间的 ISO 8601 字符串
def _now() -> str:
    return datetime.now(UTC).isoformat()


# 判断 base_url 是否指向本地环回服务（允许 Ollama 等免密钥访问）
def is_local_base_url(base_url: str) -> bool:
    if not base_url:
        return False
    host = (urlsplit(base_url).hostname or "").lower()
    return host in {"localhost", "127.0.0.1", "::1"}


# 校验 OpenAI 兼容端点格式并生成用于显示和授权的基准地址
def openai_endpoint(base_url: str = "") -> str:
    raw = base_url or os.environ.get("SK_LLM_BASE_URL") or os.environ.get("OPENAI_BASE_URL")
    endpoint = (raw or "https://api.openai.com/v1").rstrip("/")
    parsed = urlsplit(endpoint)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("模型接收端需要使用不含凭据、查询参数或片段的 HTTP 地址")
    return endpoint


# 生成包含接收端地址与模型名的 OpenAI 授权标识
def openai_recipient(model: str, base_url: str = "") -> str:
    return f"{openai_endpoint(base_url)} · {model}"


# 判断模型是否属于需改用 max_completion_tokens 的推理模型家族
def _uses_max_completion_tokens(model: str) -> bool:
    lowered = model.strip().lower()
    return lowered.startswith(("o1", "o3", "o4")) or any(
        tag in lowered for tag in ("/o1", "/o3", "/o4")
    )


# 返回模型对应的上下文窗口大小估算值
def _context_window(model: str) -> int:
    lowered = model.lower()
    if "claude" in lowered or lowered.startswith(("o1", "o3", "o4")):
        return 200_000
    if "gpt-4.1" in lowered:
        return 1_000_000
    if "deepseek" in lowered:
        return 128_000
    return _DEFAULT_CONTEXT_WINDOW


# 将内部 Anthropic 风格消息列表转换为 OpenAI Chat Completions 消息列表
def convert_messages_to_openai(
    messages: list[dict[str, object]],
    system: str | None = None,
) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = [
        {"role": "system", "content": system or _SYSTEM_PROMPT}
    ]
    for msg in messages:
        role = str(msg.get("role", "user"))
        content = msg.get("content")
        if isinstance(content, str):
            converted.append({"role": role, "content": content})
            continue
        if not isinstance(content, list):
            converted.append({"role": role, "content": "" if content is None else str(content)})
            continue

        if role == "assistant":
            text_chunks: list[str] = []
            reasoning_chunks: list[str] = []
            tool_calls: list[dict[str, Any]] = []
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "thinking":
                    thinking_text = str(block.get("thinking", ""))
                    if thinking_text:
                        reasoning_chunks.append(thinking_text)
                elif btype == "text":
                    text_chunks.append(str(block.get("text", "")))
                elif btype == "tool_use":
                    raw_input = block.get("input", {})
                    args_json = json.dumps(
                        raw_input if isinstance(raw_input, dict) else {},
                        ensure_ascii=False,
                    )
                    tool_calls.append({
                        "id": str(block.get("id", "")),
                        "type": "function",
                        "function": {
                            "name": str(block.get("name", "")),
                            "arguments": args_json,
                        },
                    })
            default_content = "" if not tool_calls else None
            assistant_msg: dict[str, Any] = {
                "role": "assistant",
                "content": "".join(text_chunks) if text_chunks else default_content,
            }
            if reasoning_chunks:
                assistant_msg["reasoning_content"] = "".join(reasoning_chunks)
            if tool_calls:
                assistant_msg["tool_calls"] = tool_calls
            converted.append(assistant_msg)
            continue

        user_texts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "tool_result":
                converted.append({
                    "role": "tool",
                    "tool_call_id": str(block.get("tool_use_id", "")),
                    "content": str(block.get("content", "")),
                })
            elif btype == "text":
                user_texts.append(str(block.get("text", "")))
        if user_texts:
            converted.append({"role": "user", "content": "\n".join(user_texts)})
    return converted


# 将工具的 input_schema 定义列表转换为 OpenAI function calling 工具声明
def convert_tools_to_openai(tool_schemas: list[dict[str, object]]) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    for schema in tool_schemas:
        converted.append({
            "type": "function",
            "function": {
                "name": str(schema.get("name", "")),
                "description": str(schema.get("description", "")),
                "parameters": schema.get("input_schema", {"type": "object", "properties": {}}),
            },
        })
    return converted


class OpenAICompatibleProvider:
    # 初始化 OpenAI 兼容模型客户端；支持 OpenAI、DeepSeek、OpenRouter 及本地 Ollama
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
        context_window: int | None = None,
        pricing: str = "auto",
    ) -> None:
        endpoint = base_url or os.getenv("SK_LLM_BASE_URL") or os.getenv("OPENAI_BASE_URL") or ""
        local = is_local_base_url(endpoint)
        self._window = context_window or (None if local else _context_window(model))
        self._pricing = "local" if pricing == "auto" and local else pricing
        if client is None:
            resolved_base = (
                base_url
                or os.environ.get("SK_LLM_BASE_URL")
                or os.environ.get("OPENAI_BASE_URL")
                or ""
            ).strip()
            resolved_key = (
                api_key
                or os.environ.get("SK_LLM_API_KEY")
                or os.environ.get("OPENAI_API_KEY")
                or ""
            ).strip()
            if not resolved_key:
                if is_local_base_url(resolved_base):
                    resolved_key = "local"
                else:
                    raise SystemExit("OPENAI_API_KEY or SK_LLM_API_KEY not set")
            import openai

            if private:
                validated_base = openai_endpoint(resolved_base)
                self._client: Any = openai.AsyncOpenAI(
                    api_key=resolved_key,
                    base_url=validated_base,
                    timeout=timeout_s,
                    max_retries=0,
                    http_client=openai.DefaultAsyncHttpxClient(follow_redirects=False),
                )
            else:
                client_kwargs: dict[str, Any] = {
                    "api_key": resolved_key,
                    "timeout": timeout_s,
                    "max_retries": 0,
                }
                if resolved_base:
                    client_kwargs["base_url"] = openai_endpoint(resolved_base)
                self._client = openai.AsyncOpenAI(**client_kwargs)
        else:
            self._client = client
        self._model = model
        self._private = private
        self._max_tokens = max_tokens
        self._disable_deepseek_thinking = (
            disable_thinking and urlsplit(openai_endpoint(base_url)).hostname == "api.deepseek.com"
        )

    # 返回当前 Provider 使用的模型名称
    @property
    def model_name(self) -> str:
        return self._model

    # 关闭底层 AsyncOpenAI HTTP 连接池
    async def close(self) -> None:
        await self._client.close()

    # 发起带 stream_options 兼容回退的流式 Chat Completions 请求
    async def _create_stream(self, request_kwargs: dict[str, Any]) -> Any:
        from openai import BadRequestError

        try:
            return await self._client.chat.completions.create(
                **request_kwargs,
                stream=True,
                stream_options={"include_usage": True},
            )
        except BadRequestError as exc:
            if "stream_options" not in str(exc):
                raise
            return await self._client.chat.completions.create(**request_kwargs, stream=True)

    # 流式调用 OpenAI 兼容接口，解析增量文本与工具调用并上报用量及估算成本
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
        import openai

        await bus.publish(
            LlmModelSelectedEvent(run_id=run_id, model=self._model, strategy="static", ts=_now())
        )

        token_limit_key = (
            "max_completion_tokens" if _uses_max_completion_tokens(self._model) else "max_tokens"
        )
        request_kwargs: dict[str, Any] = {
            "model": self._model,
            token_limit_key: self._max_tokens,
            "messages": convert_messages_to_openai(messages, system),
        }
        if self._disable_deepseek_thinking:
            request_kwargs["extra_body"] = {"thinking": {"type": "disabled"}}
        if tool_schemas:
            request_kwargs["tools"] = convert_tools_to_openai(tool_schemas)
            if not allow_tools:
                request_kwargs["tool_choice"] = "none"

        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        raw_tool_calls: dict[int, dict[str, str]] = {}
        id_to_slot: dict[str, int] = {}
        finish_reason: str | None = None
        prompt_tokens: int | None = None
        completion_tokens: int | None = None
        cached_tokens = 0
        prior_emitted = False

        for attempt in range(1, _MAX_STREAM_RETRIES + 1):
            text_parts = []
            reasoning_parts = []
            raw_tool_calls = {}
            id_to_slot = {}
            finish_reason = None
            prompt_tokens = None
            completion_tokens = None
            cached_tokens = 0
            attempt_emitted = False
            try:
                stream = await self._create_stream(request_kwargs)
                async for chunk in stream:
                    chunk_usage = getattr(chunk, "usage", None)
                    if chunk_usage is not None:
                        p_tok = getattr(chunk_usage, "prompt_tokens", None)
                        c_tok = getattr(chunk_usage, "completion_tokens", None)
                        details = getattr(chunk_usage, "prompt_tokens_details", None)
                        c_read = getattr(details, "cached_tokens", None)
                        if isinstance(p_tok, int):
                            prompt_tokens = p_tok
                        if isinstance(c_tok, int):
                            completion_tokens = c_tok
                        if isinstance(c_read, int):
                            cached_tokens = c_read

                    choices = getattr(chunk, "choices", None) or []
                    if not choices:
                        continue
                    choice = choices[0]
                    if getattr(choice, "finish_reason", None):
                        finish_reason = str(choice.finish_reason)
                    delta = getattr(choice, "delta", None)
                    if delta is None:
                        continue
                    delta_reasoning = getattr(delta, "reasoning_content", None)
                    if isinstance(delta_reasoning, str) and delta_reasoning:
                        reasoning_parts.append(delta_reasoning)
                    delta_text = getattr(delta, "content", None)
                    if isinstance(delta_text, str) and delta_text:
                        if not prior_emitted:
                            await bus.publish(
                                LlmTokenEvent(
                                    run_id=run_id,
                                    token=delta_text,
                                    ts=_now(),
                                    transient=False,
                                )
                            )
                            attempt_emitted = True
                        text_parts.append(delta_text)

                    delta_tools = getattr(delta, "tool_calls", None) or []
                    for tc in delta_tools:
                        raw_idx = getattr(tc, "index", None)
                        tc_id = getattr(tc, "id", None)
                        if isinstance(raw_idx, int):
                            idx = raw_idx
                        elif isinstance(tc_id, str) and tc_id:
                            idx = id_to_slot.get(tc_id, len(raw_tool_calls))
                            id_to_slot[tc_id] = idx
                        elif raw_tool_calls:
                            idx = max(raw_tool_calls.keys())
                        else:
                            idx = 0
                        bucket = raw_tool_calls.setdefault(
                            idx, {"id": f"call_{idx}", "name": "", "arguments": ""}
                        )
                        if isinstance(tc_id, str) and tc_id:
                            bucket["id"] = tc_id
                            id_to_slot[tc_id] = idx
                        fn = getattr(tc, "function", None)
                        if fn is not None:
                            fn_name = getattr(fn, "name", None)
                            if isinstance(fn_name, str) and fn_name:
                                cur_name = bucket["name"]
                                if not cur_name:
                                    bucket["name"] = fn_name
                                elif fn_name == cur_name:
                                    pass
                                elif fn_name.startswith(cur_name):
                                    bucket["name"] = fn_name
                                else:
                                    bucket["name"] += fn_name
                            fn_args = getattr(fn, "arguments", None)
                            if isinstance(fn_args, str) and fn_args:
                                bucket["arguments"] += fn_args
                break
            except (
                openai.APIConnectionError,
                openai.APITimeoutError,
                openai.RateLimitError,
                openai.InternalServerError,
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
                        "openai stream failed after %d attempts run_id=%s step=%d: %s",
                        _MAX_STREAM_RETRIES, run_id, step, exc,
                    )
                    raise
                delay = _RETRY_BACKOFF_S[attempt - 1]
                log.warning(
                    "openai stream dropped (attempt %d/%d) run_id=%s step=%d: %s "
                    "— retrying in %.0fs",
                    attempt, _MAX_STREAM_RETRIES, run_id, step, exc, delay,
                )
                await asyncio.sleep(delay)

        tool_calls: list[ToolCallBlock] = []
        for idx in sorted(raw_tool_calls.keys()):
            entry = raw_tool_calls[idx]
            raw_args = entry["arguments"].strip()
            parsed_args: dict[str, object] = {}
            if raw_args:
                try:
                    loaded = json.loads(raw_args)
                    parsed_args = loaded if isinstance(loaded, dict) else {"value": loaded}
                except json.JSONDecodeError as exc:
                    if finish_reason == "length":
                        log.warning(
                            "tool call '%s' truncated by max_tokens run_id=%s",
                            entry["name"], run_id,
                        )
                    else:
                        raise ValueError(
                            f"tool call '{entry['name']}' returned invalid JSON arguments: {exc}"
                        ) from exc
            tool_calls.append(
                ToolCallBlock(id=entry["id"], name=entry["name"], input=parsed_args)
            )

        full_text = "".join(text_parts)
        in_tok = prompt_tokens if prompt_tokens is not None else estimate_messages_tokens(messages)
        out_tok = completion_tokens if completion_tokens is not None else estimate_tokens(full_text)
        context_pct = in_tok / self._window if self._window else 0.0
        usage_stats = UsageStats(
            input_tokens=in_tok,
            output_tokens=out_tok,
            cache_read_input_tokens=cached_tokens,
            context_pct=context_pct,
        )
        cost_usd = (
            0.0 if self._pricing in ("local", "unknown")
            else estimate_usage_cost_usd(self._model, usage_stats)
        )

        await bus.publish(
            LlmUsageEvent(
                run_id=run_id,
                input_tokens=in_tok,
                output_tokens=out_tok,
                cache_read_input_tokens=cached_tokens,
                cache_creation_input_tokens=0,
                context_pct=context_pct,
                context_known=self._window is not None,
                cost_known=self._pricing != "unknown",
                cost_usd=cost_usd,
                ts=_now(),
            )
        )

        if finish_reason == "length":
            stop_reason = "max_tokens"
        elif tool_calls or finish_reason == "tool_calls":
            stop_reason = "tool_use"
        else:
            stop_reason = "end_turn"

        thinking_blocks: list[dict[str, object]] = (
            [{"type": "thinking", "thinking": "".join(reasoning_parts)}]
            if reasoning_parts else []
        )
        return LlmResponse(
            stop_reason=stop_reason,
            tool_calls=tool_calls,
            text=full_text,
            thinking_blocks=thinking_blocks,
            usage=usage_stats,
        )
