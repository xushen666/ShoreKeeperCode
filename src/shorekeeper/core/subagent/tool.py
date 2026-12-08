from __future__ import annotations

import asyncio
import copy
import inspect
import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field

from shorekeeper.core.agents.loader import AgentProfile, AgentProfileLoader
from shorekeeper.core.bus.events import SubagentFinishedEvent, SubagentStartedEvent
from shorekeeper.core.context import ExecutionContext
from shorekeeper.core.events.bus import EventBus
from shorekeeper.core.events.writer import EventWriter
from shorekeeper.core.loop import AgentLoop
from shorekeeper.core.runs import new_run_id
from shorekeeper.core.subagent.contracts import (
    SubagentBudget,
    SubagentInputContract,
    truncate_subagent_output,
)
from shorekeeper.core.subagent.registry import BackgroundTaskRegistry
from shorekeeper.core.task.manager import TaskManager
from shorekeeper.core.tool_config import ToolConfigError
from shorekeeper.core.tools.base import BaseTool, ToolResult
from shorekeeper.core.tools.builtin.bash import BashTool
from shorekeeper.core.tools.builtin.code_exec import CodeExecTool
from shorekeeper.core.tools.builtin.db_tools import DbQueryTool, DbSchemaTool
from shorekeeper.core.tools.builtin.glob_files import GlobFilesTool
from shorekeeper.core.tools.builtin.grep_search import GrepSearchTool
from shorekeeper.core.tools.builtin.list_dir import ListDirTool
from shorekeeper.core.tools.builtin.memory_tool import (
    EpisodeSearchTool,
    MemorySearchTool,
)
from shorekeeper.core.tools.builtin.rag_tool import (
    DocumentReadSectionTool,
    KnowledgeSearchTool,
)
from shorekeeper.core.tools.builtin.read_file import ReadFileTool
from shorekeeper.core.tools.builtin.task_create import TaskCreateTool
from shorekeeper.core.tools.builtin.task_get import TaskGetTool
from shorekeeper.core.tools.builtin.task_list import TaskListTool
from shorekeeper.core.tools.builtin.task_update import TaskUpdateTool
from shorekeeper.core.tools.builtin.write_file import WriteFileTool
from shorekeeper.core.tools.registry import ToolRegistry

if TYPE_CHECKING:
    from shorekeeper.core.evidence import EvidenceRun
    from shorekeeper.core.llm.base import LLMProvider
    from shorekeeper.core.permissions.manager import PermissionManager


# 返回当前 UTC 时间的 ISO 8601 字符串
def _now() -> str:
    return datetime.now(UTC).isoformat()


# 异步关闭临时创建的子 Agent 模型客户端（兼容 TracingProvider 包装）
async def _close_provider(provider: object) -> None:
    close_fn = getattr(provider, "close", None)
    if callable(close_fn):
        res = close_fn()
        if inspect.isawaitable(res):
            await res
        return
    inner = getattr(provider, "_inner", None)
    if inner is not None:
        await _close_provider(inner)


class SpawnAgentParams(BaseModel):
    model_config = ConfigDict(extra="ignore")
    description: str
    prompt: str
    run_in_background: bool = False
    subagent_type: str = ""
    original_goal: str = ""
    stop_criteria: list[str] = Field(default_factory=list)


