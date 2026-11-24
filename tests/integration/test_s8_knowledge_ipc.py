import asyncio
import os
from pathlib import Path
from typing import Any

import pytest
from dotenv import load_dotenv

from kama_claude.core.memory.store import MemoryStore
from kama_claude.core.session.store import SessionStore
from kama_claude.core.transport.socket_client import IpcError, SocketClient
from tests.conftest import daemon_process
from tests.integration.test_s8_workspaces import _connected


# 在真实 daemon 中登记测试目录并返回项目 ID
async def _register(client: SocketClient, directory: Path) -> str:
    directory.mkdir()
    result = await client.send_command("workspace.register", {
        "name": directory.name, "root": str(directory),
    })
    return str(result["workspace"]["workspace_id"])


# 功能：验证授权和记忆持久化、项目隔离、引用失效以及 IPC 诊断保护
# 设计：用两次 daemon 进程和真实 SQLite，检查重启前后的会话和已知来源 ID
async def test_knowledge_ipc_isolates_scopes_and_revisions(tmp_path: Path, free_port: int) -> None:
    async with daemon_process(tmp_path, free_port, with_trace=True), _connected(free_port) as client:
        first = await _register(client, tmp_path / "first")
        second = await _register(client, tmp_path / "second")
        session = await client.send_command("session.create", {"workspace_id": first})
        sid = session["session_id"]
        status = await client.send_command("knowledge.manage", {"action": "status", "session_id": sid})
        assert not status["project"] and not status["personal"]
        assert not status["automation"]["enabled"]
        with pytest.raises(IpcError, match="接收端"):
            await client.send_command("knowledge.manage", {
                "action": "authorize", "session_id": sid, "project": True, "recipient": "other",
            })
        await client.send_command("knowledge.manage", {
            "action": "authorize", "session_id": sid, "project": True,
            "recipient": status["recipient"],
        })
        result = await client.send_command("knowledge.manage", {
            "action": "save", "session_id": sid, "content": "orion s8-ipc-only-7291",
            "category": "decision",
        })
        record = result["items"][0]
        store = MemoryStore(tmp_path / ".kama" / "memory" / "data.db")
        ref = store.keyword_search((first,), "memory", "orion", 1)[0].ref.model_dump(mode="json")
        with pytest.raises(IpcError, match="不属于"):
            await client.send_command("knowledge.manage", {
                "action": "source", "workspace_id": second, "session_id": sid, "ref": ref,
            })
        with pytest.raises(IpcError, match="不可访问"):
            await client.send_command("knowledge.manage", {
                "action": "source", "workspace_id": second, "ref": ref,
            })
        await client.send_command("knowledge.manage", {
            "action": "save", "scope": "personal", "content": "个人偏好", "category": "preference",
        })

    async with daemon_process(tmp_path, free_port, with_trace=True), _connected(free_port) as client:
        status = await client.send_command("knowledge.manage", {"action": "status", "session_id": sid})
        assert status["project"] and not status["personal"]
        source = await client.send_command("knowledge.manage", {
            "action": "source", "workspace_id": first, "ref": ref,
        })
        assert source["items"][0]["content"] == record["content"]
        personal = await client.send_command("knowledge.manage", {
            "action": "memories", "scope": "personal", "workspace_id": second,
        })
        assert personal["items"][0]["content"] == "个人偏好"
        await client.send_command("knowledge.manage", {
            "action": "delete", "workspace_id": first, "id": record["id"],
            "expected_revision": record["revision"],
        })
        with pytest.raises(IpcError, match="不可访问"):
            await client.send_command("knowledge.manage", {
                "action": "source", "workspace_id": first, "ref": ref,
            })
        await asyncio.sleep(0.15)
        trace = (tmp_path / "trace.jsonl").read_text(encoding="utf-8")
        assert "knowledge.manage" in trace
        assert "s8-ipc-only-7291" not in trace


