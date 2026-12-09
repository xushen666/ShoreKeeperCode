from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio

from shorekeeper.core.config import get_config
from shorekeeper.core.dreaming.pipeline import DREAMING_MAX_OUTPUT_TOKENS
from shorekeeper.core.dreaming.worker import DreamingWorker
from shorekeeper.core.llm.openai_provider import OpenAICompatibleProvider, openai_recipient
from shorekeeper.core.llm.provider import AnthropicProvider, anthropic_recipient
from shorekeeper.core.memory.manager import MemoryManager
from shorekeeper.core.storage.sqlite_store import SQLiteStore


# 使用当前配置打开真实模型客户端，并在测试后关闭连接
@pytest_asyncio.fixture
async def memory_provider(
    request: pytest.FixtureRequest,
) -> AsyncIterator[tuple[AnthropicProvider | OpenAICompatibleProvider, str]]:
    config = get_config()
    provider: AnthropicProvider | OpenAICompatibleProvider
    if getattr(request, "param", "anthropic") == "deepseek":
        key = os.environ.get("DEEPSEEK_API_KEY")
        if not key:
            pytest.skip("需要通过环境变量配置 DEEPSEEK_API_KEY")
        model = "deepseek-flash"
        base_url = "https://api.deepseek.com"
        recipient = openai_recipient(model, base_url)
        provider = OpenAICompatibleProvider(
            model, private=True, max_tokens=DREAMING_MAX_OUTPUT_TOKENS, disable_thinking=True,
            api_key=key, base_url=base_url,
        )
    else:
        if not os.environ.get("ANTHROPIC_API_KEY"):
            pytest.skip("需要通过环境变量配置 ANTHROPIC_API_KEY")
        model = config.llm.default_model
        recipient = anthropic_recipient(model)
        provider = AnthropicProvider(
            model, private=True, max_tokens=DREAMING_MAX_OUTPUT_TOKENS, disable_thinking=True,
        )
    try:
        yield provider, recipient
    finally:
        await provider.close()


@pytest.mark.integration
@pytest.mark.parametrize("memory_provider", ["anthropic", "deepseek"], indirect=True)
# 功能：验证真实模型提取候选，并在到期且项目空闲后整理新经历。
# 设计：使用 Anthropic 和 DeepSeek Chat Completions，以 SQLite 模拟到期并核对审核和重启后的状态。
async def test_real_model_extracts_and_dreams(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    memory_provider: tuple[AnthropicProvider | OpenAICompatibleProvider, str],
) -> None:
    provider, recipient = memory_provider
    store = SQLiteStore(tmp_path / "data.db")
    manager = MemoryManager.for_store(store)
    busy: set[str] = set()
    worker = DreamingWorker(store, provider, recipient, busy.__contains__, memory_manager=manager)
    worker.configure("demo", enabled=True, recipient=recipient)
    version = worker.snapshot("demo")
    assert version is not None
    assert worker.enqueue(
        "demo", "session-one", "run-one", version,
        "For future Redwood demonstrations, I have decided that the project sign color is cobalt.",
    )
    caplog.set_level(logging.INFO, logger="shorekeeper.core.dreaming")
    assert await worker.process_once()
    assert worker.status("demo").error is None, worker.status("demo").error
    assert manager.list_memories("demo") == []
    candidate = next(
        item for item in manager.list_suggestions("demo") if "cobalt" in item.text.lower()
    )
    assert any(source.run_id == "run-one" for source in candidate.sources)
    manager.review_suggestions("demo", [candidate.suggestion_id], True)
    assert len(manager.list_memories("demo", active_only=True)) == 1

    with store.connection() as conn:
        conn.execute("UPDATE memory_worker_settings SET next_dream_at = 1, last_activity = 1")
    busy.add("demo")
    assert not await worker.process_once()
    assert worker.status("demo").next_dream_at == 1
    busy.clear()
    assert not await worker.process_once()

    assert worker.enqueue(
        "demo", "session-two", "run-two", version,
        "I am replacing the prior Redwood demonstrations sign color decision. "
        "From now on I have decided that the sign color is amber, replacing cobalt.",
    )
    with store.connection() as conn:
        conn.execute("UPDATE memory_worker_settings SET next_dream_at = 1, last_activity = 1")
    caplog.clear()
    assert await worker.process_once()
    assert worker.status("demo").error is None, worker.status("demo").error
    assert caplog.text.count("step=1 input_tokens=") == 1
    assert "step=2 input_tokens=" not in caplog.text
    assert "Redwood" not in caplog.text
    with store.connection() as conn:
        assert conn.execute("SELECT sum(dream_done) FROM memory_worker_turns").fetchone()[0] == 2
    after_restart = DreamingWorker(
        store, provider, recipient, busy.__contains__, memory_manager=manager,
    )
    assert after_restart.status("demo").next_dream_at == worker.status("demo").next_dream_at
    correction = next(
        item for item in manager.list_suggestions("demo") if "amber" in item.text.lower()
    )
    assert any(source.run_id == "run-two" for source in correction.sources)
    published = manager.review_suggestions("demo", [correction.suggestion_id], True)
    assert "amber" in published[0].text.lower()


@pytest.mark.integration
# 功能：验证个人自动记忆能用真实模型直接保存和撤销一条明确偏好。
# 设计：发送单句合成原文，核对未进入待审、其他范围为空、审计记录可撤销。
async def test_real_model_automatically_saves_exact_preference(
    tmp_path: Path, memory_provider: tuple[AnthropicProvider | OpenAICompatibleProvider, str],
) -> None:
    provider, recipient = memory_provider
    store = SQLiteStore(tmp_path / "data.db")
    manager = MemoryManager.for_store(store)
    worker = DreamingWorker(
        store, provider, recipient, set[str]().__contains__, memory_manager=manager,
    )
    version = worker.configure("personal", enabled=True, recipient=recipient, mode="automatic").version
    source = "我长期偏好使用简体中文回复。"
    assert worker.enqueue("personal", "personal-session", "run-one", version, source)
    assert await worker.process_once()
    assert worker.status("personal").error is None
    item, = manager.list_memories("personal", active_only=True)
    assert item.text in (source, source[:-1])
    assert item.sources[0].run_id == "run-one"
    assert manager.list_suggestions("personal") == []
    assert manager.list_memories("demo") == []
    change, = manager.list_changes("personal")
    manager.undo_change("personal", change.change_id)
    assert manager.list_memories("personal", active_only=True) == []
