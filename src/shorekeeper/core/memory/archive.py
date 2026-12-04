import sqlite3
from collections.abc import Collection
from datetime import UTC, datetime

from shorekeeper.core.memory.base import MemoryRepresentation, MemoryTarget
from shorekeeper.core.memory.credentials import has_credential
from shorekeeper.core.retrieval.base import EvidenceHit, EvidenceRef, StoreError, content_hash
from shorekeeper.core.storage.sqlite_store import SQLiteStore


# 读取同一范围内的归档主题，并检查请求中的修订。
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
        raise StoreError("主题修订已变化，请重新读取")
    return record


# 删除归档主题及依赖其内容的待审更新。
def _remove(db: sqlite3.Connection, scope: str, representation_id: str) -> None:
    db.execute("DELETE FROM memory_representations WHERE id = ?", (representation_id,))
    db.execute(
        "DELETE FROM memory_suggestions WHERE scope = ? AND "
        "json_extract(payload, '$.representation_target.memory_id') = ?",
        (scope, representation_id),
    )


# 在来源修订变化时撤下旧主题，在来源删除时清除派生正文。
def invalidate_for_note(
    db: sqlite3.Connection, scope: str, memory_id: str, *, deleted: bool = False,
) -> None:
    rows = db.execute(
        "SELECT r.payload FROM memory_representations r JOIN memory_representation_sources s "
        "ON r.id = s.representation_id WHERE r.scope = ? AND s.memory_id = ? "
        "AND (? OR r.status = 'active')", (scope, memory_id, deleted),
    ).fetchall()
    for row in rows:
        record = MemoryRepresentation.model_validate_json(row[0])
        if deleted:
            _remove(db, scope, record.representation_id)
        else:
            _set_status(db, record, "stale")


# 更新归档状态和修订。
def _set_status(
    db: sqlite3.Connection, record: MemoryRepresentation, status: str,
) -> MemoryRepresentation:
    updated = record.model_copy(update={
        "status": status, "revision": record.revision + 1,
        "updated_at": datetime.now(UTC).isoformat(),
    })
    db.execute(
        "UPDATE memory_representations SET status = ?, payload = ? WHERE id = ?",
        (status, updated.model_dump_json(), updated.representation_id),
    )
    return updated


class MemoryArchive:
    # 绑定保存旧主题的共享数据库。
    def __init__(self, database: SQLiteStore) -> None:
        self._db = database

    # 在当前作用域列出可查阅的历史主题。
    def list(self, scope: str) -> list[MemoryRepresentation]:
        with self._db.connection() as db:
            rows = db.execute(
                "SELECT payload FROM memory_representations WHERE scope = ? ORDER BY rowid",
                (scope,),
            ).fetchall()
        return [MemoryRepresentation.model_validate_json(row[0]) for row in rows]

    # 读取当前范围中的历史主题。
    def get(self, scope: str, representation_id: str) -> MemoryRepresentation:
        with self._db.connection() as db:
            return _get(db, scope, representation_id)

    # 返回引用仍有效的归档主题所依赖的记忆标识。
    def active_note_ids(self, scope: str, ref: EvidenceRef) -> set[str]:
        if self.resolve((scope,), ref) is None:
            return set()
        return {item.memory_id for item in self.get(scope, ref.source_id).source_notes}

    # 验证旧主题引用以及仍然有效的原始记忆修订。
    def resolve(self, scopes: Collection[str], ref: EvidenceRef) -> EvidenceHit | None:
        if not scopes or ref.source_kind != "representation" or ref.locator != "派生主题摘要":
            return None
        slots = ",".join("?" for _ in scopes)
        with self._db.connection() as db:
            db.execute("BEGIN")
            row = db.execute(
                "SELECT payload FROM memory_representations WHERE id = ? AND status = 'active' "
                f"AND scope IN ({slots})", (ref.source_id, *scopes),
            ).fetchone()
            if row is None:
                return None
            record = MemoryRepresentation.model_validate_json(row[0])
            if (
                record.revision != ref.revision or content_hash(record.content) != ref.content_hash
                or has_credential(record.content) or has_credential(record.title)
            ):
                return None
            for source in record.source_notes:
                if db.execute(
                    "SELECT 1 FROM active_evidence WHERE source_id = ? AND scope = ? "
                    "AND source_kind = 'memory' AND revision = ? AND digest = ?",
                    (source.memory_id, record.scope, source.revision, source.content_hash),
                ).fetchone() is None:
                    return None
        return EvidenceHit(ref=ref, text=record.content, title=record.title, scope=record.scope)

    # 停用指定修订的归档主题。
    def disable(self, scope: str, target: MemoryTarget) -> MemoryRepresentation:
        with self._db.write() as db:
            return _set_status(db, _get(db, scope, target.memory_id, target.revision), "disabled")

    # 删除指定修订的归档主题。
    def remove(self, scope: str, target: MemoryTarget) -> None:
        with self._db.write() as db:
            record = _get(db, scope, target.memory_id, target.revision)
            _remove(db, scope, record.representation_id)
