from __future__ import annotations

from datetime import UTC, datetime

from shorekeeper.core.memory.base import MemoryRepresentation, MemoryTarget
from shorekeeper.core.memory.layers.representations import RepresentationMemory
from shorekeeper.core.retrieval.base import StoreError
from shorekeeper.core.storage.sqlite_store import SQLiteStore


class ThemeMemory:
    # 封装主题归类管理，维护主题关联与过期重整队列。
    def __init__(self, database: SQLiteStore) -> None:
        self._db = database
        self.representations = RepresentationMemory(database)

    # 列出主题目录或全部主题。
    def list_themes(self, scope: str) -> list[MemoryRepresentation]:
        return self.representations.list(scope)

    # 建立同作用域内两个主题的双向关联标识。
    def link_related(self, scope: str, first_id: str, second_id: str) -> None:
        if first_id == second_id:
            return
        with self._db.write() as db:
            first_row = db.execute(
                "SELECT payload FROM memory_representations WHERE scope = ? AND id = ?",
                (scope, first_id),
            ).fetchone()
            second_row = db.execute(
                "SELECT payload FROM memory_representations WHERE scope = ? AND id = ?",
                (scope, second_id),
            ).fetchone()
            if first_row is None or second_row is None:
                raise StoreError("关联主题不存在或不属于同一作用域")
            first = MemoryRepresentation.model_validate_json(first_row[0])
            second = MemoryRepresentation.model_validate_json(second_row[0])
            now = datetime.now(UTC).isoformat()
            if second_id not in first.related_ids:
                first.related_ids.append(second_id)
                first.updated_at = now
                db.execute(
                    "UPDATE memory_representations SET payload = ? WHERE id = ?",
                    (first.model_dump_json(), first_id),
                )
            if first_id not in second.related_ids:
                second.related_ids.append(first_id)
                second.updated_at = now
                db.execute(
                    "UPDATE memory_representations SET payload = ? WHERE id = ?",
                    (second.model_dump_json(), second_id),
                )

    # 读取待后台 Dreaming 重新综合的过期主题清单。
    def list_stale_queue(self, scope: str, *, limit: int = 10) -> list[MemoryRepresentation]:
        with self._db.connection() as db:
            rows = db.execute(
                """SELECT r.payload FROM memory_stale_queue q
                JOIN memory_representations r ON q.representation_id = r.id
                WHERE q.scope = ? AND r.status = 'stale'
                ORDER BY q.queued_at LIMIT ?""",
                (scope, limit),
            ).fetchall()
        return [MemoryRepresentation.model_validate_json(row[0]) for row in rows]

    # 标记过期主题重整任务已完成。
    def clear_stale_queue(self, representation_id: str) -> None:
        with self._db.write() as db:
            db.execute(
                "DELETE FROM memory_stale_queue WHERE representation_id = ?",
                (representation_id,),
            )

    # 构建只含标题与简短摘要的主题索引视图，避免整篇塞入上下文。
    def build_toc(self, scope: str, *, limit: int = 8) -> list[dict[str, str]]:
        themes = [item for item in self.representations.list(scope) if item.status == "active"]
        result: list[dict[str, str]] = []
        for item in themes[:limit]:
            summary = item.content.strip().splitlines()[0][:80]
            result.append({
                "id": item.representation_id,
                "title": item.title,
                "summary": summary,
            })
        return result

    # 停用指定修订的主题。
    def disable(self, scope: str, target: MemoryTarget) -> MemoryRepresentation:
        return self.representations.disable(scope, target)

    # 删除指定修订的主题。
    def remove(self, scope: str, target: MemoryTarget) -> None:
        self.representations.remove(scope, target)
