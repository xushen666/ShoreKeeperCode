from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from shorekeeper.core.bus.envelope import INVALID_PARAMS, HandlerError
from shorekeeper.core.bus.events import (
    ContextCompactedEvent,
    SessionClosedEvent,
    SessionCreatedEvent,
    SessionMessageReceivedEvent,
    SessionResumedEvent,
    SessionWaitingForInputEvent,
    SkillInvokedEvent,
)
from shorekeeper.core.events.bus import EventBus
from shorekeeper.core.runs import new_run_id
from shorekeeper.core.session.model import Session, SessionMode, SessionStatus
from shorekeeper.core.session.store import SessionStore
from shorekeeper.core.skills.loader import Skill, SkillLoader
from shorekeeper.core.tool_config import ToolConfigError
from shorekeeper.core.workspace import WorkspaceError, WorkspaceStore

if TYPE_CHECKING:
    from shorekeeper.core.bus.commands import SessionListItem
    from shorekeeper.core.dreaming.worker import DreamingWorker
    from shorekeeper.core.llm.base import LLMProvider
    from shorekeeper.core.runner import AgentRunner, RunOutcome

SESSION_NOT_FOUND = -32010
SESSION_CLOSED = -32011
SESSION_BUSY = -32012
SESSION_READ_FAILED = -32013
SESSION_READ_ONLY = -32014

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class PreparedMessage:
    content: str
    goal: str
    skill: Skill | None = None
    skill_arguments: str = ""


# 返回当前 UTC 时间的 ISO 8601 字符串
def _now() -> str:
    return datetime.now(UTC).isoformat()


