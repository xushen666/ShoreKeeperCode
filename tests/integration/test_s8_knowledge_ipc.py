import asyncio
import os
from pathlib import Path
from typing import Any

import pytest
from dotenv import load_dotenv

from shorekeeper.core.bus.events import RunFinishedEvent, RunStartedEvent
from shorekeeper.core.events.writer import EventWriter
from shorekeeper.core.memory.base import MemoryRepresentation, NoteRef
from shorekeeper.core.retrieval.base import EvidenceRef, content_hash
from shorekeeper.core.session.model import Session
from shorekeeper.core.session.store import SessionStore
from shorekeeper.core.storage.sqlite_store import SQLiteStore
from shorekeeper.core.transport.socket_client import IpcError, SocketClient
from tests.conftest import daemon_process
from tests.integration.test_s8_workspaces import _connected


# 在真实 daemon 中登记测试目录并返回项目 ID
async def _register(client: SocketClient, directory: Path) -> str:
    directory.mkdir()
    result = await client.send_command("workspace.register", {
        "name": directory.name, "root": str(directory),
    })
    return str(result["workspace"]["workspace_id"])


# 功能：项目会话可独立保存两种读取授权，新版能力须由守护进程声明。
# 设计：真实 IPC 分别提交四种组合，再关闭个人读取并检查服务端保存的状态。
async def test_project_session_can_choose_both_memory_read_scopes(
    tmp_path: Path, free_port: int,
) -> None:
    async with daemon_process(tmp_path, free_port), _connected(free_port) as client:
        workspace_id = await _register(client, tmp_path / "project")
        session = await client.send_command("session.create", {"workspace_id": workspace_id})
        session_id = session["session_id"]
        status = await client.send_command("knowledge.manage", {
            "action": "status", "session_id": session_id,
        })
        assert status["memory_revision"] == 2
        for project, personal in [(True, True), (False, True), (False, False), (True, False)]:
            await client.send_command("knowledge.manage", {
                "action": "authorize", "session_id": session_id,
                "project": project, "personal": personal, "recipient": status["recipient"],
            })
            saved = await client.send_command("knowledge.manage", {
                "action": "status", "session_id": session_id,
            })
            assert (saved["project"], saved["personal"]) == (project, personal)


# 功能：未绑定会话可读自己的笔记并创建个人待审记忆。
# 设计：将笔记保存到实际 Session 目录，经真实 IPC 读取、选择原文并核对建议来源。
async def test_personal_session_notes_can_be_proposed_for_review(
    tmp_path: Path, free_port: int,
) -> None:
    async with daemon_process(tmp_path, free_port), _connected(free_port) as client:
        session = await client.send_command("session.create", {})
        session_id = session["session_id"]
        text = "我长期偏好使用简体中文回复"
        (tmp_path / ".shorekeeper" / "sessions" / session_id / "notes.md").write_text(
            text, encoding="utf-8",
        )
        response = await client.send_command("session.get_notes", {"session_id": session_id})
        assert response["items"] == [{"content": text}]
        await client.send_command("knowledge.manage", {
            "action": "propose_note", "scope": "personal", "session_id": session_id,
            "memory_revision": 2, "query": text, "content": text, "category": "preference",
        })
        pending = await client.send_command("knowledge.manage", {
            "action": "pending", "scope": "personal", "memory_revision": 2,
        })
        assert pending["items"][0]["sources"][0]["session_id"] == session_id


# 功能：历史主题可追溯，改动原始记忆后旧引用失效。
# 设计：在 SQLite 放入一条历史主题，核对真实 IPC 的归档读取与禁止新建行为。
async def test_knowledge_ipc_resolves_archived_topic_sources(
    tmp_path: Path, free_port: int,
) -> None:
    async with daemon_process(tmp_path, free_port), _connected(free_port) as client:
        project = await _register(client, tmp_path / "project")
        saved = await client.send_command("knowledge.manage", {
            "action": "save", "workspace_id": project, "content": "SQLite 保存项目状态",
        })
        note = saved["items"][0]
        source = NoteRef(
            memory_id=note["id"], revision=note["revision"],
            content_hash=content_hash(note["content"]),
        )
        topic = MemoryRepresentation(
            representation_id="legacy-topic", scope=project, title="项目存储",
            content="SQLite 负责持久化项目状态", source_notes=[source], revision=1,
            updated_at=note["updated_at"],
        )
        db = SQLiteStore(tmp_path / ".shorekeeper" / "memory" / "data.db")
        with db.write() as conn:
            conn.execute(
                "INSERT INTO memory_representations VALUES (?, ?, 'active', ?)",
                (topic.representation_id, project, topic.model_dump_json()),
            )
            conn.execute(
                "INSERT INTO memory_representation_sources VALUES (?, ?, ?, ?)",
                (topic.representation_id, source.memory_id, source.revision, source.content_hash),
            )
        with pytest.raises(IpcError, match="主题发布已停用"):
            await client.send_command("knowledge.manage", {
                "action": "propose_theme", "workspace_id": project, "query": topic.title,
                "content": topic.content, "items": [{"id": note["id"]}],
            })
        archived = await client.send_command("knowledge.manage", {
            "action": "memories", "workspace_id": project,
            "memory_revision": 2, "record_status": "disabled",
        })
        assert [row["id"] for row in archived["items"]] == [topic.representation_id]
        ref = EvidenceRef(
            source_kind="representation", source_id=topic.representation_id, revision=1,
            locator="派生主题摘要", content_hash=content_hash(topic.content),
        ).model_dump(mode="json")
        result = await client.send_command("knowledge.manage", {
            "action": "source", "workspace_id": project, "ref": ref,
        })
        assert result["items"][0]["source_notes"][0]["memory_id"] == note["id"]

        await client.send_command("knowledge.manage", {
            "action": "save", "workspace_id": project, "content": "SQLite 保存本地测试状态",
            "id": note["id"], "expected_revision": note["revision"],
        })
        with pytest.raises(IpcError, match="不可访问"):
            await client.send_command("knowledge.manage", {
                "action": "source", "workspace_id": project, "ref": ref,
            })
        listed = await client.send_command("knowledge.manage", {
            "action": "representations", "workspace_id": project,
        })
        assert [(row["id"], row["status"]) for row in listed["items"]] == [
            (topic.representation_id, "stale"),
        ]


