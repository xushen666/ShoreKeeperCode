from __future__ import annotations

import asyncio
import json
import tomllib
from pathlib import Path

from shorekeeper.cli.commands.core import _graceful_shutdown
from shorekeeper.cli.commands.init import cmd_init
from shorekeeper.core.app import CoreApp
from shorekeeper.core.bus.commands import AgentRunCommand
from shorekeeper.core.config import ShoreKeeperConfig


# 功能：验证 `sk init --local --non-interactive` 正确生成 TOML 配置、.env 及 .gitignore 条目
# 设计：在临时目录预置空 .gitignore 后执行 cmd_init，解析 config.toml 与 .env 校验字段
def test_cmd_init_local_non_interactive(tmp_path: Path, monkeypatch: object) -> None:
    import pytest

    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".gitignore").write_text(".venv/\n", encoding="utf-8")

    cmd_init(
        local=True,
        provider="openai_compatible",
        model="gpt-4o-mini",
        base_url="https://api.openai.com/v1",
        api_key="sk-demo-key",
        non_interactive=True,
    )

    cfg_path = tmp_path / ".shorekeeper" / "config.toml"
    env_path = tmp_path / ".shorekeeper" / ".env"
    assert cfg_path.is_file()
    assert env_path.is_file()

    parsed = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    assert parsed["llm"]["provider"] == "openai_compatible"
    assert parsed["llm"]["default_model"] == "gpt-4o-mini"
    assert parsed["agent"]["run_timeout_s"] == 0.0
    assert "max_steps" not in parsed["agent"]
    assert "budget" not in parsed

    env_text = env_path.read_text(encoding="utf-8")
    assert "OPENAI_API_KEY=sk-demo-key" in env_text
    assert "SK_LLM_API_KEY=sk-demo-key" in env_text
    assert ".shorekeeper/.env" in (tmp_path / ".gitignore").read_text(encoding="utf-8")


# 功能：验证 CoreApp 的 core.shutdown RPC 处理器设置停机事件，以及 AgentRunCommand 审批模式校验
# 设计：构造 CoreApp 实例绑定内存 Event 并调用 _shutdown_handler，同时测试 AgentRunCommand 默认值
async def test_core_shutdown_handler_and_agent_run_command() -> None:
    app = CoreApp()
    shutdown_evt = asyncio.Event()
    app._shutdown_event = shutdown_evt
    res = await app._shutdown_handler({})
    assert res.status == "shutting_down"
    assert shutdown_evt.is_set()

    cmd_default = AgentRunCommand(goal="hi")
    assert cmd_default.approval_mode == "default"
    cmd_ro = AgentRunCommand(goal="inspect", approval_mode="read_only")
    assert cmd_ro.approval_mode == "read_only"


# 功能：验证 _graceful_shutdown 使用单次有界 JSON-RPC 发送 core.shutdown 并等待端口关闭
# 设计：启动本地 TCP 服务接收 core.shutdown 后立即关闭服务端，断言函数快速返回 True 且不挂起
async def test_graceful_shutdown_sends_rpc_and_waits_for_close() -> None:
    received: list[dict[str, object]] = []
    server_holder: list[asyncio.AbstractServer] = []

    # 处理客户端连接、记录停机请求并在回执后关闭监听
    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        raw = await reader.readline()
        payload = json.loads(raw.decode("utf-8"))
        received.append(payload)
        resp = {
            "jsonrpc": "2.0",
            "id": payload["id"],
            "result": {"status": "shutting_down"},
        }
        writer.write((json.dumps(resp) + "\n").encode("utf-8"))
        await writer.drain()
        writer.close()
        await writer.wait_closed()
        if server_holder:
            server_holder[0].close()

    server = await asyncio.start_server(_handle, "127.0.0.1", 0)
    server_holder.append(server)
    port = server.sockets[0].getsockname()[1]

    try:
        cfg = ShoreKeeperConfig(host="127.0.0.1", port=port)
        stopped = await _graceful_shutdown(cfg, wait_s=2.0)
    finally:
        server.close()
        await server.wait_closed()

    assert stopped is True
    assert len(received) == 1
    assert received[0]["method"] == "core.shutdown"
