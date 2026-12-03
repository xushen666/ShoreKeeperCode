from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path

import psutil
from filelock import FileLock, Timeout

from shorekeeper.core.config import ShoreKeeperConfig

_DAEMON_ARGS = ("-m", "shorekeeper.core")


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


# 确认已绑定身份的进程仍存活，并排除尚未回收的退出进程
def _is_process_alive(process: psutil.Process) -> bool:
    try:
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied as exc:
        raise RuntimeError(f"Cannot verify sk-core pid={process.pid}: access denied") from exc


# 返回创建时间与记录匹配的守护进程，并识别启动中的旧版本实例
def _recorded_process(config: ShoreKeeperConfig) -> psutil.Process | None:
    try:
        record = json.loads(_pid_file(config).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    legacy = type(record) is int
    if legacy:
        pid = record
        create_time = None
    elif isinstance(record, dict):
        pid = record.get("pid")
        create_time = record.get("create_time")
    else:
        return None
    if type(pid) is not int or pid <= 0:
        return None

    try:
        process = psutil.Process(pid)
        if not _is_process_alive(process):
            return None
        if legacy:
            if tuple(process.cmdline()[1:]) == _DAEMON_ARGS:
                raise RuntimeError(
                    f"Legacy sk-core pid={pid} may still be initializing. "
                    "Wait for sk ping to respond before starting or stopping it."
                )
            return None
        if process.create_time() == create_time:
            return process
    except psutil.NoSuchProcess:
        return None
    except psutil.AccessDenied as exc:
        raise RuntimeError(f"Cannot verify sk-core pid={pid}: access denied") from exc
    return None


# 为同一监听地址的进程记录提供互斥锁
def _pid_lock(config: ShoreKeeperConfig, timeout_s: float) -> FileLock:
    pid_path = _pid_file(config)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    return FileLock(str(pid_path.with_suffix(".lock")), timeout=timeout_s)


# 以跨平台分离进程方式在后台启动 sk-core，把启动期输出写入 daemon-boot.log 并记录 PID 文件
def _spawn_daemon_process(config: ShoreKeeperConfig) -> subprocess.Popen[bytes]:
    log_path = Path.home() / ".shorekeeper" / "logs" / "daemon-boot.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("ab") as log_file:
        if sys.platform == "win32":
            proc = subprocess.Popen(
                [sys.executable, *_DAEMON_ARGS],
                stdout=log_file,
                stderr=log_file,
                creationflags=(
                    subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
                ),
            )
        else:
            proc = subprocess.Popen(
                [sys.executable, *_DAEMON_ARGS],
                stdout=log_file,
                stderr=log_file,
                start_new_session=True,
            )
    pid_path = _pid_file(config)
    pending_path = pid_path.with_suffix(".tmp")
    try:
        create_time = psutil.Process(proc.pid).create_time()
        if proc.poll() is not None:
            raise RuntimeError(f"sk-core exited before writing its PID with code {proc.returncode}")
        pending_path.write_text(
            json.dumps({"pid": proc.pid, "create_time": create_time}), encoding="utf-8",
        )
        pending_path.replace(pid_path)
    except (OSError, psutil.Error) as exc:
        if proc.poll() is None:
            proc.terminate()
        raise RuntimeError(f"Cannot record sk-core pid={proc.pid}") from exc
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

    with _pid_lock(config, timeout_s):
        existing = _recorded_process(config)
        proc = None
        if existing is None:
            if not quiet:
                print(
                    f"[core] starting sk-core on {config.host}:{config.port}...",
                    file=sys.stderr,
                )
            proc = _spawn_daemon_process(config)
            pid = proc.pid
        else:
            pid = existing.pid
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if proc is not None:
            rc = proc.poll()
            if rc is not None:
                raise RuntimeError(f"sk-core exited before listening with code {rc}")
        elif existing is not None and not _is_process_alive(existing):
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


# 终止已核实的守护进程，Windows 同时清理其子进程
def _terminate_daemon(process: psutil.Process) -> None:
    children = process.children(recursive=True) if sys.platform == "win32" else []
    for member in [process, *reversed(children)]:
        try:
            member.terminate()
        except psutil.NoSuchProcess:
            continue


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
        process = _recorded_process(config) if started else None
    except (RuntimeError, Timeout) as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)
    pid_label = f"pid={process.pid}  " if process is not None else ""
    action = "started" if started else "already running"
    print(f"{action}  {pid_label}({config.host}:{config.port})")


# 优先通过 core.shutdown 优雅停机，必要时回退 PID 强杀
def cmd_core_stop(config: ShoreKeeperConfig) -> None:
    try:
        with _pid_lock(config, 10.0):
            pid_path = _pid_file(config)
            if asyncio.run(_graceful_shutdown(config)):
                pid_path.unlink(missing_ok=True)
                print(f"stopped  ({config.host}:{config.port})")
                return
            process = _recorded_process(config)
            if process is None:
                pid_path.unlink(missing_ok=True)
                print("not running")
                return
            _terminate_daemon(process)
            pid_path.unlink(missing_ok=True)
            print(f"stopped  pid={process.pid}")
    except (RuntimeError, Timeout, psutil.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)
