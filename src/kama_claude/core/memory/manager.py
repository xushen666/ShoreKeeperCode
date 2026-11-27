from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from kama_claude.core.access import SessionAccess
from kama_claude.core.memory.base import (
    EpisodeRecord,
    MemoryAuditEntry,
    MemoryCategory,
    MemoryKind,
    MemoryRecord,
    MemorySource,
    SearchableLayer,
    SuggestionDraft,
    WriteGateDecision,
    WriteGateInput,
    check_write_gate,
)
from kama_claude.core.memory.episodic import EpisodicMemory
from kama_claude.core.memory.layers.injected_context import InjectedMemory
from kama_claude.core.memory.procedural import ProceduralMemory
from kama_claude.core.memory.semantic import SemanticMemory
from kama_claude.core.memory.themes import ThemeMemory
from kama_claude.core.retrieval.base import EvidenceHit, EvidenceRef, SourceKind, StoreError
from kama_claude.core.retrieval.hybrid import HybridRetriever
from kama_claude.core.storage.sqlite_store import SQLiteStore

if TYPE_CHECKING:
    from kama_claude.core.memory.layers.transcripts import (
        TranscriptAccess,
        TranscriptMemory,
        TranscriptSource,
    )


class MemoryManager:
    # 统一组合情景、语义、程序性、主题及历史回读入口。
    def __init__(
        self,
        database: SQLiteStore,
        retriever: HybridRetriever,
        transcripts: TranscriptMemory | None = None,
    ) -> None:
        self._db = database
        self._retriever = retriever
        self._transcripts = transcripts
        self.semantic = SemanticMemory(database)
        self.episodic = EpisodicMemory(database)
        self.procedural = ProceduralMemory(database)
        self.themes = ThemeMemory(database)

        notes = self.semantic.notes
        self.list_memories = notes.list_memories
        self.get_memory = notes.get_memory
        self.save_memory = notes.save_memory
        self.delete_memory = notes.delete_memory
        self.list_suggestions = notes.list_suggestions
        self.review_suggestions = notes.review_suggestions
        self._stage = notes.add_suggestions
        self._representations = self.themes.representations
        self.list_representations = self._representations.list
        self.get_representation = self._representations.get
        self.disable_representation = self._representations.disable
        self.delete_representation = self._representations.remove
        self.build_injected_context = InjectedMemory(database).build

    @classmethod
    # 为后台任务或测试保留默认数据库与索引初始化方式。
    def for_store(cls, store: SQLiteStore, *, model_path: Path | None = None) -> MemoryManager:
        root = store.path.parent
        model = model_path or Path(os.environ.get("KAMA_EMBEDDING_MODEL") or root / "model")
        return cls(store, HybridRetriever(store, root / "chroma", model.expanduser()))

    # 执行写入门禁检查，按分级规则直接写入并记审计日志或送入待审核队列。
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
    ) -> tuple[WriteGateDecision, MemoryRecord | EpisodeRecord | str | None]:
        decision = check_write_gate(WriteGateInput(
            text=text,
            memory_type=memory_type,
            category=category,
            durable=durable,
            reusable=reusable,
            confirmed=confirmed,
            is_conflict=is_conflict,
        ))
        if not decision.allowed:
            return decision, None

        if decision.requires_review:
            draft = SuggestionDraft(
                operation="create",
                text=text,
                category=category,
                reason=reason,
                sources=list(sources or []),
            )
            ids = self.stage_suggestions(scope, [draft])
            return decision, ids[0] if ids else None

        if memory_type == "episodic":
            episode = self.episodic.record_episode(
                scope, text, problem=problem, lesson=lesson,
                session_id=session_id, run_id=run_id,
            )
            self._write_audit(
                scope, "episode", episode.episode_id, "create",
                None, episode.model_dump_json(),
            )
            return decision, episode

        record = self.semantic.save_note(
            scope, text, category, important=important, sources=sources,
        )
        self._write_audit(
            scope, "memory", record.memory_id, "create",
            None, record.model_dump_json(),
        )
        return decision, record

    # 在授权范围内记录记忆变更审计条目，供 TUI 查看与撤销。
    def _write_audit(
        self,
        scope: str,
        target_type: str,
        target_id: str,
        action: str,
        previous_payload: str | None,
        new_payload: str | None,
    ) -> str:
        audit_id = f"audit-{uuid4().hex}"
        now = datetime.now(UTC).isoformat()
        with self._db.write() as db:
            db.execute(
                """INSERT INTO memory_audit_log
                (audit_id, scope, target_type, target_id, action,
                 previous_payload, new_payload, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    audit_id, scope, target_type, target_id,
                    action, previous_payload, new_payload, now,
                ),
            )
        return audit_id

    # 列出指定作用域内的记忆写入审计日志。
    def list_audit_log(self, scope: str, *, limit: int = 20) -> list[MemoryAuditEntry]:
        with self._db.connection() as db:
            rows = db.execute(
                "SELECT * FROM memory_audit_log WHERE scope = ? ORDER BY created_at DESC LIMIT ?",
                (scope, limit),
            ).fetchall()
        return [
            MemoryAuditEntry(
                audit_id=row["audit_id"],
                scope=row["scope"],
                target_type=row["target_type"],
                target_id=row["target_id"],
                action=row["action"],
                previous_payload=row["previous_payload"],
                new_payload=row["new_payload"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    # 撤销由热路径直接写入的记忆条目，立即停用并移出活动索引。
    def undo_audit(self, scope: str, audit_id: str) -> None:
        with self._db.connection() as db:
            row = db.execute(
                "SELECT * FROM memory_audit_log WHERE scope = ? AND audit_id = ?",
                (scope, audit_id),
            ).fetchone()
        if row is None:
            raise StoreError("审计记录不存在")
        target_type = row["target_type"]
        target_id = row["target_id"]
        if target_type == "memory":
            current = self.get_memory(scope, target_id)
            if current.status == "active":
                self.semantic.disable_note(scope, target_id, current.revision)
        elif target_type == "episode":
            self.episodic.disable_episode(scope, target_id)
        else:
            raise StoreError(f"暂不支持撤销类型: {target_type}")
        self._write_audit(scope, target_type, target_id, "undo", row["new_payload"], None)

    # 在所选记忆层检索，合并与同一底层笔记相关的结果并更新访问元数据。
    def search(
        self, access: SessionAccess, query: str, *,
        layers: tuple[SearchableLayer, ...] = ("notes", "representations"), limit: int = 3,
    ) -> list[EvidenceHit]:
        kind_map: dict[SearchableLayer, SourceKind] = {
            "notes": "memory",
            "representations": "representation",
            "episodic": "episode",
            "procedural": "procedural",
        }
        kinds: list[SourceKind] = [kind_map[layer] for layer in layers]
        if not 1 <= limit <= 10:
            raise StoreError("记忆检索上限需要在 1 至 10 条之间")
        hits = self._retriever.search(access.scopes, kinds, query, limit=max(limit, 5))
        selected: list[EvidenceHit] = []
        covered: set[str] = set()
        touched_notes: list[str] = []
        for hit in hits:
            if hit.ref.source_kind in ("memory", "representation"):
                note_ids = self.note_ids(hit)
                if not note_ids or note_ids & covered:
                    continue
                covered.update(note_ids)
                if hit.ref.source_kind == "memory":
                    touched_notes.append(hit.ref.source_id)
            selected.append(hit)
            if len(selected) == limit:
                break
        self.semantic.touch_notes(touched_notes)
        return selected

    # 按情景相关性、近因性与重要性检索过往任务经历。
    def search_episodes(
        self, access: SessionAccess, query: str, *, limit: int = 5,
    ) -> list[EvidenceHit]:
        return self.episodic.search(access.scopes, query, limit=limit)

    # 构建精简注入视图（结构化 Profile + 高优先级规则 + 活跃主题目录 TOC）。
    def build_core_context(self, access: SessionAccess, *, max_chars: int = 2400) -> str:
        if not access.scopes:
            return ""
        sections: list[str] = []
        for scope in access.scopes:
            profiles = self.semantic.list_profiles(scope)
            if profiles:
                profile_data = {item.profile_key: item.value for item in profiles}
                sections.append(
                    f"[Profile:{scope}] "
                    + json.dumps(profile_data, ensure_ascii=False, separators=(",", ":"))
                )
            rules = self.procedural.list_rules(scope, active_only=True, limit=4)
            if rules:
                rule_lines = [
                    f"- ({r.title}) 当[{r.trigger_condition}]时: {r.instruction}" for r in rules
                ]
                sections.append(f"[Rules:{scope}]\n" + "\n".join(rule_lines))
            toc = self.themes.build_toc(scope, limit=6)
            if toc:
                toc_lines = [f"- {t['title']}: {t['summary']}" for t in toc]
                sections.append(f"[ThemeTOC:{scope}]\n" + "\n".join(toc_lines))
        rendered = "\n".join(sections).strip()
        if len(rendered) > max_chars:
            return rendered[:max_chars] + "\n...[已截断]"
        return rendered

    # 对指定作用域执行低价值记忆衰减遗忘。
    def apply_forgetting(
        self, scope: str, *, stale_days: int = 90, min_importance: float = 0.35,
    ) -> list[str]:
        return self.semantic.apply_forgetting(
            scope, stale_days=stale_days, min_importance=min_importance,
        )

    # 返回证据已覆盖的活动笔记，供检索和 Run 共用去重规则。
    def note_ids(self, hit: EvidenceHit) -> set[str]:
        if hit.ref.source_kind == "memory":
            return {hit.ref.source_id}
        if hit.ref.source_kind == "representation":
            return self._representations.active_note_ids(hit.scope, hit.ref)
        return set()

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
        self, access: TranscriptAccess, source: MemorySource,
    ) -> TranscriptSource:
        if self._transcripts is None:
            raise StoreError("当前服务没有会话历史入口")
        return self._transcripts.get_source(access, source)

    # 在明确指定的会话范围内分页查询已提交历史。
    def search_transcripts(
        self, access: TranscriptAccess, query: str, *, session_ids: Sequence[str],
        offset: int = 0, limit: int = 10,
    ) -> list[MemorySource]:
        if self._transcripts is None:
            raise StoreError("当前服务没有会话历史入口")
        return self._transcripts.search(
            access, query, session_ids=session_ids, offset=offset, limit=limit,
        )


def _unused_any(_x: Any) -> None:
    return None
