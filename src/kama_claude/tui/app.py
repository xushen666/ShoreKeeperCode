from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal

from rich.markdown import Markdown
from rich.markup import escape
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.message import Message
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import Button, Footer, Input, Label, OptionList, Static, TextArea
from textual.widgets.option_list import Option

from kama_claude.core.bus.commands import (
    SessionGetHistoryResult,
    SessionListResult,
    WorkspaceListResult,
    WorkspaceRegisterResult,
)
from kama_claude.core.config import KamaConfig
from kama_claude.core.session.manager import SESSION_BUSY, SESSION_CLOSED
from kama_claude.core.session.model import SessionMode, SessionStatus
from kama_claude.core.skills.loader import SkillLoader
from kama_claude.core.transport.socket_client import IpcError, SocketClient
from kama_claude.core.workspace import WorkspaceInfo
from kama_claude.tui.knowledge import CitationList, KnowledgeScreen

log = logging.getLogger(__name__)

_STATUS_LABELS = {"active": "可继续", "waiting_for_input": "等待输入", "closed": "已结束"}
_PROMPT_TITLE = "输入消息 · Enter 发送 · ⌘/⇧/⌥+Enter 换行"


def _preview(s: str, n: int) -> str:
    return s[:n] + "…" if len(s) > n else s




def _params_str(params: dict[str, Any]) -> str:
    return json.dumps(params, ensure_ascii=False, indent=2)


# 从工具参数中提取最适合摘要展示的关键字段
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


class LLMStreamBlock(Static):
    """在同一个 Static widget 中累积 LLM 流式 token。"""

    DEFAULT_CSS = "LLMStreamBlock { padding: 0 2; color: $text; }"

    # 初始化为空文本块
    def __init__(self) -> None:
        super().__init__("", markup=False)
        self._text = ""
        self._finalized = False

    # 追加一个 token 并刷新显示
    def append_token(self, token: str) -> None:
        if self._finalized:
            return
        self._text += token
        self.update(self._text)

    # 将累积文本渲染为 Markdown，供流式块结束后显示
    def finalize_markdown(self) -> None:
        if self._finalized:
            return
        self._finalized = True
        if self._text.strip():
            self.update(Markdown(self._text, code_theme="monokai"))


class ToolCallBlock(Widget):
    """可折叠的工具调用块：折叠时显示摘要，点击后展开完整 params 和 output。"""

    DEFAULT_CSS = """
    ToolCallBlock { height: auto; padding: 0 2; color: $text-muted; }
    ToolCallBlock > .summary { color: $text-muted; }
    ToolCallBlock > .detail { display: none; padding: 0 2 0 4; color: $text-muted; }
    ToolCallBlock.expanded > .detail { display: block; }
    """

    # 初始化工具调用信息
    def __init__(self, tool_name: str, params: dict[str, Any]) -> None:
        super().__init__()
        self._tool_name = tool_name
        self._params = params
        self._params_full = _params_str(params)
        self._output = ""
        self._elapsed_ms = 0
        self._is_error = False
        self._finished = False

    def compose(self) -> ComposeResult:
        yield Static(self._summary(), classes="summary")
        yield Static("", classes="detail")

    # 生成摘要行文本
    def _summary(self) -> str:
        if self._tool_name == "note_save" and self._finished and not self._is_error:
            return f"  [green]remembered[/green]  [dim]{self._elapsed_ms}ms[/dim]"

        params_pre = _param_summary(self._tool_name, self._params)
        line = f"  [dim]tool[/dim] [bold]{self._tool_name}[/bold]"
        if params_pre:
            line += f"  [dim]{params_pre}[/dim]"
        if self._finished:
            color = "red" if self._is_error else "green"
            status = "failed" if self._is_error else "done"
            hint = "  [dim](click to expand)[/dim]" if self._output else ""
            line += f"  [{color}]{status}[/{color}]  [dim]{self._elapsed_ms}ms[/dim]{hint}"
        return line

    # 工具调用完成时更新结果并刷新摘要（widget 未挂载时跳过 DOM 更新）
    def set_result(self, output: str, elapsed_ms: int, *, is_error: bool = False) -> None:
        self._output = output
        self._elapsed_ms = elapsed_ms
        self._is_error = is_error
        self._finished = True
        if self.children:
            self.query_one(".summary", Static).update(self._summary())

    # 点击时切换展开/折叠状态
    def on_click(self) -> None:
        if not self._finished:
            return
        if "expanded" in self.classes:
            self.remove_class("expanded")
        else:
            detail = self.query_one(".detail", Static)
            detail.update(
                f"[dim]params[/dim]\n{self._params_full}\n\n"
                f"[dim]output[/dim]\n{self._output}\n\n"
                f"[dim]elapsed:[/dim] {self._elapsed_ms}ms"
            )
            self.add_class("expanded")