# 在隔离的冷启动上下文中派生子 agent，支持角色动态发现、异构模型路由与并发/派生上限
class SpawnAgentTool(BaseTool):
    name = "spawn_agent"
    description = (
        "Spawn an isolated sub-agent to handle a self-contained sub-task. "
        "The sub-agent starts with a clean context containing only the provided prompt — "
        "it does not inherit the current conversation history. "
        "Prefer handling simple single-file tasks directly; use subagents for context isolation, "
        "parallel exploration, or independent review. "
        "Use run_in_background=true to run in parallel and collect all results in one call via "
        "agent_result(run_ids=[...], wait=true)."
    )
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "description": {
                "type": "string",
                "description": "3-5 word task description shown in progress display",
            },
            "prompt": {
                "type": "string",
                "description": (
                    "Complete task description including all context the sub-agent needs. "
                    "The sub-agent cannot see the parent conversation, so be explicit."
                ),
            },
            "run_in_background": {
                "type": "boolean",
                "description": (
                    "When true, returns immediately with a run_id; "
                    "use agent_result(run_ids=[...], wait=true) to await results."
                ),
            },
            "subagent_type": {
                "type": "string",
                "description": "Agent role profile name. Leave empty for default.",
            },
            "original_goal": {
                "type": "string",
                "description": "Original root user goal to anchor the subagent and prevent drift.",
            },
            "stop_criteria": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Explicit completion/stop criteria for this subtask.",
            },
        },
        "required": ["description", "prompt"],
    }
    params_model = SpawnAgentParams

    # 构造 SpawnAgentTool；depth=0 表示根 agent，最大允许嵌套深度为 2（且内置角色禁止递归）
    def __init__(
        self,
        provider: LLMProvider,
        parent_bus: EventBus,
        parent_run_id: str,
        permission_manager: PermissionManager | None,
        max_steps: int | None,
        task_registry: BackgroundTaskRegistry,
        runs_dir: Path,
        session_id: str,
        depth: int = 0,
        workspace_root: Path | None = None,
        *,
        provider_factory: Callable[[str], LLMProvider] | None = None,
        evidence: EvidenceRun | None = None,
        evidence_factory: Callable[[], EvidenceRun | None] | None = None,
        global_context: str = "",
        project_context: str = "",
        root_goal: str = "",
        budget: SubagentBudget | None = None,
        task_manager: TaskManager | None = None,
        shared_semaphore: asyncio.Semaphore | None = None,
        shared_spawn_state: dict[str, Any] | None = None,
    ) -> None:
        self._provider = provider
        self._parent_bus = parent_bus
        self._parent_run_id = parent_run_id
        self._permission_manager = permission_manager
        self._max_steps = max_steps
        self._task_registry = task_registry
        self._runs_dir = runs_dir
        self._session_id = session_id
        self._depth = depth
        self._workspace_root = workspace_root
        self._provider_factory = provider_factory
        self._evidence = evidence
        self._evidence_factory = evidence_factory
        self._global_context = global_context
        self._project_context = project_context
        self._root_goal = root_goal
        self._budget = budget or SubagentBudget()
        self._task_manager = task_manager
        self._semaphore = shared_semaphore or asyncio.Semaphore(self._budget.max_concurrency)
        self._spawn_state: dict[str, Any] = (
            shared_spawn_state
            if shared_spawn_state is not None
            else {"count": 0, "run_ids": []}
        )
        self._refresh_tool_metadata()

    # 取消本轮尚未完成的全部后台子 Agent 任务并等待安全回收
    async def cancel_pending(self) -> None:
        pending: list[asyncio.Task[None]] = []
        for rid in list(self._spawn_state["run_ids"]):
            entry = self._task_registry.get(rid)
            if entry is not None and not entry[0].done():
                entry[0].cancel()
                pending.append(entry[0])
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    # 扫描可用角色配置并将角色目录动态注入工具描述与 Schema
    def _refresh_tool_metadata(self) -> None:
        profiles = AgentProfileLoader(workspace_root=self._workspace_root).list_all()
        schema = copy.deepcopy(type(self).input_schema)
        if profiles:
            lines = []
            for prof in profiles:
                model_tag = f" [model={prof.model}]" if prof.model else ""
                lines.append(f"- {prof.name}{model_tag}: {prof.description}")
            catalog = "\n".join(lines)
            self.description = (
                f"{type(self).description}\n\nAvailable subagent roles:\n{catalog}"
            )
            role_names = ", ".join(prof.name for prof in profiles)
            schema["properties"]["subagent_type"]["description"] = (
                f"Agent role profile ({role_names}). Leave empty for default."
            )
        self.input_schema = schema

    # 为子 Agent 选择模型提供者（未配置角色模型时继承当前主 Provider）
    def _select_provider(
        self, profile: AgentProfile | None
    ) -> tuple[LLMProvider, bool]:
        if (
            profile is not None
            and profile.model
            and self._provider_factory is not None
        ):
            return self._provider_factory(profile.model), True
        return self._provider, False

    # 为开启知识库的只读子 Agent 构造独立证据运行实例
    def _resolve_child_evidence(
        self, profile: AgentProfile | None
    ) -> EvidenceRun | None:
        if profile is None or not profile.include_knowledge:
            return None
        if self._evidence_factory is not None:
            return self._evidence_factory()
        return self._evidence

    # 派生子 agent，前台时阻塞直到完成并返回结果，后台时立即返回 run_id
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        p = SpawnAgentParams.model_validate(params)

        if self._depth >= 2:
            return ToolResult(
                content="Subagent nesting limit (2) reached; cannot spawn further subagents.",
                is_error=True,
                error_type="deterministic_error",
            )

        if self._spawn_state["count"] >= self._budget.max_spawns:
            return ToolResult(
                content=(
                    f"Subagent spawn limit ({self._budget.max_spawns}) reached for this run; "
                    "synthesize existing findings or answer directly."
                ),
                is_error=True,
                error_type="deterministic_error",
            )

        profile: AgentProfile | None = None
        if p.subagent_type:
            loader = AgentProfileLoader(workspace_root=self._workspace_root)
            try:
                if loader.is_disabled_builtin(p.subagent_type):
                    profile = None
                else:
                    profile = loader.load(p.subagent_type)
            except ToolConfigError as exc:
                return ToolResult(content=str(exc), is_error=True, error_type="schema_error")
            if profile is None:
                available = ", ".join(prof.name for prof in loader.list_all()) or "none"
                return ToolResult(
                    content=f"Unknown subagent_type '{p.subagent_type}'. Available: {available}",
                    is_error=True,
                    error_type="schema_error",
                )

        anchor_goal = p.original_goal.strip() or self._root_goal.strip()
        if anchor_goal and anchor_goal != p.prompt.strip():
            child_goal = SubagentInputContract(
                original_goal=anchor_goal,
                task_goal=p.prompt,
                stop_criteria=p.stop_criteria,
            ).render()
        else:
            child_goal = p.prompt

        child_max_steps = (
            profile.max_steps
            if profile is not None and profile.max_steps is not None
            else self._budget.default_max_steps
        )
        if self._max_steps is not None:
            child_max_steps = min(self._max_steps, child_max_steps)
        try:
            child_provider, owns_provider = self._select_provider(profile)
        except (SystemExit, ValueError) as exc:
            return ToolResult(
                content=f"Failed to initialize subagent model: {exc}",
                is_error=True,
                error_type="deterministic_error",
            )
        child_evidence = self._resolve_child_evidence(profile)

        child_run_id = new_run_id()
        child_context = ExecutionContext(
            run_id=child_run_id,
            goal=child_goal,
            max_steps=child_max_steps,
            global_context=self._global_context,
            project_context=self._project_context,
            system_prompt_override=profile.system_prompt if profile else None,
        )

        child_bus = EventBus()

        # 将子 bus 所有事件桥接到父 bus，TUI 据此渲染嵌套进度
        async def _bridge(event: BaseModel) -> None:
            await self._parent_bus.publish(event)

        child_bus.subscribe(_bridge)

        child_registry = self._build_child_registry(
            child_bus, child_run_id, profile, child_evidence=child_evidence
        )
        child_loop = AgentLoop(
            child_provider,
            child_registry,
            child_bus,
            permission_manager=self._permission_manager,
            session_id=self._session_id,
            evidence=child_evidence,
        )

        self._spawn_state["count"] += 1
        self._spawn_state["run_ids"].append(child_run_id)
        await self._parent_bus.publish(
            SubagentStartedEvent(
                run_id=child_run_id,
                parent_run_id=self._parent_run_id,
                description=p.description,
                ts=_now(),
            )
        )

        child_run_path = self._runs_dir / child_run_id
        child_run_path.mkdir(parents=True, exist_ok=True)

        if p.run_in_background:
            # 在任务可被取消前进入协程的资源清理范围。
            task: asyncio.Task[None] = asyncio.Task(
                self._run_background(
                    child_loop,
                    child_context,
                    child_bus,
                    child_run_path,
                    child_run_id,
                    child_provider if owns_provider else None,
                    child_evidence=child_evidence,
                ),
                loop=asyncio.get_running_loop(),
                eager_start=True,
            )
            self._task_registry.register(child_run_id, task, child_context)
            return ToolResult(
                content=(
                    f"Subagent started in background. run_id={child_run_id}. "
                    f"Use agent_result(run_id='{child_run_id}', wait=true) or "
                    f"agent_result(run_ids=['...'], wait=true) to retrieve result."
                )
            )

        try:
            async with self._semaphore:
                async with EventWriter(child_run_path / "events.jsonl") as writer:
                    writer.subscribe(child_bus)
                    await child_loop.run(child_context)
        except asyncio.CancelledError:
            if not child_context.is_done():
                child_context.mark_failed("cancelled")
            raise
        finally:
            if owns_provider:
                await _close_provider(child_provider)
            if (
                child_evidence is not None
                and self._evidence is not None
                and child_evidence is not self._evidence
            ):
                self._evidence.merge_from(child_evidence)
            await self._parent_bus.publish(
                SubagentFinishedEvent(
                    run_id=child_run_id,
                    parent_run_id=self._parent_run_id,
                    status=child_context.status,
                    ts=_now(),
                )
            )

        if child_context.status == "success":
            text = child_context.result or "Subagent completed with no text output."
            return ToolResult(
                content=truncate_subagent_output(text, self._budget.max_return_chars)
            )
        err_text = (
            child_context.result
            or f"Subagent failed (status={child_context.status}, reason={child_context.reason})"
        )
        return ToolResult(
            content=truncate_subagent_output(err_text, self._budget.max_return_chars),
            is_error=True,
            error_type="deterministic_error",
        )

    # 后台任务协程：受并发信号量约束运行 loop、关闭临时客户端并发布完成事件
    async def _run_background(
        self,
        loop: AgentLoop,
        context: ExecutionContext,
        bus: EventBus,
        run_path: Path,
        run_id: str,
        owned_provider: object | None = None,
        *,
        child_evidence: EvidenceRun | None = None,
    ) -> None:
        try:
            async with self._semaphore:
                async with EventWriter(run_path / "events.jsonl") as writer:
                    writer.subscribe(bus)
                    await loop.run(context)
        except asyncio.CancelledError:
            if not context.is_done():
                context.mark_failed("cancelled")
            raise
        finally:
            if owned_provider is not None:
                await _close_provider(owned_provider)
            if (
                child_evidence is not None
                and self._evidence is not None
                and child_evidence is not self._evidence
            ):
                self._evidence.merge_from(child_evidence)
            await self._parent_bus.publish(
                SubagentFinishedEvent(
                    run_id=run_id,
                    parent_run_id=self._parent_run_id,
                    status=context.status,
                    ts=_now(),
                )
            )

    # 按角色权限构建子运行的工具注册表，深度允许时注册子 Agent 工具，受控注入只读知识工具
    def _build_child_registry(
        self,
        child_bus: EventBus,
        child_run_id: str,
        profile: AgentProfile | None,
        *,
        child_evidence: EvidenceRun | None = None,
    ) -> ToolRegistry:
        registry = ToolRegistry(
            profile.allowed_tools if profile is not None else None,
            disallowed_tools=profile.disallowed_tools if profile is not None else None,
        )
        child_task_manager = (
            self._task_manager
            if self._task_manager is not None
            else TaskManager(self._runs_dir / child_run_id / ".tasks")
        )
        for tool in [
            ReadFileTool(self._workspace_root),
            GrepSearchTool(self._workspace_root),
            GlobFilesTool(self._workspace_root),
            DbSchemaTool(self._workspace_root),
            DbQueryTool(self._workspace_root),
            CodeExecTool(self._runs_dir / child_run_id),
            BashTool(self._workspace_root),
            WriteFileTool(self._workspace_root),
            ListDirTool(self._workspace_root),
            TaskCreateTool(child_task_manager),
            TaskUpdateTool(child_task_manager),
            TaskListTool(child_task_manager),
            TaskGetTool(child_task_manager),
        ]:
            registry.register(tool)

        if child_evidence is not None and profile is not None and profile.include_knowledge:
            registry.register(MemorySearchTool(child_evidence))
            registry.register(EpisodeSearchTool(child_evidence))
            registry.register(KnowledgeSearchTool(child_evidence))
            registry.register(DocumentReadSectionTool(child_evidence))

        if self._depth < 1:
            registry.register(
                SpawnAgentTool(
                    provider=self._provider,
                    parent_bus=child_bus,
                    parent_run_id=child_run_id,
                    permission_manager=self._permission_manager,
                    max_steps=self._max_steps,
                    task_registry=self._task_registry,
                    runs_dir=self._runs_dir,
                    session_id=self._session_id,
                    depth=self._depth + 1,
                    workspace_root=self._workspace_root,
                    provider_factory=self._provider_factory,
                    evidence=self._evidence,
                    evidence_factory=self._evidence_factory,
                    global_context=self._global_context,
                    project_context=self._project_context,
                    root_goal=self._root_goal,
                    budget=self._budget,
                    task_manager=child_task_manager,
                    shared_semaphore=self._semaphore,
                    shared_spawn_state=self._spawn_state,
                )
            )
            registry.register(
                AgentResultTool(
                    self._task_registry, max_return_chars=self._budget.max_return_chars
                )
            )

        return registry


