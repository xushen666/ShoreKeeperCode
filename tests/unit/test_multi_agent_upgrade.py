from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest

from shorekeeper.core.access import AccessStore
from shorekeeper.core.agents.loader import AgentProfileLoader
from shorekeeper.core.events.bus import EventBus
from shorekeeper.core.evidence import EvidenceRun
from shorekeeper.core.llm.types import LlmResponse, ToolCallBlock, UsageStats
from shorekeeper.core.memory.manager import MemoryManager
from shorekeeper.core.rag.pipeline import RAGPipeline
from shorekeeper.core.retrieval.embedding import HttpEmbeddingClient
from shorekeeper.core.retrieval.hybrid import HybridRetriever
from shorekeeper.core.storage.sqlite_store import SQLiteStore
from shorekeeper.core.subagent.contracts import (
    ReviewOutput,
    SubagentBudget,
    parse_structured_output,
)
from shorekeeper.core.subagent.orchestrator import MultiAgentOrchestrator
from shorekeeper.core.subagent.registry import BackgroundTaskRegistry
from shorekeeper.core.subagent.router import recommend_execution_mode
from shorekeeper.core.subagent.tool import AgentResultTool, SpawnAgentTool
from shorekeeper.core.tools.base import BaseTool, ToolResult
from shorekeeper.core.tools.registry import ToolRegistry


# 创建返回固定文本的轻量假模型提供者
class _TextProvider:
    # 初始化假模型响应与调用记录
    def __init__(self, text: str = "ok") -> None:
        self.text = text
        self.calls: list[dict[str, Any]] = []
        self.closed = False

    # 记录输入消息与工具列表并返回固定响应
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
        self.calls.append({
            "messages": messages,
            "tool_names": [s["name"] for s in tool_schemas],
            "system": system,
        })
        return LlmResponse(
            stop_reason="end_turn",
            tool_calls=[],
            text=self.text,
            usage=UsageStats(10, 5, 0, 0, 0.01),
        )

    # 标记客户端已关闭，用于验证临时 provider 生命周期清理
    async def close(self) -> None:
        self.closed = True


# 创建模拟只读工具用于验证 ToolRegistry 禁止名单
class _DummyTool(BaseTool):
    name = "dummy_tool"
    description = "dummy"
    input_schema = {"type": "object", "properties": {}}

    # 执行空工具调用
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        return ToolResult(content="ok")


# 功能：ToolRegistry 在未设白名单时也应严格执行 disallowed_tools 黑名单
# 设计：构造 allowed_tools=None 但 disallowed_tools=["dummy_tool"] 的注册表，确认工具被拦截
def test_registry_enforces_disallowed_tools() -> None:
    reg = ToolRegistry(None, disallowed_tools=["dummy_tool"])
    reg.register(_DummyTool())
    assert reg.get("dummy_tool") is None


# 功能：SpawnAgentTool 应动态发现项目自定义角色，并拦截未知角色名
# 设计：在临时工作区写入 custom_scout.toml，核对 tool.description 包含该角色且未知类型报错
@pytest.mark.asyncio
async def test_dynamic_role_discovery_and_unknown_rejection(tmp_path: Path) -> None:
    agents_dir = tmp_path / ".shorekeeper" / "agents"
    agents_dir.mkdir(parents=True)
    (agents_dir / "custom_scout.toml").write_text(
        '[agent]\ndescription = "定制侦察员"\nsystem_prompt = "查找配置"\n',
        encoding="utf-8",
    )
    tool = SpawnAgentTool(
        provider=_TextProvider(),
        parent_bus=EventBus(),
        parent_run_id="p1",
        permission_manager=None,
        max_steps=5,
        task_registry=BackgroundTaskRegistry(),
        runs_dir=tmp_path / "runs",
        session_id="s1",
        workspace_root=tmp_path,
    )
    assert "custom_scout" in tool.description
    assert "定制侦察员" in tool.description

    bad = await tool.invoke({"description": "bad", "prompt": "hi", "subagent_type": "ghost"})
    assert bad.is_error
    assert "Unknown subagent_type" in bad.content


