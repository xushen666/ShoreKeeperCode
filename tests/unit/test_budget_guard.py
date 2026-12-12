from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from shorekeeper.core.access import AccessStore
from shorekeeper.core.compact.budget import (
    estimate_usage_cost_usd,
    resolve_model_pricing,
)
from shorekeeper.core.config import AgentConfig, ShoreKeeperConfig
from shorekeeper.core.dreaming.worker import DreamingWorker
from shorekeeper.core.events.bus import EventBus
from shorekeeper.core.knowledge_service import KnowledgeService
from shorekeeper.core.llm.types import LlmResponse, ToolCallBlock, UsageStats
from shorekeeper.core.memory.manager import MemoryManager
from shorekeeper.core.rag.pipeline import RAGPipeline
from shorekeeper.core.retrieval.hybrid import HybridRetriever
from shorekeeper.core.runner import AgentRunner
from shorekeeper.core.session.model import Session
from shorekeeper.core.session.store import SessionStore
from shorekeeper.core.session.transcripts import TranscriptMemory
from shorekeeper.core.storage.sqlite_store import SQLiteStore
from shorekeeper.core.subagent.registry import BackgroundTaskRegistry
from shorekeeper.core.subagent.tool import SpawnAgentTool
from shorekeeper.core.tools.builtin.read_file import ReadFileTool
from shorekeeper.core.tools.guard import ToolRuntimeGuard
from shorekeeper.core.tools.invocation import invoke_tool
from shorekeeper.core.tools.registry import ToolRegistry


# 功能：读取新文件可以持续推进，交替重读相同内容会触发无进展判定。
# 设计：通过真实 read_file 连续读取 22 个临时文件，再交替重复末尾两个调用。
async def test_guard_detects_alternating_repeated_file_results(tmp_path: Path) -> None:
    registry = ToolRegistry()
    registry.register(ReadFileTool(tmp_path))
    bus = EventBus()
    guard = ToolRuntimeGuard()
    paths = [f"file-{index}.txt" for index in range(22)]
    for path in paths:
        (tmp_path / path).write_text(path, encoding="utf-8")

    for index, path in enumerate([*paths, *paths[-2:] * 2]):
        result = await invoke_tool(
            registry, ToolCallBlock(id=str(index), name="read_file", input={"path": path}),
            bus, "guard-run", guard=guard,
        )
        assert result.content == path
        assert guard.loop_guard.should_converge() == (index == len(paths) + 3)


# 功能：验证模型定价解析与单步费用被动估算准确性（仅作统计显示，无截断）
# 设计：检查已知前缀、自定义定价与 UsageStats 美元估算公式
def test_model_pricing_and_cost_telemetry() -> None:
    assert resolve_model_pricing("claude-sonnet-4-6") == (3.0, 15.0)
    assert resolve_model_pricing("gpt-4o-mini") == (0.15, 0.6)
    assert resolve_model_pricing("ollama/qwen2.5") == (0.0, 0.0)
    assert resolve_model_pricing("my-local", {"my-local": (1.0, 2.0)}) == (1.0, 2.0)

    usage = UsageStats(
        input_tokens=1_000_000,
        output_tokens=500_000,
        cache_read_input_tokens=0,
        cache_creation_input_tokens=0,
    )
    assert estimate_usage_cost_usd("claude-sonnet-4-6", usage) == pytest.approx(10.5)


# 功能：验证可选 run_timeout_s 超时与不限成本下的长任务放行能力
# 设计：先运行配置了 0.05s 超时的慢速 Provider，再确认默认无预算上限下大用量任务正常完成并累计遥测
async def test_runner_optional_timeout_and_unbounded_usage_telemetry(tmp_path: Path) -> None:
    class _SlowProvider:
        model_name = "claude-sonnet-4-6"

        # 模拟模型挂起直到触发 run_timeout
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
            await asyncio.sleep(0.5)
            return LlmResponse(stop_reason="end_turn", text="done")

    slow_cfg = ShoreKeeperConfig(agent=AgentConfig(run_timeout_s=0.05))
    slow_runner = AgentRunner(slow_cfg, provider=_SlowProvider(), runs_dir=tmp_path / "runs")
    timeout_outcome = await slow_runner.run_and_capture("hang", workspace_root=None)
    assert timeout_outcome.status == "failed"
    assert timeout_outcome.reason == "run_timeout"

    class _LargeTaskProvider:
        model_name = "claude-sonnet-4-6"

        # 发布高用量 LlmUsageEvent，验证无硬性上限截断且被动汇总正确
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
            from shorekeeper.core.bus.events import LlmUsageEvent

            await bus.publish(
                LlmUsageEvent(
                    run_id=run_id,
                    input_tokens=500_000,
                    output_tokens=100_000,
                    cache_read_input_tokens=200_000,
                    cache_creation_input_tokens=0,
                    context_pct=0.5,
                    cost_usd=3.06,
                    ts="2026-11-29T00:00:00Z",
                )
            )
            return LlmResponse(stop_reason="end_turn", text="large task done")

    default_cfg = ShoreKeeperConfig()
    assert default_cfg.agent.run_timeout_s == 0.0
    runner = AgentRunner(default_cfg, provider=_LargeTaskProvider(), runs_dir=tmp_path / "runs2")
    ok_outcome = await runner.run_and_capture("big refactor", workspace_root=None)
    assert ok_outcome.status == "success"
    assert ok_outcome.input_tokens == 700_000
    assert ok_outcome.output_tokens == 100_000
    assert ok_outcome.cost_usd == pytest.approx(3.06)


