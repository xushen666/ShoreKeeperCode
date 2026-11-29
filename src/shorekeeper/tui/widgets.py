from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from rich.cells import cell_len
from rich.console import Group, RenderableType
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.widget import Widget
from textual.widgets import Static

from shorekeeper.tui.ledger import RULE, SYM, LedgerFrame, LedgerRow, fit
from shorekeeper.tui.markdown import QuietMarkdown
from shorekeeper.tui.theme import S_ADD, S_DIM, S_ERROR, S_LABEL, S_MOTION, S_STRUCT

READONLY = {
    "read_file",
    "list_dir",
    "grep_search",
    "glob_files",
    "db_schema",
    "db_query",
    "task_get",
    "task_list",
    "memory_search",
    "episode_search",
    "knowledge_search",
    "document_read_section",
    "session_state",
}
MUTATING = {
    "write_file",
    "bash",
    "note_save",
    "task_create",
    "task_update",
    "spawn_agent",
    "agent_result",
}
READONLY_PREFIXES = ("get_", "list_", "search_", "read_", "find_", "fetch_")
GROUP_FOLD = 5
GROUP_HEAD = 3


# 判断工具是否属于只读查询类，可并入连续探索组
def is_readonly(tool_name: str) -> bool:
    if tool_name in MUTATING:
        return False
    if tool_name in READONLY:
        return True
    suffix = tool_name.split("__", 1)[-1]
    return suffix.startswith(READONLY_PREFIXES)


# 提取一次工具调用最关键的目标参数供人类快速阅读
def target_of(tool_name: str, params: dict[str, Any]) -> str:
    for key in ("path", "command", "query", "goal", "file_path", "pattern", "name", "content"):
        if key in params:
            return fit(str(params[key]).replace("\n", " "), 64)
    if "id" in params and "status" in params:
        return f"#{params['id']} → {params['status']}"
    if not params:
        return ""
    return fit(json.dumps(params, ensure_ascii=False), 64)


# 从工具输出提炼简短量化指标，减少正文噪音
def metric_of(tool_name: str, content: str, *, is_error: bool) -> str:
    if is_error or not content:
        return ""
    if tool_name == "list_dir":
        count = len([line for line in content.splitlines() if line.strip()])
        return f"{count} 项" if count else "空"
    if tool_name == "write_file":
        lines = content.splitlines()
        return f"{len(lines)} 行" if len(lines) > 1 else "已写入"
    if tool_name == "bash":
        body = content.removeprefix("stdout:")
        count = len(body.splitlines())
        return f"{count} 行" if count > 1 else ""
    count = len(content.splitlines())
    return f"{count} 行" if count > 1 else ""


# 将 bash 新旧格式的输出拆分为易读的多行文本
def humanize(tool_name: str, content: str) -> str:
    if tool_name != "bash":
        return content
    if content.startswith("[exit "):
        first, _, rest = content.partition("\n")
        exit_num = first.removeprefix("[exit ").rstrip("]").strip()
        body = rest.strip()
        if body:
            return f"{body}\n退出码 {exit_num}"
        return f"退出码 {exit_num}"
    body, sep, code = content.rpartition(",returncode:")
    if not sep:
        return content.removeprefix("stdout:")
    out, _, err = body.rpartition(",stderr:")
    out = out.removeprefix("stdout:")
    parts = [part.strip() for part in (err, out) if part.strip()]
    if code.strip() not in ("", "0"):
        parts.append(f"退出码 {code.strip()}")
    return "\n".join(parts) or content


@dataclass
class ToolCall:
    name: str
    params: dict[str, Any]
    output: str = ""
    elapsed_ms: int = 0
    is_error: bool = False
    finished: bool = False

    # 返回该工具调用的核心目标描述
    @property
    def target(self) -> str:
        return target_of(self.name, self.params)

    # 返回该工具调用完成后的量化指标
    @property
    def metric(self) -> str:
        if not self.finished:
            return ""
        base = metric_of(self.name, self.output, is_error=self.is_error)
        ms = f"{self.elapsed_ms}ms" if self.elapsed_ms >= 0 else ""
        return " · ".join(part for part in (base, ms) if part)

    # 返回工具状态对应的左侧符号
    @property
    def symbol(self) -> str:
        if not self.finished:
            return SYM["busy"]
        if self.is_error:
            return SYM["error"]
        return SYM["read"] if is_readonly(self.name) else SYM["write"]

    # 拼装对齐的工具名与目标文本
    def line(self) -> Text:
        text = Text()
        text.append(self.name.ljust(14), style=S_LABEL)
        text.append(self.target)
        return text


