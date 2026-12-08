from __future__ import annotations

import asyncio
import os
from collections.abc import Sequence
from pathlib import Path

from shorekeeper.core.access import SessionAccess
from shorekeeper.core.memory.archive import MemoryArchive
from shorekeeper.core.memory.base import (
    MemoryCategory,
    MemoryKind,
    MemoryRecord,
    MemorySource,
    SuggestionDraft,
    WriteGateDecision,
    WriteGateInput,
    check_write_gate,
)
from shorekeeper.core.memory.store import MemoryRecords
from shorekeeper.core.retrieval.base import EvidenceHit, EvidenceRef, StoreError
from shorekeeper.core.retrieval.hybrid import HybridRetriever
from shorekeeper.core.storage.sqlite_store import SQLiteStore


class MemoryManager:
    # 绑定统一记忆记录、检索和历史来源解析。
    def __init__(
        self,
        database: SQLiteStore,
        retriever: HybridRetriever,
    ) -> None:
        self._db = database
        self._retriever = retriever
        self._records = records = MemoryRecords(database)
        self._archive = archive = MemoryArchive(database)
        self.list_memories = records.list_memories
        self.get_memory = records.get_memory
        self.save_memory = records.save_memory
        self.delete_memory = records.delete_memory
        self.list_suggestions = records.list_suggestions
        self.review_suggestions = records.review_suggestions
        self.stage_suggestions = records.add_suggestions
        self.apply_automatic = records.apply_automatic
        self.stage_expired = records.stage_expired
        self.pending_review_count = records.pending_review_count
        self.list_changes = records.list_changes
        self.latest_change = records.latest_change
        self.undo_change = records.undo_change
        self.list_representations = archive.list
        self.get_representation = archive.get
        self.disable_representation = archive.disable
        self.delete_representation = archive.remove

    @classmethod
    # 为单独持有数据库的调用方配置默认索引。
    def for_store(cls, store: SQLiteStore, *, model_path: Path | None = None) -> MemoryManager:
        root = store.path.parent
        model = model_path or Path(os.environ.get("SK_EMBEDDING_MODEL") or root / "model")
        return cls(store, HybridRetriever(store, root / "chroma", model.expanduser()))

    # 根据门禁发布长期记忆或建立待审核建议。
    def remember(
        self,
        scope: str,
        text: str,
        *,
        memory_type: MemoryKind = "semantic",
        category: MemoryCategory = "fact",
        durable: bool = True,
        reusable: bool = True,
        confirmed: bool = True,
        is_conflict: bool = False,
        important: bool = False,
        reason: str = "用户确认记录",
        sources: Sequence[MemorySource] | None = None,
        session_id: str | None = None,
        run_id: str | None = None,
        problem: str = "",
        lesson: str = "",
    ) -> tuple[WriteGateDecision, MemoryRecord | str | None]:
        if memory_type == "episodic":
            category = "experience"
            text = "\n".join(part for part in (
                text, f"问题: {problem}" if problem else "", f"经验: {lesson}" if lesson else "",
            ) if part)
        elif memory_type == "procedural":
            category = "rule"
        decision = check_write_gate(WriteGateInput(
            text=text, category=category,
            durable=durable, reusable=reusable, confirmed=confirmed, is_conflict=is_conflict,
        ))
        if not decision.allowed:
            return decision, None

        snapshots = list(sources or ())
        if not snapshots and session_id:
            snapshots.append(MemorySource(session_id=session_id, run_id=run_id))
        if decision.requires_review:
            draft = SuggestionDraft(
                operation="create", text=text, category=category, reason=reason, sources=snapshots,
            )
            ids = self.stage_suggestions(scope, [draft])
            return decision, ids[0] if ids else None
        return decision, self._records.remember(
            scope, text, category, important=important, sources=snapshots,
        )

    # 检索当前授权范围内的活动记忆并合并相同正文。
    def search(
        self, access: SessionAccess, query: str, *,
        category: MemoryCategory | None = None, limit: int = 3,
    ) -> list[EvidenceHit]:
        if not 1 <= limit <= 10:
            raise StoreError("记忆检索上限需要在 1 至 10 条之间")
        hits = (
            self._db.keyword_search(access.scopes, "memory", query, limit, category=category)
            if category is not None
            else self._retriever.search(access.scopes, "memory", query, limit=max(limit, 5))
        )
        return _distinct(hits, limit)

    # 沿用经历检索入口并限制为统一记忆的经验类别。
    def search_episodes(
        self, access: SessionAccess, query: str, *, limit: int = 5,
    ) -> list[EvidenceHit]:
        return self.search(access, query, category="experience", limit=limit)

    # 在本地查询相关记忆，并在已授权时补充标为重要的偏好和规则。
    def preload(self, access: SessionAccess, query: str, *, limit: int = 2) -> list[EvidenceHit]:
        related = self._db.keyword_search(access.scopes, "memory", query, limit)
        important = (
            self._db.recent_memories(access.scopes, limit, important_only=True)
            if access.important else []
        )
        return _distinct([*related, *important], limit)

    # 返回证据覆盖的原始记忆标识。
    def note_ids(self, hit: EvidenceHit) -> set[str]:
        if hit.ref.source_kind in {"memory", "episode", "procedural"}:
            return {hit.ref.source_id}
        if hit.ref.source_kind == "representation":
            return self._archive.active_note_ids(hit.scope, hit.ref)
        return set()

    # 为后台任务查询同一范围内的本地记忆。
    async def recall_for_dreaming(
        self, scope: str, query: str, *, limit: int = 20,
    ) -> list[EvidenceHit]:
        related = await asyncio.to_thread(self._db.keyword_search, (scope,), "memory", query, limit)
        recent = await asyncio.to_thread(self._db.recent_memories, (scope,), min(4, limit))
        return _distinct([*related, *recent], limit)

    # 按照授权、来源类型和修订核对既有引用。
    def resolve(self, access: SessionAccess, ref: EvidenceRef) -> EvidenceHit | None:
        if ref.source_kind == "knowledge":
            return None
        if ref.source_kind == "representation":
            return self._archive.resolve(access.scopes, ref)
        if ref.source_kind in {"episode", "procedural"}:
            return self._db.resolve_legacy_memory(access.scopes, ref)
        return self._retriever.resolve(access.scopes, ref)

    # 回溯证据使用的当前记忆及其原文定位。
    def source_notes(self, hit: EvidenceHit) -> list[MemoryRecord]:
        ids = self.note_ids(hit)
        records = [self.get_memory(hit.scope, memory_id) for memory_id in sorted(ids)]
        if not records or self.resolve(SessionAccess((hit.scope,)), hit.ref) is None:
            raise StoreError("该来源不可访问，或其修订已变化")
        return records

# 对同一正文保留排序最靠前的证据。
def _distinct(hits: Sequence[EvidenceHit], limit: int) -> list[EvidenceHit]:
    distinct: dict[str, EvidenceHit] = {}
    for item in hits:
        distinct.setdefault(item.ref.content_hash, item)
    return list(distinct.values())[:limit]
