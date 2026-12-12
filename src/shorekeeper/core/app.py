from __future__ import annotations

import asyncio
import datetime
import fnmatch
import json
import logging
import os
import signal
import time
from datetime import UTC
from pathlib import Path
from types import FrameType
from typing import Any

from pydantic import BaseModel

import shorekeeper
from shorekeeper.core.access import AccessStore
from shorekeeper.core.bus.commands import (
    AgentCancelCommand,
    AgentCancelResult,
    AgentRunCommand,
    AgentRunResult,
    CoreShutdownCommand,
    CoreShutdownResult,
    EventSubscribeCommand,
    EventSubscribeResult,
    KnowledgeManageCommand,
    KnowledgeManageResult,
    McpListCommand,
    McpListResult,
    McpServerSummary,
    PermissionRespondCommand,
    PermissionRespondResult,
    PongResult,
    SessionBindWorkspaceCommand,
    SessionBindWorkspaceResult,
    SessionCancelCommand,
    SessionCancelResult,
    SessionCloseCommand,
    SessionCloseResult,
    SessionCompactCommand,
    SessionCompactResult,
    SessionControlCommand,
    SessionControlResult,
    SessionCreateCommand,
    SessionCreateResult,
    SessionGetHistoryCommand,
    SessionGetHistoryResult,
    SessionGetNotesCommand,
    SessionListCommand,
    SessionListResult,
    SessionReopenCommand,
    SessionReopenResult,
    SessionSearchHistoryCommand,
    SessionSendMessageCommand,
    SessionSendMessageResult,
    WorkspaceListCommand,
    WorkspaceListResult,
    WorkspaceRegisterCommand,
    WorkspaceRegisterResult,
)
from shorekeeper.core.bus.envelope import INVALID_PARAMS, EventPushEnvelope, HandlerError
from shorekeeper.core.config import ShoreKeeperConfig, get_config
from shorekeeper.core.dreaming.pipeline import DREAMING_MAX_OUTPUT_TOKENS
from shorekeeper.core.dreaming.worker import DreamingWorker
from shorekeeper.core.events.bus import EventBus
from shorekeeper.core.knowledge_service import KnowledgeService
from shorekeeper.core.llm.factory import create_llm_provider, has_llm_credentials, llm_recipient
from shorekeeper.core.logging_setup import setup_logging
from shorekeeper.core.mcp.server import McpServerManager
from shorekeeper.core.memory.manager import MemoryManager
from shorekeeper.core.permissions.manager import PermissionManager
from shorekeeper.core.permissions.storage import load_policy_file
from shorekeeper.core.rag.pipeline import RAGPipeline
from shorekeeper.core.retrieval.base import StoreError
from shorekeeper.core.retrieval.hybrid import HybridRetriever
from shorekeeper.core.runner import AgentRunner
from shorekeeper.core.runs import events_file, new_run_id
from shorekeeper.core.session import SessionManager, SessionStore
from shorekeeper.core.session.transcripts import TranscriptMemory
from shorekeeper.core.storage.sqlite_store import SQLiteStore
from shorekeeper.core.trace.record import TraceRecord, classify_fault_layer
from shorekeeper.core.trace.writer import TraceWriter
from shorekeeper.core.transport.ipc_broadcaster import IpcEventBroadcaster
from shorekeeper.core.transport.socket_server import (
    SocketServer,
    get_connection_writer,
    writer_lock,
)
from shorekeeper.core.workbench import Turn, current_turn
from shorekeeper.core.workspace import WorkspaceError, WorkspaceStore

logger = logging.getLogger(__name__)


def _now() -> str:
    return datetime.datetime.now(UTC).isoformat()


