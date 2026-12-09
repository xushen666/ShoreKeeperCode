from pathlib import Path

import pytest

from shorekeeper.core.access import SessionAccess
from shorekeeper.core.memory.base import MemorySource, SuggestionDraft
from shorekeeper.core.memory.manager import MemoryManager
from shorekeeper.core.retrieval.base import StoreError
from shorekeeper.core.storage.sqlite_store import SQLiteStore


# 功能：验证统一记忆以作用域、类别及正文识别相同条目。
# 设计：保存两条正文相同但类别不同的记录，重启后检查类别筛选与重复写入。
def test_category_is_part_of_memory_identity(tmp_path: Path) -> None:
    path = tmp_path / "data.db"
    memory = MemoryManager.for_store(SQLiteStore(path))
    rule = memory.save_memory("project", "当前版本使用 SQLite。", "rule")
    goal = memory.save_memory("project", "当前版本使用 SQLite。", "goal")
    recovered = MemoryManager.for_store(SQLiteStore(path))
    assert recovered.list_memories("project", category="rule") == [rule]
    assert recovered.list_memories("project", category="goal") == [goal]
    assert recovered.save_memory("project", rule.text, "rule") == rule
    assert recovered.search(SessionAccess(("project",)), "SQLite", category="goal")[0].ref.source_id == (
        goal.memory_id
    )


# 功能：验证撤销自动新增后旧引用失效，同一来源重复处理时不会重新发布。
# 设计：使用真实写事务提交带来源的候选，撤销后重放候选并核对索引、修订及变更。
def test_undo_automatic_create_suppresses_its_source(tmp_path: Path) -> None:
    db = SQLiteStore(tmp_path / "data.db")
    memory = MemoryManager.for_store(db)
    text = "我长期偏好使用简体中文回复。"
    draft = SuggestionDraft(
        operation="create", category="preference", text=text, reason="明确偏好",
        sources=[MemorySource(session_id="session", run_id="run1", locator="用户消息", text=text)],
    )
    with db.write() as tx:
        saved, = memory.apply_automatic("personal", [draft], connection=tx)
    hit, = db.keyword_search(("personal",), "memory", "简体中文", 2)
    change, = memory.list_changes("personal")
    retired, = memory.undo_change("personal", change.change_id)
    assert (retired.status, retired.revision) == ("disabled", saved.revision + 1)
    assert memory.resolve(SessionAccess(("personal",)), hit.ref) is None
    with db.write() as tx:
        assert memory.apply_automatic("personal", [draft], connection=tx) == []
    assert db.keyword_search(("personal",), "memory", "简体中文", 2) == []
    with pytest.raises(StoreError, match="撤销"):
        memory.undo_change("personal", change.change_id)


@pytest.mark.parametrize("edit_first", [False, True])
# 功能：硬删除后不能从同一轮次重新生成原始记忆。
# 设计：分别删除原文和改写后的条目，重启后验证两条 Dreaming 写入路径以及手工新建。
def test_delete_prevents_replaying_the_original_turn(tmp_path: Path, edit_first: bool) -> None:
    path = tmp_path / "data.db"
    db = SQLiteStore(path)
    memory = MemoryManager.for_store(db)
    text = "当前项目每周五备份数据库。"
    draft = SuggestionDraft(
        operation="create", category="fact", text=text, reason="明确陈述", automation_version=1,
        sources=[MemorySource(session_id="session", run_id="run", locator="用户消息", text=text)],
    )
    with db.write() as tx:
        saved, = memory.apply_automatic("project", [draft], connection=tx)
    if edit_first:
        saved = memory.save_memory(
            "project", "当前项目每周四备份数据库。", "decision",
            memory_id=saved.memory_id, expected_revision=saved.revision,
        )
    memory.delete_memory("project", saved.memory_id, saved.revision)

    db = SQLiteStore(path)
    memory = MemoryManager.for_store(db)
    with db.write() as tx:
        assert memory.apply_automatic("project", [draft], connection=tx) == []
    assert memory.stage_suggestions("project", [draft]) == []
    assert memory.list_memories("project") == []
    restored = memory.save_memory("project", text, "fact")
    assert restored.memory_id != saved.memory_id and restored.text == text


# 功能：验证人工编辑后的条目不会被旧变更覆盖。
# 设计：提交后台记忆后由用户改正文，使用原变更标识尝试撤销。
def test_undo_refuses_after_manual_edit(tmp_path: Path) -> None:
    db = SQLiteStore(tmp_path / "data.db")
    memory = MemoryManager.for_store(db)
    text = "我长期偏好使用简体中文回复。"
    draft = SuggestionDraft(
        operation="create", text=text, category="preference", reason="明确偏好",
        sources=[MemorySource(session_id="session", run_id="run", locator="用户消息", text=text)],
    )
    with db.write() as tx:
        saved, = memory.apply_automatic("personal", [draft], connection=tx)
    change, = memory.list_changes("personal")
    edited = memory.save_memory(
        "personal", "我长期偏好使用繁体中文回复。", "preference",
        memory_id=saved.memory_id, expected_revision=saved.revision,
    )
    with pytest.raises(StoreError, match="修订"):
        memory.undo_change("personal", change.change_id)
    assert memory.get_memory("personal", saved.memory_id) == edited
