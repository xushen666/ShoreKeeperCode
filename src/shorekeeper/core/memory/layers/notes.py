import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from uuid import uuid4

from shorekeeper.core.memory.base import (
    MemoryCategory,
    MemoryRecord,
    MemoryRepresentation,
    MemorySource,
    SuggestionDraft,
    SuggestionRecord,
    checked_text,
)
from shorekeeper.core.memory.layers.representations import (
    invalidate_for_note,
    publish_theme,
    validate_theme,
)
from shorekeeper.core.retrieval.base import StoreError, content_hash
from shorekeeper.core.storage.sqlite_store import SQLiteStore, add_evidence, remove_evidence


# 读取指定作用域的活动或停用笔记。
def _get(db: sqlite3.Connection, scope: str, memory_id: str) -> MemoryRecord:
    row = db.execute(
        "SELECT payload FROM memories WHERE scope = ? AND id = ?", (scope, memory_id),
    ).fetchone()
    if row is None:
        raise StoreError("记忆不存在")
    return MemoryRecord.model_validate_json(row[0])


# 原子写入笔记并刷新活动证据和派生主题状态。
def _put(db: sqlite3.Connection, record: MemoryRecord) -> None:
    db.execute(
        """INSERT INTO memories(id, scope, body_hash, status, updated_at, payload)
        VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET
        body_hash = excluded.body_hash, status = excluded.status,
        updated_at = excluded.updated_at, payload = excluded.payload""",
        (record.memory_id, record.scope, content_hash(record.text), record.status,
         record.updated_at, record.model_dump_json()),
    )
    invalidate_for_note(db, record.scope, record.memory_id)
    remove_evidence(db, record.memory_id)
    if record.status == "active":
        add_evidence(
            db, record.scope, "memory", record.memory_id, record.revision, "记忆正文",
            record.category, record.text,
        )


# 保存手写或经审核的笔记，重复的新增正文复用活动记录。
def _save(
    db: sqlite3.Connection, scope: str, text: str, category: MemoryCategory,
    sources: list[MemorySource], existing: MemoryRecord | None, important: bool,
) -> MemoryRecord:
    text = checked_text(text)
    if existing is None:
        row = db.execute(
            "SELECT payload FROM memories WHERE scope = ? AND body_hash = ? AND status = 'active'",
            (scope, content_hash(text)),
        ).fetchone()
        if row is not None:
            return MemoryRecord.model_validate_json(row[0])
    record = MemoryRecord(
        memory_id=existing.memory_id if existing else f"memory-{uuid4().hex}",
        scope=scope, text=text, category=category, important=important,
        revision=(existing.revision + 1) if existing else 1,
        updated_at=datetime.now(UTC).isoformat(), sources=sources or [MemorySource()],
    )
    _put(db, record)
    return record


# 确认待审目标仍属于同一范围并保持活动修订。
def _targets(db: sqlite3.Connection, scope: str, draft: SuggestionDraft) -> list[MemoryRecord]:
    targets = []
    for target in draft.targets:
        record = _get(db, scope, target.memory_id)
        if record.revision != target.revision or record.status != "active":
            raise StoreError("记忆修订已变化，请重新审核建议")
        targets.append(record)
    return targets


# 在审核事务内执行笔记新建、更新、合并或停用。
def _accept(
    db: sqlite3.Connection, scope: str, draft: SuggestionDraft, edited: str | None,
) -> MemoryRecord:
    targets = _targets(db, scope, draft)
    if draft.operation == "disable" and edited is not None:
        raise StoreError("停用建议无正文可编辑")
    if draft.operation in {"disable", "merge"}:
        retired = targets if draft.operation == "disable" else targets[1:]
        for record in retired:
            record.status = "disabled"
            record.revision += 1
            record.updated_at = datetime.now(UTC).isoformat()
            _put(db, record)
    if draft.operation == "disable":
        return targets[0]
    prior = targets[0] if draft.operation in {"merge", "update"} else None
    return _save(
        db, scope, draft.text if edited is None else edited, draft.category,
        draft.sources, prior, bool(prior and prior.important),
    )


