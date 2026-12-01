from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

import pytest

from shorekeeper.cli.commands.core import _graceful_shutdown, _pid_file, ensure_daemon_running
from shorekeeper.core.config import get_config


# 功能：CLI 和安装包应报告同一版本。
# 设计：运行实际命令入口并与安装元数据比较。
def test_cli_version_matches_package() -> None:
    result = subprocess.check_output(
        [sys.executable, "-m", "shorekeeper.cli", "--version"], text=True,
    )
    assert result.strip() == version("shorekeeper")


# 功能：启动等待超时后应复用同一守护进程，并替换已退出的 PID。
# 设计：用本机 TCP MCP 服务暂停真实握手，超时两次，放行后检查进程和端口。
async def test_daemon_start_reuses_pending_process(
    tmp_path: Path, free_port: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready = asyncio.Event()
    release = asyncio.Event()
    closed = asyncio.Event()
    connections = 0

    # 等待测试放行后完成 MCP 握手，并报告连接关闭。
    async def serve_mcp(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal connections
        connections += 1
        ready.set()
        try:
            await release.wait()
            while line := await reader.readline():
                request = json.loads(line)
                if "id" not in request:
                    continue
                result = {
                    "protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
                    "serverInfo": {"name": "startup-test", "version": "1"},
                } if request["method"] == "initialize" else {"tools": []}
                reply = {"jsonrpc": "2.0", "id": request["id"], "result": result}
                writer.write((json.dumps(reply) + "\n").encode())
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            closed.set()

    server = await asyncio.start_server(serve_mcp, "127.0.0.1", 0)
    async with server:
        mcp_port = server.sockets[0].getsockname()[1]
        config_path = tmp_path / "config.toml"
        config_path.write_text(
            '[[mcp.servers]]\nname = "startup-test"\ntransport = "tcp"\n'
            f'host = "127.0.0.1"\nport = {mcp_port}\n',
            encoding="utf-8",
        )
        for key, value in {
            "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "SK_CONFIG": str(config_path),
            "SK_HOST": "127.0.0.1", "SK_PORT": str(free_port), "SK_TRACE_ENABLED": "0",
        }.items():
            monkeypatch.setenv(key, value)
        for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "SK_LLM_API_KEY"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.chdir(tmp_path)
        config = get_config()
        pid_path = _pid_file(config)
        with subprocess.Popen([sys.executable, "-c", "pass"]) as exited:
            assert exited.wait(timeout=5) == 0
            stale_pid = exited.pid
        pid_path.parent.mkdir(parents=True)
        pid_path.write_text(str(stale_pid), encoding="utf-8")
        try:
            with pytest.raises(RuntimeError, match="still be initializing"):
                await ensure_daemon_running(config, timeout_s=0.1)
            pid = pid_path.read_text(encoding="utf-8")
            assert pid != str(stale_pid)
            await asyncio.wait_for(ready.wait(), 10)
            with pytest.raises(RuntimeError, match=f"pid={pid} .*still be initializing"):
                await ensure_daemon_running(config, timeout_s=0.1)
            assert pid_path.read_text(encoding="utf-8") == pid
            assert connections == 1
            release.set()
            assert await ensure_daemon_running(config) is False
        finally:
            release.set()
            if ready.is_set():
                await ensure_daemon_running(config)
                assert await _graceful_shutdown(config)
                await asyncio.wait_for(closed.wait(), 5)