class PermissionSelect(Static):
    """内联权限选择控件：挂载在日志流中，键盘焦点无需 ModalScreen。"""

    can_focus = True

    DEFAULT_CSS = """
    PermissionSelect {
        height: auto;
        padding: 0 2;
        margin-bottom: 1;
    }
    """

    _CHOICES: tuple[tuple[str, str, str], ...] = (
        ("allow_once",   "Allow once",   "y / 1"),
        ("always_allow", "Always allow", "a / 2"),
        ("deny_once",    "Deny",         "n / 3"),
        ("always_deny",  "Always deny",  "d / 4"),
    )
    _KEY_MAP: dict[str, str] = {
        "y": "allow_once",  "1": "allow_once",
        "a": "always_allow","2": "always_allow",
        "n": "deny_once",   "3": "deny_once",
        "d": "always_deny", "4": "always_deny",
    }

    # 用户作出权限决策时发布，携带工具 ID 和决策字符串
    class Decided(Message):
        # 初始化决策消息，存储控件引用、工具 ID 和决策
        def __init__(self, widget: PermissionSelect, tool_use_id: str, decision: str) -> None:
            self.widget = widget
            self.tool_use_id = tool_use_id
            self.decision = decision
            super().__init__()

    # 初始化控件，存储工具 ID（用于 IPC 回复）
    def __init__(self, tool_use_id: str) -> None:
        super().__init__("")
        self._tool_use_id = tool_use_id
        self._cursor = 0

    def on_mount(self) -> None:
        self.update(self._render_ui())
        self.focus()
        log.debug(
            "PermissionSelect.on_mount  can_focus=%s  focused_after=%r",
            self.can_focus,
            self.app.focused,
        )
        self.app.call_after_refresh(self._log_deferred_focus)

    # 在下一帧记录焦点是否真正转移到本控件
    def _log_deferred_focus(self) -> None:
        log.debug(
            "PermissionSelect.deferred_focus  app.focused=%r  has_focus=%s  focusable=%s",
            self.app.focused,
            self.has_focus,
            self.focusable,
        )

    # 焦点到达时记录，用于确认 focus() 是否真正生效
    def on_focus(self, event: events.Focus) -> None:
        log.debug(
            "PermissionSelect.on_focus  has_focus=%s  app.focused=%r",
            self.has_focus,
            self.app.focused,
        )

    # 焦点离开时记录，用于追踪是否被其他控件抢走焦点
    def on_blur(self, event: events.Blur) -> None:
        log.debug("PermissionSelect.on_blur  app.focused=%r", self.app.focused)

    # 生成带光标高亮的选项列表文本
    def _render_ui(self) -> str:
        lines: list[str] = []
        for i, (_, label, key_hint) in enumerate(self._CHOICES):
            if i == self._cursor:
                lines.append(f"  [bold cyan]❯ {label}[/bold cyan]  [dim]{key_hint}[/dim]")
            else:
                lines.append(f"    {label}  [dim]{key_hint}[/dim]")
        lines.append("[dim]  ↑↓ navigate   enter confirm[/dim]")
        return "\n".join(lines)

    # 方向键导航；快捷键直接选择；enter 确认光标位置
    def on_key(self, event: events.Key) -> None:
        log.debug("PermissionSelect.on_key  key=%r  char=%r", event.key, event.character)
        key = event.key
        if key in ("up", "k"):
            event.stop()
            self._cursor = (self._cursor - 1) % len(self._CHOICES)
            self.update(self._render_ui())
        elif key in ("down", "j"):
            event.stop()
            self._cursor = (self._cursor + 1) % len(self._CHOICES)
            self.update(self._render_ui())
        elif key == "enter":
            event.stop()
            self._pick(self._CHOICES[self._cursor][0])
        else:
            decision = self._KEY_MAP.get(key)
            if decision is not None:
                event.stop()
                self._pick(decision)

    # 发布决策消息，由宿主 App 负责 IPC 回复和控件清理
    def _pick(self, decision: str) -> None:
        log.debug("PermissionSelect._pick  decision=%s", decision)
        self.post_message(self.Decided(self, self._tool_use_id, decision))


class PermissionBlock(Static):
    """日志里的权限审批摘要"""

    _LABEL_MAP: dict[str, str] = {
        "allow_once":   "allowed (once)",
        "always_allow": "always allowed",
        "deny_once":    "denied",
        "always_deny":  "always denied",
        "timeout":      "⏱ timed out",
    }
    LABEL_MAP = _LABEL_MAP

    # 子类提交消息：用户作出权限决策时发布
    class Resolved(Message):
        def __init__(self, block: PermissionBlock, decision: str) -> None:
            self.block = block
            self.decision = decision
            super().__init__()

    # 初始化审批块，记录工具 ID、名称和参数预览
    def __init__(self, tool_use_id: str, tool_name: str, param_preview: str) -> None:
        self._tool_use_id = tool_use_id
        self._tool_name = tool_name
        self._param_preview = param_preview
        self._resolved = False
        super().__init__(self._pending_text(), classes="log-line")

    def _pending_text(self) -> str:
        preview = f"  [dim]{self._param_preview}[/dim]" if self._param_preview else ""
        return f"[bold red]? permission[/bold red]  [bold]{self._tool_name}[/bold]{preview}"

    # 将块收缩为单行摘要并发布 Resolved 消息
    def _resolve(self, decision: str) -> None:
        if self._resolved:
            return
        self._resolved = True
        allowed = decision in ("allow_once", "always_allow")
        icon = "[bold green]✓[/bold green]" if allowed else "[bold red]✗[/bold red]"
        label = self._LABEL_MAP.get(decision, decision)
        preview = f"  [dim]{self._param_preview}[/dim]" if self._param_preview else ""
        self.update(
            f"{icon} permission  [bold]{self._tool_name}[/bold]{preview}  [dim]{label}[/dim]"
        )
        self.post_message(self.Resolved(self, decision))


class SlashCompleteWidget(Static):
    """斜杠命令自动补全弹出框：输入 / 时显示可用 skill 列表并支持键盘筛选与选择。"""

    can_focus = False

    DEFAULT_CSS = """
    SlashCompleteWidget {
        height: auto;
        padding: 0 1;
        margin: 0 2;
        background: $surface;
        border: round $surface-lighten-2;
    }
    """

    # 用户选中某条命令时发布
    class Selected(Message):
        # 初始化，携带被选中的 skill 名称
        def __init__(self, skill_name: str) -> None:
            self.skill_name = skill_name
            super().__init__()

    # 初始化，接收全量 (name, description) 列表
    def __init__(self, items: list[tuple[str, str]]) -> None:
        super().__init__("")
        self._all_items = items
        self._filtered: list[tuple[str, str]] = list(items)
        self._cursor = 0

    # 根据查询字符串筛选列表，重置光标并重新渲染
    def set_query(self, query: str) -> None:
        q = query.lower()
        self._filtered = [(n, d) for n, d in self._all_items if not q or q in n.lower()]
        self._cursor = min(self._cursor, max(0, len(self._filtered) - 1))
        if self.is_attached:
            self._redraw()

    # 向上移动光标并重新渲染
    def move_up(self) -> None:
        if self._filtered:
            self._cursor = (self._cursor - 1) % len(self._filtered)
            self._redraw()

    # 向下移动光标并重新渲染
    def move_down(self) -> None:
        if self._filtered:
            self._cursor = (self._cursor + 1) % len(self._filtered)
            self._redraw()

    # 选中当前光标项并发布 Selected 消息
    def select_current(self) -> None:
        if self._filtered:
            self.post_message(self.Selected(self._filtered[self._cursor][0]))

    # 返回当前是否有可选项
    def has_selection(self) -> bool:
        return len(self._filtered) > 0

    def on_mount(self) -> None:
        self._redraw()

    # 渲染筛选后的命令列表，高亮当前光标项
    def _redraw(self) -> None:
        if not self._filtered:
            self.update("[dim]  no matching commands[/dim]")
            return
        lines: list[str] = []
        for i, (name, desc) in enumerate(self._filtered):
            desc_part = f"  [dim]{desc}[/dim]" if desc else ""
            if i == self._cursor:
                lines.append(f"  [bold cyan]❯ /{name}[/bold cyan]{desc_part}")
            else:
                lines.append(f"    [cyan]/{name}[/cyan]{desc_part}")
        lines.append("[dim]  ↑↓ navigate   tab/enter select   esc dismiss[/dim]")
        self.update("\n".join(lines))


