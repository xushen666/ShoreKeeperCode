from __future__ import annotations

import argparse
import sys

from shorekeeper.cli.commands.chat import cmd_chat
from shorekeeper.cli.commands.core import cmd_core_start, cmd_core_status, cmd_core_stop
from shorekeeper.cli.commands.init import cmd_init
from shorekeeper.cli.commands.ping import cmd_ping
from shorekeeper.cli.commands.run import cmd_run
from shorekeeper.cli.commands.trace import cmd_trace
from shorekeeper.cli.commands.version import cmd_version
from shorekeeper.core.config import get_config
from shorekeeper.core.logging_setup import setup_logging


# CLI 主入口：无子命令时启动全屏 TUI，有子命令时分发到初始化、运行、调试或守护进程控制
def main() -> None:
    parser = argparse.ArgumentParser(
        prog="sk",
        description="ShoreKeeperCode — Personal Coding & Knowledge Agent CLI",
    )
    parser.add_argument("--version", action="store_true", help="Print version and exit")
    subparsers = parser.add_subparsers(dest="command")

    init_parser = subparsers.add_parser(
        "init", help="Interactive setup wizard for config and API keys",
    )
    init_parser.add_argument(
        "--local", action="store_true", help="Write config under ./.shorekeeper instead of ~/",
    )
    init_parser.add_argument(
        "--provider", choices=["anthropic", "openai_compatible"], help="LLM protocol provider",
    )
    init_parser.add_argument("--model", help="Default LLM model name")
    init_parser.add_argument("--base-url", help="Custom OpenAI/Anthropic compatible base URL")
    init_parser.add_argument("--api-key", help="API key to save into .env")
    init_parser.add_argument("--max-cost-usd", type=float, help="Per-run hard USD budget cap")
    init_parser.add_argument(
        "--non-interactive", action="store_true", help="Skip interactive prompts",
    )

    tui_parser = subparsers.add_parser("tui", help="Launch the interactive Textual TUI workbench")
    tui_parser.add_argument("--replay", metavar="RUN_ID", help="Replay events from a past run")
    tui_parser.add_argument("--static-art", action="store_true", help="Use static sprite frames")
    tui_parser.add_argument(
        "--no-auto-start", action="store_true", help="Do not auto-start sk-core daemon",
    )

    subparsers.add_parser("ping", help="Ping the core daemon")
    subparsers.add_parser("stop", help="Stop the running core daemon (alias for `core stop`)")
    subparsers.add_parser("chat", help="Start a multi-turn CLI chat session")

    run_parser = subparsers.add_parser("run", help="Run a one-shot headless agent task")
    run_parser.add_argument("goal_pos", nargs="?", help="Goal for the agent to accomplish")
    run_parser.add_argument("-g", "--goal", dest="goal_flag", help="Goal string (flag form)")
    run_parser.add_argument(
        "--approval-mode",
        choices=["deny", "interactive", "read-only"],
        default="deny",
        help="Tool approval behavior in sk run (default: deny)",
    )

    core_parser = subparsers.add_parser("core", help="Manage the core daemon")
    core_sub = core_parser.add_subparsers(dest="core_command")
    core_sub.add_parser("start", help="Start the daemon in the background")
    core_sub.add_parser("stop", help="Stop the running daemon")
    core_sub.add_parser("status", help="Show daemon status")

    trace_parser = subparsers.add_parser("trace", help="View or summarize system trace log")
    trace_parser.add_argument("run_id", nargs="?", default=None, help="Filter by run ID")
    trace_parser.add_argument("--layer", choices=["ipc", "event", "llm"], help="Filter by layer")
    trace_parser.add_argument("--direction", help="Filter by direction (e.g. CORE→LLM)")
    trace_parser.add_argument("--raw", action="store_true", help="Output raw NDJSON")
    trace_parser.add_argument("--follow", "-f", action="store_true", help="Follow new records")
    trace_parser.add_argument(
        "--summary", action="store_true", help="Print fault-layer, token, and cost summary JSON",
    )

    args = parser.parse_args()

    if args.version:
        cmd_version()
        return

    if args.command is None:
        from shorekeeper.tui.__main__ import main as tui_main
        tui_main([])
        return

    if args.command == "tui":
        from shorekeeper.tui.__main__ import main as tui_main
        tui_argv: list[str] = []
        if args.replay:
            tui_argv.extend(["--replay", args.replay])
        if args.static_art:
            tui_argv.append("--static-art")
        if args.no_auto_start:
            tui_argv.append("--no-auto-start")
        tui_main(tui_argv)
        return

    if args.command == "init":
        cmd_init(
            local=args.local,
            provider=args.provider,
            model=args.model,
            base_url=args.base_url,
            api_key=args.api_key,
            max_cost_usd=args.max_cost_usd,
            non_interactive=args.non_interactive,
        )
        return

    config = get_config()
    setup_logging(config)

    if args.command == "ping":
        cmd_ping(config)
    elif args.command == "stop":
        cmd_core_stop(config)
    elif args.command == "chat":
        cmd_chat(config)
    elif args.command == "run":
        goal = args.goal_flag if args.goal_flag is not None else args.goal_pos
        if not goal:
            run_parser.error("goal is required (pass positional GOAL or --goal)")
        cmd_run(goal, config, approval_mode=args.approval_mode)
    elif args.command == "core":
        if args.core_command == "start":
            cmd_core_start(config)
        elif args.core_command == "stop":
            cmd_core_stop(config)
        elif args.core_command == "status":
            cmd_core_status(config)
        else:
            core_parser.print_help()
            sys.exit(1)
    elif args.command == "trace":
        cmd_trace(
            args.run_id,
            config,
            layer=args.layer,
            direction=args.direction,
            raw=args.raw,
            follow=args.follow,
            summary=args.summary,
        )
    else:
        parser.print_help()
        sys.exit(1)