# 功能：自定义角色配置了 model 时按 profile.model 路由并释放临时客户端；未配置时继承父客户端
# 设计：分别测试带 model 的自定义角色与默认空 model 的 planner 角色，验证 provider_factory 调用与关闭行为
@pytest.mark.asyncio
async def test_heterogeneous_model_routing_and_privacy_fallback(tmp_path: Path) -> None:
    created: list[tuple[str, _TextProvider]] = []

    # 根据角色模型名生成可追踪的假客户端
    def _factory(model_name: str) -> _TextProvider:
        p = _TextProvider(f"from {model_name}")
        created.append((model_name, p))
        return p

    agents_dir = tmp_path / ".shorekeeper" / "agents"
    agents_dir.mkdir(parents=True)
    (agents_dir / "fast_planner.toml").write_text(
        '[agent]\ndescription = "定制快规划"\nsystem_prompt = "规划"\nmodel = "fast-model-v1"\n',
        encoding="utf-8",
    )

    parent_provider = _TextProvider("from parent")
    tool = SpawnAgentTool(
        provider=parent_provider,
        parent_bus=EventBus(),
        parent_run_id="p1",
        permission_manager=None,
        max_steps=5,
        task_registry=BackgroundTaskRegistry(),
        runs_dir=tmp_path / "runs",
        session_id="s1",
        workspace_root=tmp_path,
        provider_factory=_factory,
    )
    res = await tool.invoke({
        "description": "scan code",
        "prompt": "locate symbols",
        "subagent_type": "fast_planner",
    })
    assert not res.is_error
    assert "from fast-model-v1" in res.content
    assert created[0][0] == "fast-model-v1"
    assert created[0][1].closed is True

    # 内建角色默认继承父级已配置模型与 Provider
    res_inherit = await tool.invoke({
        "description": "inherit plan",
        "prompt": "plan task",
        "subagent_type": "planner",
    })
    assert not res_inherit.is_error
    assert "from parent" in res_inherit.content
    assert len(created) == 1


# 功能：researcher 角色在授权证据下仅获得只读知识工具，绝不获得写入工具
# 设计：构造真实 SQLite + AccessStore + EvidenceRun，检查 researcher 子注册表的工具列表
def test_researcher_gets_readonly_knowledge_tools_only(tmp_path: Path) -> None:
    sqlite = SQLiteStore(tmp_path / "shorekeeper.db")
    access = AccessStore(sqlite)
    recipient = "https://api.anthropic.com · claude-sonnet-4-6"
    grant = access.configure("sess-1", None, recipient, project=False, personal=True, important=False)
    retriever = HybridRetriever(
        sqlite,
        tmp_path / "chroma",
        embedding=HttpEmbeddingClient("http://127.0.0.1:1/v1", "test-key", "test-model"),
    )
    evidence = EvidenceRun(
        MemoryManager(sqlite, retriever),
        RAGPipeline(sqlite, retriever),
        access,
        "sess-1",
        None,
        recipient,
        grant,
    )
    profile = AgentProfileLoader().load("researcher")
    assert profile is not None

    tool = SpawnAgentTool(
        provider=_TextProvider(),
        parent_bus=EventBus(),
        parent_run_id="p1",
        permission_manager=None,
        max_steps=5,
        task_registry=BackgroundTaskRegistry(),
        runs_dir=tmp_path / "runs",
        session_id="sess-1",
        evidence=evidence,
    )
    child_reg = tool._build_child_registry(
        EventBus(), "child-1", profile, child_evidence=evidence
    )
    names = {schema["name"] for schema in child_reg.tool_schemas()}
    assert {"memory_search", "episode_search", "knowledge_search", "document_read_section"} <= names
    assert "memory_remember" not in names
    assert "write_file" not in names
    assert "bash" not in names


# 功能：agent_result 支持批量阻塞等待并并发收集结果，且 SpawnAgentTool 强制执行派生与截断上限
# 设计：派发 2 个延时后台任务验证并发总耗时远小于串行和，并验证第 3 次派生超限及返回文本截断
@pytest.mark.asyncio
async def test_batch_wait_concurrency_spawn_limit_and_truncation(tmp_path: Path) -> None:
    # 模拟耗时 0.08s 并输出超长文本的假 provider
    class _SlowVerboseProvider:
        def __init__(self) -> None:
            self.active = 0
            self.max_active = 0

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
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            await asyncio.sleep(0.08)
            self.active -= 1
            return LlmResponse(
                stop_reason="end_turn",
                tool_calls=[],
                text="X" * 800,
                usage=UsageStats(10, 5, 0, 0, 0.01),
            )

    provider = _SlowVerboseProvider()
    registry = BackgroundTaskRegistry()
    budget = SubagentBudget(max_spawns=2, max_concurrency=2, max_return_chars=250)
    tool = SpawnAgentTool(
        provider=provider,
        parent_bus=EventBus(),
        parent_run_id="p1",
        permission_manager=None,
        max_steps=4,
        task_registry=registry,
        runs_dir=tmp_path / "runs",
        session_id="s1",
        root_goal="原始根目标：定位两个模块",
        budget=budget,
    )

    t0 = time.monotonic()
    r1 = await tool.invoke({"description": "s1", "prompt": "查模块A", "run_in_background": True})
    r2 = await tool.invoke({"description": "s2", "prompt": "查模块B", "run_in_background": True})
    id1 = r1.content.split("run_id=")[1].split(".")[0]
    id2 = r2.content.split("run_id=")[1].split(".")[0]

    # 第 3 次派生应命中 max_spawns=2 硬刹车
    r3 = await tool.invoke({"description": "s3", "prompt": "查模块C"})
    assert r3.is_error
    assert "spawn limit" in r3.content

    waiter = AgentResultTool(registry, max_return_chars=budget.max_return_chars)
    batch = await waiter.invoke({"run_ids": [id1, id2], "wait": True, "timeout_s": 5.0})
    elapsed = time.monotonic() - t0
    assert not batch.is_error
    assert elapsed < 0.5
    assert provider.max_active == 2
    parsed = json.loads(batch.content)
    assert parsed[id1]["status"] == "done"
    assert "Truncated" in parsed[id1]["output"]