class SessionManager:
    # 初始化会话管理器，接入文件存储、runner 工厂、事件总线和可选的 LLM provider（用于手动压缩）
    def __init__(
        self,
        store: SessionStore,
        runner_factory: Callable[[], AgentRunner],
        bus: EventBus,
        provider: LLMProvider | None = None,
        workspace_store: WorkspaceStore | None = None,
        memory_worker: DreamingWorker | None = None,
    ) -> None:
        self._store = store
        self._runner_factory = runner_factory
        self._bus = bus
        self._provider = provider
        self._workspaces = workspace_store
        self._memory_worker = memory_worker
        self._sessions: dict[str, Session] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._active_runs: set[str] = set()
        self._skill_loader = SkillLoader()

    # 创建新 session 并写入 meta.json
    async def create(
        self, mode: SessionMode, title: str = "", *, workspace_id: str | None = None,
    ) -> Session:
        if workspace_id is not None:
            self._workspace_root(workspace_id)
        sid = f"sess-{uuid.uuid4().hex[:12]}"
        ts = _now()
        session = Session(
            id=sid,
            mode=mode,
            status="active",
            title=title,
            created_at=ts,
            updated_at=ts,
            run_ids=[],
            workspace_id=workspace_id,
            project_history_start=0 if workspace_id is not None else None,
        )
        self._store.write_meta(session)
        self._sessions[sid] = session
        self._locks[sid] = asyncio.Lock()
        await self._bus.publish(SessionCreatedEvent(session_id=sid, mode=mode, ts=ts))
        return session

    # 读取磁盘索引和当前进程的会话状态，按更新时间返回会话
    def list_sessions(
        self, *, workspace_id: str | None = None, unassigned_only: bool = False,
    ) -> list[SessionListItem]:
        try:
            session_ids = self._store.session_ids()
        except OSError as exc:
            raise HandlerError(SESSION_READ_FAILED, "无法读取会话目录") from exc
        sessions = [self._describe(self._load_session(sid)) for sid in session_ids]
        if workspace_id is not None or unassigned_only:
            sessions = [item for item in sessions if item.workspace_id == workspace_id]
        return sorted(sessions, key=lambda item: (item.updated_at, item.session_id), reverse=True)

    # 返回指定会话的元数据和运行状态
    def describe(self, sid: str) -> SessionListItem:
        return self._describe(self._get_session(sid))

    # 判断工作区是否有任何会话正在运行
    def workspace_busy(self, workspace_id: str) -> bool:
        return any(
            (self._sessions[sid].workspace_id or "personal") == workspace_id
            for sid in self._active_runs.copy()
        )

    # 从实际会话目录读取用户可选择的笔记内容
    def knowledge_notes(self, sid: str) -> str:
        self._get_session(sid)
        return self._store.read_notes(sid)

    # 为会话选择器构建当前状态的快照
    def _describe(self, session: Session) -> SessionListItem:
        from shorekeeper.core.bus.commands import SessionListItem

        return SessionListItem(
            session_id=session.id,
            mode=session.mode,
            status=session.status,
            title=session.title,
            updated_at=session.updated_at,
            run_ids=session.run_ids,
            busy=session.id in self._active_runs,
            workspace_id=session.workspace_id,
        )

    # 重新核对会话绑定的工作区目录
    def _workspace_root(self, workspace_id: str) -> Path:
        if self._workspaces is None:
            raise HandlerError(INVALID_PARAMS, "工作区服务不可用")
        try:
            return self._workspaces.root_for(workspace_id)
        except WorkspaceError as exc:
            raise HandlerError(INVALID_PARAMS, str(exc)) from exc

    # 将未归属的会话绑定到用户选择的项目
    async def bind_workspace(self, sid: str, workspace_id: str) -> None:
        self._get_session(sid)
        lock = self._locks[sid]
        if lock.locked():
            raise HandlerError(SESSION_BUSY, "会话正在运行")
        async with lock:
            session = self._get_session(sid)
            if session.workspace_id == workspace_id:
                return
            if session.workspace_id is not None:
                raise HandlerError(INVALID_PARAMS, "会话已归属其他工作区")
            self._workspace_root(workspace_id)
            bound = replace(
                session, workspace_id=workspace_id, updated_at=_now(),
                project_history_start=len(session.run_ids),
            )
            self._store.write_meta(bound)
            self._sessions[sid] = bound

    # 验证并展开 Skill，在运行开始前报告无效配置
    def prepare_message(self, content: str, workspace_root: Path | None = None) -> PreparedMessage:
        parts = content[1:].split(None, 1) if content.startswith("/") else []
        if parts:
            loader = (
                self._skill_loader if workspace_root is None
                else SkillLoader(workspace_root=workspace_root)
            )
            try:
                skill = loader.resolve(parts[0])
            except ToolConfigError as exc:
                raise HandlerError(INVALID_PARAMS, str(exc)) from exc
            if skill is not None:
                arguments = parts[1] if len(parts) > 1 else ""
                return PreparedMessage(
                    content, loader.render_prompt(skill, arguments), skill, arguments,
                )
        return PreparedMessage(content, content)

    # 验证并追加用户消息，然后启动一轮新的运行
    async def send_message(
        self,
        sid: str,
        content: str,
        *,
        run_id: str | None = None,
        prepared: PreparedMessage | None = None,
        approval_mode: str = "default",
    ) -> str:
        self._get_session(sid)
        lock = self._locks[sid]
        if lock.locked():
            raise HandlerError(SESSION_BUSY, "session busy")

        async with lock:
            session = self._get_session(sid)
            if session.status == "closed":
                raise HandlerError(SESSION_CLOSED, "session already closed")
            if session.mode == "one_shot" and session.run_ids:
                raise HandlerError(SESSION_READ_ONLY, "一次性运行的历史记录为只读")

            workspace_root = (
                self._workspace_root(session.workspace_id)
                if session.workspace_id is not None else None
            )
            prepared = prepared or self.prepare_message(content, workspace_root)
            self._read_history(session)
            run_id = run_id or new_run_id()
            workspace_id = session.workspace_id
            scope = workspace_id or "personal"
            worker = self._memory_worker
            version = None
            if worker is not None:
                try:
                    version = await asyncio.to_thread(worker.snapshot, scope)
                except Exception as exc:
                    log.error("读取记忆授权失败 run_id=%s category=%s",
                              run_id, type(exc).__name__)
            self._active_runs.add(sid)
            cancelled: asyncio.CancelledError | None = None
            try:
                outcome = await self._run_message(
                    session, prepared, run_id, workspace_root, approval_mode=approval_mode,
                )
            except asyncio.CancelledError as exc:
                outcome = None
                cancelled = exc
            finally:
                self._active_runs.remove(sid)
            session.updated_at = _now()
            event: SessionClosedEvent | SessionWaitingForInputEvent
            if session.mode == "one_shot":
                session.status = "closed"
                event = SessionClosedEvent(session_id=sid, ts=session.updated_at)
            else:
                session.status = "waiting_for_input"
                event = SessionWaitingForInputEvent(
                    session_id=sid, last_run_id=run_id, ts=session.updated_at,
                )
            self._store.write_meta(session)
        if (
            outcome is not None and outcome.status == "success"
            and worker is not None and version is not None
        ):
            try:
                await asyncio.to_thread(
                    worker.enqueue, scope, sid, run_id, version, prepared.content,
                )
            except Exception as exc:
                log.error("记忆入队失败 run_id=%s category=%s", run_id, type(exc).__name__)
        await self._bus.publish(event)
        if cancelled is not None:
            raise cancelled
        return run_id

    # 在会话锁内记录消息并执行运行
    async def _run_message(
        self,
        session: Session,
        prepared: PreparedMessage,
        run_id: str,
        workspace_root: Path | None,
        *,
        approval_mode: str = "default",
    ) -> RunOutcome:
        sid = session.id
        self._store.append_message(sid, "user", prepared.content, run_id)
        if not session.title:
            session.title = prepared.content[:40]
        if session.workspace_id is not None and session.project_history_start is None:
            session.project_history_start = len(session.run_ids)
        session.run_ids.append(run_id)
        session.updated_at = _now()
        self._store.write_meta(session)

        if session.status == "waiting_for_input":
            await self._bus.publish(SessionResumedEvent(session_id=sid, ts=_now()))

        await self._bus.publish(
            SessionMessageReceivedEvent(
                session_id=sid, content=prepared.content, run_id=run_id, ts=_now(),
            )
        )

        skill = prepared.skill
        if skill is not None:
            await self._bus.publish(
                SkillInvokedEvent(
                    skill_name=skill.name,
                    arguments=prepared.skill_arguments,
                    run_id=run_id,
                    ts=_now(),
                )
            )

        run = self._runner_factory().run_and_capture
        if workspace_root is not None:
            run = partial(run, workspace_root=workspace_root)
        if approval_mode != "default":
            run = partial(run, approval_mode=approval_mode)
        if skill is not None:
            run = partial(run, root_goal=prepared.skill_arguments or prepared.content)
        return await run(
            prepared.goal,
            run_id=run_id,
            session=session,
            store=self._store,
            system_prompt_override=prepared.goal if skill else None,
            tool_whitelist=skill.allowed_tools if skill else None,
        )

    # 关闭指定 session 并更新 meta.json
    async def close(self, sid: str) -> None:
        self._get_session(sid)
        lock = self._locks[sid]
        if lock.locked():
            raise HandlerError(SESSION_BUSY, "session busy")
        async with lock:
            session = self._get_session(sid)
            session.status = "closed"
            session.updated_at = _now()
            self._store.write_meta(session)
            await self._bus.publish(SessionClosedEvent(session_id=sid, ts=session.updated_at))

    # 将已关闭的聊天恢复为可输入状态
    async def reopen(self, sid: str) -> SessionStatus:
        self._get_session(sid)
        lock = self._locks[sid]
        if lock.locked():
            raise HandlerError(SESSION_BUSY, "session busy")
        async with lock:
            session = self._get_session(sid)
            if session.mode != "chat":
                raise HandlerError(SESSION_READ_ONLY, "一次性运行的历史记录为只读")
            if session.status != "closed":
                return session.status
            self._read_history(session)
            session.status = "waiting_for_input"
            session.updated_at = _now()
            self._store.write_meta(session)
            event = SessionResumedEvent(session_id=sid, ts=session.updated_at)
        await self._bus.publish(event)
        return "waiting_for_input"

    # 手动压缩指定 session 的 thread，生成检查点、更新元数据并广播压缩事件
    async def compact(self, sid: str, focus: str = "") -> Any:
        self._get_session(sid)
        lock = self._locks[sid]
        if lock.locked():
            raise HandlerError(SESSION_BUSY, "session busy")
        if self._provider is None:
            raise HandlerError(-32020, "provider not available for compaction")
        async with lock:
            session = self._get_session(sid)
            if session.status == "closed":
                raise HandlerError(SESSION_CLOSED, "session already closed")
            if session.mode != "chat":
                raise HandlerError(SESSION_READ_ONLY, "一次性运行的历史记录为只读")
            from shorekeeper.core.bus.commands import SessionCompactResult
            from shorekeeper.core.compact.compactor import Compactor
            raw_history = self._store.read_history(sid)
            messages = self._store.read_messages(sid)
            session_dir = self._store.session_dir(sid)
            compactor = Compactor(self._bus, session_dir, sid)
            result = await compactor.compact_messages(messages, self._provider, focus=focus)
            if result is None:
                raise HandlerError(-32021, "compaction failed or not beneficial")
            self._store.write_compaction_checkpoint(
                sid,
                [
                    {"role": "user", "content": result.summary_text},
                    {
                        "role": "assistant",
                        "content": "Understood, I'll continue from this summary.",
                    },
                ],
                source_message_count=len(raw_history),
            )
            session.updated_at = _now()
            self._store.write_meta(session)
            await self._bus.publish(
                ContextCompactedEvent(
                    session_id=sid,
                    run_id="compact",
                    original_tokens=result.original_token_estimate,
                    summary_tokens=result.summary_tokens,
                    ts=session.updated_at,
                )
            )
            return SessionCompactResult(
                summary_tokens=result.summary_tokens,
                saved_tokens=max(0, result.original_token_estimate - result.summary_tokens),
            )

    # 读取指定 session 的完整 thread 历史
    async def get_history(self, sid: str) -> list[dict[str, Any]]:
        return self._read_history(self._get_session(sid))

    # 将历史读取错误转换为结构化的 IPC 错误
    def _read_history(self, session: Session) -> list[dict[str, Any]]:
        sid = session.id
        try:
            return self._store.read_history(sid, require_file=bool(session.run_ids))
        except (OSError, ValueError) as exc:
            raise HandlerError(
                SESSION_READ_FAILED, f"无法读取会话 {sid} 的 thread.jsonl：{exc}",
            ) from exc

    # 按需加载磁盘会话，为此前未加载的会话建立进程内锁
    def _get_session(self, sid: str) -> Session:
        session = self._sessions.get(sid)
        if session is not None:
            return session
        try:
            session_ids = self._store.session_ids()
        except OSError as exc:
            raise HandlerError(SESSION_READ_FAILED, "无法读取会话目录") from exc
        if sid not in session_ids:
            raise HandlerError(SESSION_NOT_FOUND, "session not found")
        return self._load_session(sid)

    # 读取已在目录索引中的会话，并为当前守护进程登记会话锁
    def _load_session(self, sid: str) -> Session:
        session = self._sessions.get(sid)
        if session is not None:
            return session
        try:
            session = self._store.read_meta(sid)
        except (OSError, ValueError, KeyError) as exc:
            raise HandlerError(SESSION_READ_FAILED, f"无法读取会话 {sid} 的 meta.json") from exc
        if session.mode == "one_shot":
            session.status = "closed"
        self._sessions[sid] = session
        self._locks[sid] = asyncio.Lock()
        return session
