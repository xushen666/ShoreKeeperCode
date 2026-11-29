from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from shorekeeper.cli.commands.trace import summarize_run_trace
from shorekeeper.core.access import AccessStore
from shorekeeper.core.agents.loader import AgentProfileLoader
from shorekeeper.core.bus.commands import PermissionRespondResult
from shorekeeper.core.bus.events import (
    LlmTokenEvent,
    SessionMessageReceivedEvent,
    SubagentStartedEvent,
)
from shorekeeper.core.config import LlmConfig, ShoreKeeperConfig, get_config
from shorekeeper.core.context import ExecutionContext
from shorekeeper.core.dreaming.pipeline import DreamingPipeline
from shorekeeper.core.dreaming.worker import DreamingWorker
from shorekeeper.core.events.bus import EventBus
from shorekeeper.core.knowledge_service import KnowledgeService
from shorekeeper.core.llm.types import LlmResponse, ToolCallBlock, UsageStats
from shorekeeper.core.loop import AgentLoop
from shorekeeper.core.memory.base import MemorySource
from shorekeeper.core.memory.manager import MemoryManager
from shorekeeper.core.permissions.manager import PermissionManager
from shorekeeper.core.rag.document import _code_chunks
from shorekeeper.core.rag.pipeline import RAGPipeline
from shorekeeper.core.retrieval.base import content_hash
from shorekeeper.core.retrieval.hybrid import HybridRetriever
from shorekeeper.core.session.model import Session
from shorekeeper.core.session.store import SessionStore
from shorekeeper.core.storage.sqlite_store import SQLiteStore
from shorekeeper.core.subagent.contracts import SubagentBudget
from shorekeeper.core.subagent.registry import BackgroundTaskRegistry
from shorekeeper.core.subagent.tool import SpawnAgentTool
from shorekeeper.core.tools.builtin.glob_files import GlobFilesTool
from shorekeeper.core.tools.builtin.grep_search import GrepSearchTool
from shorekeeper.core.tools.builtin.list_dir import ListDirTool
from shorekeeper.core.tools.builtin.read_file import ReadFileTool
from shorekeeper.core.tools.registry import ToolRegistry
from shorekeeper.core.trace.record import TraceRecord
from shorekeeper.core.transport.ipc_broadcaster import IpcEventBroadcaster
from shorekeeper.core.workspace_paths import is_sensitive_path
from shorekeeper.tui.panels import MemoryProgressPanel, TasksPanel
from shorekeeper.tui.theme import S_ERROR


@dataclass
class _FakeProvider:
    responses: list[LlmResponse]
    calls: int = 0
    seen_messages: list[list[dict[str, object]]] = field(default_factory=list)

    # 返回预设响应并在调用耗尽时返回空文本结束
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
        del tool_schemas, bus, run_id, step, system
        self.seen_messages.append(list(messages))
        idx = self.calls
        self.calls += 1
        if idx < len(self.responses):
            return self.responses[idx]
        return LlmResponse(stop_reason="end_turn", text="done", usage=UsageStats(10, 5))


