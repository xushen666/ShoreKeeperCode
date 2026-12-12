from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from rich.console import Group
from rich.markup import escape
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.message import Message
from textual.widgets import Static

from shorekeeper.core.bus.commands import McpServerSummary, SessionListItem
from shorekeeper.tui.ledger import SYM, fit
from shorekeeper.tui.theme import (
    S_ADD,
    S_DIM,
    S_ERROR,
    S_LABEL,
    S_MEMORY,
    S_MOTION,
    S_STRUCT,
    S_WARN,
)

_TASK_SYM = {
    "pending": "○",
    "in_progress": "◐",
    "progressing": "◐",
    "completed": "✧",
    "done": "✧",
    "failed": "×",
}

_STATE_LABELS = {
    "connecting": "连接中",
    "disconnected": "连接断开",
    "ready": "就绪",
    "running": "运行中",
    "approval": "等待审批",
    "closed": "会话已结束",
    "read only": "只读历史",
    "replay": "回放",
    "failed": "执行失败",
}


class Panel(VerticalScroll):
    # 创建带边框标题和右下角计数的可滚动侧栏房间
    def __init__(self, title: str, *, id: str | None = None) -> None:
        super().__init__(id=id, classes="panel")
        self.border_title = title
        self.body = Static("", markup=False)

    # 挂载正文区域
    def compose(self) -> ComposeResult:
        yield self.body

    # 将列表计数写入面板右下角边框，不占用内容行
    def set_count(self, shown: int, total: int) -> None:
        self.border_subtitle = f"{shown} of {total}" if total else ""

    # 面板无数据时显示暗色占位说明
    def empty(self, hint: str) -> None:
        self.border_subtitle = ""
        self.body.update(Text(hint, style=S_DIM))


class StatusPanel(Panel):
    # 初始化顶部状态面板
    def __init__(self) -> None:
        super().__init__("状态", id="p-status")

    # 刷新工作区、模型与当前运行状态
    def render_status(
        self,
        *,
        workspace: str,
        model: str,
        state: str,
        elapsed_s: int | None = None,
        flash: str | None = None,
    ) -> None:
        body = Text()
        body.append(fit(workspace, 22) + "\n", style=S_LABEL)
        body.append(fit(model or "默认模型", 22) + "\n", style=S_DIM)
        if flash:
            body.append(fit(flash, 22), style=S_MOTION)
        elif state == "running" and elapsed_s is not None:
            body.append(f"运行中 {elapsed_s}s", style=S_MOTION)
        else:
            label = _STATE_LABELS.get(state, state)
            style = S_ERROR if state in {"disconnected", "failed"} else (
                S_MOTION if state == "approval" else S_DIM
            )
            body.append(label, style=style)
        self.body.update(body)


