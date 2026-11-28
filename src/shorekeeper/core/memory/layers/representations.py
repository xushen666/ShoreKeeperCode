import sqlite3
from datetime import UTC, datetime
from uuid import uuid4

from shorekeeper.core.memory.base import (
    MemoryRepresentation,
    MemoryTarget,
    SuggestionDraft,
    checked_text,
)
from shorekeeper.core.retrieval.base import EvidenceRef, StoreError
from shorekeeper.core.storage.sqlite_store import SQLiteStore, add_evidence, remove_evidence


# 读取指定作用域的主题，并在管理操作中核对预期修订。
def _get(
    db: sqlite3.Connection, scope: str, representation_id: str, revision: int | None = None,
) -> MemoryRepresentation:
    row = db.execute(
        "SELECT payload FROM memory_representations WHERE scope = ? AND id = ?",
        (scope, representation_id),
    ).fetchone()
    if row is None:
        raise StoreError("主题不存在")
    record = MemoryRepresentation.model_validate_json(row[0])
    if revision is not None and record.revision != revision:
        raise StoreError("主题修订已变化，请重新审核建议")
    return record


# 复核主题建议携带的所有活动笔记修订和正文指纹。
def validate_theme(db: sqlite3.Connection, scope: str, draft: SuggestionDraft) -> None:
    if not draft.source_notes or not draft.title or not draft.title.strip():
        raise StoreError("主题缺少可核验的笔记来源或标题，请重新生成建议")
    if draft.targets:
        raise StoreError("主题来源必须使用含正文指纹的笔记引用")
    for ref in draft.source_notes:
        row = db.execute(
            """SELECT 1 FROM memories WHERE id = ? AND scope = ? AND status = 'active'
            AND body_hash = ? AND json_extract(payload, '$.revision') = ?""",
            (ref.memory_id, scope, ref.content_hash, ref.revision),
        ).fetchone()
        if row is None:
            raise StoreError("主题来源不可访问或其修订已变化，请重新审核建议")
    if draft.representation_target is not None:
        target = draft.representation_target
        _get(db, scope, target.memory_id, target.revision)


# 在审核事务内发布主题正文、笔记依赖及活动证据。
def publish_theme(
    db: sqlite3.Connection, scope: str, draft: SuggestionDraft, edited: str | None,
) -> MemoryRepresentation:
    validate_theme(db, scope, draft)
    title = draft.title
    assert title is not None
    target = draft.representation_target
    prior = _get(db, scope, target.memory_id, target.revision) if target is not None else None
    record = MemoryRepresentation(
        representation_id=prior.representation_id if prior else f"representation-{uuid4().hex}",
        scope=scope, title=title.strip(),
        content=checked_text(draft.text if edited is None else edited),
        source_notes=draft.source_notes, related_ids=prior.related_ids if prior else [],
        revision=prior.revision + 1 if prior else 1, updated_at=datetime.now(UTC).isoformat(),
    )
    db.execute(
        """INSERT INTO memory_representations VALUES (?, ?, ?, ?) ON CONFLICT(id)
        DO UPDATE SET status = excluded.status, payload = excluded.payload""",
        (record.representation_id, scope, record.status, record.model_dump_json()),
    )
    db.execute("DELETE FROM memory_representation_sources WHERE representation_id = ?",
               (record.representation_id,))
    db.executemany(
        "INSERT INTO memory_representation_sources VALUES (?, ?, ?, ?)",
        ((record.representation_id, ref.memory_id, ref.revision, ref.content_hash)
         for ref in record.source_notes),
    )
    remove_evidence(db, record.representation_id)
    add_evidence(db, scope, "representation", record.representation_id, record.revision,
                 "派生主题摘要", record.title, record.content)
    return record


