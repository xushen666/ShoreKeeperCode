from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable
from pathlib import Path

import pytest
from dotenv import load_dotenv
from textual.pilot import Pilot
from textual.widgets import Static, TextArea

from shorekeeper.core.session.store import SessionStore
from shorekeeper.tui.app import LLMStreamBlock, ShoreKeeperTuiApp
from shorekeeper.tui.widgets import EventRow
from tests.conftest import daemon_process
from tests.integration.test_s75_tui_sessions import _render_widget, _select

pytestmark = pytest.mark.integration


# 等待界面处理键盘输入、Socket 响应和流式事件。
async def _wait_until(ready: Callable[[], bool], pilot: Pilot[None], timeout: float) -> None:
    async with asyncio.timeout(timeout):
        while not ready():
            await pilot.pause(0.05)


# 从真实存档中的助手消息提取文本。
def _assistant_text(content: str | list[dict[str, str]]) -> str:
    if isinstance(content, str):
        return content
    return "".join(block["text"] for block in content if block["type"] == "text")


# 功能：多次工具失败后，工作台保留阶段答复，并在原会话开放输入。
# 设计：通过真实守护进程读取一个存在的文件和四个缺失文件，核对阶段结果、结束提示与下轮答复。
async def test_tui_continues_after_no_progress(tmp_path: Path, free_port: int) -> None:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env", override=False)
    if not os.environ.get("ANTHROPIC_API_KEY"):
        pytest.skip("需要通过环境变量配置 ANTHROPIC_API_KEY")

    marker = "lichen-49807"
    (tmp_path / "record.txt").write_text(f"Project marker: {marker}\n", encoding="utf-8")
    store = SessionStore(tmp_path / ".shorekeeper" / "sessions")
    async with daemon_process(tmp_path, free_port, with_model=True):
        app = ShoreKeeperTuiApp("127.0.0.1", free_port)
        async with app.run_test() as pilot:
            await _select(pilot, app, "new")
            session_id = app._session_id
            assert session_id is not None
            prompt = app.query_one("#prompt", TextArea)
            prompt.load_text(
                "Use read_file for exactly these files in order: record.txt, missing-a.txt, "
                "missing-b.txt, missing-c.txt, missing-d.txt. Call it once per step and wait for "
                "that result before calling it for the next file. Continue after each failure. "
                "After all five attempts, report the exact marker you read and any missing files."
            )
            await pilot.press("enter")
            await _wait_until(lambda: app._busy, pilot, 15)
            await _wait_until(lambda: not app._busy and not prompt.disabled, pilot, 90)

            assert any("工具调用没有产生新结果，本轮未完成" in _render_widget(row)
                       for row in app.query(EventRow))
            assert marker in app.query(LLMStreamBlock).last().answer_text

            prompt.load_text("Reply with the exact marker from the previous turn. Use no tools.")
            prompt.focus()
            await pilot.press("enter")
            await _wait_until(lambda: bool(app.query(".run-ok")) and not app._busy, pilot, 90)
            assert app._session_id == session_id
            assert len(store.read_meta(session_id).run_ids) == 2
            assert marker in _assistant_text(store.read_messages(session_id)[-1]["content"])


