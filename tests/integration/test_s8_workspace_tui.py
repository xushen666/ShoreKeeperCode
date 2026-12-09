from __future__ import annotations

import asyncio
from pathlib import Path

from textual.pilot import Pilot
from textual.widgets import Input, OptionList

from shorekeeper.core.session.store import SessionStore
from shorekeeper.tui.app import (
    SessionPickerScreen,
    ShoreKeeperTuiApp,
    WorkspacePickerScreen,
    WorkspaceRegisterScreen,
)
from tests.conftest import daemon_process
from tests.integration.test_s75_tui_sessions import _render_widget, _select, _wait_connected


# 等待 TUI 完成后台连接并返回当前应用
async def _ready_picker(pilot: Pilot[None], app: ShoreKeeperTuiApp) -> None:
    await _wait_connected(pilot, app)


# 打开项目选择弹层并选择指定项目或特殊项
async def _select_workspace(pilot: Pilot[None], app: ShoreKeeperTuiApp, option_id: str) -> None:
    await _wait_connected(pilot, app)
    if not isinstance(app.screen, WorkspacePickerScreen):
        await pilot.press("ctrl+p")
        async with asyncio.timeout(5):
            while not isinstance(app.screen, WorkspacePickerScreen):
                await pilot.pause(0.02)
    picker = app.screen.query_one("#session-list", OptionList)
    picker.highlighted = picker.get_option_index(option_id)
    await pilot.press("enter")
    async with asyncio.timeout(5):
        while isinstance(app.screen, WorkspacePickerScreen):
            await pilot.pause(0.02)
    await pilot.pause()


# 通过 TUI 表单登记已有目录并返回实际项目 ID
async def _register(pilot: Pilot[None], app: ShoreKeeperTuiApp, name: str, root: Path) -> str:
    await _select_workspace(pilot, app, "workspace-register")
    async with asyncio.timeout(5):
        while not isinstance(app.screen, WorkspaceRegisterScreen):
            await pilot.pause(0.02)
    app.screen.query_one("#workspace-name", Input).value = name
    app.screen.query_one("#workspace-root", Input).value = str(root)
    await pilot.press("enter", "enter")
    async with asyncio.timeout(5):
        while isinstance(app.screen, WorkspaceRegisterScreen):
            await pilot.pause(0.02)
    async with asyncio.timeout(5):
        while app._workspace is None or app._workspace.name != name:
            await pilot.pause(0.02)
    return app._workspace.workspace_id


# 功能：登记工作区，在同一个项目建立多个会话，切换项目后查看各自的会话。
# 设计：使用真实目录、Textual Pilot 和真实 daemon，检查界面分组及持久化的会话归属。
async def test_tui_registers_and_switches_workspaces(tmp_path: Path, free_port: int) -> None:
    first_root, second_root = tmp_path / "first", tmp_path / "second"
    first_root.mkdir()
    second_root.mkdir()
    store = SessionStore(tmp_path / ".shorekeeper" / "sessions")

    async with daemon_process(tmp_path, free_port):
        app = ShoreKeeperTuiApp("127.0.0.1", free_port)
        async with app.run_test() as pilot:
            first_workspace = await _register(pilot, app, "项目甲", first_root)
            await _select(pilot, app, "new")
            first_session = app._session_id
            assert first_session is not None
            await _select(pilot, app, "new")
            second_session = app._session_id
            assert second_session is not None and second_session != first_session

            second_workspace = await _register(pilot, app, "项目乙", second_root)
            assert second_workspace != first_workspace
            await pilot.press("ctrl+o")
            async with asyncio.timeout(5):
                while not isinstance(app.screen, SessionPickerScreen):
                    await pilot.pause(0.02)
            assert app.screen.query_one("#session-list", OptionList).option_count == 1
            await pilot.press("escape")
            await _select(pilot, app, "new")
            other_session = app._session_id
            assert other_session is not None

            await _select_workspace(pilot, app, first_workspace)
            await pilot.press("ctrl+o")
            async with asyncio.timeout(5):
                while not isinstance(app.screen, SessionPickerScreen):
                    await pilot.pause(0.02)
            assert app.screen.query_one("#session-list", OptionList).option_count == 3
            await _select(pilot, app, first_session)
            assert app._session_id == first_session

        assert store.read_meta(first_session).workspace_id == first_workspace
        assert store.read_meta(second_session).workspace_id == first_workspace
        assert store.read_meta(other_session).workspace_id == second_workspace

        fresh_app = ShoreKeeperTuiApp("127.0.0.1", free_port)
        async with fresh_app.run_test() as pilot:
            await _select_workspace(pilot, fresh_app, first_workspace)
            await _select(pilot, fresh_app, second_session)
            assert fresh_app._session_id == second_session


# 功能：从历史会话明确选择一个项目后，原会话及其消息归入该项目。
# 设计：等待 TUI 处理真实 daemon 的绑定回执，检查磁盘归属并从项目列表重开原会话。
async def test_tui_binds_an_existing_session(tmp_path: Path, free_port: int) -> None:
    project = tmp_path / "project"
    project.mkdir()
    store = SessionStore(tmp_path / ".shorekeeper" / "sessions")

    async with daemon_process(tmp_path, free_port):
        app = ShoreKeeperTuiApp("127.0.0.1", free_port)
        async with app.run_test() as pilot:
            await _select(pilot, app, "new")
            session_id = app._session_id
            assert session_id is not None
            store.append_message(session_id, "user", "已有会话记录")

            workspace = await _register(pilot, app, "既有项目", project)
            await _select_workspace(pilot, app, "workspace-legacy")
            await _select(pilot, app, session_id)
            assert store.read_meta(session_id).workspace_id is None

            await pilot.press("ctrl+b")
            async with asyncio.timeout(5):
                while not isinstance(app.screen, WorkspacePickerScreen):
                    await pilot.pause(0.02)
            picker = app.screen.query_one("#session-list", OptionList)
            picker.highlighted = picker.get_option_index(workspace)
            await pilot.press("enter")
            async with asyncio.timeout(5):
                while app._workspace is None or app._workspace.workspace_id != workspace:
                    await pilot.pause(0.02)
            assert store.read_meta(session_id).workspace_id == workspace
            await _select(pilot, app, session_id)
            assert "已有会话记录" in _render_widget(app.query_one(".user-turn"))


# 功能：登记表单打开时后台断开，界面自动退出弹层并进入断线状态。
# 设计：停止真实 daemon 使 IPC 关闭，确认项目表单退出且输入框被禁用。
async def test_tui_closes_workspace_form_on_disconnect(tmp_path: Path, free_port: int) -> None:
    app = ShoreKeeperTuiApp("127.0.0.1", free_port)
    async with app.run_test() as pilot:
        async with daemon_process(tmp_path, free_port):
            await _select_workspace(pilot, app, "workspace-register")
            async with asyncio.timeout(5):
                while not isinstance(app.screen, WorkspaceRegisterScreen):
                    await pilot.pause(0.02)
            assert app.screen.query("#workspace-name")
        async with asyncio.timeout(5):
            while isinstance(app.screen, WorkspaceRegisterScreen):
                await pilot.pause(0.02)
        assert app.query_one("#prompt").disabled
