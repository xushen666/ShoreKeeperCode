from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

import psutil
import pytest

from shorekeeper.cli.commands.core import _graceful_shutdown
from shorekeeper.core.config import ShoreKeeperConfig


@pytest.fixture
def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return port  # socket released; daemon can bind to this port


# 回收本次测试启动的进程树，包括 Windows 虚拟环境启动器创建的子进程。
def stop_owned_process_tree(process: psutil.Process) -> None:
    members = [*reversed(process.children(recursive=True)), process]
    for member in members:
        try:
            member.kill()
        except psutil.NoSuchProcess:
            pass
    _, remaining = psutil.wait_procs(members, timeout=2)
    assert not remaining, f"未回收测试守护进程：{[member.pid for member in remaining]}"


# 启动使用独立用户目录的真实 daemon，让重启测试可复用同一目录
@asynccontextmanager
async def daemon_process(
    home: Path, port: int, *, with_model: bool = False, with_trace: bool = False,
) -> AsyncGenerator[subprocess.Popen[bytes], None]:
    env = os.environ.copy()
    if not with_model:
        env.pop("ANTHROPIC_API_KEY", None)
        env.pop("OPENAI_API_KEY", None)
        env.pop("SK_LLM_API_KEY", None)
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["SK_CONFIG"] = str(home / "config.toml")
    env["SK_HOST"] = "127.0.0.1"
    env["SK_PORT"] = str(port)
    env["SK_LOG_FILE"] = ""
    env["SK_LOG_LEVEL"] = "WARNING"
    env["SK_TRACE_ENABLED"] = "1" if with_trace else "0"
    if with_trace:
        env["SK_TRACE_FILE"] = str(home / "trace.jsonl")
        env["SK_TRACE_INCLUDE_LLM_PAYLOAD"] = "1"

    proc = subprocess.Popen([sys.executable, "-m", "shorekeeper.core"], cwd=home, env=env)

    ready = False
    try:
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            assert proc.poll() is None, f"daemon 退出，状态码 {proc.returncode}"
            try:
                _reader, writer = await asyncio.open_connection("127.0.0.1", port)
            except OSError:
                await asyncio.sleep(0.05)
            else:
                writer.close()
                await writer.wait_closed()
                ready = True
                break
        else:
            pytest.fail("daemon 未在 20 秒内启动")
        yield proc
    finally:
        if proc.poll() is None:
            try:
                if ready:
                    config = ShoreKeeperConfig(host="127.0.0.1", port=port)
                    assert await _graceful_shutdown(config), "测试守护进程未响应退出请求"
                    assert await asyncio.to_thread(proc.wait, timeout=2) == 0
            finally:
                if proc.poll() is None:
                    await asyncio.to_thread(stop_owned_process_tree, psutil.Process(proc.pid))
                    await asyncio.to_thread(proc.wait, timeout=2)


@pytest.fixture
# 为现有 IPC 测试提供使用独立用户目录的 daemon
async def running_daemon(
    tmp_path: Path, free_port: int,
) -> AsyncGenerator[subprocess.Popen[bytes], None]:
    async with daemon_process(tmp_path, free_port) as proc:
        yield proc
