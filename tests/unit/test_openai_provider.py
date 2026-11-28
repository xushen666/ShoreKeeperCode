from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from pydantic import BaseModel

from shorekeeper.core.bus.events import LlmModelSelectedEvent, LlmTokenEvent, LlmUsageEvent
from shorekeeper.core.config import LlmConfig
from shorekeeper.core.events.bus import EventBus
from shorekeeper.core.llm.factory import resolve_provider_kind
from shorekeeper.core.llm.openai_provider import (
    OpenAICompatibleProvider,
    convert_messages_to_openai,
    convert_tools_to_openai,
)


class _AsyncChunkStream:
    # 将预设的 chunk 列表包装为异步迭代器，模拟 AsyncStream
    def __init__(self, chunks: list[object], fail_with: Exception | None = None) -> None:
        self._chunks = chunks
        self._fail_with = fail_with

    # 返回异步迭代器自身
    def __aiter__(self) -> _AsyncChunkStream:
        self._idx = 0
        return self

    # 逐条吐出流式响应分片或在首个分片前抛出模拟网络异常
    async def __anext__(self) -> object:
        if self._fail_with is not None:
            exc = self._fail_with
            self._fail_with = None
            raise exc
        if self._idx >= len(self._chunks):
            raise StopAsyncIteration
        item = self._chunks[self._idx]
        self._idx += 1
        return item


# 功能：验证 LLM 协议路由在显式配置、模型名称前缀和环境变量下的解析准确性
# 设计：构造多组 LlmConfig 与清理环境变量，逐一断言返回的协议分类
def test_resolve_provider_kind_auto_and_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("SK_LLM_BASE_URL", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    assert resolve_provider_kind(LlmConfig(provider="auto", default_model="claude-sonnet-4-6")) == "anthropic"
    assert resolve_provider_kind(LlmConfig(provider="auto", default_model="gpt-4o-mini")) == "openai_compatible"
    assert resolve_provider_kind(LlmConfig(provider="auto", default_model="deepseek-chat")) == "openai_compatible"
    assert resolve_provider_kind(
        LlmConfig(provider="openai_compatible", default_model="claude-sonnet-4-6")
    ) == "openai_compatible"

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    assert resolve_provider_kind(LlmConfig(provider="auto", default_model="custom-model")) == "openai_compatible"


# 功能：验证内部 Anthropic 风格消息列表和工具 Schema 能准确转换为 OpenAI 格式
# 设计：传入 system、assistant tool_use 与 user tool_result 块，检查 role 与 JSON 参数序列化
def test_openai_message_and_tool_schema_conversion() -> None:
    msgs = [
        {"role": "user", "content": "inspect README"},
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "Let me read it."},
                {"type": "tool_use", "id": "call_1", "name": "read_file", "input": {"path": "README.md"}},
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "call_1", "content": "# Title"},
                {"type": "text", "text": "[Budget Warning] wrap up"},
            ],
        },
    ]
    converted = convert_messages_to_openai(msgs, system="sys prompt")
    assert converted[0] == {"role": "system", "content": "sys prompt"}
    assert converted[2]["role"] == "assistant"
    assert converted[2]["tool_calls"][0]["function"]["name"] == "read_file"
    assert json.loads(converted[2]["tool_calls"][0]["function"]["arguments"]) == {"path": "README.md"}
    assert converted[3] == {"role": "tool", "tool_call_id": "call_1", "content": "# Title"}
    assert converted[4] == {"role": "user", "content": "[Budget Warning] wrap up"}

    tools = convert_tools_to_openai([
        {
            "name": "read_file",
            "description": "Read a file",
            "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
        }
    ])
    assert tools == [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Read a file",
                "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
            },
        }
    ]


# 功能：验证 OpenAICompatibleProvider 的分片流式文本、工具参数拼接及用量成本事件
# 设计：注入伪造的 AsyncOpenAI 客户端并验证 LlmModelSelected / LlmToken / LlmUsage 事件与 LlmResponse
async def test_openai_provider_streaming_and_tool_calls() -> None:
    chunks = [
        SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content="Hi ", tool_calls=None), finish_reason=None)],
            usage=None,
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content=None,
                        tool_calls=[
                            SimpleNamespace(
                                index=0,
                                id="call_abc",
                                function=SimpleNamespace(name="read_", arguments='{"path":'),
                            )
                        ],
                    ),
                    finish_reason=None,
                )
            ],
            usage=None,
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content=None,
                        tool_calls=[
                            SimpleNamespace(
                                index=0,
                                id=None,
                                function=SimpleNamespace(name="file", arguments=' "a.txt"}'),
                            )
                        ],
                    ),
                    finish_reason="tool_calls",
                )
            ],
            usage=SimpleNamespace(prompt_tokens=1000, completion_tokens=500),
        ),
    ]

    async def _create(**kwargs: object) -> _AsyncChunkStream:
        return _AsyncChunkStream(chunks)

    client = MagicMock()
    client.chat.completions.create = _create
    provider = OpenAICompatibleProvider(model="gpt-4o-mini", client=client)

    events: list[BaseModel] = []
    bus = EventBus()

    # 收集总线事件以便断言
    async def _collect(ev: BaseModel) -> None:
        events.append(ev)

    bus.subscribe(_collect)
    resp = await provider.chat(
        messages=[{"role": "user", "content": "read a.txt"}],
        tool_schemas=[],
        bus=bus,
        run_id="r-oai",
    )

    assert resp.stop_reason == "tool_use"
    assert resp.text == "Hi "
    assert len(resp.tool_calls) == 1
    assert resp.tool_calls[0].id == "call_abc"
    assert resp.tool_calls[0].name == "read_file"
    assert resp.tool_calls[0].input == {"path": "a.txt"}
    assert resp.usage is not None and resp.usage.input_tokens == 1000
    assert any(isinstance(e, LlmModelSelectedEvent) for e in events)
    assert any(isinstance(e, LlmTokenEvent) and e.token == "Hi " for e in events)
    usage_events = [e for e in events if isinstance(e, LlmUsageEvent)]
    assert len(usage_events) == 1
    assert usage_events[0].cost_usd > 0


# 功能：验证 OpenAICompatibleProvider 在首分片前发生瞬时网络断开时自动退避重试成功
# 设计：模拟首次 create() 抛出 httpx.RemoteProtocolError，第二次返回正常文本流并忽略 sleep
async def test_openai_provider_retries_on_transient_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    async def _no_sleep(_sec: float) -> None:
        return None

    monkeypatch.setattr("shorekeeper.core.llm.openai_provider.asyncio.sleep", _no_sleep)

    async def _create(**kwargs: object) -> _AsyncChunkStream:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.RemoteProtocolError("reset")
        return _AsyncChunkStream([
            SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content="Recovered", tool_calls=None), finish_reason="stop")],
                usage=None,
            )
        ])

    client = MagicMock()
    client.chat.completions.create = _create
    provider = OpenAICompatibleProvider(model="gpt-4o-mini", client=client)
    resp = await provider.chat(
        messages=[{"role": "user", "content": "ping"}],
        tool_schemas=[],
        bus=EventBus(),
        run_id="r-retry",
    )
    assert calls == 2
    assert resp.stop_reason == "end_turn"
    assert resp.text == "Recovered"
