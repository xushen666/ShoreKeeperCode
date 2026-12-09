import json
import sqlite3

from shorekeeper.core.memory.base import (
    MAX_MEMORY_BYTES,
    EpisodeRecord,
    MemoryRecord,
    MemoryRepresentation,
    MemorySource,
    ProceduralRule,
)
from shorekeeper.core.memory.credentials import has_credential
from shorekeeper.core.retrieval.base import SourceKind, StoreError, content_hash
from shorekeeper.core.storage.sqlite_store import add_evidence, remove_evidence


# 检查旧版数据库是否包含指定表。
def _has_table(db: sqlite3.Connection, table: str) -> bool:
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,),
    ).fetchone() is not None


# 限制历史敏感数据的显示，保留停用记录的原始标识。
def _safe_record(record: MemoryRecord) -> MemoryRecord:
    if has_credential(record.text) or any(
        has_credential(item.text) or has_credential(item.locator) for item in record.sources
    ):
        record.status = "disabled"
        record.text = "原记录含凭证，正文仅保留在迁移备份中。"
        record.sources = []
    elif len(record.text.encode()) > MAX_MEMORY_BYTES:
        record.status = "disabled"
        record.text = "原记录超过当前长度限制，完整正文保留在迁移备份中。"
    return record


# 核对旧条目与活动索引的范围及指纹，并登记兼容引用。
def _migrate_record(
    db: sqlite3.Connection, record: MemoryRecord, old_kind: SourceKind | None = None,
) -> None:
    if not record.scope or record.scope != record.scope.strip() or record.revision < 1:
        raise StoreError("旧记忆的范围或修订无效")
    previous = db.execute(
        "SELECT * FROM active_evidence WHERE source_id = ?", (record.memory_id,),
    ).fetchone()
    if previous is not None and (
        previous["scope"] != record.scope or previous["revision"] != record.revision
        or previous["source_kind"] != (old_kind or "memory")
        or previous["digest"] != content_hash(previous["body"])
    ):
        raise StoreError("旧记忆索引与来源不匹配")
    _safe_record(record)
    db.execute(
        "INSERT INTO memories(id, scope, body_hash, status, updated_at, payload) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (record.memory_id, record.scope, content_hash(record.text), record.status,
         record.updated_at, record.model_dump_json()),
    )
    remove_evidence(db, record.memory_id)
    if record.status == "active":
        add_evidence(db, record.scope, "memory", record.memory_id, record.revision,
                     "记忆正文", record.category, record.text)
        if previous is not None and not any(
            has_credential(previous[field]) for field in ("body", "title", "locator")
        ):
            db.execute(
                "INSERT INTO legacy_memory_evidence VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (previous["source_id"], previous["source_kind"], previous["scope"],
                 previous["revision"], previous["locator"], previous["digest"],
                 previous["title"], previous["body"]),
            )


# 核对并保留旧笔记和有效索引，补齐缺失的活动索引。
def _migrate_notes(db: sqlite3.Connection) -> None:
    metadata = {
        row["memory_id"]: row["valid_until"] for row in db.execute(
            "SELECT memory_id, valid_until FROM memory_meta",
        )
    } if _has_table(db, "memory_meta") else {}
    for row in db.execute("SELECT * FROM memories").fetchall():
        record = MemoryRecord.model_validate_json(row["payload"])
        if (
            row["id"] != record.memory_id or row["scope"] != record.scope
            or row["body_hash"] != content_hash(record.text) or row["status"] != record.status
        ):
            raise StoreError("旧笔记与持久化记录不匹配")
        evidence = db.execute(
            "SELECT * FROM active_evidence WHERE source_id = ?", (record.memory_id,),
        ).fetchall()
        if len(evidence) > 1 or any(
            item["scope"] != record.scope or item["source_kind"] != "memory"
            or item["revision"] != record.revision or item["body"] != record.text
            or item["digest"] != row["body_hash"]
            for item in evidence
        ):
            raise StoreError("旧笔记与活动索引不匹配")
        record.valid_until = metadata.get(record.memory_id)
        _safe_record(record)
        db.execute(
            "UPDATE memories SET status = ?, body_hash = ?, payload = ? WHERE id = ?",
            (record.status, content_hash(record.text), record.model_dump_json(), record.memory_id),
        )
        if evidence and record.status != "active":
            remove_evidence(db, record.memory_id)
        elif not evidence and record.status == "active":
            add_evidence(db, record.scope, "memory", record.memory_id, record.revision,
                         "记忆正文", record.category, record.text)


