from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from kama_claude.core.memory.base import (
    MemoryCategory,
    MemoryRecord,
    MemorySource,
    ProfileEntry,
)
from kama_claude.core.memory.layers.notes import NoteMemory
from kama_claude.core.retrieval.base import StoreError
from kama_claude.core.storage.sqlite_store import SQLiteStore, remove_evidence


class SemanticMemory:
    # 整合结构化画像 Profile 与语义记忆笔记 Collection，并管理衰减与遗忘元数据。
    def __init__(self, database: SQLiteStore) -> None:
        self._db = database
        self.notes = NoteMemory(database)

    # 读取指定作用域与键的画像对象。
    def get_profile(self, scope: str, profile_key: str = "default") -> ProfileEntry | None:
        with self._db.connection() as db:
            row = db.execute(
                "SELECT scope, profile_key, value_json, revision, updated_at "
                "FROM memory_profiles WHERE scope = ? AND profile_key = ?",
                (scope, profile_key),
            ).fetchone()
        if row is None:
            return None
        return ProfileEntry(
            scope=row["scope"],
            profile_key=row["profile_key"],
            value=json.loads(row["value_json"]),
            revision=int(row["revision"]),
            updated_at=row["updated_at"],
        )

    # 原地合并更新结构化画像，避免产生重复冲突偏好。
    def upsert_profile(
        self, scope: str, updates: dict[str, Any], *, profile_key: str = "default",
    ) -> ProfileEntry:
        now = datetime.now(UTC).isoformat()
        with self._db.write() as db:
            row = db.execute(
                "SELECT value_json, revision FROM memory_profiles "
                "WHERE scope = ? AND profile_key = ?",
                (scope, profile_key),
            ).fetchone()
            merged = json.loads(row["value_json"]) if row is not None else {}
            merged.update({k: v for k, v in updates.items() if v is not None})
            revision = int(row["revision"]) + 1 if row is not None else 1
            value_json = json.dumps(merged, ensure_ascii=False, sort_keys=True)
            db.execute(
                """INSERT INTO memory_profiles(scope, profile_key, value_json, revision, updated_at)
                VALUES (?, ?, ?, ?, ?) ON CONFLICT(scope, profile_key) DO UPDATE SET
                value_json = excluded.value_json, revision = excluded.revision,
                updated_at = excluded.updated_at""",
                (scope, profile_key, value_json, revision, now),
            )
        return ProfileEntry(
            scope=scope, profile_key=profile_key, value=merged, revision=revision, updated_at=now,
        )

    # 列出指定作用域的所有结构化画像。
    def list_profiles(self, scope: str) -> list[ProfileEntry]:
        with self._db.connection() as db:
            rows = db.execute(
                "SELECT scope, profile_key, value_json, revision, updated_at "
                "FROM memory_profiles WHERE scope = ? ORDER BY profile_key",
                (scope,),
            ).fetchall()
        return [
            ProfileEntry(
                scope=row["scope"],
                profile_key=row["profile_key"],
                value=json.loads(row["value_json"]),
                revision=int(row["revision"]),
                updated_at=row["updated_at"],
            )
            for row in rows
        ]

    # 保存语义笔记并同步维护重要性与访问时间元数据。
    def save_note(
        self,
        scope: str,
        text: str,
        category: MemoryCategory = "fact",
        *,
        memory_id: str | None = None,
        expected_revision: int | None = None,
        important: bool = False,
        importance: float | None = None,
        sources: Sequence[MemorySource] | None = None,
    ) -> MemoryRecord:
        record = self.notes.save_memory(
            scope, text, category, memory_id=memory_id,
            expected_revision=expected_revision, important=important, sources=sources,
        )
        score = importance if importance is not None else (0.9 if important else 0.55)
        now = datetime.now(UTC).isoformat()
        with self._db.write() as db:
            db.execute(
                """INSERT INTO memory_meta(memory_id, importance, access_count, last_accessed_at)
                VALUES (?, ?, 0, ?) ON CONFLICT(memory_id) DO UPDATE SET
                importance = excluded.importance, last_accessed_at = excluded.last_accessed_at""",
                (record.memory_id, max(0.0, min(1.0, score)), now),
            )
        return record

    # 记录语义笔记被命中检索，提升访问计数与最近访问时间。
    def touch_notes(self, memory_ids: Sequence[str]) -> None:
        if not memory_ids:
            return
        now = datetime.now(UTC).isoformat()
        with self._db.write() as db:
            db.executemany(
                """INSERT INTO memory_meta(memory_id, importance, access_count, last_accessed_at)
                VALUES (?, 0.55, 1, ?) ON CONFLICT(memory_id) DO UPDATE SET
                access_count = memory_meta.access_count + 1,
                last_accessed_at = excluded.last_accessed_at""",
                ((mid, now) for mid in memory_ids),
            )

    # 按时间衰减和低访问/低重要性规则归档停用过期记忆，同时保留重要条目。
    def apply_forgetting(
        self,
        scope: str,
        *,
        stale_days: int = 90,
        min_importance: float = 0.35,
    ) -> list[str]:
        cutoff = (datetime.now(UTC) - timedelta(days=stale_days)).isoformat()
        retired: list[str] = []
        with self._db.write() as db:
            rows = db.execute(
                """SELECT m.id, m.payload, coalesce(meta.importance, 0.5) AS imp,
                          coalesce(meta.access_count, 0) AS cnt,
                          coalesce(meta.last_accessed_at, m.updated_at) AS last_at,
                          meta.valid_until AS valid_until
                   FROM memories m LEFT JOIN memory_meta meta ON m.id = meta.memory_id
                   WHERE m.scope = ? AND m.status = 'active'""",
                (scope,),
            ).fetchall()
            now_iso = datetime.now(UTC).isoformat()
            for row in rows:
                record = MemoryRecord.model_validate_json(row["payload"])
                if record.important:
                    continue
                expired = bool(row["valid_until"] and row["valid_until"] <= now_iso)
                low_value = (
                    float(row["imp"]) < min_importance
                    and int(row["cnt"]) == 0
                    and str(row["last_at"]) < cutoff
                )
                if not (expired or low_value):
                    continue
                record.status = "disabled"
                record.revision += 1
                record.updated_at = now_iso
                db.execute(
                    "UPDATE memories SET status = 'disabled', updated_at = ?, payload = ? "
                    "WHERE id = ?",
                    (now_iso, record.model_dump_json(), record.memory_id),
                )
                remove_evidence(db, record.memory_id)
                retired.append(record.memory_id)
        return retired

    # 停用单条语义笔记。
    def disable_note(self, scope: str, memory_id: str, expected_revision: int) -> MemoryRecord:
        with self._db.write() as db:
            row = db.execute(
                "SELECT payload FROM memories WHERE scope = ? AND id = ?",
                (scope, memory_id),
            ).fetchone()
            if row is None:
                raise StoreError("记忆不存在")
            record = MemoryRecord.model_validate_json(row[0])
            if record.revision != expected_revision:
                raise StoreError("记忆修订已变化，请重新读取后操作")
            record.status = "disabled"
            record.revision += 1
            record.updated_at = datetime.now(UTC).isoformat()
            db.execute(
                "UPDATE memories SET status = 'disabled', updated_at = ?, payload = ? WHERE id = ?",
                (record.updated_at, record.model_dump_json(), memory_id),
            )
            remove_evidence(db, memory_id)
            return record
