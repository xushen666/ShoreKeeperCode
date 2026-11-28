from __future__ import annotations

import json
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from tests.evals.cases import EvalCaseOutcome, build_fixed_cases


# 运行固定评测集并统计成功率、失败层分布、工具调用数、Token 成本估算与耗时。
async def run_deterministic_evals() -> dict[str, Any]:
    cases = build_fixed_cases()
    results: list[dict[str, Any]] = []
    passed = 0
    total_tool_calls = 0
    total_input_tokens = 0
    total_output_tokens = 0
    total_latency_ms = 0
    fault_breakdown: dict[str, int] = {}

    for case in cases:
        t0 = time.monotonic()
        with TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            try:
                outcome: EvalCaseOutcome = await case.run(Path(tmp))
            except Exception as exc:
                outcome = EvalCaseOutcome(
                    case_id=case.case_id,
                    group=case.group,
                    passed=False,
                    detail=f"{type(exc).__name__}: {exc}",
                    fault_layer="state",
                )
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        total_latency_ms += elapsed_ms
        total_tool_calls += outcome.tool_calls
        total_input_tokens += outcome.input_tokens
        total_output_tokens += outcome.output_tokens
        if outcome.passed:
            passed += 1
        else:
            layer = outcome.fault_layer or "unknown"
            fault_breakdown[layer] = fault_breakdown.get(layer, 0) + 1
        results.append({
            "case_id": outcome.case_id,
            "group": outcome.group,
            "description": case.description,
            "passed": outcome.passed,
            "detail": outcome.detail,
            "tool_calls": outcome.tool_calls,
            "latency_ms": elapsed_ms,
            "fault_layer": outcome.fault_layer,
        })

    total = len(cases)
    estimated_cost_usd = round(
        (total_input_tokens * 3.0 + total_output_tokens * 15.0) / 1_000_000, 6
    )
    return {
        "mode": "deterministic",
        "total": total,
        "passed": passed,
        "failed": total - passed,
        "pass_rate": round(passed / total, 4) if total else 0.0,
        "fault_breakdown": fault_breakdown,
        "total_tool_calls": total_tool_calls,
        "total_input_tokens": total_input_tokens,
        "total_output_tokens": total_output_tokens,
        "estimated_cost_usd": estimated_cost_usd,
        "total_latency_ms": total_latency_ms,
        "cases": results,
    }


# 对比当前评测报告与历史基线，返回是否出现通过率退化及差异摘要。
def compare_baseline(report: dict[str, Any], baseline_path: Path) -> tuple[bool, str]:
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    prev_rate = float(baseline.get("pass_rate", 0.0))
    curr_rate = float(report.get("pass_rate", 0.0))
    regressed = curr_rate < prev_rate
    msg = (
        f"基线对比: pass_rate {prev_rate:.2%} -> {curr_rate:.2%} "
        f"({'退化' if regressed else '保持或提升'})"
    )
    return (not regressed), msg
