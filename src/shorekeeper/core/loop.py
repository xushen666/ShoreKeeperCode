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
from shorekeeper.core.tools.guard import ToolRuntimeGuard
from shorekeeper.core.tools.invocation import invoke_tool
from shorekeeper.core.tools.registry import ToolRegistry

if TYPE_CHECKING:
    from shorekeeper.core.compact.compactor import Compactor
    from shorekeeper.core.permissions.manager import PermissionManager
    from shorekeeper.core.session.store import SessionStore


log = logging.getLogger(__name__)


# 返回当前 UTC 时间
def _now() -> str:
    return datetime.now(UTC).isoformat()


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
        repair_used = False
        needs_follow_up = False

        while not context.is_done():
            context.step += 1
            limit_reached = context.max_steps is not None and context.step >= context.max_steps
            allow_tools = not limit_reached or context.step == 1
            summarize_progress = not allow_tools and needs_follow_up
            await self._bus.publish(
                StepStartedEvent(run_id=context.run_id, step=context.step, ts=_now())
            )

            live.messages = offload_old_tool_results(live.messages)

            # [plan] call LLM — API errors terminate the run
            try:
                messages = evidence.request(live.messages) if evidence else live.messages
                system = context.system_prompt(
                    "You are a helpful AI assistant. "
                    "Use the available tools to complete the user's goal. "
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
                if summarize_progress:
                    messages = [*messages, {
                        "role": "user",
                        "content": (
                            "[Step limit] Summarize the findings verified so far and identify the "
                            "work that remains. Only answer in text using the results above."
                        ),
                    }]
                chat = self._provider.chat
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
            except Exception:
                log.exception("LLM call failed run_id=%s step=%d", context.run_id, context.step)
                context.mark_failed("llm_error")
                break

            # 阻止最后一步执行工具，并保留收尾答复已经返回的文字。
            tool_calls = response.tool_calls if allow_tools else []
            stop_reason = response.stop_reason
            if summarize_progress and response.text:
                stop_reason = "end_turn"
            needs_follow_up = stop_reason != "end_turn"

            # [observe] append assistant content blocks to context
            blocks: list[dict[str, object]] = list(response.thinking_blocks)
            if response.text:
                blocks.append({"type": "text", "text": response.text})
            for tc in tool_calls:
                blocks.append(
                    {"type": "tool_use", "id": tc.id, "name": tc.name, "input": tc.input}
                )
            live.add_assistant_message(blocks)
            if tool_calls or (stop_reason == "max_tokens" and blocks):
                context.add_assistant_message(list(blocks))

            # [act] execute each requested tool with runtime guard
            if stop_reason == "tool_use" and tool_calls:
                for tc in tool_calls:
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
                if self._guard.loop_guard.should_converge() and not limit_reached:
                    live.messages.append({
                        "role": "user",
                        "content": (
                            "[System Guard] 连续多步工具调用未产生有效新进展，"
                            "请停止继续试错，直接整理已核实信息作答或向用户说明缺失项。"
                        ),
                    })
            elif stop_reason == "max_tokens" and tool_calls:
                for tc in tool_calls:
                    live.add_tool_result(
                        tc.id,
                        "Error: output token limit reached before the tool call completed. "
                        "Please break the task into smaller steps and try again.",
                        is_error=True,
                    )
                    context.add_tool_result(tc.id, "工具参数未生成完整", is_error=True)

            # Termination & citation verification with up to 1 bounded self-repair turn
            if stop_reason == "end_turn":
                raw_answer = response.text or ""
                answer = raw_answer
                if evidence:
                    try:
                        check = await evidence.verify(answer)
                        if not check.ok and not repair_used and not limit_reached:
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
                    context.add_assistant_message([{"type": "text", "text": answer}])
                    suffix = answer[len(raw_answer):] if answer.startswith(raw_answer) else answer
                    if suffix or citations:
                        await self._bus.publish(LlmTokenEvent(
                            run_id=context.run_id, token=suffix, ts=_now(),
                            transient=False, citations=citations,
                        ))
                else:
                    context.add_assistant_message(list(blocks))
                context.result = answer
                if summarize_progress:
                    context.mark_failed("exceeded_max_steps")
                else:
                    context.mark_success()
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
