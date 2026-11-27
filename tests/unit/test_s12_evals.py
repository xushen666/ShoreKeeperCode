from __future__ import annotations

from kama_claude.cli.commands.trace import summarize_run_trace
from kama_claude.core.trace.record import TraceRecord, classify_fault_layer
from tests.evals.runner import run_deterministic_evals


# 功能：验证五层故障分类与运行摘要统计逻辑准确识别首次故障层与指标。
# 设计：构造覆盖 tool/model/api_response 的 TraceRecord 列表，检查汇总字段。
def test_trace_fault_classification_and_summary() -> None:
    assert classify_fault_layer("tool.call_failed", {"tool_name": "db_query", "error_class": "invalid_sql"}) == "tool"
    assert classify_fault_layer("tool.call_failed", {"tool_name": "knowledge_search", "error_message": "索引不可用"}) == "retrieval"
    assert classify_fault_layer("run.finished", {"status": "failed", "reason": "llm_error"}) == "model"
    assert classify_fault_layer("run.finished", {"status": "failed", "reason": "修订已变化"}) == "state"

    records = [
        TraceRecord(
            ts="2026-11-27T00:00:00Z", direction="CORE", layer="event", kind="event",
            run_id="r1", data={"type": "tool.call_started"},
        ),
        TraceRecord(
            ts="2026-11-27T00:00:01Z", direction="CORE", layer="event", kind="event",
            run_id="r1", fault_layer="tool", latency_ms=15, data={"type": "tool.call_failed"},
        ),
        TraceRecord(
            ts="2026-11-27T00:00:02Z", direction="LLM→CORE", layer="llm", kind="api_response",
            run_id="r1", latency_ms=120,
            data={"usage": {"input_tokens": 200, "output_tokens": 50}},
        ),
    ]
    summary = summarize_run_trace(records)
    assert summary["first_fault_layer"] == "tool"
    assert summary["tool_calls"] == 1
    assert summary["tool_failures"] == 1
    assert summary["total_latency_ms"] == 135
    assert summary["input_tokens"] == 200
    assert summary["output_tokens"] == 50


# 功能：验证固定评测集至少包含 24 个确定性用例且全部通过。
# 设计：运行真实评测 runner，检查总数、通过率及各组无失败。
async def test_fixed_deterministic_eval_suite_passes() -> None:
    report = await run_deterministic_evals()
    assert report["total"] >= 24
    assert report["failed"] == 0, report["cases"]
    assert report["pass_rate"] == 1.0