class AnswerBlock(Static):
    # 初始化流式回复块，保留台账竖线样式
    def __init__(self, *, rule_char: str = RULE) -> None:
        super().__init__("", classes="answer")
        self._text = ""
        self._finalized = False
        self._narration = False
        self._rule = rule_char

    # 返回未渲染前的原始 Markdown 正文
    @property
    def answer_text(self) -> str:
        return self._text

    # 将正文包裹进台账竖线框架，最终回答在上方补一条连续竖线空行
    def _frame(self, renderable: RenderableType) -> RenderableType:
        mark = "" if self._narration else SYM["done"]
        frame = LedgerFrame(renderable, gutter=mark, rule_char=self._rule)
        if self._narration:
            return frame
        return Group(LedgerRow("", "", rule_char=self._rule), frame)

    # 将紧接工具调用之前的过渡叙述压暗
    def demote(self) -> None:
        self._narration = True
        self.add_class("-narration")
        if self._finalized and self._text.strip():
            self.update(self._frame(QuietMarkdown(self._text)))

    # 追加流式 token 并在末尾绘制活跃游标
    def append_token(self, token: str) -> None:
        if self._finalized:
            return
        self._text += token
        text = Text(self._text)
        text.append("▌", style=S_MOTION)
        self.update(self._frame(text))

    # 结束流式输出并切换为安静版 Markdown
    def finalize(self) -> None:
        if self._finalized:
            return
        self._finalized = True
        if self._text.strip():
            self.update(self._frame(QuietMarkdown(self._text)))
        elif self.is_mounted:
            self.remove()

    # 保留旧接口名供单测与既有调用复用
    def finalize_markdown(self) -> None:
        self.finalize()


class ToolGroup(Static):
    can_focus = True
    BINDINGS = [Binding("enter,space", "toggle_details", "展开或收起只读组", show=False)]
    DEFAULT_CSS = """
    ToolGroup { height: auto; }
    ToolGroup:focus { background: #152536; }
    """

    # 初始化连续只读工具组
    def __init__(self, *, rule_char: str = RULE) -> None:
        super().__init__()
        self.calls: list[ToolCall] = []
        self._group_closed = False
        self._elapsed_ms = 0
        self._expanded = False
        self._rule = rule_char

    # 向组内追加一条只读工具调用并刷新显示
    def add(self, call: ToolCall) -> None:
        self.calls.append(call)
        self._repaint()

    # 结束连续只读组，无错时收起为单行摘要，有错时自动保持展开
    def close(self, elapsed_ms: int) -> None:
        self._group_closed = True
        if self.has_error:
            self._expanded = True
        self._elapsed_ms = elapsed_ms
        self._repaint()

    # 判断组内是否包含执行失败的调用
    @property
    def has_error(self) -> bool:
        return any(call.is_error for call in self.calls)

    # 鼠标点击切换展开与收起状态
    def on_click(self) -> None:
        self.focus()
        self.action_toggle_details()

    # 键盘切换只读工具组展开状态
    def action_toggle_details(self) -> None:
        self._expanded = not self._expanded
        self._repaint()

    # 挂载时渲染当前组内容
    def on_mount(self) -> None:
        self._repaint()

    # 重新构建整组的可渲染对象以触发高度重算
    def _repaint(self) -> None:
        self.update(self._build())

    # 计算组内工具行的指标对齐列宽
    def _metric_col(self) -> int:
        return max((cell_len(call.line().plain) for call in self.calls), default=0) + 2

    # 渲染单条组内只读工具行
    def _row(self, call: ToolCall) -> LedgerRow:
        return LedgerRow(
            call.symbol,
            call.line(),
            call.metric,
            metric_col=self._metric_col(),
            gutter_style=S_ERROR if call.is_error else S_DIM,
            content_style=S_DIM,
            rule_char=self._rule,
        )

    # 生成只读组的折叠摘要或展开详情
    def _build(self) -> RenderableType:
        rows: list[RenderableType] = []
        if self._group_closed and not self._expanded:
            mark = SYM["expand"]
            count = len(self.calls)
            secs = f"{self._elapsed_ms / 1000:.1f}s"
            sym = SYM["error"] if self.has_error else SYM["read"]
            summary_text = (
                f"探索 {count} 个来源"
                if count > 1
                else self.calls[0].line().plain
            )
            summary = Text(summary_text, style=S_DIM)
            rows.append(
                LedgerRow(
                    sym,
                    summary,
                    f"{secs}  {mark}",
                    metric_col=cell_len(summary.plain) + 2,
                    gutter_style=S_ERROR if self.has_error else S_STRUCT,
                    rule_char=self._rule,
                )
            )
            return Group(*rows)

        visible = self.calls
        hidden = 0
        if not self._expanded and len(self.calls) > GROUP_FOLD:
            head = self.calls[:GROUP_HEAD]
            tail = [call for call in self.calls[GROUP_HEAD:] if call.is_error or not call.finished]
            hidden = len(self.calls) - len(head) - len(tail)
            visible = head + tail

        for call in visible:
            rows.append(self._row(call))
            if call.is_error and call.output:
                rows.append(
                    LedgerRow(
                        "",
                        Text(humanize(call.name, call.output).strip(), style=S_ERROR),
                        indent=2,
                        rule_char=self._rule,
                    )
                )
            elif self._expanded and call.output:
                preview = humanize(call.name, call.output).rstrip()
                if len(preview) > 1200:
                    preview = preview[:1200] + "\n…（输出已截断）"
                rows.append(
                    LedgerRow(
                        "",
                        Text(preview, style=S_DIM),
                        indent=2,
                        rule_char=self._rule,
                    )
                )
            if hidden and call is visible[GROUP_HEAD - 1]:
                rows.append(
                    LedgerRow(
                        SYM["fold"],
                        Text(f"还有 {hidden} 项", style=S_DIM),
                        SYM["expand"],
                        rule_char=self._rule,
                    )
                )
        return Group(*rows)


