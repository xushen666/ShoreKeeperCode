import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from kama_claude.core.bus.envelope import INVALID_PARAMS
from kama_claude.core.transport.socket_client import IpcError, SocketClient
from tests.conftest import daemon_process


# 连接真实 daemon 并在后台分发 IPC 响应
@asynccontextmanager
async def _connected(port: int, *, timeout: float = 10) -> AsyncIterator[SocketClient]:
    client = SocketClient("127.0.0.1", port)
    await client.connect()
    reader = asyncio.create_task(client.run_event_loop())
    try:
        async with asyncio.timeout(timeout):
            yield client
    finally:
        await client.close()
        await reader


# 功能：验证项目登记、按项目查询会话及重启恢复 ID
# 设计：使用两个真实项目目录和两次 daemon 进程，核对旧会话与原项目的边界
@pytest.mark.integration
async def test_workspaces_keep_separate_sessions_after_restart(
    tmp_path: Path, free_port: int,
) -> None:
    first_root = tmp_path / "项目甲"
    second_root = tmp_path / "项目乙"
    first_root.mkdir()
    second_root.mkdir()
    async with daemon_process(tmp_path, free_port), _connected(free_port) as client:
        first = (await client.send_command("workspace.register", {
            "name": "项目甲", "root": str(first_root),
        }))["workspace"]
        second = (await client.send_command("workspace.register", {
            "name": "项目乙", "root": str(second_root),
        }))["workspace"]
        first_id, second_id = first["workspace_id"], second["workspace_id"]
        assert first_id != second_id
        alias = str(first_root / ".." / first_root.name)
        registered = await client.send_command("workspace.register", {
            "name": "同一目录", "root": alias,
        })
        assert registered["workspace"] == first
        first_sessions = set()
        for title in ("第一轮讨论", "第二条聊天"):
            session = await client.send_command("session.create", {
                "title": title, "workspace_id": first_id,
            })
            first_sessions.add(session["session_id"])
        second_session = await client.send_command("session.create", {"workspace_id": second_id})
        old_session = await client.send_command("session.create", {})
        old_id = old_session["session_id"]

    async with daemon_process(tmp_path, free_port), _connected(free_port) as client:
        registered = await client.send_command("workspace.list", {})
        assert {item["workspace_id"] for item in registered["workspaces"]} == {first_id, second_id}
        first_list = await client.send_command("session.list", {"workspace_id": first_id})
        assert {item["session_id"] for item in first_list["sessions"]} == first_sessions
        assert all(item["workspace_id"] == first_id for item in first_list["sessions"])
        second_list = await client.send_command("session.list", {"workspace_id": second_id})
        assert [item["session_id"] for item in second_list["sessions"]] == [second_session["session_id"]]
        legacy_list = await client.send_command("session.list", {"workspace_id": None})
        assert [item["session_id"] for item in legacy_list["sessions"]] == [old_id]
        await client.send_command("session.bind_workspace", {
            "session_id": old_id, "workspace_id": first_id,
        })
        history = await client.send_command("session.get_history", {"session_id": old_id})
        assert history["session"]["workspace_id"] == first_id
        with pytest.raises(IpcError, match="已归属"):
            await client.send_command("session.bind_workspace", {
                "session_id": old_id, "workspace_id": second_id,
            })


# 功能：验证项目 API 拒绝不存在的目录和未知项目 ID
# 设计：通过真实 IPC 检查参数错误，确认非法操作未产生会话或项目
@pytest.mark.integration
async def test_invalid_workspace_inputs_are_rejected(tmp_path: Path, free_port: int) -> None:
    async with daemon_process(tmp_path, free_port), _connected(free_port) as client:
        with pytest.raises(IpcError) as invalid_dir:
            await client.send_command("workspace.register", {
                "name": "无效目录", "root": str(tmp_path / "absent"),
            })
        assert invalid_dir.value.code == INVALID_PARAMS
        with pytest.raises(IpcError) as unknown_id:
            await client.send_command("session.create", {"workspace_id": "workspace-missing"})
        assert unknown_id.value.code == INVALID_PARAMS
        assert (await client.send_command("workspace.list", {}))["workspaces"] == []
        assert (await client.send_command("session.list", {}))["sessions"] == []
