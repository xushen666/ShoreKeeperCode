from __future__ import annotations

import asyncio
from collections.abc import Callable
from io import StringIO
from pathlib import Path

import pytest
from rich.console import Console
from textual.pilot import Pilot

from shorekeeper.core.bus.events import SessionMessageReceivedEvent, SkillInvokedEvent
from shorekeeper.core.llm.types import ToolCallBlock as ToolInvocation
from shorekeeper.core.session.model import Session
from shorekeeper.core.session.store import SessionStore
from shorekeeper.core.tools.builtin.read_file import ReadFileTool
from shorekeeper.core.tools.builtin.write_file import WriteFileTool
from shorekeeper.core.tools.invocation import invoke_tool
from shorekeeper.core.tools.registry import ToolRegistry
from shorekeeper.tui.app import ChatTextArea, LLMStreamBlock, ShoreKeeperTuiApp
from shorekeeper.tui.branding import ShoreKeeperBranding
from shorekeeper.tui.knowledge import KnowledgeScreen
from shorekeeper.tui.panels import ApprovalPane
from shorekeeper.tui.widgets import ToolGroup
from tests.conftest import daemon_process
from tests.integration.test_s75_tui_sessions import _core_with_event_bus, _select, _wait_connected

_NOW = "2026-11-23T08:00:00+00:00"


