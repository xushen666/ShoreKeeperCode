from __future__ import annotations

import asyncio
import json
import sys
import time
from typing import Any

from shorekeeper.cli.commands.core import ensure_daemon_running
from shorekeeper.core.config import ShoreKeeperConfig
from shorekeeper.core.transport.socket_client import IpcError, SocketClient

_DECISION_MAP: dict[str, str] = {
    "y": "allow_once",
    "a": "always_allow",
    "n": "deny_once",
    "d": "always_deny",
}


class StdoutPrinter:
    # 接收 dict 格式的事件并将运行进度格式化打印到终端
    def __init__(self) -> None:
        self._inline = False  # True while LLM tokens are mid-line
        self._run_start: float = 0.0

    # 若当前行有未换行的 token，补一个换行符
    def _ensure_newline(self) -> None:
        if self._inline:
            print()
            self._inline = False

    # 根据事件 type 字段分发并格式化打印到 stdout/stderr
    async def handle(self, event: dict[str, Any]) -> None:
        t = event.get("type", "")

        if t == "run.started":
            self._run_start = time.monotonic()
            print(f"[run] {event.get('run_id', '')}")

        elif t == "step.started":
            self._ensure_newline()
            print(f"[step {event.get('step')}] planning...")

        elif t == "llm.token":
            print(event.get("token", ""), end="", flush=True)
            self._inline = True

        elif t == "tool.call_started":
            self._ensure_newline()
            params_str = json.dumps(event.get("params", {}), ensure_ascii=False)
            print(f"[tool] {event.get('tool_name', '')} {params_str}")

        elif t == "tool.call_finished":
            print(f"[tool] {event.get('tool_name', '')} ✓  {event.get('elapsed_ms')}ms")

        elif t == "tool.call_failed":
            print(
                f"[tool] {event.get('tool_name', '')} ✗  {event.get('error_message', '')}",
                file=sys.stderr,
            )

        elif t == "step.finished":
            self._ensure_newline()
            print(f"[step {event.get('step')}] done")

        elif t == "run.finished":
            self._ensure_newline()
            elapsed = time.monotonic() - self._run_start
            in_tok = int(event.get("input_tokens") or 0)
            out_tok = int(event.get("output_tokens") or 0)
            cost_usd = float(event.get("cost_usd") or 0.0)
            status = str(event.get("status") or "")
            reason = event.get("reason")
            reason_suffix = f"  reason={reason}" if reason else ""
            cost = f"estimated=${cost_usd:.4f}" if event.get("cost_known", True) else "cost=未知"
            if reason == "llm_error":
                print(event.get("diagnostic") or "模型调用失败。", file=sys.stderr)
                print(f"sk trace {event.get('run_id')} --summary", file=sys.stderr)
            print(
                f"[run] {status}  {event.get('steps')} steps  {elapsed:.1f}s  "
                f"in={in_tok} out={out_tok} {cost}{reason_suffix}"
            )


# 交互审批模式下在控制台提示人工确认高危或敏感工具调用
async def _prompt_permission_cli(
    client: SocketClient,
    event: dict[str, Any],
    prompt_lock: asyncio.Lock,
) -> None:
    tool_name = str(event.get("tool_name") or "")
    preview = str(event.get("param_preview") or "")
    tool_use_id = str(event.get("tool_use_id") or "")
    async with prompt_lock:
        print(f"\n[permission] {tool_name}  {preview}", file=sys.stderr)
        print(
            "  y=allow once  a=always allow  n=deny once  d=always deny",
            file=sys.stderr,
        )
        while True:
            try:
                raw = await asyncio.to_thread(input, "decision [y/a/n/d]: ")
            except (EOFError, KeyboardInterrupt):
                decision = "deny_once"
                break
            decision = _DECISION_MAP.get(raw.strip().lower(), "")
            if decision:
                break
            print("  invalid choice; enter y, a, n, or d", file=sys.stderr)
        await client.send_command(
            "permission.respond",
            {"tool_use_id": tool_use_id, "decision": decision},
        )


