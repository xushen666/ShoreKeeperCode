from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from shorekeeper.core.bus.events import LlmUsageEvent, RunFinishedEvent, RunStartedEvent
from shorekeeper.core.compact.compactor import Compactor
from shorekeeper.core.config import ShoreKeeperConfig
from shorekeeper.core.context import ExecutionContext
from shorekeeper.core.context_files import load_context_file
from shorekeeper.core.events.bus import EventBus, EventHandler
from shorekeeper.core.events.writer import EventWriter
from shorekeeper.core.evidence import EvidenceRun
from shorekeeper.core.llm.base import LLMProvider
from shorekeeper.core.llm.factory import create_llm_provider
from shorekeeper.core.loop import AgentLoop
from shorekeeper.core.mcp.server import McpServerManager
from shorekeeper.core.permissions.manager import PermissionManager
from shorekeeper.core.runs import RUNS_DIR, new_run_id
from shorekeeper.core.session.model import Session
from shorekeeper.core.session.state import SessionStateStore
from shorekeeper.core.session.store import SessionStore
from shorekeeper.core.subagent.registry import BackgroundTaskRegistry
from shorekeeper.core.subagent.tool import AgentResultTool, SpawnAgentTool
from shorekeeper.core.task.manager import TaskManager
from shorekeeper.core.tools.builtin import (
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
from shorekeeper.core.tools.builtin.memory_tool import (
    EpisodeSearchTool,
    MemoryRememberTool,
    MemorySearchTool,
)
from shorekeeper.core.tools.builtin.rag_tool import (
    DocumentReadSectionTool,
    KnowledgeSearchTool,
)
from shorekeeper.core.tools.registry import ToolRegistry
from shorekeeper.core.trace.provider import TracingProvider
from shorekeeper.core.trace.writer import TraceWriter
from shorekeeper.core.workbench import current_turn
from shorekeeper.core.workspace_paths import resolve_workspace_path

if TYPE_CHECKING:
    from shorekeeper.core.knowledge_service import KnowledgeService


# 返回当前 UTC 时间
def _now() -> str:
    return datetime.now(UTC).isoformat()


@dataclass
class RunOutcome:
    status: str
    result: str
    reason: str | None
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0


class AgentRunner:
    # 组装所有运行时依赖，准备执行一次完整的 agent run
    def __init__(
        self,
        config: ShoreKeeperConfig,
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
        spawn_tool_out: list[SpawnAgentTool] | None = None,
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
            spawn_tool = SpawnAgentTool(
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
                task_manager=task_manager,
            )
            if spawn_tool_out is not None:
                spawn_tool_out.append(spawn_tool)
            registry.register(spawn_tool)
            registry.register(AgentResultTool(self._task_registry))
        if self._mcp_manager is not None:
            for mcp_tool in self._mcp_manager.get_tools():
                registry.register(mcp_tool)
        return registry

    # 执行一次完整的 agent run（委托给 run_and_capture，忽略返回值）
    async def run(
        self,
        goal: str,
        *,
        run_id: str | None = None,
        approval_mode: str = "default",
    ) -> None:
        await self.run_and_capture(goal, run_id=run_id, approval_mode=approval_mode)

    # 执行 agent run 并返回 RunOutcome（含最终文字结果、token 与成本统计）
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
        approval_mode: str = "default",
        root_goal: str | None = None,
    ) -> RunOutcome:
        run_id = run_id or new_run_id()
        state_store: SessionStateStore | None = None
        session_state_text = ""
        if session is not None and store is not None:
            run_path = store.runs_dir(session.id) / run_id
            base_history_len = len(store.read_history(session.id))
            history = store.read_messages(session.id)
            notes = store.read_notes(session.id)
            state_store = SessionStateStore(store._root)
            session_state_text = state_store.render_prompt(session.id)
        else:
            run_path = self._runs_dir / run_id
            base_history_len = 0
            history = [{"role": "user", "content": goal}]
            notes = ""
        run_path.mkdir(parents=True, exist_ok=True)

        global_ctx = load_context_file(Path("~/.shorekeeper/context.md").expanduser())
        project_ctx = load_context_file(
            resolve_workspace_path(Path(".shorekeeper/context.md"), workspace_root)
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
            owned_provider: Any = None
            spawn_tools: list[SpawnAgentTool] = []
            cost_known = True
            evidence = None
            total_input_tokens = 0
            total_output_tokens = 0
            total_cost_usd = 0.0

            # 被动汇总本轮及子 Agent 的 token 与估算费用，仅作遥测记录，不设硬性截断
            async def _track_usage(event: BaseModel) -> None:
                nonlocal total_input_tokens, total_output_tokens, total_cost_usd, cost_known
                if isinstance(event, LlmUsageEvent):
                    cost_known = cost_known and event.cost_known
                    total_input_tokens += (
                        event.input_tokens
                        + event.cache_read_input_tokens
                        + event.cache_creation_input_tokens
                    )
                    total_output_tokens += event.output_tokens
                    total_cost_usd = round(total_cost_usd + event.cost_usd, 8)

            bus.subscribe(_track_usage)
            session_id_str = session.id if session is not None else ""
            if self._permission_manager is not None and approval_mode != "default":
                self._permission_manager.set_session_approval_mode(session_id_str, approval_mode)
            try:
                try:
                    evidence = (
                        self._knowledge.evidence(session, root_goal or goal)
                        if self._knowledge is not None and session is not None else None
                    )
                    provider: LLMProvider
                    if self._provider is not None:
                        provider = self._provider
                    else:
                        owned_provider = create_llm_provider(self._config.llm)
                        provider = owned_provider
                except SystemExit as exc:
                    context.diagnostic = "模型配置不完整，请检查模型地址和 API Key。"
                    raise RuntimeError(str(exc)) from exc
                if self._trace is not None:
                    provider = TracingProvider(
                        provider,
                        self._trace,
                        include_payload=self._config.trace.include_llm_payload,
                    )
                child_runs_dir = (
                    store.runs_dir(session.id)
                    if session is not None and store is not None
                    else self._runs_dir
                )
                provider_factory: Callable[[str], LLMProvider] | None = None
                if self._provider is None:
                    # 按子 Agent 角色配置构建独立模型客户端并接入 Trace
                    def _make_child_provider(model_name: str) -> LLMProvider:
                        try:
                            child_p: LLMProvider = create_llm_provider(
                                self._config.llm, model=model_name,
                            )
                        except SystemExit as exc:
                            raise ValueError(str(exc)) from exc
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
                    root_goal=root_goal if root_goal is not None else goal,
                    spawn_tool_out=spawn_tools,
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
                    session_store=store if session is not None else None,
                    base_history_len=base_history_len,
                    prefill_len=prefill_len,
                )
                run_timeout = self._config.agent.run_timeout_s
                async with asyncio.timeout(run_timeout if run_timeout > 0 else None):
                    await loop.run(context)
            except TimeoutError:
                logging.getLogger(__name__).warning(
                    "agent run timed out run_id=%s timeout_s=%.1f",
                    run_id, self._config.agent.run_timeout_s,
                )
                context.mark_failed("run_timeout")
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
                turn = current_turn.get()
                if turn and turn.run_id == run_id:
                    turn.accepting = False
                for st in spawn_tools:
                    await st.cancel_pending()
                if self._permission_manager is not None and approval_mode != "default":
                    self._permission_manager.clear_session_approval_mode(session_id_str)
                if owned_provider is not None:
                    await owned_provider.close()

            await bus.publish(
                RunFinishedEvent(
                    run_id=run_id,
                    status=context.status,
                    reason=context.reason,
                    diagnostic=context.diagnostic,
                    cost_known=cost_known,
                    steps=context.step,
                    ts=_now(),
                    input_tokens=total_input_tokens,
                    output_tokens=total_output_tokens,
                    cost_usd=total_cost_usd,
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
            input_tokens=total_input_tokens,
            output_tokens=total_output_tokens,
            cost_usd=total_cost_usd,
        )