# 转换旧画像、经历和操作规则，保留其范围与可核对的来源。
def _migrate_classified_records(db: sqlite3.Connection) -> None:
    if _has_table(db, "memory_profiles"):
        for row in db.execute("SELECT * FROM memory_profiles").fetchall():
            profile = json.loads(row["value_json"])
            if not isinstance(profile, dict):
                raise StoreError("旧个人画像格式无效")
            for key, value in sorted(profile.items()):
                key_hash = content_hash(json.dumps((row["scope"], row["profile_key"], key)))
                record = MemoryRecord(
                    memory_id=f"memory-profile-{key_hash}",
                    scope=row["scope"], category="preference",
                    text=f"{row['profile_key']} / {key}: {json.dumps(value, ensure_ascii=False)}",
                    revision=row["revision"], updated_at=row["updated_at"],
                )
                _migrate_record(db, record)
    if _has_table(db, "memory_episodes"):
        for row in db.execute("SELECT * FROM memory_episodes").fetchall():
            item = EpisodeRecord.model_validate_json(row["payload"])
            if (item.episode_id, item.scope, item.status) != (
                row["id"], row["scope"], row["status"],
            ):
                raise StoreError("旧经历与持久化记录不匹配")
            notes = "\n".join(part for part in (
                f"问题: {item.problem}" if item.problem else "", f"经历: {item.summary}",
                f"结果: {item.outcome}", f"教训: {item.lesson}" if item.lesson else "",
            ) if part)
            record = MemoryRecord(
                memory_id=item.episode_id, scope=item.scope, text=notes, category="experience",
                status=item.status, revision=1, updated_at=item.updated_at,
                sources=[MemorySource(
                    session_id=item.session_id, run_id=item.run_id, locator="旧版经历",
                )],
            )
            _migrate_record(db, record, "episode")
    if _has_table(db, "memory_procedural_rules"):
        for row in db.execute("SELECT * FROM memory_procedural_rules").fetchall():
            rule = ProceduralRule.model_validate_json(row["payload"])
            if (rule.rule_id, rule.scope, rule.status, rule.revision) != (
                row["id"], row["scope"], row["status"], row["revision"],
            ):
                raise StoreError("旧规则与持久化记录不匹配")
            sources = []
            for episode_id in rule.source_episodes:
                source = db.execute(
                    "SELECT payload FROM memories WHERE id = ? AND scope = ?",
                    (episode_id, rule.scope),
                ).fetchone()
                if source is not None:
                    episode = MemoryRecord.model_validate_json(source[0])
                    sources.extend(episode.sources)
            record = MemoryRecord(
                memory_id=rule.rule_id, scope=rule.scope, category="rule", status=rule.status,
                text=f"{rule.title}\n适用场景: {rule.trigger_condition}\n"
                     f"操作规则: {rule.instruction}",
                revision=rule.revision, updated_at=rule.updated_at, sources=sources,
            )
            _migrate_record(db, record, "procedural")


# 移除旧主题的活动索引，并在归档中遮蔽敏感内容。
def _archive_representations(db: sqlite3.Connection) -> None:
    for row in db.execute("SELECT * FROM memory_representations").fetchall():
        record = MemoryRepresentation.model_validate_json(row["payload"])
        if (record.representation_id, record.scope, record.status) != (
            row["id"], row["scope"], row["status"],
        ):
            raise StoreError("旧主题与持久化记录不匹配")
        remove_evidence(db, record.representation_id)
        if has_credential(record.content) or has_credential(record.title):
            record.title = "已停用的旧主题"
            record.content = "原主题含凭证，正文仅保留在迁移备份中。"
            record.status = "disabled"
            db.execute(
                "UPDATE memory_representations SET status = ?, payload = ? WHERE id = ?",
                (record.status, record.model_dump_json(), record.representation_id),
            )


# 转成统一模型并清除旧形态中不再使用的动态副本。
def migrate_memory(db: sqlite3.Connection) -> None:
    _migrate_notes(db)
    _migrate_classified_records(db)
    _archive_representations(db)
    for row in db.execute("SELECT id, payload FROM memory_suggestions").fetchall():
        if has_credential(row["payload"]):
            db.execute("DELETE FROM memory_suggestions WHERE id = ?", (row["id"],))
    rows = db.execute(
        "SELECT audit_id, previous_payload, new_payload FROM memory_audit_log",
    ).fetchall()
    for row in rows:
        contents = (row["previous_payload"], row["new_payload"])
        if any(has_credential(payload) for payload in contents if payload):
            db.execute(
                "UPDATE memory_audit_log SET previous_payload = NULL, new_payload = NULL "
                "WHERE audit_id = ?", (row["audit_id"],),
            )
    for table in (
        "memory_profiles", "memory_episodes", "memory_procedural_rules",
        "memory_meta", "memory_stale_queue",
    ):
        db.execute(f"DROP TABLE IF EXISTS {table}")
