from dataclasses import dataclass

from kama_claude.core.access import SessionAccess
from kama_claude.core.retrieval.base import EvidenceHit
from kama_claude.core.storage.sqlite_store import SQLiteStore, evidence_from_row


@dataclass(frozen=True)
class InjectedContext:
    hits: tuple[EvidenceHit, ...] = ()


class InjectedMemory:
    # 绑定活动证据数据库以按当前修订构建预加载视图。
    def __init__(self, database: SQLiteStore) -> None:
        self._db = database

    # 选择已授权预加载且标记为重要的活动偏好。
    def build(self, access: SessionAccess) -> InjectedContext:
        if not access.important or not access.scopes:
            return InjectedContext()
        slots = ",".join("?" for _ in access.scopes)
        with self._db.connection() as db:
            rows = db.execute(
                "SELECT e.* FROM active_evidence e JOIN memories m ON e.source_id = m.id "
                f"WHERE e.scope IN ({slots}) AND e.source_kind = 'memory' "
                "AND e.title = 'preference' AND json_extract(m.payload, '$.important') = 1 "
                "ORDER BY m.updated_at DESC, m.id LIMIT 2", access.scopes,
            ).fetchall()
        return InjectedContext(tuple(evidence_from_row(row) for row in rows))
