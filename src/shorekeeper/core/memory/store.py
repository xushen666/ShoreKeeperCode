import json
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from difflib import SequenceMatcher
from uuid import uuid4

from pydantic import TypeAdapter

from shorekeeper.core.memory.archive import invalidate_for_note
from shorekeeper.core.memory.base import (
    MemoryCategory,
    MemoryChange,
    MemoryRecord,
    MemorySource,
    MemoryStatus,
    MemoryTarget,
    SuggestionDraft,
    SuggestionRecord,
    WriteGateInput,
    check_write_gate,
    checked_text,
)
from shorekeeper.core.memory.credentials import has_credential
from shorekeeper.core.retrieval.base import StoreError, content_hash
from shorekeeper.core.storage.sqlite_store import SQLiteStore, add_evidence, remove_evidence

_RECORDS = TypeAdapter(list[MemoryRecord])
_TARGETS = TypeAdapter(list[MemoryTarget])


# 返回统一格式的操作时间。
def _now() -> str:
    return datetime.now(UTC).isoformat()


# 读取指定作用域的活动或停用笔记。
def _get(db: sqlite3.Connection, scope: str, memory_id: str) -> MemoryRecord:
    row = db.execute(
        "SELECT payload FROM memories WHERE scope = ? AND id = ?", (scope, memory_id),
    ).fetchone()
    if row is None:
        raise StoreError("记忆不存在")
    return MemoryRecord.model_validate_json(row[0])


# 在同一类别中找到正文相同的活动条目。
def _duplicate(
    db: sqlite3.Connection, scope: str, category: MemoryCategory, text: str,
    excluded_ids: Sequence[str] = (),
) -> MemoryRecord | None:
    row = db.execute(
        "SELECT payload FROM memories WHERE scope = ? AND body_hash = ? AND status = 'active' "
        "AND json_extract(payload,'$.category') = ? "
        "AND id NOT IN (SELECT value FROM json_each(?)) ORDER BY id LIMIT 1",
        (scope, content_hash(text), category, json.dumps(list(excluded_ids))),
    ).fetchone()
    return MemoryRecord.model_validate_json(row[0]) if row is not None else None


# 发布前复核用户正文与来源快照。
def _validate_text(text: str, sources: Sequence[MemorySource]) -> str:
    clean = checked_text(text)
    gate = check_write_gate(WriteGateInput(text=clean, confirmed=True))
    if not gate.allowed:
        raise StoreError("；".join(gate.reasons))
    if any(has_credential(source.text) or has_credential(source.locator) for source in sources):
        raise StoreError("记忆来源包含凭证，禁止发布")
    return clean


# 按来源指纹和位置保留合并之前的可追溯证据。
def _merge_sources(sources: Sequence[MemorySource]) -> list[MemorySource]:
    distinct = {
        (source.session_id, source.run_id, source.locator, source.content_hash): source
        for source in sources
    }
    if len(distinct) > 20:
        raise StoreError("来源超过二十条，请拆分记忆")
    return list(distinct.values())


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
    *, edited: bool = False,
) -> MemoryRecord:
    text = _validate_text(text, sources)
    duplicate = _duplicate(db, scope, category, text, (existing.memory_id,) if existing else ())
    if duplicate is not None:
        if existing is not None:
            raise StoreError("同一范围与类别中已有相同记忆")
        return duplicate
    if existing is not None and (existing.text, existing.category) != (text, category):
        _suppress(db, existing)
    record = MemoryRecord(
        memory_id=existing.memory_id if existing else f"memory-{uuid4().hex}",
        scope=scope, text=text, category=category, important=important,
        revision=(existing.revision + 1) if existing else 1,
        updated_at=_now(), sources=sources or [MemorySource()],
        edited=edited, valid_until=existing.valid_until if existing else None,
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
    db: sqlite3.Connection, scope: str, draft: SuggestionDraft,
    edited: str | None, targets: Sequence[MemoryRecord],
) -> list[MemoryRecord]:
    if draft.operation == "disable" and edited is not None:
        raise StoreError("停用建议无正文可编辑")
    retired = []
    if draft.operation in {"disable", "merge"}:
        for record in targets if draft.operation == "disable" else targets[1:]:
            disabled = _revised(record, record.revision + 1, active=False)
            _put(db, disabled)
            retired.append(disabled)
    if draft.operation == "disable":
        return retired
    prior = targets[0] if draft.operation in {"merge", "update"} else None
    sources = _merge_sources([
        *draft.sources, *(source for row in targets for source in row.sources),
    ])
    saved = _save(
        db, scope, draft.text if edited is None else edited, draft.category,
        sources, prior, any(row.important for row in targets), edited=edited is not None,
    )
    return [saved, *retired]


