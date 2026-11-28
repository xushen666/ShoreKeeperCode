from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel

FaultLayer = Literal["prompt", "retrieval", "tool", "model", "state"]


# 根据事件类型与错误字段将运行失败归类到五层故障定位之一。
def classify_fault_layer(event_type: str, data: dict[str, Any]) -> FaultLayer | None:
    error_class = str(data.get("error_class", "")).casefold()
    reason = str(data.get("reason", "")).casefold()
    msg = str(data.get("error_message", "")).casefold()
    tool_name = str(data.get("tool_name", "")).casefold()

    if event_type == "tool.call_failed":
        if tool_name in ("knowledge_search", "memory_search", "episode_search") and (
            "index" in msg or "索引" in msg or "api" in msg
        ):
            return "retrieval"
        return "tool"
    if event_type == "permission.denied":
        return "tool"
    if event_type == "run.finished" and data.get("status") == "failed":
        if "prompt" in reason or "注入" in reason:
            return "prompt"
        if "索引" in reason or "retrieval" in reason:
            return "retrieval"
        if (
            "budget" in reason
            or "cost" in reason
            or "token" in reason
            or "state" in reason
            or "修订" in reason
            or "会话" in reason
        ):
            return "state"
        if "timeout" in reason or "引用" in reason or "llm" in reason or "max_steps" in reason:
            return "model"
        return "state"
    if error_class in (
        "schema_error", "permission_denied", "not_found", "invalid_sql",
        "loop_detected", "circuit_open", "timeout", "runtime_error",
    ):
        return "tool"
    return None


class TraceRecord(BaseModel):
    ts: str
    direction: Literal[
        "CLIENT→CORE",
        "CORE→CLIENT",
        "CORE",
        "CORE→LLM",
        "LLM→CORE",
    ]
    layer: Literal["ipc", "event", "llm"]
    kind: str  # command / response / error / push / event / api_call / api_response
    run_id: str | None = None
    step: int | None = None
    client_id: str | None = None
    fault_layer: FaultLayer | None = None
    latency_ms: int | None = None
    error_class: str | None = None
    data: dict[str, Any]