class ToolRow(Static):
    can_focus = True
    BINDINGS = [Binding("enter,space", "toggle_details", "展开或收起工具详情", show=False)]
    DEFAULT_CSS = """
    ToolRow { height: auto; }
    ToolRow:focus { background: #152536; }
    """

    # 初始化独立工具调用行（用于写入、Shell 及需显式呈现的工具）
    def __init__(self, call: ToolCall, *, rule_char: str = RULE) -> None:
        super().__init__()
        self.call = call
        self._expanded = False
        self._rule = rule_char

    # 供外部直接判断当前是否处于展开态
    @property
    def expanded(self) -> bool:
        return self._expanded

    # 工具完成或失败时刷新显示
    def set_result(self, output: str, elapsed_ms: int, *, is_error: bool = False) -> None:
        self.call.output = output
        self.call.elapsed_ms = elapsed_ms
        self.call.is_error = is_error
        self.call.finished = True
        self._repaint()

    # 鼠标点击切换参数与输出详情
    def on_click(self) -> None:
        self.focus()
        self.action_toggle_details()

    # 键盘切换工具详情展开状态
    def action_toggle_details(self) -> None:
        self._expanded = not self._expanded
        self._repaint()

    # 挂载时渲染初始摘要
    def on_mount(self) -> None:
        self._repaint()

    # 整体替换可渲染内容以重算控件高度
    def _repaint(self) -> None:
        self.update(self._build())

    # 生成工具摘要行以及展开后的参数与输出详情
    def _build(self) -> RenderableType:
        call = self.call
        if call.name == "note_save" and call.finished and not call.is_error:
            line = Text("remembered  ", style=S_ADD)
            line.append(call.target, style=S_DIM)
            return LedgerRow(
                SYM["done"],
                line,
                f"{call.elapsed_ms}ms",
                metric_col=cell_len(line.plain) + 2,
                gutter_style=S_ADD,
                rule_char=self._rule,
            )

        mark = SYM["collapse"] if self._expanded else SYM["expand"]
        metric = f"{call.metric}  {mark}".strip() if call.metric else mark
        summary_line = call.line()
        rows: list[RenderableType] = [
            LedgerRow(
                call.symbol,
                summary_line,
                metric,
                metric_col=cell_len(summary_line.plain) + 2,
                gutter_style=S_ERROR if call.is_error else S_STRUCT,
                rule_char=self._rule,
            )
        ]
        if call.is_error and call.output and not self._expanded:
            rows.append(
                LedgerRow(
                    "",
                    Text(humanize(call.name, call.output).strip(), style=S_ERROR),
                    indent=2,
                    rule_char=self._rule,
                )
            )
        elif self._expanded:
            params_json = json.dumps(call.params, ensure_ascii=False, indent=2)
            detail_parts = [f"参数\n{params_json}"]
            if not call.finished:
                detail_parts.append("等待工具结果")
            else:
                body = humanize(call.name, call.output).rstrip()
                if len(body) > 2000:
                    body = body[:2000] + "\n…（输出已截断）"
                detail_parts.append(f"输出\n{body}")
                detail_parts.append(f"耗时 {call.elapsed_ms} ms")
            style = S_ERROR if call.is_error else S_DIM
            rows.append(
                LedgerRow(
                    "",
                    Text("\n\n".join(detail_parts), style=style),
                    indent=2,
                    rule_char=self._rule,
                )
            )
        return Group(*rows)