class CoreApp:
    def __init__(self) -> None:
        self._start_time = time.monotonic()
        self._bus = EventBus()
        self._broadcaster: IpcEventBroadcaster | None = None
        self._trace: TraceWriter | None = None
        self._config: ShoreKeeperConfig | None = None
        self._running_runs: set[asyncio.Task[Any]] = set()
        self._turns: dict[str, Turn] = {}
        self._run_tasks: dict[str, tuple[str, asyncio.Task[Any]]] = {}
        self._session_tasks: dict[str, tuple[str, asyncio.Task[Any]]] = {}
        self._writer_sessions: dict[asyncio.StreamWriter, set[str]] = {}
        self._sessions: SessionManager | None = None
        self._workspaces: WorkspaceStore | None = None
        self._permission_manager: PermissionManager | None = None
        self._mcp_manager: McpServerManager | None = None
        self._knowledge: KnowledgeService | None = None
        self._shutdown_event: asyncio.Event | None = None

    # 响应优雅停机 RPC 请求并触发主循环退出
    async def _shutdown_handler(self, params: dict[str, Any]) -> CoreShutdownResult:
        CoreShutdownCommand.model_validate(params)
        if self._shutdown_event is not None:
            self._shutdown_event.set()
        return CoreShutdownResult()

    # 处理 core.ping 请求，返回服务版本、运行时长和接收时间
    async def _ping_handler(self, params: dict[str, Any]) -> PongResult:
        client = params.get("client", "unknown")
        logger.debug("ping from %s", client)
        return PongResult(
            model=self._config.llm.default_model if self._config else "",
            model_configured=bool(self._config and has_llm_credentials(self._config.llm)),
            workbench_version=1,
            server_version=shorekeeper.__version__,
            uptime_ms=int((time.monotonic() - self._start_time) * 1000),
            received_at=datetime.datetime.now(datetime.UTC).isoformat(),
        )

    # 将 EventBus 事件写入 trace（作为 EventBus 订阅者），附带五层故障定位标签
    async def _trace_event_handler(self, event: BaseModel) -> None:
        assert self._trace is not None
        if getattr(event, "transient", False):
            return
        event_dict = event.model_dump()
        event_type = str(event_dict.get("type", ""))
        raw_elapsed = event_dict.get("elapsed_ms")
        self._trace.emit(
            TraceRecord(
                ts=_now(),
                direction="CORE",
                layer="event",
                kind="event",
                run_id=event_dict.get("run_id"),
                fault_layer=classify_fault_layer(event_type, event_dict),
                latency_ms=int(raw_elapsed) if isinstance(raw_elapsed, int) else None,
                error_class=event_dict.get("error_class"),
                data=event_dict,
            )
        )

    # 启动一次 agent run：异步创建运行任务并登记追踪映射后立即返回 run_id
    async def _agent_run_handler(self, params: dict[str, Any]) -> AgentRunResult:
        assert self._sessions is not None
        cmd = AgentRunCommand.model_validate(params)
        prepared = self._sessions.prepare_message(cmd.goal)
        session = await self._sessions.create(mode="one_shot", title=cmd.goal[:40])
        run_id = new_run_id()
        writer = self._current_writer()
        if writer is not None:
            self._writer_sessions.setdefault(writer, set()).add(session.id)
        run_task = asyncio.create_task(
            self._sessions.send_message(
                session.id,
                cmd.goal,
                run_id=run_id,
                prepared=prepared,
                approval_mode=cmd.approval_mode,
            )
        )
        self._register_run_task(session.id, run_id, run_task)
        return AgentRunResult(run_id=run_id)

    # 读取当前 RPC 处理协程关联的连接 StreamWriter（无连接上下文时返回 None）
    @staticmethod
    def _current_writer() -> asyncio.StreamWriter | None:
        try:
            return get_connection_writer()
        except LookupError:
            return None

    # 将运行中的 session.send_message / agent.run 协程统一纳入可取消与停机追踪表
    def _register_run_task(
        self, session_id: str, run_id: str, task: asyncio.Task[Any],
    ) -> None:
        self._running_runs.add(task)
        self._run_tasks[run_id] = (session_id, task)
        self._session_tasks[session_id] = (run_id, task)

        # 任务结束或取消后从运行索引安全移除
        def _cleanup(done_task: asyncio.Task[Any]) -> None:
            self._running_runs.discard(done_task)
            if self._run_tasks.get(run_id) == (session_id, done_task):
                self._run_tasks.pop(run_id, None)
            if self._session_tasks.get(session_id) == (run_id, done_task):
                self._session_tasks.pop(session_id, None)

        task.add_done_callback(_cleanup)

    # 客户端连接断开时清理其独占会话的挂起审批，避免会话锁死
    def _on_client_disconnect(self, writer: asyncio.StreamWriter) -> None:
        owned = self._writer_sessions.pop(writer, set())
        if not owned or self._permission_manager is None:
            return
        still_claimed: set[str] = set()
        for other_sessions in self._writer_sessions.values():
            still_claimed.update(other_sessions)
        for sid in owned:
            if sid not in still_claimed:
                self._permission_manager.cancel_session(sid, reason="client_disconnected")

    # 创建 chat 或 one_shot session，并返回 session_id
    async def _session_create_handler(self, params: dict[str, Any]) -> SessionCreateResult:
        assert self._sessions is not None
        cmd = SessionCreateCommand.model_validate(params)
        session = await self._sessions.create(
            mode=cmd.mode, title=cmd.title, workspace_id=cmd.workspace_id,
        )
        return SessionCreateResult(session_id=session.id, status=session.status)

    # 返回持久化会话列表和当前运行状态
    async def _session_list_handler(self, params: dict[str, Any]) -> SessionListResult:
        assert self._sessions is not None
        cmd = SessionListCommand.model_validate(params)
        return SessionListResult(sessions=self._sessions.list_sessions(
            workspace_id=cmd.workspace_id,
            unassigned_only="workspace_id" in cmd.model_fields_set and cmd.workspace_id is None,
        ))

    # 登记用户选择的本地项目目录
    async def _workspace_register_handler(self, params: dict[str, Any]) -> WorkspaceRegisterResult:
        assert self._workspaces is not None
        cmd = WorkspaceRegisterCommand.model_validate(params)
        try:
            workspace = self._workspaces.register(cmd.name, cmd.root)
        except WorkspaceError as exc:
            raise HandlerError(INVALID_PARAMS, str(exc)) from exc
        return WorkspaceRegisterResult(workspace=workspace)

    # 返回已登记的项目列表
    async def _workspace_list_handler(self, params: dict[str, Any]) -> WorkspaceListResult:
        assert self._workspaces is not None
        WorkspaceListCommand.model_validate(params)
        return WorkspaceListResult(workspaces=self._workspaces.list())

    # 返回守护进程已配置的 MCP server 状态与工具数量
    async def _mcp_list_handler(self, params: dict[str, Any]) -> McpListResult:
        McpListCommand.model_validate(params)
        if self._mcp_manager is None:
            return McpListResult()
        servers = [
            McpServerSummary(name=name, connected=ok, tool_count=count, error=err)
            for name, ok, count, err in self._mcp_manager.server_statuses()
        ]
        return McpListResult(servers=servers)

    # 从已登记项目或实际会话确定作用域，再处理知识库操作
    async def _knowledge_handler(self, params: dict[str, Any]) -> KnowledgeManageResult:
        assert self._knowledge is not None
        assert self._sessions is not None
        assert self._workspaces is not None
        cmd = KnowledgeManageCommand.model_validate(params)
        workspace_id = cmd.workspace_id
        if cmd.session_id is not None:
            session = self._sessions.describe(cmd.session_id)
            if workspace_id is not None and workspace_id != session.workspace_id:
                raise HandlerError(INVALID_PARAMS, "会话不属于该项目")
            workspace_id = session.workspace_id
        try:
            root = None
            if workspace_id:
                if cmd.action == "import" and cmd.scope == "project":
                    root = self._workspaces.root_for(workspace_id)
                elif all(item.workspace_id != workspace_id for item in self._workspaces.list()):
                    raise WorkspaceError("工作区不存在")
            notes = (
                self._sessions.knowledge_notes(cmd.session_id or "")
                if cmd.action in {"notes", "propose_note"} and cmd.session_id else ""
            )
            return await self._knowledge.manage(cmd, workspace_id, root, notes)
        except (WorkspaceError, StoreError) as exc:
            raise HandlerError(INVALID_PARAMS, str(exc)) from exc
        except ValueError as exc:
            raise HandlerError(INVALID_PARAMS, "知识库参数无效") from exc

    # 检查项目是否空闲，供后台整理在调用模型前复核
    def _workspace_busy(self, workspace_id: str) -> bool:
        return self._sessions is not None and self._sessions.workspace_busy(workspace_id)

    # 从指定本地会话读取笔记。
    async def _session_notes_handler(self, params: dict[str, Any]) -> KnowledgeManageResult:
        assert self._sessions is not None
        cmd = SessionGetNotesCommand.model_validate(params)
        notes = self._sessions.knowledge_notes(cmd.session_id)
        return KnowledgeManageResult(items=[{"content": notes}])

    # 查询会话授权范围内的历史并按原记录返回定位。
    async def _session_search_history_handler(
        self, params: dict[str, Any],
    ) -> KnowledgeManageResult:
        assert self._sessions is not None
        assert self._knowledge is not None
        cmd = SessionSearchHistoryCommand.model_validate(params)
        session = self._sessions.describe(cmd.session_id)
        try:
            return await self._knowledge.search_history(
                cmd.session_id, session.workspace_id, cmd.query,
                session_ids=cmd.history_session_ids, offset=cmd.offset, limit=cmd.limit,
            )
        except (StoreError, ValueError) as exc:
            raise HandlerError(INVALID_PARAMS, str(exc)) from exc

    # 将未归属会话绑定到用户选定的项目
    async def _session_bind_workspace_handler(
        self, params: dict[str, Any],
    ) -> SessionBindWorkspaceResult:
        assert self._sessions is not None
        cmd = SessionBindWorkspaceCommand.model_validate(params)
        await self._sessions.bind_workspace(cmd.session_id, cmd.workspace_id)
        if self._permission_manager is not None:
            self._permission_manager.clear_command_grants(cmd.session_id)
        if self._knowledge is not None:
            self._knowledge.migrate_session_workspace(cmd.session_id, cmd.workspace_id)
        return SessionBindWorkspaceResult(session_id=cmd.session_id, workspace_id=cmd.workspace_id)

    # 仅操作该会话的最新一轮，旧画面的请求不得改变后续运行。
    async def _control_handler(self, params: dict[str, Any]) -> SessionControlResult:
        cmd = SessionControlCommand.model_validate(params)
        turn = self._turns.get(cmd.session_id)
        if turn is None:
            raise HandlerError(INVALID_PARAMS, "没有本轮记录，后台重启后快照会释放")
        if cmd.action != "changes" and cmd.run_id != turn.run_id:
            raise HandlerError(INVALID_PARAMS, "运行已切换，请刷新")
        if cmd.action == "steer":
            if not turn.accepting or not cmd.content.strip():
                raise HandlerError(INVALID_PARAMS, "当前步骤无法接收补充，请作为下一条发送")
            turn.instructions.append(cmd.content.strip())
            return SessionControlResult(run_id=turn.run_id)
        if cmd.action == "undo":
            if cmd.session_id in self._session_tasks:
                raise HandlerError(INVALID_PARAMS, "请在运行结束后撤销")
            try:
                turn.undo(cmd.path)
            except (OSError, ValueError) as exc:
                raise HandlerError(INVALID_PARAMS, str(exc)) from exc
        return SessionControlResult(
            run_id=turn.run_id,
            changes={edit.name: edit.diff() for edit in turn.edits.values()},
        )

    # 向 session 发送一条用户消息并等待对应 run 完成（纳入任务追踪，支持中途取消）
    async def _session_send_handler(self, params: dict[str, Any]) -> SessionSendMessageResult:
        assert self._sessions is not None
        cmd = SessionSendMessageCommand.model_validate(params)
        if cmd.session_id in self._session_tasks:
            raise HandlerError(-32012, "session busy")
        run_id = new_run_id()
        writer = self._current_writer()
        if writer is not None:
            self._writer_sessions.setdefault(writer, set()).add(cmd.session_id)
        session = self._sessions.describe(cmd.session_id)
        if cmd.approval_mode == "edit" and not session.workspace_id:
            raise HandlerError(INVALID_PARAMS, "自动编辑需要绑定项目")
        turn = (
            Turn(cmd.session_id, run_id, cmd.approval_mode)
            if "approval_mode" in cmd.model_fields_set else None
        )
        token = current_turn.set(turn)
        try:
            task = asyncio.create_task(self._sessions.send_message(
                cmd.session_id, cmd.content, run_id=run_id, approval_mode=cmd.approval_mode,
            ))
        finally:
            current_turn.reset(token)
        if turn:
            self._turns[cmd.session_id] = turn
        else:
            self._turns.pop(cmd.session_id, None)
        self._register_run_task(cmd.session_id, run_id, task)
        try:
            result_run_id = await task
        except asyncio.CancelledError:
            return SessionSendMessageResult(run_id=run_id)
        return SessionSendMessageResult(run_id=result_run_id)

    # 取消指定会话正在执行的运行任务并释放挂起审批
    async def _session_cancel_handler(self, params: dict[str, Any]) -> SessionCancelResult:
        cmd = SessionCancelCommand.model_validate(params)
        cancelled = False
        entry = self._session_tasks.get(cmd.session_id)
        if entry is not None and not entry[1].done():
            entry[1].cancel()
            cancelled = True
        if self._permission_manager is not None:
            if self._permission_manager.pending_permissions(cmd.session_id):
                cancelled = True
            self._permission_manager.cancel_session(cmd.session_id, reason="cancelled")
        return SessionCancelResult(session_id=cmd.session_id, cancelled=cancelled)

    # 取消指定 run_id 的运行任务并释放关联会话审批
    async def _agent_cancel_handler(self, params: dict[str, Any]) -> AgentCancelResult:
        cmd = AgentCancelCommand.model_validate(params)
        cancelled = False
        entry = self._run_tasks.get(cmd.run_id)
        if entry is not None:
            sid, task = entry
            if not task.done():
                task.cancel()
                cancelled = True
            if self._permission_manager is not None:
                if self._permission_manager.pending_permissions(sid):
                    cancelled = True
                self._permission_manager.cancel_session(sid, reason="cancelled")
        return AgentCancelResult(run_id=cmd.run_id, cancelled=cancelled)

    # 返回保存的消息和会话状态快照
    async def _session_history_handler(self, params: dict[str, Any]) -> SessionGetHistoryResult:
        assert self._sessions is not None
        cmd = SessionGetHistoryCommand.model_validate(params)
        messages = await self._sessions.get_history(cmd.session_id)
        pending_permissions = (
            self._permission_manager.pending_permissions(cmd.session_id)
            if self._permission_manager is not None else []
        )
        return SessionGetHistoryResult(
            messages=messages, session=self._sessions.describe(cmd.session_id),
            pending_permissions=pending_permissions,
        )

    # 接收客户端权限审批响应，resolve 对应挂起的 Future 并返回应用状态
    async def _permission_respond_handler(self, params: dict[str, Any]) -> PermissionRespondResult:
        cmd = PermissionRespondCommand.model_validate(params)
        logger.info(
            "permission.respond received tool_use_id=%s decision=%s",
            cmd.tool_use_id, cmd.decision,
        )
        if self._permission_manager is None:
            logger.error("permission.respond: PermissionManager not initialized")
            return PermissionRespondResult(ok=False, status="expired")
        applied = self._permission_manager.respond(cmd.tool_use_id, cmd.decision)
        return PermissionRespondResult(
            ok=applied,
            status="applied" if applied else "expired",
        )

    # 手动压缩 session thread，将摘要持久化写入 thread.jsonl
    async def _session_compact_handler(self, params: dict[str, Any]) -> SessionCompactResult:
        assert self._sessions is not None
        cmd = SessionCompactCommand.model_validate(params)
        result = await self._sessions.compact(cmd.session_id, cmd.focus)
        return result  # type: ignore[no-any-return]

    # 关闭 session 并返回 closed 状态
    async def _session_close_handler(self, params: dict[str, Any]) -> SessionCloseResult:
        assert self._sessions is not None
        cmd = SessionCloseCommand.model_validate(params)
        await self._sessions.close(cmd.session_id)
        return SessionCloseResult(status="closed")

    # 打开已关闭的聊天并返回更新后的状态
    async def _session_reopen_handler(self, params: dict[str, Any]) -> SessionReopenResult:
        assert self._sessions is not None
        cmd = SessionReopenCommand.model_validate(params)
        status = await self._sessions.reopen(cmd.session_id)
        return SessionReopenResult(session_id=cmd.session_id, status=status)

    # 注册客户端事件订阅，可选先回放 events.jsonl 历史再接收实时流
    async def _subscribe_handler(self, params: dict[str, Any]) -> EventSubscribeResult:
        cmd = EventSubscribeCommand.model_validate(params)
        writer = get_connection_writer()

        replayed_count = 0
        if cmd.replay_from_run is not None:
            replayed_count = await self._replay_events(
                cmd.replay_from_run, writer, cmd.topics
            )

        assert self._broadcaster is not None
        if cmd.scope.startswith("session:"):
            self._writer_sessions.setdefault(writer, set()).add(cmd.scope[8:])
        sub_id = self._broadcaster.subscribe(writer, cmd.topics, cmd.scope)
        return EventSubscribeResult(subscription_id=sub_id, replayed_count=replayed_count)

    # 从 events.jsonl 向 writer 回放匹配 topic 的历史事件，返回已回放条数
    async def _replay_events(
        self,
        run_id: str,
        writer: asyncio.StreamWriter,
        topics: list[str],
    ) -> int:
        path = events_file(run_id)
        if not path.exists():
            for candidate in Path("~/.shorekeeper/sessions").expanduser().glob(
                f"*/runs/{run_id}/events.jsonl"
            ):
                path = candidate
                break
        if not path.exists():
            return 0

        count = 0
        async with writer_lock(writer):
            for line in path.read_text(encoding="utf-8").splitlines():
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                event_type: str = event.get("type", "")
                if not any(fnmatch.fnmatch(event_type, p) for p in topics):
                    continue
                envelope = EventPushEnvelope(event=event)
                writer.write(envelope.model_dump_json().encode() + b"\n")
                count += 1

            if count:
                await writer.drain()
        return count

    # 启动守护进程：加载配置、初始化日志、启动 trace、启动 TCP 服务器，并等待退出信号
    async def run(self) -> None:
        self._start_time = time.monotonic()
        self._config = get_config()
        setup_logging(self._config)

        if self._config.trace.enabled:
            trace_path = Path(self._config.trace.file).expanduser()
            self._trace = TraceWriter(trace_path)
            await self._trace.start()
            self._bus.subscribe(self._trace_event_handler)

        policy_file = Path("~/.shorekeeper/policy.toml").expanduser()
        self._permission_manager = PermissionManager(
            policy_file=policy_file,
            timeout_s=self._config.permission.timeout_s,
            bash_allow_patterns=self._config.permission.bash_allow_patterns,
            bash_deny_patterns=self._config.permission.bash_deny_patterns,
        )
        logger.info(
            "permission manager: timeout_s=%.1f  persistent=%d entries",
            self._config.permission.timeout_s,
            len(load_policy_file(policy_file)),
        )

        self._broadcaster = IpcEventBroadcaster(trace=self._trace)
        self._bus.subscribe(self._broadcaster.handle)
        sessions_root = Path("~/.shorekeeper/sessions").expanduser()
        store = SessionStore(
            sessions_root,
            tool_result_limit=self._config.compaction.tool_result_limit,
            tool_result_keep=self._config.compaction.tool_result_keep,
        )
        self._workspaces = WorkspaceStore(sessions_root.parent / "workspaces.db")
        llm_ready = has_llm_credentials(self._config.llm)
        compact_provider = (
            create_llm_provider(self._config.llm) if llm_ready else None
        )
        memory_root = sessions_root.parent / "memory"
        memory_db = memory_root / "data.db"
        memory_store = SQLiteStore(memory_db)
        access_store = AccessStore(memory_store)
        embedding_path = Path(
            os.environ.get("SK_EMBEDDING_MODEL") or str(memory_root / "model")
        ).expanduser()
        retriever = HybridRetriever(
            memory_store, memory_root / "chroma", embedding_path, config=self._config.retrieval,
        )
        transcripts = TranscriptMemory(store, access_store)
        memory_manager = MemoryManager(memory_store, retriever)
        rag = RAGPipeline(memory_store, retriever)
        recipient = llm_recipient(self._config.llm)
        memory_provider = (
            create_llm_provider(
                self._config.llm, max_tokens=DREAMING_MAX_OUTPUT_TOKENS, disable_thinking=True,
            )
            if llm_ready else None
        )
        memory_worker = DreamingWorker(
            memory_store, memory_provider, recipient, self._workspace_busy,
            memory_manager=memory_manager,
        )
        self._knowledge = KnowledgeService(
            memory_manager, rag, retriever, access_store, memory_worker, recipient,
            transcripts=transcripts,
            retrieval_services=self._config.retrieval.recipient_names(),
            evidence_max_hits=self._config.retrieval.evidence_max_hits,
            evidence_max_bytes=self._config.retrieval.evidence_max_bytes,
        )

        self._mcp_manager = McpServerManager()
        if self._config.mcp.servers:
            logger.info("mcp: starting %d server(s)", len(self._config.mcp.servers))
            await self._mcp_manager.start_all(self._config.mcp.servers)

        self._sessions = SessionManager(
            store,
            runner_factory=lambda: AgentRunner(
                self._config,  # type: ignore[arg-type]
                bus=self._bus,
                trace=self._trace,
                permission_manager=self._permission_manager,
                mcp_manager=self._mcp_manager,
                knowledge=self._knowledge,
            ),
            bus=self._bus,
            provider=compact_provider,
            workspace_store=self._workspaces,
            memory_worker=memory_worker,
        )

        server = SocketServer(
            self._config.host,
            self._config.port,
            self._broadcaster,
            trace=self._trace,
            on_disconnect=self._on_client_disconnect,
        )
        server.register("core.ping", self._ping_handler)
        server.register("core.shutdown", self._shutdown_handler)
        server.register("agent.run", self._agent_run_handler)
        server.register("agent.cancel", self._agent_cancel_handler)
        server.register("event.subscribe", self._subscribe_handler)
        server.register("workspace.register", self._workspace_register_handler)
        server.register("workspace.list", self._workspace_list_handler)
        server.register("mcp.list", self._mcp_list_handler)
        server.register("knowledge.manage", self._knowledge_handler, private=True)
        server.register("session.create", self._session_create_handler)
        server.register("session.list", self._session_list_handler)
        server.register("session.bind_workspace", self._session_bind_workspace_handler)
        server.register("session.send_message", self._session_send_handler)
        server.register("session.control", self._control_handler, private=True)
        server.register("session.cancel", self._session_cancel_handler)
        server.register("session.get_history", self._session_history_handler, private=True)
        server.register("session.get_notes", self._session_notes_handler, private=True)
        server.register(
            "session.search_history", self._session_search_history_handler, private=True,
        )
        server.register("session.close", self._session_close_handler)
        server.register("session.reopen", self._session_reopen_handler)
        server.register("permission.respond", self._permission_respond_handler)
        server.register("session.compact", self._session_compact_handler)

        addr = await server.start()
        memory_task = asyncio.create_task(memory_worker.serve(), name="memory-worker")
        logger.info("sk-core %s listening addr=%s", shorekeeper.__version__, addr)
        logger.info("config: %s", self._config)

        loop = asyncio.get_running_loop()
        shutdown = asyncio.Event()
        self._shutdown_event = shutdown

        # 接收系统退出信号并唤醒事件循环
        def request_shutdown(_signum: int, _frame: FrameType | None) -> None:
            loop.call_soon_threadsafe(shutdown.set)

        previous_handlers = {
            sig: signal.signal(sig, request_shutdown) for sig in (signal.SIGINT, signal.SIGTERM)
        }
        try:
            await shutdown.wait()
        finally:
            self._shutdown_event = None
            memory_task.cancel()
            await asyncio.gather(memory_task, return_exceptions=True)
            if memory_provider is not None:
                await memory_provider.close()
            if compact_provider is not None:
                await compact_provider.close()
            for sig, handler in previous_handlers.items():
                signal.signal(sig, handler)

        logger.info("shutting down")
        for run_task in list(self._running_runs):
            run_task.cancel()
        if self._running_runs:
            await asyncio.gather(*self._running_runs, return_exceptions=True)
        if self._mcp_manager is not None:
            await self._mcp_manager.stop_all()
        await server.stop()
        if self._trace is not None:
            await self._trace.stop()


# 同步入口：启动 CoreApp 事件循环
def run() -> None:
    asyncio.run(CoreApp().run())
