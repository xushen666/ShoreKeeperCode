from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, Field

from shorekeeper.core.subagent.contracts import (
    ExecutionOutput,
    PlanOutput,
    ReviewOutput,
    SubagentBudget,
    parse_structured_output,
)
from shorekeeper.core.subagent.registry import BackgroundTaskRegistry
from shorekeeper.core.subagent.router import RouteDecision, recommend_execution_mode
from shorekeeper.core.subagent.tool import AgentResultTool, SpawnAgentTool


class OrchestrationOutcome(BaseModel):
    status: Literal["completed", "escalated", "failed", "single_agent_recommended"]
    route: RouteDecision
    plan: PlanOutput | None = None
    execution: ExecutionOutput | None = None
    reviews: list[ReviewOutput] = Field(default_factory=list)
    scout_reports: dict[str, str] = Field(default_factory=dict)
    review_rounds: int = 0
    final_summary: str = ""
    reason: str | None = None


# 代码受控的多智能体状态机编排器：路由评估 -> 并行探查或规划/执行/审查闭环（带硬停止与防扯皮规范）
class MultiAgentOrchestrator:
    # 绑定派发工具、后台任务注册表和全局预算配置
    def __init__(
        self,
        spawn_tool: SpawnAgentTool,
        task_registry: BackgroundTaskRegistry,
        *,
        budget: SubagentBudget | None = None,
    ) -> None:
        self._spawn = spawn_tool
        self._registry = task_registry
        self._budget = budget or SubagentBudget()

    # 按任务复杂度自动路由并执行受控多智能体状态机
    async def run(
        self,
        original_goal: str,
        *,
        force_multi_agent: bool = False,
        file_count_hint: int = 0,
        has_knowledge_base: bool = False,
        requires_verification: bool = False,
    ) -> OrchestrationOutcome:
        route = recommend_execution_mode(
            original_goal,
            file_count_hint=file_count_hint,
            has_knowledge_base=has_knowledge_base,
            requires_verification=requires_verification,
        )
        if route.mode == "single_agent" and not force_multi_agent:
            return OrchestrationOutcome(
                status="single_agent_recommended",
                route=route,
                final_summary=route.reason,
                reason="single_agent_sufficient",
            )

        if route.mode == "parallel_scouts" and not force_multi_agent:
            return await self._run_parallel_scouts(original_goal, route)

        return await self._run_plan_execute_review(original_goal, route)

    # 并行派发只读探查子 Agent，并用批量等待一次性回收结果
    async def _run_parallel_scouts(
        self, original_goal: str, route: RouteDecision
    ) -> OrchestrationOutcome:
        spawned: dict[str, str] = {}
        for role in route.recommended_roles:
            res = await self._spawn.invoke({
                "description": f"{role} 探查",
                "subagent_type": role,
                "prompt": f"围绕以下目标开展只读探查并精炼汇报：\n{original_goal}",
                "original_goal": original_goal,
                "run_in_background": True,
            })
            if res.is_error:
                return OrchestrationOutcome(
                    status="failed",
                    route=route,
                    final_summary=res.content,
                    reason=f"spawn_{role}_failed",
                )
            run_id = res.content.split("run_id=")[1].split(".")[0]
            spawned[run_id] = role

        result_tool = AgentResultTool(
            self._registry, max_return_chars=self._budget.max_return_chars
        )
        collected = await result_tool.invoke({
            "run_ids": list(spawned),
            "wait": True,
            "timeout_s": self._budget.wait_timeout_s,
        })
        reports: dict[str, str] = {}
        try:
            payload = json.loads(collected.content)
        except json.JSONDecodeError:
            payload = {}
        for rid, role in spawned.items():
            entry = payload.get(rid, {})
            reports[role] = str(entry.get("output", collected.content))

        summary_lines = [f"### {role}\n{text}" for role, text in reports.items()]
        return OrchestrationOutcome(
            status="failed" if collected.is_error else "completed",
            route=route,
            scout_reports=reports,
            final_summary="\n\n".join(summary_lines),
            reason="scout_error" if collected.is_error else None,
        )

    # 运行代码受控的 Planner -> Executor -> Reviewer 有界状态机（最多 max_review_rounds 轮）
    async def _run_plan_execute_review(
        self, original_goal: str, route: RouteDecision
    ) -> OrchestrationOutcome:
        plan_res = await self._spawn.invoke({
            "description": "制定执行计划",
            "subagent_type": "planner",
            "prompt": f"为以下目标制定可验证的执行计划：\n{original_goal}",
            "original_goal": original_goal,
            "stop_criteria": ["输出有序步骤与每步验收标准", "不执行任何写操作"],
        })
        if plan_res.is_error:
            return OrchestrationOutcome(
                status="failed",
                route=route,
                final_summary=plan_res.content,
                reason="planner_failed",
            )
        parsed_plan = parse_structured_output("plan", plan_res.content)
        plan_obj = parsed_plan if isinstance(parsed_plan, PlanOutput) else None

        reviews: list[ReviewOutput] = []
        last_exec: ExecutionOutput | None = None
        last_exec_text = ""
        blocking_feedback: list[str] = []

        for round_idx in range(1, self._budget.max_review_rounds + 1):
            exec_prompt = (
                f"请严格按计划执行操作。\n\n## Plan\n{plan_res.content}"
            )
            if blocking_feedback:
                issues_text = "\n".join(f"- {item}" for item in blocking_feedback)
                exec_prompt += (
                    "\n\n## Blocking Issues From Reviewer (Fix Only These)\n"
                    f"{issues_text}"
                )

            exec_res = await self._spawn.invoke({
                "description": f"执行计划 第{round_idx}轮",
                "subagent_type": "executor",
                "prompt": exec_prompt,
                "original_goal": original_goal,
                "stop_criteria": ["仅完成计划内改动", "跑通客观验证后汇报"],
            })
            if exec_res.is_error:
                return OrchestrationOutcome(
                    status="failed",
                    route=route,
                    plan=plan_obj,
                    execution=last_exec,
                    reviews=reviews,
                    review_rounds=round_idx - 1,
                    final_summary=exec_res.content,
                    reason="executor_failed",
                )
            last_exec_text = exec_res.content
            parsed_exec = parse_structured_output("execution", last_exec_text)
            if isinstance(parsed_exec, ExecutionOutput):
                last_exec = parsed_exec

            review_prompt = (
                "请独立核查实际文件与测试结果是否达成原始目标（不要轻信执行自述）。\n\n"
                f"## Execution Report\n{last_exec_text}"
            )
            review_obj = None
            for attempt in range(2):
                prompt = review_prompt
                if attempt:
                    prompt += "\n\n上次结果缺少有效结论。请返回包含 passed 布尔值的 JSON 对象。"
                review_res = await self._spawn.invoke({
                    "description": f"审查产出 第{round_idx}轮",
                    "subagent_type": "reviewer",
                    "prompt": prompt,
                    "original_goal": original_goal,
                    "stop_criteria": ["区分 blocking_issues 与 minor_suggestions"],
                })
                if review_res.is_error:
                    return OrchestrationOutcome(
                        status="failed",
                        route=route,
                        plan=plan_obj,
                        execution=last_exec,
                        reviews=reviews,
                        review_rounds=round_idx,
                        final_summary=review_res.content,
                        reason="reviewer_failed",
                    )
                parsed_review = parse_structured_output("review", review_res.content)
                if isinstance(parsed_review, ReviewOutput):
                    review_obj = parsed_review
                    break
            if review_obj is None:
                return OrchestrationOutcome(
                    status="failed",
                    route=route,
                    plan=plan_obj,
                    execution=last_exec,
                    reviews=reviews,
                    review_rounds=round_idx,
                    final_summary="两次审查均未返回有效结论，请人工复核。",
                    reason="reviewer_invalid_output",
                )
            reviews.append(review_obj)

            if review_obj.passed:
                return OrchestrationOutcome(
                    status="completed",
                    route=route,
                    plan=plan_obj,
                    execution=last_exec,
                    reviews=reviews,
                    review_rounds=round_idx,
                    final_summary=last_exec_text,
                )
            if review_obj.next_action == "escalate":
                return OrchestrationOutcome(
                    status="escalated",
                    route=route,
                    plan=plan_obj,
                    execution=last_exec,
                    reviews=reviews,
                    review_rounds=round_idx,
                    final_summary="; ".join(review_obj.blocking_issues) or last_exec_text,
                    reason="reviewer_escalated",
                )
            blocking_feedback = list(review_obj.blocking_issues)

        remaining = reviews[-1].blocking_issues if reviews else []
        return OrchestrationOutcome(
            status="escalated",
            route=route,
            plan=plan_obj,
            execution=last_exec,
            reviews=reviews,
            review_rounds=self._budget.max_review_rounds,
            final_summary=(
                "已达到最大审查返工轮数，仍存在未解决阻断项："
                + ("; ".join(remaining) if remaining else "请人工复核")
            ),
            reason="max_review_rounds_exhausted",
        )