class SubagentBlock(Widget):
    can_focus = True
    BINDINGS = [Binding("enter,space", "toggle_collapse", "展开或收起子 Agent", show=False)]
    DEFAULT_CSS = """
    SubagentBlock { height: auto; }
    SubagentBlock > .sub-body { height: auto; }
    SubagentBlock.-collapsed > .sub-body { display: none; }
    SubagentBlock:focus > .sub-header { background: #152536; }
    """

    # 初始化嵌套子 Agent 区块
    def __init__(self, description: str) -> None:
        super().__init__()
        self.description = description
        self._header = Static(classes="sub-header")
        self._body = Widget(classes="sub-body")
        self._elapsed_s: float | None = None
        self._status = "running"
        self._done = False

    # 挂载标题行与子运行体容器
    def compose(self) -> ComposeResult:
        yield self._header
        yield self._body

    # 挂载后绘制运行中标题
    def on_mount(self) -> None:
        self._render_header()

    # 返回子事件挂载容器
    @property
    def body(self) -> Widget:
        return self._body

    # 渲染子 Agent 标题和完成状态
    def _render_header(self) -> None:
        if self._done:
            mark = SYM["expand"] if self.has_class("-collapsed") else SYM["collapse"]
            elapsed = f"{self._elapsed_s:.1f}s  " if self._elapsed_s is not None else ""
            metric = f"{elapsed}{mark}".strip()
            gutter_style = S_ADD if self._status == "success" else S_ERROR
            sym = SYM["done"] if self._status == "success" else SYM["error"]
        else:
            metric = SYM["busy"]
            gutter_style = S_MOTION
            sym = SYM["subagent"]
        line = Text()
        line.append("subagent  ", style=S_DIM)
        line.append(fit(self.description, 56))
        self._header.update(
            LedgerRow(
                sym,
                line,
                metric,
                metric_col=cell_len(line.plain) + 2,
                gutter_style=gutter_style,
            )
        )

    # 子 Agent 结束时更新状态并默认收起内部过程
    def finish(self, status: str, elapsed_s: float | None = None) -> None:
        self._status = status
        self._elapsed_s = elapsed_s
        self._done = True
        self.add_class("-collapsed")
        self._render_header()

    # 点击切换子 Agent 展开状态
    def on_click(self) -> None:
        self.focus()
        self.action_toggle_collapse()

    # 键盘切换子 Agent 折叠状态
    def action_toggle_collapse(self) -> None:
        if self._done:
            self.toggle_class("-collapsed")
            self._render_header()


class EventRow(Static):
    # 渲染单条一次性台账事件行
    def __init__(
        self,
        gutter: str,
        content: str | Text,
        metric: str = "",
        *,
        gutter_style: str = S_STRUCT,
        content_style: str = "",
        rule_char: str = RULE,
        classes: str | None = None,
    ) -> None:
        super().__init__(
            LedgerRow(
                gutter,
                content,
                metric,
                gutter_style=gutter_style,
                content_style=content_style,
                rule_char=rule_char,
            ),
            classes=classes or "",
        )
