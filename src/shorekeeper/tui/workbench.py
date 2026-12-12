from __future__ import annotations

import hashlib
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, OptionList, Static
from textual.widgets.option_list import Option


# 用项目或会话标识定位草稿，文件名不包含用户提供的路径。
def draft_path(key: str) -> Path:
    name = hashlib.sha256(key.encode()).hexdigest()
    return Path.home() / ".shorekeeper" / "drafts" / name


# 同目录替换草稿，清空后不再保留文件。
def save_draft(key: str, text: str) -> None:
    path = draft_path(key)
    if not text:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    stream = NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with stream:
            stream.write(text.encode())
        os.replace(stream.name, path)
    finally:
        Path(stream.name).unlink(missing_ok=True)


class ChangesScreen(ModalScreen[tuple[str, str | None] | None]):
    BINDINGS = [("escape", "dismiss", "关闭")]
    DEFAULT_CSS = """
    ChangesScreen { align: center middle; }
    #diff-box { width: 95%; height: 95%; border: round $primary; background: $surface; }
    #diff-list { height: 5; }
    #diff-body { height: 1fr; padding: 0 1; }
    #diff-actions { height: auto; }
    #diff-actions Button { width: 1fr; min-width: 8; }
    """

    # 记录产生差异的运行，避免撤销时误用新一轮的内容。
    def __init__(self, run_id: str, changes: dict[str, str], busy: bool) -> None:
        super().__init__()
        self.run_id = run_id
        self.changes = changes
        self.busy = busy
        self.confirm: str | None = None

    # 变更列表只展示本轮可安全恢复的文件工具写入。
    def compose(self) -> ComposeResult:
        with Vertical(id="diff-box"):
            yield Static("本轮文件变更 · 不包含 Shell 和外部工具的副作用")
            yield OptionList(*(Option(Text(name)) for name in self.changes), id="diff-list")
            with VerticalScroll(id="diff-body"):
                yield Static("", id="patch", markup=False)
            with Horizontal(id="diff-actions"):
                yield Button("撤销此文件", id="undo-one", disabled=self.busy)
                yield Button("撤销本轮", id="undo-all", disabled=self.busy)
                yield Button("关闭", id="diff-close")

    # 用颜色区分被替换的内容和新增内容。
    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        self.confirm = None
        self.query_one("#undo-one", Button).label = "撤销此文件"
        self.query_one("#undo-all", Button).label = "撤销本轮"
        patch = list(self.changes.values())[event.option_index]
        text = Text()
        for line in patch.splitlines():
            style = {"+": "green", "-": "red", "@": "cyan"}.get(line[:1], "")
            text.append(line + "\n", style=style)
        self.query_one("#patch", Static).update(text)
        self.query_one("#diff-body", VerticalScroll).scroll_home(animate=False)

    # 二次确认撤销范围后交由后台校验快照。
    def on_button_pressed(self, event: Button.Pressed) -> None:
        name = event.button.id
        if name == "diff-close":
            self.dismiss(None)
            return
        if self.confirm != name:
            self.confirm = name
            event.button.label = "确认撤销全部" if name == "undo-all" else "确认撤销此文件"
            return
        index = self.query_one("#diff-list", OptionList).highlighted
        if index is not None:
            path = list(self.changes)[index] if name == "undo-one" else None
            self.dismiss((self.run_id, path))