class SessionsPanel(Panel):
    class SessionSelected(Message):
        # 通知宿主应用切换到用户选中的会话或新建会话
        def __init__(self, session_id: str) -> None:
            super().__init__()
            self.session_id = session_id

    # 初始化会话列表面板
    def __init__(self) -> None:
        super().__init__("会话", id="p-sessions")
        self.rows: list[SessionListItem] = []
        self.active_session_id: str | None = None
        self.index = 0
        self.picking = False
        self.disabled_picking = False

    # 载入后台返回的会话列表并更新高亮索引
    def load(
        self,
        sessions: Sequence[SessionListItem],
        active_session_id: str | None,
    ) -> None:
        self.rows = list(sessions)
        self.active_session_id = active_session_id
        if active_session_id is not None:
            for idx, item in enumerate(self.rows):
                if item.session_id == active_session_id:
                    self.index = idx
                    break
        else:
            self.index = 0
        self.refresh_view()

    # 上下移动待选会话并保持选中项在可视区
    def move(self, delta: int) -> None:
        if not self.rows:
            return
        self.index = (self.index + delta) % len(self.rows)
        self.refresh_view()
        half = max(self.content_size.height // 2, 1)
        self.scroll_to(y=max(self.index - half, 0), animate=False)

    # 返回当前光标指向的会话条目
    @property
    def current(self) -> SessionListItem | None:
        if not self.rows or not (0 <= self.index < len(self.rows)):
            return None
        return self.rows[self.index]

    # 进入或退出快捷选会话高亮状态
    def set_picking(self, active: bool) -> None:
        self.picking = active
        self.set_class(active, "-active")
        self.border_title = "会话 · Enter 恢复 · Esc" if active else "会话"
        self.refresh_view()

    # 渲染会话列表及右下角计数
    def refresh_view(self) -> None:
        width = max(self.content_size.width, 20)
        lines: list[Text] = []
        new_line = Text()
        new_line.append("＋ 新建会话", style=S_LABEL)
        new_line.stylize("@click=pick_session('new')")
        lines.append(new_line)
        if not self.rows:
            lines.append(Text("(暂无历史会话)", style=S_DIM))
            self.border_subtitle = ""
            self.body.update(Group(*lines))
            return

        for idx, row in enumerate(self.rows):
            is_pick = self.picking and idx == self.index
            is_active = row.session_id == self.active_session_id
            title = " ".join(row.title.split()) or row.session_id[:10]
            line = Text()
            if is_pick:
                line.append("▸ ", style=S_MOTION)
                line.append(fit(title, width - 3), style="bold")
            elif is_active:
                line.append("› ", style=S_MOTION)
                line.append(fit(title, width - 3), style=S_LABEL)
            else:
                line.append("  ")
                line.append(fit(title, width - 3), style=S_DIM)
            safe_id = row.session_id.replace("'", "\\'")
            line.stylize(f"@click=pick_session('{safe_id}')")
            lines.append(line)

        shown = self.index + 1 if self.picking else len(self.rows)
        self.set_count(shown, len(self.rows))
        self.body.update(Group(*lines))

    # 响应鼠标点击会话条目
    def action_pick_session(self, session_id: str) -> None:
        if not self.disabled_picking:
            self.post_message(self.SessionSelected(session_id))


class MemoryProgressPanel(Panel):
    # 初始化进度与记忆授权摘要面板
    def __init__(self) -> None:
        super().__init__("进度与记忆", id="p-memory")
        self._run_id: str | None = None
        self._run_state = "待机"
        self._step: int | None = None
        self._usage: tuple[int, int, float | None, float | None] | None = None
        self._auth_project = False
        self._auth_personal = False
        self._auth_important = False
        self._automation: tuple[dict[str, Any] | None, dict[str, Any] | None] = (None, None)

    # 重置当前运行的步骤与用量
    def reset_run(self) -> None:
        self._run_id = None
        self._run_state = "待机"
        self._step = None
        self._usage = None
        self.refresh_view()

    # 记录新运行开始
    def start_run(self, run_id: str) -> None:
        if self._run_id == run_id:
            return
        self._run_id = run_id
        self._run_state = "运行中"
        self._step = None
        self._usage = None
        self.refresh_view()

    # 更新当前步骤号
    def set_step(self, step: int) -> None:
        self._step = step
        self.refresh_view()

    # 更新运行终态和总步数
    def finish_run(self, status: str, steps: int) -> None:
        self._run_state = {
            "success": "已完成",
            "failed": "失败",
            "cancelled": "已停止",
            "exceeded_max_steps": "已达到步数上限",
            "no_progress": "工具暂无新结果",
        }.get(status, "已结束")
        self._step = steps
        self.refresh_view()

    # 更新模型 Token 用量、上下文占比与累计成本
    def set_usage(
        self,
        input_tokens: int,
        output_tokens: int,
        context_pct: float | None,
        cost_usd: float | None = 0.0,
    ) -> None:
        self._usage = (input_tokens, output_tokens, context_pct, cost_usd)
        self.refresh_view()

    # 压缩后等下一次实际用量上报再显示占用比例。
    def invalidate_context(self) -> None:
        if self._usage:
            inp, out, _, cost = self._usage
            self.set_usage(inp, out, None, cost)

    # 更新会话读取授权及两个范围的后台记忆状态。
    def set_memory_status(
        self,
        *,
        project: bool,
        personal: bool,
        important: bool,
        project_automation: dict[str, Any] | None = None,
        personal_automation: dict[str, Any] | None = None,
    ) -> None:
        self._auth_project = project
        self._auth_personal = personal
        self._auth_important = important
        self._automation = (project_automation, personal_automation)
        self.refresh_view()

    # 重新渲染进度与记忆授权摘要
    def refresh_view(self) -> None:
        rows: list[Text] = []
        if self._run_id:
            line = Text()
            if self._run_state == "运行中":
                state_style = S_MOTION
            elif self._run_state == "失败":
                state_style = S_ERROR
            elif self._run_state in ("已达到步数上限", "工具暂无新结果"):
                state_style = S_WARN
            else:
                state_style = S_ADD
            line.append(f"{self._run_state} ", style=state_style)
            line.append(self._run_id[:10], style=S_DIM)
            rows.append(line)
            if self._step is not None:
                rows.append(Text(f"步骤 {self._step}", style=S_DIM))
            if self._usage is not None:
                inp, out, pct, cost_usd = self._usage
                rows.append(Text(f"in {inp} · out {out}", style=S_DIM))
                ratio = f"{pct:.0%}" if pct is not None else "待统计"
                cost = f"约${cost_usd:.4f}" if cost_usd is not None else "费用未知"
                rows.append(Text(f"上下文 {ratio} · {cost}", style=S_LABEL))
        else:
            rows.append(Text("(等待运行)", style=S_DIM))

        rows.append(Text(""))
        scopes = [
            label
            for enabled, label in (
                (self._auth_project, "项目"),
                (self._auth_personal, "个人"),
                (self._auth_important, "偏好"),
            )
            if enabled
        ]
        mem_line = Text()
        mem_line.append(f"{SYM['memory']} ", style=S_MEMORY)
        mem_line.append("读取授权 " + ("/".join(scopes) if scopes else "未开启"), style=S_DIM)
        rows.append(mem_line)
        for label, state in zip(("项目", "个人"), self._automation, strict=True):
            if state is None:
                continue
            phase = "开启" if state.get("enabled") else "关闭"
            if state.get("running"):
                phase = "运行"
            rows.append(Text(
                f"{label}{phase}  队列{state.get('queued', 0)} "
                f"待审{state.get('pending_review_count', 0)}",
                style=S_DIM,
            ))
        self.body.update(Group(*rows))


@dataclass
class _TaskEntry:
    task_id: str
    content: str
    status: str = "pending"


class TasksPanel(Panel):
    # 初始化右侧实时任务板
    def __init__(self) -> None:
        super().__init__("任务", id="p-tasks")
        self.tasks: list[_TaskEntry] = []
        self._pending_creates: dict[str, _TaskEntry] = {}

    # 从 task_create 与 task_update 工具参数推导或暂存任务状态
    def on_tool(
        self,
        tool_name: str,
        params: dict[str, Any],
        *,
        tool_use_id: str = "",
    ) -> bool:
        if tool_name == "task_create":
            raw = params.get("subject") or params.get("content") or params.get("title") or ""
            title = str(raw).strip()
            if title:
                provisional_id = str(params.get("id") or (len(self.tasks) + 1))
                entry = _TaskEntry(task_id=provisional_id, content=title)
                self.tasks.append(entry)
                if tool_use_id:
                    self._pending_creates[tool_use_id] = entry
                self.refresh_view()
                return True
        elif tool_name == "task_update":
            if tool_use_id:
                # 实际执行期间以服务端真实返回的 task_update 结果为准
                return False
            tid = str(params.get("task_id") or params.get("id") or "")
            status = str(params.get("status") or "")
            subject = str(params.get("subject") or params.get("content") or "").strip()
            for item in self.tasks:
                if item.task_id == tid:
                    if status:
                        item.status = status
                    if subject:
                        item.content = subject
                    self.refresh_view()
                    return True
        return False

    # 依据服务端真实返回的任务 JSON 校正任务 ID、标题与状态，并在失败时回滚暂存条目
    def finish_tool(
        self,
        tool_use_id: str,
        tool_name: str,
        output: str,
        *,
        is_error: bool = False,
    ) -> bool:
        if tool_name == "task_create":
            entry = self._pending_creates.pop(tool_use_id, None)
            if is_error:
                if entry is not None and entry in self.tasks:
                    self.tasks.remove(entry)
                    self.refresh_view()
                return False
            parsed = self._parse_task_json(output)
            if parsed is not None:
                real_id = str(parsed.get("id", "")).strip()
                subject = str(parsed.get("subject", "")).strip()
                status = str(parsed.get("status", "pending")).strip() or "pending"
                if entry is not None:
                    if real_id:
                        entry.task_id = real_id
                    if subject:
                        entry.content = subject
                    entry.status = status
                elif real_id and subject:
                    self.tasks.append(_TaskEntry(task_id=real_id, content=subject, status=status))
                self.refresh_view()
                return True
            return False
        if tool_name == "task_update" and not is_error:
            parsed = self._parse_task_json(output)
            if parsed is None:
                return False
            real_id = str(parsed.get("id", "")).strip()
            status = str(parsed.get("status", "")).strip()
            subject = str(parsed.get("subject", "")).strip()
            for item in self.tasks:
                if item.task_id == real_id:
                    if status:
                        item.status = status
                    if subject:
                        item.content = subject
                    self.refresh_view()
                    return True
            if real_id and subject:
                self.tasks.append(
                    _TaskEntry(task_id=real_id, content=subject, status=status or "pending")
                )
                self.refresh_view()
                return True
        return False

    # 解析任务工具返回的单条 JSON 对象
    @staticmethod
    def _parse_task_json(output: str) -> dict[str, Any] | None:
        import json

        try:
            data = json.loads(output)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    # 清空上一轮任务列表
    def clear(self) -> None:
        self._pending_creates.clear()
        self.tasks.clear()
        self.refresh_view()

    # 渲染任务清单与完成计数
    def refresh_view(self) -> None:
        if not self.tasks:
            self.empty("(还没有任务)")
            return
        rows: list[Text] = []
        width = max(self.content_size.width, 18)
        for item in self.tasks:
            sym = _TASK_SYM.get(item.status, "○")
            active = item.status in {"in_progress", "progressing"}
            line = Text()
            line.append(f"{sym} ", style=S_MOTION if active else S_STRUCT)
            line.append(fit(item.content, width - 3), style="" if active else S_DIM)
            rows.append(line)
        done = sum(1 for item in self.tasks if item.status in {"completed", "done"})
        self.set_count(done, len(self.tasks))
        self.body.update(Group(*rows))


class ChangesPanel(Panel):
    # 初始化右侧文件写入变更面板
    def __init__(self) -> None:
        super().__init__("变更", id="p-changes")
        self._pending: dict[str, tuple[str, int]] = {}
        self.files: dict[str, int] = {}

    # 在 write_file 启动时暂存路径与写入行数
    def start_write(self, tool_use_id: str, path: str, content: str) -> None:
        if path:
            self._pending[tool_use_id] = (path, len(content.splitlines()))

    # 仅在 write_file 成功完成后写入变更列表
    def finish_write(self, tool_use_id: str, *, failed: bool) -> None:
        entry = self._pending.pop(tool_use_id, None)
        if entry is None or failed:
            return
        path, line_count = entry
        self.files[path] = line_count
        self.refresh_view()

    # 清空当前运行的变更记录
    def clear(self) -> None:
        self._pending.clear()
        self.files.clear()
        self.refresh_view()

    # 渲染已写入的文件名与行数
    def refresh_view(self) -> None:
        if not self.files:
            self.empty("(本轮未写文件)")
            return
        width = max(self.content_size.width, 18)
        rows: list[Text] = []
        for path, count in self.files.items():
            line = Text()
            line.append("M ", style=S_ADD)
            suffix = f"写入{count}行"
            room = max(width - len(suffix) - 4, 6)
            shown = path if len(path) <= room else "…" + path[-(room - 1) :]
            line.append(shown.ljust(room), style=S_LABEL)
            line.append(f" {suffix}", style=S_DIM)
            rows.append(line)
        self.set_count(len(self.files), len(self.files))
        self.body.update(Group(*rows))


class McpPanel(Panel):
    # 初始化右侧 MCP 服务状态面板
    def __init__(self) -> None:
        super().__init__("MCP", id="p-mcp")
        self.servers: list[McpServerSummary] = []
        self._observed_calls: dict[str, int] = {}

    # 载入后台返回的已配置 MCP 服务列表
    def load(self, servers: Sequence[McpServerSummary]) -> None:
        self.servers = list(servers)
        self.refresh_view()

    # 当后台未列出服务时记录实际观察到的 MCP 工具调用
    def record_tool_call(self, tool_name: str) -> None:
        if "__" not in tool_name:
            return
        server_name = tool_name.split("__", 1)[0]
        self._observed_calls[server_name] = self._observed_calls.get(server_name, 0) + 1
        self.refresh_view()

    # 渲染 MCP 服务连接状态与工具计数
    def refresh_view(self) -> None:
        rows: list[Text] = []
        width = max(self.content_size.width, 18)
        if self.servers:
            for srv in self.servers:
                line = Text()
                sym_style = S_STRUCT if srv.connected else S_ERROR
                line.append("✧ " if srv.connected else "× ", style=sym_style)
                status = f"{srv.tool_count}" if srv.connected else "断开"
                room = max(width - len(status) - 4, 6)
                line.append(fit(srv.name, room).ljust(room), style=S_LABEL)
                line.append(f" {status}", style=S_DIM)
                rows.append(line)
            online = sum(1 for srv in self.servers if srv.connected)
            self.set_count(online, len(self.servers))
            self.body.update(Group(*rows))
            return

        if self._observed_calls:
            for name, calls in self._observed_calls.items():
                line = Text()
                line.append("✧ ", style=S_STRUCT)
                line.append(fit(name, width - 6), style=S_LABEL)
                line.append(f" {calls}", style=S_DIM)
                rows.append(line)
            self.set_count(len(self._observed_calls), len(self._observed_calls))
            self.body.update(Group(*rows))
            return

        self.empty("(未配置 MCP)")


class SkillsPanel(Panel):
    # 初始化右侧 Skills 记录面板
    def __init__(self) -> None:
        super().__init__("Skills", id="p-skills")
        self.names: list[str] = []

    # 记录本轮触发的 Skill 名称
    def record(self, name: str) -> None:
        if name and name not in self.names:
            self.names.append(name)
            self.refresh_view()

    # 清空本轮 Skill 记录
    def clear(self) -> None:
        self.names.clear()
        self.refresh_view()

    # 渲染已调用的 Skill 列表
    def refresh_view(self) -> None:
        if not self.names:
            self.empty("(本次未用 skill)")
            return
        rows: list[Text] = []
        for name in self.names:
            line = Text()
            line.append("✧ ", style=S_STRUCT)
            line.append(f"/{name}", style=S_LABEL)
            rows.append(line)
        self.set_count(len(self.names), len(self.names))
        self.body.update(Group(*rows))


# 为待审批的工具生成完整且易读的正文预览与计量
def approval_preview(
    tool_name: str,
    params: dict[str, Any],
    param_preview: str = "",
    *,
    limit: int = 200,
) -> tuple[Text, str]:
    text = Text()
    if tool_name == "write_file" and "diff" in params:
        for line in str(params["diff"]).splitlines():
            style = {"+": S_ADD, "-": S_ERROR, "@": S_MOTION}.get(line[:1], S_LABEL)
            text.append(line + "\n", style=style)
        return text, "文件差异"
    if tool_name == "write_file" and "content" in params:
        lines = str(params.get("content", "")).splitlines()
        for line in lines[:limit]:
            text.append("  + ", style=S_ADD)
            text.append(line + "\n")
        if len(lines) > limit:
            text.append(f"  ⋮ 还有 {len(lines) - limit} 行\n", style=S_DIM)
        return text, f"{len(lines)} 行"
    if tool_name == "bash" and "command" in params:
        text.append("  $ ", style=S_ADD)
        text.append(str(params.get("command", "")))
        return text, ""
    if params:
        for key, value in params.items():
            text.append(f"  {key}  ", style=S_LABEL)
            text.append(f"{value}\n")
        return text, ""
    text.append(f"  {param_preview or tool_name}", style=S_LABEL)
    return text, ""


class ApprovalPane(Vertical):
    can_focus = True
    DEFAULT_CSS = """
    ApprovalPane {
        display: none;
        height: auto;
        max-height: 60%;
        border: round $warning;
        border-title-color: $warning;
        border-subtitle-color: $warning;
        background: #1B1712;
        padding: 0 1;
        margin: 0 1;
    }
    ApprovalPane.-open {
        display: block;
    }
    ApprovalPane > #approval-preview {
        height: auto;
        max-height: 10;
        scrollbar-size-vertical: 1;
    }
    ApprovalPane > #approval-choices {
        height: auto;
        padding-top: 0;
    }
    """

    _CHOICES: tuple[tuple[str, str, str], ...] = (
        ("allow_once", "本次允许", "1/y"),
        ("always_allow", "始终允许", "2/a"),
        ("deny_once", "本次拒绝", "3/n"),
        ("always_deny", "始终拒绝", "4/d"),
    )
    _KEY_MAP: dict[str, str] = {
        "1": "allow_once",
        "y": "allow_once",
        "2": "always_allow",
        "a": "always_allow",
        "3": "deny_once",
        "n": "deny_once",
        "4": "always_deny",
        "d": "always_deny",
    }

    class Decided(Message):
        # 携带待审批工具 ID 与用户决策通知宿主应用
        def __init__(self, tool_use_id: str, decision: str) -> None:
            super().__init__()
            self.tool_use_id = tool_use_id
            self.decision = decision

    # 初始化审批面板与内部状态
    def __init__(self) -> None:
        super().__init__(id="approval-pane")
        self._tool_use_id: str | None = None
        self._cursor = 2
        self._submitted = False
        self._preview_body = Static("", markup=False)
        self._choices = Static("", id="approval-choices")

    # 挂载可滚动内容预览区与固定操作栏
    def compose(self) -> ComposeResult:
        yield VerticalScroll(self._preview_body, id="approval-preview")
        yield self._choices

    # 返回当前待审批的工具调用 ID
    @property
    def active_tool_use_id(self) -> str | None:
        return self._tool_use_id

    # 只展示后台支持的授权范围，默认选中拒绝。
    def open_request(
        self,
        tool_use_id: str,
        tool_name: str,
        params: dict[str, Any],
        param_preview: str = "",
        *,
        queued_count: int = 1,
        grant_scope: str = "legacy",
    ) -> None:
        self._tool_use_id = tool_use_id
        self._CHOICES = type(self)._CHOICES
        self._KEY_MAP = type(self)._KEY_MAP
        if grant_scope == "once":
            self._CHOICES = (self._CHOICES[0], self._CHOICES[2])
            self._KEY_MAP = {
                "1": "allow_once", "y": "allow_once", "3": "deny_once", "n": "deny_once",
            }
        elif grant_scope in ("command", "edit"):
            scoped, title = (
                ("session_command", "会话内同命令") if grant_scope == "command"
                else ("session_edit", "会话自动编辑")
            )
            self._CHOICES = (
                self._CHOICES[0], (scoped, title, "2/a"), self._CHOICES[2],
            )
            self._KEY_MAP = {
                "1": "allow_once", "y": "allow_once", "2": scoped, "a": scoped,
                "3": "deny_once", "n": "deny_once",
            }
        self._cursor = min(2, len(self._CHOICES) - 1)
        self._submitted = False
        preview, metric = approval_preview(tool_name, params, param_preview)
        if tool_name == "bash":
            metric = "本机执行 · 无系统沙箱"
        target = next(
            (fit(str(params[k]), 42) for k in ("path", "command", "query", "name") if k in params),
            fit(param_preview, 42),
        )
        queue_tag = f" ({queued_count} 项待审)" if queued_count > 1 else ""
        self.border_title = f"需要授权 · {tool_name}{'  ' + target if target else ''}{queue_tag}"
        self.border_subtitle = f"{metric} · PgUp/PgDn 滚动" if metric else "PgUp/PgDn 滚动"
        self._preview_body.update(preview)
        self._render_choices()
        self.add_class("-open")
        self.focus()

    # 收起审批面板并重置状态
    def close_request(self) -> None:
        self._tool_use_id = None
        self._submitted = False
        self.remove_class("-open")

    # 标记审批提交中，避免重复发送
    def set_submitting(self, submitting: bool) -> None:
        self._submitted = submitting
        self._render_choices()

    # 渲染底部固定四选一操作栏（支持键盘高亮与鼠标点击）
    def _render_choices(self) -> None:
        if self._submitted:
            self._choices.update("[dim]正在提交审批决策…[/dim]")
            return
        parts: list[str] = []
        for idx, (decision, label, hint) in enumerate(self._CHOICES):
            text = f"{hint} {label}"
            if idx == self._cursor:
                styled = f"[bold #ffcd88]▸ {escape(text)}[/]"
            else:
                styled = f"  {escape(text)}"
            parts.append(f"[@click=pick('{decision}')]{styled}[/]")
        width = max(self.content_size.width, 40)
        if width >= 56:
            self._choices.update("  ".join(parts))
        else:
            self._choices.update("   ".join(parts[:2]) + "\n" + "   ".join(parts[2:]))

    # 宽度变化时重排选项行
    def on_resize(self, event: events.Resize) -> None:
        if self._tool_use_id is not None:
            self._render_choices()

    # 处理面板聚焦时的方向键、快捷键和确认键
    def on_key(self, event: events.Key) -> None:
        if self._tool_use_id is None or self._submitted:
            return
        if self.process_key(event.key):
            event.stop()

    # 供 App 层统一路由审批按键，返回是否已消费该按键
    def process_key(self, key: str) -> bool:
        if self._tool_use_id is None or self._submitted:
            return False
        if key in ("left", "up", "k"):
            self._cursor = (self._cursor - 1) % len(self._CHOICES)
            self._render_choices()
            return True
        if key in ("right", "down", "j"):
            self._cursor = (self._cursor + 1) % len(self._CHOICES)
            self._render_choices()
            return True
        if key == "enter":
            self._emit(self._CHOICES[self._cursor][0])
            return True
        if key == "escape":
            self._emit("deny_once")
            return True
        decision = self._KEY_MAP.get(key)
        if decision is not None:
            self._emit(decision)
            return True
        return False

    # 响应鼠标点击审批选项
    def action_pick(self, decision: str) -> None:
        if self._tool_use_id is not None and not self._submitted:
            self._emit(decision)

    # 发布用户决策消息给宿主应用
    def _emit(self, decision: str) -> None:
        if self._tool_use_id is not None:
            self.post_message(self.Decided(self._tool_use_id, decision))
