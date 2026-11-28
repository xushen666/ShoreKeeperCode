from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime
from math import exp
from typing import Literal
from uuid import uuid4

from shorekeeper.core.memory.base import EpisodeRecord, checked_text
from shorekeeper.core.retrieval.base import EvidenceHit, StoreError
from shorekeeper.core.storage.sqlite_store import SQLiteStore, add_evidence, remove_evidence


# 计算时间近因性衰减得分，半衰期约 14 天。
def _recency_score(iso_ts: str, now: datetime) -> float:
    try:
        dt = datetime.fromisoformat(iso_ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
    except ValueError:
        return 0.5
    days = max(0.0, (now - dt).total_seconds() / 86400.0)
    return exp(-0.05 * days)


class EpisodicMemory:
    # 绑定共享 SQLite 数据库管理情景记忆经历。
    def __init__(self, database: SQLiteStore) -> None:
        self._db = database

    # 记录一条已核实任务经历并写入活动索引。
    def record_episode(
        self,
        scope: str,
        summary: str,
        *,
        problem: str = "",
        outcome: Literal["success", "failed", "partial"] = "success",
        lesson: str = "",
        session_id: str | None = None,
        run_id: str | None = None,
        importance: float = 0.6,
    ) -> EpisodeRecord:
        text = checked_text(summary)
        now = datetime.now(UTC).isoformat()
        episode = EpisodeRecord(
            episode_id=f"episode-{uuid4().hex}",
            scope=scope,
            summary=text,
            problem=problem.strip(),
            outcome=outcome,
            lesson=lesson.strip(),
            session_id=session_id,
            run_id=run_id,
            importance=max(0.0, min(1.0, importance)),
            last_accessed_at=now,
            created_at=now,
            updated_at=now,
        )
        full_body = "\n".join(
            part for part in (
                f"问题: {episode.problem}" if episode.problem else "",
                f"经历: {episode.summary}",
                f"结果: {episode.outcome}",
                f"教训: {episode.lesson}" if episode.lesson else "",
            )
            if part
        )
        with self._db.write() as db:
            db.execute(
                """INSERT INTO memory_episodes
                (id, scope, session_id, run_id, status, importance, access_count,
                 last_accessed_at, created_at, updated_at, payload)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    episode.episode_id, scope, session_id, run_id, episode.status,
                    episode.importance, 0, now, now, now, episode.model_dump_json(),
                ),
            )
            add_evidence(
                db, scope, "episode", episode.episode_id, 1,
                f"情景经历 · {episode.outcome}", episode.problem or "任务经历", full_body,
            )
        return episode

    # 读取指定作用域下的情景记忆列表。
    def list_episodes(
        self, scope: str, *, active_only: bool = True, limit: int = 20,
    ) -> list[EpisodeRecord]:
        with self._db.connection() as db:
            rows = db.execute(
                "SELECT payload FROM memory_episodes WHERE scope = ? "
                "AND (? = 0 OR status = 'active') ORDER BY created_at DESC LIMIT ?",
                (scope, active_only, limit),
            ).fetchall()
        return [EpisodeRecord.model_validate_json(row[0]) for row in rows]

    # 按关键词相关性、时间近因性与重要性综合排序检索情景记忆。
    def search(
        self, scopes: Collection[str], query: str, *, limit: int = 5,
    ) -> list[EvidenceHit]:
        if not scopes or not query.strip() or limit <= 0:
            return []
        candidates = self._db.keyword_search(scopes, "episode", query, limit * 3)
        if not candidates:
            return []
        now = datetime.now(UTC)
        ids = [hit.ref.source_id for hit in candidates]
        slots = ",".join("?" for _ in ids)
        with self._db.write() as db:
            rows = db.execute(
                "SELECT id, importance, created_at, payload FROM memory_episodes "
                f"WHERE id IN ({slots})",
                ids,
            ).fetchall()
            meta = {row["id"]: row for row in rows}
            scored: list[tuple[float, EvidenceHit]] = []
            for rank, hit in enumerate(candidates):
                row = meta.get(hit.ref.source_id)
                rel = 1.0 / (1.0 + rank)
                if row is not None:
                    rec = _recency_score(row["created_at"], now)
                    imp = float(row["importance"])
                    score = 0.5 * rel + 0.3 * rec + 0.2 * imp
                    db.execute(
                        "UPDATE memory_episodes SET access_count = access_count + 1, "
                        "last_accessed_at = ? WHERE id = ?",
                        (now.isoformat(), hit.ref.source_id),
                    )
                else:
                    score = 0.5 * rel
                hit.score = score
                scored.append((score, hit))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [hit for _, hit in scored[:limit]]

    # 停用或删除指定情景记忆并立即移出活动检索。
    def disable_episode(self, scope: str, episode_id: str) -> EpisodeRecord:
        with self._db.write() as db:
            row = db.execute(
                "SELECT payload FROM memory_episodes WHERE scope = ? AND id = ?",
                (scope, episode_id),
            ).fetchone()
            if row is None:
                raise StoreError("情景记忆不存在")
            record = EpisodeRecord.model_validate_json(row[0])
            record.status = "disabled"
            record.updated_at = datetime.now(UTC).isoformat()
            db.execute(
                "UPDATE memory_episodes SET status = 'disabled', updated_at = ?, payload = ? "
                "WHERE id = ?",
                (record.updated_at, record.model_dump_json(), episode_id),
            )
            remove_evidence(db, episode_id)
        return record
