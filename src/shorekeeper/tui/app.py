from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from rich.markup import escape
from rich.style import Style
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.message import Message
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import Button, Input, Label, OptionList, Static, TextArea
from textual.widgets.option_list import Option

import shorekeeper
from shorekeeper.core.bus.commands import (
    KnowledgeManageResult,
    McpListResult,
    SessionGetHistoryResult,
    SessionListItem,
    SessionListResult,
    WorkspaceListResult,
    WorkspaceRegisterResult,
)
from shorekeeper.core.config import ShoreKeeperConfig
from shorekeeper.core.session.manager import SESSION_BUSY, SESSION_CLOSED
from shorekeeper.core.session.model import SessionMode, SessionStatus
from shorekeeper.core.skills.loader import SkillLoader
from shorekeeper.core.transport.socket_client import IpcError, SocketClient
from shorekeeper.core.workspace import WorkspaceInfo
from shorekeeper.tui import clipboard
from shorekeeper.tui.branding import ShoreKeeperBranding, Wordmark, render_portrait
from shorekeeper.tui.knowledge import CitationList, KnowledgeScreen
from shorekeeper.tui.ledger import RULE, RULE_NESTED, SYM, LedgerFrame, LedgerRow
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
from shorekeeper.tui.theme import (
    APP_CSS,
    COL_LEFT,
    COL_MAIN,
    COL_RIGHT,
    S_ADD,
    S_DIM,
    S_ERROR,
    S_LABEL,
    S_MOTION,
    S_STRUCT,
    S_WARN,
    SHOREKEEPER_THEME,
)
from shorekeeper.tui.widgets import (
    AnswerBlock,
    EventRow,
    SubagentBlock,
    ToolCall,
    ToolGroup,
    ToolRow,
    is_readonly,
)
from shorekeeper.tui.workbench import ChangesScreen, draft_path, save_draft

log = logging.getLogger(__name__)

LLMStreamBlock = AnswerBlock
ToolCallBlock = ToolRow

_WIDE_COLUMNS = 100
_STATUS_LABELS = {"active": "可继续", "waiting_for_input": "等待输入", "closed": "已结束"}
_HINTS_WIDE = (
    "^↑/^↓ 选会话 · ^p 项目 · ^o 会话 · ^k 知识库 · ^u/^d 滚动 · ^y 复制 · / 命令 · ^q 退出"
)
_HINTS_NARROW = "^p 项目 · ^o 会话 · ^k 知识 · / 命令 · ^q 退出"
_IGNORE_DIRS = {
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache", ".ruff_cache",
}
_MAX_FILE_CANDIDATES = 200


# 按最大字符数截断字符串并追加省略号
def _preview(text: str, limit: int) -> str:
    return text[:limit] + "…" if len(text) > limit else text


# 提取工具最适合展示的关键参数摘要
def _param_summary(tool_name: str, params: dict[str, Any], max_len: int = 72) -> str:
    keys_by_tool = {
        "read_file": ("path",),
        "write_file": ("path",),
        "list_dir": ("path", "max_depth"),
        "bash": ("command",),
        "note_save": ("content",),
    }
    keys = keys_by_tool.get(tool_name, ())
    parts = [f"{key}={params[key]!r}" for key in keys if key in params]
    if not parts:
        parts = [f"{key}={value!r}" for key, value in list(params.items())[:2]]
    return _preview(", ".join(parts), max_len)


# 枚举工作区内的相对路径供 @ 文件补全使用
def _scan_workspace_files(root: Path) -> list[str]:
    if not root.exists() or not root.is_dir():
        return []
    found: list[str] = []
    for current, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in _IGNORE_DIRS and not d.startswith("."))
        rel_dir = Path(current).relative_to(root)
        for filename in sorted(files):
            if filename.startswith("."):
                continue
            rel = (rel_dir / filename).as_posix() if rel_dir != Path(".") else filename
            found.append(rel)
            if len(found) >= _MAX_FILE_CANDIDATES:
                return found
    return found


class SlashCompleteWidget(Static):
    can_focus = False

    class Selected(Message):
        # 携带补全模式（slash 或 file）与选中值
        def __init__(self, mode: Literal["slash", "file"], value: str) -> None:
            self.mode = mode
            self.value = value
            self.skill_name = value
            super().__init__()

    # 初始化斜杠命令或 @ 文件补全弹窗
    def __init__(
        self,
        items: list[tuple[str, str]],
        *,
        mode: Literal["slash", "file"] = "slash",
    ) -> None:
        super().__init__("")
        self._mode: Literal["slash", "file"] = mode
        self._all_items = items
        self._filtered: list[tuple[str, str]] = list(items)
        self._cursor = 0

    # 返回当前弹窗模式
    @property
    def mode(self) -> Literal["slash", "file"]:
        return self._mode

    # 按输入前缀筛选候选并重绘
    def set_query(self, query: str) -> None:
        q = query.lower()
        self._filtered = [
            (name, desc)
            for name, desc in self._all_items
            if not q or q in name.lower() or q in desc.lower()
        ]
        self._cursor = min(self._cursor, max(0, len(self._filtered) - 1))
        if self.is_attached:
            self._redraw()

    # 向上移动候选高亮项
    def move_up(self) -> None:
        if self._filtered:
            self._cursor = (self._cursor - 1) % len(self._filtered)
            self._redraw()

    # 向下移动候选高亮项
    def move_down(self) -> None:
        if self._filtered:
            self._cursor = (self._cursor + 1) % len(self._filtered)
            self._redraw()

    # 确认当前高亮项并发布 Selected 消息
    def select_current(self) -> None:
        if self._filtered:
            self.post_message(self.Selected(self._mode, self._filtered[self._cursor][0]))

    # 检查是否存在可选条目
    def has_selection(self) -> bool:
        return len(self._filtered) > 0

    # 挂载后立即绘制候选列表
    def on_mount(self) -> None:
        self._redraw()

    # 绘制最多 5 条可见候选项与快捷键提示
    def _redraw(self) -> None:
        if not self._filtered:
            hint = "无匹配命令" if self._mode == "slash" else "无匹配文件"
            self.update(f"[dim]  {hint}[/dim]")
            return
        prefix = "/" if self._mode == "slash" else "@"
        lines: list[str] = []
        start = max(0, self._cursor - 2)
        for idx, (name, desc) in enumerate(self._filtered[start : start + 5], start=start):
            desc_part = f"  [dim]{escape(desc)}[/dim]" if desc else ""
            if idx == self._cursor:
                lines.append(f"  [bold #8CE8FF]▸ {prefix}{escape(name)}[/]{desc_part}")
            else:
                lines.append(f"    [#74A3E8]{prefix}{escape(name)}[/]{desc_part}")
        lines.append("[dim]  ↑↓ 选择 · Tab/Enter 确认 · Esc 关闭[/dim]")
        self.update("\n".join(lines))


class ChatTextArea(TextArea):
    session_id: str | None = None

    class Submitted(Message):
        # 携带提交时的会话 ID 与文本内容
        def __init__(self, area: ChatTextArea) -> None:
            self.text_area = area
            self.value = area.text
            self.session_id = area.session_id
            super().__init__()

    class SlashChanged(Message):
        # 通知宿主更新或关闭 / 命令补全
        def __init__(self, query: str | None) -> None:
            self.query = query
            super().__init__()

    class MentionChanged(Message):
        # 通知宿主更新或关闭 @ 文件补全
        def __init__(self, query: str | None) -> None:
            self.query = query
            super().__init__()

    # 计算当前光标所在行的 @ 文件引用片段（返回起始列与查询串）
    def _mention_span(self) -> tuple[int, int, int, str] | None:
        row, col = self.cursor_location
        lines = self.text.splitlines()
        line_text = lines[row] if 0 <= row < len(lines) else ""
        before = line_text[:col]
        if not before:
            return None
        last_space = before.rfind(" ")
        token_start = last_space + 1
        token = before[token_start:]
        if token.startswith("@"):
            return row, token_start, col, token[1:]
        return None

    # 检测输入开头的 / 命令与光标位置的 @ 文件引用
    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        text = self.text
        if text.startswith("/") and " " not in text and "\n" not in text:
            self.post_message(ChatTextArea.SlashChanged(query=text[1:]))
            return
        self.post_message(ChatTextArea.SlashChanged(query=None))

        span = self._mention_span()
        if span is not None:
            self.post_message(ChatTextArea.MentionChanged(query=span[3]))
            return
        self.post_message(ChatTextArea.MentionChanged(query=None))

    # Enter 发送消息或确认补全；Shift/Alt/Super+Enter 与 Ctrl+J 换行；左栏选会话时直通 Enter/Esc
    async def _on_key(self, event: events.Key) -> None:
        key = event.key
        sessions_panel = getattr(self.app, "p_sessions", None)
        if sessions_panel is not None and getattr(sessions_panel, "picking", False):
            if key in ("enter", "escape"):
                event.stop()
                event.prevent_default()
                app_confirm = getattr(self.app, "_handle_session_pick_key", None)
                if callable(app_confirm):
                    app_confirm(key)
                return

        popup: SlashCompleteWidget | None = None
        try:
            popup = self.app.query_one(SlashCompleteWidget)
        except NoMatches:
            popup = None

        if key == "enter":
            event.stop()
            event.prevent_default()
            if popup is not None and popup.has_selection():
                popup.select_current()
                return
            if not self.disabled and not self.read_only:
                if self.text.strip():
                    self.post_message(self.Submitted(self))
                else:
                    self.post_message(self.Submitted(self))
            return
        if key in ("alt+enter", "shift+enter", "ctrl+j", "super+enter"):
            event.stop()
            event.prevent_default()
            if not self.read_only:
                self.insert("\n")
            return
        if popup is not None:
            if key == "up":
                event.stop()
                event.prevent_default()
                popup.move_up()
                return
            if key == "down":
                event.stop()
                event.prevent_default()
                popup.move_down()
                return
            if key == "tab":
                event.stop()
                event.prevent_default()
                popup.select_current()
                return
            if key == "escape":
                event.stop()
                event.prevent_default()
                self.post_message(ChatTextArea.SlashChanged(query=None))
                self.post_message(ChatTextArea.MentionChanged(query=None))
                return
        await super()._on_key(event)


