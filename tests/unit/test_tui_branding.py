import asyncio
from io import StringIO

from rich.console import Console
from textual.app import App, ComposeResult

from shorekeeper.tui.branding import ShoreKeeperBranding, render_branding, render_portrait


# 功能：验证静态与极窄模式保留可读标题、角色名称与命令引导。
# 设计：关闭像素渲染并检查字符轮廓、版本号和斜杠命令表均完整输出。
def test_static_branding_preserves_readable_title_and_character_name() -> None:
    static = render_branding(width=100, height=24, pixel_art=False).plain
    assert "ShoreKeeper" in static
    assert "守岸人" in static
    assert "/workspace" in static
    assert "/knowledge" in static

    narrow = render_branding(width=24, height=12, pixel_art=False).plain
    assert "ShoreKeeper" in narrow
    assert "守岸人" in narrow


# 功能：验证高清守岸人像素形象与块状蓝白渐变字标在真彩终端正确编码。
# 设计：用 Rich 真彩控制台分别编码 40px 像素图和完整首页，核对半块字符、RGB 渐变与命令提示。
def test_wide_branding_emits_truecolor_terminal_cells() -> None:
    large = render_portrait("large")
    assert len(large.plain.splitlines()) == 20
    assert len(large.plain.splitlines()[0]) == 40

    stream = StringIO()
    console = Console(
        file=stream, width=110, force_terminal=True, color_system="truecolor", no_color=False,
    )
    console.print(render_branding(width=110, height=28, pixel_art=True))

    ansi = stream.getvalue()
    assert "▀" in ansi or "▄" in ansi
    assert "38;2;240;248;255" in ansi
    assert "38;2;127;146;214" in ansi
    assert "守岸人 · ShoreKeeperCode" in ansi
    assert "/knowledge" in ansi


# 功能：验证字标流光动效可点击暂停、在隐藏或过窄时停止计时并保留暂停选择。
# 设计：等待真实 Textual 控件处理尺寸事件，再检查缩放和显示切换后的播放状态。
async def test_textual_branding_pauses_animation_and_respects_window_width() -> None:
    console = Console(
        file=StringIO(), width=100, force_terminal=True, color_system="truecolor", no_color=False,
    )
    target_width = 100
    resized = asyncio.Event()

    class ObservedBranding(ShoreKeeperBranding):
        # 在真实动画调整完成后记录目标尺寸的处理结果。
        def on_resize(self) -> None:
            super().on_resize()
            if self.content_size.width == target_width:
                resized.set()

    branding = ObservedBranding(terminal=console, id="brand")

    class BrandingApp(App[None]):
        # 挂载生产欢迎页控件到测试应用
        def compose(self) -> ComposeResult:
            yield branding

    async with BrandingApp().run_test(size=(100, 28)) as pilot:
        await asyncio.wait_for(resized.wait(), timeout=2)
        still = branding.render().spans
        assert branding.animation_playing
        async with asyncio.timeout(2):
            while branding.render().spans == still:
                await pilot.pause(0.05)

        await pilot.click("#brand")
        assert not branding.animation_playing

        target_width = 24
        resized.clear()
        await pilot.resize_terminal(target_width, 14)
        await asyncio.wait_for(resized.wait(), timeout=2)
        assert not branding.animation_playing

        target_width = 100
        resized.clear()
        await pilot.resize_terminal(target_width, 28)
        await asyncio.wait_for(resized.wait(), timeout=2)
        assert not branding.animation_playing
        assert branding.toggle_animation()

        branding.set_displayed(False)
        assert not branding.animation_playing
        assert not branding.toggle_animation()
        branding.set_displayed(True)
        await pilot.pause()
        assert branding.animation_playing

        assert not branding.toggle_animation()
        branding.set_displayed(False)
        branding.set_displayed(True)
        await pilot.pause()
        assert not branding.animation_playing
