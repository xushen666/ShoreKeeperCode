from __future__ import annotations

import asyncio
import fnmatch
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel

from shorekeeper.core.bus.envelope import EventPushEnvelope
from shorekeeper.core.trace.record import TraceRecord
from shorekeeper.core.trace.writer import TraceWriter

logger = logging.getLogger(__name__)
_DRAIN_TIMEOUT_S = 2.0


def _now() -> str:
    return datetime.now(UTC).isoformat()


@dataclass
class _Subscription:
    sub_id: str
    writer: asyncio.StreamWriter
    topics: list[str]
    scope: str


class IpcEventBroadcaster:
    def __init__(self, trace: TraceWriter | None = None) -> None:
        self._subscriptions: list[_Subscription] = []
        self._trace = trace
        self._run_parents: dict[str, str] = {}
        self._run_sessions: dict[str, str] = {}

    # 注册一个客户端订阅，返回 subscription_id
    def subscribe(
        self,
        writer: asyncio.StreamWriter,
        topics: list[str],
        scope: str = "global",
    ) -> str:
        sub_id = f"sub-{uuid.uuid4().hex[:8]}"
        sub = _Subscription(sub_id=sub_id, writer=writer, topics=topics, scope=scope)
        self._subscriptions.append(sub)
        return sub_id

    # 移除指定 writer 的所有订阅
    def unsubscribe(self, writer: asyncio.StreamWriter) -> None:
        self._subscriptions = [s for s in self._subscriptions if s.writer is not writer]

    # 更新父子 run 与 session 归属映射，确保 run:<id> 与 session:<id> 作用域准确路由
    def _track_lineage(self, event_dict: dict[str, Any]) -> None:
        event_type = event_dict.get("type", "")
        run_id = event_dict.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            return
        if event_type == "subagent.started":
            parent_id = event_dict.get("parent_run_id")
            if isinstance(parent_id, str) and parent_id:
                self._run_parents[run_id] = parent_id
                if parent_id in self._run_sessions:
                    self._run_sessions[run_id] = self._run_sessions[parent_id]
        elif event_type == "session.message_received":
            sid = event_dict.get("session_id")
            if isinstance(sid, str) and sid:
                self._run_sessions[run_id] = sid
        else:
            sid = event_dict.get("session_id")
            if isinstance(sid, str) and sid and run_id not in self._run_sessions:
                self._run_sessions[run_id] = sid
        if len(self._run_parents) > 2048:
            oldest = next(iter(self._run_parents))
            self._run_parents.pop(oldest, None)
        if len(self._run_sessions) > 2048:
            oldest = next(iter(self._run_sessions))
            self._run_sessions.pop(oldest, None)

    # 判断 run_id 是否属于 target_run_id 或为其派生子 Agent
    def _belongs_to_run(self, run_id: str | None, target_run_id: str) -> bool:
        cur = run_id
        for _ in range(8):
            if not cur:
                return False
            if cur == target_run_id:
                return True
            cur = self._run_parents.get(cur)
        return False

    # 将事件推送到所有匹配的订阅客户端，加写锁并带超时保护防止慢客户端阻塞全局
    async def handle(self, event: BaseModel) -> None:
        from shorekeeper.core.transport.socket_server import writer_lock

        event_dict = event.model_dump()
        self._track_lineage(event_dict)
        event_type: str = event_dict.get("type", "")
        run_id: str | None = event_dict.get("run_id")
        payload_bytes = EventPushEnvelope(event=event_dict).model_dump_json().encode() + b"\n"

        dead: list[asyncio.StreamWriter] = []

        for sub in list(self._subscriptions):
            if not self._matches_topic(event_type, sub.topics):
                continue
            if not self._matches_scope_event(event_dict, sub.scope):
                continue
            try:
                async with writer_lock(sub.writer):
                    sub.writer.write(payload_bytes)
                    await asyncio.wait_for(sub.writer.drain(), timeout=_DRAIN_TIMEOUT_S)
                if self._trace is not None:
                    client_id = str(sub.writer.get_extra_info("peername", "<unknown>"))
                    self._trace.emit(
                        TraceRecord(
                            ts=_now(),
                            direction="CORE→CLIENT",
                            layer="ipc",
                            kind="push",
                            run_id=run_id,
                            client_id=client_id,
                            data={"sub_id": sub.sub_id, "event_type": event_type},
                        )
                    )
            except (ConnectionResetError, BrokenPipeError, OSError, TimeoutError):
                logger.debug("dead or slow connection for sub %s, dropping", sub.sub_id)
                dead.append(sub.writer)

        for writer in dead:
            self.unsubscribe(writer)

    # 检查事件类型是否匹配订阅的 topic 列表（支持 fnmatch glob 模式）
    @staticmethod
    def _matches_topic(event_type: str, topics: list[str]) -> bool:
        return any(fnmatch.fnmatch(event_type, pattern) for pattern in topics)

    # 检查事件是否匹配订阅的作用域（global / run:<id> 含子代理 / session:<id>）
    def _matches_scope_event(self, event_dict: dict[str, Any], scope: str) -> bool:
        if scope == "global":
            return True
        run_id = event_dict.get("run_id")
        run_id_str = run_id if isinstance(run_id, str) else None
        if scope.startswith("run:"):
            return self._belongs_to_run(run_id_str, scope[4:])
        if scope.startswith("session:"):
            target_sid = scope[8:]
            ev_sid = event_dict.get("session_id")
            if isinstance(ev_sid, str) and ev_sid == target_sid:
                return True
            cur = run_id_str
            for _ in range(8):
                if not cur:
                    break
                if self._run_sessions.get(cur) == target_sid:
                    return True
                cur = self._run_parents.get(cur)
            return False
        return False

    # 兼容静态作用域匹配调用（global / run:<id>）
    @staticmethod
    def _matches_scope(run_id: str | None, scope: str) -> bool:
        if scope == "global":
            return True
        if scope.startswith("run:"):
            return run_id == scope[4:]
        return False
