from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from shorekeeper.core.access import AccessStore
from shorekeeper.core.citation_verifier import CitationVerifier, extract_citations
from shorekeeper.core.compact.budget import estimate_tokens, offload_old_tool_results
from shorekeeper.core.config import get_config
from shorekeeper.core.dreaming.pipeline import parse_suggestions_tolerant
from shorekeeper.core.dreaming.worker import DreamingWorker
from shorekeeper.core.events.bus import EventBus
from shorekeeper.core.evidence import EvidenceRun
from shorekeeper.core.llm.types import LlmResponse, ToolCallBlock, UsageStats
from shorekeeper.core.loop import AgentLoop
from shorekeeper.core.memory.base import MemorySource, WriteGateInput, check_write_gate
from shorekeeper.core.memory.manager import MemoryManager
from shorekeeper.core.rag.pipeline import RAGPipeline
from shorekeeper.core.retrieval.base import IndexUnavailable
from shorekeeper.core.retrieval.embedding import HttpEmbeddingClient
from shorekeeper.core.retrieval.hybrid import HybridRetriever, QueryRewriter
from shorekeeper.core.retrieval.rerank import HttpRerankerClient
from shorekeeper.core.session.state import SessionStateStore
from shorekeeper.core.session.store import SessionStore
from shorekeeper.core.storage.sqlite_store import SQLiteStore
from shorekeeper.core.tools.base import BaseTool, ToolResult
from shorekeeper.core.tools.guard import ToolRuntimeGuard, wrap_empty_result
from shorekeeper.core.tools.invocation import invoke_tool
from shorekeeper.core.tools.registry import ToolRegistry


