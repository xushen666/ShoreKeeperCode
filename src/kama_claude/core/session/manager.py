from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from kama_claude.core.bus.envelope import INVALID_PARAMS, HandlerError
from kama_claude.core.bus.events import (
    SessionClosedEvent,
    SessionCreatedEvent,
    SessionMessageReceivedEvent,
    SessionResumedEvent,
    SessionWaitingForInputEvent,
    SkillInvokedEvent,
)
from kama_claude.core.events.bus import EventBus
from kama_claude.core.runs import new_run_id
from kama_claude.core.session.model import Session, SessionMode, SessionStatus
from kama_claude.core.session.store import SessionStore
from kama_claude.core.skills.loader import Skill, SkillLoader
from kama_claude.core.tool_config import ToolConfigError

if TYPE_CHECKING:
    from kama_claude.core.bus.commands import SessionListItem
    from kama_claude.core.llm.base import LLMProvider
    from kama_claude.core.runner import AgentRunner

SESSION_NOT_FOUND = -32010
SESSION_CLOSED = -32011
SESSION_BUSY = -32012
SESSION_READ_FAILED = -32013
SESSION_READ_ONLY = -32014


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
    ) -> None:
        self._store = store
        self._runner_factory = runner_factory
        self._bus = bus
        self._provider = provider
        self._sessions: dict[str, Session] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._active_runs: set[str] = set()
        self._skill_loader = SkillLoader()

    # 创建新 session 并写入 meta.json
    async def create(self, mode: SessionMode, title: str = "") -> Session:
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
        )
        self._sessions[sid] = session
        self._locks[sid] = asyncio.Lock()
        self._store.write_meta(session)
        await self._bus.publish(SessionCreatedEvent(session_id=sid, mode=mode, ts=ts))
        return session

    # 读取磁盘索引和当前进程的会话状态，按更新时间返回会话
    def list_sessions(self) -> list[SessionListItem]:
        try:
            session_ids = self._store.session_ids()
        except OSError as exc:
            raise HandlerError(SESSION_READ_FAILED, "无法读取会话目录") from exc
        sessions = [self._describe(self._load_session(sid)) for sid in session_ids]
        return sorted(sessions, key=lambda item: (item.updated_at, item.session_id), reverse=True)

    # 返回指定会话的元数据和运行状态
    def describe(self, sid: str) -> SessionListItem:
        return self._describe(self._get_session(sid))

    # 为会话选择器构建当前状态的快照
    def _describe(self, session: Session) -> SessionListItem:
        from kama_claude.core.bus.commands import SessionListItem

        return SessionListItem(
            session_id=session.id,
            mode=session.mode,
            status=session.status,
            title=session.title,
            updated_at=session.updated_at,
            run_ids=session.run_ids,
            busy=session.id in self._active_runs,
        )

    # 验证并展开 Skill，在运行开始前报告无效配置
    def prepare_message(self, content: str) -> PreparedMessage:
        parts = content[1:].split(None, 1) if content.startswith("/") else []
        if parts:
            try:
                skill = self._skill_loader.resolve(parts[0])
            except ToolConfigError as exc:
                raise HandlerError(INVALID_PARAMS, str(exc)) from exc
            if skill is not None:
                arguments = parts[1] if len(parts) > 1 else ""
                return PreparedMessage(
                    content, self._skill_loader.render_prompt(skill, arguments), skill, arguments,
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
    ) -> str:
        session = self._get_session(sid)
        lock = self._locks[sid]
        if lock.locked():
            raise HandlerError(SESSION_BUSY, "session busy")

        async with lock:
            if session.status == "closed":
                raise HandlerError(SESSION_CLOSED, "session already closed")
            if session.mode == "one_shot" and session.run_ids:
                raise HandlerError(SESSION_READ_ONLY, "一次性运行的历史记录为只读")

            prepared = prepared or self.prepare_message(content)
            self._read_history(session)
            run_id = run_id or new_run_id()
            self._active_runs.add(sid)
            try:
                event = await self._run_message(session, prepared, run_id)
            finally:
                self._active_runs.remove(sid)
        await self._bus.publish(event)
        return run_id

    # 在会话锁内记录消息、执行运行并保存完成状态
    async def _run_message(
        self, session: Session, prepared: PreparedMessage, run_id: str,
    ) -> SessionClosedEvent | SessionWaitingForInputEvent:
        sid = session.id
        self._store.append_message(sid, "user", prepared.content)
        if not session.title:
            session.title = prepared.content[:40]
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

        runner = self._runner_factory()
        await runner.run_and_capture(
            prepared.goal,
            run_id=run_id,
            session=session,
            store=self._store,
            system_prompt_override=skill.system_prompt_template if skill else None,
            tool_whitelist=skill.allowed_tools if skill else None,
        )

        session.updated_at = _now()
        if session.mode == "one_shot":
            session.status = "closed"
            self._store.write_meta(session)
            return SessionClosedEvent(session_id=sid, ts=session.updated_at)
        session.status = "waiting_for_input"
        self._store.write_meta(session)
        return SessionWaitingForInputEvent(
            session_id=sid, last_run_id=run_id, ts=session.updated_at,
        )

    # 关闭指定 session 并更新 meta.json
    async def close(self, sid: str) -> None:
        session = self._get_session(sid)
        lock = self._locks[sid]
        if lock.locked():
            raise HandlerError(SESSION_BUSY, "session busy")
        async with lock:
            session.status = "closed"
            session.updated_at = _now()
            self._store.write_meta(session)
            await self._bus.publish(SessionClosedEvent(session_id=sid, ts=session.updated_at))

    # 将已关闭的聊天恢复为可输入状态
    async def reopen(self, sid: str) -> SessionStatus:
        session = self._get_session(sid)
        lock = self._locks[sid]
        if lock.locked():
            raise HandlerError(SESSION_BUSY, "session busy")
        async with lock:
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

    # 手动压缩指定 session 的 thread，将摘要持久化写入 thread.jsonl
    async def compact(self, sid: str, focus: str = "") -> Any:
        session = self._get_session(sid)
        lock = self._locks[sid]
        if lock.locked():
            raise HandlerError(SESSION_BUSY, "session busy")
        if self._provider is None:
            raise HandlerError(-32020, "provider not available for compaction")
        async with lock:
            if session.status == "closed":
                raise HandlerError(SESSION_CLOSED, "session already closed")
            if session.mode != "chat":
                raise HandlerError(SESSION_READ_ONLY, "一次性运行的历史记录为只读")
            from kama_claude.core.bus.commands import SessionCompactResult
            from kama_claude.core.compact.compactor import Compactor
            messages = self._store.read_messages(sid)
            session_dir = self._store.session_dir(sid)
            compactor = Compactor(self._bus, session_dir, sid)
            result = await compactor.compact_messages(messages, self._provider, focus=focus)
            if result is None:
                raise HandlerError(-32021, "compaction failed or not beneficial")
            self._store.write_compacted(sid, [
                {"role": "user", "content": result.summary_text},
                {"role": "assistant", "content": "Understood, I'll continue from this summary."},
            ])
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
