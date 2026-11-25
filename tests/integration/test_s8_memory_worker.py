from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio

from kama_claude.core.config import get_config
from kama_claude.core.dreaming.worker import DreamingWorker
from kama_claude.core.llm.provider import AnthropicProvider, anthropic_recipient
from kama_claude.core.memory.manager import MemoryManager
from kama_claude.core.memory.store import MemoryStore


# 使用当前配置打开真实模型客户端，并在测试后关闭连接
@pytest_asyncio.fixture
async def memory_provider() -> AsyncIterator[tuple[AnthropicProvider, str]]:
    config = get_config()
    if not os.environ.get("ANTHROPIC_API_KEY"):
        pytest.skip("需要通过环境变量配置 ANTHROPIC_API_KEY")
    model = config.llm.default_model
    recipient = anthropic_recipient(model)
    provider = AnthropicProvider(model, private=True, max_tokens=1024)
    try:
        yield provider, recipient
    finally:
        await provider.close()


# 功能：验证真实模型提取候选，并在到期且项目空闲后分析和整理新经历
# 设计：仅发送合成演示数据，以 SQLite 模拟经过一天，核对审核前后和重启后的持久状态
@pytest.mark.integration
async def test_real_model_extracts_and_dreams(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, memory_provider: tuple[AnthropicProvider, str],
) -> None:
    provider, recipient = memory_provider
    model_path = os.environ.get("KAMA_EMBEDDING_MODEL")
    if not model_path:
        pytest.skip("需要 KAMA_EMBEDDING_MODEL 指向本地 Embedding 文件")
    store = MemoryStore(tmp_path / "data.db")
    manager = MemoryManager.for_store(store, model_path=Path(model_path))
    busy: set[str] = set()
    worker = DreamingWorker(store, provider, recipient, busy.__contains__, memory_manager=manager)
    worker.configure("demo", enabled=True, recipient=recipient)
    version = worker.snapshot("demo")
    assert version is not None
    assert worker.enqueue(
        "demo", "session-one", "run-one", version,
        "For future Redwood demonstrations, I have decided that the project sign color is cobalt.",
        "Recorded the Redwood demonstration decision about the sign color.",
    )
    caplog.set_level(logging.INFO, logger="kama_claude.core.dreaming")
    assert await worker.process_once()
    assert worker.status("demo").error is None, worker.status("demo").error
    assert store.list_memories("demo") == []
    candidate = next(item for item in store.list_suggestions("demo") if "cobalt" in item.text.lower())
    assert any(source.run_id == "run-one" for source in candidate.sources)
    store.review_suggestions("demo", [candidate.suggestion_id], True)
    assert len(store.list_memories("demo", active_only=True)) == 1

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
        "Confirmed amber is the active Redwood demonstrations sign color.",
    )
    with store.connection() as conn:
        conn.execute("UPDATE memory_worker_settings SET next_dream_at = 1, last_activity = 1")
    caplog.clear()
    assert await worker.process_once()
    assert worker.status("demo").error is None, worker.status("demo").error
    assert "step=1 input_tokens=" in caplog.text
    assert "step=2 input_tokens=" in caplog.text
    assert "Redwood" not in caplog.text
    with store.connection() as conn:
        assert conn.execute("SELECT sum(dream_done) FROM memory_worker_turns").fetchone()[0] == 2
    after_restart = DreamingWorker(
        store, provider, recipient, busy.__contains__, memory_manager=manager,
    )
    assert after_restart.status("demo").next_dream_at == worker.status("demo").next_dream_at
    correction = next(item for item in store.list_suggestions("demo") if "amber" in item.text.lower())
    assert any(source.run_id == "run-two" for source in correction.sources)
    published = store.review_suggestions("demo", [correction.suggestion_id], True)
    assert "amber" in published[0].text.lower()