# 功能：delegation 时应在子任务提示词顶部锚定原始目标防止任务漂移
# 设计：传入与 prompt 不同的 original_goal，捕获发给子模型的首条 user message
@pytest.mark.asyncio
async def test_original_goal_anchored_against_drift(tmp_path: Path) -> None:
    provider = _TextProvider("ok")
    tool = SpawnAgentTool(
        provider=provider,
        parent_bus=EventBus(),
        parent_run_id="p1",
        permission_manager=None,
        max_steps=4,
        task_registry=BackgroundTaskRegistry(),
        runs_dir=tmp_path / "runs",
        session_id="s1",
        root_goal="只修复登录按钮点击无响应",
    )
    await tool.invoke({"description": "check btn", "prompt": "读取 login.py 第 10-30 行"})
    first_msg = provider.calls[0]["messages"][0]["content"]
    assert "Original User Goal (Do Not Drift)" in first_msg
    assert "只修复登录按钮点击无响应" in first_msg
    assert "读取 login.py 第 10-30 行" in first_msg


# 功能：ReviewOutput 规范化应拦截无阻断项的吹毛求疵打回；编排器应在 2 轮后硬停止
# 设计：构造脚本化假模型分别验证“只有 minor_suggestions 时自动放行”和“持续阻断时最多返工 2 轮并升级人工”
@pytest.mark.asyncio
async def test_orchestrator_anti_nitpick_and_max_review_rounds(tmp_path: Path) -> None:
    # 校验 ReviewOutput validator 本身的行为
    nitpick_only = ReviewOutput(
        passed=False,
        blocking_issues=[],
        minor_suggestions=["变量名可以再优雅一点"],
        next_action="revise",
    )
    assert nitpick_only.passed is True
    assert nitpick_only.next_action == "approve"

    # 测试：第 1 轮返工后第 2 轮仅剩 minor_suggestions 应顺利完成
    responses = [
        '```json\n{"steps": [{"step": "改代码", "expected_output": "完成"}], "stop_criteria": ["pytest pass"]}\n```',
        '```json\n{"completed_steps": ["改代码"], "changed_files": ["a.py"], "verification": "fail"}\n```',
        '```json\n{"passed": false, "blocking_issues": ["缺少边界校验"], "minor_suggestions": [], "next_action": "revise"}\n```',
        '```json\n{"completed_steps": ["补边界校验"], "changed_files": ["a.py"], "verification": "pass"}\n```',
        '```json\n{"passed": false, "blocking_issues": [], "minor_suggestions": ["顺便加注释"], "next_action": "revise"}\n```',
    ]

    # 按顺序吐出预设 JSON 的多轮假 provider
    class _SeqProvider:
        def __init__(self, items: list[str]) -> None:
            self._items = iter(items)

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
            return LlmResponse(
                stop_reason="end_turn",
                tool_calls=[],
                text=next(self._items),
                usage=UsageStats(10, 5, 0, 0, 0.01),
            )

    reg1 = BackgroundTaskRegistry()
    spawn1 = SpawnAgentTool(
        provider=_SeqProvider(responses),
        parent_bus=EventBus(),
        parent_run_id="p1",
        permission_manager=None,
        max_steps=4,
        task_registry=reg1,
        runs_dir=tmp_path / "r1",
        session_id="s1",
    )
    orch1 = MultiAgentOrchestrator(spawn1, reg1, budget=SubagentBudget(max_review_rounds=2))
    out1 = await orch1.run("重构 auth 模块并全面审查", force_multi_agent=True)
    assert out1.status == "completed"
    assert out1.review_rounds == 2
    assert out1.reviews[-1].passed is True

    # 测试：持续存在 blocking_issues 时，严格在 2 轮停止并返回 escalated
    always_fail = [
        '{"steps": [{"step": "改代码"}]}',
        '{"completed_steps": ["尝试1"]}',
        '{"passed": false, "blocking_issues": ["单测仍失败"], "next_action": "revise"}',
        '{"completed_steps": ["尝试2"]}',
        '{"passed": false, "blocking_issues": ["单测仍失败"], "next_action": "revise"}',
    ]
    reg2 = BackgroundTaskRegistry()
    spawn2 = SpawnAgentTool(
        provider=_SeqProvider(always_fail),
        parent_bus=EventBus(),
        parent_run_id="p2",
        permission_manager=None,
        max_steps=4,
        task_registry=reg2,
        runs_dir=tmp_path / "r2",
        session_id="s2",
    )
    orch2 = MultiAgentOrchestrator(spawn2, reg2, budget=SubagentBudget(max_review_rounds=2))
    out2 = await orch2.run("重构 auth 模块", force_multi_agent=True)
    assert out2.status == "escalated"
    assert out2.review_rounds == 2
    assert out2.reason == "max_review_rounds_exhausted"

    # 两次无效结论必须失败；第二次返回有效结论时才能完成。
    for last_response, expected_status in [
        ("审查未结束", "failed"),
        ('{"passed": true, "checked_artifacts": ["a.py"]}', "completed"),
    ]:
        responses = [
            '{"steps": [{"step": "改代码"}]}',
            '{"completed_steps": ["改代码"]}',
            '{"minor_suggestions": ["缺少明确结论"]}',
            last_response,
        ]
        reg3 = BackgroundTaskRegistry()
        spawn3 = SpawnAgentTool(
            provider=_SeqProvider(responses),
            parent_bus=EventBus(),
            parent_run_id="p3",
            permission_manager=None,
            max_steps=4,
            task_registry=reg3,
            runs_dir=tmp_path / expected_status,
            session_id="s3",
        )
        orch3 = MultiAgentOrchestrator(spawn3, reg3, budget=SubagentBudget(max_review_rounds=1))
        out3 = await orch3.run("重构 auth 模块", force_multi_agent=True)
        assert out3.status == expected_status
        assert out3.review_rounds == 1
        if expected_status == "failed":
            assert out3.reason == "reviewer_invalid_output"
            assert not out3.reviews
        else:
            assert out3.reviews[0].checked_artifacts == ["a.py"]