class WorkspaceRegisterScreen(ModalScreen[WorkspaceInfo | None]):
    BINDINGS = [Binding("escape", "cancel", "取消")]
    DEFAULT_CSS = """
    WorkspaceRegisterScreen { align: center middle; }
    #workspace-form {
        width: 90%;
        max-width: 72;
        height: auto;
        padding: 1 2;
        border: round #6CC4DC;
        background: #0B1018;
    }
    #workspace-form Input { margin: 1 0 0 0; }
    #workspace-form Horizontal { height: auto; margin: 1 0 0 0; }
    #workspace-form Button { margin-right: 1; }
    #workspace-feedback { height: auto; color: #E88294; }
    """

    # 保存登记项目使用的后台连接
    def __init__(self, client: SocketClient) -> None:
        super().__init__()
        self._client = client

    # 挂载项目名称与目录路径输入表单
    def compose(self) -> ComposeResult:
        with Vertical(id="workspace-form"):
            yield Label("登记项目")
            yield Input(placeholder="项目名称", id="workspace-name")
            yield Input(placeholder="已有工作区的绝对路径", id="workspace-root")
            yield Static(id="workspace-feedback", markup=False)
            with Horizontal():
                yield Button("登记", variant="primary", id="workspace-submit")
                yield Button("取消", id="workspace-cancel")

    # 挂载后聚焦项目名称输入框
    def on_mount(self) -> None:
        self.query_one("#workspace-name", Input).focus()

    # 按 Esc 或取消关闭弹层
    def action_cancel(self) -> None:
        self.dismiss(None)

    # 在名称栏按回车跳到路径栏，在路径栏按回车提交
    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "workspace-name":
            self.query_one("#workspace-root", Input).focus()
        else:
            await self._register()

    # 响应登记与取消按钮
    async def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "workspace-submit":
            await self._register()
        else:
            self.action_cancel()

    # 提交工作区登记请求并返回新项目信息
    async def _register(self) -> None:
        name = self.query_one("#workspace-name", Input).value.strip()
        root = self.query_one("#workspace-root", Input).value.strip()
        feedback = self.query_one("#workspace-feedback", Static)
        if not name or not root:
            feedback.update("请输入项目名称和工作区路径。")
            return
        submit = self.query_one("#workspace-submit", Button)
        submit.disabled = True
        try:
            root = str(Path(root).expanduser().resolve())
            result = WorkspaceRegisterResult.model_validate(
                await self._client.send_command("workspace.register", {"name": name, "root": root})
            )
        except (IpcError, OSError, ValueError) as exc:
            feedback.update(f"登记项目失败。{exc}")
            submit.disabled = False
        else:
            self.dismiss(result.workspace)


class WorkspacePickerScreen(ModalScreen[str | None]):
    BINDINGS = [Binding("escape", "cancel", "关闭")]
    DEFAULT_CSS = """
    WorkspacePickerScreen { align: center middle; }
    #picker-dialog {
        width: 88%;
        max-width: 78;
        height: 75%;
        max-height: 24;
        padding: 1 2;
        border: round #7F92D6;
        background: #0B1018;
    }
    #picker-title { height: 1; text-style: bold; color: #E6F1FA; margin-bottom: 1; }
    #session-list { height: 1fr; }
    #session-status { height: auto; color: #6F87A6; margin-top: 1; }
    """

    # 初始化项目选择弹层，支持普通切换或绑定未归属会话
    def __init__(
        self,
        workspaces: list[WorkspaceInfo],
        *,
        binding_session: bool = False,
        error: str | None = None,
    ) -> None:
        super().__init__()
        self._workspaces = workspaces
        self._binding_session = binding_session
        self._error = error

    # 挂载项目列表与键盘操作提示
    def compose(self) -> ComposeResult:
        title = "将当前会话归入项目" if self._binding_session else "选择或登记项目"
        hint = (
            self._error
            if self._error
            else "↑↓ 选择 · Enter 确认 · Esc 关闭"
        )
        with Vertical(id="picker-dialog"):
            yield Static(title, id="picker-title", markup=False)
            yield OptionList(id="session-list")
            yield Static(hint, id="session-status", markup=False)

    # 填充项目选项并将焦点交给列表
    def on_mount(self) -> None:
        picker = self.query_one("#session-list", OptionList)
        picker.add_option(Option("＋ 登记项目", id="workspace-register"))
        if not self._binding_session:
            picker.add_option(Option("未归属会话", id="workspace-legacy"))
        for workspace in self._workspaces:
            label = Text(f"{workspace.name}\n{workspace.root}")
            picker.add_option(Option(label, id=workspace.workspace_id))
        picker.highlighted = 0
        picker.focus()

    # 按 Esc 取消选择
    def action_cancel(self) -> None:
        self.dismiss(None)

    # 选中任一项时返回其 ID
    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.dismiss(event.option_id)


class SessionPickerScreen(ModalScreen[str | tuple[str, str] | None]):
    BINDINGS = [Binding("escape", "cancel", "关闭")]
    DEFAULT_CSS = """
    SessionPickerScreen { align: center middle; }
    #picker-dialog {
        width: 88%;
        max-width: 82;
        height: 78%;
        max-height: 26;
        padding: 1 2;
        border: round #6CC4DC;
        background: #0B1018;
    }
    #picker-title { height: 1; text-style: bold; color: #E6F1FA; margin-bottom: 1; }
    #session-list { height: 1fr; }
    #session-actions { height: auto; }
    #session-actions Button { min-width: 13; margin-right: 1; }
    #session-status { height: auto; color: #6F87A6; margin-top: 1; }
    """

    # 初始化会话选择弹层，展示当前工作区下的历史会话
    def __init__(
        self,
        sessions: list[SessionListItem],
        *,
        scope_label: str,
        error: str | None = None,
    ) -> None:
        super().__init__()
        self._sessions = sessions
        self._scope_label = scope_label
        self._error = error

    # 挂载会话列表与提示语
    def compose(self) -> ComposeResult:
        hint = self._error or f"{self._scope_label} · ↑↓ 选择会话 · Enter 打开 · Esc 关闭"
        with Vertical(id="picker-dialog"):
            yield Static(f"会话列表 · {self._scope_label}", id="picker-title", markup=False)
            yield OptionList(id="session-list")
            with Horizontal(id="session-actions"):
                yield Button("查找历史", id="session-search-history", disabled=True)
                yield Button("会话笔记", id="session-view-notes", disabled=True)
            yield Static(hint, id="session-status", markup=False)

    # 填充新建会话与历史会话条目
    def on_mount(self) -> None:
        picker = self.query_one("#session-list", OptionList)
        picker.add_option(Option("＋ 新建会话", id="new"))
        for session in self._sessions:
            title = " ".join(session.title.split()) or session.session_id
            state = "运行中" if session.busy else _STATUS_LABELS[session.status]
            if session.mode == "one_shot":
                state = f"一次性运行 · {state}"
            stamp = datetime.fromisoformat(session.updated_at).astimezone()
            label = Text(f"{title}\n{stamp:%Y-%m-%d %H:%M} · {state}")
            picker.add_option(Option(label, id=session.session_id))
        picker.highlighted = 0
        picker.focus()

    # 关闭会话选择弹层
    def action_cancel(self) -> None:
        self.dismiss(None)

    # 返回用户选择的会话 ID 或 new
    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.dismiss(event.option_id)

    # 仅历史会话提供查找和笔记操作。
    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        for selector in ("#session-search-history", "#session-view-notes"):
            self.query_one(selector, Button).disabled = event.option_id == "new"

    # 将选中会话交给工作台打开相应工具。
    def on_button_pressed(self, event: Button.Pressed) -> None:
        listing = self.query_one("#session-list", OptionList)
        if listing.highlighted is None:
            return
        session_id = listing.get_option_at_index(listing.highlighted).id
        if self.is_active and session_id and session_id != "new":
            action = "history" if event.button.id == "session-search-history" else "notes"
            self.dismiss((action, session_id))


