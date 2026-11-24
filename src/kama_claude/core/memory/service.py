import asyncio
from pathlib import Path
from typing import Any

from kama_claude.core.bus.commands import KnowledgeManageCommand, KnowledgeManageResult
from kama_claude.core.memory.access import AccessStore, SessionAccess
from kama_claude.core.memory.documents import import_document
from kama_claude.core.memory.evidence import EvidenceRun
from kama_claude.core.memory.retrieval import ContextRetriever, IndexUnavailable
from kama_claude.core.memory.store import (
    DocumentRecord,
    EvidenceHit,
    EvidenceRef,
    MemoryRecord,
    MemorySource,
    MemoryStore,
    StoreError,
    SuggestionDraft,
)
from kama_claude.core.memory.worker import MemoryWorker
from kama_claude.core.session.model import Session


# 校验当前操作需要的参数已填写
def _required[T](value: T | None, field: str) -> T:
    if value is None or isinstance(value, str) and not value.strip():
        raise StoreError(f"请填写 {field}")
    return value


# 返回终端可以查看和编辑的记忆记录
def _memory_item(record: MemoryRecord) -> dict[str, Any]:
    return {
        **record.model_dump(mode="json"), "id": record.memory_id, "content": record.text,
    }


# 返回终端用于选择资料版本的文件信息
def _document_item(record: DocumentRecord) -> dict[str, Any]:
    return {**record.model_dump(mode="json"), "id": record.document_id, "title": record.name}


