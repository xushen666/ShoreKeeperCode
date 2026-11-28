from __future__ import annotations

import json
import sys
from codecs import lookup
from functools import cache
from importlib.resources import files
from typing import Literal, TypedDict, cast

from rich.cells import cell_len
from rich.color import Color
from rich.console import Console, ConsoleOptions, RenderResult
from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual.events import Click
from textual.timer import Timer
from textual.widgets import Static

import shorekeeper
from shorekeeper.tui.theme import CYAN, ICE_WHITE, IRIS, S_LABEL, S_STRUCT, lerp_hex

_TITLE = "ShoreKeeper"
_SUBTITLE = "守岸人 · ShoreKeeperCode"
_VERSION = f"v{shorekeeper.__version__}"

_WORDMARK_ROWS: tuple[str, ...] = (
    "█▀▀ █ █ ▄▀▄ █▀▄ █▀▀ █ ▄ █▀▀ █▀▀ █▀▄ █▀▀ █▀▄",
    "▀▀█ █▀█ █ █ █▀▄ █▀▀ █▀  █▀▀ █▀▀ █▀  █▀▀ █▀▄",
    "▄▄█ █ █ ▀▄▀ █ █ █▄▄ █ ▀ █▄▄ █▄▄ █   █▄▄ █ █",
)
_WORDMARK_COMPACT: tuple[str, ...] = (
    "█▀▀ █ █ ▄▀▄ █▀▄ █▀▀ █▄▀ █▀▀ █▀▀ █▀▄ █▀▀ █▀▄",
    "▄▄█ █▀█ ▀▄▀ █▀▄ █▄▄ █ █ █▄▄ █▄▄ █   █▄▄ █▀▄",
)
_SPLASH_COMMANDS: tuple[tuple[str, str], ...] = (
    ("Enter", "直接输入任务发送"),
    ("/workspace", "切换或登记项目 (^p)"),
    ("/resume", "选择历史会话 (^o / ^↑↓)"),
    ("/knowledge", "记忆、资料与审核 (^k)"),
    ("/compact", "压缩当前上下文"),
    ("/about", "查看模型与运行信息"),
)
_SHEEN_STEP = 0.08
_SWEEP_SPAN = 2.6
_SWEEP_PAUSE = 2.0
_GAP = "   "

SpriteSize = Literal["large", "medium", "small"]


class _SpriteEntry(TypedDict):
    width: int
    height: int
    rows: list[str]


class _SpriteBundle(TypedDict):
    source_sha256: str
    palette: dict[str, str]
    sprites: dict[SpriteSize, _SpriteEntry]
    still_ascii: list[str]


# 载入由第一张高清守岸人原图生成的随包像素资源
@cache
def _bundle() -> _SpriteBundle:
    resource = files("shorekeeper.tui").joinpath("assets", "shorekeeper-sprite.json")
    return cast(_SpriteBundle, json.loads(resource.read_text(encoding="utf-8")))


# 按全为空格的列切分字标中每个字母的列区间
@cache
def _letter_spans(rows: tuple[str, ...]) -> tuple[tuple[int, int], ...]:
    width = len(rows[0])
    blank = [all(row[x] == " " for row in rows) for x in range(width)]
    spans: list[tuple[int, int]] = []
    start: int | None = None
    for x in range(width):
        if not blank[x] and start is None:
            start = x
        elif blank[x] and start is not None:
            spans.append((start, x))
            start = None
    if start is not None:
        spans.append((start, width))
    return tuple(spans)


# 按字母索引计算冰白到冰青再到蓝紫的渐变色，并叠加流光相位
def _letter_color(index: int, total: int, phase: float | None = None) -> str:
    t = index / max(total - 1, 1)
    if t < 0.55:
        base = lerp_hex(ICE_WHITE, CYAN, t / 0.55)
    else:
        base = lerp_hex(CYAN, IRIS, (t - 0.55) / 0.45)
    if phase is None:
        return base
    cycle = _SWEEP_SPAN + _SWEEP_PAUSE
    head = (phase % cycle) / _SWEEP_SPAN * (total + 1) - 0.5
    dist = abs(index - head)
    glow = max(0.0, 1.0 - (dist / 1.5) ** 2)
    return lerp_hex(base, "#FFFFFF", glow * 0.7)