# 功能：单 Agent 与多 Agent 路由器应默认偏向单 Agent，仅在合适信号下升级多 Agent
# 设计：分别传入简单改写、跨文件+知识库排查、全局重构三类目标，核对路由模式与角色列表
def test_single_vs_multi_agent_router() -> None:
    d_simple = recommend_execution_mode("把 README 里的拼写错误改一下")
    assert d_simple.mode == "single_agent"
    assert d_simple.recommended_roles == []

    d_scout = recommend_execution_mode(
        "结合我的性能优化笔记排查多个文件里检索慢的原因",
        file_count_hint=6,
        has_knowledge_base=True,
    )
    assert d_scout.mode == "parallel_scouts"
    assert set(d_scout.recommended_roles) == {"explorer", "researcher"}

    d_plan = recommend_execution_mode("全面重构存储层架构并做安全审查")
    assert d_plan.mode == "plan_execute_review"
    assert d_plan.recommended_roles == ["planner", "executor", "reviewer"]


# 功能：对比验证多智能体上下文隔离能显著降低主会话上下文体积
# 设计：子 Agent 内部先经历长工具输出再返回 60 字摘要，对比单 Agent 直接吞下长文本时的主上下文大小
@pytest.mark.asyncio
async def test_multi_agent_reduces_parent_context_bloat(tmp_path: Path) -> None:
    raw_file_text = "LINE_DATA_" * 300  # 3000 字符的冗长原始文件
    (tmp_path / "big.txt").write_text(raw_file_text, encoding="utf-8")

    # 模拟子 Agent 先调用 read_file 读取 3000 字原文，再精炼返回 40 字结论
    class _ScoutProvider:
        def __init__(self) -> None:
            self._step = 0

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
            self._step += 1
            if self._step == 1:
                return LlmResponse(
                    stop_reason="tool_use",
                    tool_calls=[ToolCallBlock(id="c1", name="read_file", input={"path": "big.txt"})],
                    text="",
                    usage=UsageStats(10, 5, 0, 0, 0.01),
                )
            return LlmResponse(
                stop_reason="end_turn",
                tool_calls=[],
                text="结论：big.txt 包含 300 个 LINE_DATA_ 标记。",
                usage=UsageStats(400, 20, 0, 0, 0.05),
            )

    tool = SpawnAgentTool(
        provider=_ScoutProvider(),
        parent_bus=EventBus(),
        parent_run_id="p1",
        permission_manager=None,
        max_steps=4,
        task_registry=BackgroundTaskRegistry(),
        runs_dir=tmp_path / "runs",
        session_id="s1",
        workspace_root=tmp_path,
    )
    res = await tool.invoke({
        "description": "read big file",
        "prompt": "读取 big.txt 并总结",
        "subagent_type": "planner",
    })
    assert not res.is_error
    assert len(res.content) < len(raw_file_text) / 10
    assert parse_structured_output("review", '{"passed": true}') is not None
