from __future__ import annotations

import argparse
import asyncio
import logging
import logging.handlers
import os
from collections.abc import Sequence
from pathlib import Path

from shorekeeper.cli.commands.core import ensure_daemon_running
from shorekeeper.core.config import get_config
from shorekeeper.tui.app import ShoreKeeperTuiApp

_DEFAULT_TUI_LOG = "~/.shorekeeper/logs/tui.log"


# TUI 文件日志初始化：不写 stderr（避免干扰 Textual 渲染），只写滚动文件
def _setup_logging(level: str) -> None:
    log_path = Path(os.environ.get("SK_TUI_LOG_FILE", _DEFAULT_TUI_LOG)).expanduser()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        log_path, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    handler.setFormatter(
        logging.Formatter(
            'level=%(levelname)s ts=%(asctime)s source=%(name)s msg="%(message)s"',
            datefmt="%Y-%m-%dT%H:%M:%S",
        )
    )
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.DEBUG))
    root.handlers.clear()
    root.addHandler(handler)


# 解析回放和角色显示参数，自动拉起后台核心进程后启动终端工作台
def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="sk-tui", description="ShoreKeeper TUI")
    parser.add_argument(
        "--replay",
        metavar="RUN_ID",
        help="Replay events from a past run on connect",
    )
    parser.add_argument(
        "--static-art", action="store_true", help="使用静态字符显示 ShoreKeeper 角色",
    )
    parser.add_argument(
        "--no-auto-start", action="store_true", help="Do not auto-start sk-core daemon",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    config = get_config()
    _setup_logging(config.logging.level)
    if not args.no_auto_start:
        try:
            asyncio.run(ensure_daemon_running(config, quiet=True))
        except Exception as exc:
            logging.getLogger(__name__).warning("auto-start sk-core failed: %s", exc)
    app = ShoreKeeperTuiApp(
        config.host, config.port, replay_run_id=args.replay, static_art=args.static_art,
        startup_root=Path.cwd() if not args.replay else None,
    )
    app.run()


if __name__ == "__main__":
    main()
