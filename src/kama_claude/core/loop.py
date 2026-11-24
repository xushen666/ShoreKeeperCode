from __future__ import annotations

import asyncio
import logging
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from pydantic import BaseModel

from kama_claude.core.bus.events import LlmTokenEvent, StepFinishedEvent, StepStartedEvent
from kama_claude.core.context import ExecutionContext
from kama_claude.core.events.bus import EventBus
from kama_claude.core.llm.base import LLMProvider
from kama_claude.core.memory.evidence import (
    EVIDENCE_INSTRUCTIONS,
    SEARCH_NAMES,
    EvidenceError,
    EvidenceRun,
)
from kama_claude.core.tools.invocation import invoke_tool
from kama_claude.core.tools.registry import ToolRegistry

if TYPE_CHECKING:
    from kama_claude.core.compact.compactor import Compactor
    from kama_claude.core.permissions.manager import PermissionManager


log = logging.getLogger(__name__)


# 返回当前 UTC 时间
def _now() -> str:
    return datetime.now(UTC).isoformat()


class AgentLoop:
    # 初始化模型、工具、事件总线、权限管理、压缩和证据状态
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
    ) -> None:
        self._provider = provider
        self._registry = registry
        self._bus = bus
        self._permission_manager = permission_manager
        self._compactor = compactor
        self._compact_threshold = compact_threshold
        self._session_id = session_id
        self._evidence = evidence

    # 驱动 plan→act→observe 循环直到上下文终止；CancelledError 向上传播
    async def run(self, context: ExecutionContext) -> None:
        evidence = self._evidence
        live = deepcopy(context) if evidence is not None else context
        archived_prefix = max(0, len(context.messages) - 1)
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
            context.step += 1
            await self._bus.publish(
                StepStartedEvent(run_id=context.run_id, step=context.step, ts=_now())
            )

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

            # [observe] append assistant content blocks to context
            # thinking blocks must come first and be preserved verbatim for extended thinking mode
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

            # [act] execute each requested tool; errors become tool results so loop continues
            if response.stop_reason == "tool_use":
                for tc in response.tool_calls:
                    result = await invoke_tool(
                        self._registry, tc, self._bus, context.run_id,
                        permission_manager=self._permission_manager,
                        session_id=self._session_id,
                        private=evidence is not None,
                        hide_parameters=tc.name in SEARCH_NAMES,
                    )
                    live.add_tool_result(tc.id, result.content, is_error=result.is_error)
                    if evidence:
                        evidence.remember(tc.id, result)
                        content = (
                            result.content if tc.name in SEARCH_NAMES else "工具结果仅用于当前运行"
                        )
                        context.add_tool_result(tc.id, content, is_error=result.is_error)
            elif response.stop_reason == "max_tokens" and response.tool_calls:
                # Output token limit hit mid-tool-call; input is incomplete.
                # Add synthetic error results so the conversation stays balanced.
                for tc in response.tool_calls:
                    live.add_tool_result(
                        tc.id,
                        "Error: output token limit reached before the tool call completed. "
                        "Please break the task into smaller steps and try again.",
                        is_error=True,
                    )
                    if evidence:
                        context.add_tool_result(tc.id, "工具参数未生成完整", is_error=True)

            # Termination check — end_turn wins over max_steps if both hit on same step
            if response.stop_reason == "end_turn":
                answer = response.text or ""
                if evidence:
                    try:
                        answer, citations = evidence.finish(answer)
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

            # 工具结果追加完毕（messages 末尾为 user）后检查压缩，仅在 run 继续时触发
            # 此时压缩结果 [user_summary, assistant_ack] 对下一次 LLM 调用是合法输入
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
                    # 只压缩已归档的前文，保留本轮工具配对和证据引用。
                    archived = replace(context, messages=context.messages[:archived_prefix],
                                       prefill_messages=[])
                    compacted = await self._compactor.compact(archived, self._provider)
                    if compacted is not None:
                        live.messages = archived.messages + live.messages[archived_prefix:]
                        archived_prefix = 0

            await self._bus.publish(
                StepFinishedEvent(run_id=context.run_id, step=context.step, ts=_now())
            )
