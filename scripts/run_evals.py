from __future__ import annotations

import argparse
import asyncio
import json
import sys
from io import TextIOWrapper
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.evals.runner import compare_baseline, run_deterministic_evals  # noqa: E402


# 执行固定评测集并打印量化指标与失败定位摘要。
def main() -> int:
    parser = argparse.ArgumentParser(description="Run ShoreKeeperCode fixed evaluation suite")
    parser.add_argument(
        "--mode", choices=("deterministic",), default="deterministic",
        help="Evaluation execution mode",
    )
    parser.add_argument("--output", type=Path, default=None, help="Write JSON report to path")
    parser.add_argument("--baseline", type=Path, default=None, help="Compare against baseline JSON")
    args = parser.parse_args()

    report = asyncio.run(run_deterministic_evals())
    print(
        f"Eval Summary ({report['mode']}): {report['passed']}/{report['total']} passed "
        f"(pass_rate={report['pass_rate']:.2%}, tool_calls={report['total_tool_calls']}, "
        f"latency_ms={report['total_latency_ms']}, cost_usd={report['estimated_cost_usd']})"
    )
    if report["fault_breakdown"]:
        print(f"Fault Breakdown: {report['fault_breakdown']}")
    for item in report["cases"]:
        mark = "PASS" if item["passed"] else "FAIL"
        print(f"  [{mark}] {item['case_id']} ({item['group']}) {item['latency_ms']}ms - {item['detail']}")

    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )

    exit_code = 0 if report["failed"] == 0 else 1
    if args.baseline is not None and args.baseline.is_file():
        ok, msg = compare_baseline(report, args.baseline)
        print(msg)
        if not ok:
            exit_code = 1
    return exit_code


if __name__ == "__main__":
    if isinstance(sys.stdout, TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
