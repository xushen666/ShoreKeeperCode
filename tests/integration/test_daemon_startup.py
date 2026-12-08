from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

import psutil
import pytest

from shorekeeper.cli.commands.core import (
    _graceful_shutdown,
    _pid_file,
    _ping_check,
    _recorded_process,
    cmd_core_stop,
    ensure_daemon_running,
)
from shorekeeper.core.config import ShoreKeeperConfig, get_config
from tests.conftest import daemon_process, stop_owned_process_tree


# 功能：CLI 和安装包应报告同一版本。
# 设计：运行实际命令入口并与安装元数据比较。
def test_cli_version_matches_package() -> None:
    result = subprocess.check_output(
        [sys.executable, "-m", "shorekeeper.cli", "--version"], text=True,
    )
    assert result.strip() == version("shorekeeper")


# 功能：导入 Core 时不初始化尚未使用的模型 SDK。
# 设计：在新 Python 进程导入实际入口，检查加载的模块，避免用耗时阈值判定回归。
def test_daemon_import_does_not_load_model_sdks() -> None:
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from shorekeeper.core.app import run; "
            "assert not {'anthropic', 'openai'}.intersection(sys.modules), "
            "{'anthropic', 'openai'}.intersection(sys.modules)",
        ],
        check=True,
    )


# 功能：真实守护进程离开测试上下文时释放进程和端口。
# 设计：记录启动器的子进程，退出后核对进程状态并检查原地址可以重用。
async def test_daemon_fixture_releases_process_tree_and_port(
    tmp_path: Path, free_port: int,
) -> None:
    descendants: list[psutil.Process] = []
    config = ShoreKeeperConfig(host="127.0.0.1", port=free_port)
    try:
        async with daemon_process(tmp_path, free_port) as proc:
            descendants = psutil.Process(proc.pid).children(recursive=True)
            await _ping_check(config)
        assert [child.pid for child in descendants if child.is_running()] == []
        assert proc.poll() == 0
        with pytest.raises(ConnectionRefusedError):
            await _ping_check(config)
    finally:
        for child in descendants:
            if child.is_running():
                child.kill()
        await asyncio.to_thread(psutil.wait_procs, descendants, timeout=5)


@pytest.mark.parametrize("stale_record", ["exited", "legacy_reused", "identity_reused"])
# 功能：替换已退出或被复用的 PID，启动超时后仍复用正确的守护进程。
# 设计：用真实进程验证过期记录，并通过本机 TCP MCP 服务延迟握手，检查两次超时只拉起一个实例。
async def test_daemon_start_reuses_pending_process(
    tmp_path: Path, free_port: int, monkeypatch: pytest.MonkeyPatch, stale_record: str,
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
        stale_pid = os.getpid()
        if stale_record == "exited":
            with subprocess.Popen([sys.executable, "-c", "pass"]) as exited:
                assert exited.wait(timeout=5) == 0
                stale_pid = exited.pid
        previous_record = (
            {"pid": stale_pid, "create_time": 1.0}
            if stale_record == "identity_reused" else stale_pid
        )
        pid_path.parent.mkdir(parents=True)
        pid_path.write_text(json.dumps(previous_record), encoding="utf-8")
        owned_daemon = None
        try:
            with pytest.raises(RuntimeError, match="still be initializing"):
                await ensure_daemon_running(config, timeout_s=0.1)
            owned_daemon = _recorded_process(config)
            assert owned_daemon is not None and owned_daemon.pid != stale_pid
            record_text = pid_path.read_text(encoding="utf-8")
            record = json.loads(record_text)
            pid = record["pid"]
            assert pid != stale_pid
            assert record["create_time"] > 1.0
            await asyncio.wait_for(ready.wait(), 10)
            with pytest.raises(RuntimeError, match=f"pid={pid} .*still be initializing"):
                await ensure_daemon_running(config, timeout_s=0.1)
            assert pid_path.read_text(encoding="utf-8") == record_text
            assert connections == 1
            if stale_record == "legacy_reused":
                pid_path.write_text(str(pid), encoding="utf-8")
                with pytest.raises(RuntimeError, match="Legacy sk-core"):
                    await ensure_daemon_running(config, timeout_s=0.1)
                assert pid_path.read_text(encoding="utf-8") == str(pid)
                pid_path.write_text(record_text, encoding="utf-8")
            release.set()
            assert await ensure_daemon_running(config) is False
        finally:
            release.set()
            if owned_daemon is not None and owned_daemon.is_running():
                try:
                    if ready.is_set():
                        await ensure_daemon_running(config)
                        assert await _graceful_shutdown(config)
                        await asyncio.wait_for(closed.wait(), 5)
                        await asyncio.to_thread(owned_daemon.wait, timeout=2)
                        assert not owned_daemon.is_running()
                finally:
                    if owned_daemon.is_running():
                        await asyncio.to_thread(stop_owned_process_tree, owned_daemon)


@pytest.mark.parametrize("legacy", [True, False])
# 功能：停止命令不能终止使用旧 PID 的无关进程。
# 设计：用旧格式和创建时间不符的记录登记真实无关子进程，检查停机后的子进程和记录。
def test_daemon_stop_does_not_terminate_reused_pid(
    tmp_path: Path, free_port: int, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], legacy: bool,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("SK_HOST", "127.0.0.1")
    monkeypatch.setenv("SK_PORT", str(free_port))
    monkeypatch.chdir(tmp_path)
    config = get_config()
    pid_path = _pid_file(config)
    pid_path.parent.mkdir(parents=True)
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"]) as other:
        try:
            record = other.pid if legacy else {"pid": other.pid, "create_time": 1.0}
            pid_path.write_text(json.dumps(record), encoding="utf-8")
            cmd_core_stop(config)
            assert capsys.readouterr().out.strip() == "not running"
            with pytest.raises(subprocess.TimeoutExpired):
                other.wait(timeout=0.2)
            assert not pid_path.exists()
        finally:
            if other.poll() is None:
                other.terminate()
