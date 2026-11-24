from __future__ import annotations

import asyncio
from pathlib import Path

from textual.pilot import Pilot
from textual.widgets import Input, OptionList, Static

from kama_claude.core.session.store import SessionStore
from kama_claude.tui.app import KamaTuiApp
from tests.conftest import daemon_process


# 等待真实 IPC 更新选项
async def _ready_picker(pilot: Pilot[None], app: KamaTuiApp) -> OptionList:
    picker = app.query_one("#session-list", OptionList)
    async with asyncio.timeout(5):
        while picker.disabled:
            await pilot.pause(0.02)
    return picker


# 模拟用户选择并打开指定项目或会话
async def _select(pilot: Pilot[None], app: KamaTuiApp, option_id: str) -> None:
    picker = await _ready_picker(pilot, app)
    picker.highlighted = picker.get_option_index(option_id)
    await pilot.press("enter")
    await pilot.pause()


# 通过 TUI 表单登记已有目录并返回实际项目 ID
async def _register(pilot: Pilot[None], app: KamaTuiApp, name: str, root: Path) -> str:
    await _ready_picker(pilot, app)
    await pilot.press("ctrl+p")
    await _select(pilot, app, "workspace-register")
    await pilot.press("ctrl+o")
    app.screen.query_one("#workspace-name", Input).value = name
    app.screen.query_one("#workspace-root", Input).value = str(root)
    await pilot.press("enter", "enter")
    await pilot.pause()
    picker = await _ready_picker(pilot, app)
    return next(
        str(option.id)
        for index in range(picker.option_count)
        if name in str((option := picker.get_option_at_index(index)).prompt)
    )


# 功能：登记工作区，在同一个项目建立多个会话，切换项目后查看各自的会话。
# 设计：使用真实目录、Textual Pilot 和真实 daemon，检查界面分组及持久化的会话归属。
async def test_tui_registers_and_switches_workspaces(tmp_path: Path, free_port: int) -> None:
    first_root, second_root = tmp_path / "first", tmp_path / "second"
    first_root.mkdir()
    second_root.mkdir()
    store = SessionStore(tmp_path / ".kama" / "sessions")

    async with daemon_process(tmp_path, free_port):
        app = KamaTuiApp("127.0.0.1", free_port)
        async with app.run_test() as pilot:
            first_workspace = await _register(pilot, app, "项目甲", first_root)
            await _select(pilot, app, first_workspace)
            await _select(pilot, app, "new")
            first_session = app._session_id
            assert first_session is not None
            await pilot.press("ctrl+o")
            await _select(pilot, app, "new")
            second_session = app._session_id
            assert second_session is not None and second_session != first_session

            second_workspace = await _register(pilot, app, "项目乙", second_root)
            assert second_workspace != first_workspace
            await _select(pilot, app, second_workspace)
            picker = app.query_one("#session-list", OptionList)
            assert picker.option_count == 1
            await _select(pilot, app, "new")
            other_session = app._session_id
            assert other_session is not None

            await pilot.press("ctrl+p")
            await _select(pilot, app, first_workspace)
            assert picker.option_count == 3
            await _select(pilot, app, first_session)
            assert app._session_id == first_session

        assert store.read_meta(first_session).workspace_id == first_workspace
        assert store.read_meta(second_session).workspace_id == first_workspace
        assert store.read_meta(other_session).workspace_id == second_workspace

        fresh_app = KamaTuiApp("127.0.0.1", free_port)
        async with fresh_app.run_test() as pilot:
            await _select(pilot, fresh_app, first_workspace)
            await _select(pilot, fresh_app, second_session)
            assert fresh_app._session_id == second_session


# 功能：从历史会话明确选择一个项目后，原会话及其消息归入该项目。
# 设计：真实 daemon 提交绑定，在项目列表打开原会话并检查原消息和磁盘归属。
async def test_tui_binds_an_existing_session(tmp_path: Path, free_port: int) -> None:
    project = tmp_path / "project"
    project.mkdir()
    store = SessionStore(tmp_path / ".kama" / "sessions")

    async with daemon_process(tmp_path, free_port):
        app = KamaTuiApp("127.0.0.1", free_port)
        async with app.run_test() as pilot:
            await _select(pilot, app, "new")
            session_id = app._session_id
            assert session_id is not None
            store.append_message(session_id, "user", "已有会话记录")

            workspace = await _register(pilot, app, "既有项目", project)
            await _select(pilot, app, "workspace-legacy")
            await _select(pilot, app, session_id)
            assert store.read_meta(session_id).workspace_id is None

            await pilot.press("ctrl+b")
            await _select(pilot, app, workspace)
            await _select(pilot, app, session_id)
            assert "已有会话记录" in str(app.query_one(".user-turn", Static).content)
            assert store.read_meta(session_id).workspace_id == workspace


# 功能：登记表单打开时后台断开，界面回到可显示断线状态的列表。
# 设计：停止真实 daemon 使 IPC 关闭，确认项目表单退出且主界面仍可查询。
async def test_tui_closes_workspace_form_on_disconnect(tmp_path: Path, free_port: int) -> None:
    app = KamaTuiApp("127.0.0.1", free_port)
    async with app.run_test() as pilot:
        async with daemon_process(tmp_path, free_port):
            await _ready_picker(pilot, app)
            await pilot.press("ctrl+p")
            await _select(pilot, app, "workspace-register")
            assert app.screen.query("#workspace-name")
        async with asyncio.timeout(5):
            while app.screen.query("#workspace-name"):
                await pilot.pause(0.02)
        assert app.query_one("#session-list", OptionList).disabled