# 功能：验证 AC-07 中 llm.router 已移除且 tool_result_keep 不大于 tool_result_limit 的启动校验生效
# 设计：分别校验字段缺失、TOML 拒绝未知 router 键，以及 keep > limit 时 get_config 抛出 SystemExit
def test_ac07_config_removes_router_and_validates_keep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert not hasattr(LlmConfig(), "router")

    bad_router = tmp_path / "router.toml"
    bad_router.write_text('[llm]\nrouter = "rule_based"\n', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SK_CONFIG", str(bad_router))
    with pytest.raises(SystemExit, match="Unknown \\[llm\\] keys: router"):
        get_config()

    bad_comp = tmp_path / "comp.toml"
    bad_comp.write_text(
        "[compaction]\ntool_result_limit = 500\ntool_result_keep = 600\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("SK_CONFIG", str(bad_comp))
    with pytest.raises(SystemExit, match="tool_result_keep"):
        get_config()


# 功能：验证 AC-07 中 SessionStore、KnowledgeService 与 SubagentBudget.default_max_steps 真实生效
# 设计：传入小上限构造三者后检查 read_messages 截断长度、EvidenceRun 参数以及未配步数子代理的实际步数上限
@pytest.mark.asyncio
async def test_ac07_wired_runtime_limits(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions", tool_result_limit=40, tool_result_keep=12)
    sess = Session(
        id="s-limit",
        mode="chat",
        status="active",
        title="limit-test",
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )
    store.write_meta(sess)
    early_use: list[dict[str, Any]] = [
        {"type": "tool_use", "id": "tu-1", "name": "read_file", "input": {}},
    ]
    early_result: list[dict[str, Any]] = [
        {"type": "tool_result", "tool_use_id": "tu-1", "content": "A" * 200},
    ]
    for role, content in [
        ("user", "hi"),
        ("assistant", early_use),
        ("user", early_result),
        ("assistant", "ok1"),
        ("user", "next1"),
        ("assistant", "ok2"),
        ("user", "next2"),
        ("assistant", "ok3"),
        ("user", "next3"),
    ]:
        store.append_message(sess.id, role, content)
    loaded = store.read_messages(sess.id)
    tr_text = loaded[2]["content"][0]["content"]
    assert isinstance(tr_text, str) and len(tr_text) < 120

    db = SQLiteStore(tmp_path / "mem.db")
    retriever = HybridRetriever(db, tmp_path / "chroma", tmp_path / "missing-onnx")
    assert retriever.lexical_only is True
    ks = KnowledgeService(
        MemoryManager.for_store(db),
        RAGPipeline(db, retriever),
        retriever,
        AccessStore(db),
        DreamingWorker(db, None, "openai:gpt-4o-mini", lambda _: False),
        "openai:gpt-4o-mini",
        evidence_max_hits=3,
        evidence_max_bytes=512,
    )
    ev = ks.evidence(sess)
    assert ev is not None
    assert ev._max_hits == 3
    assert ev._max_bytes == 512

    loop_calls = [
        LlmResponse(
            stop_reason="tool_use",
            tool_calls=[ToolCallBlock(id=f"c{i}", name="read_file", input={"path": "a.txt"})],
            usage=UsageStats(10, 5),
        )
        for i in range(6)
    ]
    provider = _FakeProvider(loop_calls)
    tool = SpawnAgentTool(
        provider=provider,
        parent_bus=EventBus(),
        parent_run_id="p-run",
        permission_manager=None,
        max_steps=30,
        task_registry=BackgroundTaskRegistry(),
        runs_dir=tmp_path / "runs",
        session_id=sess.id,
        workspace_root=tmp_path,
        budget=SubagentBudget(default_max_steps=3),
    )
    res = await tool.invoke({"description": "check limit", "prompt": "loop"})
    assert res.is_error is True
    assert provider.calls == 3


# 功能：验证 AC-01 与 AC-02 撤销个人授权后跨工作区迁移保留原有设置，且默认仅暴露三角色
# 设计：手动关闭会话个人授权后绑定工作区校验仍保留撤权；校验 AgentProfileLoader 默认清单不含已停用角色
def test_ac01_ac02_access_preserve_and_triad_roles(tmp_path: Path) -> None:
    db = SQLiteStore(tmp_path / "mem.db")
    access = AccessStore(db)
    access.configure("s1", None, "openai:m1", False, False, False)
    assert access.has_record("s1") is True
    assert access.has_record("s1", "ws-2", "anthropic:m2") is True
    access.migrate_workspace("s1", "ws-2", "openai:m1")
    migrated = access.read("s1", "ws-2", "openai:m1")
    assert migrated.scopes == ()

    names = {p.name for p in AgentProfileLoader(workspace_root=tmp_path).list_all()}
    assert names == {"planner", "executor", "reviewer"}
    assert "explorer" not in names


# 功能：验证 AC-04 超长单行 JSON 切片去重与 Dreaming Step 1 解析带围栏 JSON
# 设计：构造超过块大小的单行 JSON 验证 locator 唯一；在 dream 模式下模拟 ```json 围栏返回确认不崩溃
@pytest.mark.asyncio
async def test_ac04_code_chunks_dedup_and_dreaming_fence(tmp_path: Path) -> None:
    long_json = ('{"k": "' + ("x" * 3200) + '"}\n').encode("utf-8")
    chunks = _code_chunks(long_json, ".json")
    locators = [c.locator for c in chunks]
    assert len(locators) > 1
    assert len(locators) == len(set(locators))

    db = SQLiteStore(tmp_path / "dream.db")
    fenced_obs = "```json\n[]\n```"
    provider = _FakeProvider([LlmResponse(stop_reason="end_turn", text=fenced_obs)])
    pipeline = DreamingPipeline(MemoryManager.for_store(db), provider)
    sources = {
        "r1:user": MemorySource(
            session_id="s1",
            run_id="r1",
            text="hello",
            content_hash=content_hash("hello"),
            locator="用户消息",
        )
    }
    drafts = await pipeline.prepare(
        "project:p1", "job-1", "dream", sources, check_authorized=lambda: None,
    )
    assert drafts == []


# 功能：验证 AC-05 受限子目录跳过、workspace 子目录检索、敏感路径识别及自动压缩保留新消息
# 设计：模拟子目录 iterdir 抛 PermissionError、在 workspace/ 中搜索、检测 .ssh 与触发压缩写 checkpoint
@pytest.mark.asyncio
async def test_ac05_tools_permissions_and_compaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "ok_dir").mkdir()
    (tmp_path / "ok_dir" / "a.py").write_text("x = 1\n", encoding="utf-8")
    locked = tmp_path / "locked_dir"
    locked.mkdir()
    orig_iterdir = Path.iterdir

    # 对指定受限目录模拟 PermissionError，兼容 NTFS/WSL 挂载环境
    def _guarded_iterdir(self_path: Path) -> Any:
        if self_path == locked:
            raise PermissionError("denied")
        return orig_iterdir(self_path)

    monkeypatch.setattr(Path, "iterdir", _guarded_iterdir)
    list_res = await ListDirTool(tmp_path).invoke({"path": ".", "max_depth": 2})
    assert list_res.is_error is False
    assert "ok_dir/" in list_res.content
    assert "[permission denied]" in list_res.content

    ws_sub = tmp_path / "workspace"
    ws_sub.mkdir()
    (ws_sub / "target.py").write_text("TOKEN_MATCH = 42\n", encoding="utf-8")
    glob_res = await GlobFilesTool(tmp_path).invoke({"pattern": "*.py", "path": "workspace"})
    grep_res = await GrepSearchTool(tmp_path).invoke({"pattern": "TOKEN_MATCH", "path": "workspace"})
    assert "target.py" in glob_res.content
    assert "target.py" in grep_res.content

    assert is_sensitive_path(Path(".ssh")) is True
    assert is_sensitive_path(Path(".env.example")) is False

    policy_file = tmp_path / "policy.toml"
    policy_file.write_text('[always]\nbash = "deny"\n', encoding="utf-8")
    pm = PermissionManager(policy_file=policy_file, timeout_s=1.0)

    # 忽略权限请求事件的空异步回调
    async def _noop_emit(_ev: dict[str, Any]) -> None:
        return None

    denied, reason = await pm.check_and_wait(
        "tu-1", "bash", {"command": "ls"}, "s1", _noop_emit, force_ask=True,
    )
    assert denied is False and reason == "auto_deny"

    store = SessionStore(tmp_path / "sess")
    sess = Session(
        id="s-cmp",
        mode="chat",
        status="active",
        title="cmp-test",
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )
    store.write_meta(sess)
    long_tool = "Z" * 1000
    prov = _FakeProvider([
        LlmResponse(
            stop_reason="tool_use",
            tool_calls=[ToolCallBlock(id="t1", name="read_file", input={"path": "big.txt"})],
            usage=UsageStats(200, 10, context_pct=0.95),
        ),
        LlmResponse(
            stop_reason="end_turn",
            text="after compact",
            usage=UsageStats(50, 10, context_pct=0.2),
        ),
    ])
    (tmp_path / "big.txt").write_text(long_tool, encoding="utf-8")

    # 伪造最小压缩器，就地替换模型上下文视图并返回真值以触发检查点落盘
    class _FakeCompactor:
        # 替换上下文消息为两段式摘要并触发主循环检查点写入
        async def compact(self, context: ExecutionContext, provider: Any) -> object:
            del provider
            context.messages[:] = [
                {"role": "user", "content": "[summary]"},
                {"role": "assistant", "content": "summary body"},
            ]
            return True

    reg = ToolRegistry()
    reg.register(ReadFileTool(tmp_path))
    ctx = ExecutionContext(run_id="r-cmp", goal="read big", max_steps=4)
    loop = AgentLoop(
        prov,
        reg,
        EventBus(),
        compactor=_FakeCompactor(),  # type: ignore[arg-type]
        session_store=store,
        session_id=sess.id,
    )
    await loop.run(ctx)
    assert ctx.status == "success"
    assert len(ctx.messages) > 2
    assert (tmp_path / "sess" / sess.id / "compaction_checkpoint.json").exists()
    assert prov.seen_messages[1][-1]["role"] == "user"


# 功能：验证 AC-06 中广播作用域路由、过期审批状态、多轮 Trace 累计以及 TUI 任务和失败态渲染
# 设计：校验 IpcEventBroadcaster session/子运行路由、summarize_run_trace 多轮加总与 Panels 状态色
@pytest.mark.asyncio
async def test_ac06_ipc_scope_trace_and_tui_panels(monkeypatch: pytest.MonkeyPatch) -> None:
    broadcaster = IpcEventBroadcaster()
    broadcaster._track_lineage(
        SessionMessageReceivedEvent(session_id="s-a", content="go", ts="t", run_id="p1").model_dump()
    )
    broadcaster._track_lineage(
        SubagentStartedEvent(run_id="c1", parent_run_id="p1", description="sub", ts="t").model_dump()
    )
    token_ev = LlmTokenEvent(run_id="c1", token="hi", ts="t").model_dump()
    assert broadcaster._matches_scope_event(token_ev, "run:p1")
    assert broadcaster._matches_scope_event(token_ev, "session:s-a")
    assert not broadcaster._matches_scope_event(token_ev, "session:s-other")

    assert PermissionRespondResult(ok=False, status="expired").status == "expired"

    records = [
        TraceRecord(
            ts="2026-01-01T00:00:00Z", direction="CORE", layer="event", kind="event", run_id="r1",
            data={"type": "run.finished", "cost_usd": 0.1},
        ),
        TraceRecord(
            ts="2026-01-01T00:00:01Z", direction="CORE", layer="event", kind="event", run_id="r2",
            data={"type": "run.finished", "cost_usd": 0.25},
        ),
        TraceRecord(
            ts="2026-01-01T00:00:02Z", direction="CORE", layer="event", kind="event", run_id="r2",
            data={
                "type": "llm.usage",
                "input_tokens": 100,
                "cache_read_input_tokens": 50,
                "cache_creation_input_tokens": 10,
                "output_tokens": 40,
            },
        ),
    ]
    summary = summarize_run_trace(records)
    assert summary["cost_usd"] == pytest.approx(0.35)
    assert summary["input_tokens"] == 160
    assert summary["output_tokens"] == 40

    tp = TasksPanel()
    monkeypatch.setattr(tp, "refresh_view", lambda: None)
    tp.on_tool("task_create", {"subject": "do work"}, tool_use_id="u1")
    assert len(tp.tasks) == 1
    assert tp.finish_tool("u1", "task_create", json.dumps({"id": "99", "subject": "done work"}))
    assert tp.tasks[0].task_id == "99"
    tp.on_tool("task_create", {"subject": "bad work"}, tool_use_id="u2")
    assert len(tp.tasks) == 2
    assert tp.finish_tool("u2", "task_create", "boom", is_error=True) is False
    assert len(tp.tasks) == 1

    pp = MemoryProgressPanel()
    captured: list[Any] = []
    monkeypatch.setattr(
        pp,
        "body",
        type("_Body", (), {"update": staticmethod(captured.append)})(),
    )
    pp.start_run("run-123")
    pp.finish_run("failed", 2)
    first_row = captured[-1].renderables[0]
    assert first_row.plain.startswith("失败")
    assert any(span.style == S_ERROR for span in first_row.spans)
    assert ShoreKeeperConfig().agent.max_steps > 0
