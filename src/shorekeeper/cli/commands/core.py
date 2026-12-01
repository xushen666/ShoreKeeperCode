from __future__ import annotations

import asyncio
import ctypes
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from filelock import FileLock

from shorekeeper.core.config import ShoreKeeperConfig


# 按监听地址返回 PID 文件路径，并保留默认端口的旧路径
def _pid_file(config: ShoreKeeperConfig) -> Path:
    default = ShoreKeeperConfig()
    name = "sk-core.pid"
    if (config.host, config.port) != (default.host, default.port):
        suffix = hashlib.sha256(f"{config.host}:{config.port}".encode()).hexdigest()
        name = f"sk-core-{suffix}.pid"
    return Path.home() / ".shorekeeper" / name


# 尝试连接 daemon 端口以检测监听状态
async def _ping_check(config: ShoreKeeperConfig) -> None:
    _r, w = await asyncio.open_connection(config.host, config.port)
    w.close()
    await w.wait_closed()


# 跨平台检测指定 PID 的进程是否仍存活
def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)) == 0:
                return False
            return exit_code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


# 读取 PID 文件并确认进程存活，进程已消失则删除过期 PID 文件
def _running_pid(config: ShoreKeeperConfig) -> int | None:
    pid_path = _pid_file(config)
    if not pid_path.exists():
        return None
    try:
        pid = int(pid_path.read_text(encoding="utf-8").strip())
        if _is_pid_alive(pid):
            return pid
    except ValueError:
        pass
    pid_path.unlink(missing_ok=True)
    return None


# 以跨平台分离进程方式在后台启动 sk-core，把启动期输出写入 daemon-boot.log 并记录 PID 文件
def _spawn_daemon_process(config: ShoreKeeperConfig) -> subprocess.Popen[bytes]:
    log_path = Path.home() / ".shorekeeper" / "logs" / "daemon-boot.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("ab") as log_file:
        if sys.platform == "win32":
            proc = subprocess.Popen(
                [sys.executable, "-m", "shorekeeper.core"],
                stdout=log_file,
                stderr=log_file,
                creationflags=(
                    subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
                ),
            )
        else:
            proc = subprocess.Popen(
                [sys.executable, "-m", "shorekeeper.core"],
                stdout=log_file,
                stderr=log_file,
                start_new_session=True,
            )
    pid_path = _pid_file(config)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text(str(proc.pid), encoding="utf-8")
    return proc


# 确保 sk-core 正在运行；若尚未启动则在后台拉起并等待端口就绪，返回是否为本次新启动
async def ensure_daemon_running(
    config: ShoreKeeperConfig,
    *,
    timeout_s: float = 10.0,
    quiet: bool = False,
) -> bool:
    try:
        await _ping_check(config)
        return False
    except (ConnectionRefusedError, OSError):
        pass

    pid_path = _pid_file(config)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(pid_path.with_suffix(".lock")), timeout=timeout_s):
        pid = _running_pid(config)
        proc = None
        if pid is None:
            if not quiet:
                print(
                    f"[core] starting sk-core on {config.host}:{config.port}...",
                    file=sys.stderr,
                )
            proc = _spawn_daemon_process(config)
            pid = proc.pid
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if proc is not None:
            rc = proc.poll()
            if rc is not None:
                raise RuntimeError(f"sk-core exited before listening with code {rc}")
        elif not _is_pid_alive(pid):
            raise RuntimeError(f"sk-core pid={pid} exited before listening")
        try:
            await _ping_check(config)
            return proc is not None
        except (ConnectionRefusedError, OSError):
            await asyncio.sleep(0.1)
    raise RuntimeError(
        f"sk-core pid={pid} did not start listening within {timeout_s:.1f}s; "
        "it may still be initializing. Run sk ping or check "
        "~/.shorekeeper/logs/daemon-boot.log."
    )


# 通过单次有界 JSON-RPC 发送 core.shutdown 并等待端口释放，失败或超时返回 False
async def _graceful_shutdown(config: ShoreKeeperConfig, *, wait_s: float = 3.0) -> bool:
    writer: asyncio.StreamWriter | None = None
    try:
        reader, conn_writer = await asyncio.wait_for(
            asyncio.open_connection(config.host, config.port),
            timeout=2.0,
        )
        writer = conn_writer
        req = {
            "jsonrpc": "2.0",
            "id": "cli-stop",
            "method": "core.shutdown",
            "params": {},
        }
        conn_writer.write((json.dumps(req) + "\n").encode("utf-8"))
        await conn_writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout=3.0)
        if line:
            payload = json.loads(line.decode("utf-8"))
            if isinstance(payload, dict) and "error" in payload:
                return False
    except (ConnectionRefusedError, OSError, TimeoutError, json.JSONDecodeError):
        return False
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        try:
            await _ping_check(config)
            await asyncio.sleep(0.1)
        except (ConnectionRefusedError, OSError):
            return True
    return False


# 跨平台终止指定 PID 的进程
def _terminate_pid(pid: int) -> None:
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        os.kill(pid, signal.SIGTERM)


# 打印 daemon 当前状态（running / not running），未运行时返回非零退出码
def cmd_core_status(config: ShoreKeeperConfig) -> None:
    try:
        asyncio.run(_ping_check(config))
        print(f"running  ({config.host}:{config.port})")
    except (ConnectionRefusedError, OSError):
        print("not running")
        sys.exit(1)


# 在后台启动 daemon 并探测端口就绪，若已在运行则提示并退出
def cmd_core_start(config: ShoreKeeperConfig) -> None:
    try:
        asyncio.run(_ping_check(config))
        print(f"already running  ({config.host}:{config.port})")
        return
    except (ConnectionRefusedError, OSError):
        pass

    try:
        started = asyncio.run(ensure_daemon_running(config, quiet=True))
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)
    pid = _running_pid(config)
    pid_label = f"pid={pid}  " if pid is not None else ""
    action = "started" if started else "already running"
    print(f"{action}  {pid_label}({config.host}:{config.port})")


# 优先通过 core.shutdown 优雅停机，必要时回退 PID 强杀
def cmd_core_stop(config: ShoreKeeperConfig) -> None:
    if asyncio.run(_graceful_shutdown(config)):
        _pid_file(config).unlink(missing_ok=True)
        print(f"stopped  ({config.host}:{config.port})")
        return

    pid = _running_pid(config)
    if pid is None:
        print("not running")
        return
    try:
        _terminate_pid(pid)
    except OSError:
        pass
    _pid_file(config).unlink(missing_ok=True)
    print(f"stopped  pid={pid}")
