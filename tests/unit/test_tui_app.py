from __future__ import annotations

from io import StringIO

import pytest
from rich.console import Console
from textual.widget import Widget

from shorekeeper.core.bus.events import LlmTokenEvent, RunFinishedEvent, RunStartedEvent
from shorekeeper.tui.app import (
    LLMStreamBlock,
    ShoreKeeperTuiApp,
    ToolCallBlock,
    _param_summary,
    _preview,
)
from shorekeeper.tui.branding import ShoreKeeperBranding
from shorekeeper.tui.widgets import EventRow, ToolCall, ToolGroup


# 功能：验证终端启动后直接展示守岸人欢迎页、输入框与自定义底栏。
# 设计：用 Textual 实际挂载界面，检查未连上后台时欢迎页可见、输入框禁用且底部提示栏存在。
async def test_tui_starts_with_splash_and_workbench(free_port: int) -> None:
    app = ShoreKeeperTuiApp("127.0.0.1", free_port)
    async with app.run_test(size=(120, 36)):
        assert app.query_one(ShoreKeeperBranding).display
        assert app.query_one("#prompt").disabled
        assert app.query_one("#hints").display


# 功能：验证 _preview 超出长度时截断并追加省略号。
# 设计：不依赖任何 TUI 组件，纯函数测试。
def test_preview_truncates() -> None:
    assert _preview("abcde", 3) == "abc…"
    assert _preview("ab", 5) == "ab"


# 功能：验证工具参数摘要优先展示工具最关键字段。
# 设计：覆盖 read_file/bash/note_save 三类常见工具，避免工具块摘要退化成整段 JSON。
def test_param_summary_prefers_key_fields() -> None:
    assert _param_summary("read_file", {"path": "README.md"}) == "path='README.md'"
    assert _param_summary("bash", {"command": "echo hi", "timeout": 1}) == "command='echo hi'"
    assert _param_summary("note_save", {"content": "Python 3.12"}) == "content='Python 3.12'"


# 功能：验证 llm.token 事件累积到 AnswerBlock，不连续 token 各自新开一块。
# 设计：收集追加的 widgets，断言连续 token 复用同一回复块。
def test_llm_tokens_accumulate_in_block() -> None:
    app = ShoreKeeperTuiApp("127.0.0.1", 9999)
    appended: list[Widget] = []
    app._append = lambda w, **_: appended.append(w)  # type: ignore[method-assign]

    app._handle_event({"type": "llm.token", "token": "Hello", "run_id": "r", "ts": "t"})
    app._handle_event({"type": "llm.token", "token": " world", "run_id": "r", "ts": "t"})

    assert len(appended) == 1
    assert isinstance(appended[0], LLMStreamBlock)
    assert appended[0]._text == "Hello world"


# 功能：验证 AnswerBlock 定稿后会通过安静版 Markdown 渲染正文并保留左竖线。
# 设计：调用 finalize_markdown 后经 Rich Console 渲染输出，核对标题、列表与代码块内容。
def test_llm_block_finalize_renders_markdown() -> None:
    block = LLMStreamBlock()
    block.append_token("## Title\n\n- one\n\n```python\nprint('hi')\n```")
    block.finalize_markdown()
    assert block._finalized
    stream = StringIO()
    Console(file=stream, width=80).print(block.content)
    rendered = stream.getvalue()
    assert "Title" in rendered
    assert "print('hi')" in rendered


# 功能：验证工具调用打断流式文本后，前段文本定稿降级，后续 token 开启新块。
# 设计：在两段 token 之间插入 bash 工具事件，断言前一段被标记为 narration 并开启新块。
def test_llm_block_resets_after_non_token_event() -> None:
    app = ShoreKeeperTuiApp("127.0.0.1", 9999)
    appended: list[Widget] = []
    app._append = lambda w, **_: appended.append(w)  # type: ignore[method-assign]

    app._handle_event({"type": "llm.token", "token": "先检查文件", "run_id": "r", "ts": "t"})
    app._handle_event({
        "type": "tool.call_started",
        "tool_use_id": "t1",
        "tool_name": "bash",
        "params": {"command": "ls"},
        "run_id": "r",
        "ts": "t",
    })
    app._handle_event({"type": "llm.token", "token": "已完成", "run_id": "r", "ts": "t"})

    llm_blocks = [w for w in appended if isinstance(w, LLMStreamBlock)]
    assert len(llm_blocks) == 2
    assert llm_blocks[0]._finalized
    assert llm_blocks[0]._narration


# 功能：验证 run.started 事件追加包含 run_id 与目标的台账事件行。
# 设计：收集追加的 EventRow 并经 Rich Console 渲染核对关键字段。
def test_run_started_appends_widget_with_content() -> None:
    app = ShoreKeeperTuiApp("127.0.0.1", 9999)
    appended: list[Widget] = []
    app._append = lambda w, **_: appended.append(w)  # type: ignore[method-assign]

    app._handle_event({
        "type": "run.started", "run_id": "run-abc", "goal": "do the thing", "ts": "t",
    })

    assert len(appended) == 1
    assert isinstance(appended[0], EventRow)
    stream = StringIO()
    Console(file=stream, width=100).print(appended[0].content)
    text = stream.getvalue()
    assert "run-abc" in text
    assert "do the thing" in text