# 在笔记操作的同一事务内撤下派生主题，明确删除笔记时一并清理正文。
def invalidate_for_note(
    db: sqlite3.Connection, scope: str, memory_id: str, *, deleted: bool = False,
) -> None:
    rows = db.execute(
        """SELECT r.payload FROM memory_representations r
        JOIN memory_representation_sources s ON r.id = s.representation_id
        WHERE r.scope = ? AND s.memory_id = ? AND (? OR r.status = 'active')""",
        (scope, memory_id, deleted),
    ).fetchall()
    for row in rows:
        record = MemoryRepresentation.model_validate_json(row[0])
        remove_evidence(db, record.representation_id)
        if deleted:
            _remove_representation(db, scope, record.representation_id)
        else:
            record.status = "stale"
            record.revision += 1
            record.updated_at = datetime.now(UTC).isoformat()
            db.execute("UPDATE memory_representations SET status = ?, payload = ? WHERE id = ?",
                       (record.status, record.model_dump_json(), record.representation_id))
            db.execute(
                "INSERT OR REPLACE INTO memory_stale_queue(representation_id, scope, queued_at) "
                "VALUES (?, ?, ?)",
                (record.representation_id, scope, record.updated_at),
            )


# 删除主题及所有依赖其正文的待审更新。
def _remove_representation(db: sqlite3.Connection, scope: str, representation_id: str) -> None:
    db.execute("DELETE FROM memory_representations WHERE id = ?", (representation_id,))
    db.execute(
        """DELETE FROM memory_suggestions WHERE scope = ? AND
        json_extract(payload, '$.representation_target.memory_id') = ?""",
        (scope, representation_id),
    )


class RepresentationMemory:
    # 绑定与笔记、证据共用的 SQLite 数据库。
    def __init__(self, database: SQLiteStore) -> None:
        self._db = database

    # 列出指定作用域的活动、过期和停用主题。
    def list(self, scope: str) -> list[MemoryRepresentation]:
        with self._db.connection() as db:
            rows = db.execute(
                "SELECT payload FROM memory_representations WHERE scope = ? ORDER BY rowid",
                (scope,),
            ).fetchall()
        return [MemoryRepresentation.model_validate_json(row[0]) for row in rows]

    # 读取主题和底层笔记引用，供本地用户核验。
    def get(self, scope: str, representation_id: str) -> MemoryRepresentation:
        with self._db.connection() as db:
            return _get(db, scope, representation_id)

    # 查询仍有效的主题引用所覆盖的笔记，忽略并发撤下的主题。
    def active_note_ids(self, scope: str, ref: EvidenceRef) -> set[str]:
        with self._db.connection() as db:
            rows = db.execute(
                """SELECT s.memory_id FROM memory_representation_sources s
                JOIN active_evidence e ON s.representation_id = e.source_id
                WHERE e.scope = ? AND e.source_id = ? AND e.source_kind = 'representation'
                AND e.revision = ? AND e.digest = ? AND e.locator = ?""",
                (scope, ref.source_id, ref.revision, ref.content_hash, ref.locator),
            ).fetchall()
        return {row[0] for row in rows}

    # 根据指定修订撤下活动主题，保留待复核的内容。
    def disable(self, scope: str, target: MemoryTarget) -> MemoryRepresentation:
        with self._db.write() as db:
            record = _get(db, scope, target.memory_id, target.revision)
            record.status = "disabled"
            record.revision += 1
            record.updated_at = datetime.now(UTC).isoformat()
            remove_evidence(db, record.representation_id)
            db.execute("UPDATE memory_representations SET status = ?, payload = ? WHERE id = ?",
                       (record.status, record.model_dump_json(), record.representation_id))
            return record

    # 删除指定修订的主题、活动证据及依赖它的待审更新。
    def remove(self, scope: str, target: MemoryTarget) -> None:
        with self._db.write() as db:
            record = _get(db, scope, target.memory_id, target.revision)
            remove_evidence(db, record.representation_id)
            _remove_representation(db, scope, record.representation_id)
