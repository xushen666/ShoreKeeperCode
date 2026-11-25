import os
from pathlib import Path

import pytest

from kama_claude.core.access import AccessStore, SessionAccess
from kama_claude.core.evidence import EvidenceError, EvidenceRun
from kama_claude.core.memory.manager import MemoryManager
from kama_claude.core.memory.store import (
    MemoryStore,
    MemoryTarget,
    NoteRef,
    StoreError,
    SuggestionDraft,
    content_hash,
)
from kama_claude.core.rag.pipeline import RAGPipeline
from kama_claude.core.retrieval.hybrid import HybridRetriever


# 功能：验证主题经过审核才进入独立检索，且笔记修订会立即移除旧主题证据。
# 设计：用真实 SQLite、FTS5 和待审队列检验发布、修订及重启后的活动证据。
def test_reviewed_theme_expires_when_source_revision_changes(tmp_path: Path) -> None:
    path = tmp_path / "data.db"
    store = MemoryStore(path)
    note = store.save_memory("alpha", "SQLite 保存权威数据", "fact")
    draft = SuggestionDraft.model_validate({
        "operation": "theme", "text": "统一持久化架构", "title": "数据架构",
        "reason": "归纳已确认笔记", "source_notes": [{
            "memory_id": note.memory_id, "revision": note.revision,
            "content_hash": content_hash(note.text),
        }],
    })
    suggestion_id, = store.add_suggestions("alpha", [draft])
    assert not store.keyword_search(("alpha",), "memory", "统一持久化架构", 5)
    representation = store.review_suggestion("alpha", suggestion_id, True)
    assert representation is not None and hasattr(representation, "representation_id")
    assert store.list_memories("alpha") == [note]
    hits = store.keyword_search(("alpha",), "representation", "统一持久化架构", 5)
    hit, = hits
    assert store.resolve(("alpha",), hit.ref) == hit
    assert store.resolve(("beta",), hit.ref) is None
    store.save_memory("alpha", "SQLite 保存原始和派生结构", "fact",
                      memory_id=note.memory_id, expected_revision=note.revision)
    restored = MemoryStore(path)
    assert restored.resolve(("alpha",), hit.ref) is None
    assert not restored.keyword_search(("alpha",), "representation", "统一持久化架构", 5)
    assert restored.index_status("alpha").awaiting_delete == 2
    with pytest.raises(StoreError, match="修订"):
        restored.add_suggestions("alpha", [draft])


# 功能：验证主题来源、目标修订、停用及删除事务。
# 设计：使用真实待审队列审核多个版本，最后删除来源并检查派生正文与待审副本同时清理。
def test_theme_review_and_derivative_removal(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "data.db")
    memory = MemoryManager.for_store(store)
    note = memory.save_memory("alpha", "项目数据以 SQLite 为准", "decision")
    source = NoteRef(memory_id=note.memory_id, revision=note.revision,
                     content_hash=content_hash(note.text))
    draft = SuggestionDraft(operation="theme", text="项目持久化策略", title="存储",
                            reason="关联决定", source_notes=[source])
    with pytest.raises(StoreError, match="不可访问"):
        memory.stage_suggestions("other", [draft])
    first, = memory.stage_suggestions("alpha", [draft])
    initial, = memory.review_suggestions("alpha", [first], True)
    representation, = memory.list_representations("alpha")
    assert initial == representation
    target = MemoryTarget(memory_id=representation.representation_id, revision=1)
    update = draft.model_copy(update={"text": "数据库部署策略", "representation_target": target})
    second, = memory.stage_suggestions("alpha", [update])
    memory.review_suggestions("alpha", [second], True)
    updated, = memory.list_representations("alpha")
    assert updated.representation_id == representation.representation_id
    assert updated.content == "数据库部署策略" and updated.revision == 2
    with pytest.raises(StoreError, match="主题修订"):
        memory.disable_representation("alpha", target)
    memory.disable_representation("alpha", MemoryTarget(memory_id=target.memory_id, revision=2))
    assert not store.keyword_search(("alpha",), "representation", "数据库部署策略", 5)
    pending = update.model_copy(update={
        "representation_target": MemoryTarget(memory_id=target.memory_id, revision=3),
    })
    assert memory.stage_suggestions("alpha", [pending])
    memory.delete_memory("alpha", note.memory_id, note.revision)
    assert not memory.list_representations("alpha")
    assert not memory.list_suggestions("alpha")


