from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from io import StringIO
from pathlib import Path

from rich.console import Console
from textual.pilot import Pilot
from textual.widgets import OptionList, Static

from shorekeeper.core.app import CoreApp
from shorekeeper.core.bus.events import LlmTokenEvent, RunStartedEvent, SessionMessageReceivedEvent
from shorekeeper.core.config import ShoreKeeperConfig
from shorekeeper.core.llm.types import ToolCallBlock
from shorekeeper.core.permissions.manager import PermissionManager
from shorekeeper.core.runner import AgentRunner
from shorekeeper.core.session.manager import SessionManager
from shorekeeper.core.session.model import Session
from shorekeeper.core.session.store import SessionStore
from shorekeeper.core.tools.builtin.write_file import WriteFileTool
from shorekeeper.core.tools.invocation import invoke_tool
from shorekeeper.core.tools.registry import ToolRegistry
from shorekeeper.core.transport.ipc_broadcaster import IpcEventBroadcaster
from shorekeeper.core.transport.socket_server import SocketServer
from shorekeeper.core.workspace import WorkspaceStore
from shorekeeper.tui.app import (
    ChatTextArea,
    LLMStreamBlock,
    SessionPickerScreen,
    ShoreKeeperTuiApp,
)
from tests.conftest import daemon_process

_NOW = "2026-11-23T08:00:00+00:00"


# 等待 TUI 完成后台连接与事件订阅
async def _wait_connected(pilot: Pilot[None], app: ShoreKeeperTuiApp) -> None:
    async with asyncio.timeout(5):
        while app._client is None:
            await pilot.pause(0.02)
    await pilot.pause()


# 通过 Ctrl+O 打开会话选择弹层并选中指定会话（或新建会话）
async def _select(pilot: Pilot[None], app: ShoreKeeperTuiApp, session_id: str) -> None:
    await _wait_connected(pilot, app)
    if not isinstance(app.screen, SessionPickerScreen):
        await pilot.press("ctrl+o")
        async with asyncio.timeout(5):
            while not isinstance(app.screen, SessionPickerScreen):
                await pilot.pause(0.02)
    picker = app.screen.query_one("#session-list", OptionList)
    picker.highlighted = picker.get_option_index(session_id)
    await pilot.press("enter")
    async with asyncio.timeout(5):
        while isinstance(app.screen, SessionPickerScreen):
            await pilot.pause(0.02)
    await pilot.pause()
    if session_id != "new":
        async with asyncio.timeout(5):
            while app._session_id != session_id and not app.query(".log-error"):
                await pilot.pause(0.02)
                if app._session_id == session_id:
                    break
                if any("打开会话失败" in _render_widget(w) for w in app.query("#log-view Static")):
                    break
    else:
        async with asyncio.timeout(5):
            while app._session_id is None:
                await pilot.pause(0.02)
    await pilot.pause()


# 将 Static 内的 Rich 对象渲染成纯文本便于断言
def _render_widget(widget: Static) -> str:
    stream = StringIO()
    Console(file=stream, width=120).print(widget.content)
    return stream.getvalue()


