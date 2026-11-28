from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from pydantic import BaseModel

from shorekeeper.core.bus.envelope import HandlerError
from shorekeeper.core.bus.events import SessionMessageReceivedEvent
from shorekeeper.core.config import ShoreKeeperConfig
from shorekeeper.core.events.bus import EventBus
from shorekeeper.core.runner import AgentRunner, RunOutcome
from shorekeeper.core.session.manager import (
    SESSION_BUSY,
    SESSION_CLOSED,
    SESSION_NOT_FOUND,
    SESSION_READ_FAILED,
    SessionManager,
)
from shorekeeper.core.session.model import Session
from shorekeeper.core.session.store import SessionStore


class _Runner:
    # 模拟 AgentRunner，将 run 新消息写入 thread 后返回成功
    async def run_and_capture(
        self,
        goal: str,
        *,
        run_id: str | None = None,
        session: Session | None = None,
        store: SessionStore | None = None,
        system_prompt_override: str | None = None,
        tool_whitelist: list[str] | None = None,
    ) -> RunOutcome:
        assert run_id is not None
        assert session is not None
        assert store is not None
        store.append_messages(
            session.id,
            [{"role": "assistant", "content": [{"type": "text", "text": f"done {goal}"}]}],
            run_id,
        )
        return RunOutcome(status="success", result="done", reason=None)


# 功能：验证 create 会创建 active session、写入 meta 并发布 session.created 事件
# 设计：用真实 SessionStore + EventBus 收集事件，覆盖 manager 与 store/bus 的协作边界
async def test_create_session_writes_meta_and_event(tmp_path: Path) -> None:
    events: list[object] = []
    bus = EventBus()

    async def collect(event: object) -> None:
        events.append(event)

    bus.subscribe(collect)
    store = SessionStore(tmp_path)
    manager = SessionManager(store, lambda: _Runner(), bus)  # type: ignore[arg-type]

    session = await manager.create("chat", "title")

    assert session.status == "active"
    assert store.read_meta(session.id).title == "title"
    assert [e.type for e in events] == ["session.created"]  # type: ignore[attr-defined]


# 功能：验证 chat session 处理一条消息后进入 waiting_for_input，并保留 user/assistant thread
# 设计：mock runner 主动追加 assistant 消息，确认 send_message 负责 user 消息、状态流转和 run_id 记录
async def test_send_message_chat_enters_waiting_and_writes_thread(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    manager = SessionManager(store, lambda: _Runner(), EventBus())  # type: ignore[arg-type]
    session = await manager.create("chat")

    run_id = await manager.send_message(session.id, "hello")

    loaded = store.read_meta(session.id)
    assert loaded.status == "waiting_for_input"
    assert loaded.run_ids == [run_id]
    messages = store.read_messages(session.id)
    assert messages[0] == {"role": "user", "content": "hello"}
    assert messages[1]["role"] == "assistant"


# 功能：验证 one_shot session 在单次消息完成后自动 closed
# 设计：复用 mock runner 的成功路径，聚焦 mode 对最终状态的影响，保证 sk run 的统一路径正确
async def test_one_shot_auto_closes(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    manager = SessionManager(store, lambda: _Runner(), EventBus())  # type: ignore[arg-type]
    session = await manager.create("one_shot")

    await manager.send_message(session.id, "hello")

    assert store.read_meta(session.id).status == "closed"


# 功能：验证不存在的 session_id 返回 session_not_found 错误码
# 设计：直接调用 get_history 的查找路径，断言 HandlerError code，覆盖 IPC handler 可结构化返回错误
async def test_missing_session_raises_handler_error(tmp_path: Path) -> None:
    manager = SessionManager(SessionStore(tmp_path), lambda: _Runner(), EventBus())  # type: ignore[arg-type]
    with pytest.raises(HandlerError) as exc:
        await manager.get_history("missing")
    assert exc.value.code == SESSION_NOT_FOUND


# 功能：验证 closed session 不能继续 send_message
# 设计：先显式 close，再发送消息，断言 session_closed 错误码，覆盖状态机拒绝路径
async def test_closed_session_rejects_message(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    manager = SessionManager(store, lambda: _Runner(), EventBus())  # type: ignore[arg-type]
    session = await manager.create("chat")
    await manager.close(session.id)

    with pytest.raises(HandlerError) as exc:
        await manager.send_message(session.id, "again")
    assert exc.value.code == SESSION_CLOSED


# 功能：验证消息运行占用会话时，发送、关闭和重新打开都返回 SESSION_BUSY
# 设计：在真实 EventBus 的消息订阅协程暂停运行，核对运行标识已持久化，取消任务后检查状态释放
async def test_running_session_reports_busy_and_releases_lock(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    bus = EventBus()
    manager = SessionManager(store, lambda: AgentRunner(ShoreKeeperConfig(), bus=bus), bus)
    session = await manager.create("chat")
    received: asyncio.Future[SessionMessageReceivedEvent] = asyncio.get_running_loop().create_future()
    release = asyncio.Event()

    # 在消息事件对订阅者可见后暂停运行
    async def hold_run(event: BaseModel) -> None:
        if isinstance(event, SessionMessageReceivedEvent):
            received.set_result(event)
            await release.wait()

    bus.subscribe(hold_run)
    first = asyncio.create_task(manager.send_message(session.id, "消息"))
    try:
        event = await asyncio.wait_for(received, timeout=2)
        assert event.run_id is not None
        assert store.read_meta(session.id).run_ids == [event.run_id]
        assert manager.describe(session.id).busy is True
        with pytest.raises(HandlerError) as send_error:
            await manager.send_message(session.id, "另一条消息")
        with pytest.raises(HandlerError) as close_error:
            await manager.close(session.id)
        with pytest.raises(HandlerError) as reopen_error:
            await manager.reopen(session.id)
        assert [send_error.value.code, close_error.value.code, reopen_error.value.code] == [
            SESSION_BUSY, SESSION_BUSY, SESSION_BUSY,
        ]
    finally:
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
    assert manager.describe(session.id).busy is False
    assert await manager.get_history(session.id) == [{"role": "user", "content": "消息"}]


# 功能：验证已有运行的会话缺失历史文件时报告读取错误并保留关闭状态
# 设计：从真实磁盘读取保存的元数据，检查读取与重新打开都不会创建空历史或修改元数据
async def test_saved_run_without_history_remains_closed(tmp_path: Path) -> None:
    sid = "sess-lost-thread"
    store = SessionStore(tmp_path)
    ts = "2026-11-23T00:00:00+00:00"
    store.write_meta(Session(sid, "chat", "closed", "检查", ts, ts, ["run-saved"]))
    manager = SessionManager(store, lambda: AgentRunner(ShoreKeeperConfig()), EventBus())

    with pytest.raises(HandlerError) as history_error:
        await manager.get_history(sid)
    with pytest.raises(HandlerError) as reopen_error:
        await manager.reopen(sid)
    assert history_error.value.code == reopen_error.value.code == SESSION_READ_FAILED
    assert store.read_meta(sid).status == "closed"
    assert not (store.session_dir(sid) / "thread.jsonl").exists()