class ShoreKeeperTuiApp(App[None]):
    TITLE = "ShoreKeeper"
    CSS = APP_CSS
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [
        Binding("ctrl+q", "quit", "退出", priority=True),
        Binding("ctrl+p", "show_workspaces", "项目", priority=True),
        Binding("ctrl+o", "show_sessions", "会话列表", priority=True),
        Binding("ctrl+b", "bind_workspace", "归入项目", priority=True),
        Binding("ctrl+k", "show_knowledge", "记忆与知识库", priority=True),
        Binding("ctrl+e", "close_session", "结束会话", priority=True),
        Binding("ctrl+r", "reopen_session", "继续此会话", priority=True),
        Binding("ctrl+x", "cancel_run", "中断运行", priority=True),
        Binding("ctrl+y", "copy_answer", "复制回答", priority=True),
        Binding("ctrl+up", "session_prev", "上一会话", priority=True),
        Binding("ctrl+down", "session_next", "下一会话", priority=True),
        Binding("ctrl+u", "scroll_up", "上滚内容", priority=True),
        Binding("ctrl+d", "scroll_down", "下滚内容", priority=True),
        Binding("f4", "focus_approval", "审批", priority=True),
        Binding("shift+tab", "cycle_mode", "权限模式", priority=True),
        Binding("f2", "toggle_panels", "侧栏", priority=True),
        Binding("f3", "changes", "变更", priority=True),
        Binding("ctrl+enter", "steer", "立即补充", priority=True),
        Binding("f6", "toggle_brand_animation", "字标流光", show=False),
    ]

    _COLUMNS: tuple[tuple[str, tuple[str, ...]], ...] = (
        (COL_LEFT, ("#p-status", "#p-sessions", "#p-memory")),
        (COL_MAIN, ("#content", "#input-panel")),
        (COL_RIGHT, ("#p-tasks", "#p-changes", "#p-mcp", "#p-skills")),
    )

    # 初始化终端工作台状态、侧栏面板与对话追踪表
    def __init__(
        self,
        host: str,
        port: int,
        replay_run_id: str | None = None,
        *,
        static_art: bool = False,
        startup_root: Path | None = None,
    ) -> None:
        super().__init__()
        self._host = host
        self._port = port
        self._replay_run_id = replay_run_id
        self._static_art = static_art
        self._startup_root = startup_root
        self._initial_project = startup_root is not None
        self._panels = startup_root is None
        self._approval_modes: dict[str, str] = {}
        self._queue: dict[str, list[str]] = {}
        self._sending: set[str] = set()
        self._stopped: set[str] = set()
        self._active_run = ""
        self._active_message = ""
        self._configured = True
        self._cost_known = True

        self.p_status = StatusPanel()
        self.p_sessions = SessionsPanel()
        self.p_memory = MemoryProgressPanel()
        self.p_tasks = TasksPanel()
        self.p_changes = ChangesPanel()
        self.p_mcp = McpPanel()
        self.p_skills = SkillsPanel()
        self.approval = ApprovalPane()

        self._client: SocketClient | None = None
        self._state = "connecting"
        self._model = ""
        self._run_start: float | None = None
        self._flash_msg: str | None = None
        self._memory_status_wake = asyncio.Event()
        self._memory_status_context: tuple[SocketClient, str | None, str | None] | None = None
        self._memory_change_cursors: dict[str, Any] = {}
        self._scope_label = ""

        self._workspace: WorkspaceInfo | None = None
        self._workspaces: list[WorkspaceInfo] = []
        self._session_id: str | None = None
        self._session_mode: SessionMode | None = None
        self._session_status: SessionStatus | None = None
        self._session_rows: list[SessionListItem] = []
        self._drafts: dict[str, str] = {}
        self._run_sessions: dict[str, str] = {}
        self._opening_events: list[dict[str, Any]] | None = None
        self._receiving_replay = False
        self._busy = False
        self._last_context_pct: float | None = None
        self._session_cost_usd = 0.0
        self._resume_session_id: str | None = None

        self._current_llm: AnswerBlock | None = None
        self._tool_groups: dict[int, tuple[ToolGroup, float]] = {}
        self._pending_tools: dict[str, tuple[ToolCall, ToolGroup | ToolRow]] = {}
        self._pending_tool_blocks: dict[str, ToolRow] = {}
        self._pending_permissions: dict[str, dict[str, Any]] = {}
        self._subagent_blocks: dict[str, SubagentBlock] = {}
        self._subagent_start_times: dict[str, float] = {}
        self._last_answer = ""
        self._transcript: list[str] = []
        self._slash_items: list[tuple[str, str]] = []
        self._file_items: list[tuple[str, str]] = []

    # 挂载三栏工作台、审批区、常驻输入框与自定义底栏
    def compose(self) -> ComposeResult:
        with Horizontal(id="body", classes="compact"):
            with Vertical(id="side"):
                yield self.p_status
                yield self.p_sessions
                yield self.p_memory
            with Vertical(id="main"):
                yield Static("ShoreKeeper · 连接中", id="compact-bar", markup=False)
                with Vertical(id="content", classes="panel"):
                    yield VerticalScroll(id="log-view")
                    yield self.approval
                yield Static("", id="controls", markup=False)
                with Vertical(id="input-panel", classes="panel"):
                    yield ChatTextArea(
                        id="prompt",
                        show_line_numbers=False,
                        placeholder="输入任务回车发送 · / 命令 · @ 引用文件 · Shift+Enter 换行",
                    )
            with Vertical(id="aside"):
                yield self.p_tasks
                yield self.p_changes
                yield self.p_mcp
                yield self.p_skills
        yield Static("", id="hints")

    # 注册守岸人主题、着色三栏边框、挂载欢迎页并启动连接协程
    def on_mount(self) -> None:
        self.register_theme(SHOREKEEPER_THEME)
        self.theme = "shorekeeper"
        content = self.query_one("#content", Vertical)
        content.border_title = "内容"
        content.border_subtitle = f"v{shorekeeper.__version__}"
        self.query_one("#input-panel", Vertical).border_title = "›"
        self._paint_borders()
        self._apply_width(self.size.width)

        self.p_tasks.refresh_view()
        self.p_changes.refresh_view()
        self.p_mcp.refresh_view()
        self.p_skills.refresh_view()
        self.p_sessions.refresh_view()
        self.p_memory.refresh_view()
        self._slash_items = self._build_slash_items()
        self._refresh_file_items()
        self._mount_splash()

        prompt = self.query_one("#prompt", ChatTextArea)
        prompt.disabled = True
        self._refresh_chrome()
        self.run_worker(self._socket_loop(), exclusive=True, name="socket")
        self.run_worker(self._poll_memory_summary(), name="memory_summary")
        self.set_interval(1.0, self._tick)

    # 按左中右三栏为边框和标题赋予语义色
    def _paint_borders(self) -> None:
        for color, selectors in self._COLUMNS:
            for selector in selectors:
                node = self.query_one(selector)
                node.styles.border = ("round", color)
                node.styles.border_title_color = color
                node.styles.border_subtitle_color = color

    # 宽屏展示三栏，窄屏折叠两侧栏并显示顶部紧凑状态条
    def _apply_width(self, width: int) -> None:
        self.query_one("#body", Horizontal).set_class(width < _WIDE_COLUMNS, "compact")
        self.query_one("#body", Horizontal).set_class(not self._panels, "focus-mode")
        self._update_controls()
        self._refresh_hints(width)

    # 终端缩放时同步切换布局与底部提示栏
    def on_resize(self, event: events.Resize) -> None:
        self._apply_width(event.size.width)

    # 每秒刷新运行中计时器
    def _tick(self) -> None:
        if self._state == "running" and self._run_start is not None:
            self._refresh_chrome()

    # 刷新左侧状态面板、顶部紧凑条和底部快捷键契约栏
    def _refresh_chrome(self) -> None:
        workspace_name = self._workspace.name if self._workspace is not None else "未归属会话"
        elapsed = (
            int(time.monotonic() - self._run_start)
            if self._state == "running" and self._run_start is not None
            else None
        )
        if self.p_status.is_mounted:
            self.p_status.render_status(
                workspace=workspace_name,
                model=self._model,
                state=self._state,
                elapsed_s=elapsed,
                flash=self._flash_msg,
            )
        try:
            compact = self.query_one("#compact-bar", Static)
        except NoMatches:
            return
        state_text = f"运行中 {elapsed}s" if elapsed is not None else self._state_label()
        session_part = f" · {self._session_id[:8]}" if self._session_id else ""
        pct_part = f" · 上下文 {self._context_label()}"
        summary = f"{workspace_name} · {self._model} · {state_text}{session_part}{pct_part}"
        if self._session_id and self._scope_label:
            summary += f" · 读取 {self._scope_label}"
        if self._workspace and not self._session_id:
            summary = f"{self._workspace.root} · {self._model} · 默认仅项目资料"
        if not self._configured:
            summary = f"{self._model} · 缺少密钥 · 运行 sk init 配置后重启后台"
        compact.update(self._flash_msg or summary)
        self._update_controls()
        self._refresh_hints()

    # 统一顶部、底栏和关于页的占用率显示。
    def _context_label(self) -> str:
        return "待统计" if self._last_context_pct is None else f"{self._last_context_pct:.0%}"

    # 新对话的模式和草稿只属于当前项目，已有会话分别保存。
    def _view_key(self) -> str:
        return self._session_id or (self._workspace.workspace_id if self._workspace else "home")

    # 展示可点击的常用操作，运行期间优先显示补充与停止。
    def _update_controls(self) -> None:
        if not self.query("#controls"):
            return
        bar = Text()
        mode = self._approval_modes.get(self._view_key(), "default")

        # 通过 Rich 元数据传递动作，标题和用户输入始终按纯文本显示。
        def link(label: str, action: str, *, bold: bool = False) -> None:
            bar.append(label, style=Style(bold=bold, meta={"@click": f"app.{action}"}))

        if self._busy:
            count = len(self._queue.get(self._session_id or "", []))
            bar.append(f"回车排队 ({count})   ", style=S_LABEL)
            link("立即补充", "steer", bold=True)
            link("   停止", "cancel_run", bold=True)
        else:
            names = {"default": "逐项审批", "edit": "项目自动编辑", "read_only": "只读"}
            link(names[mode], "cycle_mode", bold=True)
            link("   项目", "show_workspaces")
            link("   会话", "show_sessions")
            link("   新建", "new_chat")
            if self._session_status == "closed":
                link("   继续", "reopen_session")
            link("   记忆", "show_knowledge")
        link("   变更", "changes")
        if self.size.width >= _WIDE_COLUMNS:
            link("   侧栏", "toggle_panels")
        if not self._session_id and not self._busy:
            recent = next((s for s in self._session_rows if s.mode == "chat"), None)
            if recent:
                title = " ".join(recent.title.split()) or recent.session_id
                link(f"\n继续最近 · {title[:32]}", "latest", bold=True)
        self.query_one("#controls", Static).update(bar)

    # 切换辅助面板，窄屏仍保留对话空间。
    def action_toggle_panels(self) -> None:
        self._panels = not self._panels
        self._apply_width(self.size.width)

    # 权限只允许在空闲状态改变，自动编辑必须已选择项目。
    def action_cycle_mode(self) -> None:
        if self._busy or self.screen is not self.screen_stack[0]:
            return
        modes = ["default", "read_only"]
        if self._workspace:
            modes.append("edit")
        key = self._view_key()
        index = modes.index(self._approval_modes.get(key, "default"))
        self._approval_modes[key] = modes[(index + 1) % len(modes)]
        self._update_controls()

    # 打开当前项目最近的聊天。
    async def action_latest(self) -> None:
        recent = next((s for s in self._session_rows if s.mode == "chat"), None)
        if recent:
            await self._handle_session_choice(recent.session_id)
        else:
            await self.action_show_sessions()

    # 使用当前项目创建独立对话。
    async def action_new_chat(self) -> None:
        await self._handle_session_choice("new")

    # 获取最新一轮的可恢复文件差异。
    async def action_changes(self) -> None:
        client, sid = self._client, self._session_id
        if not client or not sid or self.screen is not self.screen_stack[0]:
            self._flash("请先打开会话")
            return
        try:
            result = await client.send_command(
                "session.control", {"session_id": sid, "action": "changes"},
            )
        except (IpcError, OSError) as exc:
            self._flash(str(exc))
            return
        if not result["changes"]:
            self._flash("本轮没有可撤销的文件写入")
            return

        # 仅对用户确认的那一轮提交撤销。
        async def undo(choice: tuple[str, str | None] | None) -> None:
            if not choice or not self._is_current_view(client, sid):
                return
            run_id, path = choice
            try:
                await client.send_command("session.control", {
                    "session_id": sid, "action": "undo", "run_id": run_id, "path": path,
                })
            except (IpcError, OSError) as exc:
                self._flash(str(exc))
                return
            if self._is_current_view(client, sid):
                if path:
                    self.p_changes.files.pop(path, None)
                    self.p_changes.refresh_view()
                else:
                    self.p_changes.clear()
                self._append_event(SYM["done"], Text(f"已撤销 {path or '本轮文件写入'}"))

        if self._is_current_view(client, sid):
            self.push_screen(ChangesScreen(result["run_id"], result["changes"], self._busy), undo)

    # 发送当前草稿作为本轮补充，不改变已完成的操作。
    async def action_steer(self) -> None:
        prompt, client, sid = self._prompt(), self._client, self._session_id
        if not prompt or not client or not sid or not self._busy or not prompt.text.strip():
            self._flash("运行时输入需要补充的内容")
            return
        text = prompt.text
        try:
            await client.send_command("session.control", {
                "session_id": sid, "action": "steer", "run_id": self._active_run, "content": text,
            })
        except (IpcError, OSError) as exc:
            self._flash(str(exc))
            return
        if self._is_current_view(client, sid):
            if prompt.text == text:
                prompt.text = ""
            self._echo_user(f"补充 · {text}")

    # 返回当前状态的中文标签
    def _state_label(self) -> str:
        return {
            "connecting": "连接中",
            "disconnected": "连接断开",
            "ready": "就绪",
            "running": "运行中",
            "approval": "等待审批",
            "closed": "已结束",
            "read only": "只读历史",
            "replay": "回放",
            "failed": "执行失败",
        }.get(self._state, self._state)

    # 更新底部单行快捷键与上下文占比条
    def _refresh_hints(self, width: int | None = None) -> None:
        try:
            hints = self.query_one("#hints", Static)
        except NoMatches:
            return
        narrow = (width if width is not None else self.size.width) < _WIDE_COLUMNS
        base = _HINTS_NARROW if narrow else _HINTS_WIDE
        pct = self._last_context_pct or 0
        bar = "▓" if pct >= 0.85 else ("▒" if pct >= 0.60 else "░")
        line = Text(base, style=S_STRUCT, no_wrap=True, overflow="ellipsis")
        line.append(
            f"   {bar} {self._context_label()}",
            style=S_WARN if pct >= 0.6 else S_STRUCT,
        )
        hints.update(line)

    # 在状态面板短暂闪现操作反馈
    def _flash(self, message: str) -> None:
        self._flash_msg = message
        self._refresh_chrome()
        self.set_timer(2.5, self._clear_flash)

    # 清除临时状态闪现
    def _clear_flash(self) -> None:
        self._flash_msg = None
        self._refresh_chrome()

    # 在空会话的内容区挂载高清守岸人欢迎页
    def _mount_splash(self) -> None:
        view = self.query_one("#log-view", VerticalScroll)
        if not view.query(ShoreKeeperBranding):
            view.mount(ShoreKeeperBranding(static_art=self._static_art, id="start-brand"))

    # 有真实内容进入对话流时移除欢迎页
    def _clear_splash(self) -> None:
        for brand in self.query_one("#log-view", VerticalScroll).query(ShoreKeeperBranding):
            brand.remove()

    # 按 F6 切换当前可见欢迎页的字标流光动效
    def action_toggle_brand_animation(self) -> None:
        for brand in self.query(ShoreKeeperBranding):
            if brand.display and brand.visible:
                brand.toggle_animation()
                return

    # 按 F4 将焦点切回审批面板
    def action_focus_approval(self) -> None:
        if self.approval.has_class("-open"):
            self.approval.focus()

    # 构建 / 斜杠命令候选清单（内建命令 + Skills）
    def _build_slash_items(self) -> list[tuple[str, str]]:
        items: list[tuple[str, str]] = [
            ("workspace", "切换或登记项目 (^p)"),
            ("resume", "选择历史会话 (^o)"),
            ("new", "开启新会话"),
            ("clear", "清空并开启新会话"),
            ("knowledge", "打开记忆与知识库 (^k)"),
            ("compact", "压缩当前上下文"),
            ("about", "查看角色、模型与会话信息"),
            ("mcp", "查看已连接的 MCP 服务"),
            ("help", "列出所有可用命令"),
        ]
        if self._session_id is not None:
            items.insert(5, ("notes", "查看当前会话笔记"))
        workspace_root = Path(self._workspace.root) if self._workspace is not None else None
        try:
            loader = SkillLoader(workspace_root=workspace_root)
            for skill in loader.list_all_skills():
                desc = skill.description.splitlines()[0] if skill.description else ""
                items.append((skill.name, _preview(desc, 56)))
        except Exception:
            pass
        return items

    # 刷新当前工作区可供 @ 引用的文件路径列表
    def _refresh_file_items(self) -> None:
        root = Path(self._workspace.root) if self._workspace is not None else Path.cwd()
        self._file_items = [(rel, "文件") for rel in _scan_workspace_files(root)]

    # 判断当前输入框是否可发送消息（包括未建会话时自动建会话）
    def _can_send(self) -> bool:
        if (
            self._client is None
            or self._receiving_replay
            or self._busy
            or self._pending_permissions
        ):
            return False
        if self._session_id is None:
            return True
        return self._session_mode == "chat" and self._session_status != "closed"

    # 根据当前状态同步输入框可用性、边框标题和状态栏
    def _refresh_chat(self) -> None:
        prompt = self._prompt()
        if prompt is None:
            return
        can_send = self._can_send()
        prompt.session_id = self._session_id
        editable = can_send or (
            self._busy and self._client is not None and not self._pending_permissions
            and self._session_mode == "chat" and not self._receiving_replay
        )
        prompt.disabled = not editable
        prompt.read_only = not editable
        if not can_send:
            self._remove_popup()

        input_panel = self.query_one("#input-panel", Vertical)
        if self._client is None:
            self._state = "disconnected"
            input_panel.border_title = "› 后台未连接"
        elif self._receiving_replay:
            self._state = "replay"
            input_panel.border_title = "› 回放模式"
        elif self._session_mode == "one_shot":
            self._state = "read only"
            input_panel.border_title = "› 一次性运行 · 只读历史"
        elif self._session_status == "closed":
            self._state = "closed"
            input_panel.border_title = "› 会话已结束 · Ctrl+R 继续"
        elif self._pending_permissions:
            self._state = "approval"
            input_panel.border_title = "› 等待审批 · 草稿已保留"
        elif self._busy:
            self._state = "running"
            input_panel.border_title = "› 运行中 · 回车排队 · Ctrl+Enter 补充 · Ctrl+X 停止"
        else:
            self._state = "ready"
            input_panel.border_title = "›"

        self._refresh_chrome()
        if (
            editable
            and self.screen is self.screen_stack[0]
            and not isinstance(self.focused, CitationList)
        ):
            prompt.focus()

    # 移除当前挂载的命令或文件补全弹窗
    def _remove_popup(self) -> None:
        try:
            self.query_one(SlashCompleteWidget).remove()
        except NoMatches:
            pass

    # 响应 / 输入前缀变化，展示或隐藏命令补全弹窗
    def on_chat_text_area_slash_changed(self, event: ChatTextArea.SlashChanged) -> None:
        if event.query is None or not self._can_send():
            try:
                popup = self.query_one(SlashCompleteWidget)
                if popup.mode == "slash":
                    popup.remove()
            except NoMatches:
                pass
            return
        self._show_popup("slash", self._slash_items, event.query)

    # 响应 @ 输入前缀变化，展示或隐藏工作区文件补全弹窗
    def on_chat_text_area_mention_changed(self, event: ChatTextArea.MentionChanged) -> None:
        if event.query is None or not self._can_send() or not self._file_items:
            try:
                popup = self.query_one(SlashCompleteWidget)
                if popup.mode == "file":
                    popup.remove()
            except NoMatches:
                pass
            return
        self._show_popup("file", self._file_items, event.query)

    # 挂载或刷新补全弹窗到输入面板上方
    def _show_popup(
        self,
        mode: Literal["slash", "file"],
        items: list[tuple[str, str]],
        query: str,
    ) -> None:
        try:
            popup = self.query_one(SlashCompleteWidget)
            if popup.mode != mode:
                popup.remove()
                raise NoMatches
            popup.set_query(query)
        except NoMatches:
            popup = SlashCompleteWidget(items, mode=mode)
            self.query_one("#main", Vertical).mount(popup, before="#input-panel")
            popup.set_query(query)

    # 将选中的命令或文件路径填回输入框（按当前行光标位置精确替换 @ 片段）
    def on_slash_complete_widget_selected(self, event: SlashCompleteWidget.Selected) -> None:
        prompt = self._prompt()
        if prompt is not None and self._can_send():
            if event.mode == "slash":
                prompt.text = f"/{event.value} "
                prompt.move_cursor(prompt.document.end)
            else:
                span = prompt._mention_span()
                if span is not None:
                    row, start_col, col, _ = span
                    prompt.replace(f"@{event.value} ", (row, start_col), (row, col))
                else:
                    head, sep, _ = prompt.text.rpartition(" ")
                    prefix = f"{head} " if sep else ""
                    prompt.text = f"{prefix}@{event.value} "
                    prompt.move_cursor(prompt.document.end)
        self._remove_popup()

    # 响应左栏选会话的 Enter 确认或 Esc 取消
    def _handle_session_pick_key(self, key: str) -> None:
        if key == "escape":
            self.p_sessions.set_picking(False)
            return
        if key == "enter":
            target = self.p_sessions.current
            self.p_sessions.set_picking(False)
            if target is not None:
                self.run_worker(self._handle_session_choice(target.session_id), name="pick_session")

    # 拦截审批按键、运行中断 Esc 以及左栏会话快速选择键
    async def on_key(self, event: events.Key) -> None:
        if self.screen is not self.screen_stack[0]:
            return
        if self.approval.has_class("-open"):
            if event.key == "pageup":
                self.query_one("#approval-preview", VerticalScroll).scroll_page_up(animate=False)
                event.stop()
                return
            if event.key == "pagedown":
                self.query_one("#approval-preview", VerticalScroll).scroll_page_down(animate=False)
                event.stop()
                return
            if not isinstance(self.focused, (ToolRow, ToolGroup, SubagentBlock)):
                if self.approval.process_key(event.key):
                    event.stop()
                    return
        if self.p_sessions.picking and event.key in ("escape", "enter"):
            self._handle_session_pick_key(event.key)
            event.stop()
            return
        if event.key == "escape" and self._busy and not self.approval.has_class("-open"):
            try:
                self.query_one(SlashCompleteWidget)
            except NoMatches:
                await self.action_cancel_run()
                event.stop()

    # 打开项目切换与登记弹层
    async def action_show_workspaces(self) -> None:
        await self._open_workspace_picker(binding_session=False)

    # 将当前未归属会话归入已登记项目
    async def action_bind_workspace(self) -> None:
        if self._workspace is None and self._session_id is not None and not self._busy:
            await self._open_workspace_picker(binding_session=True)

    # 拉取最新项目列表并弹出项目选择器
    async def _open_workspace_picker(self, *, binding_session: bool) -> None:
        client = self._client
        if client is None or self.screen is not self.screen_stack[0]:
            return
        error: str | None = None
        try:
            result = WorkspaceListResult.model_validate(
                await client.send_command("workspace.list", {})
            )
            self._workspaces = result.workspaces
        except (IpcError, OSError, ValueError) as exc:
            error = f"读取项目列表失败。{exc}"
        # 接收项目弹层结果并启动后台切换任务
        def on_choice(choice: str | None) -> None:
            self.run_worker(
                self._handle_workspace_choice(choice, binding_session=binding_session),
                name="workspace_choice",
            )

        self.push_screen(
            WorkspacePickerScreen(
                self._workspaces, binding_session=binding_session, error=error,
            ),
            on_choice,
        )

    # 处理项目选择器返回的结果
    async def _handle_workspace_choice(
        self,
        choice: str | None,
        *,
        binding_session: bool,
    ) -> None:
        client = self._client
        if choice is None or client is None:
            return
        if choice == "workspace-register":
            # 接收新登记的项目并在后台切换或绑定
            def on_registered(ws: WorkspaceInfo | None) -> None:
                self.run_worker(
                    self._after_workspace_registered(ws, binding_session=binding_session),
                    name="workspace_registered",
                )

            self.push_screen(WorkspaceRegisterScreen(client), on_registered)
            return
        if choice == "workspace-legacy":
            self._workspace = None
            await self._reset_to_home()
            await self._refresh_sessions()
            self._refresh_file_items()
            self._slash_items = self._build_slash_items()
            self._refresh_chat()
            return
        target = next((ws for ws in self._workspaces if ws.workspace_id == choice), None)
        if target is None:
            return
        if binding_session and self._session_id is not None:
            session_id = self._session_id
            try:
                await client.send_command(
                    "session.bind_workspace",
                    {"session_id": session_id, "workspace_id": target.workspace_id},
                )
            except (IpcError, OSError) as exc:
                self._append_event(SYM["error"], Text(f"归入项目失败。{exc}", style=S_ERROR))
                return
            self._workspace = target
            self._refresh_file_items()
            self._slash_items = self._build_slash_items()
            await self._refresh_sessions()
            self._memory_status_wake.set()
            self._refresh_chat()
            self._flash(f"已归入 {target.name}")
            return

        self._workspace = target
        await self._reset_to_home()
        await self._refresh_sessions()
        self._refresh_file_items()
        self._slash_items = self._build_slash_items()
        self._memory_status_wake.set()
        self._refresh_chat()

    # 新项目登记成功后自动切入或绑定该项目
    async def _after_workspace_registered(
        self,
        workspace: WorkspaceInfo | None,
        *,
        binding_session: bool,
    ) -> None:
        if workspace is None:
            return
        self._workspaces.append(workspace)
        await self._handle_workspace_choice(workspace.workspace_id, binding_session=binding_session)

    # 打开会话选择弹层
    async def action_show_sessions(self) -> None:
        client = self._client
        if client is None or self.screen is not self.screen_stack[0]:
            return
        error = await self._refresh_sessions()
        scope_label = self._workspace.name if self._workspace is not None else "未归属会话"
        # 接收会话弹层选择并在后台打开对应会话
        def on_session(choice: str | tuple[str, str] | None) -> None:
            if isinstance(choice, tuple):
                action, session_id = choice
                view: Literal["history", "notes"] = "history" if action == "history" else "notes"
                self._show_knowledge(initial_view=view, session_id=session_id)
            else:
                self.run_worker(self._handle_session_choice(choice), name="session_choice")

        self.push_screen(
            SessionPickerScreen(self._session_rows, scope_label=scope_label, error=error),
            on_session,
        )

    # 处理会话选择器或左侧栏选中的会话
    async def _handle_session_choice(self, session_id: str | None) -> None:
        client = self._client
        if session_id is None or client is None:
            return
        if session_id == "new":
            await self._start_new_session(client)
            return
        try:
            await self._open_session(client, session_id)
        except (IpcError, OSError, ValueError) as exc:
            self._append_event(SYM["error"], Text(f"打开会话失败。{exc}", style=S_ERROR))
            self._refresh_chat()

    # 响应左栏会话列表鼠标点击
    async def on_sessions_panel_session_selected(
        self, event: SessionsPanel.SessionSelected,
    ) -> None:
        if not self._receiving_replay and event.session_id != self._session_id:
            self.p_sessions.set_picking(False)
            await self._handle_session_choice(event.session_id)

    # 快捷键向上选择左栏历史会话
    def action_session_prev(self) -> None:
        if self.screen is self.screen_stack[0] and self.p_sessions.rows:
            self.p_sessions.set_picking(True)
            self.p_sessions.move(-1)

    # 快捷键向下选择左栏历史会话
    def action_session_next(self) -> None:
        if self.screen is self.screen_stack[0] and self.p_sessions.rows:
            self.p_sessions.set_picking(True)
            self.p_sessions.move(1)

    # 向上翻页滚动内容区
    def action_scroll_up(self) -> None:
        if self.screen is self.screen_stack[0]:
            self.query_one("#log-view", VerticalScroll).scroll_page_up(animate=False)

    # 向下翻页滚动内容区
    def action_scroll_down(self) -> None:
        if self.screen is self.screen_stack[0]:
            self.query_one("#log-view", VerticalScroll).scroll_page_down(animate=False)

    # 复制最后一条助手回答到系统剪贴板或通过 OSC 52 发送
    def action_copy_answer(self) -> None:
        if not self._last_answer:
            self._flash("没有可复制的回答")
            return
        self._copy_to_clipboard(self._last_answer, f"已复制 {len(self._last_answer)} 字")

    # 执行系统剪贴板写入并在不可用时回退 OSC 52
    def _copy_to_clipboard(self, text: str, ok_msg: str) -> None:
        try:
            used = clipboard.copy_text(text)
        except Exception as exc:
            self._flash(f"复制失败: {exc}")
            return
        if used is None:
            self.copy_to_clipboard(text)
            self._flash("已发送 OSC 52")
        else:
            self._flash(ok_msg)

    # 打开记忆与知识库管理弹窗
    def action_show_knowledge(self) -> None:
        self._show_knowledge()

    # 按指定初始视图或来源引用打开知识库弹窗
    def _show_knowledge(
        self,
        citation: dict[str, Any] | None = None,
        *,
        initial_view: Literal["memories", "notes", "history"] = "memories",
        session_id: str | None = None,
    ) -> None:
        if self._client is not None and self.screen is self.screen_stack[0]:
            # 关闭知识库后刷新侧栏记忆授权摘要
            def on_closed(_: None) -> None:
                self._memory_status_wake.set()

            self.push_screen(
                KnowledgeScreen(
                    self._client,
                    self._workspace,
                    session_id if session_id is not None else self._session_id,
                    citation=citation,
                    initial_view=initial_view,
                ),
                on_closed,
            )

    # 点击回复中的引用条目时打开对应出处
    async def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if isinstance(event.option_list, CitationList):
            self._show_knowledge(event.option_list.citations[event.option_index])

    # 中断当前会话正在执行的运行与待审批请求
    async def action_cancel_run(self) -> None:
        client = self._client
        if client is None or self._session_id is None:
            return
        if not self._busy and not self._pending_permissions:
            return
        self._stopped.add(self._session_id)
        self._flash("正在中断运行…")
        try:
            await client.send_command("session.cancel", {"session_id": self._session_id})
        except (IpcError, OSError) as exc:
            self._append_event(SYM["error"], Text(f"中断运行失败。{exc}", style=S_ERROR))

    # 结束当前聊天会话
    async def action_close_session(self) -> None:
        if self._session_id is not None and self._can_send():
            await self._change_session_status("session.close")

    # 重新打开已结束的聊天会话
    async def action_reopen_session(self) -> None:
        if self._session_mode == "chat" and self._session_status == "closed":
            await self._change_session_status("session.reopen")

    # 调用会话状态切换命令并在出错时记录台账提示
    async def _change_session_status(self, method: str) -> None:
        if self._client is None or self._session_id is None:
            return
        try:
            await self._client.send_command(method, {"session_id": self._session_id})
        except (IpcError, OSError) as exc:
            self._append_event(SYM["error"], Text(f"更新会话状态失败。{exc}", style=S_ERROR))

    # 创建新聊天会话并切换到清爽的像素欢迎页
    async def _start_new_session(self, client: SocketClient) -> str:
        params: dict[str, Any] = {"mode": "chat"}
        if self._workspace is not None:
            params["workspace_id"] = self._workspace.workspace_id
        created = await client.send_command("session.create", params)
        session_id = str(created["session_id"])
        await self._open_session(client, session_id)
        return session_id

    # 清空当前会话并回到无活动会话的欢迎页状态
    async def _reset_to_home(self) -> None:
        await self._clear_chat()
        self._restore_draft()
        self._mount_splash()

    # 将草稿保存到用户目录，程序内嵌模式只使用内存。
    def _save_draft(self, key: str, value: str) -> None:
        if value:
            self._drafts[key] = value
        else:
            self._drafts.pop(key, None)
        if self._startup_root:
            try:
                save_draft(key, value)
            except OSError:
                self._flash("无法写入本地草稿，请检查用户目录权限和磁盘空间")

    # 在切换项目、会话或重启后恢复输入，绝不自动提交。
    def _restore_draft(self) -> None:
        key = self._view_key()
        path = draft_path(key)
        if self._startup_root and key not in self._drafts:
            try:
                if path.is_file():
                    self._drafts[key] = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                self._flash("本地草稿无法读取，请检查用户目录和文件编码")
        prompt = self._prompt()
        if prompt:
            prompt.text = self._drafts.get(key, "")
            prompt.move_cursor(prompt.document.end)

    # 记录用户输入，程序切换会话时不把清屏事件写到其他会话。
    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        if (
            isinstance(event.text_area, ChatTextArea) and self._client
            and not self._receiving_replay and self._startup_root
            and event.text_area.session_id == self._session_id
        ):
            self._save_draft(self._view_key(), event.text_area.text)

    # 清理当前会话日志、暂存草稿并重置各运行面板
    async def _clear_chat(self) -> None:
        prompt = self._prompt()
        if prompt is not None and self._session_id is not None:
            if prompt.text:
                self._drafts[self._session_id] = prompt.text
            else:
                self._drafts.pop(self._session_id, None)
        self._session_id = None
        self._session_mode = None
        self._session_status = None
        self._busy = False
        self._run_start = None
        self._last_context_pct = None
        self._cost_known = True
        self._active_run = ""
        self._active_message = ""
        self._session_cost_usd = 0.0
        self._scope_label = ""
        self._current_llm = None
        self._tool_groups.clear()
        self._pending_tools.clear()
        self._pending_tool_blocks.clear()
        self._pending_permissions.clear()
        self._subagent_blocks.clear()
        self._subagent_start_times.clear()
        self._last_answer = ""
        self._transcript.clear()
        self.approval.close_request()
        self.p_memory.reset_run()
        self.p_tasks.clear()
        self.p_changes.clear()
        self.p_skills.clear()
        self.p_sessions.load(self._session_rows, None)
        if prompt is not None:
            prompt.session_id = None
            with prompt.prevent(TextArea.Changed):
                prompt.text = ""
        self._remove_popup()
        await self.query_one("#log-view", VerticalScroll).remove_children()

    # 拉取会话历史快照并恢复该会话的对话、草稿及待审批状态
    async def _open_session(self, client: SocketClient, session_id: str) -> None:
        buffered: list[dict[str, Any]] = []
        self._opening_events = buffered
        try:
            result = SessionGetHistoryResult.model_validate(
                await client.send_command("session.get_history", {"session_id": session_id})
            )
            session = result.session
            if session is None:
                raise ValueError("后台未返回会话状态")
        except (IpcError, OSError, ValueError):
            for event in buffered:
                self._route_event(event)
            raise
        finally:
            self._opening_events = None

        await self._clear_chat()
        self._session_id = session.session_id
        self._session_mode = session.mode
        self._session_status = session.status
        self._busy = session.busy
        self._slash_items = self._build_slash_items()
        self._session_rows = [
            session,
            *(row for row in self._session_rows if row.session_id != session.session_id),
        ]
        self.p_sessions.load(self._session_rows, session.session_id)
        self._run_sessions.update(dict.fromkeys(session.run_ids, session.session_id))
        if session.busy and session.run_ids:
            self.p_memory.start_run(session.run_ids[-1])
            self._run_start = time.monotonic()

        self._restore_draft()
        self._active_run = session.run_ids[-1] if session.run_ids else ""
        if not result.messages and not result.pending_permissions:
            self._mount_splash()
        for message in result.messages:
            self._append_history(message)
        for approval in result.pending_permissions:
            self._route_event(approval.model_dump())
        for event in buffered:
            if (
                event["type"] == "session.message_received"
                and event.get("run_id") in session.run_ids
            ):
                continue
            self._route_event(event)
        self._memory_status_wake.set()
        self._refresh_chat()

    # 渲染持久化历史中的用户提问与助手回复
    def _append_history(self, message: dict[str, Any]) -> None:
        content = message["content"]
        if isinstance(content, list):
            content = "\n\n".join(
                block["text"] for block in content if block.get("type") == "text"
            )
        if not content:
            return
        if message["role"] == "user":
            self._echo_user(content)
        else:
            block = AnswerBlock()
            self._append(block)
            block.append_token(content)
            block.finalize()
            self._last_answer = content
            self._transcript.append(content)

    # 在对话流中以台账格式回显用户消息
    def _echo_user(self, content: str) -> None:
        self._transcript.append(f"› {content}")
        self._append(Static(LedgerRow("", ""), classes="gap"))
        self._append(
            Static(
                LedgerFrame(Text(content), gutter="›", gutter_style=S_MOTION),
                classes="user-turn",
            )
        )

    # 响应输入框提交：确认左栏选会话、执行斜杠命令或发送任务
    def on_chat_text_area_submitted(self, event: ChatTextArea.Submitted) -> None:
        content = event.value.strip()
        if self.p_sessions.picking and not content:
            target = self.p_sessions.current
            self.p_sessions.set_picking(False)
            if target is not None:
                self.run_worker(self._handle_session_choice(target.session_id), name="pick_session")
            return
        client = self._client
        if self._session_id is not None and event.session_id not in (None, self._session_id):
            return
        if (self._busy or self._session_id in self._sending) and content and self._session_id:
            if self._session_id not in self._sending or self._pending_permissions:
                self._flash("当前任务无法排队，草稿已保留")
                return
            self._queue.setdefault(self._session_id, []).append(content)
            event.text_area.text = ""
            self._update_controls()
            return
        if not content or client is None or not self._can_send():
            return
        if not self._configured and not content.startswith("/"):
            self._flash("尚未配置模型密钥，草稿已保留。请运行 sk init 并重启后台")
            return
        event.text_area.text = ""
        self._remove_popup()

        if content.startswith("/"):
            parts = content.split(None, 1)
            cmd = parts[0]
            arg = parts[1].strip() if len(parts) > 1 else ""
            if cmd in {
                "/workspace",
                "/resume",
                "/new",
                "/clear",
                "/knowledge",
                "/notes",
                "/compact",
                "/about",
                "/mcp",
                "/help",
            }:
                self.run_worker(self._run_builtin_command(client, cmd, arg), name="builtin_cmd")
                return

        self._busy = True
        self._run_start = time.monotonic()
        self._refresh_chat()
        self.run_worker(self._submit_user_message(client, content), name="send_message")

    # 执行内建斜杠命令
    async def _run_builtin_command(self, client: SocketClient, cmd: str, arg: str = "") -> None:
        if cmd == "/workspace":
            await self.action_show_workspaces()
            return
        if cmd == "/resume":
            await self.action_show_sessions()
            return
        if cmd in {"/new", "/clear"}:
            await self._start_new_session(client)
            return
        if cmd == "/knowledge":
            self._show_knowledge()
            return
        if cmd == "/notes":
            if self._session_id is not None:
                self._show_knowledge(initial_view="notes")
            else:
                self._append_event(
                    SYM["ask"],
                    Text(
                        "请先打开要查看笔记的会话。",
                        style=S_DIM,
                    ),
                )
            return
        if cmd == "/about":
            self._show_about()
            return
        if cmd == "/mcp":
            await self._show_mcp_detail(client)
            return
        if cmd == "/help":
            summary = "  ".join(f"/{name}" for name, _ in self._slash_items)
            self._append_event(SYM["idle"], Text(f"可用命令: {summary}", style=S_DIM))
            return
        if cmd == "/compact":
            if self._session_id is None:
                self._append_event(SYM["idle"], Text("当前没有活动会话可压缩。", style=S_DIM))
                return
            self._busy = True
            self._refresh_chat()
            await self._do_compact(client, self._session_id, focus=arg)

    # 在对话流中横排展示高清守岸人形象与当前运行概况
    def _show_about(self) -> None:
        self._clear_splash()
        view = self.query_one("#log-view", VerticalScroll)
        workspace_name = self._workspace.name if self._workspace is not None else "未归属会话"
        info = Text()
        for line, style in (
            (f"ShoreKeeperCode  v{shorekeeper.__version__}", "bold"),
            ("本地编程助手 · 长期记忆 · 资料检索 · 自动整理", S_DIM),
            ("", ""),
            (f"workspace  {workspace_name}", S_LABEL),
            (f"model      {self._model or '默认模型'}", S_DIM),
            (f"session    {(self._session_id or '尚未创建')[:12]}", S_DIM),
            (f"context    {self._context_label()}", S_DIM),
        ):
            info.append(line + "\n", style=style)

        if view.size.width >= 76 and not self._static_art:
            row = Horizontal(classes="about-row")
            view.mount(row)
            sprite_size: Literal["large", "medium"] = "large" if view.size.width >= 96 else "medium"
            row.mount(Static(render_portrait(sprite_size), classes="about-art"))
            slot = Vertical(classes="about-slot")
            row.mount(slot)
            col = Vertical(classes="about-col")
            slot.mount(col)
            col.mount(Static(Wordmark(compact=view.size.width < 104)))
            col.mount(Static(info, classes="about-info"))
        else:
            view.mount(Static(Wordmark(compact=True)))
            view.mount(Static(info, classes="about-info"))
        view.scroll_end(animate=False)

    # 在对话流中打印已连接的 MCP 服务清单
    async def _show_mcp_detail(self, client: SocketClient) -> None:
        await self._refresh_mcp(client)
        if not self.p_mcp.servers:
            self._append_event(SYM["idle"], Text("当前未配置 MCP server。", style=S_DIM))
            return
        for srv in self.p_mcp.servers:
            line = Text()
            line.append(srv.name.ljust(16), style=S_LABEL)
            if srv.connected:
                line.append(f"{srv.tool_count} 个工具", style=S_DIM)
                self._append_event(SYM["done"], line, gutter_style=S_ADD)
            else:
                line.append(srv.error or "连接失败", style=S_ERROR)
                self._append_event(SYM["error"], line, gutter_style=S_ERROR)

    # 尚未建立会话时自动建会话，再向后台发送用户消息
    async def _submit_user_message(self, client: SocketClient, content: str) -> None:
        session_id = self._session_id
        if session_id is None:
            key = self._view_key()
            try:
                params: dict[str, Any] = {"mode": "chat"}
                if self._workspace is not None:
                    params["workspace_id"] = self._workspace.workspace_id
                created = await client.send_command("session.create", params)
                session_id = str(created["session_id"])
                self._approval_modes[session_id] = self._approval_modes.pop(key, "default")
                self._save_draft(key, "")
                self._session_id = session_id
                self._session_mode = "chat"
                self._session_status = "active"
                self._slash_items = self._build_slash_items()
                await self._refresh_sessions()
            except (IpcError, OSError) as exc:
                self._busy = False
                self._run_start = None
                self._save_draft(key, content)
                self._restore_draft()
                self._append_event(SYM["error"], Text(f"创建会话失败。{exc}", style=S_ERROR))
                self._refresh_chat()
                return
        self.p_tasks.clear()
        self.p_changes.clear()
        self.p_skills.clear()
        await self._do_send_message(client, session_id, content)

    # 在 worker 中执行手动上下文压缩
    async def _do_compact(
        self, client: SocketClient, session_id: str, *, focus: str = "",
    ) -> None:
        if self._is_current_view(client, session_id):
            self._append_event(SYM["compact"], Text("正在压缩上下文…", style=S_DIM))
        try:
            await client.send_command(
                "session.compact", {"session_id": session_id, "focus": focus},
            )
        except (IpcError, OSError) as exc:
            if self._is_current_view(client, session_id):
                self._append_event(SYM["error"], Text(f"压缩上下文失败。{exc}", style=S_ERROR))
        else:
            if self._is_current_view(client, session_id):
                self._last_context_pct = None
                self.p_memory.invalidate_context()
        finally:
            if self._is_current_view(client, session_id):
                self._busy = False
                self._refresh_chat()

    # 判断异步响应是否仍对应当前连接和活动会话
    def _is_current_view(self, client: SocketClient, session_id: str) -> bool:
        return client is self._client and session_id == self._session_id

    # 发送 session.send_message 并在失败时恢复草稿与状态
    async def _do_send_message(self, client: SocketClient, session_id: str, content: str) -> None:
        self._sending.add(session_id)
        self._stopped.discard(session_id)
        try:
            while True:
                await client.send_command("session.send_message", {
                    "session_id": session_id, "content": content,
                    "approval_mode": self._approval_modes.get(session_id, "default"),
                })
                queued = self._queue.get(session_id)
                if not queued or session_id in self._stopped:
                    break
                content = queued.pop(0)
                if self._is_current_view(client, session_id):
                    self._busy = True
                    self.p_tasks.clear()
                    self.p_changes.clear()
                    self._refresh_chat()
        except (IpcError, OSError) as exc:
            code = exc.code if isinstance(exc, IpcError) else None
            current = self._is_current_view(client, session_id)
            self._queue.setdefault(session_id, []).insert(0, content)
            if not current:
                return
            self._busy = False
            self._run_start = None
            if code == SESSION_CLOSED:
                self._session_status = "closed"
            self._append_event(SYM["error"], Text(f"发送消息失败。{exc}", style=S_ERROR))
            if code == SESSION_BUSY:
                await self._refresh_busy_status(client, session_id)
            if self._is_current_view(client, session_id):
                self._refresh_chat()
        finally:
            self._sending.discard(session_id)
            remaining = self._queue.pop(session_id, [])
            if remaining:
                prompt = self._prompt() if self._is_current_view(client, session_id) else None
                draft = prompt.text if prompt else self._drafts.get(session_id, "")
                value = "\n\n".join(filter(None, [*remaining, draft]))
                self._save_draft(session_id, value)
                if prompt:
                    prompt.text = value

    # 重新查询繁忙会话的真实后端状态
    async def _refresh_busy_status(self, client: SocketClient, session_id: str) -> None:
        try:
            result = SessionGetHistoryResult.model_validate(
                await client.send_command("session.get_history", {"session_id": session_id})
            )
        except (IpcError, OSError) as exc:
            if self._is_current_view(client, session_id):
                self._append_event(SYM["error"], Text(f"读取会话状态失败。{exc}", style=S_ERROR))
            return
        if self._is_current_view(client, session_id) and result.session is not None:
            self._busy = result.session.busy
            self._session_status = result.session.status

    # 提交审批面板的用户决策到后台 permission.respond，若后端已过期则立即解锁面板
    async def on_approval_pane_decided(self, msg: ApprovalPane.Decided) -> None:
        client = self._client
        if client is None or msg.tool_use_id not in self._pending_permissions:
            return
        self.approval.set_submitting(True)
        try:
            res = await client.send_command(
                "permission.respond",
                {"tool_use_id": msg.tool_use_id, "decision": msg.decision},
            )
        except (IpcError, OSError) as exc:
            if msg.tool_use_id in self._pending_permissions:
                self.approval.set_submitting(False)
                self.approval.focus()
                self._append_event(SYM["error"], Text(f"提交审批失败。{exc}", style=S_ERROR))
            return
        if isinstance(res, dict) and (res.get("ok") is False or res.get("status") == "expired"):
            self._pending_permissions.pop(msg.tool_use_id, None)
            self._show_next_approval()
            self._append_event(
                SYM["ask"], Text("该审批请求已在后台超时或失效，已解锁界面。", style=S_WARN),
            )
            self._refresh_chat()

    # 向当前会话内容区追加控件并执行粘性底部滚动
    def _append(self, widget: Widget, *, container: Widget | None = None) -> None:
        log_view = self.query_one("#log-view", VerticalScroll)
        at_bottom = log_view.scroll_y >= max(log_view.max_scroll_y - 2, 0)
        self._clear_splash()
        target = container if container is not None else log_view
        target.mount(widget)
        if at_bottom:
            log_view.scroll_end(animate=False)

    # 在内容区追加单条台账事件行
    def _append_event(
        self,
        gutter: str,
        content: str | Text,
        metric: str = "",
        *,
        gutter_style: str = S_STRUCT,
        rule_char: str = RULE,
        container: Widget | None = None,
        classes: str | None = None,
    ) -> None:
        self._append(
            EventRow(
                gutter,
                content,
                metric,
                gutter_style=gutter_style,
                rule_char=rule_char,
                classes=classes,
            ),
            container=container,
        )

    # 结束当前流式回复块并定稿为安静版 Markdown
    def _break_llm(self, *, demote: bool = False) -> None:
        if self._current_llm is not None:
            text = self._current_llm.answer_text
            self._current_llm.finalize()
            if demote:
                self._current_llm.demote()
            elif text.strip():
                self._last_answer = text
            if text.strip():
                self._transcript.append(text)
            self._current_llm = None

    # 关闭指定容器（主对话区或子 Agent 块）内正在进行的连续只读工具组
    def _close_tool_group(self, container: Widget | None = None) -> None:
        key = id(container) if container is not None else 0
        entry = self._tool_groups.pop(key, None)
        if entry is not None:
            group, started = entry
            elapsed = int((time.monotonic() - started) * 1000)
            group.close(elapsed)

    # 关闭全部容器上尚未收起的连续只读工具组
    def _close_all_tool_groups(self) -> None:
        for key in list(self._tool_groups):
            group, started = self._tool_groups.pop(key)
            group.close(int((time.monotonic() - started) * 1000))

    # 安全获取多行输入框，未挂载时返回 None
    def _prompt(self) -> ChatTextArea | None:
        try:
            return self.query_one("#prompt", ChatTextArea)
        except NoMatches:
            return None

    # 刷新当前工作区的会话列表并返回可选错误说明
    async def _refresh_sessions(self) -> str | None:
        client = self._client
        if client is None:
            return "后台未连接"
        workspace_id = self._workspace.workspace_id if self._workspace is not None else None
        try:
            result = SessionListResult.model_validate(
                await client.send_command("session.list", {"workspace_id": workspace_id})
            )
        except (IpcError, OSError, ValueError) as exc:
            return f"读取会话列表失败。{exc}"
        active_id = self._workspace.workspace_id if self._workspace else None
        if self._client is not client or workspace_id != active_id:
            return None
        self._session_rows = result.sessions
        self.p_sessions.load(self._session_rows, self._session_id)
        self._update_controls()
        return None

    # 拉取后台 MCP 服务列表并更新右侧 MCP 面板
    async def _refresh_mcp(self, client: SocketClient) -> None:
        try:
            result = McpListResult.model_validate(await client.send_command("mcp.list", {}))
        except (IpcError, OSError, ValueError):
            return
        self.p_mcp.load(result.servers)

    # 每次只发一个状态请求，切换工作区或关闭管理弹窗时立即刷新。
    async def _poll_memory_summary(self) -> None:
        while True:
            self._memory_status_wake.clear()
            await self._refresh_memory_summary()
            try:
                await asyncio.wait_for(self._memory_status_wake.wait(), timeout=3)
            except TimeoutError:
                pass

    # 更新当前会话可见范围的状态，比较已应用变更的游标。
    async def _refresh_memory_summary(self) -> None:
        client = self._client
        if client is None or self._state == "replay":
            self._memory_status_context = None
            self._memory_change_cursors.clear()
            self.p_memory.set_memory_status(project=False, personal=False, important=False)
            return
        session_id = self._session_id
        workspace = self._workspace
        workspace_id = workspace.workspace_id if workspace is not None else None
        context = (client, workspace_id, session_id)
        params: dict[str, Any] = {"action": "status"}
        if session_id is not None:
            params["session_id"] = session_id
        if workspace_id is not None:
            params["workspace_id"] = workspace_id
        try:
            status = KnowledgeManageResult.model_validate(
                await client.send_command("knowledge.manage", params)
            )
        except (IpcError, OSError, ValueError):
            return
        if (
            client is not self._client
            or workspace != self._workspace
            or session_id != self._session_id
        ):
            return
        automations = (("个人", status.personal_automation), ("项目", status.project_automation))
        cursors = {
            label: state.get("latest_change")
            for label, state in automations
            if state is not None
        }
        changed = [
            label for label, cursor in cursors.items()
            if cursor is not None and cursor != self._memory_change_cursors.get(label)
        ]
        if changed and context == self._memory_status_context:
            self._flash(f"{'、'.join(changed)}记忆已更新 · Ctrl+K → Dreaming")
        self._memory_status_context = context
        self._memory_change_cursors = cursors
        scopes = [
            label for allowed, label in ((status.project, "项目"), (status.personal, "个人"))
            if allowed
        ]
        label = "/".join(scopes) or "未开启"
        if session_id and label != self._scope_label:
            self._scope_label = label
            self._refresh_chrome()
        self.p_memory.set_memory_status(
            project=status.project,
            personal=status.personal,
            important=status.important,
            project_automation=status.project_automation,
            personal_automation=status.personal_automation,
        )

    # 维持 SocketClient 连接、订阅事件、断线重连与状态恢复
    async def _socket_loop(self) -> None:
        while True:
            client = SocketClient(self._host, self._port)
            try:
                await client.connect()
            except OSError:
                log.warning("connection refused %s:%s, retrying", self._host, self._port)
                self._state = "disconnected"
                self._refresh_chrome()
                await asyncio.sleep(2)
                continue

            log.info("connected to %s:%s", self._host, self._port)
            self._state = "connecting"
            self._refresh_chrome()
            client.on_event(self._on_socket_event)
            loop_task = asyncio.create_task(client.run_event_loop())
            try:
                params: dict[str, Any] = {
                    "topics": [
                        "session.*",
                        "run.*",
                        "step.*",
                        "tool.*",
                        "llm.token",
                        "llm.usage",
                        "llm.model_selected",
                        "log.*",
                        "permission.*",
                        "context.*",
                        "subagent.*",
                        "skill.*",
                    ],
                    "scope": "global",
                }
                if self._replay_run_id is not None:
                    params["replay_from_run"] = self._replay_run_id
                    await self._clear_chat()
                    self._receiving_replay = True
                await client.send_command("event.subscribe", params)
                if self._startup_root:
                    hello = await client.send_command("core.ping", {"client": "sk-tui"})
                    self._model = str(hello.get("model") or "")
                    self._configured = bool(hello.get("model_configured", True))
                    if not hello.get("workbench_version"):
                        self._flash("请重启旧版 sk-core 以启用工作台权限校验")
                        raise IpcError(-32601, "需要新版 sk-core")
                if self._initial_project and self._startup_root:
                    root = self._startup_root.resolve()
                    registered = await client.send_command("workspace.register", {
                        "name": root.name or str(root), "root": str(root),
                    })
                    self._workspace = WorkspaceRegisterResult.model_validate(registered).workspace
                    self._initial_project = False
                    self._refresh_file_items()
                    self._slash_items = self._build_slash_items()
                self._client = client
                self._receiving_replay = False
                if self._replay_run_id is None:
                    try:
                        ws_res = WorkspaceListResult.model_validate(
                            await client.send_command("workspace.list", {})
                        )
                        self._workspaces = ws_res.workspaces
                    except (IpcError, OSError, ValueError):
                        self._workspaces = []
                    await self._refresh_sessions()
                    await self._refresh_mcp(client)
                    if self._startup_root and not self._resume_session_id:
                        self._restore_draft()
                    if self._resume_session_id is not None:
                        resume_id = self._resume_session_id
                        self._resume_session_id = None
                        if any(row.session_id == resume_id for row in self._session_rows):
                            try:
                                await self._open_session(client, resume_id)
                            except (IpcError, OSError, ValueError):
                                pass
                    self._memory_status_wake.set()
                    self._refresh_chat()
                else:
                    self._replay_run_id = None
                    self._break_llm()
                    self._close_all_tool_groups()
                    self._state = "replay"
                    self._refresh_chrome()
                await loop_task
            except (IpcError, OSError) as exc:
                log.warning("ipc loop ended: %s", exc)
            finally:
                self._client = None
                self._memory_status_wake.set()
                self._receiving_replay = False
                self._run_sessions.clear()
                if not loop_task.done():
                    loop_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await loop_task
                with suppress(ConnectionError):
                    await client.close()

            if not self.is_running:
                return
            prompt = self.screen_stack[0].query_one("#prompt", ChatTextArea)
            prompt.disabled = True
            prompt.read_only = True
            while len(self.screen_stack) > 1:
                await self.pop_screen()
            if not self.is_running:
                return
            if self._session_id is not None:
                self._resume_session_id = self._session_id
            await self._reset_to_home()
            self._refresh_chat()
            await asyncio.sleep(2)

    # 接收 Socket 推送事件并区分回放、加载期缓存与实时路由
    async def _on_socket_event(self, event: dict[str, Any]) -> None:
        if self._receiving_replay:
            if event["type"].startswith(("permission.", "session.")):
                return
            run_id = event.get("run_id")
            if (
                self._replay_run_id in (run_id, event.get("parent_run_id"))
                or run_id in self._subagent_blocks
            ):
                self._handle_event(event)
        elif self._opening_events is not None:
            self._opening_events.append(event)
        else:
            self._route_event(event)

    # 按 session_id 与父子 run 关系筛选当前会话的事件
    def _route_event(self, event: dict[str, Any]) -> None:
        event_type = event["type"]
        run_id = event.get("run_id")
        session_id = event.get("session_id")
        if session_id is None and event_type == "subagent.started":
            session_id = self._run_sessions.get(event["parent_run_id"])
        if session_id is not None and run_id is not None:
            self._run_sessions[run_id] = session_id
        if session_id is None and run_id is not None:
            session_id = self._run_sessions.get(run_id)
        if session_id is not None and session_id == self._session_id:
            self._handle_event(event)

    # 判断事件应渲染到主内容区还是嵌套子 Agent 区块
    def _event_target(self, event: dict[str, Any]) -> tuple[Widget | None, str]:
        run_id = str(event.get("run_id") or "")
        block = self._subagent_blocks.get(run_id)
        if block is not None:
            return block.body, RULE_NESTED
        return None, RULE

    # 分发并渲染当前会话的实时或回放事件
    def _handle_event(self, event: dict[str, Any]) -> None:
        event_type = event.get("type", "")
        run_id = str(event.get("run_id") or "")
        is_main_run = run_id not in self._subagent_blocks
        container, rule = self._event_target(event)

        if event_type == "llm.token":
            self._close_tool_group(container)
            token = str(event.get("token") or "")
            if self._current_llm is None:
                block = AnswerBlock(rule_char=rule)
                self._append(block, container=container)
                self._current_llm = block
            self._current_llm.append_token(token)
            if citations := event.get("citations"):
                self._break_llm()
                self._append(CitationList(citations), container=container)
            return

        if event_type == "tool.call_started":
            self._break_llm(demote=True)
            tool_use_id = str(event.get("tool_use_id") or "")
            tool_name = str(event.get("tool_name") or "")
            params = event.get("params") or {}

            self.p_tasks.on_tool(tool_name, params, tool_use_id=tool_use_id)
            if tool_name == "write_file":
                self.p_changes.start_write(
                    tool_use_id, str(params.get("path") or ""), str(params.get("content") or ""),
                )
            self.p_mcp.record_tool_call(tool_name)

            call = ToolCall(name=tool_name, params=params)
            if is_readonly(tool_name):
                gkey = id(container) if container is not None else 0
                entry = self._tool_groups.get(gkey)
                if entry is None:
                    group = ToolGroup(rule_char=rule)
                    self._tool_groups[gkey] = (group, time.monotonic())
                    self._append(group, container=container)
                else:
                    group = entry[0]
                group.add(call)
                self._pending_tools[tool_use_id] = (call, group)
            else:
                self._close_tool_group(container)
                row = ToolRow(call, rule_char=rule)
                self._append(row, container=container)
                self._pending_tools[tool_use_id] = (call, row)
                self._pending_tool_blocks[tool_use_id] = row
            return

        if event_type in ("tool.call_finished", "tool.call_failed"):
            tool_use_id = str(event.get("tool_use_id") or "")
            tool_name = str(event.get("tool_name") or "")
            elapsed_ms = int(event.get("elapsed_ms") or 0)
            is_error = event_type == "tool.call_failed"
            output = str(
                event.get("error_message") if is_error else event.get("output") or ""
            )
            self.p_changes.finish_write(tool_use_id, failed=is_error)
            self.p_tasks.finish_tool(tool_use_id, tool_name, output, is_error=is_error)
            found = self._pending_tools.get(tool_use_id)
            if found is not None:
                call, holder = found
                if not is_error:
                    self._pending_tools.pop(tool_use_id, None)
                    self._pending_tool_blocks.pop(tool_use_id, None)
                call.output = output
                call.elapsed_ms = elapsed_ms
                call.is_error = is_error
                call.finished = True
                if isinstance(holder, ToolRow):
                    holder.set_result(output, elapsed_ms, is_error=is_error)
                else:
                    holder._repaint()
            return

        # 遥测与步骤元事件不打断或过早定稿正在进行的模型回复块
        if event_type == "step.started":
            if is_main_run:
                step = int(event.get("step") or 0)
                self.p_memory.set_step(step)
            return

        if event_type == "step.finished":
            return

        if event_type == "llm.model_selected":
            if is_main_run:
                self._model = str(event.get("model") or "")
                self._refresh_chrome()
            return

        if event_type == "llm.usage":
            if is_main_run:
                pct = (
                    float(event.get("context_pct") or 0.0) if event.get("context_known", True)
                    else None
                )
                self._cost_known = self._cost_known and bool(event.get("cost_known", True))
                step_cost = float(event.get("cost_usd") or 0.0)
                self._last_context_pct = pct
                self._session_cost_usd = round(self._session_cost_usd + step_cost, 8)
                self.p_memory.set_usage(
                    int(event.get("input_tokens") or 0),
                    int(event.get("output_tokens") or 0),
                    pct,
                    self._session_cost_usd if self._cost_known else None,
                )
                self._refresh_chrome()
            return

        if event_type == "log.line":
            level = str(event.get("level") or "INFO")
            style = S_ERROR if level == "ERROR" else (S_WARN if level == "WARNING" else S_DIM)
            msg = f"{level}  {event.get('source', '')}  {event.get('message', '')}".strip()
            self._append_event(SYM["idle"], Text(msg, style=style), gutter_style=style)
            return

        self._break_llm()

        if event_type == "session.message_received":
            self._active_run = run_id
            self._memory_status_wake.set()
            self._busy = True
            self._run_start = time.monotonic()
            self._active_message = str(event.get("content") or "")
            self._echo_user(self._active_message)
            if run_id and is_main_run:
                self.p_memory.start_run(run_id)
            self._refresh_chat()

        elif event_type == "session.waiting_for_input":
            self._busy = False
            self._run_start = None
            self._session_status = "waiting_for_input"
            self._refresh_chat()
            if self._client is not None:
                self.run_worker(self._refresh_sessions(), name="refresh_sessions")

        elif event_type == "session.closed":
            self._busy = False
            self._run_start = None
            self._session_status = "closed"
            self._refresh_chat()

        elif event_type == "session.resumed" and self._session_status == "closed":
            self._session_status = "waiting_for_input"
            self._refresh_chat()

        elif event_type == "run.started":
            goal = str(event.get("goal") or "")
            if is_main_run:
                self.p_memory.start_run(run_id)
                self._run_start = self._run_start or time.monotonic()
            header = Text()
            header.append("run  ", style=S_DIM)
            header.append(run_id, style=S_LABEL)
            if goal and (run_id != self._active_run or goal != self._active_message):
                header.append(f"  {_preview(goal, 84)}", style=S_DIM)
            self._append_event(SYM["idle"], header, classes="run-header")

        elif event_type == "skill.invoked":
            skill_name = str(event.get("skill_name") or "")
            arguments = str(event.get("arguments") or "")
            self.p_skills.record(skill_name)
            line = Text(f"/{skill_name}", style=S_MOTION)
            if arguments:
                line.append(f"  {_preview(arguments, 72)}", style=S_DIM)
            self._append_event(SYM["done"], line, container=container, rule_char=rule)

        elif event_type == "subagent.started":
            self._close_tool_group(container)
            desc = str(event.get("description") or "")
            sub_block = SubagentBlock(desc)
            self._subagent_blocks[run_id] = sub_block
            self._subagent_start_times[run_id] = time.monotonic()
            self._append(sub_block)

        elif event_type == "subagent.finished":
            status = str(event.get("status") or "")
            done_sub = self._subagent_blocks.pop(run_id, None)
            if done_sub is not None:
                self._close_tool_group(done_sub.body)
            start = self._subagent_start_times.pop(run_id, None)
            elapsed_s = time.monotonic() - start if start is not None else None
            if done_sub is not None:
                done_sub.finish(status, elapsed_s)

        elif event_type == "run.finished":
            self._close_all_tool_groups()
            if is_main_run:
                if self._pending_permissions:
                    self._pending_permissions.clear()
                    self.approval.close_request()
                self._pending_tools.clear()
                self._pending_tool_blocks.clear()
                status = str(event.get("status") or "")
                steps = int(event.get("steps") or 0)
                reason = str(event.get("reason") or "")
                incomplete_label = None
                if status == "failed":
                    incomplete_label = {
                        "exceeded_max_steps": "已达到步数上限",
                        "no_progress": "工具调用没有产生新结果",
                    }.get(reason)
                stopped = reason == "cancelled"
                self.p_memory.finish_run(reason if incomplete_label or stopped else status, steps)
                elapsed_text = (
                    f" · {time.monotonic() - self._run_start:.1f}s"
                    if self._run_start is not None
                    else ""
                )
                self._run_start = None
                if status == "success":
                    self._append_event(
                        SYM["done"],
                        Text(f"completed · {steps} 步{elapsed_text}", style=S_ADD),
                        gutter_style=S_ADD,
                        classes="run-ok",
                    )
                elif stopped:
                    self._flash("已停止 · 已完成的文件写入保留在变更中")
                    self._append_event(SYM["idle"], Text(f"已停止 · {steps} 步{elapsed_text}"))
                elif incomplete_label:
                    self._append_event(
                        SYM["idle"],
                        Text(
                            f"{incomplete_label}，本轮未完成 · {steps} 步{elapsed_text}",
                            style=S_WARN,
                        ),
                        gutter_style=S_WARN,
                    )
                else:
                    detail = f" ({reason})" if reason else ""
                    if reason == "llm_error":
                        hint = event.get("diagnostic") or "请检查模型配置"
                        detail += f" {hint}  sk trace {run_id} --summary"
                    self._append_event(
                        SYM["error"],
                        Text(f"failed{detail} · {steps} 步{elapsed_text}", style=S_ERROR),
                        gutter_style=S_ERROR,
                        classes="run-err",
                    )

        elif event_type == "context.compacted":
            orig = event.get("original_tokens", 0)
            summary = event.get("summary_tokens", 0)
            self._last_context_pct = None
            self.p_memory.invalidate_context()
            self._append_event(
                SYM["compact"],
                Text(f"上下文已压缩 · {orig} → {summary} tokens", style=S_LABEL),
            )
            self._refresh_chrome()

        elif event_type == "permission.requested":
            self._close_tool_group(container)
            tool_use_id = str(event.get("tool_use_id") or "")
            if tool_use_id in self._pending_permissions:
                return
            self._pending_permissions[tool_use_id] = event
            tool_name = str(event.get("tool_name") or "")
            param_preview = str(event.get("param_preview") or "")
            self._append_event(
                SYM["ask"],
                Text(f"等待审批 · {tool_name}  {param_preview}".strip(), style=S_WARN),
                gutter_style=S_WARN,
            )
            if self.approval.active_tool_use_id is None:
                self._show_next_approval()
            else:
                self._update_approval_queue_title()
            self._refresh_chat()

        elif event_type in ("permission.granted", "permission.denied"):
            tool_use_id = str(event.get("tool_use_id") or "")
            decision = str(event.get("decision") or "")
            req = self._pending_permissions.pop(tool_use_id, None)
            if req is not None:
                allowed = event_type == "permission.granted"
                label = {
                    "allow_once": "已允许（本次）",
                    "always_allow": "始终允许",
                    "session_command": "当前会话允许此命令",
                    "session_edit": "当前会话自动编辑",
                    "deny_once": "已拒绝（本次）",
                    "always_deny": "始终拒绝",
                    "timeout": "审批超时",
                }.get(decision, decision)
                if decision == "session_edit" and allowed and self._session_id:
                    self._approval_modes[self._session_id] = "edit"
                self._append_event(
                    SYM["done"] if allowed else SYM["error"],
                    Text(
                        f"审批结果 · {req.get('tool_name', '')} · {label}",
                        style=S_ADD if allowed else S_ERROR,
                    ),
                    gutter_style=S_ADD if allowed else S_ERROR,
                )
                if self.approval.active_tool_use_id == tool_use_id:
                    self._show_next_approval()
                else:
                    self._update_approval_queue_title()
                self._refresh_chat()

    # 当新审批入队或完成时同步刷新当前审批框标题中的排队计数
    def _update_approval_queue_title(self) -> None:
        if self.approval.active_tool_use_id is None:
            return
        base, _, _ = str(self.approval.border_title).partition(" (")
        count = len(self._pending_permissions)
        self.approval.border_title = f"{base} ({count} 项待审)" if count > 1 else base

    # 打开队列中最早的一条待审批请求，队列为空则收起审批面板
    def _show_next_approval(self) -> None:
        if not self._pending_permissions:
            self.approval.close_request()
            return
        tool_use_id, req = next(iter(self._pending_permissions.items()))
        self.approval.open_request(
            tool_use_id,
            str(req.get("tool_name") or ""),
            req.get("params") or {},
            str(req.get("param_preview") or ""),
            queued_count=len(self._pending_permissions),
            grant_scope=str(req.get("grant_scope") or "legacy"),
        )


# TUI 入口：读取配置并启动 ShoreKeeperTuiApp
def run(config: ShoreKeeperConfig, replay_run_id: str | None = None) -> None:
    app = ShoreKeeperTuiApp(
        config.host, config.port, replay_run_id=replay_run_id,
        startup_root=None if replay_run_id else Path.cwd(),
    )
    app.run()