# 使用当前修订号生成停用或恢复后的记录。
def _revised(record: MemoryRecord, revision: int, *, active: bool) -> MemoryRecord:
    return record.model_copy(update={
        "status": "active" if active else "disabled",
        "revision": revision,
        "updated_at": _now(),
    })


# 将记忆变更和后置修订写进当前事务。
def _audit(
    db: sqlite3.Connection, scope: str, operation: str, origin: str,
    before: Sequence[MemoryRecord], after: Sequence[MemoryRecord],
) -> None:
    targets = [MemoryTarget(memory_id=row.memory_id, revision=row.revision) for row in after]
    db.execute(
        "INSERT INTO memory_audit_log(audit_id, scope, target_type, target_id, action, "
        "previous_payload, new_payload, created_at, origin) "
        "VALUES (?, ?, 'change', ?, ?, ?, ?, ?, ?)",
        (
            f"audit-{uuid4().hex}", scope, targets[0].memory_id, operation,
            _RECORDS.dump_json(list(before)).decode(),
            _TARGETS.dump_json(targets).decode(), _now(), origin,
        ),
    )


# 为同一内容和同一来源生成去重指纹。
def _source_digests(
    category: MemoryCategory, text: str, sources: Sequence[MemorySource],
) -> set[str]:
    return {
        content_hash(json.dumps((category, text.strip(), source.session_id, source.run_id,
                                 source.locator, source.content_hash), ensure_ascii=False))
        for source in sources if source.session_id is not None
    }


# 禁止自动任务从同一来源重写已被替换、撤销或删除的正文。
def _suppress(db: sqlite3.Connection, record: MemoryRecord) -> None:
    db.executemany(
        "INSERT OR IGNORE INTO memory_suppressed_sources(scope, digest) VALUES (?, ?)",
        ((record.scope, digest) for digest in _source_digests(
            record.category, record.text, record.sources,
        )),
    )


# 检查已删除或撤销的来源是否与自动候选相同。
def _suppressed(db: sqlite3.Connection, scope: str, draft: SuggestionDraft) -> bool:
    digests = _source_digests(draft.category, draft.text, draft.sources)
    return any(db.execute(
        "SELECT 1 FROM memory_suppressed_sources WHERE scope = ? AND digest = ?", (scope, digest),
    ).fetchone() is not None for digest in digests)