# 将一轮已完成的测试对话保存到实际会话存储和事件记录。
async def _write_history_turn(
    sessions: SessionStore, session: Session, run_id: str, question: str,
) -> None:
    session.run_ids.append(run_id)
    sessions.write_meta(session)
    sessions.append_message(session.id, "user", question, run_id)
    path = sessions.runs_dir(session.id) / run_id / "events.jsonl"
    async with EventWriter(path) as events:
        await events.handle(RunStartedEvent(run_id=run_id, goal=question, ts=session.updated_at))
        await events.handle(RunFinishedEvent(run_id=run_id, status="success", steps=1, ts=session.updated_at))
    sessions.append_messages(session.id, [{"role": "assistant", "content": "SQLite 历史答复"}], run_id)


# 功能：项目历史 IPC 需要授权，跨会话只读取绑定项目后提交的用户消息。
# 设计：通过真实 daemon 绑定已有历史的会话，比较绑定前后及授权前后的保存结果。
async def test_knowledge_ipc_reads_explicit_historical_session(tmp_path: Path, free_port: int) -> None:
    async with daemon_process(tmp_path, free_port), _connected(free_port) as client:
        project = await _register(client, tmp_path / "project")
        sessions = SessionStore(tmp_path / ".shorekeeper" / "sessions")
        timestamp = "2026-11-25T00:00:00+00:00"
        session = Session("sess-history-fixture", "chat", "active", "", timestamp, timestamp)
        await _write_history_turn(sessions, session, "before-binding", "SQLite 归属前问题")
        await client.send_command("session.bind_workspace", {
            "session_id": session.id, "workspace_id": project,
        })
        bound = sessions.read_meta(session.id)
        assert bound.project_history_start == 1
        await _write_history_turn(sessions, bound, "after-binding", "SQLite 归属后问题")
        second = await client.send_command("session.create", {"workspace_id": project})
        sid = second["session_id"]
        assert sessions.read_meta(sid).project_history_start == 0
        request = {"action": "history", "session_id": sid, "query": "SQLite",
                   "history_session_ids": [session.id], "limit": 5}
        result = await client.send_command("knowledge.manage", request)
        source, = result["items"]
        assert (source["session_id"], source["run_id"], source["content"]) == (
            session.id, "after-binding", "SQLite 归属后问题",
        )
        status = await client.send_command("knowledge.manage", {"action": "status", "session_id": sid})
        assert status["project"] and status["personal"]
        await client.send_command("knowledge.manage", {
            "action": "authorize", "session_id": sid, "project": False,
            "personal": False, "important": False, "recipient": status["recipient"],
        })
        with pytest.raises(IpcError, match="授权"):
            await client.send_command("knowledge.manage", request)
        await client.send_command("knowledge.manage", {
            "action": "authorize", "session_id": sid, "project": True,
            "personal": True, "recipient": status["recipient"],
        })
        restored = await client.send_command("knowledge.manage", request)
        assert len(restored["items"]) == 1


# 功能：验证授权和记忆持久化、项目隔离、引用失效以及 IPC 诊断保护
# 设计：用两次 daemon 进程和真实 SQLite，检查重启前后的会话和已知来源 ID
async def test_knowledge_ipc_isolates_scopes_and_revisions(tmp_path: Path, free_port: int) -> None:
    async with daemon_process(tmp_path, free_port, with_trace=True), _connected(free_port) as client:
        first = await _register(client, tmp_path / "first")
        second = await _register(client, tmp_path / "second")
        session = await client.send_command("session.create", {"workspace_id": first})
        sid = session["session_id"]
        status = await client.send_command("knowledge.manage", {"action": "status", "session_id": sid})
        assert status["project"] and status["personal"]
        assert not status["automation"]["enabled"]
        with pytest.raises(IpcError, match="接收端"):
            await client.send_command("knowledge.manage", {
                "action": "authorize", "session_id": sid, "project": True, "recipient": "other",
            })
        await client.send_command("knowledge.manage", {
            "action": "authorize", "session_id": sid, "project": True,
            "personal": False, "recipient": status["recipient"],
        })
        result = await client.send_command("knowledge.manage", {
            "action": "save", "session_id": sid, "content": "orion s8-ipc-only-7291",
            "category": "decision",
        })
        record = result["items"][0]
        store = SQLiteStore(tmp_path / ".shorekeeper" / "memory" / "data.db")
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
    if not os.environ.get("ANTHROPIC_API_KEY") or not os.environ.get("SK_EMBEDDING_MODEL"):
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
        store = SessionStore(tmp_path / ".shorekeeper" / "sessions")
        history = store.session_dir(sid) / "thread.jsonl"
        event_log = store.runs_dir(sid) / run_id / "events.jsonl"
        await asyncio.sleep(0.15)
        assert marker not in history.read_text(encoding="utf-8")
        assert marker not in event_log.read_text(encoding="utf-8")
        assert marker not in (tmp_path / "trace.jsonl").read_text(encoding="utf-8")
