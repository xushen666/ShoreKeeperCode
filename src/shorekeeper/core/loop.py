from __future__ import annotations

import asyncio
import logging
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from pydantic import BaseModel

from shorekeeper.core.bus.events import LlmTokenEvent, StepFinishedEvent, StepStartedEvent
from shorekeeper.core.compact.budget import RunBudgetTracker, offload_old_tool_results
from shorekeeper.core.context import ExecutionContext
from shorekeeper.core.events.bus import EventBus
from shorekeeper.core.evidence import (
    EVIDENCE_INSTRUCTIONS,
    SEARCH_NAMES,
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
        budget_tracker: RunBudgetTracker | None = None,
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
        self._budget_tracker = budget_tracker

    # 驱动 plan→act→observe 循环，接入工具守卫、旧输出卸荷、非破坏性压缩和 1 次引用自修复
    async def run(self, context: ExecutionContext) -> None:
        evidence = self._evidence
        standalone_ledger = EvidenceLedger() if evidence is None else None
        live = deepcopy(context) if evidence is not None else context
        archived_prefix = max(0, len(context.messages) - 1)
        repair_used = False
        model_events: list[BaseModel] = []
        model_bus = self._bus
        if evidence is not None:
            model_bus = EventBus()

            # 暂存模型元数据，答复正文在引用校验后单独发布
            async def collect(event: BaseModel) -> None:
                if not isinstance(event, LlmTokenEvent):
                    model_events.append(event)

            model_bus.subscribe(collect)

        while not context.is_done():
            if self._budget_tracker is not None:
                pre_exceeded = self._budget_tracker.check_exceeded()
                if pre_exceeded is not None:
                    context.mark_failed(pre_exceeded)
                    break

            context.step += 1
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
                    "When the goal is fully achieved, respond with a final answer "
                    "and do not call any more tools."
                )
                response = await self._provider.chat(
                    messages=messages,
                    tool_schemas=self._registry.tool_schemas(),
                    bus=model_bus,
                    run_id=context.run_id,
                    step=context.step,
                    system=system + EVIDENCE_INSTRUCTIONS if evidence else system,
                )
                for event in model_events:
                    await self._bus.publish(event)
                model_events.clear()
            except asyncio.CancelledError:
                context.mark_failed("cancelled")
                raise
            except EvidenceError as exc:
                context.mark_failed(str(exc))
                break
            except Exception as exc:
                if evidence:
                    log.error("LLM call failed run_id=%s category=%s",
                              context.run_id, type(exc).__name__)
                else:
                    log.exception("LLM call failed run_id=%s step=%d", context.run_id, context.step)
                context.mark_failed("llm_error")
                break

            budget_exceeded: str | None = None
            if self._budget_tracker is not None and response.usage is not None:
                model_id = str(getattr(self._provider, "model_name", "claude-sonnet-4-6"))
                self._budget_tracker.record_usage(model_id, response.usage)
                budget_exceeded = self._budget_tracker.check_exceeded()

            if budget_exceeded is not None:
                text_blocks: list[dict[str, object]] = list(response.thinking_blocks)
                if response.text:
                    text_blocks.append({"type": "text", "text": response.text})
                    context.result = response.text
                if text_blocks:
                    live.add_assistant_message(text_blocks)
                context.mark_failed(budget_exceeded)
                await self._bus.publish(
                    StepFinishedEvent(run_id=context.run_id, step=context.step, ts=_now())
                )
                break

            # [observe] append assistant content blocks to context
            blocks: list[dict[str, object]] = list(response.thinking_blocks)
            if response.text:
                blocks.append({"type": "text", "text": response.text})
            for tc in response.tool_calls:
                blocks.append(
                    {"type": "tool_use", "id": tc.id, "name": tc.name, "input": tc.input}
                )
            live.add_assistant_message(blocks)
            if evidence and response.tool_calls:
                context.add_assistant_message([
                    {"type": "tool_use", "id": tc.id, "name": tc.name, "input": {}}
                    for tc in response.tool_calls
                ])

            # [act] execute each requested tool with runtime guard
            if response.stop_reason == "tool_use":
                for tc in response.tool_calls:
                    result = await invoke_tool(
                        self._registry, tc, self._bus, context.run_id,
                        permission_manager=self._permission_manager,
                        session_id=self._session_id,
                        private=evidence is not None,
                        hide_parameters=tc.name in SEARCH_NAMES,
                        guard=self._guard,
                    )
                    live.add_tool_result(tc.id, result.content, is_error=result.is_error)
                    if evidence:
                        evidence.remember_tool(tc.id, result)
                        content = (
                            result.content if tc.name in SEARCH_NAMES else "工具结果仅用于当前运行"
                        )
                        context.add_tool_result(tc.id, content, is_error=result.is_error)
                    elif standalone_ledger is not None and result.evidence:
                        for item in result.evidence:
                            standalone_ledger.add_tool_evidence(item)
                if self._guard.loop_guard.should_converge() and context.step < context.max_steps:
                    live.messages.append({
                        "role": "user",
                        "content": (
                            "[System Guard] 连续多步工具调用未产生有效新进展，"
                            "请停止继续试错，直接整理已核实信息作答或向用户说明缺失项。"
                        ),
                    })
                if (
                    self._budget_tracker is not None
                    and self._budget_tracker.should_warn()
                    and context.step < context.max_steps
                ):
                    warn_text = (
                        "[Budget Warning] >=80% of run/session budget consumed. "
                        "Converge now and provide your final answer without unnecessary tool calls."
                    )
                    last_msg = live.messages[-1] if live.messages else None
                    if (
                        last_msg is not None
                        and last_msg.get("role") == "user"
                        and isinstance(last_msg.get("content"), list)
                    ):
                        last_msg["content"].append({"type": "text", "text": warn_text})
                    else:
                        live.messages.append({"role": "user", "content": warn_text})
            elif response.stop_reason == "max_tokens" and response.tool_calls:
                for tc in response.tool_calls:
                    live.add_tool_result(
                        tc.id,
                        "Error: output token limit reached before the tool call completed. "
                        "Please break the task into smaller steps and try again.",
                        is_error=True,
                    )
                    if evidence:
                        context.add_tool_result(tc.id, "工具参数未生成完整", is_error=True)

            # Termination & citation verification with up to 1 bounded self-repair turn
            if response.stop_reason == "end_turn":
                answer = response.text or ""
                if evidence:
                    try:
                        check = await evidence.verify(answer)
                        if not check.ok and not repair_used and context.step < context.max_steps:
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
                    await self._bus.publish(LlmTokenEvent(
                        run_id=context.run_id, token=answer, ts=_now(),
                        transient=True, citations=citations,
                    ))
                context.result = answer
                context.mark_success()
            elif context.step >= context.max_steps:
                context.mark_failed("exceeded_max_steps")

            # 多轮非破坏性压缩（保留原消息历史不被破坏）
            if (
                not context.is_done()
                and response.stop_reason == "tool_use"
                and self._compactor is not None
                and self._compact_threshold > 0
                and response.usage is not None
                and response.usage.context_pct >= self._compact_threshold
            ):
                if evidence is None:
                    await self._compactor.compact(context, self._provider)
                elif archived_prefix:
                    archived = replace(
                        context, messages=context.messages[:archived_prefix], prefill_messages=[],
                    )
                    compacted = await self._compactor.compact(archived, self._provider)
                    if compacted is not None:
                        live.messages = archived.messages + live.messages[archived_prefix:]
                        archived_prefix = 0

            await self._bus.publish(
                StepFinishedEvent(run_id=context.run_id, step=context.step, ts=_now())
            )
