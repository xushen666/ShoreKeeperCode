from __future__ import annotations

from rich.console import Console, ConsoleOptions, RenderResult
from rich.markdown import CodeBlock, Heading, HorizontalRule, Markdown
from rich.segment import Segment
from rich.style import Style
from rich.syntax import Syntax
from rich.text import Text
from rich.theme import Theme

QUIET_MD = Theme(
    {
        "markdown.h1": "bold",
        "markdown.h2": "bold",
        "markdown.h3": "bold",
        "markdown.h4": "bold",
        "markdown.h5": "bold",
        "markdown.h6": "bold",
        "markdown.h7": "bold",
        "markdown.h1.border": "none",
        "markdown.code": "bold",
        "markdown.code_block": "",
        "markdown.block_quote": "dim",
        "markdown.list": "",
        "markdown.item.bullet": "dim",
        "markdown.item.number": "dim",
        "markdown.hr": "dim",
        "markdown.link": "underline",
        "markdown.link_url": "dim underline",
        "markdown.table.border": "dim",
        "markdown.table.header": "bold",
    },
    inherit=True,
)


class QuietHeading(Heading):
    # 取消默认居中边框，统一按对话左对齐输出标题
    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        text = self.text.copy()
        text.justify = "left"
        yield text


class QuietRule(HorizontalRule):
    # 用三字符短横线代替整行铺满的水平分隔线
    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        yield Text("───", style=console.get_style("markdown.hr", default="dim"))


class QuietCodeBlock(CodeBlock):
    # 使用透明底色与左侧细竖线渲染语法高亮代码块
    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        code = str(self.text).rstrip()
        syntax = Syntax(
            code,
            self.lexer_name,
            theme=self.theme,
            word_wrap=True,
            padding=0,
            background_color="default",
        )
        bar = Style(dim=True)
        inner = options.update_width(max(options.max_width - 2, 4))
        for line in console.render_lines(syntax, inner, pad=False):
            yield Segment("│ ", bar)
            yield from line
            yield Segment("\n")


class QuietMarkdown(Markdown):
    elements = {
        **Markdown.elements,
        "heading_open": QuietHeading,
        "hr": QuietRule,
        "fence": QuietCodeBlock,
        "code_block": QuietCodeBlock,
    }

    # 在安静主题上下文中渲染 Markdown 正文
    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        with console.use_theme(QUIET_MD):
            yield from super().__rich_console__(console, options)
