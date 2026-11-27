from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from kama_claude.core.bus.events import RunFinishedEvent, RunStartedEvent
from kama_claude.core.compact.compactor import Compactor
from kama_claude.core.config import KamaConfig
from kama_claude.core.context import ExecutionContext
from kama_claude.core.context_files import load_context_file
from kama_claude.core.events.bus import EventBus, EventHandler
from kama_claude.core.events.writer import EventWriter
from kama_claude.core.evidence import EvidenceRun
from kama_claude.core.llm.base import LLMProvider
from kama_claude.core.llm.provider import AnthropicProvider
from kama_claude.core.loop import AgentLoop
from kama_claude.core.mcp.server import McpServerManager
from kama_claude.core.permissions.manager import PermissionManager
from kama_claude.core.runs import RUNS_DIR, new_run_id
from kama_claude.core.session.model import Session
from kama_claude.core.session.state import SessionStateStore
from kama_claude.core.session.store import SessionStore
from kama_claude.core.subagent.registry import BackgroundTaskRegistry
from kama_claude.core.subagent.tool import AgentResultTool, SpawnAgentTool
from kama_claude.core.task.manager import TaskManager
from kama_claude.core.tools.builtin import (
    BashTool,
    CodeExecTool,
    DbQueryTool,
    DbSchemaTool,
    GlobFilesTool,
    GrepSearchTool,
    ListDirTool,
    NoteSaveTool,
    ReadFileTool,
    SessionStateTool,
    TaskCreateTool,
    TaskGetTool,
    TaskListTool,
    TaskUpdateTool,
    WriteFileTool,
)
from kama_claude.core.tools.builtin.memory_tool import (
    EpisodeSearchTool,
    MemoryRememberTool,
    MemorySearchTool,
)
from kama_claude.core.tools.builtin.rag_tool import (
    DocumentReadSectionTool,
    KnowledgeSearchTool,
)
from kama_claude.core.tools.registry import ToolRegistry
from kama_claude.core.trace.provider import TracingProvider
from kama_claude.core.trace.writer import TraceWriter
from kama_claude.core.workspace_paths import resolve_workspace_path

if TYPE_CHECKING:
    from kama_claude.core.knowledge_service import KnowledgeService


# 返回当前 UTC 时间
def _now() -> str:
    return datetime.now(UTC).isoformat()


@dataclass
class RunOutcome:
    status: str
    result: str
    reason: str | None
    personal_evidence: bool = False


