"""
End-to-end integration test for the S1 agent pipeline.

Requires a real ANTHROPIC_API_KEY — skipped automatically when absent.
Run explicitly:
    uv run pytest tests/integration/test_run_e2e.py -v
Or with the marker:
    uv run pytest -m integration -v
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest
from dotenv import load_dotenv
from pydantic import BaseModel

from shorekeeper.core.bus.events import ToolCallStartedEvent
from shorekeeper.core.config import ShoreKeeperConfig, get_config
from shorekeeper.core.context import ExecutionContext
from shorekeeper.core.events.bus import EventBus
from shorekeeper.core.llm.factory import create_llm_provider, has_llm_credentials
from shorekeeper.core.loop import AgentLoop
from shorekeeper.core.runner import AgentRunner
from shorekeeper.core.tools.builtin.read_file import ReadFileTool
from shorekeeper.core.tools.guard import CallLoopGuard, ToolRuntimeGuard
from shorekeeper.core.tools.registry import ToolRegistry

# Load project .env so ANTHROPIC_API_KEY is available without going through get_config()
load_dotenv(Path(__file__).parent.parent.parent / ".env", override=False)

pytestmark = pytest.mark.integration


@pytest.fixture()
def sample_file(tmp_path: Path) -> Path:
    f = tmp_path / "sample.txt"
    f.write_text(
        "# Test Document\n\nThe magic number mentioned in this file is 7391.\n",
        encoding="utf-8",
    )
    return f


# 功能：验证完整的端到端 agent 链路：调用真实 LLM → 执行 read_file → 成功完成并写入 events.jsonl
# 设计：使用真实 ANTHROPIC_API_KEY 和真实文件，goal 中指定一个具体的数字（7391）以便断言 LLM 确实读了文件；
#       通过 events.jsonl 的事件序列断言每个关键阶段都被记录，而非只检查 stdout，因为 events.jsonl 是 S1 的核心验收产物
async def test_run_e2e_reads_file_and_succeeds(
    sample_file: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not os.environ.get("ANTHROPIC_API_KEY"):
        pytest.skip("ANTHROPIC_API_KEY not set")

    # ReadFileTool resolves paths relative to CWD — point it at tmp_path
    monkeypatch.chdir(tmp_path)

    goal = (
        "Use the read_file tool to read the file 'sample.txt' "
        "and report the magic number it mentions."
    )
    runs_dir = tmp_path / "runs"

    config = ShoreKeeperConfig()
    config.agent.max_steps = 5

    runner = AgentRunner(config, runs_dir=runs_dir)
    await runner.run(goal)

    # ── events.jsonl must exist ──────────────────────────────────────────────
    jsonl_files = list(runs_dir.rglob("events.jsonl"))
    assert len(jsonl_files) == 1, "expected exactly one events.jsonl"

    events = [
        json.loads(line)
        for line in jsonl_files[0].read_text(encoding="utf-8").splitlines()
        if line
    ]
    types = [e["type"] for e in events]

    # ── event sequence assertions (from §6.4) ────────────────────────────────
    assert types[0] == "run.started"
    assert types[-1] == "run.finished"
    assert "step.started" in types
    assert "tool.call_started" in types
    assert "tool.call_finished" in types
    assert "llm.usage" in types

    # ── run completed successfully ────────────────────────────────────────────
    finished = events[-1]
    assert finished["status"] == "success", (
        f"run finished with status={finished['status']!r}, reason={finished.get('reason')!r}"
    )

    # ── read_file was actually invoked ────────────────────────────────────────
    tool_starts = [e for e in events if e["type"] == "tool.call_started"]
    assert any(e["tool_name"] == "read_file" for e in tool_starts), (
        "expected at least one read_file tool call"
    )

    # ── run_id is consistent across the event stream ─────────────────────────
    run_id = events[0]["run_id"]
    assert all(e["run_id"] == run_id for e in events), "run_id must be the same in every event"

    # ── LLM cache stats are present ──────────────────────────────────────────
    usage_events = [e for e in events if e["type"] == "llm.usage"]
    assert len(usage_events) >= 1
    for ue in usage_events:
        assert "input_tokens" in ue
        assert "output_tokens" in ue
        assert "cache_read_input_tokens" in ue


# 功能：验证显式步数用尽时仍返回来自真实文件的阶段答复。
# 设计：两步预算分别用于读第一个文件和收尾，核对第二个文件未读且结果包含第一个文件的数字。
async def test_run_e2e_summarizes_when_step_limit_is_reached(
    sample_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not os.environ.get("ANTHROPIC_API_KEY"):
        pytest.skip("需要通过环境变量配置 ANTHROPIC_API_KEY")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "other.txt").write_text("The other number is 2684.\n", encoding="utf-8")
    config = ShoreKeeperConfig()
    config.agent.max_steps = 2
    runs_dir = tmp_path / "runs"
    runner = AgentRunner(config, runs_dir=runs_dir)
    outcome = await runner.run_and_capture(
        f"Read {sample_file.name} with read_file first. Wait for its result before requesting "
        "a separate call to read other.txt. Report the number from each file you read.",
        tool_whitelist=["read_file"],
    )

    assert outcome.reason == "exceeded_max_steps"
    assert "7391" in outcome.result
    events_file = next(runs_dir.rglob("events.jsonl"))
    events = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines()]
    reads = [event["params"]["path"] for event in events if event["type"] == "tool.call_started"]
    assert reads == [sample_file.name]
    assert events[-1]["steps"] == 2


# 功能：达到无进展条件后，真实模型只用于收尾，无步数上限的运行也能进入终态。
# 设计：让模型读取不存在的临时文件，使用实际工具错误与事件验证下一步未调用工具。
async def test_run_e2e_finishes_without_progress(tmp_path: Path) -> None:
    config = get_config()
    if not has_llm_credentials(config.llm):
        pytest.skip("需要配置可用模型")
    provider = create_llm_provider(config.llm)
    registry = ToolRegistry()
    registry.register(ReadFileTool(tmp_path))
    bus = EventBus()
    calls: list[ToolCallStartedEvent] = []

    # 记录实际发出的工具调用。
    async def record(event: BaseModel) -> None:
        if isinstance(event, ToolCallStartedEvent):
            calls.append(event)

    bus.subscribe(record)
    context = ExecutionContext(
        run_id="no-progress-e2e",
        goal="Call read_file once on missing-project-s16.txt, then report what you verified.",
        max_steps=None,
    )
    guard = ToolRuntimeGuard(loop_guard=CallLoopGuard(max_no_progress_steps=1))
    try:
        async with asyncio.timeout(60):
            await AgentLoop(provider, registry, bus, guard=guard).run(context)
    finally:
        await provider.close()

    assert [call.params["path"] for call in calls] == ["missing-project-s16.txt"]
    assert context.step == 2
    assert context.reason == "no_progress"
    assert context.result.strip()