# 异步核心：确保守护进程存活，订阅事件并下发无头/交互审批任务，直到对应 run 结束
async def _run_async(
    goal: str,
    config: ShoreKeeperConfig,
    *,
    approval_mode: str = "deny",
) -> int:
    try:
        await ensure_daemon_running(config)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    client = SocketClient(config.host, config.port)
    try:
        await client.connect()
    except (ConnectionRefusedError, OSError):
        print(f"error: core not running ({config.host}:{config.port})", file=sys.stderr)
        return 1

    rpc_mode = {"deny": "deny", "interactive": "default", "read-only": "read_only"}[
        approval_mode
    ]
    printer = StdoutPrinter()
    finished = asyncio.Event()
    exit_code = 0
    target_run_id: str | None = None
    active_run_ids: set[str] = set()
    early_events: list[dict[str, Any]] = []
    prompt_lock = asyncio.Lock()
    prompt_tasks: set[asyncio.Task[None]] = set()

    # 处理守护进程推送的运行事件并在 interactive 模式下发起人工确认任务（含子 Agent 事件）
    async def on_event(event: dict[str, Any]) -> None:
        nonlocal exit_code
        if target_run_id is None:
            early_events.append(event)
            return
        ev_run_id = str(event.get("run_id") or "")
        if event.get("type") == "subagent.started":
            parent_id = str(event.get("parent_run_id") or "")
            if parent_id in active_run_ids and ev_run_id:
                active_run_ids.add(ev_run_id)
        if not ev_run_id or ev_run_id not in active_run_ids:
            return
        if event.get("type") == "permission.requested":
            printer._ensure_newline()
            if approval_mode == "interactive":
                task = asyncio.create_task(_prompt_permission_cli(client, event, prompt_lock))
                prompt_tasks.add(task)
                task.add_done_callback(prompt_tasks.discard)
            return
        await printer.handle(event)
        if event.get("type") == "run.finished" and ev_run_id == target_run_id:
            if event.get("status") != "success":
                exit_code = 1
            finished.set()

    client.on_event(on_event)
    loop_task = asyncio.create_task(client.run_event_loop())

    try:
        await client.send_command(
            "event.subscribe",
            {
                "topics": [
                    "run.*", "step.*", "tool.*", "llm.token", "llm.usage",
                    "permission.*", "subagent.*",
                ],
                "scope": "global",
            },
        )
        res = await client.send_command(
            "agent.run",
            {"goal": goal, "approval_mode": rpc_mode},
        )
        target_run_id = str(res.get("run_id") or "") or None
        if target_run_id is not None:
            active_run_ids.add(target_run_id)
            for queued in early_events:
                await on_event(queued)
        early_events.clear()
    except (IpcError, ConnectionError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        loop_task.cancel()
        await client.close()
        return 1

    wait_finished = asyncio.create_task(finished.wait())
    done, _ = await asyncio.wait(
        {wait_finished, loop_task},
        return_when=asyncio.FIRST_COMPLETED,
    )
    if not wait_finished.done():
        wait_finished.cancel()
        try:
            await wait_finished
        except asyncio.CancelledError:
            pass
    if loop_task in done and not finished.is_set():
        print("error: lost connection to sk-core daemon", file=sys.stderr)
        exit_code = 1

    for task in list(prompt_tasks):
        task.cancel()
    if prompt_tasks:
        await asyncio.gather(*prompt_tasks, return_exceptions=True)

    loop_task.cancel()
    try:
        await loop_task
    except asyncio.CancelledError:
        pass

    await client.close()
    return exit_code


# 执行 sk run 命令，支持 --approval-mode {deny,interactive,read-only}
def cmd_run(goal: str, config: ShoreKeeperConfig, *, approval_mode: str = "deny") -> None:
    try:
        exit_code = asyncio.run(_run_async(goal, config, approval_mode=approval_mode))
    except KeyboardInterrupt:
        sys.exit(130)
    sys.exit(exit_code)
