from __future__ import annotations

import asyncio
import logging
from copy import deepcopy
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING

from shorekeeper.core.bus.events import LlmTokenEvent, StepFinishedEvent, StepStartedEvent
from shorekeeper.core.compact.budget import offload_old_tool_results
from shorekeeper.core.context import ExecutionContext
from shorekeeper.core.events.bus import EventBus
from shorekeeper.core.evidence import (
    EVIDENCE_INSTRUCTIONS,
    EvidenceError,
    EvidenceLedger,
    EvidenceRun,
)
from shorekeeper.core.llm.base import LLMProvider
from shorekeeper.core.tools.base import ToolResult
from shorekeeper.core.tools.guard import ToolRuntimeGuard
from shorekeeper.core.tools.invocation import invoke_tool
from shorekeeper.core.tools.registry import ToolRegistry
from shorekeeper.core.trace.provider import TracingProvider
from shorekeeper.core.workbench import current_turn

if TYPE_CHECKING:
    from shorekeeper.core.compact.compactor import Compactor
    from shorekeeper.core.permissions.manager import PermissionManager
    from shorekeeper.core.session.store import SessionStore


log = logging.getLogger(__name__)


# 返回当前 UTC 时间
def _now() -> str:
    return datetime.now(UTC).isoformat()


# 仅按异常类型和状态码生成可向用户展示的提示，禁止回显请求。
def model_diagnostic(exc: Exception) -> str:
    status = getattr(exc, "status_code", None)
    name = type(exc).__name__
    if isinstance(exc, TimeoutError) or "Timeout" in name:
        return "模型请求超时，请检查服务状态和超时设置。"
    if name in {"APIConnectionError", "ConnectError"} or isinstance(exc, ConnectionError):
        return "无法连接模型服务，请检查服务地址和进程。"
    if status in (401, 403):
        return "模型鉴权失败，请检查 API Key 和模型权限。"
    if status == 429:
        return "模型请求受限，请检查额度或稍后重试。"
    if status in (400, 404, 422):
        return "模型请求被拒绝，请检查地址、模型名称与输入长度。"
    return "模型请求失败，请检查模型配置和服务状态。"