# 功能：验证 Config 支持 [retrieval] 小节和环境变量覆盖且保持 TOML 校验。
# 设计：临时目录写 TOML 和 .env，断言外部 API 配置被正确加载。
def test_retrieval_config_from_toml_and_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    toml_path = tmp_path / "shorekeeper.toml"
    toml_path.write_text(
        '[retrieval]\nembedding_api_url = "https://emb.example/v1/embeddings"\n'
        'embedding_model = "text-emb"\nrerank_api_url = "https://rerank.example/v1/rerank"\n'
        'rerank_model = "reranker"\nevidence_max_hits = 12\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SK_CONFIG", str(toml_path))
    monkeypatch.setenv("SK_EMBEDDING_API_KEY", "secret-key")
    cfg = get_config()
    assert cfg.retrieval.embedding_api_url == "https://emb.example/v1/embeddings"
    assert cfg.retrieval.embedding_api_key == "secret-key"
    assert cfg.retrieval.rerank_model == "reranker"
    assert cfg.retrieval.evidence_max_hits == 12


# 功能：验证四项写入门禁与分级确认（直写可撤销、冲突与程序性规则待审）。
# 设计：分别测试临时文本、凭证、未确认项和合法语义/情景/程序性规则的处理路径。
def test_write_gate_and_分级_memory_management(tmp_path: Path) -> None:
    assert not check_write_gate(WriteGateInput(text="临时调试 log", confirmed=True)).allowed
    assert not check_write_gate(WriteGateInput(text="sk-ant-api03-1234567890abcdef", confirmed=True)).allowed
    assert not check_write_gate(WriteGateInput(text="使用 pytest", confirmed=False)).allowed

    db = SQLiteStore(tmp_path / "data.db")
    mgr = MemoryManager(db, HybridRetriever(db, tmp_path / "chroma"))
    d1, rec = mgr.remember("proj", "项目使用 SQLite 保存记忆", confirmed=True)
    assert d1.allowed and not d1.requires_review
    assert hasattr(rec, "memory_id")
    audits = mgr.list_audit_log("proj")
    assert len(audits) == 1
    mgr.undo_audit("proj", audits[0].audit_id)
    assert db.keyword_search(("proj",), "memory", "SQLite", 5) == []

    d2, sid = mgr.remember("proj", "改用 DuckDB", is_conflict=True, confirmed=True)
    assert d2.allowed and d2.requires_review and isinstance(sid, str)
    assert len(mgr.list_suggestions("proj")) == 1


# 功能：验证情景、语义 Profile、程序性规则与衰减遗忘及核心上下文构建。
# 设计：写入三类记忆并执行检索与低价值遗忘，断言核心注入只包含精简索引。
def test_three_long_term_memories_and_forgetting(tmp_path: Path) -> None:
    db = SQLiteStore(tmp_path / "data.db")
    mgr = MemoryManager(db, HybridRetriever(db, tmp_path / "chroma"))
    access = AccessStore(db).configure("s1", "proj", "rec", True, False, False)

    mgr.semantic.upsert_profile("proj", {"lang": "zh-CN", "pkg": "uv"})
    mgr.procedural.save_rule("proj", "测试规范", "修改核心模块", "运行 mypy 和 pytest")
    mgr.episodic.record_episode(
        "proj", "修复 Windows 路径越界", problem="符号链接读取", outcome="success", lesson="调用 resolve()",
    )
    low = mgr.semantic.save_note("proj", "很早以前的低重要度旧记录", "fact", importance=0.1)
    with db.write() as conn:
        conn.execute(
            "UPDATE memory_meta SET last_accessed_at = '2020-01-01T00:00:00+00:00' WHERE memory_id = ?",
            (low.memory_id,),
        )
    retired = mgr.apply_forgetting("proj", stale_days=30, min_importance=0.3)
    assert low.memory_id in retired
    assert db.keyword_search(("proj",), "memory", "低重要度", 5) == []

    core = mgr.build_core_context(access)
    assert "Profile:proj" in core
    assert "测试规范" in core
    assert len(mgr.search_episodes(access, "符号链接")) == 1


# 功能：验证结构化 SessionState、非破坏性压缩检查点与 Dreaming 单条容错及死信控制。
# 设计：操作 state.json、追加 thread.jsonl 并写检查点、解析含坏条目的建议列表及触发 3 次失败。
def test_session_state_checkpoint_and_dreaming_resilience(tmp_path: Path) -> None:
    state = SessionStateStore(tmp_path / "sessions")
    state.upsert("s1", "goal", "重构记忆")
    state.upsert("s1", "todos", "写测试", key="t1")
    state.delete("s1", "todos", key="t1")
    assert "重构记忆" in state.render_prompt("s1")
    assert "写测试" not in state.render_prompt("s1")

    sstore = SessionStore(tmp_path / "sessions")
    sstore.append_message("s1", "user", "msg-1")
    sstore.append_message("s1", "assistant", "reply-1")
    sstore.write_compaction_checkpoint("s1", [{"role": "user", "content": "sum"}], 2)
    sstore.append_message("s1", "user", "msg-2")
    assert len(sstore.read_history("s1")) == 3
    assert [m["content"] for m in sstore.read_messages("s1")] == ["sum", "msg-2"]

    assert estimate_tokens("中文文本测试") > 2
    offloaded = offload_old_tool_results(
        [
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a", "content": "X" * 2000}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "b", "content": "ok"}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c", "content": "ok"}]},
        ],
        keep_recent_turns=2,
        max_chars=1600,
    )
    assert "offloaded" in offloaded[0]["content"][0]["content"]

    raw_json = json.dumps([
        {
            "operation": "create", "text": "合法建议", "category": "fact",
            "reason": "明确决定", "source_ids": ["r1:user"], "targets": [],
        },
        {
            "operation": "create", "text": "越界建议", "category": "fact",
            "reason": "非法来源", "source_ids": ["unknown:user"], "targets": [],
        },
    ])
    drafts = parse_suggestions_tolerant(raw_json, "dream", {"r1:user": MemorySource(text="hi")}, {})
    assert len(drafts) == 1 and drafts[0].text == "合法建议"

    db = SQLiteStore(tmp_path / "worker.db")
    worker = DreamingWorker(db, None, "rec", set[str]().__contains__)
    worker.configure("p1", enabled=True, recipient="rec")
    ver = worker.snapshot("p1")
    assert ver is not None
    worker.enqueue("p1", "s1", "run1", ver, "用户消息", "助手回复")
    job = worker._claim()
    assert job is not None
    for _ in range(3):
        worker._release(job, error="RuntimeError")
    with db.connection() as conn:
        status, retries = conn.execute(
            "SELECT extract_status, retry_count FROM memory_worker_turns WHERE run_id = 'run1'"
        ).fetchone()
    assert (status, retries) == ("dead_letter", 3)