# 用一个终端半块字符同时绘制上下两枚像素，透明处透出底色
def _append_cell(row: Text, top: Color | None, bottom: Color | None) -> None:
    if top is not None:
        row.append("▀", style=Style(color=top, bgcolor=bottom))
    elif bottom is not None:
        row.append("▄", style=Style(color=bottom))
    else:
        row.append(" ")


# 将指定档位的像素矩阵渲染为真彩半块字符行
@cache
def portrait_rows(size: SpriteSize = "large") -> tuple[Text, ...]:
    bundle = _bundle()
    entry = bundle["sprites"][size]
    palette: dict[str, Color | None] = {".": None}
    palette.update({key: Color.parse(val) for key, val in bundle["palette"].items()})
    rows: list[Text] = []
    raw_rows = entry["rows"]
    for top, bottom in zip(raw_rows[::2], raw_rows[1::2], strict=True):
        row = Text(no_wrap=True, overflow="crop")
        for upper, lower in zip(top, bottom, strict=True):
            _append_cell(row, palette[upper], palette[lower])
        rows.append(row)
    return tuple(rows)


# 将指定档位的像素形象拼装为完整多行 Text 供首页与 /about 复用
def render_portrait(size: SpriteSize = "large") -> Text:
    result = Text(no_wrap=True, overflow="crop")
    for idx, row in enumerate(portrait_rows(size)):
        if idx:
            result.append("\n")
        result.append(row)
    return result


# 生成带渐变的实心块字标行
def wordmark_rows(*, compact: bool = False, phase: float | None = None) -> tuple[Text, ...]:
    raw = _WORDMARK_COMPACT if compact else _WORDMARK_ROWS
    spans = _letter_spans(raw)
    colors = [_letter_color(i, len(spans), phase) for i in range(len(spans))]
    result: list[Text] = []
    for line in raw:
        row = Text(no_wrap=True, overflow="crop")
        for x, ch in enumerate(line):
            idx = next((i for i, (lo, hi) in enumerate(spans) if lo <= x < hi), None)
            if idx is not None and ch != " ":
                row.append(ch, style=colors[idx])
            else:
                row.append(ch)
        result.append(row)
    return tuple(result)


class Wordmark:
    # 保存可选的流光相位与紧凑开关
    def __init__(self, *, phase: float | None = None, compact: bool = False) -> None:
        self.phase = phase
        self.compact = compact

    # 按当前可用宽度自动选择标准或紧凑块状字标
    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        use_compact = self.compact or options.max_width < len(_WORDMARK_ROWS[0])
        for row in wordmark_rows(compact=use_compact, phase=self.phase):
            yield row
            yield Segment("\n")


# 构造右侧文字栏：字标、版本副标题与新手命令速查表
def _info_lines(*, compact_wordmark: bool, phase: float | None, show_commands: bool) -> list[Text]:
    lines: list[Text] = list(wordmark_rows(compact=compact_wordmark, phase=phase))
    sub = Text(no_wrap=True, overflow="crop")
    sub.append(_SUBTITLE, style=S_LABEL)
    sub.append(f"  {_VERSION}", style=S_STRUCT)
    lines.append(sub)
    if show_commands:
        lines.append(Text(""))
        key_w = max(len(k) for k, _ in _SPLASH_COMMANDS)
        for cmd, desc in _SPLASH_COMMANDS:
            row = Text(no_wrap=True, overflow="crop")
            row.append(cmd.ljust(key_w + 2), style=S_LABEL)
            row.append(desc, style=S_STRUCT)
            lines.append(row)
    return lines