# 功能：验证重启 daemon 后，TUI 能继续原聊天并将新回复保存到原会话。
# 设计：通过 Textual 键盘操作和两个真实 daemon 进程访问同一存储目录，检查模型从旧历史中找回输入值。
async def test_tui_resumes_chat_with_real_model(tmp_path: Path, free_port: int) -> None:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env", override=False)
    if not os.environ.get("ANTHROPIC_API_KEY"):
        pytest.skip("需要通过环境变量配置 ANTHROPIC_API_KEY")

    marker = "cedar-73821"
    first_message = f"Remember the value {marker} for this conversation. Reply with only OK."
    next_message = "What exact value did I ask you to remember? Reply with only that value."
    store = SessionStore(tmp_path / ".shorekeeper" / "sessions")

    async with daemon_process(tmp_path, free_port, with_model=True):
        app = ShoreKeeperTuiApp("127.0.0.1", free_port)
        async with app.run_test() as pilot:
            await _select(pilot, app, "new")
            session_id = app._session_id
            assert session_id is not None

            prompt = app.query_one("#prompt", TextArea)
            prompt.load_text(first_message)
            await pilot.press("enter")
            await _wait_until(
                lambda: bool(app.query(".run-ok, .run-err")) and not app._busy, pilot, 120
            )
            assert app.query(".run-ok"), "第一轮模型调用失败"
            await pilot.press("ctrl+e")
            await _wait_until(lambda: store.read_meta(session_id).status == "closed", pilot, 10)
            await pilot.press("ctrl+q")

    previous_messages = store.read_messages(session_id)
    assert previous_messages[0] == {"role": "user", "content": first_message}
    assert previous_messages[-1]["role"] == "assistant"
    previous_run_ids = list(store.read_meta(session_id).run_ids)

    async with daemon_process(tmp_path, free_port, with_model=True):
        app = ShoreKeeperTuiApp("127.0.0.1", free_port)
        async with app.run_test() as pilot:
            await _select(pilot, app, session_id)
            prompt = app.query_one("#prompt", TextArea)
            assert prompt.disabled or prompt.read_only
            assert first_message in _render_widget(app.query_one(".user-turn", Static))
            assert store.read_meta(session_id).run_ids == previous_run_ids

            await pilot.press("ctrl+r")
            await _wait_until(lambda: not prompt.disabled and not prompt.read_only, pilot, 10)
            prompt.load_text(next_message)
            await pilot.press("enter")
            await _wait_until(
                lambda: bool(app.query(".run-ok, .run-err")) and not app._busy, pilot, 120
            )
            assert app.query(".run-ok"), "继续会话时模型调用失败"
            await pilot.press("ctrl+q")

    messages = store.read_messages(session_id)
    assert messages[:len(previous_messages)] == previous_messages
    user_turns = [
        row["content"] for row in messages
        if row["role"] == "user" and isinstance(row["content"], str)
    ]
    assert user_turns == [first_message, next_message]
    assert messages[-1]["role"] == "assistant"
    assert marker in _assistant_text(messages[-1]["content"])
    run_ids = store.read_meta(session_id).run_ids
    assert len(run_ids) == len(previous_run_ids) + 1
    assert run_ids[:-1] == previous_run_ids


# 功能：在正常会话中断开模型运行后，验证同一个输入框可继续使用已读的文件结果。
# 设计：用真实模型读临时文件，观察工具完成后按 Ctrl+X，再发送后续指示读取同一会话历史。
async def test_tui_continues_chat_after_interrupt(tmp_path: Path, free_port: int) -> None:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env", override=False)
    if not os.environ.get("ANTHROPIC_API_KEY"):
        pytest.skip("需要通过环境变量配置 ANTHROPIC_API_KEY")
    marker = "alder-672941"
    record = tmp_path / "record.txt"
    record.write_text(f"Project marker: {marker}\n", encoding="utf-8")
    (tmp_path / "other.txt").write_text("This is the second check.", encoding="utf-8")
    store = SessionStore(tmp_path / ".shorekeeper" / "sessions")

    async with daemon_process(tmp_path, free_port, with_model=True):
        app = ShoreKeeperTuiApp("127.0.0.1", free_port)
        async with app.run_test() as pilot:
            await _select(pilot, app, "new")
            session_id = app._session_id
            assert session_id is not None
            prompt = app.query_one("#prompt", TextArea)
            prompt.load_text(
                "Call read_file on record.txt first, wait for its result, then call "
                "read_file again for other.txt and report both results."
            )
            await pilot.press("enter")

            # 等待真实工具结果进入运行日志。
            def tool_result_saved() -> bool:
                for path in store.runs_dir(session_id).glob("*/events.jsonl"):
                    events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
                    if any(event["type"] == "tool.call_finished" and
                           marker in event.get("output", "") for event in events):
                        return True
                return False

            await _wait_until(tool_result_saved, pilot, 90)
            assert app._busy
            await pilot.press("ctrl+x")
            await _wait_until(lambda: not prompt.disabled and not prompt.read_only, pilot, 10)
            assert "cancelled" in _render_widget(app.query(".run-err").last())
            record.unlink()

            prompt.load_text("Reply with the exact project marker from the first tool result. Use no tools.")
            prompt.focus()
            await pilot.press("enter")
            await _wait_until(lambda: bool(app.query(".run-ok")) and not app._busy, pilot, 90)
            assert app._session_id == session_id
            assert len(store.read_meta(session_id).run_ids) == 2
            assert marker in _assistant_text(store.read_messages(session_id)[-1]["content"])
