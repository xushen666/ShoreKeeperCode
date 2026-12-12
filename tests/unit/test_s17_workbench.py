from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from shorekeeper.core.bus.events import RunFinishedEvent
from shorekeeper.core.config import ShoreKeeperConfig
from shorekeeper.core.events.bus import EventBus
from shorekeeper.core.llm.types import ToolCallBlock
from shorekeeper.core.loop import model_diagnostic
from shorekeeper.core.permissions.manager import PermissionManager
from shorekeeper.core.runner import AgentRunner
from shorekeeper.core.tools.builtin.list_dir import ListDirTool
from shorekeeper.core.tools.invocation import invoke_tool
from shorekeeper.core.tools.registry import ToolRegistry
from shorekeeper.core.workbench import Edit, Turn, current_turn


# 功能：同轮重复编辑按最早版本撤销，保留用户中途写入的内容。
# 设计：对实际文件执行新增、覆盖、外部修改和批量撤销，核对原始字节与冲突保护。
def test_turn_undo(tmp_path: Path) -> None:
    turn = Turn("session", "run", "edit")
    path = tmp_path / "a"
    path.write_bytes(b"red\r\n")
    turn.commit(Edit.prepare(tmp_path, "a", "blue"))
    turn.commit(Edit.prepare(tmp_path, "a", "green"))
    turn.commit(Edit.prepare(tmp_path, "b", "new"))
    assert "-red" in turn.edits[path].diff()
    assert "+green" in turn.edits[path].diff()
    (tmp_path / "b").write_bytes(b"user")
    with pytest.raises(ValueError, match="已被修改"):
        turn.undo(None)
    assert path.read_bytes() == b"green"
    turn.undo("a")
    assert path.read_bytes() == b"red\r\n"
    assert (tmp_path / "b").read_bytes() == b"user"


# 功能：只读禁止写入，自动编辑只覆盖普通项目文件，命令只在同一会话逐字匹配。
# 设计：在同一个权限管理器内处理实际审批事件，切换模式和命令后检查决策与请求次数。
async def test_session_grants(tmp_path: Path) -> None:
    permissions = PermissionManager(timeout_s=1)
    requests = []

    # 通过实际挂起请求的标识确认命令授权。
    async def approve(event: dict[str, Any]) -> None:
        requests.append(event["session_id"])
        permissions.respond(event["tool_use_id"], "session_command")

    turn = Turn("a", "run", "read_only")
    token = current_turn.set(turn)
    try:
        edit = Edit.prepare(tmp_path, "a", "value")
        params = {"path": edit.name, "content": "value"}
        assert await permissions.check_and_wait(
            "1", "write_file", params, "a", approve, edit=edit,
        ) == (False, "auto_deny")
        turn.mode = "edit"
        assert await permissions.check_and_wait(
            "2", "write_file", params, "a", approve, edit=edit,
        ) == (True, "auto_allow")
        for sid, command in (("a", "pytest"), ("a", "pytest"), ("a", "pytest -q"), ("b", "pytest")):
            turn.session_id = sid
            allowed, _ = await permissions.check_and_wait(
                "3", "bash", {"command": command}, sid, approve,
            )
            assert allowed
        assert requests == ["a", "a", "b"]
    finally:
        current_turn.reset(token)


# 功能：目录参数错误立即返回，网络错误提示不包含请求详情。
# 设计：传入真实文件触发目录异常，检查错误分类和诊断文本。
async def test_invalid_directory(tmp_path: Path) -> None:
    (tmp_path / "a").touch()
    registry = ToolRegistry()
    registry.register(ListDirTool(tmp_path))
    result = await invoke_tool(
        registry, ToolCallBlock("1", "list_dir", {"path": "a"}), EventBus(), "r",
    )
    assert result.error_type == "deterministic_error"
    assert "无法连接" in model_diagnostic(ConnectionError("detail"))
    assert "detail" not in model_diagnostic(TimeoutError("detail"))


# 功能：缺少模型密钥时仅发出一个带诊断提示的终态，清理过程不覆盖原错误。
# 设计：清除本次测试使用的凭证变量，交给真实运行器初始化 DeepSeek 客户端并收集事件。
async def test_missing_credentials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("SK_LLM_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    config = ShoreKeeperConfig()
    config.llm.provider = "openai_compatible"
    config.llm.default_model = "deepseek-flash"
    config.llm.base_url = "https://api.deepseek.com"
    finished: list[RunFinishedEvent] = []

    # 只采集运行结束事件，避免把模型请求写进测试输出。
    async def collect(event: BaseModel) -> None:
        if isinstance(event, RunFinishedEvent):
            finished.append(event)

    runner = AgentRunner(config, runs_dir=tmp_path, extra_handlers=[collect])
    await runner.run_and_capture("检查模型配置", workspace_root=tmp_path)
    assert len(finished) == 1
    assert finished[0].reason == "llm_error"
    assert "API Key" in finished[0].diagnostic