class ChatTextArea(TextArea):
    """支持 Enter 提交、Cmd/Shift/Alt+Enter 换行的多行聊天输入框。"""

    DEFAULT_CSS = """
    ChatTextArea {
        height: auto;
        min-height: 3;
        max-height: 12;
        border: round $surface-lighten-2;
        background: $background;
        padding: 0 1;
        margin: 1 2;
        scrollbar-size-vertical: 1;
    }
    ChatTextArea:focus {
        border: round $accent;
        background: $background;
    }
    """

    session_id: str | None = None

    # 子类自定义的提交消息，供宿主 App 监听
    class Submitted(Message):
        # 保存提交时的会话与输入内容
        def __init__(self, area: ChatTextArea) -> None:
            self.text_area = area
            self.value = area.text
            self.session_id = area.session_id
            super().__init__()

    # 输入内容以 / 开头且无空格时发布，query 为 / 之后的字符串（可为空串）；None 表示收起弹窗
    class SlashChanged(Message):
        def __init__(self, query: str | None) -> None:
            self.query = query
            super().__init__()

    # 文本变化时检测 / 前缀，通知宿主 App 更新自动补全弹窗
    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        text = self.text
        if text.startswith("/") and " " not in text:
            self.post_message(ChatTextArea.SlashChanged(query=text[1:]))
        else:
            self.post_message(ChatTextArea.SlashChanged(query=None))

    # Enter 提交；↑↓/Tab/Esc 路由到自动补全弹窗；Cmd/Shift/Alt+Enter 插入换行；其余键交回 TextArea
    async def _on_key(self, event: events.Key) -> None:
        key = event.key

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
            if not self.disabled and not self.read_only and self.text.strip():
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
            elif key == "down":
                event.stop()
                event.prevent_default()
                popup.move_down()
                return
            elif key == "tab":
                event.stop()
                event.prevent_default()
                popup.select_current()
                return
            elif key == "escape":
                event.stop()
                event.prevent_default()
                self.post_message(ChatTextArea.SlashChanged(query=None))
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
        border: round $accent;
        background: $surface;
    }
    #workspace-form Input { margin: 1 0 0 0; }
    #workspace-form Horizontal { height: auto; margin: 1 0 0 0; }
    #workspace-form Button { margin-right: 1; }
    #workspace-feedback { height: auto; color: $error; }
    """

    # 保存本次登记使用的后台连接
    def __init__(self, client: SocketClient) -> None:
        super().__init__()
        self._client = client

    # 显示项目名称、已有目录和表单操作
    def compose(self) -> ComposeResult:
        with Vertical(id="workspace-form"):
            yield Label("登记项目")
            yield Input(placeholder="项目名称", id="workspace-name")
            yield Input(placeholder="已有工作区的绝对路径", id="workspace-root")
            yield Static(id="workspace-feedback", markup=False)
            with Horizontal():
                yield Button("登记", variant="primary", id="workspace-submit")
                yield Button("取消", id="workspace-cancel")

    # 将键盘焦点放到项目名称
    def on_mount(self) -> None:
        self.query_one("#workspace-name", Input).focus()

    # 关闭登记表单
    def action_cancel(self) -> None:
        self.dismiss(None)

    # 在名称中按 Enter 移到目录，在目录中按 Enter 提交
    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "workspace-name":
            self.query_one("#workspace-root", Input).focus()
        else:
            await self._register()

    # 处理登记和取消按钮
    async def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "workspace-submit":
            await self._register()
        else:
            self.action_cancel()

    # 由后台校验目录并登记项目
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
            result = WorkspaceRegisterResult.model_validate(
                await self._client.send_command("workspace.register", {"name": name, "root": root})
            )
        except (IpcError, OSError, ValueError) as exc:
            feedback.update(f"登记项目失败。{exc}")
            submit.disabled = False
        else:
            self.dismiss(result.workspace)


class KamaTuiApp(App[None]):
    """KamaClaude TUI：终端滚屏风格，实时展示 agent 执行过程。"""

    TITLE = "KamaClaude"
    BINDINGS = [
        Binding("ctrl+p", "show_workspaces", "项目", priority=True),
        Binding("ctrl+o", "show_sessions", "会话列表", priority=True),
        Binding("ctrl+b", "bind_workspace", "归入项目", priority=True),
        Binding("ctrl+k", "show_knowledge", "记忆与知识库", priority=True),
        Binding("ctrl+e", "close_session", "结束会话", priority=True),
        Binding("ctrl+r", "reopen_session", "继续此会话", priority=True),
        Binding("ctrl+q", "quit", "退出", priority=True),
    ]
    CSS = """
    Screen { background: $background; }
    #header {
        height: 1;
        background: $surface;
        color: $text;
        padding: 0 1;
    }
    #log-view {
        height: 1fr;
        scrollbar-size-vertical: 1;
        scrollbar-size-horizontal: 1;
    }
    #session-list { height: 1fr; margin: 1 2; }
    #session-status { height: auto; padding: 0 2 1 2; }
    #banner { padding: 1 2 0 2; }
    Static.user-turn { color: $text; padding: 1 2 0 2; }
    Static.run-header { color: $text-muted; padding: 1 2 0 2; }
    Static.step-divider { color: $text-muted; padding: 0 2; }
    Static.run-ok { color: green; padding: 0 2 1 2; }
    Static.run-err { color: red; padding: 0 2 1 2; }
    Static.usage { padding: 0 2; }
    Static.log-line { padding: 0 2; }
    """

    _BANNER = (
        "[bold cyan]"
        "██╗  ██╗ █████╗ ███╗   ███╗ █████╗  ██████╗██╗      █████╗ ██╗   ██╗██████╗ ███████╗\n"
        "██║ ██╔╝██╔══██╗████╗ ████║██╔══██╗██╔════╝██║     ██╔══██╗██║   ██║██╔══██╗██╔════╝\n"
        "█████╔╝ ███████║██╔████╔██║███████║██║     ██║     ███████║██║   ██║██║  ██║█████╗  \n"
        "██╔═██╗ ██╔══██║██║╚██╔╝██║██╔══██║██║     ██║     ██╔══██║██║   ██║██║  ██║██╔══╝  \n"
        "██║  ██╗██║  ██║██║ ╚═╝ ██║██║  ██║╚██████╗███████╗██║  ██║╚██████╔╝██████╔╝███████╗\n"
        "╚═╝  ╚═╝╚═╝  ╚═╝╚═╝     ╚═╝╚═╝  ╚═╝ ╚═════╝╚══════╝╚═╝  ╚═╝ ╚═════╝ ╚═════╝ ╚══════╝\n"
        "[/bold cyan]"
        "[dim]  输入消息开始对话  ·  键入 / 查看命令[/dim]"
    )

    # 初始化连接参数和 TUI 内部状态
    def __init__(self, host: str, port: int, replay_run_id: str | None = None) -> None:
        super().__init__()
        self._host = host
        self._port = port
        self._replay_run_id = replay_run_id
        self._client: SocketClient | None = None
        self._current_llm: LLMStreamBlock | None = None
        self._pending_tool_blocks: dict[str, ToolCallBlock] = {}
        self._pending_permission_blocks: dict[str, PermissionBlock] = {}
        self._permission_selects: dict[str, PermissionSelect] = {}
        self._run_sessions: dict[str, str] = {}
        self._session_id: str | None = None
        self._session_mode: SessionMode | None = None
        self._session_status: SessionStatus | None = None
        self._workspace: WorkspaceInfo | None = None
        self._workspace_choices: dict[str, WorkspaceInfo] = {}
        self._showing_workspaces = False
        self._session_to_bind: str | None = None
        self._connected_before = False
        self._opening_events: list[dict[str, Any]] | None = None
        self._receiving_replay = False
        self._busy = False
        self._last_context_pct: float = 0.0
        self._slash_items: list[tuple[str, str]] = []
        self._subagent_run_ids: dict[str, str] = {}  # child run_id -> description
        self._subagent_start_times: dict[str, float] = {}  # child run_id -> start time

    # 创建会话列表、聊天区域与快捷键提示
    def compose(self) -> ComposeResult:
        yield Label("[bold]KamaClaude[/bold]  [dim]connecting...[/dim]", id="header")
        yield OptionList(id="session-list", disabled=True)
        yield Static("正在连接后台…", id="session-status", markup=False)
        yield VerticalScroll(id="log-view")
        yield ChatTextArea(id="prompt", show_line_numbers=False)
        yield Footer()

    # 启动连接任务并显示会话选择界面
    def on_mount(self) -> None:
        self._slash_items = self._build_slash_items()
        self._display_sessions(True)
        self.run_worker(self._socket_loop(), exclusive=True, name="socket")
        prompt = self.query_one("#prompt", ChatTextArea)
        prompt.disabled = True

    # 构建斜杠命令候选列表：内建命令 + 所有已注册 skill
    def _build_slash_items(self) -> list[tuple[str, str]]:
        items = [("compact", "compress context window"), ("knowledge", "打开记忆与知识库")]
        if self._workspace is not None and self._session_id is not None:
            items.append(("notes", "查看当前会话笔记"))
        workspace_root = Path(self._workspace.root) if self._workspace is not None else None
        try:
            loader = SkillLoader(workspace_root=workspace_root)
            for skill in loader.list_all_skills():
                desc = skill.description.splitlines()[0] if skill.description else ""
                if len(desc) > 60:
                    desc = desc[:57] + "..."
                items.append((skill.name, desc))
        except Exception:
            pass
        return items

    # 根据 / 前缀查询字符串挂载、更新或移除自动补全弹窗
    def on_chat_text_area_slash_changed(self, event: ChatTextArea.SlashChanged) -> None:
        query = event.query
        if query is None or not self._can_send():
            try:
                self.query_one(SlashCompleteWidget).remove()
            except NoMatches:
                pass
            return
        try:
            popup = self.query_one(SlashCompleteWidget)
            popup.set_query(query)
        except NoMatches:
            popup = SlashCompleteWidget(self._slash_items)
            self.mount(popup, before="#prompt")
            popup.set_query(query)

    # 用户选中自动补全项后将 /{name} 填入输入框并移除弹窗
    def on_slash_complete_widget_selected(self, event: SlashCompleteWidget.Selected) -> None:
        prompt = self._prompt()
        if prompt is not None and self._can_send():
            prompt.text = f"/{event.skill_name} "
            prompt.move_cursor(prompt.document.end)
        try:
            self.query_one(SlashCompleteWidget).remove()
        except NoMatches:
            pass

    # 根据连接、会话和审批状态判断输入框能否提交
    def _can_send(self) -> bool:
        return (
            self._client is not None
            and self._session_id is not None
            and self._session_mode == "chat"
            and self._session_status != "closed"
            and not self._busy
            and not self._permission_selects
        )

    # 根据当前界面和会话状态显示可执行的快捷键
    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if isinstance(self.screen, KnowledgeScreen) and action in {
            "show_workspaces", "show_sessions", "bind_workspace", "show_knowledge",
            "close_session", "reopen_session",
        }:
            return False
        if action == "show_knowledge":
            return (
                self._client is not None
                and not self._showing_workspaces
                and not isinstance(self.screen, WorkspaceRegisterScreen)
            )
        if action in {"show_sessions", "show_workspaces"}:
            return self._client is not None and not isinstance(self.screen, WorkspaceRegisterScreen)
        if action == "bind_workspace":
            return (
                self._client is not None
                and self._workspace is None
                and self._session_id is not None
                and not self._busy
            )
        if action == "close_session":
            return self._can_send()
        if action == "reopen_session":
            return self._session_id is not None and self._session_mode == "chat" and (
                self._session_status == "closed"
            )
        return super().check_action(action, parameters)

    # 切换会话选择与聊天日志的显示区域
    def _display_sessions(self, show: bool) -> None:
        self.query_one("#session-list").display = show
        self.query_one("#session-status").display = show
        self.query_one("#log-view").display = not show
        self.query_one("#prompt").display = not show
        self.refresh_bindings()

    # 移除旧会话的日志、输入及审批控件
    async def _clear_chat(self) -> None:
        self._session_id = None
        self._session_mode = None
        self._session_status = None
        self._busy = False
        self._last_context_pct = 0.0
        self._current_llm = None
        self._pending_tool_blocks.clear()
        self._pending_permission_blocks.clear()
        self._permission_selects.clear()
        self._subagent_run_ids.clear()
        self._subagent_start_times.clear()
        prompt = self.query_one("#prompt", ChatTextArea)
        prompt.session_id = None
        prompt.text = ""
        prompt.disabled = True
        await self.query(PermissionSelect).remove()
        await self.query(SlashCompleteWidget).remove()
        await self.query_one("#log-view", VerticalScroll).remove_children()

    # 打开项目列表供用户选择或登记
    async def action_show_workspaces(self) -> None:
        await self._show_workspaces()

    # 打开与当前项目和会话关联的知识库管理界面
    def action_show_knowledge(self) -> None:
        self._show_knowledge()

    # 打开知识库、当前会话笔记或答复中的引用
    def _show_knowledge(
        self, citation: dict[str, Any] | None = None,
        *, initial_view: Literal["memories", "notes"] = "memories",
    ) -> None:
        if self._client is not None:
            self.push_screen(KnowledgeScreen(
                self._client, self._workspace, self._session_id,
                citation=citation, initial_view=initial_view,
            ))

    # 为当前未归属的会话打开项目选择
    async def action_bind_workspace(self) -> None:
        if self._workspace is None and self._session_id is not None and not self._busy:
            await self._show_workspaces(self._session_id)

    # 以项目列表替换会话选择界面
    async def _show_workspaces(
        self, session_to_bind: str | None = None, *, legacy_if_empty: bool = False,
    ) -> None:
        client = self._client
        if client is None:
            return
        self._showing_workspaces = True
        self._session_to_bind = session_to_bind
        picker = self.query_one("#session-list", OptionList)
        status = self.query_one("#session-status", Static)
        picker.disabled = True
        self._display_sessions(True)
        await self._clear_chat()
        self._update_header("projects")
        status.update("正在读取项目…")
        picker.clear_options()
        picker.add_option(Option("登记项目", id="workspace-register"))
        picker.add_option(Option("未归属会话", id="workspace-legacy"))
        self._workspace_choices.clear()
        try:
            result = WorkspaceListResult.model_validate(
                await client.send_command("workspace.list", {})
            )
        except (IpcError, OSError, ValueError) as exc:
            status.update(f"读取项目列表失败。{exc}")
        else:
            if legacy_if_empty and not result.workspaces:
                await self.action_show_sessions()
                return
            for workspace in result.workspaces:
                self._workspace_choices[workspace.workspace_id] = workspace
                label = Text(f"{workspace.name}\n{workspace.root}")
                picker.add_option(Option(label, id=workspace.workspace_id))
            if session_to_bind is None:
                status.update("↑↓ 选择项目 · Enter 打开")
            else:
                status.update("↑↓ 选择目标项目 · Enter 将会话归入该项目")
        picker.disabled = False
        picker.highlighted = 0
        picker.focus()

    # 更新项目列表以显示刚登记的目录
    async def _workspace_registered(self, workspace: WorkspaceInfo | None) -> None:
        if workspace is not None:
            await self._show_workspaces(self._session_to_bind)
            picker = self.query_one("#session-list", OptionList)
            if workspace.workspace_id in self._workspace_choices:
                picker.highlighted = picker.get_option_index(workspace.workspace_id)

    # 解释项目选择并提交用户明确选择的会话归属
    async def _select_workspace(self, client: SocketClient, option_id: str) -> None:
        if option_id == "workspace-register":
            self.push_screen(WorkspaceRegisterScreen(client), self._workspace_registered)
            return
        if option_id == "workspace-legacy":
            self._workspace = None
        else:
            workspace = self._workspace_choices[option_id]
            if self._session_to_bind is not None:
                await client.send_command(
                    "session.bind_workspace",
                    {"session_id": self._session_to_bind, "workspace_id": workspace.workspace_id},
                )
            self._workspace = workspace
        await self.action_show_sessions()

    # 拉取会话列表并把键盘焦点交给列表
    async def action_show_sessions(self) -> None:
        client = self._client
        if client is None:
            return
        self._showing_workspaces = False
        self._session_to_bind = None
        picker = self.query_one("#session-list", OptionList)
        status = self.query_one("#session-status", Static)
        picker.disabled = True
        self._display_sessions(True)
        await self._clear_chat()
        self._update_header("sessions")
        status.update("正在读取会话…")
        picker.clear_options()
        scope = self._workspace.name if self._workspace else "未归属会话"
        picker.add_option(Option("新建会话", id="new"))
        workspace_id = self._workspace.workspace_id if self._workspace else None
        try:
            result = SessionListResult.model_validate(
                await client.send_command("session.list", {"workspace_id": workspace_id})
            )
        except (IpcError, OSError, ValueError) as exc:
            status.update(f"读取会话列表失败。{exc}")
        else:
            for session in result.sessions:
                title = " ".join(session.title.split()) or session.session_id
                state = "运行中" if session.busy else _STATUS_LABELS[session.status]
                if session.mode == "one_shot":
                    state = f"一次性运行 · {state}"
                label = Text(f"{title}\n{session.updated_at} · {state}")
                picker.add_option(Option(label, id=session.session_id))
            status.update(f"{scope} · ↑↓ 选择会话 · Enter 打开 · Ctrl+P 项目")
        picker.disabled = False
        picker.highlighted = 0
        picker.focus()

    # 打开选中的旧会话，或按显式选择建立新聊天
    async def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if isinstance(event.option_list, CitationList):
            self._show_knowledge(event.option_list.citations[event.option_index])
            return
        client = self._client
        session_id = event.option_id
        if client is None or session_id is None or event.option_list.disabled:
            return
        picker = event.option_list
        picker.disabled = True
        status = self.query_one("#session-status", Static)
        if self._showing_workspaces:
            try:
                await self._select_workspace(client, session_id)
            except (IpcError, OSError, ValueError) as exc:
                status.update(f"打开项目失败。{exc}")
            finally:
                picker.disabled = False
            return
        status.update("正在打开会话…")
        try:
            if session_id == "new":
                params = {"mode": "chat"}
                if self._workspace is not None:
                    params["workspace_id"] = self._workspace.workspace_id
                created = await client.send_command("session.create", params)
                session_id = str(created["session_id"])
            await self._open_session(client, session_id)
        except (IpcError, OSError, ValueError) as exc:
            status.update(f"打开会话失败。{exc}")
        finally:
            picker.disabled = False
            if picker.display:
                picker.focus()

    # 读取历史快照，在同一视图继续接收该会话的事件
    async def _open_session(self, client: SocketClient, session_id: str) -> None:
        buffered: list[dict[str, Any]] = []
        self._opening_events = buffered
        try:
            result = SessionGetHistoryResult.model_validate(await client.send_command(
                "session.get_history", {"session_id": session_id},
            ))
            session = result.session
            if session is None:
                raise ValueError("后台未返回会话状态")
        except (IpcError, OSError, ValueError):
            for event in buffered:
                self._route_event(event)
            raise
        finally:
            self._opening_events = None
        self._session_id = session.session_id
        self._session_mode = session.mode
        self._session_status = session.status
        self._busy = session.busy
        self._slash_items = self._build_slash_items()
        self._run_sessions.update(dict.fromkeys(session.run_ids, session.session_id))
        self._display_sessions(False)
        self._append(Static(self._BANNER, id="banner"))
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
        self._refresh_chat()

    # 渲染历史中的用户文字和助手回复
    def _append_history(self, message: dict[str, Any]) -> None:
        content = message["content"]
        if isinstance(content, list):
            content = "\n\n".join(block["text"] for block in content if block["type"] == "text")
        if not content:
            return
        if message["role"] == "user":
            self._append(Static(f"[bold]>[/bold] {escape(content)}", classes="user-turn"))
        else:
            block = LLMStreamBlock()
            block.append_token(content)
            block.finalize_markdown()
            self._append(block)

    # 更新聊天输入框状态及当前可执行的操作
    def _refresh_chat(self) -> None:
        prompt = self._prompt()
        if prompt is None:
            return
        can_send = self._can_send()
        prompt.session_id = self._session_id
        prompt.disabled = not can_send
        prompt.read_only = not can_send
        if self._session_mode == "one_shot":
            state, title = "read only", "一次性运行 · 只读历史"
        elif self._session_status == "closed":
            state, title = "closed", "已结束 · Ctrl+R 继续此会话"
        elif self._permission_selects:
            state, title = "running", "等待审批"
        elif self._busy:
            state, title = "running", "正在运行…"
        else:
            state, title = "ready", _PROMPT_TITLE
        prompt.border_title = title
        self._update_header(state)
        self.refresh_bindings()
        if can_send and not isinstance(self.focused, CitationList):
            prompt.focus()

    # 结束当前聊天并保留只读历史
    async def action_close_session(self) -> None:
        if self._can_send():
            await self._change_session_status("session.close")

    # 明确重新打开已结束的旧聊天
    async def action_reopen_session(self) -> None:
        if self._session_mode == "chat" and self._session_status == "closed":
            await self._change_session_status("session.reopen")

    # 执行会话状态命令并提示失败原因
    async def _change_session_status(self, method: str) -> None:
        if self._client is None or self._session_id is None:
            return
        try:
            await self._client.send_command(method, {"session_id": self._session_id})
        except (IpcError, OSError) as exc:
            self._append(Static(f"更新会话状态失败。{exc}", classes="log-line", markup=False))

    # 将输入框提交内容发送给当前 chat session；用 worker 发送，避免 await 阻塞 App 消息泵
    def on_chat_text_area_submitted(self, event: ChatTextArea.Submitted) -> None:
        content = event.value.strip()
        client, session_id = self._client, self._session_id
        if (
            not content
            or client is None
            or session_id is None
            or session_id != event.session_id
            or not self._can_send()
        ):
            return
        event.text_area.text = ""
        if content == "/knowledge":
            self._show_knowledge()
            return
        if content == "/notes":
            if self._workspace is not None:
                self._show_knowledge(initial_view="notes")
            else:
                self._append(Static("按 Ctrl+B 将会话归入项目后打开会话笔记。",
                                    classes="log-line", markup=False))
            return
        self._busy = True
        self._refresh_chat()
        if content == "/compact":
            self.run_worker(self._do_compact(client, session_id), name="compact")
        else:
            self.run_worker(self._do_send_message(client, session_id, content), name="send_message")

    # 在 worker 中执行手动压缩命令，完成后显示结果横幅
    async def _do_compact(self, client: SocketClient, session_id: str) -> None:
        if self._is_current_view(client, session_id):
            self._append(Static("[dim]⚡ compacting context...[/dim]", classes="log-line"))
        try:
            result = await client.send_command(
                "session.compact", {"session_id": session_id, "focus": ""},
            )
        except (IpcError, OSError) as exc:
            if self._is_current_view(client, session_id):
                self._append(Static(f"压缩上下文失败。{exc}", classes="log-line", markup=False))
        else:
            if not self._is_current_view(client, session_id):
                return
            summary_tokens = result.get("summary_tokens", 0)
            saved_tokens = result.get("saved_tokens", 0)
            self._last_context_pct = 0.0
            self._append(Static(
                f"[bold cyan]⚡ Context compacted[/bold cyan]"
                f"  [dim]summary={summary_tokens} tokens  saved≈{saved_tokens} tokens[/dim]",
                classes="log-line",
            ))
        finally:
            if self._is_current_view(client, session_id):
                self._busy = False
                self._refresh_chat()

    # 判定 IPC 返回是否仍属于当前连接和会话
    def _is_current_view(self, client: SocketClient, session_id: str) -> bool:
        return client is self._client and session_id == self._session_id

    # 在 worker 中执行 IPC 发送，使 App 消息泵在 agent 运行期间仍能处理键盘/焦点等消息
    async def _do_send_message(self, client: SocketClient, session_id: str, content: str) -> None:
        try:
            await client.send_command(
                "session.send_message", {"session_id": session_id, "content": content},
            )
        except (IpcError, OSError) as exc:
            if not self._is_current_view(client, session_id):
                return
            code = exc.code if isinstance(exc, IpcError) else None
            self._busy = False
            if code == SESSION_CLOSED:
                self._session_status = "closed"
            self._append(Static(f"发送消息失败。{exc}", classes="log-line", markup=False))
            if code == SESSION_BUSY:
                await self._refresh_busy_status(client, session_id)
            if self._is_current_view(client, session_id):
                self._refresh_chat()

    # 从后台确认繁忙的会话是否正在执行消息
    async def _refresh_busy_status(self, client: SocketClient, session_id: str) -> None:
        try:
            result = SessionGetHistoryResult.model_validate(await client.send_command(
                "session.get_history", {"session_id": session_id},
            ))
        except (IpcError, OSError) as exc:
            if self._is_current_view(client, session_id):
                self._append(Static(f"读取会话状态失败。{exc}", classes="log-line", markup=False))
            return
        if self._is_current_view(client, session_id) and result.session is not None:
            self._busy = result.session.busy
            self._session_status = result.session.status

    # 只允许当前界面中的审批控件向后台提交决策
    async def on_permission_select_decided(self, msg: PermissionSelect.Decided) -> None:
        tool_use_id = msg.tool_use_id
        client = self._client
        if client is None or self._permission_selects.get(tool_use_id) is not msg.widget:
            return
        msg.widget.disabled = True
        try:
            await client.send_command(
                "permission.respond", {"tool_use_id": tool_use_id, "decision": msg.decision},
            )
        except (IpcError, OSError) as exc:
            if self._permission_selects.get(tool_use_id) is msg.widget:
                msg.widget.disabled = False
                msg.widget.focus()
                self._append(Static(f"提交审批失败。{exc}", classes="log-line", markup=False))

    # 向日志视图追加一个 widget 并滚动到底部
    def _append(self, widget: Widget) -> None:
        log_view = self.query_one("#log-view", VerticalScroll)
        log_view.mount(widget)
        log_view.scroll_end(animate=False)

    # 结束当前 LLM 流式块（下一个 token 将开启新块）
    def _break_llm(self) -> None:
        if self._current_llm is not None:
            self._current_llm.finalize_markdown()
        self._current_llm = None

    # 将选择控件挂载到 Screen 顶层（#prompt 之前），避免 VerticalScroll 争抢焦点
    def _mount_permission_select(self, select: PermissionSelect) -> None:
        self.mount(select, before="#prompt")

    # 安全获取输入框，便于组件测试中未挂载时跳过 UI 操作
    def _prompt(self) -> ChatTextArea | None:
        try:
            return self.query_one("#prompt", ChatTextArea)
        except NoMatches:
            return None

    # 生成 context 占用率的彩色进度条字符串
    def _render_ctx_bar(self, pct: float) -> str:
        filled = int(pct * 20)
        bar = "█" * filled + "░" * (20 - filled)
        label = f"ctx:{pct * 100:.1f}%"
        if pct >= 0.85:
            color = "bold red"
        elif pct >= 0.70:
            color = "yellow"
        else:
            color = "dim"
        return f"[{color}]{label} {bar}[/{color}]"

    # 根据连接和运行状态刷新顶部标题
    def _update_header(self, state: str) -> None:
        try:
            header = self.query_one("#header", Label)
        except NoMatches:
            return
        session = f"  [dim]{self._session_id}[/dim]" if self._session_id else ""
        workspace = f"  {escape(self._workspace.name)}" if self._workspace is not None else ""
        color = {
            "ready": "green",
            "running": "yellow",
            "disconnected": "red",
            "connecting": "dim",
        }.get(state, "dim")
        header.update(
            f"[bold]KamaClaude[/bold]  [dim]{self._host}:{self._port}[/dim]"
            f"{workspace}{session}  [{color}]{state}[/{color}]"
        )

    # 管理 SocketClient 生命周期：连接、订阅事件、断线重连
    async def _socket_loop(self) -> None:
        while True:
            client = SocketClient(self._host, self._port)
            try:
                await client.connect()
            except OSError:
                log.warning("connection refused %s:%s, retrying", self._host, self._port)
                self._update_header("disconnected")
                self.query_one("#session-status", Static).update("后台未连接，正在重试…")
                await asyncio.sleep(2)
                continue

            log.info("connected to %s:%s", self._host, self._port)
            self._update_header("connecting")
            client.on_event(self._on_socket_event)
            loop_task = asyncio.create_task(client.run_event_loop())
            disconnect_message = "后台未连接，正在重试…"
            try:
                params: dict[str, Any] = {
                    "topics": [
                        "session.*",
                        "run.*",
                        "step.*",
                        "tool.*",
                        "llm.token",
                        "llm.usage",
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
                    self._display_sessions(False)
                    self.query_one("#prompt", ChatTextArea).display = False
                    self._receiving_replay = True
                await client.send_command("event.subscribe", params)
                self._client = client
                self._receiving_replay = False
                if self._replay_run_id is None:
                    if self._connected_before:
                        await self.action_show_sessions()
                    else:
                        await self._show_workspaces(legacy_if_empty=True)
                        self._connected_before = True
                else:
                    self._replay_run_id = None
                    self._break_llm()
                    self._update_header("replay")
                    self.refresh_bindings()
                await loop_task
            except (IpcError, OSError) as exc:
                disconnect_message = f"连接后台失败。{exc}"
            finally:
                self._client = None
                self._receiving_replay = False
                self._run_sessions.clear()
                if not loop_task.done():
                    loop_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await loop_task
                with suppress(ConnectionError):
                    await client.close()

            self.query_one("#session-list", OptionList).disabled = True
            self._display_sessions(True)
            self.query_one("#session-status", Static).update(disconnect_message)
            await self._clear_chat()
            self._update_header("disconnected")
            if isinstance(self.screen, (WorkspaceRegisterScreen, KnowledgeScreen)):
                await self.pop_screen()
            await asyncio.sleep(2)

    # 保存加载历史期间到达的事件，其余事件立即进入会话筛选
    async def _on_socket_event(self, event: dict[str, Any]) -> None:
        if self._receiving_replay:
            if event["type"].startswith(("permission.", "session.")):
                return
            run_id = event.get("run_id")
            if (
                self._replay_run_id in (run_id, event.get("parent_run_id"))
                or run_id in self._subagent_run_ids
            ):
                self._handle_event(event)
        elif self._opening_events is not None:
            self._opening_events.append(event)
        else:
            self._route_event(event)

    # 按会话和父运行确定事件归属，只渲染当前会话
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

    # 渲染对应会话的事件
    def _handle_event(self, event: dict[str, Any]) -> None:
        t = event.get("type", "")

        if t == "llm.token":
            token = event.get("token", "")
            if self._current_llm is None:
                llm_block = LLMStreamBlock()
                self._append(llm_block)
                self._current_llm = llm_block
            self._current_llm.append_token(token)
            if citations := event.get("citations"):
                self._break_llm()
                self._append(CitationList(citations))
            return

        self._break_llm()

        if t == "session.message_received":
            self._busy = True
            self._append_history({"role": "user", "content": event["content"]})
            self._refresh_chat()

        elif t == "session.waiting_for_input":
            self._busy = False
            self._session_status = "waiting_for_input"
            self._refresh_chat()

        elif t == "session.closed":
            self._busy = False
            self._session_status = "closed"
            self._refresh_chat()

        elif t == "session.resumed" and self._session_status == "closed":
            self._session_status = "waiting_for_input"
            self._refresh_chat()

        elif t == "run.started":
            run_id = event.get("run_id", "")
            goal = event.get("goal", "")
            self._append(Static(
                f"[dim]run[/dim]  [cyan]{run_id}[/cyan]  [dim]{escape(_preview(goal, 96))}[/dim]",
                classes="run-header",
            ))

        elif t == "skill.invoked":
            skill_name = event.get("skill_name", "")
            arguments = event.get("arguments", "")
            args_preview = _preview(arguments, 80) if arguments else ""
            args_part = f"  [dim]{args_preview}[/dim]" if args_preview else ""
            self._append(Static(
                f"[bold cyan]/{skill_name}[/bold cyan]{args_part}",
                classes="log-line",
            ))

        elif t == "subagent.started":
            run_id = event.get("run_id", "")
            description = event.get("description", "")
            self._subagent_run_ids[run_id] = description
            self._subagent_start_times[run_id] = time.monotonic()
            short_id = run_id[:8] if len(run_id) >= 8 else run_id
            self._append(Static(
                f"[dim]┌─[/dim] [cyan]{_preview(description, 72)}[/cyan]  [dim]{short_id}[/dim]",
                classes="log-line",
            ))

        elif t == "subagent.finished":
            run_id = event.get("run_id", "")
            status = event.get("status", "")
            description = self._subagent_run_ids.pop(run_id, event.get("description", ""))
            start = self._subagent_start_times.pop(run_id, None)
            elapsed = f"  [dim]{time.monotonic() - start:.1f}s[/dim]" if start is not None else ""
            desc_part = f"[cyan]{_preview(description, 72)}[/cyan]{elapsed}"
            if status == "success":
                self._append(Static(
                    f"[dim]└─[/dim] [bold green]✓[/bold green] {desc_part}",
                    classes="log-line",
                ))
            else:
                self._append(Static(
                    f"[dim]└─[/dim] [bold red]✗[/bold red] {desc_part}",
                    classes="log-line",
                ))

        elif t == "step.started":
            run_id = event.get("run_id", "")
            if run_id in self._subagent_run_ids:
                return
            step = event.get("step", "")
            self._append(Static(
                f"[dim]step {step}[/dim]",
                classes="step-divider",
            ))

        elif t == "tool.call_started":
            tool_use_id = str(event.get("tool_use_id", ""))
            tool_name = str(event.get("tool_name", ""))
            params = event.get("params") or {}
            run_id = event.get("run_id", "")
            tc_block = ToolCallBlock(tool_name, params)
            if run_id in self._subagent_run_ids:
                tc_block.styles.padding = (0, 2, 0, 6)
            self._pending_tool_blocks[tool_use_id] = tc_block
            self._append(tc_block)

        elif t == "tool.call_finished":
            tool_use_id = str(event.get("tool_use_id", ""))
            elapsed_ms = int(event.get("elapsed_ms") or 0)
            output = str(event.get("output") or "")
            if tool_use_id in self._pending_tool_blocks:
                tc_done = self._pending_tool_blocks.pop(tool_use_id)
                tc_done.set_result(output, elapsed_ms)

        elif t == "tool.call_failed":
            tool_use_id = str(event.get("tool_use_id", ""))
            elapsed_ms = int(event.get("elapsed_ms") or 0)
            error_msg = str(event.get("error_message") or "")
            if tool_use_id in self._pending_tool_blocks:
                tc_done = self._pending_tool_blocks.pop(tool_use_id)
                tc_done.set_result(error_msg, elapsed_ms, is_error=True)

        elif t == "run.finished":
            status = event.get("status", "")
            steps = event.get("steps", 0)
            reason = event.get("reason") or ""
            if status == "success":
                self._append(Static(
                    f"[bold green]✓ completed[/bold green]  [dim]{steps} steps[/dim]",
                    classes="run-ok",
                ))
            else:
                detail = f"  [dim]{reason}[/dim]" if reason else ""
                self._append(Static(
                    f"[bold red]✗ failed[/bold red]{detail}  [dim]{steps} steps[/dim]",
                    classes="run-err",
                ))

        elif t == "llm.usage":
            run_id = event.get("run_id", "")
            if run_id in self._subagent_run_ids:
                return
            pct = float(event.get("context_pct") or 0.0)
            self._last_context_pct = pct
            ctx_bar = self._render_ctx_bar(pct)
            self._append(Static(
                f"[dim]  tokens  "
                f"in={event.get('input_tokens')} "
                f"out={event.get('output_tokens')} "
                f"cache={event.get('cache_read_input_tokens')}[/dim]"
                f"  {ctx_bar}",
                classes="usage",
            ))

        elif t == "context.compacted":
            orig = event.get("original_tokens", 0)
            summary = event.get("summary_tokens", 0)
            self._last_context_pct = 0.0
            self._append(Static(
                f"[bold cyan]⚡ Context compacted[/bold cyan]"
                f"  [dim]original≈{orig} tokens → summary={summary} tokens[/dim]",
                classes="log-line",
            ))

        elif t == "permission.requested":
            tool_use_id = str(event.get("tool_use_id", ""))
            if tool_use_id in self._permission_selects:
                return
            tool_name = str(event.get("tool_name", ""))
            param_preview = escape(str(event.get("param_preview", "")))
            perm_block = PermissionBlock(tool_use_id, tool_name, param_preview)
            self._pending_permission_blocks[tool_use_id] = perm_block
            self._append(perm_block)
            select = PermissionSelect(tool_use_id)
            self._permission_selects[tool_use_id] = select
            self._mount_permission_select(select)
            self._refresh_chat()

        elif t in ("permission.granted", "permission.denied"):
            tool_use_id = str(event["tool_use_id"])
            resolved_select = self._permission_selects.pop(tool_use_id, None)
            if resolved_select is not None:
                resolved_select.remove()
                self._pending_permission_blocks.pop(tool_use_id)._resolve(event["decision"])
                self._refresh_chat()
                if self._permission_selects:
                    next(iter(self._permission_selects.values())).focus()

        elif t == "log.line":
            level = event.get("level", "INFO")
            color = "bold red" if level == "ERROR" else ("yellow" if level == "WARNING" else "dim")
            self._append(Static(
                f"[{color}]{level}[/{color}]  "
                f"[dim]{event.get('source', '')}[/dim]  {event.get('message', '')}",
                classes="log-line",
            ))


# TUI 入口：读取配置并启动 KamaTuiApp
def run(config: KamaConfig, replay_run_id: str | None = None) -> None:
    app = KamaTuiApp(config.host, config.port, replay_run_id=replay_run_id)
    app.run()