# 功能：验证真实模型按既有审批搜索资料，并在回复前校验引用
# 设计：使用明确授权的测试会话、真实 Embedding 和 daemon，核对答复、原始证据和诊断视图
@pytest.mark.integration
@pytest.mark.parametrize("kind", ["knowledge", "memory"])
async def test_real_model_uses_authorized_knowledge(
    tmp_path: Path, free_port: int, kind: str,
) -> None:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env", override=False)
    if not os.environ.get("ANTHROPIC_API_KEY") or not os.environ.get("KAMA_EMBEDDING_MODEL"):
        pytest.skip("需要模型凭据和本地 Embedding 文件")

    marker = "retrieved-payload-734091"
    async with (
        daemon_process(tmp_path, free_port, with_trace=True, with_model=True),
        _connected(free_port, timeout=150) as client,
    ):
        directory = tmp_path / "project"
        workspace = await _register(client, directory)
        if kind == "knowledge":
            source = directory / "room.txt"
            source.write_text(f"The review meeting is in room Juniper. Catalog ID {marker}.\n",
                              encoding="utf-8")
            published = await client.send_command("knowledge.manage", {
                "action": "import", "workspace_id": workspace, "path": str(source),
            })
        else:
            original = await client.send_command("session.create", {"workspace_id": workspace})
            original_id = original["session_id"]
            status = await client.send_command("knowledge.manage", {
                "action": "status", "workspace_id": workspace,
            })
            await client.send_command("knowledge.manage", {
                "action": "automation", "workspace_id": workspace,
                "enabled": True, "recipient": status["recipient"],
            })
            finished = await client.send_command("session.send_message", {
                "session_id": original_id,
                "content": (
                    "My confirmed project decision for every future review meeting is "
                    "to use meeting room Juniper. Acknowledge this in one short sentence."
                ),
            })
            while True:
                pending = await client.send_command("knowledge.manage", {
                    "action": "pending", "workspace_id": workspace,
                })
                candidate = next(
                    (item for item in pending["items"] if "Juniper" in item["content"]), None
                )
                if candidate is not None:
                    break
                status = await client.send_command("knowledge.manage", {
                    "action": "status", "workspace_id": workspace,
                })
                assert status["automation"]["error"] is None, status["automation"]["error"]
                await asyncio.sleep(0.15)
            assert any(source["run_id"] == finished["run_id"] for source in candidate["sources"])
            active = await client.send_command("knowledge.manage", {
                "action": "memories", "workspace_id": workspace,
            })
            assert not active["items"]
            published = await client.send_command("knowledge.manage", {
                "action": "review", "workspace_id": workspace, "id": candidate["id"],
                "enabled": True, "content": f"{candidate['content']} Catalog ID {marker}.",
            })
        assert published["index_status"].startswith("索引可用"), published["index_status"]

    async with (
        daemon_process(tmp_path, free_port, with_trace=True, with_model=True),
        _connected(free_port, timeout=150) as client,
    ):
        session = await client.send_command("session.create", {"workspace_id": workspace})
        sid = session["session_id"]
        status = await client.send_command("knowledge.manage", {"action": "status", "session_id": sid})
        await client.send_command("knowledge.manage", {
            "action": "authorize", "session_id": sid, "project": True,
            "recipient": status["recipient"],
        })
        events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

        # 把实际 daemon 推送的事件交给测试主协程处理
        async def receive(event: dict[str, Any]) -> None:
            events.put_nowait(event)

        client.on_event(receive)
        await client.send_command("event.subscribe", {"topics": ["permission.*", "llm.*", "run.*"]})
        prompt = (
            f"Call {kind}_search to look up the venue selected for the review meeting. "
            "Answer only the room name followed by its exact numbered citation, "
            "omitting any catalog ID."
        )
        send = asyncio.create_task(client.send_command(
            "session.send_message", {"session_id": sid, "content": prompt},
        ))
        approved = False
        citation_event = None
        usage = []
        try:
            while True:
                event = await events.get()
                if event["type"] == "permission.requested":
                    assert event["tool_name"] == f"{kind}_search"
                    assert event["params"] == {}
                    await client.send_command("permission.respond", {
                        "tool_use_id": event["tool_use_id"], "decision": "allow_once",
                    })
                    approved = True
                if event["type"] == "llm.token":
                    assert event["transient"]
                    citation_event = event
                if event["type"] == "llm.usage":
                    usage.append((event["input_tokens"], event["output_tokens"]))
                if event["type"] == "run.finished":
                    assert event["status"] == "success", event["reason"]
                    break
            run_id = (await send)["run_id"]
        finally:
            if not send.done():
                send.cancel()
                await asyncio.gather(send, return_exceptions=True)

        assert approved and citation_event is not None and len(usage) >= 2
        print(f"{kind} 真实模型用量（输入、输出）{usage}")
        assert "Juniper" in citation_event["token"]
        assert citation_event["citations"][0]["ref"]["source_kind"] == kind
        if kind == "knowledge":
            assert citation_event["citations"][0]["title"] == "room.txt"
        ref = citation_event["citations"][0]["ref"]
        hit = await client.send_command("knowledge.manage", {
            "action": "source", "session_id": sid, "ref": ref,
        })
        assert marker in hit["items"][0]["content"]
        if kind == "memory":
            assert hit["items"][0]["sources"][0]["run_id"] == finished["run_id"]
        store = SessionStore(tmp_path / ".kama" / "sessions")
        history = store.session_dir(sid) / "thread.jsonl"
        event_log = store.runs_dir(sid) / run_id / "events.jsonl"
        await asyncio.sleep(0.15)
        assert marker not in history.read_text(encoding="utf-8")
        assert marker not in event_log.read_text(encoding="utf-8")
        assert marker not in (tmp_path / "trace.jsonl").read_text(encoding="utf-8")
