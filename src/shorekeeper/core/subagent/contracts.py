from __future__ import annotations

import json
import re
from typing import Literal

from pydantic import BaseModel, Field, StrictBool, ValidationError, model_validator

_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


class SubagentBudget(BaseModel):
    max_spawns: int = Field(default=6, ge=1, le=20)
    max_concurrency: int = Field(default=3, ge=1, le=10)
    default_max_steps: int = Field(default=12, ge=1, le=50)
    max_review_rounds: int = Field(default=2, ge=1, le=5)
    wait_timeout_s: float = Field(default=120.0, gt=0.0)
    max_return_chars: int = Field(default=6000, ge=200)


class SubagentInputContract(BaseModel):
    original_goal: str
    task_goal: str
    scope_constraints: list[str] = Field(default_factory=list)
    stop_criteria: list[str] = Field(default_factory=list)

    # 渲染带原始目标锚定、范围约束和停止条件的子 Agent 任务提示词
    def render(self) -> str:
        parts = [
            f"## Original User Goal (Do Not Drift)\n{self.original_goal.strip()}",
            f"## Assigned Subtask\n{self.task_goal.strip()}",
        ]
        if self.scope_constraints:
            lines = "\n".join(f"- {item}" for item in self.scope_constraints)
            parts.append(f"## Scope Constraints\n{lines}")
        if self.stop_criteria:
            lines = "\n".join(f"- {item}" for item in self.stop_criteria)
            parts.append(f"## Stop Criteria\n{lines}")
        return "\n\n".join(parts)


class PlanStep(BaseModel):
    step: str
    expected_output: str = ""
    success_criteria: str = ""


class PlanOutput(BaseModel):
    steps: list[PlanStep] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    stop_criteria: list[str] = Field(default_factory=list)


class ExecutionOutput(BaseModel):
    completed_steps: list[str] = Field(default_factory=list)
    changed_files: list[str] = Field(default_factory=list)
    verification: str = ""
    blockers: list[str] = Field(default_factory=list)


class ReviewOutput(BaseModel):
    passed: StrictBool
    blocking_issues: list[str] = Field(default_factory=list)
    minor_suggestions: list[str] = Field(default_factory=list)
    checked_artifacts: list[str] = Field(default_factory=list)
    next_action: Literal["approve", "revise", "escalate"] = "approve"

    # 规范化评审结论：无致命问题时自动放行，防止无休止吹毛求疵
    @model_validator(mode="after")
    def _normalize_verdict(self) -> ReviewOutput:
        if self.next_action == "escalate":
            self.passed = False
            return self
        if self.blocking_issues:
            self.passed = False
            if self.next_action == "approve":
                self.next_action = "revise"
        else:
            self.passed = True
            if self.next_action == "revise":
                self.next_action = "approve"
        return self


class CritiqueOutput(BaseModel):
    risk_level: Literal["low", "medium", "high"] = "low"
    blocking_issues: list[str] = Field(default_factory=list)
    improvements: list[str] = Field(default_factory=list)
    rationale: str = ""


class ResearchOutput(BaseModel):
    summary: str = ""
    findings: list[str] = Field(default_factory=list)
    evidence_refs: list[str] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)


SCHEMA_MODELS: dict[str, type[BaseModel]] = {
    "plan": PlanOutput,
    "execution": ExecutionOutput,
    "review": ReviewOutput,
    "critique": CritiqueOutput,
    "research": ResearchOutput,
}


# 从模型文本输出中提取并校验结构化 JSON，无法解析时返回 None
def parse_structured_output(schema_name: str, raw_text: str) -> BaseModel | None:
    model_cls = SCHEMA_MODELS.get(schema_name)
    if model_cls is None or not raw_text.strip():
        return None
    candidates: list[str] = [m.group(1) for m in _JSON_BLOCK_RE.finditer(raw_text)]
    stripped = raw_text.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        candidates.append(stripped)
    else:
        first = stripped.find("{")
        last = stripped.rfind("}")
        if first != -1 and last > first:
            candidates.append(stripped[first : last + 1])
    for candidate in candidates:
        try:
            payload = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        try:
            return model_cls.model_validate(payload)
        except ValidationError:
            continue
    return None


# 截断过长的子 Agent 返回内容，防止撑爆父 Agent 上下文
def truncate_subagent_output(text: str, max_chars: int = 6000) -> str:
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    kept = text[:max_chars].rstrip()
    omitted = len(text) - len(kept)
    return f"{kept}\n\n[Truncated {omitted} chars to protect parent context budget]"