# 功能：验证外部 Embedding/Rerank API 混合重排检索与 fail-fast 报错。
# 设计：使用 httpx MockTransport 提供确定性向量和重排分数，随后验证错误码直接抛 IndexUnavailable。
def test_external_api_hybrid_rerank_and_fail_fast(tmp_path: Path) -> None:
    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/embeddings"):
            payload = json.loads(req.content.decode("utf-8"))
            data = [
                {
                    "index": idx,
                    "embedding": [1.0 if "canary" in t.lower() else 0.1, 0.5, 0.2],
                }
                for idx, t in enumerate(payload["input"])
            ]
            return httpx.Response(200, json={"data": data})
        if req.url.path.endswith("/rerank"):
            payload = json.loads(req.content.decode("utf-8"))
            docs = payload["documents"]
            scored = [
                {"index": idx, "relevance_score": 0.95 if "canary" in d.lower() else 0.2}
                for idx, d in enumerate(docs)
            ]
            scored.sort(key=lambda x: x["relevance_score"], reverse=True)
            return httpx.Response(200, json={"results": scored[: payload["top_n"]]})
        return httpx.Response(500)

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    db = SQLiteStore(tmp_path / "rag.db")
    retriever = HybridRetriever(
        db,
        tmp_path / "chroma",
        embedding=HttpEmbeddingClient("https://api.test/embeddings", "k", "m", client=client),
        reranker=HttpRerankerClient("https://api.test/rerank", "k", "r", client=client),
        rewriter=QueryRewriter(),
    )
    rag = RAGPipeline(db, retriever)
    doc = tmp_path / "release.md"
    doc.write_text("# 流程\n采用 canary 灰度策略。\n", encoding="utf-8")
    rag.ingest("alpha", doc, project_root=tmp_path)
    hits = rag.search({"alpha"}, "如何做 canary 灰度发布", limit=3, mode="smart")
    assert len(hits) == 1 and hits[0].score > 0.9

    bad_client = httpx.Client(
        transport=httpx.MockTransport(lambda _r: httpx.Response(502, text="bad gateway"))
    )
    bad_emb = HttpEmbeddingClient("https://api.test/embeddings", "k", "m", client=bad_client)
    with pytest.raises(IndexUnavailable, match="调用失败"):
        bad_emb.encode(["hello"])


# 功能：验证工具守卫（确定性错误0重试、重复拦截、空结果）与引用自我修正。
# 设计：构造确定性失败桩工具和先输出越界 [E9] 再修正为 [E1] 的 Provider 桩。
async def test_guard_and_citation_self_repair(tmp_path: Path) -> None:
    calls = {"n": 0}

    class _MissingTool(BaseTool):
        name = "missing_tool"
        description = "raises FileNotFoundError"
        input_schema: dict[str, object] = {"type": "object", "properties": {}}

        async def invoke(self, params: dict[str, object]) -> ToolResult:
            calls["n"] += 1
            raise FileNotFoundError("no such file")

    reg = ToolRegistry()
    reg.register(_MissingTool())
    guard = ToolRuntimeGuard()
    res = await invoke_tool(
        reg, ToolCallBlock(id="1", name="missing_tool", input={}), EventBus(), "r1", guard=guard,
    )
    assert res.is_error and res.error_type == "not_found" and calls["n"] == 1
    assert wrap_empty_result("k", "all_duplicates", detail="E1").status == "all_duplicates"

    assert extract_citations("见 [E1]，跳过 `arr[9]`") == [("E1", 1)]
    verifier = CitationVerifier()
    assert (await verifier.verify("见 [E9]", [])).ok is False

    db = SQLiteStore(tmp_path / "loop.db")
    retriever = HybridRetriever(db, tmp_path / "chroma")
    rag = RAGPipeline(db, retriever)
    doc = tmp_path / "spec.txt"
    doc.write_text("超时配置为 45 秒。\n", encoding="utf-8")
    rag.ingest("alpha", doc, project_root=tmp_path)
    access_store = AccessStore(db)
    grant = access_store.configure("s1", "alpha", "rec", True, False, False)
    evidence = EvidenceRun(MemoryManager(db, retriever), rag, access_store, "s1", "alpha", "rec", grant)

    from shorekeeper.core.context import ExecutionContext
    from shorekeeper.core.tools.builtin.rag_tool import KnowledgeSearchTool

    class _StubLLM:
        def __init__(self) -> None:
            self.resps = iter([
                LlmResponse(
                    stop_reason="tool_use",
                    tool_calls=[ToolCallBlock(id="t1", name="knowledge_search", input={"query": "超时"})],
                    usage=UsageStats(10, 10),
                ),
                LlmResponse(stop_reason="end_turn", text="超时是 45 秒 [E9]。", usage=UsageStats(10, 10)),
                LlmResponse(stop_reason="end_turn", text="超时是 45 秒 [E1]。", usage=UsageStats(10, 10)),
            ])

        async def chat(self, *args: object, **kwargs: object) -> LlmResponse:
            return next(self.resps)

    loop_reg = ToolRegistry()
    loop_reg.register(KnowledgeSearchTool(evidence))
    loop = AgentLoop(_StubLLM(), loop_reg, EventBus(), evidence=evidence)  # type: ignore[arg-type]
    ctx = ExecutionContext(run_id="r1", goal="查超时", max_steps=5)
    await loop.run(ctx)
    assert ctx.status == "success" and "[E1]" in ctx.result