class AgentLoop:
    # 初始化模型、工具、事件总线、权限管理、压缩、守卫与证据状态
    def __init__(
        self,
        provider: LLMProvider,
        registry: ToolRegistry,
        bus: EventBus,
        *,
        permission_manager: PermissionManager | None = None,
        compactor: Compactor | None = None,
        compact_threshold: float = 0.80,
        session_id: str = "",
        evidence: EvidenceRun | None = None,
        guard: ToolRuntimeGuard | None = None,
        session_store: SessionStore | None = None,
        base_history_len: int = 0,
        prefill_len: int = 0,
    ) -> None:
        self._provider = provider
        self._registry = registry
        self._bus = bus
        self._permission_manager = permission_manager
        self._compactor = compactor
        self._compact_threshold = compact_threshold
        self._session_id = session_id
        self._evidence = evidence
        self._guard = guard or ToolRuntimeGuard()
        self._session_store = session_store
        self._base_history_len = base_history_len
        self._prefill_len = prefill_len

    # 驱动 plan→act→observe 循环，接入工具守卫、旧输出卸荷、非破坏性压缩和 1 次引用自修复
    async def run(self, context: ExecutionContext) -> None:
        evidence = self._evidence
        standalone_ledger = EvidenceLedger() if evidence is None else None
        live = deepcopy(context)
        turn = current_turn.get()
        if turn and turn.run_id != context.run_id:
            turn = None
        repair_used = False
        needs_follow_up = False
        received_evidence = False

        while not context.is_done():
            context.step += 1
            limit_reached = context.max_steps is not None and context.step >= context.max_steps
            no_progress = needs_follow_up and self._guard.loop_guard.should_converge()
            allow_tools = not no_progress and (not limit_reached or context.step == 1)
            closing_reason = None
            if turn:
                turn.accepting = not limit_reached and allow_tools
                for instruction in turn.instructions:
                    for target in (live, context):
                        target.messages.append({"role": "user", "content": instruction})
                turn.instructions.clear()
            if not allow_tools and needs_follow_up:
                closing_reason = "exceeded_max_steps" if limit_reached else "no_progress"
            await self._bus.publish(
                StepStartedEvent(run_id=context.run_id, step=context.step, ts=_now())
            )

            live.messages = offload_old_tool_results(live.messages)

            # [plan] call LLM — API errors terminate the run
            try:
                trace_messages = live.messages
                messages = evidence.request(trace_messages) if evidence else trace_messages
                received_evidence = received_evidence or messages != trace_messages
                system = context.system_prompt(
                    "You are a helpful AI assistant. "
                    "Use the available tools to complete the user's goal. "
                    "For code changes, inspect relevant sources first, preserve unrelated edits, "
                    "run relevant checks when authorized, and report files, results and gaps. "
                    "For simple single-step requests or quick local edits, answer or act directly. "
                    "For complex, multi-step, or cross-file tasks, break down steps first with "
                    "task_create and track progress with task_update; when independent planning, "
                    "implementation, and verification are beneficial, delegate to subagents via "
                    "spawn_agent (planner -> executor -> reviewer). "
                    "When the goal is fully achieved, respond with a final answer "
                    "and do not call any more tools."
                )
                if evidence:
                    system += EVIDENCE_INSTRUCTIONS
                if closing_reason is not None:
                    reason_text = "Step limit" if limit_reached else "No new tool results"
                    follow_up = {
                        "role": "user",
                        "content": (
                            f"[{reason_text}] Summarize the findings verified so far and identify "
                            "the work that remains. Only answer in text using the results above."
                        ),
                    }
                    messages = [*messages, follow_up]
                    trace_messages = [*trace_messages, follow_up]
                chat = self._provider.chat
                if evidence and isinstance(self._provider, TracingProvider):
                    chat = partial(self._provider.chat, trace_messages=trace_messages)
                if not allow_tools:
                    chat = partial(chat, allow_tools=False)
                response = await chat(
                    messages=messages,
                    tool_schemas=self._registry.tool_schemas(),
                    bus=self._bus,
                    run_id=context.run_id,
                    step=context.step,
                    system=system,
                )
            except asyncio.CancelledError:
                context.mark_failed("cancelled")
                raise
            except EvidenceError as exc:
                context.mark_failed(str(exc))
                break
            except Exception as exc:
                log.error(
                    "LLM call failed run_id=%s category=%s", context.run_id, type(exc).__name__
                )
                context.diagnostic = model_diagnostic(exc)
                context.mark_failed("llm_error")
                break

            # 阻止最后一步执行工具，并保留收尾答复已经返回的文字。
            tool_calls = response.tool_calls if allow_tools else []
            stop_reason = response.stop_reason
            if closing_reason is not None and response.text:
                stop_reason = "end_turn"
            needs_follow_up = stop_reason != "end_turn"

            # [observe] append assistant content blocks to context
            blocks: list[dict[str, object]] = []
            if response.text:
                blocks.append({"type": "text", "text": response.text})
            for tc in tool_calls:
                blocks.append(
                    {"type": "tool_use", "id": tc.id, "name": tc.name, "input": tc.input}
                )
            # 当轮工具续调按原样回传推理，含证据的推理不进入会话历史。
            live_blocks = [*response.thinking_blocks, *blocks]
            history_blocks = blocks if received_evidence else live_blocks
            live.add_assistant_message(live_blocks)
            if tool_calls or (stop_reason == "max_tokens" and history_blocks):
                context.add_assistant_message(list(history_blocks))

            # [act] execute each requested tool with runtime guard
            if stop_reason == "tool_use" and tool_calls:
                for tc in tool_calls:
                    if turn and turn.instructions:
                        for target in (live, context):
                            target.add_tool_result(tc.id, "用户已补充要求，请重新规划。", True)
                        continue
                    result = await invoke_tool(
                        self._registry, tc, self._bus, context.run_id,
                        permission_manager=self._permission_manager,
                        session_id=self._session_id,
                        private=False,
                        hide_parameters=False,
                        guard=self._guard,
                    )
                    live.add_tool_result(tc.id, result.content, is_error=result.is_error)
                    context.add_tool_result(tc.id, result.content, is_error=result.is_error)
                    if evidence:
                        evidence.remember_tool(tc.id, result)
                    elif standalone_ledger is not None and result.evidence:
                        for item in result.evidence:
                            standalone_ledger.add_tool_evidence(item)
            elif stop_reason == "max_tokens" and tool_calls:
                for tc in tool_calls:
                    live.add_tool_result(
                        tc.id,
                        "Error: output token limit reached before the tool call completed. "
                        "Please break the task into smaller steps and try again.",
                        is_error=True,
                    )
                    context.add_tool_result(tc.id, "工具参数未生成完整", is_error=True)
                    self._guard.after_call(tc.name, tc.input, ToolResult(
                        content="工具参数未生成完整",
                        is_error=True,
                        error_type="schema_error",
                    ))

            # Termination & citation verification with up to 1 bounded self-repair turn
            if turn and turn.instructions and stop_reason == "end_turn":
                if history_blocks:
                    context.add_assistant_message(list(history_blocks))
                await self._bus.publish(
                    StepFinishedEvent(run_id=context.run_id, step=context.step, ts=_now())
                )
                continue
            if stop_reason == "end_turn":
                if turn:
                    turn.accepting = False
                raw_answer = response.text or ""
                answer = raw_answer
                if evidence:
                    try:
                        check = await evidence.verify(answer)
                        if not check.ok and not repair_used and allow_tools and not limit_reached:
                            repair_used = True
                            feedback = "；".join(check.issues)
                            live.messages.append({
                                "role": "user",
                                "content": (
                                    "[Citation Guard] 请修正以下引用或依据问题后重新给出完整答复："
                                    f"{feedback}。"
                                    "只能引用本轮真实获得的 [Ek] 编号；若证据不足请直接说明。"
                                ),
                            })
                            await self._bus.publish(
                                StepFinishedEvent(
                                    run_id=context.run_id, step=context.step, ts=_now(),
                                )
                            )
                            continue
                        if not check.ok:
                            answer = (
                                f"{answer}\n\n[核验提示] 以下部分缺少直接证据支撑或"
                                f"引用编号无法核验：{'；'.join(check.issues)}"
                            )
                        answer, citations = evidence.format_final(answer)
                    except EvidenceError as exc:
                        context.mark_failed(str(exc))
                        break
                    retained_thinking = [] if received_evidence else response.thinking_blocks
                    context.add_assistant_message([
                        *retained_thinking, {"type": "text", "text": answer},
                    ])
                    suffix = answer[len(raw_answer):] if answer.startswith(raw_answer) else answer
                    if suffix or citations:
                        await self._bus.publish(LlmTokenEvent(
                            run_id=context.run_id, token=suffix, ts=_now(),
                            transient=False, citations=citations,
                        ))
                else:
                    context.add_assistant_message(list(history_blocks))
                context.result = answer
                if closing_reason is not None:
                    context.mark_failed(closing_reason)
                else:
                    context.mark_success()
            elif closing_reason is not None:
                context.mark_failed(closing_reason)
            elif limit_reached:
                context.mark_failed("exceeded_max_steps")
            elif stop_reason == "max_tokens" and not tool_calls:
                context.result = response.text or ""
                context.mark_failed("llm_output_limit")
            elif not tool_calls or stop_reason not in ("tool_use", "max_tokens"):
                context.mark_failed("llm_error")

            # 多轮非破坏性压缩（隔离模型视图与待写盘消息，支持单轮内连续压缩与检查点持久化）
            if (
                not context.is_done()
                and stop_reason == "tool_use"
                and self._compactor is not None
                and self._compact_threshold > 0
                and response.usage is not None
                and response.usage.context_pct >= self._compact_threshold
            ):
                compacted = await self._compactor.compact(live, self._provider)
                if compacted is not None:
                    if self._session_store is not None and self._session_id:
                        offset = self._base_history_len + max(
                            0, len(context.messages) - self._prefill_len
                        )
                        self._session_store.write_compaction_checkpoint(
                            self._session_id,
                            list(live.messages),
                            source_message_count=offset,
                        )
                    live.messages.append({
                        "role": "user",
                        "content": (
                            "Continue completing the current task based on the summary above."
                        ),
                    })

            await self._bus.publish(
                StepFinishedEvent(run_id=context.run_id, step=context.step, ts=_now())
            )
