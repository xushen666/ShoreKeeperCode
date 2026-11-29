from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

from shorekeeper.core.config import ShoreKeeperConfig
from shorekeeper.core.trace.record import TraceRecord

_COLORS = {
    "CLIENT→CORE": "\033[36m",
    "CORE→CLIENT": "\033[33m",
    "CORE":             "\033[32m",
    "CORE→LLM":   "\033[35m",
    "LLM→CORE":   "\033[34m",
}
_RESET = "\033[0m"
_BOLD = "\033[1m"


# sk trace 子命令：从 daemon.jsonl 读取并展示 trace 记录或输出结构化汇总
def cmd_trace(
    run_id: str | None,
    config: ShoreKeeperConfig,
    *,
    layer: str | None = None,
    direction: str | None = None,
    raw: bool = False,
    follow: bool = False,
    summary: bool = False,
) -> None:
    trace_path = Path(config.trace.file).expanduser()
    if not trace_path.exists():
        print(f"trace file not found: {trace_path}", file=sys.stderr)
        sys.exit(1)

    if summary:
        records: list[TraceRecord] = []
        with open(trace_path, encoding="utf-8") as f:
            for line in f:
                raw_line = line.strip()
                if not raw_line:
                    continue
                try:
                    rec = TraceRecord.model_validate(json.loads(raw_line))
                except Exception:
                    continue
                if run_id is not None and rec.run_id != run_id:
                    continue
                if layer is not None and rec.layer != layer:
                    continue
                if direction is not None and rec.direction != direction:
                    continue
                records.append(rec)
        print(json.dumps(summarize_run_trace(records), ensure_ascii=False, indent=2))
        return

    with open(trace_path, encoding="utf-8") as f:
        for line in f:
            _process_line(
                line.strip(),
                run_id=run_id,
                layer=layer,
                direction=direction,
                raw=raw,
            )

    if follow:
        try:
            with open(trace_path, encoding="utf-8") as f:
                f.seek(0, 2)
                while True:
                    line = f.readline()
                    if line:
                        _process_line(
                            line.strip(),
                            run_id=run_id,
                            layer=layer,
                            direction=direction,
                            raw=raw,
                        )
                    else:
                        time.sleep(0.05)
        except KeyboardInterrupt:
            return


# 解析单行并根据过滤条件决定是否输出
def _process_line(
    line: str,
    *,
    run_id: str | None,
    layer: str | None,
    direction: str | None,
    raw: bool,
) -> None:
    if not line:
        return
    try:
        record = TraceRecord.model_validate(json.loads(line))
    except Exception:
        return

    if run_id is not None and record.run_id != run_id:
        return
    if layer is not None and record.layer != layer:
        return
    if direction is not None and record.direction != direction:
        return

    if raw:
        print(line)
    else:
        _print_record(record)


# 将单条 TraceRecord 格式化为彩色单行输出
def _print_record(record: TraceRecord) -> None:
    color = _COLORS.get(record.direction, "")
    ts = record.ts[11:23] if len(record.ts) >= 23 else record.ts

    direction_str = f"{color}{_BOLD}{record.direction:<14}{_RESET}"
    kind_str = f"{record.kind:<13}"

    parts: list[str] = []
    if record.run_id:
        parts.append(f"run={record.run_id[:8]}")
    if record.step is not None:
        parts.append(f"step={record.step}")
    if record.fault_layer is not None:
        parts.append(f"fault={record.fault_layer}")
    parts.append(_summarize(record))

    print(f"{ts}  {direction_str}  {kind_str}  {'  '.join(parts)}")


# 汇总运行日志的首次故障层级、工具调用次数、耗时、token（含缓存与子代理）与多轮累计成本
def summarize_run_trace(records: list[TraceRecord]) -> dict[str, Any]:
    first_fault: str | None = None
    tool_calls = 0
    tool_failures = 0
    total_latency_ms = 0
    api_in_tokens = 0
    api_out_tokens = 0
    event_in_tokens = 0
    event_out_tokens = 0
    usage_cost_usd = 0.0
    finished_costs: dict[str, float] = {}
    for idx, rec in enumerate(records):
        if first_fault is None and rec.fault_layer is not None:
            first_fault = rec.fault_layer
        if rec.latency_ms is not None:
            total_latency_ms += rec.latency_ms
        if rec.kind == "event":
            etype = rec.data.get("type")
            if etype == "tool.call_started":
                tool_calls += 1
            elif etype == "tool.call_failed":
                tool_failures += 1
            elif etype == "llm.usage":
                usage_cost_usd += float(rec.data.get("cost_usd", 0.0) or 0.0)
                event_in_tokens += (
                    int(rec.data.get("input_tokens", 0) or 0)
                    + int(rec.data.get("cache_read_input_tokens", 0) or 0)
                    + int(rec.data.get("cache_creation_input_tokens", 0) or 0)
                )
                event_out_tokens += int(rec.data.get("output_tokens", 0) or 0)
            elif etype == "run.finished":
                rid = str(rec.run_id or f"_run_{idx}")
                finished_costs[rid] = float(rec.data.get("cost_usd", 0.0) or 0.0)
        elif rec.kind == "api_response":
            usage = rec.data.get("usage", {})
            if isinstance(usage, dict):
                api_in_tokens += (
                    int(usage.get("input_tokens", 0) or 0)
                    + int(usage.get("cache_read_input_tokens", 0) or 0)
                    + int(usage.get("cache_creation_input_tokens", 0) or 0)
                )
                api_out_tokens += int(usage.get("output_tokens", 0) or 0)
    input_tokens = api_in_tokens or event_in_tokens
    output_tokens = api_out_tokens or event_out_tokens
    total_cost_usd = round(sum(finished_costs.values()) or usage_cost_usd, 8)
    return {
        "first_fault_layer": first_fault,
        "tool_calls": tool_calls,
        "tool_failures": tool_failures,
        "total_latency_ms": total_latency_ms,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost_usd": total_cost_usd,
    }


# 从 data 字段提取关键摘要（不输出大型 payload）
def _summarize(record: TraceRecord) -> str:
    data = record.data
    kind = record.kind

    if kind == "command":
        params = data.get("params", {})
        goal = str(params.get("goal", ""))
        suffix = f'  goal="{goal[:50]}"' if goal else ""
        return f"method={data.get('method')}{suffix}"

    if kind == "response":
        result = data.get("result", {})
        if isinstance(result, dict) and "run_id" in result:
            return f"run_id={result['run_id'][:8]}"
        return str(result)[:60]

    if kind == "error":
        err = data.get("error", {})
        return f"code={err.get('code')}  {err.get('message', '')}"

    if kind == "push":
        return f"event={data.get('event_type')}  sub={data.get('sub_id')}"

    if kind == "event":
        return f"type={data.get('type')}"

    if kind == "api_call":
        msgs = data.get("messages")
        count = len(msgs) if isinstance(msgs, list) else data.get("message_count", "?")
        tools = data.get("tool_schemas")
        tc = len(tools) if isinstance(tools, list) else data.get("tool_count", "?")
        return f"msgs={count}  tools={tc}"

    if kind == "api_response":
        usage = data.get("usage", {})
        return (
            f"stop={data.get('stop_reason')}  "
            f"latency={data.get('latency_ms')}ms  "
            f"out_tokens={usage.get('output_tokens', '?')}"
        )

    return str(data)[:60]