class AgentRunner:
    # 组装所有运行时依赖，准备执行一次完整的 agent run
    def __init__(
        self,
        config: KamaConfig,
        *,
        bus: EventBus | None = None,
        provider: LLMProvider | None = None,
        extra_handlers: list[EventHandler] | None = None,
        runs_dir: Path | None = None,
        trace: TraceWriter | None = None,
        permission_manager: PermissionManager | None = None,
        mcp_manager: McpServerManager | None = None,
        knowledge: KnowledgeService | None = None,
    ) -> None:
        self._config = config
        self._bus = bus
        self._provider = provider
        self._extra_handlers: list[EventHandler] = extra_handlers or []
        self._runs_dir = runs_dir or RUNS_DIR
        self._trace = trace
        self._permission_manager = permission_manager
        self._mcp_manager = mcp_manager
        self._knowledge = knowledge
        # 跨 run 共享的后台 subagent 任务注册表
        self._task_registry = BackgroundTaskRegistry()

    # 构建本轮工具注册表，注册任务工具与当前环境提供的其他工具
    def _build_registry(
        self,
        task_manager: TaskManager,
        *,
        session: Session | None = None,
        store: SessionStore | None = None,
        state_store: SessionStateStore | None = None,
        run_id: str | None = None,
        run_path: Path | None = None,
        provider: LLMProvider | None = None,
        bus: EventBus | None = None,
        child_runs_dir: Path | None = None,
        session_id: str = "",
        tool_whitelist: list[str] | None = None,
        workspace_root: Path | None = None,
        allow_subagents: bool = True,
        provider_factory: Callable[[str], LLMProvider] | None = None,
        evidence: EvidenceRun | None = None,
        evidence_factory: Callable[[], EvidenceRun | None] | None = None,
        global_context: str = "",
        project_context: str = "",
        root_goal: str = "",
    ) -> ToolRegistry:
        registry = ToolRegistry(tool_whitelist)
        for tool in [
            ReadFileTool(workspace_root),
            GrepSearchTool(workspace_root),
            GlobFilesTool(workspace_root),
            DbSchemaTool(workspace_root),
            DbQueryTool(workspace_root),
            CodeExecTool(run_path),
            BashTool(workspace_root),
            WriteFileTool(workspace_root),
            ListDirTool(workspace_root),
            TaskCreateTool(task_manager),
            TaskUpdateTool(task_manager),
            TaskListTool(task_manager),
            TaskGetTool(task_manager),
        ]:
            registry.register(tool)
        if session is not None and store is not None and run_id is not None:
            registry.register(
                NoteSaveTool(store, session.id, run_id, state_store=state_store)
            )
            if state_store is not None:
                registry.register(SessionStateTool(state_store, session.id))
        if allow_subagents and provider is not None and bus is not None and run_id is not None:
            runs_dir = child_runs_dir or self._runs_dir
            registry.register(
                SpawnAgentTool(
                    provider=provider,
                    parent_bus=bus,
                    parent_run_id=run_id,
                    permission_manager=self._permission_manager,
                    max_steps=self._config.agent.max_steps,
                    task_registry=self._task_registry,
                    runs_dir=runs_dir,
                    session_id=session_id,
                    depth=0,
                    workspace_root=workspace_root,
                    provider_factory=provider_factory,
                    evidence=evidence,
                    evidence_factory=evidence_factory,
                    global_context=global_context,
                    project_context=project_context,
                    root_goal=root_goal,
                )
            )
            registry.register(AgentResultTool(self._task_registry))
        if self._mcp_manager is not None:
            for mcp_tool in self._mcp_manager.get_tools():
                registry.register(mcp_tool)
        return registry

    # 执行一次完整的 agent run（委托给 run_and_capture，忽略返回值）
    async def run(self, goal: str, *, run_id: str | None = None) -> None:
        await self.run_and_capture(goal, run_id=run_id)

    # 执行 agent run 并返回 RunOutcome（含最终文字结果）
    async def run_and_capture(
        self,
        goal: str,
        *,
        run_id: str | None = None,
        session: Session | None = None,
        store: SessionStore | None = None,
        system_prompt_override: str | None = None,
        tool_whitelist: list[str] | None = None,
        workspace_root: Path | None = None,
    ) -> RunOutcome:
        run_id = run_id or new_run_id()
        state_store: SessionStateStore | None = None
        session_state_text = ""
        if session is not None and store is not None:
            run_path = store.runs_dir(session.id) / run_id
            history = store.read_messages(session.id)
            notes = store.read_notes(session.id)
            state_store = SessionStateStore(store._root)
            session_state_text = state_store.render_prompt(session.id)
        else:
            run_path = self._runs_dir / run_id
            history = [{"role": "user", "content": goal}]
            notes = ""
        run_path.mkdir(parents=True, exist_ok=True)

        global_ctx = load_context_file(Path("~/.kama/context.md").expanduser())
        project_ctx = load_context_file(
            resolve_workspace_path(Path(".kama/context.md"), workspace_root)
        )
        core_memory_text = (
            self._knowledge.core_context(session)
            if self._knowledge is not None and session is not None else ""
        )

        task_manager = TaskManager(run_path / ".tasks")

        bus = EventBus()

        context = ExecutionContext(
            run_id=run_id,
            goal=goal,
            max_steps=self._config.agent.max_steps,
            prefill_messages=history,
            session_notes=notes,
            session_state_text=session_state_text,
            core_memory_text=core_memory_text,
            global_context=global_ctx,
            project_context=project_ctx,
            system_prompt_override=system_prompt_override,
        )
        prefill_len = len(history)

        async with EventWriter(run_path / "events.jsonl") as writer:
            writer.subscribe(bus)
            # 本地记录只订阅本轮事件，再将事件转发到 daemon。
            if self._bus is not None:
                bus.subscribe(self._bus.publish)
            for handler in self._extra_handlers:
                bus.subscribe(handler)
            await bus.publish(RunStartedEvent(run_id=run_id, goal=goal, ts=_now()))

            cancelled = False
            private_provider: AnthropicProvider | None = None
            evidence = None
            try:
                try:
                    evidence = (
                        self._knowledge.evidence(session)
                        if self._knowledge is not None and session is not None else None
                    )
                    provider: LLMProvider
                    if evidence:
                        private_provider = AnthropicProvider(
                            self._config.llm.default_model, private=True,
                        )
                        provider = private_provider
                    else:
                        provider = self._provider or AnthropicProvider(
                            self._config.llm.default_model
                        )
                except SystemExit as exc:
                    raise RuntimeError(str(exc)) from exc
                if self._trace is not None:
                    provider = TracingProvider(
                        provider,
                        self._trace,
                        include_payload=self._config.trace.include_llm_payload and evidence is None,
                    )
                session_id_str = session.id if session is not None else ""
                child_runs_dir = (
                    store.runs_dir(session.id)
                    if session is not None and store is not None
                    else self._runs_dir
                )
                provider_factory: Callable[[str], LLMProvider] | None = None
                if self._provider is None and evidence is None:
                    # 按子 Agent 角色配置构建独立模型客户端并接入 Trace
                    def _make_child_provider(model_name: str) -> LLMProvider:
                        child_p: LLMProvider = AnthropicProvider(model_name)
                        if self._trace is not None:
                            child_p = TracingProvider(
                                child_p,
                                self._trace,
                                include_payload=self._config.trace.include_llm_payload,
                            )
                        return child_p

                    provider_factory = _make_child_provider
                evidence_factory: Callable[[], EvidenceRun | None] | None = None
                if evidence is not None and self._knowledge is not None and session is not None:
                    knowledge_svc = self._knowledge
                    active_session = session

                    # 为只读知识子 Agent 创建独立 EvidenceRun，避免污染主会话引用状态
                    def _make_child_evidence() -> EvidenceRun | None:
                        return knowledge_svc.evidence(active_session)

                    evidence_factory = _make_child_evidence
                registry = self._build_registry(
                    task_manager,
                    session=session,
                    store=store,
                    state_store=state_store,
                    run_id=run_id,
                    run_path=run_path,
                    provider=provider,
                    bus=bus,
                    child_runs_dir=child_runs_dir,
                    session_id=session_id_str,
                    tool_whitelist=tool_whitelist,
                    workspace_root=workspace_root,
                    allow_subagents=True,
                    provider_factory=provider_factory,
                    evidence=evidence,
                    evidence_factory=evidence_factory,
                    global_context=global_ctx,
                    project_context=project_ctx,
                    root_goal=goal,
                )
                if evidence:
                    registry.register(MemorySearchTool(evidence))
                    registry.register(EpisodeSearchTool(evidence))
                    registry.register(MemoryRememberTool(evidence))
                    registry.register(KnowledgeSearchTool(evidence))
                    registry.register(DocumentReadSectionTool(evidence))
                session_dir = (
                    store.session_dir(session.id)
                    if session is not None and store is not None
                    else run_path
                )
                compactor = Compactor(bus, session_dir, session_id_str)
                loop = AgentLoop(
                    provider, registry, bus,
                    permission_manager=self._permission_manager,
                    compactor=compactor,
                    compact_threshold=self._config.compaction.auto_threshold,
                    session_id=session_id_str,
                    evidence=evidence,
                )
                await loop.run(context)
            except asyncio.CancelledError:
                cancelled = True
                if not context.is_done():
                    context.mark_failed("cancelled")
            except Exception as exc:
                logger = logging.getLogger(__name__)
                if evidence:
                    logger.error("agent run failed run_id=%s category=%s",
                                 run_id, type(exc).__name__)
                else:
                    logger.exception("agent run failed run_id=%s step=%d", run_id, context.step)
                if not context.is_done():
                    context.mark_failed("llm_error")
            finally:
                if private_provider is not None:
                    await private_provider.close()

            await bus.publish(
                RunFinishedEvent(
                    run_id=run_id,
                    status=context.status,
                    reason=context.reason,
                    steps=context.step,
                    ts=_now(),
                )
            )

        if session is not None and store is not None:
            store.append_messages(session.id, context.messages[prefill_len:], run_id=run_id)

        if cancelled:
            raise asyncio.CancelledError()

        return RunOutcome(
            status=context.status,
            result=context.result,
            reason=context.reason,
            personal_evidence=bool(evidence and evidence.allows_personal),
        )