# 功能：验证结束与退出的状态差异，以及旧聊天和一次性运行的历史可读性。
# 设计：在实际存储中准备历史，启动真实 daemon，通过 Textual 按键操作并核对持久化状态。
async def test_tui_open_close_reopen_and_disconnect(tmp_path: Path, free_port: int) -> None:
    store = SessionStore(tmp_path / ".shorekeeper" / "sessions")
    chat = Session("sess-old-chat", "chat", "closed", "旧消息", _NOW, _NOW)
    once = Session("sess-old-run", "one_shot", "closed", "一次性任务", _NOW, _NOW)
    store.write_meta(chat)
    store.write_meta(once)
    store.append_message(chat.id, "user", "[red]历史问题[/red]")
    store.append_message(chat.id, "assistant", [{"type": "text", "text": "[/标签] 历史回答"}])
    store.append_message(once.id, "user", "一次性任务的消息")

    async with daemon_process(tmp_path, free_port):
        app = ShoreKeeperTuiApp("127.0.0.1", free_port)
        async with app.run_test() as pilot:
            await _select(pilot, app, chat.id)
            prompt = app.query_one(ChatTextArea)
            assert prompt.disabled
            assert "历史问题" in _render_widget(app.query_one(".user-turn", Static))
            assert app.query_one(LLMStreamBlock)._text == "[/标签] 历史回答"
            await pilot.press("x", "enter")
            assert prompt.text == ""
            await pilot.press("ctrl+r")
            async with asyncio.timeout(5):
                while prompt.disabled:
                    await pilot.pause(0.02)
            await pilot.press("ctrl+e")
            async with asyncio.timeout(5):
                while not prompt.disabled:
                    await pilot.pause(0.02)
            assert store.read_meta(chat.id).status == "closed"

            await _select(pilot, app, once.id)
            assert prompt.disabled
            await pilot.press("ctrl+r")
            assert prompt.disabled
            assert "一次性任务的消息" in _render_widget(app.query_one(".user-turn", Static))

            await _select(pilot, app, chat.id)
            await pilot.press("ctrl+r")
            async with asyncio.timeout(5):
                while prompt.disabled:
                    await pilot.pause(0.02)
            await pilot.press("ctrl+q")

        assert store.read_meta(chat.id).status == "waiting_for_input"
        assert len(store.read_messages(chat.id)) == 2


# 功能：验证终端报告历史读取失败并允许选择其他会话。
# 设计：令真实存储含损坏记录，再检查终端错误、另一会话的历史和原始文件。
async def test_tui_reports_invalid_history(tmp_path: Path, free_port: int) -> None:
    store = SessionStore(tmp_path / ".shorekeeper" / "sessions")
    broken = Session("sess-broken", "chat", "active", "损坏的记录", _NOW, _NOW)
    good = Session("sess-good", "chat", "active", "正常的记录", _NOW, _NOW)
    store.write_meta(broken)
    store.write_meta(good)
    thread = store.session_dir(broken.id) / "thread.jsonl"
    thread.write_text("{\n", encoding="utf-8")
    store.append_message(good.id, "user", "仍可打开此历史")

    async with daemon_process(tmp_path, free_port):
        app = ShoreKeeperTuiApp("127.0.0.1", free_port)
        async with app.run_test() as pilot:
            await _select(pilot, app, broken.id)
            assert any(
                "打开会话失败" in _render_widget(w) for w in app.query("#log-view Static")
            )
            assert thread.read_text(encoding="utf-8") == "{\n"
            await _select(pilot, app, good.id)
            assert "仍可打开此历史" in _render_widget(app.query_one(".user-turn", Static))


# 功能：验证会话索引无法读取时仍允许用户主动新建会话。
# 设计：保存损坏的会话元数据，检查弹层错误提示和新会话成功建立后的磁盘状态。
async def test_tui_allows_new_session_when_list_fails(tmp_path: Path, free_port: int) -> None:
    store = SessionStore(tmp_path / ".shorekeeper" / "sessions")
    broken = Session("sess-broken", "chat", "active", "损坏的记录", _NOW, _NOW)
    store.write_meta(broken)
    meta = store.session_dir(broken.id) / "meta.json"
    meta.write_text("{\n", encoding="utf-8")

    async with daemon_process(tmp_path, free_port):
        app = ShoreKeeperTuiApp("127.0.0.1", free_port)
        async with app.run_test() as pilot:
            await _wait_connected(pilot, app)
            await pilot.press("ctrl+o")
            async with asyncio.timeout(5):
                while not isinstance(app.screen, SessionPickerScreen):
                    await pilot.pause(0.02)
            picker = app.screen.query_one("#session-list", OptionList)
            assert picker.option_count == 1
            assert "读取会话列表失败" in str(
                app.screen.query_one("#session-status", Static).content
            )
            await _select(pilot, app, "new")
            assert not app.query_one(ChatTextArea).disabled
            assert app._session_id is not None and store.read_meta(app._session_id).mode == "chat"
            assert meta.read_text(encoding="utf-8") == "{\n"