# 功能：验证真实混合检索、跨作用域拒绝、重要偏好预加载和派生主题引用失效。
# 设计：固定中英文笔记与主题，以独立会话授权运行真实 ONNX 和 Chroma，检查来源 ID 与引用编号。
async def test_theme_retrieval_and_shared_run_budget(tmp_path: Path) -> None:
    model = os.environ.get("KAMA_EMBEDDING_MODEL")
    if not model:
        pytest.skip("需要本地 multilingual-e5-small 模型")
    store = MemoryStore(tmp_path / "data.db")
    retrieval = HybridRetriever(store, tmp_path / "chroma", Path(model))
    memory = MemoryManager(store, retrieval)
    rag = RAGPipeline(store, retrieval)
    access = AccessStore(store)
    note = memory.save_memory("alpha", "发布审批记录存入 SQLite", "decision")
    preference = memory.save_memory("alpha", "重要发布偏好：工作日执行", "preference", important=True)
    other = memory.save_memory("beta", "outpost-only deployment preference", "preference")
    draft = SuggestionDraft(
        operation="theme", text="Deployment approval records are stored in SQLite.",
        title="Deployment approval architecture", reason="跨语言归纳",
        source_notes=[NoteRef(memory_id=note.memory_id, revision=note.revision,
                              content_hash=content_hash(note.text))],
    )
    suggestion, = memory.stage_suggestions("alpha", [draft])
    grant = access.configure("session-new", "alpha", "recipient", True, False, True)
    theme_query = "Deployment approval architecture"
    assert not memory.search(grant, theme_query, layers=("representations",))
    memory.review_suggestions("alpha", [suggestion], True)
    theme, = memory.list_representations("alpha")
    result, = memory.search(grant, theme_query, layers=("representations",))
    assert result.ref.source_id == theme.representation_id
    assert memory.source_notes(result) == [note]
    assert memory.resolve(SessionAccess(("beta",)), result.ref) is None
    assert all(hit.ref.source_id != other.memory_id for hit in memory.search(grant, "outpost-only"))
    assert not rag.search(grant.scopes, theme_query)
    run = EvidenceRun(memory, rag, access, "session-new", "alpha", "recipient", grant)
    assert preference.text in str(run.request([{"role": "user", "content": theme_query}]))
    response = await run.search("memory", theme_query)
    assert response.numbers == (2,)
    _, citations = run.finish("发布审批 [2]")
    assert citations[0].ref["source_id"] == theme.representation_id
    memory.delete_memory("alpha", note.memory_id, note.revision)
    assert not memory.note_ids(result)
    with pytest.raises(EvidenceError, match="修改或删除"):
        run.finish("发布审批 [2]")
    retrieval.rebuild("alpha")
    assert not memory.search(grant, theme_query, layers=("representations",))


@pytest.mark.parametrize("operation", ["disable", "merge"])
# 功能：验证停用或合并笔记会同步撤下派生主题。
# 设计：分别通过实际审核发布两个操作，检查活动证据和主题状态。
def test_accepted_note_operations_stale_dependent_theme(tmp_path: Path, operation: str) -> None:
    store = MemoryStore(tmp_path / "data.db")
    memory = MemoryManager.for_store(store)
    notes = [memory.save_memory("alpha", text, "fact") for text in ("原始决定", "后继决定")]
    draft = SuggestionDraft(
        operation="theme", text="初始概要", title="主题", reason="归纳",
        source_notes=[NoteRef(memory_id=notes[0].memory_id, revision=1,
                              content_hash=content_hash(notes[0].text))],
    )
    suggestion, = memory.stage_suggestions("alpha", [draft])
    memory.review_suggestions("alpha", [suggestion], True)
    change = SuggestionDraft.model_validate({
        "operation": operation, "text": "合并决定" if operation == "merge" else "",
        "reason": "维护笔记",
        "targets": [
            {"memory_id": note.memory_id, "revision": note.revision}
            for note in (notes if operation == "merge" else notes[:1])
        ],
    })
    suggestion, = memory.stage_suggestions("alpha", [change])
    memory.review_suggestions("alpha", [suggestion], True)
    theme, = memory.list_representations("alpha")
    assert theme.status == "stale"
    assert not store.keyword_search(("alpha",), "representation", "初始概要", 5)


# 功能：确认迟到的向量写入会重新登记已失效向量的清理。
# 设计：在两个真实 SQLite 执行步骤间交错索引批次与笔记删除，模拟两个索引任务的提交次序。
def test_late_index_write_queues_removal_again(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "data.db")
    note = store.save_memory("alpha", "旧证据", "fact")
    additions, _ = store.index_work("alpha", 5)
    vector_id, hit = additions[0]
    store.delete_memory("alpha", note.memory_id, note.revision)
    store.mark_removed([vector_id])
    store.mark_indexed([vector_id], scope="alpha")
    assert store.index_work("alpha", 5) == ([], [vector_id])
    assert store.resolve(("alpha",), hit.ref) is None
