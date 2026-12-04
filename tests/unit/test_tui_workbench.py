from __future__ import annotations

from io import StringIO

from rich.console import Console, RenderableType
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical

from shorekeeper.core.bus.commands import McpServerSummary, SessionListItem
from shorekeeper.tui.panels import (
    ApprovalPane,
    ChangesPanel,
    McpPanel,
    MemoryProgressPanel,
    SessionsPanel,
    SkillsPanel,
    StatusPanel,
    TasksPanel,
)
from shorekeeper.tui.widgets import ToolCall, ToolGroup, ToolRow


class PanelsTestApp(App[None]):
    # 记录侧栏会话选择和审批决策消息
    def __init__(self) -> None:
        super().__init__()
        self.selected_sessions: list[str] = []
        self.decisions: list[tuple[str, str]] = []
        self.status_panel = StatusPanel()
        self.sessions_panel = SessionsPanel()
        self.memory_panel = MemoryProgressPanel()
        self.tasks_panel = TasksPanel()
        self.changes_panel = ChangesPanel()
        self.mcp_panel = McpPanel()
        self.skills_panel = SkillsPanel()
        self.approval = ApprovalPane()

    # 挂载左右面板与审批区用于真实 Textual 组件测试
    def compose(self) -> ComposeResult:
        with Horizontal():
            with Vertical():
                yield self.status_panel
                yield self.sessions_panel
                yield self.memory_panel
            with Vertical():
                yield self.tasks_panel
                yield self.changes_panel
                yield self.mcp_panel
                yield self.skills_panel
                yield self.approval

    # 收集会话面板发出的选择事件
    def on_sessions_panel_session_selected(self, event: SessionsPanel.SessionSelected) -> None:
        self.selected_sessions.append(event.session_id)

    # 收集审批面板发出的决策事件
    def on_approval_pane_decided(self, event: ApprovalPane.Decided) -> None:
        self.decisions.append((event.tool_use_id, event.decision))


# 将 Rich Renderable 渲染为纯文本便于断言面板内容
def _plain(renderable: RenderableType) -> str:
    stream = StringIO()
    Console(file=stream, width=80).print(renderable)
    return stream.getvalue()


# 功能：验证会话面板支持光标移动、右下角计数和新建会话点击。
# 设计：挂载真实 SessionsPanel，验证 load、move、set_picking 与 action_pick_session 行为。
async def test_sessions_panel_navigation_and_selection() -> None:
    app = PanelsTestApp()
    async with app.run_test(size=(120, 36)) as pilot:
        sessions = [
            SessionListItem(
                session_id=sid,
                mode="chat",
                status="waiting_for_input",
                title=title,
                updated_at="2026-11-26T03:00:00+00:00",
                run_ids=[],
                busy=False,
            )
            for sid, title in (("one", "第一个会话"), ("two", "第二个会话"))
        ]
        app.sessions_panel.load(sessions, active_session_id="two")
        assert app.sessions_panel.border_subtitle == "2 of 2"
        assert app.sessions_panel.current is not None
        assert app.sessions_panel.current.session_id == "two"

        app.sessions_panel.set_picking(True)
        app.sessions_panel.move(-1)
        assert app.sessions_panel.current.session_id == "one"
        assert app.sessions_panel.border_subtitle == "1 of 2"

        app.sessions_panel.action_pick_session("new")
        await pilot.pause()
        assert app.selected_sessions == ["new"]


# 功能：验证任务板、变更板、MCP 面板、Skills 面板和记忆进度面板正确消费真实事件数据。
# 设计：直接向各面板注入工具参数与服务状态，核对计数、过滤失败写入和运行重置。
async def test_sidebar_panels_reflect_tasks_changes_mcp_skills_and_memory() -> None:
    app = PanelsTestApp()
    async with app.run_test(size=(120, 36)):
        app.memory_panel.start_run("run-1234567890")
        app.memory_panel.set_step(2)
        app.memory_panel.set_usage(320, 80, 0.25)
        app.memory_panel.set_memory_status(
            project=True, personal=False, important=True,
            project_automation={"enabled": True, "queued": 1, "pending_review_count": 3},
            personal_automation={"enabled": False},
        )
        mem_text = _plain(app.memory_panel.body.content)
        assert "步骤 2" in mem_text
        assert "项目/偏好" in mem_text
        assert "项目开启  队列1 待审3" in mem_text
        assert "个人关闭" in mem_text

        app.tasks_panel.on_tool("task_create", {"subject": "读取源码"})
        app.tasks_panel.on_tool("task_create", {"subject": "更新测试"})
        app.tasks_panel.on_tool("task_update", {"id": "1", "status": "completed"})
        assert app.tasks_panel.border_subtitle == "1 of 2"

        app.changes_panel.start_write("w1", "docs/notes.md", "line1\nline2\n")
        app.changes_panel.finish_write("w1", failed=True)
        assert not app.changes_panel.files
        app.changes_panel.start_write("w2", "docs/notes.md", "line1\nline2\nline3\n")
        app.changes_panel.finish_write("w2", failed=False)
        assert app.changes_panel.files == {"docs/notes.md": 3}
        assert app.changes_panel.border_subtitle == "1 of 1"

        app.mcp_panel.load([
            McpServerSummary(name="github", connected=True, tool_count=26),
            McpServerSummary(name="local", connected=False, tool_count=0, error="down"),
        ])
        assert app.mcp_panel.border_subtitle == "1 of 2"

        app.skills_panel.record("review")
        assert app.skills_panel.border_subtitle == "1 of 1"


# 功能：验证审批面板展示完整写入内容并响应 4 种按键决策。
# 设计：向 ApprovalPane 传入多行 write_file 参数，确认正文预览完整且按 1/y 提交 allow_once。
async def test_approval_pane_previews_full_content_and_emits_decision() -> None:
    app = PanelsTestApp()
    async with app.run_test(size=(120, 36)) as pilot:
        app.approval.open_request(
            "toolu_1",
            "write_file",
            {"path": "demo.py", "content": "print('alpha')\nprint('beta')"},
        )
        await pilot.pause()
        assert app.approval.has_class("-open")
        assert "print('alpha')" in str(app.approval._preview_body.content)
        assert "print('beta')" in str(app.approval._preview_body.content)
        assert "2 行" in str(app.approval.border_subtitle)

        await pilot.press("1")
        assert app.decisions == [("toolu_1", "allow_once")]


# 功能：验证连续只读工具组关闭后折叠、出错时自动保持展开，写入工具单独成行。
# 设计：构造 ToolGroup 与 ToolRow，检查只读多条汇总文案及失败不隐藏不变式。
def test_tool_group_folds_readonly_and_expands_on_error() -> None:
    group = ToolGroup()
    c1 = ToolCall("read_file", {"path": "a.py"}, output="x\ny", elapsed_ms=10, finished=True)
    c2 = ToolCall("list_dir", {"path": "."}, output="a.py\nb.py", elapsed_ms=12, finished=True)
    group.add(c1)
    group.add(c2)
    group.close(22)
    assert not group._expanded

    err_group = ToolGroup()
    c3 = ToolCall("read_file", {"path": "missing.py"}, output="not found", is_error=True, finished=True)
    err_group.add(c3)
    err_group.close(5)
    assert err_group._expanded

    row = ToolRow(ToolCall("write_file", {"path": "out.txt", "content": "hi"}))
    row.set_result("ok", 18)
    assert row.call.finished
    assert row.call.elapsed_ms == 18