# 使用真实 CoreApp 处理函数与事件总线构建 TCP 服务，便于触发工具审批
@asynccontextmanager
async def _core_with_event_bus(home: Path, port: int) -> AsyncIterator[CoreApp]:
    core = CoreApp()
    bus = core._bus
    config = ShoreKeeperConfig(port=port)
    permissions = PermissionManager(timeout_s=60)
    core._permission_manager = permissions
    core._workspaces = WorkspaceStore(home / "workspaces.db")
    broadcaster = IpcEventBroadcaster()
    core._broadcaster = broadcaster
    bus.subscribe(broadcaster.handle)
    core._sessions = SessionManager(
        SessionStore(home / "sessions"),
        lambda: AgentRunner(config, bus=bus, permission_manager=permissions),
        bus,
        workspace_store=core._workspaces,
    )
    server = SocketServer(config.host, port, broadcaster)
    server.register("event.subscribe", core._subscribe_handler)
    server.register("workspace.list", core._workspace_list_handler)
    server.register("mcp.list", core._mcp_list_handler)
    server.register("session.create", core._session_create_handler)
    server.register("session.list", core._session_list_handler)
    server.register("session.get_history", core._session_history_handler)
    server.register("permission.respond", core._permission_respond_handler)
    await server.start()
    try:
        yield core
    finally:
        await server.stop()


# 功能：验证切换后只显示当前会话的消息、运行事件和审批。
# 设计：经实际事件总线和 TCP 推送并发事件，用真实 write_file 审批确认拒绝后没有文件写入。
async def test_tui_isolates_events_and_pending_approvals(tmp_path: Path, free_port: int) -> None:
    async with _core_with_event_bus(tmp_path, free_port) as core:
        assert core._sessions is not None
        first = await core._sessions.create("chat", "甲会话")
        second = await core._sessions.create("chat", "乙会话")
        app = ShoreKeeperTuiApp("127.0.0.1", free_port)
        async with app.run_test() as pilot:
            await _select(pilot, app, second.id)
            await core._bus.publish(SessionMessageReceivedEvent(
                session_id=second.id, content="乙消息", run_id="run-second", ts=_NOW,
            ))
            await core._bus.publish(RunStartedEvent(run_id="run-second", goal="乙运行", ts=_NOW))
            await core._bus.publish(LlmTokenEvent(run_id="run-second", token="乙回复", ts=_NOW))
            registry = ToolRegistry()
            registry.register(WriteFileTool())
            target = tmp_path / "protected.txt"
            approval = asyncio.create_task(invoke_tool(
                registry,
                ToolCallBlock("toolu_second", "write_file", {"path": str(target), "content": "写入"}),
                core._bus,
                "run-second",
                permission_manager=core._permission_manager,
                session_id=second.id,
            ))
            try:
                async with asyncio.timeout(5):
                    while not app.approval.has_class("-open"):
                        await pilot.pause(0.02)
                assert "乙消息" in _render_widget(app.query_one(".user-turn", Static))
                assert "乙运行" in _render_widget(app.query_one(".run-header", Static))
                assert app.query_one(LLMStreamBlock)._text == "乙回复"
                assert app.query_one(ChatTextArea).disabled

                await _select(pilot, app, first.id)
                await core._bus.publish(LlmTokenEvent(
                    run_id="run-second", token="又一条乙回复", ts=_NOW,
                ))
                await pilot.pause()
                assert not app.approval.has_class("-open")
                assert not app.query(".user-turn")
                assert not app.query(".run-header")
                assert not app.query(LLMStreamBlock)
                assert not app.query_one(ChatTextArea).disabled
                assert not target.exists()

                await _select(pilot, app, second.id)
                assert app.approval.has_class("-open")
                await pilot.press("ctrl+q")

                reconnected = ShoreKeeperTuiApp("127.0.0.1", free_port)
                async with reconnected.run_test() as new_pilot:
                    await _select(new_pilot, reconnected, first.id)
                    assert not reconnected.approval.has_class("-open")
                    await _select(new_pilot, reconnected, second.id)
                    assert reconnected.approval.has_class("-open")
                    await new_pilot.press("n")
                    result = await asyncio.wait_for(approval, timeout=2)
                    assert result.error_type == "permission_denied"
                    assert not target.exists()
            finally:
                if not approval.done():
                    approval.cancel()
                    with suppress(asyncio.CancelledError):
                        await approval
