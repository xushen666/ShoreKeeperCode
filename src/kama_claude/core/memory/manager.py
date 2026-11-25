import asyncio
import os
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from kama_claude.core.access import SessionAccess
from kama_claude.core.memory.base import MemoryRecord, SearchableLayer, SuggestionDraft
from kama_claude.core.memory.layers.injected_context import InjectedMemory
from kama_claude.core.memory.layers.notes import NoteMemory
from kama_claude.core.memory.layers.representations import RepresentationMemory
from kama_claude.core.retrieval.base import EvidenceHit, EvidenceRef, SourceKind, StoreError
from kama_claude.core.retrieval.hybrid import HybridRetriever
from kama_claude.core.storage.sqlite_store import SQLiteStore

if TYPE_CHECKING:
    from kama_claude.core.memory.base import MemorySource
    from kama_claude.core.memory.layers.transcripts import (
        TranscriptAccess,
        TranscriptMemory,
        TranscriptSource,
    )


class MemoryManager:
    # 将长期记忆各层和共用检索绑定到权威数据库。
    def __init__(
        self, database: SQLiteStore, retriever: HybridRetriever,
        transcripts: "TranscriptMemory | None" = None,
    ) -> None:
        self._retriever = retriever
        self._transcripts = transcripts
        notes = NoteMemory(database)
        self.list_memories = notes.list_memories
        self.get_memory = notes.get_memory
        self.save_memory = notes.save_memory
        self.delete_memory = notes.delete_memory
        self.list_suggestions = notes.list_suggestions
        self.review_suggestions = notes.review_suggestions
        self._stage = notes.add_suggestions
        self._representations = RepresentationMemory(database)
        self.list_representations = self._representations.list
        self.get_representation = self._representations.get
        self.disable_representation = self._representations.disable
        self.delete_representation = self._representations.remove
        self.build_injected_context = InjectedMemory(database).build

    @classmethod
    # 为旧的 Worker 构造调用保留同一数据库和默认索引位置。
    def for_store(cls, store: SQLiteStore, *, model_path: Path | None = None) -> "MemoryManager":
        root = store.path.parent
        model = model_path or Path(os.environ.get("KAMA_EMBEDDING_MODEL") or root / "model")
        return cls(store, HybridRetriever(store, root / "chroma", model.expanduser()))

    # 在所选记忆层检索，合并与同一底层笔记相关的结果。
    def search(
        self, access: SessionAccess, query: str, *,
        layers: tuple[SearchableLayer, ...] = ("notes", "representations"), limit: int = 3,
    ) -> list[EvidenceHit]:
        kinds: list[SourceKind] = ["memory" if layer == "notes" else "representation"
                                   for layer in layers]
        if not 1 <= limit <= 5:
            raise StoreError("记忆检索上限需要在 1 至 5 条之间")
        hits = self._retriever.search(access.scopes, kinds, query, limit=5)
        selected: list[EvidenceHit] = []
        covered: set[str] = set()
        for hit in hits:
            note_ids = self.note_ids(hit)
            if not note_ids or note_ids & covered:
                continue
            covered.update(note_ids)
            selected.append(hit)
            if len(selected) == limit:
                break
        return selected

    # 返回证据已覆盖的活动笔记，供检索和 Run 共用去重规则。
    def note_ids(self, hit: EvidenceHit) -> set[str]:
        if hit.ref.source_kind == "memory":
            return {hit.ref.source_id}
        return self._representations.active_note_ids(hit.scope, hit.ref)

    # 为 Dreaming 查询已审核的项目笔记，索引异常交由队列处理。
    async def recall_for_dreaming(
        self, scope: str, query: str, *, limit: int = 20,
    ) -> list[EvidenceHit]:
        if scope == "personal":
            raise StoreError("后台记忆整理需要明确的项目范围")
        return await asyncio.to_thread(self._retriever.search_notes, (scope,), query, limit=limit)

    # 暂存待审建议，调用方可将后台任务进度一并提交。
    def stage_suggestions(
        self, scope: str, drafts: Sequence[SuggestionDraft], *,
        connection: sqlite3.Connection | None = None,
    ) -> list[str]:
        return self._stage(scope, drafts, connection=connection)

    # 按照当前授权复核记忆证据。
    def resolve(self, access: SessionAccess, ref: EvidenceRef) -> EvidenceHit | None:
        if ref.source_kind == "knowledge":
            return None
        return self._retriever.resolve(access.scopes, ref)

    # 回溯证据使用的活动笔记及其来源。
    def source_notes(self, hit: EvidenceHit) -> list[MemoryRecord]:
        records = [self.get_memory(hit.scope, note_id) for note_id in sorted(self.note_ids(hit))]
        if not records or self.resolve(SessionAccess(scopes=(hit.scope,)), hit.ref) is None:
            raise StoreError("该来源不可访问，或其修订已变化")
        return records

    # 在同一授权范围内回读历史或经校验的已保存快照。
    def get_transcript_source(
        self, access: "TranscriptAccess", source: "MemorySource",
    ) -> "TranscriptSource":
        if self._transcripts is None:
            raise StoreError("当前服务没有会话历史入口")
        return self._transcripts.get_source(access, source)

    # 在明确指定的会话范围内分页查询已提交历史。
    def search_transcripts(
        self, access: "TranscriptAccess", query: str, *, session_ids: Sequence[str],
        offset: int = 0, limit: int = 10,
    ) -> list["MemorySource"]:
        if self._transcripts is None:
            raise StoreError("当前服务没有会话历史入口")
        return self._transcripts.search(
            access, query, session_ids=session_ids, offset=offset, limit=limit,
        )
