from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from pathlib import Path

import pytest
from dotenv import load_dotenv
from textual.pilot import Pilot
from textual.widgets import OptionList, Static, TextArea

from kama_claude.core.session.store import SessionStore
from kama_claude.tui.app import KamaTuiApp
from tests.conftest import daemon_process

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


# 功能：验证重启 daemon 后，TUI 能继续原聊天并将新回复保存到原会话。
# 设计：通过 Textual 键盘操作和两个真实 daemon 进程访问同一存储目录，检查模型从旧历史中找回输入值。
async def test_tui_resumes_chat_with_real_model(tmp_path: Path, free_port: int) -> None:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env", override=False)
    if not os.environ.get("ANTHROPIC_API_KEY"):
        pytest.skip("需要通过环境变量配置 ANTHROPIC_API_KEY")

    marker = "cedar-73821"
    first_message = f"Remember the value {marker} for this conversation. Reply with only OK."
    next_message = "What exact value did I ask you to remember? Reply with only that value."
    store = SessionStore(tmp_path / ".kama" / "sessions")

    async with daemon_process(tmp_path, free_port, with_model=True):
        app = KamaTuiApp("127.0.0.1", free_port)
        async with app.run_test() as pilot:
            session_list = app.query_one("#session-list", OptionList)
            await _wait_until(lambda: session_list.option_count == 1, pilot, 10)
            session_list.highlighted = session_list.get_option_index("new")
            await pilot.press("enter")
            await _wait_until(lambda: app._session_id is not None, pilot, 10)
            await pilot.pause()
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
        app = KamaTuiApp("127.0.0.1", free_port)
        async with app.run_test() as pilot:
            session_list = app.query_one("#session-list", OptionList)
            await _wait_until(lambda: session_list.option_count == 2, pilot, 10)
            session_list.highlighted = session_list.get_option_index(session_id)
            await pilot.press("enter")
            await _wait_until(lambda: app._session_id == session_id, pilot, 10)
            await pilot.pause()
            prompt = app.query_one("#prompt", TextArea)
            assert prompt.disabled or prompt.read_only
            assert first_message in str(app.query_one(".user-turn", Static).content)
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
