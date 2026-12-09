import asyncio
import sqlite3
from pathlib import Path
from typing import Any

from shorekeeper.core.access import AccessStore, SessionAccess
from shorekeeper.core.bus.commands import KnowledgeManageCommand, KnowledgeManageResult
from shorekeeper.core.dreaming.worker import DreamingWorker
from shorekeeper.core.evidence import EvidenceRun
from shorekeeper.core.memory.base import (
    MemoryRecord,
    MemoryRepresentation,
    MemorySource,
    MemoryTarget,
    SuggestionDraft,
)
from shorekeeper.core.memory.credentials import has_credential
from shorekeeper.core.memory.manager import MemoryManager
from shorekeeper.core.rag.document import DocumentRecord
from shorekeeper.core.rag.pipeline import RAGPipeline
from shorekeeper.core.retrieval.base import (
    EvidenceHit,
    EvidenceRef,
    IndexUnavailable,
    StoreError,
)
from shorekeeper.core.retrieval.hybrid import HybridRetriever
from shorekeeper.core.session.model import Session
from shorekeeper.core.session.transcripts import TranscriptAccess, TranscriptMemory


# 校验当前操作需要的参数已填写
def _required[T](value: T | None, field: str) -> T:
    if value is None or isinstance(value, str) and not value.strip():
        raise StoreError(f"请填写 {field}")
    return value


# 返回终端可以查看和编辑的记忆记录
def _memory_item(record: MemoryRecord | MemoryRepresentation) -> dict[str, Any]:
    if isinstance(record, MemoryRepresentation):
        return {
            **record.model_dump(mode="json"), "id": record.representation_id,
            "kind": "representation",
        }
    return {
        **record.model_dump(mode="json"), "id": record.memory_id, "content": record.text,
    }


# 返回终端用于选择资料版本的文件信息
def _document_item(record: DocumentRecord) -> dict[str, Any]:
    return {**record.model_dump(mode="json"), "id": record.document_id, "title": record.name}


