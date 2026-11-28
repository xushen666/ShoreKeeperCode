from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

from shorekeeper.core.session.store import SessionStore
from tests.conftest import daemon_process


# 发送一条 JSON-RPC 请求并返回响应对象
async def _send_recv(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    method: str,
    params: dict,
    req_id: str = "1",
) -> dict:
    req = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
    writer.write((json.dumps(req) + "\n").encode())
    await writer.drain()
    line = await asyncio.wait_for(reader.readline(), timeout=5.0)
    return json.loads(line)


# 功能：验证 daemon 暴露 session.create、session.get_history、session.close 三个 S4 IPC 命令
# 设计：不触发 session.send_message，避免真实 LLM 依赖；只验证 CoreApp handler 注册、协议序列化和 session 状态持久化
async def test_session_create_history_close_over_ipc(
    running_daemon: subprocess.Popen[bytes],
    free_port: int,
) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", free_port)

    created = await _send_recv(
        reader,
        writer,
        "session.create",
        {"mode": "chat", "title": "ipc test"},
        req_id="create",
    )
    assert "result" in created, created
    session_id = created["result"]["session_id"]
    assert created["result"]["status"] == "active"

    history = await _send_recv(
        reader,
        writer,
        "session.get_history",
        {"session_id": session_id},
        req_id="history",
    )
    assert history["result"]["messages"] == []

    closed = await _send_recv(
        reader,
        writer,
        "session.close",
        {"session_id": session_id},
        req_id="close",
    )
    assert closed["result"]["status"] == "closed"

    writer.close()
    await writer.wait_closed()


# 功能：验证后续 daemon 读取原会话列表、历史和关闭状态，并能明确重新打开聊天
# 设计：真实进程写入会话元数据，使用 SessionStore 写入既有格式的消息，重启后检查 IPC 与磁盘数据
async def test_session_recovery_over_ipc(tmp_path: Path, free_port: int) -> None:
    async with daemon_process(tmp_path, free_port) as first:
        reader, writer = await asyncio.open_connection("127.0.0.1", free_port)
        try:
            chat = (await _send_recv(reader, writer, "session.create", {"title": "日报"}))["result"]
            sid = chat["session_id"]
            await _send_recv(reader, writer, "session.close", {"session_id": sid})
            one_shot = (await _send_recv(
                reader, writer, "session.create", {"mode": "one_shot", "title": "检查"},
            ))["result"]["session_id"]
            await _send_recv(reader, writer, "session.close", {"session_id": one_shot})
        finally:
            writer.close()
            await writer.wait_closed()

    store = SessionStore(tmp_path / ".shorekeeper" / "sessions")
    store.append_message(sid, "user", "草稿完成了吗？")
    store.append_message(sid, "assistant", [{"type": "text", "text": "已经完成。"}])
    store.append_message(one_shot, "user", "检查草稿")
    thread = store.session_dir(sid) / "thread.jsonl"
    saved = thread.read_bytes()

    async with daemon_process(tmp_path, free_port) as second:
        assert first.pid != second.pid
        reader, writer = await asyncio.open_connection("127.0.0.1", free_port)
        try:
            listed = (await _send_recv(reader, writer, "session.list", {}))["result"]["sessions"]
            assert [(item["session_id"], item["title"], item["status"]) for item in listed] == [
                (one_shot, "检查", "closed"), (sid, "日报", "closed"),
            ]
            assert listed[0]["updated_at"] >= listed[1]["updated_at"]

            params = {"session_id": sid}
            history = (await _send_recv(reader, writer, "session.get_history", params))["result"]
            assert history["session"] == listed[1]
            assert history["messages"] == [
                {"role": "user", "content": "草稿完成了吗？"},
                {"role": "assistant", "content": [{"type": "text", "text": "已经完成。"}]},
            ]
            refused = await _send_recv(reader, writer, "session.send_message", params | {"content": "新消息"})
            assert refused["error"]["code"] == -32011

            reopened = await _send_recv(reader, writer, "session.reopen", params)
            assert reopened["result"] == {"session_id": sid, "status": "waiting_for_input"}
            assert store.read_meta(sid).status == "waiting_for_input"
            assert thread.read_bytes() == saved

            params = {"session_id": one_shot}
            history = (await _send_recv(reader, writer, "session.get_history", params))["result"]
            assert history["messages"] == [{"role": "user", "content": "检查草稿"}]
            refused = await _send_recv(reader, writer, "session.reopen", params)
            assert refused["error"]["code"] == -32014
            missing = await _send_recv(reader, writer, "session.reopen", {"session_id": "missing"})
            assert missing["error"]["code"] == -32010
        finally:
            writer.close()
            await writer.wait_closed()


# 功能：验证损坏的历史通过 IPC 返回明确错误，发送消息也会保留原记录
# 设计：写入实际损坏的 JSONL，依次读取与发送消息，确认没有重写历史或登记运行
async def test_damaged_session_history_reports_error(tmp_path: Path, free_port: int) -> None:
    async with daemon_process(tmp_path, free_port):
        reader, writer = await asyncio.open_connection("127.0.0.1", free_port)
        try:
            created = await _send_recv(reader, writer, "session.create", {"mode": "chat"})
            sid = created["result"]["session_id"]
            store = SessionStore(tmp_path / ".shorekeeper" / "sessions")
            thread = store.session_dir(sid) / "thread.jsonl"
            damaged = b'{"role":"user","content":"valid"}\n{"role":\n'
            thread.write_bytes(damaged)

            params = {"session_id": sid}
            for method in ("session.get_history", "session.send_message"):
                response = await _send_recv(reader, writer, method, params | {"content": "新消息"})
                assert response["error"]["code"] == -32013
                assert "thread.jsonl" in response["error"]["message"]
            assert thread.read_bytes() == damaged
            assert store.read_meta(sid).run_ids == []
        finally:
            writer.close()
            await writer.wait_closed()


# 功能：验证聊天和一次性运行都能在调用模型前报告 Skill 工具名单错误
# 设计：在真实 daemon 的项目中放置无效 Skill，核对两个 IPC 入口返回参数错误且没有启动运行
async def test_invalid_skill_does_not_start_run(tmp_path: Path, free_port: int) -> None:
    skill_dir = tmp_path / ".shorekeeper" / "skills"
    skill_dir.mkdir(parents=True)
    (skill_dir / "invalid-tools.md").write_text(
        "---\nname: invalid-tools\nallowed_tools: read_file\n---\n$ARGUMENTS\n",
        encoding="utf-8",
    )
    async with daemon_process(tmp_path, free_port):
        reader, writer = await asyncio.open_connection("127.0.0.1", free_port)
        try:
            created = await _send_recv(reader, writer, "session.create", {})
            sid = created["result"]["session_id"]
            goal = "/invalid-tools 读取文件"
            chat = await _send_recv(
                reader, writer, "session.send_message", {"session_id": sid, "content": goal},
            )
            one_shot = await _send_recv(reader, writer, "agent.run", {"goal": goal})
            for response in (chat, one_shot):
                assert response["error"]["code"] == -32602
                assert "allowed_tools" in response["error"]["message"]

            store = SessionStore(tmp_path / ".shorekeeper" / "sessions")
            assert store.session_ids() == [sid]
            assert store.read_history(sid) == []
            assert store.read_meta(sid).run_ids == []
            assert not store.runs_dir(sid).exists()
        finally:
            writer.close()
            await writer.wait_closed()
