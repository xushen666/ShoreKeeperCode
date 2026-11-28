from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from shorekeeper.core.compact.budget import (
    RunBudgetTracker,
    estimate_usage_cost_usd,
    resolve_model_pricing,
)
from shorekeeper.core.config import BudgetConfig, ShoreKeeperConfig
from shorekeeper.core.context import ExecutionContext
from shorekeeper.core.events.bus import EventBus
from shorekeeper.core.llm.types import LlmResponse, ToolCallBlock, UsageStats
from shorekeeper.core.loop import AgentLoop
from shorekeeper.core.runner import AgentRunner
from shorekeeper.core.session.manager import SessionManager
from shorekeeper.core.session.store import SessionStore
from shorekeeper.core.tools.base import BaseTool, ToolResult
from shorekeeper.core.tools.registry import ToolRegistry


class _EchoTool(BaseTool):
    name = "echo"
    description = "echo text"
    input_schema: dict[str, object] = {
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
    }

    # 返回原始文本用于预算测试
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        return ToolResult(content=str(params.get("text", "")))


# 功能：验证模型定价解析（内置前缀与自定义费率覆盖）和单步费用计算精度
# 设计：检查已知前缀、自定义定价及未知模型回退定价的美元计算值
def test_model_pricing_and_cost_estimation() -> None:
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
    cost = estimate_usage_cost_usd("claude-sonnet-4-6", usage)
    assert cost == pytest.approx(10.5)


# 功能：验证 RunBudgetTracker 在 80% 仅触发一次收敛提示并在 100% 触发运行/会话硬上限
# 设计：分步累加 usage，检验 should_warn() 与 check_exceeded() 的状态迁移
def test_budget_tracker_warn_and_hard_caps() -> None:
    tracker = RunBudgetTracker(
        max_cost_usd=1.0,
        session_max_cost_usd=1.2,
        session_base_cost_usd=0.3,
        max_total_tokens=200_000,
        warn_ratio=0.8,
    )
    tracker.record_usage("claude-sonnet-4-6", UsageStats(input_tokens=50_000, output_tokens=5_000))
    assert tracker.check_exceeded() is None
    assert tracker.should_warn() is False

    # total_tokens = 165_000 >= 0.8 * 200_000 -> warn once
    tracker.record_usage(
        "claude-sonnet-4-6", UsageStats(input_tokens=100_000, output_tokens=10_000)
    )
    assert tracker.should_warn() is True
    assert tracker.should_warn() is False

    # session_total_cost = 0.3 + (0.225 + 0.45 + 0.60) = 1.575 >= session_max_cost_usd (1.2)
    tracker.record_usage("claude-sonnet-4-6", UsageStats(input_tokens=50_000, output_tokens=30_000))
    assert tracker.check_exceeded() == "cost_budget_exceeded"


# 功能：验证 AgentLoop 在 80% 预算时注入收敛提示，触发硬上限时立即熔断且不执行后续工具
# 设计：构造 2 步工具调用流，验证先注入 Budget Warning，第二步超限即标记 token_budget_exceeded
async def test_agent_loop_budget_warning_and_circuit_break() -> None:
    step_calls = 0

    class _Provider:
        model_name = "claude-sonnet-4-6"

        # 按轮次返回不同用量以触发 80% 警告和 100% 硬停
        async def chat(
            self,
            messages: list[dict[str, object]],
            tool_schemas: list[dict[str, object]],
            bus: EventBus,
            run_id: str,
            *,
            step: int = 0,
            system: str | None = None,
        ) -> LlmResponse:
            nonlocal step_calls
            step_calls += 1
            if step_calls == 1:
                return LlmResponse(
                    stop_reason="tool_use",
                    tool_calls=[ToolCallBlock(id="t1", name="echo", input={"text": "ok"})],
                    usage=UsageStats(input_tokens=85, output_tokens=0),
                )
            return LlmResponse(
                stop_reason="tool_use",
                tool_calls=[ToolCallBlock(id="t2", name="echo", input={"text": "should_not_run"})],
                text="stopping",
                usage=UsageStats(input_tokens=20, output_tokens=0),
            )

    reg = ToolRegistry()
    reg.register(_EchoTool())
    tracker = RunBudgetTracker(max_cost_usd=0.0, session_max_cost_usd=0.0, max_total_tokens=100)
    loop = AgentLoop(_Provider(), reg, EventBus(), budget_tracker=tracker)
    ctx = ExecutionContext(
        run_id="r-warn",
        goal="test",
        max_steps=5,
        prefill_messages=[{"role": "user", "content": "start"}],
    )
    await loop.run(ctx)

    assert step_calls == 2
    assert ctx.status == "failed"
    assert ctx.reason == "token_budget_exceeded"
    all_content = str(ctx.messages)
    assert "[Budget Warning]" in all_content
    assert "should_not_run" not in all_content


# 功能：验证 AgentRunner 的 run_timeout_s 总超时与 SessionManager 会话累计成本持久化
# 设计：先运行超时 Provider 检查 run_timeout 终态，再通过 SessionManager 运行正常费用并核对 meta.json
async def test_runner_timeout_and_session_cost_persistence(tmp_path: Path) -> None:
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
        ) -> LlmResponse:
            await asyncio.sleep(0.5)
            return LlmResponse(stop_reason="end_turn", text="done")

    slow_cfg = ShoreKeeperConfig(budget=BudgetConfig(run_timeout_s=0.05))
    slow_runner = AgentRunner(slow_cfg, provider=_SlowProvider(), runs_dir=tmp_path / "runs")
    timeout_outcome = await slow_runner.run_and_capture("hang", workspace_root=None)
    assert timeout_outcome.status == "failed"
    assert timeout_outcome.reason == "run_timeout"

    class _PaidProvider:
        model_name = "claude-sonnet-4-6"

        # 返回可计费的 token 用量与最终答复
        async def chat(
            self,
            messages: list[dict[str, object]],
            tool_schemas: list[dict[str, object]],
            bus: EventBus,
            run_id: str,
            *,
            step: int = 0,
            system: str | None = None,
        ) -> LlmResponse:
            return LlmResponse(
                stop_reason="end_turn",
                text="finished",
                usage=UsageStats(input_tokens=100_000, output_tokens=20_000),
            )

    cfg = ShoreKeeperConfig(budget=BudgetConfig(max_cost_usd=1.0, session_max_cost_usd=0.5))
    store = SessionStore(tmp_path / "sessions")
    bus = EventBus()
    mgr = SessionManager(
        store,
        runner_factory=lambda: AgentRunner(cfg, provider=_PaidProvider(), runs_dir=tmp_path / "r"),
        bus=bus,
    )
    sess = await mgr.create(mode="chat", title="budget test")
    await mgr.send_message(sess.id, "hello")
    loaded = store.read_meta(sess.id)
    assert loaded.spent_cost_usd == pytest.approx(0.6)

    # Second run sees session_base_cost_usd=0.6 >= session_max_cost_usd=0.5 and aborts immediately
    await mgr.send_message(sess.id, "second")
    loaded2 = store.read_meta(sess.id)
    assert loaded2.spent_cost_usd == pytest.approx(0.6)