# 功能：验证新项目默认隔离个人资料，显式授权可开启或撤销个人范围。
# 设计：构造真实 KnowledgeService，分别检查 unassigned/project 默认授权结果与手动关闭后的持久状态
def test_knowledge_service_auto_authorizes_personal_and_project_scopes(tmp_path: Path) -> None:
    sqlite_store = SQLiteStore(tmp_path / "data.db")
    access = AccessStore(sqlite_store)
    retriever = HybridRetriever(sqlite_store, tmp_path / "chroma", tmp_path / "missing-embed")
    sessions = SessionStore(tmp_path / "sessions")
    memory = MemoryManager(sqlite_store, retriever)
    rag = RAGPipeline(sqlite_store, retriever)
    worker = DreamingWorker(sqlite_store, None, "https://api.example.com · m", lambda _: False)
    svc = KnowledgeService(
        memory, rag, retriever, access, worker, "https://api.example.com · m",
        transcripts=TranscriptMemory(sessions, access),
    )

    unassigned = Session("s-free", "chat", "active", "", "2026-11-29T00:00:00Z", "2026-11-29T00:00:00Z")
    free_ev = svc.evidence(unassigned)
    assert free_ev is not None
    assert free_ev.allows_personal is True

    proj = Session(
        "s-proj", "chat", "active", "", "2026-11-29T00:00:00Z", "2026-11-29T00:00:00Z",
        workspace_id="proj-1",
    )
    proj_ev = svc.evidence(proj)
    assert proj_ev is not None
    assert proj_ev.allows_personal is False
    access.configure(proj.id, "proj-1", svc.recipient, project=True, personal=True, important=True)

    # 同一轮撤回个人读取后继续发送项目证据。
    memory.save_memory("proj-1", "项目代号是琥珀灯塔", "preference", important=True)
    memory.save_memory("personal", "个人代号是紫藤", "preference", important=True)
    project_run = svc.evidence(proj)
    assert project_run is not None
    message = [{"role": "user", "content": "代号是什么？"}]
    before = str(project_run.request(message))
    assert "个人代号是紫藤" in before and "项目代号是琥珀灯塔" in before
    access.configure(proj.id, "proj-1", svc.recipient, project=True, personal=False, important=True)
    after = str(project_run.request(message))
    assert "来源已不可用" in after and "个人代号是紫藤" not in after
    assert "项目代号是琥珀灯塔" in after

    # 用户显式撤销后不再自动重新打开
    access.configure("s-free", None, svc.recipient, project=False, personal=False, important=False)
    assert svc.evidence(unassigned) is None


# 功能：验证子 Agent 失败返回 deterministic_error，不会被 invoke_tool 自动重试多次
# 设计：挂载只允许 1 步的子 Agent 并通过 invoke_tool 调用，确认模型仅被调用 1 次且不触发退避重跑
async def test_subagent_failure_is_not_retried_by_invoke_tool(tmp_path: Path) -> None:
    calls = 0

    class _ExhaustingChild:
        model_name = "claude-sonnet-4-6"

        # 总是请求工具从而在 max_steps=1 时失败退出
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
            nonlocal calls
            calls += 1
            return LlmResponse(
                stop_reason="tool_use",
                tool_calls=[ToolCallBlock(id=f"c{calls}", name="read_file", input={"path": "a.txt"})],
            )

    (tmp_path / "a.txt").write_text("ok\n", encoding="utf-8")
    bus = EventBus()
    reg = ToolRegistry()
    reg.register(ReadFileTool(tmp_path))
    reg.register(
        SpawnAgentTool(
            provider=_ExhaustingChild(),
            parent_bus=bus,
            parent_run_id="r-root",
            permission_manager=None,
            max_steps=1,
            task_registry=BackgroundTaskRegistry(),
            runs_dir=tmp_path / "runs",
            session_id="s-sub",
            workspace_root=tmp_path,
        )
    )
    res: Any = await invoke_tool(
        reg,
        ToolCallBlock(
            id="tc-sub",
            name="spawn_agent",
            input={"description": "sub", "prompt": "read a.txt"},
        ),
        bus,
        "r-root",
    )
    assert res.is_error
    assert res.error_type == "deterministic_error"
    assert calls == 1
