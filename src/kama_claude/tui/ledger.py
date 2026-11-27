from __future__ import annotations

import os
from dataclasses import dataclass

from rich.cells import cell_len
from rich.console import Console, ConsoleOptions, RenderableType, RenderResult
from rich.segment import Segment
from rich.text import Text

from kama_claude.tui.theme import S_STRUCT

_SYM_UNICODE: dict[str, str] = {
    "idle": "·",
    "busy": "◌",
    "read": "◇",
    "write": "◆",
    "subagent": "✦",
    "compact": "⋄",
    "done": "✧",
    "error": "×",
    "ask": "?",
    "fold": "⋮",
    "expand": "⌄",
    "collapse": "⌃",
    "memory": "❖",
}

_SYM_ASCII: dict[str, str] = {
    "idle": ".",
    "busy": "o",
    "read": "-",
    "write": "+",
    "subagent": "*",
    "compact": "~",
    "done": "v",
    "error": "x",
    "ask": "?",
    "fold": ":",
    "expand": "v",
    "collapse": "^",
    "memory": "#",
}

_USE_ASCII = bool(os.environ.get("KAMA_ASCII"))
SYM: dict[str, str] = _SYM_ASCII if _USE_ASCII else _SYM_UNICODE
RULE = "|" if _USE_ASCII else "│"
RULE_NESTED = ":" if _USE_ASCII else "╎"

CONTENT_MAX = 400
METRIC_MIN = 34


@dataclass(frozen=True)
class Geometry:
    gutter_w: int
    rule: bool
    chrome: int
    content_w: int
    labels: bool

    # 判断当前内容区宽度是否足以显示右侧指标
    @property
    def show_metric(self) -> bool:
        return self.content_w >= METRIC_MIN


# 按终端可用列宽计算台账排版四档几何参数
def geometry(width: int) -> Geometry:
    if width >= 92:
        chrome, gutter_w, rule, labels = 10, 6, True, True
    elif width >= 64:
        chrome, gutter_w, rule, labels = 6, 2, True, False
    elif width >= 44:
        chrome, gutter_w, rule, labels = 4, 2, False, False
    else:
        chrome, gutter_w, rule, labels = 3, 1, False, False
    content_w = min(max(width - chrome, 8), CONTENT_MAX)
    return Geometry(gutter_w, rule, chrome, content_w, labels)


# 按终端显示格宽截断文本，超出部分补省略号
def fit(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if cell_len(text) <= width:
        return text
    out: list[str] = []
    used = 0
    for ch in text:
        w = cell_len(ch)
        if used + w > width - 1:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…"


# 按终端显示格宽在右侧补齐空格
def pad_to(text: str, width: int) -> str:
    return text + " " * max(width - cell_len(text), 0)


class LedgerRow:
    # 初始化单行台账内容、左侧符号槽与右侧指标
    def __init__(
        self,
        gutter: str = "",
        content: str | Text = "",
        metric: str = "",
        *,
        is_symbol: bool = True,
        gutter_style: str = S_STRUCT,
        content_style: str = "",
        metric_style: str = S_STRUCT,
        indent: int = 0,
        rule_char: str = RULE,
        metric_col: int = 0,
    ) -> None:
        self.gutter = gutter
        self.content = content
        self.metric = metric
        self.is_symbol = is_symbol
        self.gutter_style = gutter_style
        self.content_style = content_style
        self.metric_style = metric_style
        self.indent = indent
        self.rule_char = rule_char
        self.metric_col = metric_col

    # 按 Rich 渲染协议绘制带竖线和右侧指标的台账行
    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        geo = geometry(options.max_width)
        gutter_style = console.get_style(self.gutter_style, default="dim")
        rule_style = console.get_style(S_STRUCT, default="dim")
        body_style = console.get_style(self.content_style, default="")
        metric_style = console.get_style(self.metric_style, default="dim")

        raw_gutter = self.gutter if (self.is_symbol or geo.labels) else ""
        gutter = fit(raw_gutter, geo.gutter_w)
        gutter_cell = " " + " " * max(geo.gutter_w - cell_len(gutter), 0) + gutter

        body_w = max(geo.content_w - self.indent, 8)
        metric = self.metric if geo.show_metric else ""
        if metric and self.metric_col:
            text_w = min(self.metric_col, body_w - cell_len(metric) - 2)
        else:
            text_w = body_w - (cell_len(metric) + 2 if metric else 0)
        text_w = max(text_w, 8)

        text = self.content if isinstance(self.content, Text) else Text(self.content)
        lines = text.wrap(console, text_w) if text.plain else [Text("")]

        for index, line in enumerate(lines):
            if index == 0:
                yield Segment(gutter_cell, gutter_style)
            else:
                yield Segment(" " * (1 + geo.gutter_w), gutter_style)
            if geo.rule:
                yield Segment(" " + self.rule_char + " ", rule_style)
            else:
                yield Segment(" ")
            if self.indent:
                yield Segment(" " * self.indent)

            rendered_line = line.copy()
            if body_style:
                rendered_line.stylize(body_style)
            yield from rendered_line.render(console, end="")
            pad = max(text_w - cell_len(line.plain), 0)
            if metric and index == 0:
                yield Segment(" " * pad)
                yield Segment("  " + metric, metric_style)
            yield Segment("\n")


class LedgerFrame:
    # 将任意 Rich 可渲染对象包裹在常驻竖线右侧
    def __init__(
        self,
        renderable: RenderableType,
        *,
        gutter: str = "",
        indent: int = 0,
        rule_char: str = RULE,
        gutter_style: str = S_STRUCT,
    ) -> None:
        self.renderable = renderable
        self.gutter = gutter
        self.indent = indent
        self.rule_char = rule_char
        self.gutter_style = gutter_style

    # 逐行补齐左侧符号槽和贯穿竖线
    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        geo = geometry(options.max_width)
        gutter_style = console.get_style(self.gutter_style, default="dim")
        rule_style = console.get_style(S_STRUCT, default="dim")
        inner = options.update_width(max(geo.content_w - self.indent, 8))
        gutter = fit(self.gutter, geo.gutter_w)
        head = " " + " " * max(geo.gutter_w - cell_len(gutter), 0) + gutter
        blank = " " * (1 + geo.gutter_w)

        for index, line in enumerate(console.render_lines(self.renderable, inner, pad=False)):
            yield Segment(head if index == 0 else blank, gutter_style)
            if geo.rule:
                yield Segment(" " + self.rule_char + " ", rule_style)
            else:
                yield Segment(" ")
            if self.indent:
                yield Segment(" " * self.indent)
            yield from line
            yield Segment("\n")
