from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

ExecutionMode = Literal["single_agent", "parallel_scouts", "plan_execute_review"]

_PLAN_REVIEW_KEYWORDS = (
    "重构",
    "架构",
    "全面",
    "多模块",
    "端到端",
    "迁移",
    "审查",
    "refactor",
    "migrate",
    "architecture",
    "end-to-end",
    "audit",
)
_SCOUT_KEYWORDS = (
    "排查",
    "对比",
    "调研",
    "多个文件",
    "所有文件",
    "跨文件",
    "结合笔记",
    "知识库",
    "文档",
    "compare",
    "research",
    "investigate",
    "across files",
    "codebase",
)
_KNOWLEDGE_KEYWORDS = (
    "笔记",
    "记忆",
    "知识库",
    "文档",
    "经验",
    "note",
    "memory",
    "rag",
    "document",
)


class RouteDecision(BaseModel):
    mode: ExecutionMode
    recommended_roles: list[str] = Field(default_factory=list)
    reason: str
    signals: list[str] = Field(default_factory=list)


# 依据任务复杂度与独立信号决定单 Agent 或多 Agent 协作模式（默认优先单 Agent）
def recommend_execution_mode(
    goal: str,
    *,
    file_count_hint: int = 0,
    has_knowledge_base: bool = False,
    requires_verification: bool = False,
) -> RouteDecision:
    lowered = goal.casefold()
    signals: list[str] = []

    if requires_verification:
        signals.append("requires_verification")
    plan_hits = [kw for kw in _PLAN_REVIEW_KEYWORDS if kw in lowered]
    if plan_hits:
        signals.extend(f"plan_kw:{kw}" for kw in plan_hits[:3])
    if requires_verification or plan_hits:
        return RouteDecision(
            mode="plan_execute_review",
            recommended_roles=["planner", "executor", "reviewer"],
            reason=(
                "任务跨度大或需要独立验收，"
                "采用 planner -> executor -> reviewer 受控闭环更稳妥。"
            ),
            signals=signals,
        )

    scout_hits = [kw for kw in _SCOUT_KEYWORDS if kw in lowered]
    knowledge_hits = [kw for kw in _KNOWLEDGE_KEYWORDS if kw in lowered]
    if file_count_hint >= 4:
        signals.append(f"file_count_hint:{file_count_hint}")
    if scout_hits:
        signals.extend(f"scout_kw:{kw}" for kw in scout_hits[:3])
    if knowledge_hits:
        signals.extend(f"knowledge_kw:{kw}" for kw in knowledge_hits[:3])

    if file_count_hint >= 4 or scout_hits:
        roles = ["explorer"]
        if has_knowledge_base or knowledge_hits:
            roles.append("researcher")
        return RouteDecision(
            mode="parallel_scouts",
            recommended_roles=roles,
            reason=(
                "需要大范围查代码或并行检索知识库，"
                "派生只读子 Agent 可防止主会话上下文膨胀并提速。"
            ),
            signals=signals,
        )

    return RouteDecision(
        mode="single_agent",
        recommended_roles=[],
        reason=(
            "任务范围可控或上下游强耦合，"
            "单 Agent 直接完成延迟更低、成本更省且不会产生信息转述损失。"
        ),
        signals=signals,
    )