# 功能：验证 run.finished success 追加带 run-ok 样式和 completed 的事件行。
# 设计：收集追加的 EventRow，核对类名与渲染文本。
def test_run_finished_success_shows_completed() -> None:
    app = ShoreKeeperTuiApp("127.0.0.1", 9999)
    appended: list[Widget] = []
    app._append = lambda w, **_: appended.append(w)  # type: ignore[method-assign]

    app._handle_event({
        "type": "run.finished", "run_id": "r", "status": "success", "steps": 3, "ts": "t",
    })

    assert len(appended) == 1
    assert appended[0].has_class("run-ok")
    stream = StringIO()
    Console(file=stream, width=100).print(appended[0].content)
    assert "completed" in stream.getvalue()


# 功能：验证 run.finished failed 追加带 run-err 样式和失败原因的事件行。
# 设计：与 success 对称，核对类名与失败原因字段。
def test_run_finished_failed_shows_red() -> None:
    app = ShoreKeeperTuiApp("127.0.0.1", 9999)
    appended: list[Widget] = []
    app._append = lambda w, **_: appended.append(w)  # type: ignore[method-assign]

    app._handle_event({
        "type": "run.finished",
        "run_id": "r",
        "status": "failed",
        "steps": 1,
        "reason": "llm_error",
        "ts": "t",
    })

    assert len(appended) == 1
    assert appended[0].has_class("run-err")
    stream = StringIO()
    Console(file=stream, width=100).print(appended[0].content)
    rendered = stream.getvalue()
    assert "failed" in rendered
    assert "llm_error" in rendered


@pytest.mark.parametrize(
    ("reason", "conversation_label", "sidebar_label"),
    [
        ("exceeded_max_steps", "已达到步数上限", "已达到步数上限"),
        ("no_progress", "工具调用没有产生新结果", "工具暂无新结果"),
    ],
)
# 功能：达到步数上限或因无进展而结束时，工作台保留阶段答复并显示具体原因。
# 设计：向已挂载的工作台传入协议事件，分别检查对话区和侧栏的渲染结果。
async def test_incomplete_run_preserves_answer(
    free_port: int, reason: str, conversation_label: str, sidebar_label: str,
) -> None:
    app = ShoreKeeperTuiApp("127.0.0.1", free_port)
    async with app.run_test(size=(120, 36)) as pilot:
        run_id = "run-123456"
        ts = "2026-12-04T08:20:00Z"
        app._handle_event(RunStartedEvent(run_id=run_id, goal="检查配置", ts=ts).model_dump())
        app._handle_event(LlmTokenEvent(run_id=run_id, token="已核对配置。", ts=ts).model_dump())
        app._handle_event(RunFinishedEvent(
            run_id=run_id, status="failed", reason=reason, steps=2, ts=ts,
        ).model_dump())
        await pilot.pause()

        assert app.query_one(LLMStreamBlock).answer_text == "已核对配置。"
        stream = StringIO()
        console = Console(file=stream, width=100)
        console.print(app.query(EventRow).last().content)
        assert f"{conversation_label}，本轮未完成" in stream.getvalue()
        stream.seek(0)
        stream.truncate()
        console.print(app.p_memory.body.content)
        assert sidebar_label in stream.getvalue()


# 功能：验证写入/命令工具追加独立 ToolRow，只读工具归入 ToolGroup。
# 设计：分别发送 bash 与连续两次 read_file 事件，核对挂接的组件类型与完成状态。
def test_tool_call_started_and_finished() -> None:
    app = ShoreKeeperTuiApp("127.0.0.1", 9999)
    appended: list[Widget] = []
    app._append = lambda w, **_: appended.append(w)  # type: ignore[method-assign]

    app._handle_event({
        "type": "tool.call_started",
        "tool_use_id": "uid-1",
        "tool_name": "bash",
        "params": {"command": "echo hi"},
        "run_id": "r",
        "ts": "t",
    })
    assert "uid-1" in app._pending_tool_blocks

    app._handle_event({
        "type": "tool.call_finished",
        "tool_use_id": "uid-1",
        "tool_name": "bash",
        "elapsed_ms": 42,
        "output": "hi",
        "run_id": "r",
        "ts": "t",
    })
    assert "uid-1" not in app._pending_tool_blocks
    block = appended[0]
    assert isinstance(block, ToolCallBlock)
    assert block.call.finished
    assert block.call.output == "hi"

    app._handle_event({
        "type": "tool.call_started",
        "tool_use_id": "r1",
        "tool_name": "read_file",
        "params": {"path": "a.py"},
        "run_id": "r",
        "ts": "t",
    })
    app._handle_event({
        "type": "tool.call_started",
        "tool_use_id": "r2",
        "tool_name": "read_file",
        "params": {"path": "b.py"},
        "run_id": "r",
        "ts": "t",
    })
    assert isinstance(appended[1], ToolGroup)
    assert len(appended[1].calls) == 2


# 功能：验证 note_save 成功完成时工具行显示 remembered。
# 设计：直接构造 ToolCallBlock 并设置完成结果，渲染后核对文案。
def test_note_save_tool_block_shows_remembered() -> None:
    block = ToolCallBlock(ToolCall("note_save", {"content": "Python 3.12"}))
    block.set_result("saved", 3)
    stream = StringIO()
    Console(file=stream, width=100).print(block._build())
    assert "remembered" in stream.getvalue()


# 功能：验证未知事件类型静默忽略且不追加任何 widget。
# 设计：发送未知事件类型，断言 appended 为空。
def test_unknown_event_silently_ignored() -> None:
    app = ShoreKeeperTuiApp("127.0.0.1", 9999)
    appended: list[Widget] = []
    app._append = lambda w, **_: appended.append(w)  # type: ignore[method-assign]

    app._handle_event({"type": "some.unknown.type", "run_id": "r", "ts": "t"})
    assert appended == []