class NoteMemory:
    # 绑定共享数据库，维持笔记与证据更新的事务边界。
    def __init__(self, database: SQLiteStore) -> None:
        self._db = database

    # 列出指定范围内的笔记，按最近修改时间排列。
    def list_memories(
        self, scope: str, *, active_only: bool = False, limit: int | None = None,
    ) -> list[MemoryRecord]:
        with self._db.connection() as db:
            rows = db.execute(
                "SELECT payload FROM memories WHERE scope = ? AND (? = 0 OR status = 'active') "
                "ORDER BY updated_at DESC, id LIMIT ?",
                (scope, active_only, -1 if limit is None else limit),
            ).fetchall()
        return [MemoryRecord.model_validate_json(row[0]) for row in rows]

    # 读取一条本地笔记及来源快照。
    def get_memory(self, scope: str, memory_id: str) -> MemoryRecord:
        with self._db.connection() as db:
            return _get(db, scope, memory_id)

    # 手动发布笔记，编辑时要求当前修订号。
    def save_memory(
        self, scope: str, text: str, category: MemoryCategory, *, memory_id: str | None = None,
        expected_revision: int | None = None, important: bool = False,
        sources: Sequence[MemorySource] | None = None,
    ) -> MemoryRecord:
        with self._db.write() as db:
            existing = _get(db, scope, memory_id) if memory_id else None
            if existing is not None and existing.revision != expected_revision:
                raise StoreError("记忆修订已变化，请重新读取后编辑")
            snapshots = existing.sources if existing else []
            if sources is not None:
                snapshots = list(sources)
            return _save(db, scope, text, category, snapshots, existing, important)

    # 删除笔记、依赖主题及可能保留对应正文的待审建议。
    def delete_memory(self, scope: str, memory_id: str, expected_revision: int) -> None:
        with self._db.write() as db:
            record = _get(db, scope, memory_id)
            if record.revision != expected_revision:
                raise StoreError("记忆修订已变化，请重新读取后删除")
            invalidate_for_note(db, scope, memory_id, deleted=True)
            db.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
            remove_evidence(db, memory_id)
            db.execute(
                """DELETE FROM memory_suggestions WHERE scope = ? AND (
                EXISTS (SELECT 1 FROM json_each(payload, '$.targets')
                        WHERE json_extract(value, '$.memory_id') = ?) OR
                EXISTS (SELECT 1 FROM json_each(payload, '$.source_notes')
                        WHERE json_extract(value, '$.memory_id') = ?))""",
                (scope, memory_id, memory_id),
            )

    # 暂存已验证的建议，允许后台将进度一并提交。
    def add_suggestions(
        self, scope: str, suggestions: Sequence[SuggestionDraft], *,
        connection: sqlite3.Connection | None = None,
    ) -> list[str]:
        if connection is None:
            with self._db.write() as db:
                return self.add_suggestions(scope, suggestions, connection=db)
        added = []
        for draft in suggestions:
            if draft.operation == "theme":
                validate_theme(connection, scope, draft)
            else:
                _targets(connection, scope, draft)
            if draft.operation == "create" and connection.execute(
                "SELECT 1 FROM memories WHERE scope = ? AND body_hash = ? AND status = 'active'",
                (scope, content_hash(draft.text)),
            ).fetchone():
                continue
            # 保持旧笔记建议的序列化字节，复用 S8 审核指纹。
            payload = draft.model_dump_json(exclude=(
                {"title", "source_notes", "representation_target"} if draft.operation != "theme"
                else None
            ))
            digest = content_hash(payload)
            suggestion_id = f"suggestion-{uuid4().hex}"
            row = connection.execute(
                """INSERT OR IGNORE INTO memory_suggestions(id, scope, digest, payload)
                SELECT ?, ?, ?, ? WHERE NOT EXISTS (
                SELECT 1 FROM reviewed_suggestions WHERE scope = ? AND digest = ?)""",
                (suggestion_id, scope, digest, payload, scope, digest),
            )
            if row.rowcount:
                added.append(suggestion_id)
        return added

    # 展示待审建议及用户可以核对的当前笔记。
    def list_suggestions(self, scope: str) -> list[SuggestionRecord]:
        with self._db.connection() as db:
            db.execute("BEGIN")
            rows = db.execute(
                "SELECT id, payload FROM memory_suggestions WHERE scope = ? ORDER BY rowid",
                (scope,),
            ).fetchall()
            suggestions = []
            for row in rows:
                draft = SuggestionDraft.model_validate_json(row["payload"])
                memory_ids = [target.memory_id for target in draft.targets]
                memory_ids.extend(ref.memory_id for ref in draft.source_notes)
                current = [_get(db, scope, memory_id) for memory_id in memory_ids]
                suggestions.append(SuggestionRecord(
                    suggestion_id=row["id"], scope=scope, current=current, **draft.model_dump(),
                ))
            return suggestions

    # 原子审核一批建议，任一过期修订使整批保持待审。
    def review_suggestions(
        self, scope: str, ids: Sequence[str], accept: bool, *, text: str | None = None,
    ) -> list[MemoryRecord | MemoryRepresentation]:
        if text is not None and (len(ids) != 1 or not accept):
            raise StoreError("只能编辑一项待确认建议")
        if len(set(ids)) != len(ids):
            raise StoreError("审核批次包含重复建议")
        results: list[MemoryRecord | MemoryRepresentation] = []
        with self._db.write() as db:
            for suggestion_id in ids:
                row = db.execute(
                    "SELECT * FROM memory_suggestions WHERE scope = ? AND id = ?",
                    (scope, suggestion_id),
                ).fetchone()
                if row is None:
                    raise StoreError("待审建议不存在")
                if accept:
                    draft = SuggestionDraft.model_validate_json(row["payload"])
                    result = (
                        publish_theme(db, scope, draft, text) if draft.operation == "theme"
                        else _accept(db, scope, draft, text)
                    )
                    results.append(result)
                db.execute("INSERT INTO reviewed_suggestions VALUES (?, ?)", (scope, row["digest"]))
                db.execute("DELETE FROM memory_suggestions WHERE id = ?", (suggestion_id,))
        return results

    # 处理单条建议的确认、编辑或拒绝。
    def review_suggestion(
        self, scope: str, suggestion_id: str, accept: bool, *, text: str | None = None,
    ) -> MemoryRecord | MemoryRepresentation | None:
        results = self.review_suggestions(scope, [suggestion_id], accept, text=text)
        return results[0] if results else None