class AgentResultParams(BaseModel):
    model_config = ConfigDict(extra="ignore")
    run_id: str = ""
    run_ids: list[str] = Field(default_factory=list)
    wait: bool = False
    timeout_s: float = Field(default=60.0, gt=0.0, le=300.0)


# 查询或阻塞等待单个/多个后台 subagent 的执行状态与最终结果
class AgentResultTool(BaseTool):
    name = "agent_result"
    description = (
        "Retrieve or wait for the result of background sub-agent(s) started with spawn_agent. "
        "Pass wait=true to await completion instead of polling, and run_ids=[...] to collect "
        "multiple parallel subagents in one call."
    )
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "run_id": {
                "type": "string",
                "description": "Single run_id returned by spawn_agent(run_in_background=true)",
            },
            "run_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Multiple run_ids to query or await together in one call.",
            },
            "wait": {
                "type": "boolean",
                "description": (
                    "When true, waits up to timeout_s for completion instead of polling."
                ),
            },
            "timeout_s": {
                "type": "number",
                "description": "Maximum seconds to wait when wait=true (default 60).",
            },
        },
    }
    params_model = AgentResultParams

    # 初始化，持有共享的后台任务注册表与返回文本截断上限
    def __init__(
        self,
        task_registry: BackgroundTaskRegistry,
        *,
        max_return_chars: int = 6000,
    ) -> None:
        self._task_registry = task_registry
        self._max_return_chars = max_return_chars

    # 读取单个任务状态并格式化为 ToolResult
    def _format_single(self, run_id: str) -> ToolResult:
        entry = self._task_registry.get(run_id)
        if entry is None:
            return ToolResult(
                content=f"Unknown run_id: {run_id}. Only background subagents can be queried.",
                is_error=True,
                error_type="runtime_error",
            )
        task, context = entry
        if not task.done():
            return ToolResult(content="still running")
        if task.cancelled():
            return ToolResult(
                content="Subagent was cancelled.", is_error=True, error_type="runtime_error"
            )
        exc = task.exception()
        if exc is not None:
            return ToolResult(
                content=f"Subagent raised an exception: {exc}",
                is_error=True,
                error_type="runtime_error",
            )
        text = context.result or "Subagent completed with no text result."
        if context.status != "success":
            err = (
                context.result
                or f"Subagent failed (status={context.status}, reason={context.reason})"
            )
            return ToolResult(
                content=truncate_subagent_output(err, self._max_return_chars),
                is_error=True,
                error_type="runtime_error",
            )
        return ToolResult(
            content=truncate_subagent_output(text, self._max_return_chars)
        )

    # 查询或阻塞等待指定 run_id / run_ids 的后台任务，返回单条或批量汇总结果
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        p = AgentResultParams.model_validate(params)
        target_ids = list(p.run_ids)
        if p.run_id and p.run_id not in target_ids:
            target_ids.insert(0, p.run_id)
        if not target_ids:
            return ToolResult(
                content="Provide either run_id or non-empty run_ids.",
                is_error=True,
                error_type="schema_error",
            )

        if len(target_ids) == 1 and not p.run_ids:
            rid = target_ids[0]
            entry = self._task_registry.get(rid)
            if entry is None:
                return self._format_single(rid)
            task, _ = entry
            if p.wait and not task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=p.timeout_s)
                except TimeoutError:
                    return ToolResult(content="still running (timed out waiting)")
            return self._format_single(rid)

        if p.wait:
            pending_tasks = []
            for rid in target_ids:
                entry = self._task_registry.get(rid)
                if entry is not None and not entry[0].done():
                    pending_tasks.append(entry[0])
            if pending_tasks:
                await asyncio.wait(pending_tasks, timeout=p.timeout_s)

        batch_results: dict[str, dict[str, object]] = {}
        any_error = False
        per_item_limit = max(400, self._max_return_chars // max(1, len(target_ids)))
        for rid in target_ids:
            res = self._format_single(rid)
            if res.is_error:
                any_error = True
            status_label = (
                "error"
                if res.is_error
                else ("running" if res.content == "still running" else "done")
            )
            batch_results[rid] = {
                "status": status_label,
                "output": truncate_subagent_output(res.content, per_item_limit),
            }
        return ToolResult(
            content=json.dumps(batch_results, ensure_ascii=False, indent=2),
            is_error=any_error,
            error_type="runtime_error" if any_error else None,
        )