class MemoryRecords:
    # 绑定共享数据库，维持笔记与证据更新的事务边界。
    def __init__(self, database: SQLiteStore) -> None:
        self._db = database

    # 列出指定范围内的笔记，按最近修改时间排列。
    def list_memories(
        self, scope: str, *, active_only: bool = False, category: MemoryCategory | None = None,
        status: MemoryStatus | None = None, offset: int = 0, limit: int | None = None,
    ) -> list[MemoryRecord]:
        with self._db.connection() as db:
            rows = db.execute(
                "SELECT payload FROM memories WHERE scope = ? AND (? = 0 OR status = 'active') "
                "AND (? IS NULL OR status = ?) "
                "AND (? IS NULL OR json_extract(payload, '$.category') = ?) "
                "ORDER BY updated_at DESC, id LIMIT ? OFFSET ?",
                (scope, active_only, status, status, category, category,
                 -1 if limit is None else limit, offset),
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
            return _save(
                db, scope, text, category, snapshots, existing, important, edited=bool(existing),
            )

    # 保存明确写入的记忆及可撤销的创建记录。
    def remember(
        self, scope: str, text: str, category: MemoryCategory, *,
        important: bool, sources: Sequence[MemorySource],
    ) -> MemoryRecord:
        with self._db.write() as db:
            existing = _duplicate(db, scope, category, text.strip())
            if existing is not None:
                return existing
            record = _save(db, scope, text, category, list(sources), None, important)
            _audit(db, scope, "create", "manual", [], [record])
            return record

    # 删除笔记、依赖主题及可能保留对应正文的待审建议。
    def delete_memory(self, scope: str, memory_id: str, expected_revision: int) -> None:
        with self._db.write() as db:
            record = _get(db, scope, memory_id)
            if record.revision != expected_revision:
                raise StoreError("记忆修订已变化，请重新读取后删除")
            _suppress(db, record)
            invalidate_for_note(db, scope, memory_id, deleted=True)
            db.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
            remove_evidence(db, memory_id)
            db.execute(
                """DELETE FROM memory_suggestions WHERE scope = ? AND (
                (json_extract(payload, '$.text') = ? AND json_extract(payload, '$.category') = ?) OR
                EXISTS (SELECT 1 FROM json_each(payload, '$.targets')
                        WHERE json_extract(value, '$.memory_id') = ?) OR
                EXISTS (SELECT 1 FROM json_each(payload, '$.source_notes')
                        WHERE json_extract(value, '$.memory_id') = ?))""",
                (scope, record.text, record.category, memory_id, memory_id),
            )
            db.execute(
                """UPDATE memory_audit_log SET previous_payload = NULL, new_payload = NULL
                WHERE scope = ? AND (target_id = ? OR EXISTS (
                    SELECT 1 FROM json_each(CASE WHEN memory_audit_log.target_type = 'change'
                        THEN memory_audit_log.new_payload END)
                    WHERE json_extract(value, '$.memory_id') = ?
                ))""",
                (scope, memory_id, memory_id),
            )

    # 在已有任务事务中发布通过自动资格核验的新条目。
    def apply_automatic(
        self, scope: str, drafts: Sequence[SuggestionDraft], *, connection: sqlite3.Connection,
    ) -> list[MemoryRecord]:
        records = []
        for draft in drafts:
            if (
                draft.operation != "create"
                or draft.category in {"experience", "rule"}
                or not draft.sources
                or not all(
                    source.run_id and source.session_id
                    and source.locator == "用户消息" and draft.text in source.text
                    for source in draft.sources
                )
            ):
                raise StoreError("该建议需要用户审核")
            _validate_text(draft.text, draft.sources)
            if _suppressed(connection, scope, draft) or _duplicate(
                connection, scope, draft.category, draft.text,
            ) is not None:
                continue
            peers = connection.execute(
                "SELECT json_extract(payload, '$.text') FROM memories "
                "WHERE scope = ? AND status = 'active' AND json_extract(payload, '$.category') = ? "
                "ORDER BY updated_at DESC, id LIMIT 24", (scope, draft.category),
            ).fetchall()
            if any(SequenceMatcher(None, draft.text, peer[0]).ratio() >= 0.72 for peer in peers):
                pending = draft.model_copy(update={
                    "reason": "近期存在相近的活动记忆，需确认是否更新",
                })
                self.add_suggestions(scope, [pending], connection=connection)
                continue
            record = _save(
                connection, scope, draft.text, draft.category, draft.sources, None, False,
            )
            _audit(connection, scope, "create", "automatic", [], [record])
            records.append(record)
        return records

    # 为已有有效期且到期的记忆提出停用建议。
    def stage_expired(self, scope: str, *, connection: sqlite3.Connection) -> list[str]:
        rows = connection.execute(
            "SELECT payload FROM memories WHERE scope = ? AND status = 'active' "
            "AND julianday(json_extract(payload, '$.valid_until')) <= julianday(?) "
            "ORDER BY updated_at, id LIMIT 20", (scope, _now()),
        ).fetchall()
        records = [MemoryRecord.model_validate_json(row[0]) for row in rows]
        drafts = [
            SuggestionDraft(
                operation="disable", category=record.category, reason="记忆已到登记的有效期限",
                sources=record.sources[:20],
                targets=[MemoryTarget(memory_id=record.memory_id, revision=record.revision)],
            )
            for record in records
        ]
        return self.add_suggestions(scope, drafts, connection=connection)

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
                raise StoreError("已停止生成主题，请选择记忆整理建议")
            _targets(connection, scope, draft)
            if draft.operation != "disable":
                _validate_text(draft.text, draft.sources)
            if draft.operation == "create":
                if _duplicate(connection, scope, draft.category, draft.text) is not None:
                    continue
                if draft.automation_version is not None and _suppressed(connection, scope, draft):
                    continue
            excluded = {"title", "source_notes", "representation_target"}
            payload = draft.model_dump_json(exclude=excluded | (
                {"automation_version"} if draft.automation_version is None else set()
            ))
            digest = content_hash(draft.model_dump_json(exclude=excluded | {"automation_version"}))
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
                targets = {target.memory_id: target.revision for target in draft.targets}
                targets.update({ref.memory_id: ref.revision for ref in draft.source_notes})
                current = []
                for memory_id in targets:
                    stored = db.execute(
                        "SELECT payload FROM memories WHERE scope = ? AND id = ?",
                        (scope, memory_id),
                    ).fetchone()
                    if stored is not None:
                        current.append(MemoryRecord.model_validate_json(stored[0]))
                stale = len(current) != len(targets) or any(
                    record.revision != targets[record.memory_id] or record.status != "active"
                    for record in current
                )
                suggestions.append(SuggestionRecord(
                    suggestion_id=row["id"], scope=scope, current=current, stale=stale,
                    **draft.model_dump(),
                ))
            return suggestions

    # 原子审核一批建议，任一过期修订使整批保持待审。
    def review_suggestions(
        self, scope: str, ids: Sequence[str], accept: bool, *, text: str | None = None,
    ) -> list[MemoryRecord]:
        if text is not None and (len(ids) != 1 or not accept):
            raise StoreError("只能编辑一项待确认建议")
        if len(set(ids)) != len(ids):
            raise StoreError("审核批次包含重复建议")
        results: list[MemoryRecord] = []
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
                    if draft.operation == "theme":
                        raise StoreError("主题发布已停用，请重新生成建议或拒绝旧稿")
                    targets = _targets(db, scope, draft)
                    new_text = text if text is not None else draft.text
                    duplicate = (
                        draft.operation == "create"
                        and _duplicate(db, scope, draft.category, new_text.strip()) is not None
                    )
                    applied = _accept(db, scope, draft, text, targets)
                    if not duplicate:
                        _audit(db, scope, draft.operation, "review", targets, applied)
                    results.append(applied[0])
                db.execute("INSERT INTO reviewed_suggestions VALUES (?, ?)", (scope, row["digest"]))
                db.execute("DELETE FROM memory_suggestions WHERE id = ?", (suggestion_id,))
        return results

    # 处理单条建议的确认、编辑或拒绝。
    def review_suggestion(
        self, scope: str, suggestion_id: str, accept: bool, *, text: str | None = None,
    ) -> MemoryRecord | None:
        results = self.review_suggestions(scope, [suggestion_id], accept, text=text)
        return results[0] if results else None

    # 统计可在 Dreaming 页面访问的待审稿数量。
    def pending_review_count(self, scope: str) -> int:
        with self._db.connection() as db:
            return int(db.execute(
                "SELECT count(*) FROM memory_suggestions WHERE scope = ?", (scope,),
            ).fetchone()[0])

    # 返回已经发布的自动变更游标供终端检测更新。
    def latest_change(self, scope: str) -> int:
        with self._db.connection() as db:
            return int(db.execute(
                "SELECT coalesce(max(rowid), 0) FROM memory_audit_log "
                "WHERE scope = ? AND origin = 'automatic'", (scope,),
            ).fetchone()[0])

    # 列出指定作用域的变更和可撤销状态。
    def list_changes(self, scope: str, *, offset: int = 0, limit: int = 20) -> list[MemoryChange]:
        with self._db.connection() as db:
            db.execute("BEGIN")
            rows = db.execute(
                "SELECT * FROM memory_audit_log WHERE scope = ? "
                "ORDER BY rowid DESC LIMIT ? OFFSET ?",
                (scope, limit, offset),
            ).fetchall()
            changes = []
            for row in rows:
                targets = (
                    _TARGETS.validate_json(row["new_payload"])
                    if row["target_type"] == "change" and row["new_payload"] else []
                )
                valid = bool(targets) and _matching_revisions(db, scope, targets)
                current = _get(db, scope, targets[0].memory_id) if valid else None
                changes.append(MemoryChange(
                    change_id=row["audit_id"], scope=scope, operation=row["action"],
                    origin=row["origin"], created_at=row["created_at"], targets=targets,
                    undoable=valid and not row["undone"] and row["action"] != "undo",
                    content=current.text if current else "",
                    sources=current.sources if current else [],
                ))
            return changes

    # 以递增修订补偿仍有效的变更并记录撤销结果。
    def undo_change(self, scope: str, change_id: str) -> list[MemoryRecord]:
        with self._db.write() as db:
            row = db.execute(
                "SELECT * FROM memory_audit_log WHERE scope = ? AND audit_id = ?",
                (scope, change_id),
            ).fetchone()
            if (
                row is None or row["target_type"] != "change" or row["undone"]
                or row["action"] == "undo" or row["new_payload"] is None
            ):
                raise StoreError("该变更无法撤销")
            targets = _TARGETS.validate_json(row["new_payload"])
            if not _matching_revisions(db, scope, targets):
                raise StoreError("记忆修订已变化，无法撤销")
            previous = {record.memory_id: record for record in _RECORDS.validate_json(
                row["previous_payload"],
            )}
            current = [_get(db, scope, target.memory_id) for target in targets]
            changed_ids = [record.memory_id for record in current]
            restored = []
            for record in current:
                original = previous.get(record.memory_id)
                if original is None:
                    _suppress(db, record)
                elif original.status == "active":
                    duplicate = _duplicate(
                        db, scope, original.category, original.text, changed_ids,
                    )
                    if duplicate is not None:
                        raise StoreError("存在相同的活动记忆，无法撤销")
                restored.append(_revised(
                    original or record, record.revision + 1,
                    active=original is not None and original.status == "active",
                ))
            for record in restored:
                _put(db, record)
            db.execute("UPDATE memory_audit_log SET undone = 1 WHERE audit_id = ?", (change_id,))
            _audit(db, scope, "undo", "manual", current, restored)
            return restored


# 核对当前条目是否仍处于变更发布后的修订。
def _matching_revisions(
    db: sqlite3.Connection, scope: str, targets: Sequence[MemoryTarget],
) -> bool:
    return all(db.execute(
        "SELECT 1 FROM memories WHERE scope = ? AND id = ? "
        "AND json_extract(payload, '$.revision') = ?",
        (scope, target.memory_id, target.revision),
    ).fetchone() is not None for target in targets)