class KnowledgeService:
    # 组装会话授权、搜索、资料管理和后台任务入口
    def __init__(
        self,
        memory: MemoryManager,
        rag: RAGPipeline,
        retriever: HybridRetriever,
        access: AccessStore,
        worker: DreamingWorker,
        recipient: str,
        *,
        transcripts: TranscriptMemory | None = None,
        retrieval_services: tuple[str, ...] = (),
        evidence_max_hits: int = 15,
        evidence_max_bytes: int = 24_576,
    ) -> None:
        self._memory = memory
        self._rag = rag
        self._retriever = retriever
        self._access = access
        self.worker = worker
        self.recipient = recipient
        self._transcripts = transcripts
        self._retrieval_services = retrieval_services
        self._evidence_max_hits = evidence_max_hits
        self._evidence_max_bytes = evidence_max_bytes

    # 为未显式配置过权限的新/已有会话自动启用个人记忆（有项目时一并启用项目记忆）与重要记忆预加载
    def ensure_default_access(self, session_id: str, workspace_id: str | None) -> SessionAccess:
        if not self._access.has_record(session_id, workspace_id, self.recipient):
            return self._access.initialize_default(session_id, workspace_id, self.recipient)
        return self._access.read(session_id, workspace_id, self.recipient)

    # 在未归属会话绑定项目时平滑迁移既有授权记录，避免重开用户已关闭的权限
    def migrate_session_workspace(self, session_id: str, workspace_id: str) -> None:
        self._access.migrate_workspace(session_id, workspace_id, self.recipient)

    # 只为明确授权且范围当前有效的会话运行创建证据状态
    def evidence(self, session: Session, query: str = "") -> EvidenceRun | None:
        grant = self.ensure_default_access(session.id, session.workspace_id)
        if not grant.scopes:
            return None
        return EvidenceRun(
            self._memory, self._rag, self._access, session.id, session.workspace_id,
            self.recipient, grant,
            query=query,
            max_hits=self._evidence_max_hits,
            max_bytes=self._evidence_max_bytes,
        )

    # 汇总当前作用域中的索引状态供终端显示
    def _index_status(self, scope: str) -> str:
        status = self._retriever.index_status(scope)
        if self._retriever.lexical_only:
            return f"索引可用（{status.indexed} 条 · SQLite FTS5 词法模式，未配置向量模型）"
        if status.pending or status.awaiting_delete:
            return f"索引待重建（待写入 {status.pending}，待清理 {status.awaiting_delete}）"
        return f"索引可用（{status.indexed} 条）"

    # 更新 SQLite 已提交的记录，保留失败时持久化的索引状态
    async def _updated(
        self, scope: str, items: list[dict[str, Any]],
    ) -> KnowledgeManageResult:
        try:
            await asyncio.to_thread(self._retriever.refresh, scope)
        except IndexUnavailable as exc:
            return KnowledgeManageResult(items=items, index_status=str(exc))
        return KnowledgeManageResult(items=items, index_status=self._index_status(scope))

    # 把检索命中的正文和定位交给经过本地作用域核验的终端
    def _evidence_item(
        self, hit: EvidenceHit, history: TranscriptAccess | None = None,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "id": hit.ref.source_id, "title": hit.title, "content": hit.text,
            "scope": hit.scope, "locator": hit.ref.locator, "ref": hit.ref.model_dump(mode="json"),
        }
        if hit.ref.source_kind in {"memory", "representation", "episode", "procedural"}:
            records = self._memory.source_notes(hit)
            if hit.ref.source_kind != "representation":
                record = records[0]
                result.update(
                    category=record.category, important=record.important,
                    status=record.status, revision=record.revision,
                )
            result["sources"] = [
                self._source_item(source, history)
                for record in records for source in record.sources
            ]
            if hit.ref.source_kind == "representation":
                result["source_notes"] = [record.model_dump(mode="json", exclude={"sources"})
                                          for record in records]
        return result

    # 核验已登记来源的可读状态，并保留原有定位。
    def _source_item(
        self, source: MemorySource, history: TranscriptAccess | None,
    ) -> dict[str, Any]:
        if source.session_id is None:
            return source.model_dump(mode="json")
        result = (
            self._transcripts.get_source(history, source)
            if self._transcripts is not None and history is not None else None
        )
        if result is None or result.source is None:
            hidden = {"text", "content_hash"}
            if has_credential(source.locator):
                hidden.add("locator")
            return {
                **source.model_dump(mode="json", exclude=hidden),
                "status": "unavailable",
            }
        return {**result.source.model_dump(mode="json"), "status": result.status}

    # 返回指定会话当前获得授权的历史片段。
    async def search_history(
        self, session_id: str, workspace_id: str | None, query: str, *,
        session_ids: list[str], offset: int, limit: int,
    ) -> KnowledgeManageResult:
        if self._transcripts is None:
            raise StoreError("当前服务没有会话历史入口")
        scope = workspace_id or "personal"
        grant = self.ensure_default_access(session_id, workspace_id)
        if scope not in grant.scopes:
            raise StoreError("请授权当前会话访问该范围的历史")
        history_access = TranscriptAccess(session_id, self.recipient, grant, scope)
        sources = await asyncio.to_thread(
            self._transcripts.search, history_access, query,
            session_ids=session_ids or [session_id], offset=offset, limit=limit,
        )
        return KnowledgeManageResult(items=[{
            **source.model_dump(mode="json"), "content": source.text, "status": "raw",
            "id": f"{source.session_id}:{source.run_id}:{source.locator}",
            "title": source.locator,
        } for source in sources])

    # 汇总队列进度、待审建议和已提交变更游标。
    def _automation_status(self, scope: str) -> dict[str, Any]:
        status = self.worker.status(scope).model_dump(mode="json")
        status["pending_review_count"] = self._memory.pending_review_count(scope)
        status["latest_change"] = self._memory.latest_change(scope)
        return status

    # 返回当前会话的授权和本项目的后台任务状态
    def _status(
        self, session_id: str | None, workspace_id: str | None,
    ) -> KnowledgeManageResult:
        grant = (
            self.ensure_default_access(session_id, workspace_id)
            if session_id else SessionAccess()
        )
        project_automation = self._automation_status(workspace_id) if workspace_id else None
        return KnowledgeManageResult(
            recipient=self.recipient,
            project=workspace_id is not None and workspace_id in grant.scopes,
            personal="personal" in grant.scopes,
            important=grant.important,
            automation=project_automation,
            memory_revision=2,
            project_automation=project_automation,
            personal_automation=self._automation_status("personal"),
            retrieval_services=list(self._retrieval_services),
        )

    # 处理知识库管理操作，工作区归属已经由 IPC 入口核验
    async def manage(
        self, cmd: KnowledgeManageCommand, workspace_id: str | None,
        workspace_root: Path | None, notes: str = "",
    ) -> KnowledgeManageResult:
        action = cmd.action
        if action in {"status", "authorize", "automation", "configure_automation"}:
            if action == "authorize":
                if cmd.recipient != self.recipient and (cmd.project or cmd.personal):
                    raise StoreError("请确认当前模型接收端")
                self._access.configure(
                    _required(cmd.session_id, "会话"), workspace_id, self.recipient,
                    cmd.project, cmd.personal, cmd.important,
                )
            if action in {"automation", "configure_automation"}:
                scope = (
                    "personal" if action == "configure_automation" and cmd.scope == "personal"
                    else _required(workspace_id, "项目")
                )
                enabled = _required(cmd.enabled, "启用状态")
                mode = cmd.mode if enabled and action == "configure_automation" else None
                if enabled and action == "configure_automation" and mode is None:
                    raise StoreError("请选择写入模式")
                await asyncio.to_thread(
                    self.worker.configure, scope, enabled=enabled,
                    recipient=cmd.recipient or "", mode=mode,
                )
            return await asyncio.to_thread(self._status, cmd.session_id, workspace_id)

        scope = "personal" if cmd.scope == "personal" else _required(workspace_id, "项目")
        if action == "history":
            if cmd.scope != "project":
                raise StoreError("会话历史查询需要项目范围")
            return await self.search_history(
                _required(cmd.session_id, "发起查询的会话"), workspace_id,
                _required(cmd.query, "搜索内容"), session_ids=cmd.history_session_ids,
                offset=cmd.offset, limit=cmd.limit,
            )
        if action == "memories":
            if cmd.memory_revision == 2 and cmd.record_status == "disabled" and not cmd.category:
                items = [
                    _memory_item(record)
                    for record in self._memory.list_memories(scope, status="disabled")
                ] + [
                    _memory_item(record) for record in self._memory.list_representations(scope)
                ]
                items.sort(key=lambda record: (record["updated_at"], record["id"]), reverse=True)
                items = items[cmd.offset:cmd.offset + cmd.limit]
            elif cmd.memory_revision == 2:
                records = self._memory.list_memories(
                    scope, category=cmd.category, status=cmd.record_status,
                    offset=cmd.offset, limit=cmd.limit,
                )
                items = [_memory_item(record) for record in records]
            else:
                items = [
                    _memory_item(record) for record in self._memory.list_memories(scope)
                    if record.category not in {"goal", "rule"}
                ]
            return KnowledgeManageResult(
                items=items,
                index_status=self._index_status(scope),
            )
        if action == "save":
            if cmd.category in {"goal", "rule"} and cmd.memory_revision != 2:
                raise StoreError("请使用新版记忆管理器保存该类别")
            memory = self._memory.save_memory(
                scope, _required(cmd.content, "记忆正文"), cmd.category or "fact",
                memory_id=cmd.id, expected_revision=cmd.expected_revision,
                important=cmd.important,
            )
            return await self._updated(scope, [_memory_item(memory)])
        if action == "delete":
            self._memory.delete_memory(
                scope, _required(cmd.id, "记忆 ID"), _required(cmd.expected_revision, "修订"),
            )
            return await self._updated(scope, [])
        if action == "representations":
            return KnowledgeManageResult(items=[
                _memory_item(record) for record in self._memory.list_representations(scope)
            ], index_status=self._index_status(scope))
        if action == "propose_theme":
            raise StoreError("主题发布已停用，请在 Memory 或 Dreaming 管理记忆")
        if action in {"disable_representation", "delete_representation"}:
            target = MemoryTarget(
                memory_id=_required(cmd.id, "主题 ID"),
                revision=_required(cmd.expected_revision, "修订"),
            )
            if action == "disable_representation":
                record = self._memory.disable_representation(scope, target)
                return await self._updated(scope, [_memory_item(record)])
            self._memory.delete_representation(scope, target)
            return await self._updated(scope, [])
        if action == "documents":
            documents = self._rag.list_documents(scope)
            return KnowledgeManageResult(
                items=[_document_item(record) for record in documents],
                index_status=self._index_status(scope),
            )
        if action == "import":
            try:
                document = await asyncio.to_thread(
                    self._rag.ingest, scope, Path(_required(cmd.path, "文件路径")),
                    project_root=workspace_root if cmd.scope == "project" else None,
                )
            except sqlite3.IntegrityError as exc:
                raise StoreError("文档分块定位冲突，无法写入索引") from exc
            return await self._updated(scope, [_document_item(document)])
        if action == "remove_document":
            self._rag.remove(
                scope, _required(cmd.id, "文档 ID"), _required(cmd.expected_revision, "修订"),
            )
            return await self._updated(scope, [])
        if action == "rebuild":
            await asyncio.to_thread(self._rag.rebuild_index, scope)
            return KnowledgeManageResult(index_status=self._index_status(scope))
        if action == "search":
            hits: list[EvidenceHit] = []
            query = _required(cmd.query, "搜索内容")
            if cmd.kind in (None, "memory"):
                hits.extend(await asyncio.to_thread(
                    self._memory.search, SessionAccess(scopes=(scope,)), query,
                    category=cmd.category if cmd.memory_revision == 2 else None,
                ))
            if cmd.kind in (None, "document"):
                hits.extend(await asyncio.to_thread(
                    self._rag.search, (scope,), query,
                ))
            return KnowledgeManageResult(items=[self._evidence_item(hit) for hit in hits])
        if action == "source":
            raw_ref = _required(cmd.ref, "来源引用")
            if isinstance(raw_ref, dict) and (
                "source_type" in raw_ref or raw_ref.get("source_kind") == "tool"
            ):
                locator = str(raw_ref.get("locator") or raw_ref.get("uri") or "")
                uri = str(raw_ref.get("uri") or locator or "tool")
                source_type = str(raw_ref.get("source_type") or "tool")
                return KnowledgeManageResult(items=[{
                    "id": locator or uri,
                    "title": f"工具一手观测（{source_type}）",
                    "content": f"来源定位：{locator or uri}（一手工具观测无需额外检索验证）",
                    "scope": scope,
                    "locator": locator,
                    "ref": dict(raw_ref),
                }])
            ref = EvidenceRef.model_validate(raw_ref)
            hit = (
                self._rag.resolve((scope,), ref) if ref.source_kind == "knowledge"
                else self._memory.resolve(SessionAccess(scopes=(scope,)), ref)
            )
            if hit is None:
                raise StoreError("该来源不可访问，或其修订已变化")
            history = None
            if cmd.session_id:
                grant = self.ensure_default_access(cmd.session_id, workspace_id)
                if scope in grant.scopes:
                    history = TranscriptAccess(cmd.session_id, self.recipient, grant, scope)
            item = await asyncio.to_thread(self._evidence_item, hit, history)
            return KnowledgeManageResult(items=[item])
        if action in {"pending", "themes"}:
            drafts = self._memory.list_suggestions(scope)
            version = (
                self.worker.status(scope).version if cmd.memory_revision == 2 and drafts else None
            )
            return KnowledgeManageResult(items=[
                {
                    **draft.model_dump(mode="json"), "id": draft.suggestion_id,
                    "title": (draft.title or "主题摘要") if draft.operation == "theme"
                    else draft.operation,
                    "content": draft.text,
                    "current": [_memory_item(record) for record in draft.current],
                    **({"previous_automation": (
                        draft.automation_version is not None and draft.automation_version != version
                    )} if version is not None else {}),
                }
                for draft in drafts
                if (action != "themes" or draft.operation == "theme")
                and (cmd.memory_revision == 2 or draft.category not in {"goal", "rule"})
            ])
        if action == "changes":
            changes = self._memory.list_changes(scope, offset=cmd.offset, limit=cmd.limit)
            return KnowledgeManageResult(items=[
                {**change.model_dump(mode="json"), "id": change.change_id} for change in changes
            ])
        if action == "undo_change":
            restored = self._memory.undo_change(scope, _required(cmd.id, "变更 ID"))
            return await self._updated(scope, [_memory_item(record) for record in restored])
        if action == "review":
            if cmd.items and cmd.id:
                raise StoreError("请明确选择单条或批量审核")
            ids = [item.id for item in cmd.items] or [_required(cmd.id, "建议 ID")]
            edits = [item.content for item in cmd.items if item.content is not None]
            if len(edits) > 1 or edits and cmd.content is not None:
                raise StoreError("每次只能编辑一项建议")
            accept = _required(cmd.enabled, "审核结果")
            reviewed = self._memory.review_suggestions(
                scope, ids, accept, text=edits[0] if edits else cmd.content,
            )
            return await self._updated(scope, [_memory_item(record) for record in reviewed])

        if not cmd.session_id or (cmd.memory_revision != 2 and cmd.scope != "project"):
            raise StoreError("请选择项目内的会话笔记")
        if action == "notes":
            return KnowledgeManageResult(items=[{"content": notes}])
        if scope != (workspace_id or "personal"):
            raise StoreError("会话笔记只能在所属范围创建建议")
        selected = _required(cmd.query, "笔记原文")
        start = notes.find(selected)
        if start < 0:
            raise StoreError("笔记原文已变化，请重新选择")
        line = notes.count("\n", 0, start) + 1
        draft = SuggestionDraft(
            operation="create", text=_required(cmd.content, "候选正文"),
            category=cmd.category or "fact", reason="用户选择会话笔记",
            sources=[MemorySource(
                session_id=cmd.session_id, text=selected,
                locator=f"notes.md · 第 {line}–{line + selected.count(chr(10))} 行",
            )],
        )
        new_ids = self._memory.stage_suggestions(scope, [draft])
        return KnowledgeManageResult(items=[{"id": draft_id} for draft_id in new_ids])