# 在禁用真彩或极窄宽度下输出静态字符轮廓与可读命令提示
def _render_static(width: int, height: int = 24) -> Text:
    result = Text(no_wrap=True, overflow="crop")
    ascii_rows = _bundle()["still_ascii"]
    ascii_w = len(ascii_rows[0])
    if width < ascii_w + 20 or height < 10:
        result.append(f"{_TITLE} {_VERSION}\n", style="bold")
        result.append(f"{_SUBTITLE}\n", style=S_STRUCT)
        if height >= 8:
            result.append("\n")
            for cmd, desc in _SPLASH_COMMANDS[:4]:
                result.append(f"{cmd:<12}{desc}\n", style=S_STRUCT)
        return result

    info = [
        Text(f"{_TITLE}  {_VERSION}", style="bold"),
        Text(_SUBTITLE, style=S_STRUCT),
        Text(""),
        *(Text(f"{cmd:<12}{desc}", style=S_STRUCT) for cmd, desc in _SPLASH_COMMANDS[:5]),
    ]
    total_rows = max(len(ascii_rows), len(info))
    info_top = max((total_rows - len(info)) // 2, 0)
    art_top = max((total_rows - len(ascii_rows)) // 2, 0)
    for row_idx in range(total_rows):
        if row_idx:
            result.append("\n")
        art_i = row_idx - art_top
        if 0 <= art_i < len(ascii_rows):
            result.append(ascii_rows[art_i], style=S_LABEL)
        else:
            result.append(" " * ascii_w)
        info_i = row_idx - info_top
        if 0 <= info_i < len(info):
            result.append(_GAP)
            result.append(info[info_i])
    return result


# 按可用宽高渲染高清守岸人像素形象、块状字标及命令速查
def render_branding(
    *,
    width: int,
    height: int = 26,
    pixel_art: bool = True,
    phase: float | None = None,
) -> Text:
    if not pixel_art:
        return _render_static(width, height)

    # 依据当前内容区尺寸选择最清晰且不折行的像素档位与字标组合
    selected: tuple[SpriteSize, bool] | None = None
    candidates: tuple[tuple[SpriteSize, bool], ...] = (
        ("large", False),
        ("large", True),
        ("medium", False),
        ("medium", True),
        ("small", True),
    )
    for sprite_size, compact_wm in candidates:
        art = portrait_rows(sprite_size)
        art_w = cell_len(art[0].plain)
        art_h = len(art)
        wm_w = len(_WORDMARK_COMPACT[0] if compact_wm else _WORDMARK_ROWS[0])
        if width >= art_w + len(_GAP) + wm_w and height >= art_h + 2:
            selected = (sprite_size, compact_wm)
            break

    if selected is None:
        # 宽度不足以横排但足够竖排展示清晰像素图或回退静态版
        if width >= 30 and height >= 18:
            art = portrait_rows("small")
            info = _info_lines(compact_wordmark=True, phase=phase, show_commands=height >= 22)
            rows_out = list(art) + [Text("")] + info
            return _center_block(rows_out, width, height)
        return _render_static(width, height)

    sprite_size, compact_wm = selected
    art = portrait_rows(sprite_size)
    art_w = cell_len(art[0].plain)
    info = _info_lines(
        compact_wordmark=compact_wm, phase=phase, show_commands=height >= 12,
    )
    total_rows = max(len(art), len(info))
    art_top = max((total_rows - len(art)) // 2, 0)
    info_top = max((total_rows - len(info)) // 2, 0)
    combined: list[Text] = []
    for row_idx in range(total_rows):
        line = Text(no_wrap=True, overflow="crop")
        art_i = row_idx - art_top
        if 0 <= art_i < len(art):
            line.append(art[art_i])
        else:
            line.append(" " * art_w)
        info_i = row_idx - info_top
        if 0 <= info_i < len(info):
            line.append(_GAP)
            line.append(info[info_i])
        combined.append(line)
    return _center_block(combined, width, height)


# 将整块内容按总宽总高水平并垂直居中
def _center_block(lines: list[Text], width: int, height: int) -> Text:
    block_w = max((cell_len(line.plain) for line in lines), default=0)
    left_pad = " " * max((width - block_w) // 2, 0)
    top_pad = max((height - len(lines)) // 2, 0)
    result = Text(no_wrap=True, overflow="crop")
    if top_pad:
        result.append("\n" * top_pad)
    for idx, line in enumerate(lines):
        if idx:
            result.append("\n")
        if left_pad:
            result.append(left_pad)
        result.append(line)
    return result


# 检查终端是否支持 24 位真彩色与 UTF-8 半块字符
def _supports_pixels(terminal: Console) -> bool:
    return (
        terminal.is_terminal
        and terminal.color_system == "truecolor"
        and not terminal.no_color
        and lookup(terminal.encoding).name == "utf-8"
    )


class ShoreKeeperBranding(Static):
    DEFAULT_CSS = """
    ShoreKeeperBranding {
        height: 1fr;
        width: 1fr;
    }
    """

    # 按真实终端能力初始化高清像素欢迎页与字标流光计时器
    def __init__(
        self,
        *,
        static_art: bool = False,
        terminal: Console | None = None,
        id: str | None = None,
    ) -> None:
        super().__init__(id=id)
        real_terminal = terminal if terminal is not None else Console(file=sys.__stdout__)
        self._pixel_art = not static_art and _supports_pixels(real_terminal)
        self._content_width = 0
        self._content_height = 0
        self._phase = 0.0
        self._paused = static_art
        self._sheen_timer: Timer | None = None

    # 返回字标流光动效是否正在播放
    @property
    def animation_playing(self) -> bool:
        return self._sheen_timer is not None

    # 判断当前窗口尺寸与颜色模式是否启用像素与流光
    @property
    def _shows_pixels(self) -> bool:
        return self.display and self._pixel_art and self._content_width >= 30

    # 绘制当前窗口尺寸对应的守岸人像素首页
    def render(self) -> Text:
        width = self._content_width or 80
        height = self._content_height or 24
        phase = self._phase if self.animation_playing else None
        return render_branding(
            width=width,
            height=height,
            pixel_art=self._pixel_art,
            phase=phase,
        )

    # 切换字标流光的播放与暂停状态
    def toggle_animation(self) -> bool:
        if not self._shows_pixels:
            return False
        self._paused = not self._paused
        self._reset_playback()
        self.refresh()
        return self.animation_playing

    # 显示或隐藏欢迎页时同步启停计时器
    def set_displayed(self, show: bool) -> None:
        if self.display == show:
            return
        self.display = show
        self._reset_playback()
        self.refresh(layout=True)

    # 点击欢迎页时切换字标流光动效
    def on_click(self, event: Click) -> None:
        if self._shows_pixels:
            self.toggle_animation()
            event.stop()

    # 窗口尺寸变化时重算排版并启停计时器
    def on_resize(self) -> None:
        width = self.content_size.width
        height = self.content_size.height
        if width == self._content_width and height == self._content_height:
            return
        was_pixels = self._shows_pixels
        self._content_width = width
        self._content_height = height
        if self._shows_pixels != was_pixels:
            self._reset_playback()
        self.refresh(layout=True)

    # 卸载控件时释放计时器
    def on_unmount(self) -> None:
        self._stop_timer()

    # 停止当前流光计时器
    def _stop_timer(self) -> None:
        if self._sheen_timer is not None:
            self._sheen_timer.stop()
            self._sheen_timer = None

    # 从初始相位同步流光播放状态
    def _reset_playback(self) -> None:
        self._stop_timer()
        self._phase = 0.0
        if self._shows_pixels and not self._paused:
            self._sheen_timer = self.set_interval(_SHEEN_STEP, self._advance_sheen)

    # 推进流光相位并局部重绘
    def _advance_sheen(self) -> None:
        if not self.animation_playing:
            return
        self._phase += _SHEEN_STEP
        self.refresh()
