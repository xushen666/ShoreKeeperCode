from __future__ import annotations

import asyncio
import sys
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


class ChatPrinter:
    # 初始化 chat 模式的流式输出状态、运行集合和待审批权限请求队列
    def __init__(self, session_id: str | None = None) -> None:
        self.session_id = session_id
        self.run_ids: set[str] = set()
        self._inline = False
        self.pending_permissions: list[str] = []

    # 返回最早一条待审批权限请求 ID
    @property
    def pending_permission_id(self) -> str | None:
        return self.pending_permissions[0] if self.pending_permissions else None

    # 若当前 LLM token 尚未换行，则补一个换行
    def _ensure_newline(self) -> None:
        if self._inline:
            print()
            self._inline = False

    # 判断事件是否属于当前会话或已登记的父子运行
    def _belongs_to_session(self, event: dict[str, Any]) -> bool:
        if self.session_id is None:
            return True
        ev_sid = event.get("session_id")
        ev_run = event.get("run_id")
        if ev_sid is not None:
            if ev_sid != self.session_id:
                return False
            if isinstance(ev_run, str) and ev_run:
                self.run_ids.add(ev_run)
            return True
        if event.get("type") == "subagent.started":
            parent_id = event.get("parent_run_id")
            if isinstance(parent_id, str) and parent_id in self.run_ids and isinstance(ev_run, str):
                self.run_ids.add(ev_run)
                return True
        return isinstance(ev_run, str) and ev_run in self.run_ids

    # 按事件类型打印 chat 输出、等待提示和权限审批请求
    async def handle(self, event: dict[str, Any]) -> None:
        if not self._belongs_to_session(event):
            return
        t = event.get("type", "")
        if t == "llm.token":
            print(event.get("token", ""), end="", flush=True)
            self._inline = True
        elif t == "tool.call_started":
            self._ensure_newline()
            print(f"[tool] {event.get('tool_name', '')}")
        elif t == "permission.requested":
            self._ensure_newline()
            tool_name = str(event.get("tool_name", ""))
            param_preview = str(event.get("param_preview", ""))
            tool_use_id = str(event.get("tool_use_id", ""))
            print(f"[permission] {tool_name}  {param_preview}")
            print("  y=allow once  a=always allow  n=deny once  d=always deny")
            if tool_use_id and tool_use_id not in self.pending_permissions:
                self.pending_permissions.append(tool_use_id)
        elif t in ("permission.granted", "permission.denied"):
            uid = str(event.get("tool_use_id", ""))
            if uid in self.pending_permissions:
                self.pending_permissions.remove(uid)
        elif t == "session.waiting_for_input":
            self._ensure_newline()
            self.pending_permissions.clear()
            print("[waiting for input]")
        elif t == "session.closed":
            self._ensure_newline()
            print("session closed.")


# 在线程池中读取 stdin，避免阻塞 socket event loop
async def _readline(prompt: str) -> str:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, input, prompt)


# 异步核心：确保核心守护进程已启动并创建 chat session，循环读取输入与权限响应
async def _chat_async(config: ShoreKeeperConfig) -> int:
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

    printer = ChatPrinter()
    client.on_event(printer.handle)
    loop_task = asyncio.create_task(client.run_event_loop())
    send_task: asyncio.Task[Any] | None = None

    try:
        created = await client.send_command("session.create", {"mode": "chat"})
        session_id = str(created["session_id"])
        printer.session_id = session_id
        await client.send_command(
            "event.subscribe",
            {
                "topics": [
                    "session.*", "run.*", "step.*", "tool.*",
                    "llm.token", "permission.*", "subagent.*",
                ],
                "scope": f"session:{session_id}",
            },
        )
        print(f"[session: {session_id}]")

        # 异步发送消息并独立消费结果，避免阻塞主循环接收 y/a/n/d 审批输入
        async def _send_bg(msg: str) -> None:
            try:
                await client.send_command(
                    "session.send_message",
                    {"session_id": session_id, "content": msg},
                )
            except (IpcError, ConnectionError, OSError) as exc:
                print(f"\nerror: {exc}", file=sys.stderr)

        while True:
            try:
                line = await _readline("> ")
            except (EOFError, KeyboardInterrupt):
                break
            content = line.strip()
            if not content:
                continue

            # 有待审批的权限请求时，将用户输入解释为决策而非聊天消息
            if printer.pending_permission_id:
                decision = _DECISION_MAP.get(content.lower())
                if decision is None:
                    print("  enter y (allow once), a (always allow), "
                          "n (deny once), d (always deny)")
                    continue
                tool_use_id = printer.pending_permissions.pop(0)
                await client.send_command(
                    "permission.respond",
                    {"tool_use_id": tool_use_id, "decision": decision},
                )
                continue

            if send_task is not None and not send_task.done():
                print("[busy] previous message still running...", file=sys.stderr)
                continue

            send_task = asyncio.create_task(_send_bg(content))

        if send_task is not None and not send_task.done():
            await client.send_command("session.cancel", {"session_id": session_id})
            send_task.cancel()
            try:
                await send_task
            except asyncio.CancelledError:
                pass
        await client.send_command("session.close", {"session_id": session_id})
    except (IpcError, ConnectionError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        if send_task is not None and not send_task.done():
            send_task.cancel()
            try:
                await send_task
            except asyncio.CancelledError:
                pass
        loop_task.cancel()
        try:
            await loop_task
        except asyncio.CancelledError:
            pass
        await client.close()
    return 0


# 执行 sk chat 命令
def cmd_chat(config: ShoreKeeperConfig) -> None:
    try:
        exit_code = asyncio.run(_chat_async(config))
    except KeyboardInterrupt:
        sys.exit(130)
    sys.exit(exit_code)