# 等待 Textual 处理真实 IPC 事件和相应的界面更新
async def _wait_for(pilot: Pilot[None], ready: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not ready():
            await pilot.pause(0.02)
    await pilot.pause()


# 功能：验证启动直达守岸人像素首页与可输入工作台，以及宽窄三栏和已有会话/知识库入口。
# 设计：由真实 Core 提供磁盘会话，用同一 Pilot 验证 120×36、80×24、60×22 与快捷键恢复流程。
async def test_tui_workbench_layout_and_history(tmp_path: Path, free_port: int) -> None:
    store = SessionStore(tmp_path / ".shorekeeper" / "sessions")
    history = Session("s86-old-session", "chat", "closed", "历史会话", _NOW, _NOW)
    store.write_meta(history)
    store.append_message(history.id, "user", "已有会话记录")
    store.append_message(history.id, "assistant", "历史回答正文")

    async with daemon_process(tmp_path, free_port):
        app = ShoreKeeperTuiApp("127.0.0.1", free_port)
        async with app.run_test(size=(120, 36)) as pilot:
            await _wait_connected(pilot, app)
            assert "ShoreKeeper" in app.title
            assert app.query_one(ShoreKeeperBranding).display
            prompt = app.query_one(ChatTextArea)
            await _wait_for(pilot, lambda: not prompt.disabled)
            assert app.query_one("#side").display and app.query_one("#aside").display

            await _select(pilot, app, history.id)
            side = app.query_one("#side")
            aside = app.query_one("#aside")
            main = app.query_one("#main")
            hints = app.query_one("#hints")

            assert side.display and aside.display
            assert side.region.right <= main.region.x < main.region.right <= aside.region.x
            assert prompt.disabled
            assert "历史回答正文" in app.query_one(LLMStreamBlock)._text

            for width, height in ((80, 24), (60, 22)):
                await pilot.resize_terminal(width, height)
                await pilot.pause()
                assert not side.display and not aside.display
                assert app.query_one("#compact-bar").display
                assert 0 <= main.region.x < main.region.right <= width
                assert 0 < prompt.region.height and prompt.region.bottom <= hints.region.y
                assert hints.region.bottom == height

            await pilot.press("ctrl+r")
            await _wait_for(pilot, lambda: not prompt.disabled)
            await pilot.press("ctrl+k")
            assert isinstance(app.screen, KnowledgeScreen)
            await pilot.press("escape")
            await _select(pilot, app, history.id)
            assert "历史回答正文" in app.query_one(LLMStreamBlock)._text


# 功能：验证连续只读工具自动合并为 ToolGroup，并支持键盘展开与鼠标折叠。
# 设计：真实读取两个临时文件，经 Core 事件总线与 TCP 呈现，断言合并摘要与展开后的文件正文。
async def test_tui_workbench_readonly_tools_group_and_toggle(tmp_path: Path, free_port: int) -> None:
    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    first.write_text("第一份真实正文", encoding="utf-8")
    second.write_text("第二份真实正文", encoding="utf-8")
    registry = ToolRegistry()
    registry.register(ReadFileTool(tmp_path))

    async with _core_with_event_bus(tmp_path, free_port) as core:
        assert core._sessions is not None
        session = await core._sessions.create("chat", "只读分组验收")
        app = ShoreKeeperTuiApp("127.0.0.1", free_port)
        async with app.run_test(size=(120, 36)) as pilot:
            await _wait_connected(pilot, app)
            await _select(pilot, app, session.id)
            await core._bus.publish(SessionMessageReceivedEvent(
                session_id=session.id, content="读取两份文件", run_id="s86-read", ts=_NOW,
            ))
            for idx, name in enumerate(("first.txt", "second.txt"), start=1):
                res = await invoke_tool(
                    registry,
                    ToolInvocation(f"s86-read-{idx}", "read_file", {"path": name}),
                    core._bus,
                    "s86-read",
                    session_id=session.id,
                )
                assert not res.is_error
            await _wait_for(
                pilot,
                lambda: bool(app.query(ToolGroup)) and len(app.query_one(ToolGroup).calls) == 2,
            )
            group = app.query_one(ToolGroup)
            app._close_tool_group()
            assert not group._expanded
            stream = StringIO()
            Console(file=stream, width=80).print(group._build())
            assert "探索 2 个来源" in stream.getvalue()

            group.focus()
            await pilot.press("enter")
            assert group._expanded
            expanded = StringIO()
            Console(file=expanded, width=80).print(group._build())
            assert "第一份真实正文" in expanded.getvalue()
            assert "第二份真实正文" in expanded.getvalue()


@pytest.mark.parametrize("allow_with_mouse", [False, True], ids=["keyboard-deny", "mouse-allow"])
# 功能：验证三种尺寸下审批面板展示完整写入正文、保留输入框草稿并响应键盘/鼠标决策。
# 设计：实际执行带权限管理器的 write_file，检查正文预览、草稿保留、F4 回焦与最终磁盘写入结果。
async def test_tui_workbench_keeps_pending_approval_above_prompt(
    tmp_path: Path, free_port: int, allow_with_mouse: bool,
) -> None:
    registry = ToolRegistry()
    registry.register(WriteFileTool(tmp_path))
    target = tmp_path / "protected.txt"
    content = "必须审批的第一行\n必须审批的第二行"

    async with _core_with_event_bus(tmp_path, free_port) as core:
        assert core._sessions is not None
        session = await core._sessions.create("chat", "审批验收")
        app = ShoreKeeperTuiApp("127.0.0.1", free_port)
        async with app.run_test(size=(120, 36)) as pilot:
            await _wait_connected(pilot, app)
            await _select(pilot, app, session.id)
            prompt = app.query_one(ChatTextArea)
            prompt.text = "尚未发送的草稿内容"
            await core._bus.publish(SessionMessageReceivedEvent(
                session_id=session.id, content="准备写入", run_id="s86-write", ts=_NOW,
            ))
            async with asyncio.TaskGroup() as tasks:
                approval = tasks.create_task(invoke_tool(
                    registry,
                    ToolInvocation(
                        "s86-write-tool",
                        "write_file",
                        {"path": target.name, "content": content},
                    ),
                    core._bus,
                    "s86-write",
                    permission_manager=core._permission_manager,
                    session_id=session.id,
                ))
                await _wait_for(pilot, lambda: app.approval.has_class("-open"))
                pane = app.query_one(ApprovalPane)
                preview_text = str(pane._preview_body.content)
                assert "必须审批的第一行" in preview_text
                assert "必须审批的第二行" in preview_text
                assert prompt.text == "尚未发送的草稿内容"

                for width, height in ((120, 36), (80, 24), (60, 22)):
                    await pilot.resize_terminal(width, height)
                    await pilot.pause()
                    assert pane.has_class("-open")
                    assert 0 <= pane.region.y < pane.region.bottom <= prompt.region.y
                    assert prompt.disabled

                await pilot.press("f4")
                assert app.focused is pane
                if allow_with_mouse:
                    pane.action_pick("allow_once")
                else:
                    await pilot.press("n")
                result = await asyncio.wait_for(approval, timeout=5)
                if allow_with_mouse:
                    assert not result.is_error
                    assert target.read_text(encoding="utf-8") == content
                else:
                    assert result.error_type == "permission_denied"
                    assert not target.exists()
                await _wait_for(pilot, lambda: not app.approval.has_class("-open"))
                assert prompt.text == "尚未发送的草稿内容"


# 功能：验证左栏切换会话时按会话保留草稿，且右侧变更与 Skills 面板同步真实事件。
# 设计：建立两个会话，在甲会话键入草稿后经左栏切到乙会话再切回，核对草稿与右栏事件。
async def test_tui_workbench_sidebar_switch_preserves_drafts_and_updates_panels(
    tmp_path: Path, free_port: int,
) -> None:
    async with _core_with_event_bus(tmp_path, free_port) as core:
        assert core._sessions is not None
        first = await core._sessions.create("chat", "甲会话")
        second = await core._sessions.create("chat", "乙会话")
        app = ShoreKeeperTuiApp("127.0.0.1", free_port)
        async with app.run_test(size=(120, 36)) as pilot:
            await _wait_connected(pilot, app)
            await _select(pilot, app, first.id)
            prompt = app.query_one(ChatTextArea)
            prompt.text = "甲会话未发出的草稿"

            app.p_sessions.action_pick_session(second.id)
            await _wait_for(pilot, lambda: app._session_id == second.id)
            assert prompt.text == ""

            await core._bus.publish(SessionMessageReceivedEvent(
                session_id=second.id, content="执行 review", run_id="s86-skill", ts=_NOW,
            ))
            await core._bus.publish(SkillInvokedEvent(
                skill_name="review", arguments="", run_id="s86-skill", ts=_NOW,
            ))
            await _wait_for(pilot, lambda: "review" in app.p_skills.names)

            app.p_sessions.action_pick_session(first.id)
            await _wait_for(pilot, lambda: app._session_id == first.id)
            assert prompt.text == "甲会话未发出的草稿"
            assert not app.p_skills.names
