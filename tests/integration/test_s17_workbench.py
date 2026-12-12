from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from shorekeeper.tui.app import ChatTextArea, ShoreKeeperTuiApp
from shorekeeper.tui.widgets import ToolRow
from shorekeeper.tui.workbench import ChangesScreen
from tests.conftest import daemon_process
from tests.integration.test_s75_tui_sessions import _wait_connected
from tests.integration.test_s86_tui_workbench import _wait_for


# 功能：真实 DeepSeek 从项目首页执行修改和测试，工作台可撤销改动并恢复会话草稿。
# 设计：只给临时目录提供一份有错的输入和一个单元测试，逐项核对审批参数再放行。
@pytest.mark.integration
async def test_deepseek_workbench(
    tmp_path: Path, free_port: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = os.environ.get("DEEPSEEK_API_KEY")
    if not key:
        pytest.skip("需要通过环境变量配置 DEEPSEEK_API_KEY")
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv("SK_LLM_PROVIDER", "openai_compatible")
    monkeypatch.setenv("SK_LLM_DEFAULT_MODEL", "deepseek-flash")
    monkeypatch.setenv("SK_LLM_BASE_URL", "https://api.deepseek.com")
    monkeypatch.setenv("SK_LLM_API_KEY", key)
    monkeypatch.setenv("SK_MAX_STEPS", "7")
    root = tmp_path / "project"
    root.mkdir()
    target = root / "value.txt"
    target.write_bytes(b"red")
    (root / "test_value.py").write_text(
        "import unittest\nfrom pathlib import Path\n"
        "class Value(unittest.TestCase):\n"
        "    def test_value(self):\n"
        "        self.assertEqual(Path('value.txt').read_text().strip(), 'green')\n",
        encoding="utf-8",
    )
    async with daemon_process(tmp_path, free_port, with_model=True):
        app = ShoreKeeperTuiApp("127.0.0.1", free_port, startup_root=root)
        async with app.run_test(size=(120, 36)) as pilot:
            await _wait_connected(pilot, app)
            assert app._workspace and Path(app._workspace.root) == root
            assert not app.query_one("#side").display
            await pilot.click("#controls", offset=(3, 0))
            assert app._approval_modes[app._view_key()] == "read_only"
            await pilot.press("shift+tab", "shift+tab")
            assert app._approval_modes[app._view_key()] == "default"
            prompt = app.query_one(ChatTextArea)
            prompt.focus()
            prompt.text = (
                "用 read_file 读 test_value.py 和 value.txt，按测试要求用 write_file 修复 "
                "value.txt，再用 bash 执行 python -m unittest -q。只回答测试结果。"
            )
            await pilot.press("enter")
            async with asyncio.timeout(90):
                for tool in ("write_file", "bash"):
                    while not app._pending_permissions:
                        assert app._busy, app._state
                        await pilot.pause(0.05)
                    event = next(iter(app._pending_permissions.values()))
                    assert event["tool_name"] == tool
                    if tool == "write_file":
                        assert event["params"]["path"] == "value.txt"
                        assert "-red" in event["params"]["diff"]
                        assert "+green" in event["params"]["diff"]
                        assert target.read_bytes() == b"red"
                    else:
                        assert event["params"]["command"] == "python -m unittest -q"
                    await pilot.press("y")
                    await _wait_for(
                        pilot, lambda: event["tool_use_id"] not in app._pending_permissions,
                    )
                while app._busy:
                    await pilot.pause(0.05)
            assert target.read_bytes().strip() == b"green"
            shell = next(row.call for row in app.query(ToolRow) if row.call.name == "bash")
            assert not shell.is_error and "OK" in shell.output
            assert app._last_answer
            await pilot.press("f3")
            await _wait_for(pilot, lambda: isinstance(app.screen, ChangesScreen))
            await pilot.click("#undo-one")
            await pilot.pause(0.4)
            await pilot.click("#undo-one")
            await _wait_for(pilot, lambda: target.read_bytes() == b"red")
            prompt.text = "留到下次"
            await pilot.pause()
            sid = app._session_id
        reopened = ShoreKeeperTuiApp("127.0.0.1", free_port, startup_root=root)
        async with reopened.run_test(size=(80, 24)) as pilot:
            await _wait_connected(pilot, reopened)
            assert not reopened._session_id
            await pilot.click("#controls", offset=(3, 1))
            await _wait_for(pilot, lambda: reopened._session_id == sid)
            assert reopened.query_one(ChatTextArea).text == "留到下次"
            prompt = reopened.query_one(ChatTextArea)
            prompt.text = "请用 bash 执行 python --version，等我批准再报告结果。"
            previous = reopened._active_run
            await pilot.press("enter")
            await _wait_for(pilot, lambda: reopened._active_run != previous)
            prompt.text = "仅执行这一个命令。"
            await pilot.press("ctrl+enter")
            await _wait_for(pilot, lambda: not prompt.text)
            prompt.text = "排队后停止"
            await pilot.press("enter")
            assert reopened._queue.get(sid or "") == ["排队后停止"]
            async with asyncio.timeout(30):
                while not reopened._pending_permissions:
                    assert reopened._busy
                    await pilot.pause(0.05)
            await pilot.press("ctrl+x")
            await _wait_for(pilot, lambda: not reopened._busy and bool(prompt.text))
            assert prompt.text == "排队后停止"
            assert not reopened._pending_permissions
