from pathlib import Path

import pytest

from shorekeeper.core.access import SessionAccess
from shorekeeper.core.memory.base import (
    MemoryRecord,
    MemoryRepresentation,
    MemoryTarget,
    NoteRef,
    SuggestionDraft,
)
from shorekeeper.core.memory.manager import MemoryManager
from shorekeeper.core.retrieval.base import EvidenceRef, StoreError, content_hash
from shorekeeper.core.storage.sqlite_store import SQLiteStore


# 建立旧版主题归档与原笔记的依赖关系。
def _archive_theme(store: SQLiteStore, note: MemoryRecord) -> EvidenceRef:
    theme = MemoryRepresentation(
        representation_id="theme-old", scope=note.scope,
        title="原数据架构", content="归纳旧版 SQLite 存储",
        revision=2, updated_at=note.updated_at, source_notes=[
            NoteRef(memory_id=note.memory_id, revision=note.revision, content_hash=content_hash(note.text)),
        ],
    )
    with store.write() as db:
        db.execute(
            "INSERT INTO memory_representations VALUES (?, ?, ?, ?)",
            (theme.representation_id, theme.scope, theme.status, theme.model_dump_json()),
        )
        db.execute(
            "INSERT INTO memory_representation_sources VALUES (?, ?, ?, ?)",
            (theme.representation_id, note.memory_id, note.revision, content_hash(note.text)),
        )
    return EvidenceRef(
        source_kind="representation", source_id=theme.representation_id, revision=theme.revision,
        locator="派生主题摘要", content_hash=content_hash(theme.content),
    )


# 功能：验证归档主题只能按旧引用解析且来源改动会让引用失效。
# 设计：用当前笔记和旧主题共有的词检索，核对只有当前笔记被召回，并检查旧引用失效。
def test_archived_theme_reference_requires_same_scope_and_revision(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "data.db")
    memory = MemoryManager.for_store(store)
    note = memory.save_memory("alpha", "SQLite 保存权威数据", "fact")
    ref = _archive_theme(store, note)
    hit = memory.resolve(SessionAccess(("alpha",)), ref)
    assert hit is not None and memory.source_notes(hit) == [note]
    assert memory.resolve(SessionAccess(("beta",)), ref) is None
    hits = memory.search(SessionAccess(("alpha",)), "SQLite")
    assert [item.ref.source_id for item in hits] == [note.memory_id]
    assert store.keyword_search(("alpha",), "representation", "SQLite", 5) == []

    memory.save_memory("alpha", "SQLite 保存原始和派生结构", "fact",
                       memory_id=note.memory_id, expected_revision=note.revision)
    reopened = MemoryManager.for_store(SQLiteStore(store.path))
    assert reopened.resolve(SessionAccess(("alpha",)), ref) is None
    assert reopened.list_representations("alpha")[0].status == "stale"


# 功能：验证已退役的主题发布路径与归档删除。
# 设计：尝试创建新主题，随后停用旧主题并删除其依赖来源。
def test_archive_removes_legacy_theme_when_source_deleted(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "data.db")
    memory = MemoryManager.for_store(store)
    note = memory.save_memory("alpha", "项目数据以 SQLite 为准", "decision")
    ref = _archive_theme(store, note)
    draft = SuggestionDraft(operation="theme", text="项目资料归纳", reason="旧版请求")
    with pytest.raises(StoreError, match="停止生成"):
        memory.stage_suggestions("alpha", [draft])
    with pytest.raises(StoreError, match="修订"):
        memory.disable_representation("alpha", MemoryTarget(memory_id=ref.source_id, revision=1))
    memory.disable_representation("alpha", MemoryTarget(memory_id=ref.source_id, revision=2))
    assert memory.resolve(SessionAccess(("alpha",)), ref) is None
    memory.delete_memory("alpha", note.memory_id, note.revision)
    assert not memory.list_representations("alpha")


@pytest.mark.parametrize("operation", ["disable", "merge"])
# 功能：验证停用或合并记忆会同步撤下派生旧主题。
# 设计：分别通过真实审核应用两个操作，核对归档主题与活动记忆。
def test_accepted_note_operations_stale_dependent_theme(tmp_path: Path, operation: str) -> None:
    store = SQLiteStore(tmp_path / "data.db")
    memory = MemoryManager.for_store(store)
    first = memory.save_memory("alpha", "原始决定", "fact")
    other = memory.save_memory("alpha", "后继决定", "fact")
    ref = _archive_theme(store, first)
    draft = SuggestionDraft.model_validate({
        "operation": operation, "text": "合并决定" if operation == "merge" else "",
        "reason": "维护长期记忆",
        "targets": [
            {"memory_id": note.memory_id, "revision": note.revision}
            for note in ([first, other] if operation == "merge" else [first])
        ],
    })
    suggestion, = memory.stage_suggestions("alpha", [draft])
    memory.review_suggestions("alpha", [suggestion], True)
    assert memory.list_representations("alpha")[0].status == "stale"
    assert memory.resolve(SessionAccess(("alpha",)), ref) is None
    change, = memory.list_changes("alpha")
    restored = memory.undo_change("alpha", change.change_id)
    assert all(note.status == "active" and note.revision == 3 for note in restored)
    assert memory.resolve(SessionAccess(("alpha",)), ref) is None


# 功能：确认迟到的向量写入会重新登记已失效向量的清理。
# 设计：在两个真实 SQLite 执行步骤间交错索引批次与记录删除，核对最终权威记录。
def test_late_index_write_queues_removal_again(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "data.db")
    memory = MemoryManager.for_store(store)
    note = memory.save_memory("alpha", "旧证据", "fact")
    additions, _ = store.index_work("alpha", 5)
    vector_id, hit = additions[0]
    memory.delete_memory("alpha", note.memory_id, note.revision)
    store.mark_removed([vector_id])
    store.mark_indexed([vector_id], scope="alpha")
    assert store.index_work("alpha", 5) == ([], [vector_id])
    assert store.resolve(("alpha",), hit.ref) is None