class KnowledgeService:
    # 组装会话授权、搜索、资料管理和后台任务入口
    def __init__(
        self, store: MemoryStore, retriever: ContextRetriever, access: AccessStore,
        worker: MemoryWorker, recipient: str,
    ) -> None:
        self._store = store
        self._retriever = retriever
        self._access = access
        self.worker = worker
        self.recipient = recipient

    # 只为明确授权且范围当前有效的会话运行创建证据状态
    def evidence(self, session: Session) -> EvidenceRun | None:
        grant = self._access.read(session.id, session.workspace_id, self.recipient)
        if not grant.scopes:
            return None
        return EvidenceRun(
            self._store, self._retriever, self._access, session.id, session.workspace_id,
            self.recipient, grant,
        )

    # 汇总当前作用域中的索引状态供终端显示
    def _index_status(self, scope: str) -> str:
        status = self._store.index_status(scope)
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
    def _evidence_item(self, hit: EvidenceHit) -> dict[str, Any]:
        result: dict[str, Any] = {
            "id": hit.ref.source_id, "title": hit.title, "content": hit.text,
            "scope": hit.scope, "locator": hit.ref.locator, "ref": hit.ref.model_dump(mode="json"),
        }
        if hit.ref.source_kind == "memory":
            record = self._store.get_memory(hit.scope, hit.ref.source_id)
            result["sources"] = [source.model_dump(mode="json") for source in record.sources]
        return result

    # 返回当前会话的授权和本项目的后台任务状态
    def _status(
        self, session_id: str | None, workspace_id: str | None,
    ) -> KnowledgeManageResult:
        grant = (
            self._access.read(session_id, workspace_id, self.recipient)
            if session_id else SessionAccess()
        )
        return KnowledgeManageResult(
            recipient=self.recipient,
            project=workspace_id is not None and workspace_id in grant.scopes,
            personal="personal" in grant.scopes,
            important=grant.important,
            automation=self.worker.status(workspace_id).model_dump(mode="json")
            if workspace_id else None,
        )

    # 处理知识库管理操作，工作区归属已经由 IPC 入口核验
    async def manage(
        self, cmd: KnowledgeManageCommand, workspace_id: str | None,
        workspace_root: Path | None, notes: str = "",
    ) -> KnowledgeManageResult:
        action = cmd.action
        if action in {"status", "authorize", "automation"}:
            if action == "authorize":
                if cmd.recipient != self.recipient and (cmd.project or cmd.personal):
                    raise StoreError("请确认当前模型接收端")
                self._access.configure(
                    _required(cmd.session_id, "会话"), workspace_id, self.recipient,
                    cmd.project, cmd.personal, cmd.important,
                )
            if action == "automation":
                self.worker.configure(
                    _required(workspace_id, "项目"), enabled=_required(cmd.enabled, "启用状态"),
                    recipient=cmd.recipient or "",
                )
            return self._status(cmd.session_id, workspace_id)

        scope = "personal" if cmd.scope == "personal" else _required(workspace_id, "项目")
        if action == "memories":
            records = self._store.list_memories(scope)
            return KnowledgeManageResult(
                items=[_memory_item(record) for record in records],
                index_status=self._index_status(scope),
            )
        if action == "save":
            memory = self._store.save_memory(
                scope, _required(cmd.content, "记忆正文"), cmd.category or "fact",
                memory_id=cmd.id, expected_revision=cmd.expected_revision,
                important=cmd.important,
            )
            return await self._updated(scope, [_memory_item(memory)])
        if action == "delete":
            self._store.delete_memory(
                scope, _required(cmd.id, "记忆 ID"), _required(cmd.expected_revision, "修订"),
            )
            return await self._updated(scope, [])
        if action == "documents":
            documents = self._store.list_documents(scope)
            return KnowledgeManageResult(
                items=[_document_item(record) for record in documents],
                index_status=self._index_status(scope),
            )
        if action == "import":
            document = await asyncio.to_thread(
                import_document, self._store, scope, Path(_required(cmd.path, "文件路径")),
                project_root=workspace_root if cmd.scope == "project" else None,
            )
            return await self._updated(scope, [_document_item(document)])
        if action == "remove_document":
            self._store.delete_document(
                scope, _required(cmd.id, "文档 ID"), _required(cmd.expected_revision, "修订"),
            )
            return await self._updated(scope, [])
        if action == "rebuild":
            await asyncio.to_thread(self._retriever.rebuild, scope)
            return KnowledgeManageResult(index_status=self._index_status(scope))
        if action == "search":
            hits: list[EvidenceHit] = []
            if cmd.kind in (None, "memory"):
                hits.extend(await asyncio.to_thread(
                    self._retriever.search, (scope,), "memory", _required(cmd.query, "搜索内容"),
                    limit=3,
                ))
            if cmd.kind in (None, "document"):
                hits.extend(await asyncio.to_thread(
                    self._retriever.search, (scope,), "knowledge", _required(cmd.query, "搜索内容"),
                    limit=5,
                ))
            return KnowledgeManageResult(items=[self._evidence_item(hit) for hit in hits])
        if action == "source":
            ref = EvidenceRef.model_validate(_required(cmd.ref, "来源引用"))
            hit = self._store.resolve((scope,), ref)
            if hit is None:
                raise StoreError("该来源不可访问，或其修订已变化")
            return KnowledgeManageResult(items=[self._evidence_item(hit)])
        if action in {"pending", "themes"}:
            drafts = self._store.list_suggestions(scope)
            return KnowledgeManageResult(items=[
                {
                    **draft.model_dump(mode="json"), "id": draft.suggestion_id,
                    "title": "主题摘要" if draft.operation == "theme" else draft.operation,
                    "content": draft.text,
                    "current": [_memory_item(record) for record in draft.current],
                }
                for draft in drafts if action != "themes" or draft.operation == "theme"
            ])
        if action == "review":
            if cmd.items and cmd.id:
                raise StoreError("请明确选择单条或批量审核")
            ids = [item.id for item in cmd.items] or [_required(cmd.id, "建议 ID")]
            edits = [item.content for item in cmd.items if item.content is not None]
            if len(edits) > 1 or edits and cmd.content is not None:
                raise StoreError("每次只能编辑一项建议")
            accept = _required(cmd.enabled, "审核结果")
            records = self._store.review_suggestions(
                scope, ids, accept, text=edits[0] if edits else cmd.content,
            )
            return await self._updated(scope, [_memory_item(record) for record in records])

        if cmd.scope != "project" or not cmd.session_id:
            raise StoreError("请选择项目内的会话笔记")
        if action == "notes":
            return KnowledgeManageResult(items=[{"content": notes}])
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
        new_ids = self._store.add_suggestions(scope, [draft])
        return KnowledgeManageResult(items=[{"id": draft_id} for draft_id in new_ids])
