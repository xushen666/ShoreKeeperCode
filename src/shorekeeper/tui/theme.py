from __future__ import annotations

import os

from textual.theme import Theme

BG = "#0B1018"
SURFACE = "#121A26"
RAISED = "#182334"
MUTED = "#6F87A6"
TEXT = "#E6F1FA"

ICE_WHITE = "#F0F8FF"
CYAN = "#7DE8F8"
ICE_BLUE = "#8CE8FF"
OCEAN = "#74A3E8"
IRIS = "#7F92D6"

MOTION = ICE_BLUE
COL_LEFT = IRIS
COL_MAIN = "#6CC4DC"
COL_RIGHT = OCEAN

WARN_HEX = "#E8BE7A"
ERROR_HEX = "#E88294"
ADD_HEX = "#7FC4A6"
MEMORY_HEX = "#B8A9F5"


# 在两个十六进制颜色之间做线性插值
def lerp_hex(color_a: str, color_b: str, t: float) -> str:
    clamped = max(0.0, min(t, 1.0))
    rgb_a = tuple(int(color_a[i : i + 2], 16) for i in (1, 3, 5))
    rgb_b = tuple(int(color_b[i : i + 2], 16) for i in (1, 3, 5))
    return "#" + "".join(
        f"{round(left + (right - left) * clamped):02x}"
        for left, right in zip(rgb_a, rgb_b, strict=True)
    )


# 判断是否处于 NO_COLOR 单色模式
def no_color() -> bool:
    return bool(os.environ.get("NO_COLOR"))


# 按单色或彩色模式选择 Rich 样式字符串
def _style(color: str, mono: str = "dim") -> str:
    return mono if no_color() else color


SHOREKEEPER_THEME = Theme(
    name="shorekeeper",
    primary=ICE_BLUE,
    secondary=IRIS,
    accent=COL_MAIN,
    foreground=TEXT,
    background=BG,
    surface=SURFACE,
    panel=SURFACE,
    success=ADD_HEX,
    warning=WARN_HEX,
    error=ERROR_HEX,
    dark=True,
)

S_DIM = "dim"
S_STRUCT = _style(MUTED)
S_LABEL = _style("#A9C4DC", "")
S_MOTION = _style(MOTION, "bold")
S_ERROR = _style(ERROR_HEX, "bold")
S_WARN = _style(WARN_HEX, "bold")
S_ADD = _style(ADD_HEX, "")
S_MEMORY = _style(MEMORY_HEX, "")

APP_CSS = """
Screen {
    background: $background;
    color: $text;
}
#body {
    height: 1fr;
    background: $background;
}
#side {
    width: 26;
    height: 1fr;
}
#aside {
    width: 24;
    height: 1fr;
}
#main {
    width: 1fr;
    height: 1fr;
}
#body.compact #side, #body.compact #aside {
    display: none;
}
#body.focus-mode #side, #body.focus-mode #aside {
    display: none;
}
#body.focus-mode {
    align-horizontal: center;
}
#body.focus-mode #main {
    max-width: 120;
}
#body.focus-mode #compact-bar {
    display: block;
}
#controls {
    height: auto;
    padding: 0 1;
    background: $surface;
    color: $primary;
}
#compact-bar {
    display: none;
    height: 1;
    padding: 0 1;
    background: $surface;
    color: $text-muted;
}
#body.compact #compact-bar {
    display: block;
}
#body.compact #approval-preview {
    max-height: 4;
}
.panel {
    border: round $secondary;
    border-title-color: $text-muted;
    border-subtitle-color: $text-muted;
    padding: 0 1;
    background: $background;
    overflow-y: auto;
    scrollbar-size-vertical: 1;
    scrollbar-background: $background;
    scrollbar-color: #2A3C54;
    scrollbar-color-hover: #4A6A8F;
}
.panel:focus, .panel.-active {
    border: round $primary;
    border-title-color: $primary;
    border-subtitle-color: $primary;
}
#p-status { height: 6; }
#p-sessions { height: 1fr; min-height: 6; }
#p-memory { height: 1fr; min-height: 6; }
#p-tasks { height: 2fr; min-height: 5; }
#p-changes { height: 1fr; min-height: 4; }
#p-mcp { height: 1fr; min-height: 4; }
#p-skills { height: 1fr; min-height: 4; }

#content {
    height: 1fr;
    overflow: hidden;
    padding: 0;
}
#log-view {
    height: 1fr;
    padding: 0 1;
    background: $background;
    scrollbar-size-vertical: 1;
    scrollbar-size-horizontal: 1;
    scrollbar-background: $background;
    scrollbar-color: #2A3C54;
    scrollbar-color-hover: #4A6A8F;
}
#start-brand, #banner {
    height: 1fr;
    width: 1fr;
}
#input-panel {
    height: auto;
    min-height: 3;
    max-height: 8;
    padding: 0 1;
    overflow: hidden;
}
#prompt {
    height: auto;
    min-height: 1;
    max-height: 6;
    border: none;
    background: $background;
    color: $text;
    padding: 0;
    margin: 0;
    scrollbar-size-vertical: 1;
}
#prompt:focus {
    border: none;
    background: $background;
}
#hints {
    dock: bottom;
    height: 1;
    padding: 0 1;
    background: $background;
    color: $text-muted;
}
.answer {
    padding: 0;
    color: $text;
    height: auto;
}
.answer.-narration {
    color: $text-muted;
}
.user-turn {
    padding: 1 0 0 0;
    color: $text;
    text-style: bold;
    height: auto;
}
.gap {
    height: 1;
}
.about-row {
    height: auto;
    width: 1fr;
    padding: 1 0;
}
.about-art {
    height: auto;
    width: auto;
    padding: 0 2 0 1;
}
.about-slot {
    height: 100%;
    width: 1fr;
    align-vertical: middle;
}
.about-col {
    height: auto;
    width: 1fr;
    padding: 0 1;
}
.about-info {
    height: auto;
    width: 1fr;
    padding: 1 0 0 0;
}
SlashCompleteWidget {
    height: auto;
    max-height: 7;
    padding: 0 1;
    margin: 0 1;
    background: $surface;
    border: round $accent;
    overflow-y: auto;
}
OptionList {
    background: $background;
    color: $text;
    border: none;
}
OptionList > .option-list--option-highlighted {
    background: #1C324B;
    color: #F0F8FF;
    text-style: bold;
}
OptionList:focus > .option-list--option-highlighted {
    background: #234263;
    color: #F0F8FF;
    text-style: bold;
}
"""
