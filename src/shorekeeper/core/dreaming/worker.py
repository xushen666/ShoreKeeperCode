from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING

from pydantic import BaseModel

from shorekeeper.core.dreaming.pipeline import (
    BATCH_BYTES,
    DreamingPipeline,
    JobMode,
    encode_payload,
    source_payload,
)
from shorekeeper.core.llm.base import LLMProvider
from shorekeeper.core.memory.base import MemorySource, SuggestionDraft
from shorekeeper.core.memory.credentials import has_credential
from shorekeeper.core.retrieval.base import content_hash
from shorekeeper.core.storage.sqlite_store import SQLiteStore

if TYPE_CHECKING:
    from shorekeeper.core.memory.manager import MemoryManager

_DAY_S = 24 * 60 * 60
_IDLE_S = 60
_RETRY_S = 60
_MAX_JOB_RETRIES = 3
_TIMEOUT_S = 120
_TURN_BYTES = 4096
_BATCH_TURNS = 20
_PERSONAL = "personal"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_worker_settings (
    scope TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL,
    recipient TEXT NOT NULL,
    version INTEGER NOT NULL,
    next_dream_at REAL NOT NULL,
    last_activity REAL NOT NULL,
    dream_running INTEGER NOT NULL DEFAULT 0,
    retry_at REAL NOT NULL DEFAULT 0,
    error TEXT
);
CREATE TABLE IF NOT EXISTS memory_worker_turns (
    run_id TEXT PRIMARY KEY,
    scope TEXT NOT NULL REFERENCES memory_worker_settings(scope),
    version INTEGER NOT NULL,
    session_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    user_text TEXT NOT NULL,
    assistant_text TEXT NOT NULL,
    user_hash TEXT NOT NULL,
    assistant_hash TEXT NOT NULL,
    extract_status TEXT NOT NULL DEFAULT 'pending',
    dream_done INTEGER NOT NULL DEFAULT 0,
    retry_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS memory_worker_turns_scope
    ON memory_worker_turns(scope, version, created_at);
"""

log = logging.getLogger(__name__)


class WorkerStatus(BaseModel):
    enabled: bool
    recipient: str
    version: int = 0
    next_dream_at: float | None = None
    pending: int = 0
    running: bool = False
    error: str | None = None


class _AuthorizationExpired(Exception):
    pass


@dataclass(frozen=True)
class _Turn:
    run_id: str
    session_id: str
    user_text: str
    assistant_text: str
    user_hash: str
    assistant_hash: str

    # 从已登记的轮次读取并校验有限来源
    def sources(self) -> dict[str, MemorySource]:
        return {
            f"{self.run_id}:{role}": MemorySource(
                session_id=self.session_id,
                run_id=self.run_id,
                text=text,
                content_hash=digest,
                locator=locator,
            )
            for role, text, digest, locator in [
                ("user", self.user_text, self.user_hash, "用户消息"),
                ("assistant", self.assistant_text, self.assistant_hash, "助手最终回复"),
            ]
            if text
        }


@dataclass(frozen=True)
class _Job:
    scope: str
    version: int
    mode: JobMode
    turns: tuple[_Turn, ...]
    job_id: str


# 保留最长的 UTF-8 前缀，计入 JSON 字符转义占用的空间
def _prefix(text: str, max_bytes: int) -> str:
    head = text.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")
    low, high = 0, len(head)
    while low < high:
        mid = (low + high + 1) // 2
        if len(encode_payload(head[:mid]).encode()) - 2 <= max_bytes:
            low = mid
        else:
            high = mid - 1
    return head[:low]


class DreamingWorker:
    # 初始化任务表并将异常退出时尚未完成的任务恢复为待处理
    def __init__(
        self,
        store: SQLiteStore,
        provider: LLMProvider | None,
        recipient: str,
        is_busy: Callable[[str], bool],
        *,
        memory_manager: MemoryManager | None = None,
    ) -> None:
        if provider is not None and memory_manager is None:
            from shorekeeper.core.memory.manager import MemoryManager

            memory_manager = MemoryManager.for_store(store)
        self._store = store
        self._memory = memory_manager
        self._pipeline = (
            DreamingPipeline(memory_manager, provider)
            if memory_manager is not None and provider is not None else None
        )
        self._recipient = recipient
        self._is_busy = is_busy
        self._wake = asyncio.Event()
        self._lock = asyncio.Lock()
        with store.connection() as conn:
            conn.executescript(_SCHEMA)
            self._ensure_retry_columns(conn)
            conn.execute(
                "UPDATE memory_worker_turns SET extract_status = 'pending' "
                "WHERE extract_status = 'running'"
            )
            conn.execute("UPDATE memory_worker_settings SET dream_running = 0")

    # 幂等补充重试次数列，支持死信隔离而不破坏旧表。
    @staticmethod
    def _ensure_retry_columns(conn: sqlite3.Connection) -> None:
        for table in ("memory_worker_settings", "memory_worker_turns"):
            cols = {
                row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            if "retry_count" not in cols:
                conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0"
                )

    # 返回当前项目的后台授权、队列进度和诊断状态
    def status(self, scope: str) -> WorkerStatus:
        with self._store.connection() as conn:
            setting = self._setting(conn, scope)
            if setting is None:
                return WorkerStatus(enabled=False, recipient=self._recipient)
            pending, extracting = conn.execute(
                "SELECT count(*), coalesce(max(extract_status = 'running'), 0) "
                "FROM memory_worker_turns WHERE scope = ? AND version = ? "
                "AND extract_status IN ('pending', 'running')",
                (scope, setting["version"]),
            ).fetchone()
        enabled = bool(setting["enabled"] and setting["recipient"] == self._recipient)
        error = setting["error"]
        if setting["enabled"] and not enabled:
            error = "模型接收端已变更，需重新授权"
        elif enabled and self._pipeline is None:
            error = "模型接收端暂不可用"
        return WorkerStatus(
            enabled=enabled,
            recipient=self._recipient,
            version=setting["version"],
            next_dream_at=setting["next_dream_at"] if enabled else None,
            pending=pending,
            running=bool(extracting or setting["dream_running"]),
            error=error,
        )

    # 保存接收端授权并清除失效授权下尚存的轮次原文
    def configure(self, scope: str, *, enabled: bool, recipient: str) -> WorkerStatus:
        if not scope or scope == _PERSONAL:
            raise ValueError("自动记忆必须绑定一个项目")
        if enabled and (not recipient or recipient != self._recipient):
            raise ValueError("模型接收端已变更，需重新确认")
        with self._store.write() as conn:
            setting = self._setting(conn, scope)
            changed = (
                setting is None
                or bool(setting["enabled"]) != enabled
                or setting["recipient"] != self._recipient
            )
            if changed:
                version = 1 if setting is None else setting["version"] + 1
                now = time.time()
                conn.execute(
                    "INSERT INTO memory_worker_settings "
                    "(scope, enabled, recipient, version, next_dream_at, last_activity) "
                    "VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(scope) DO UPDATE SET enabled = excluded.enabled, "
                    "recipient = excluded.recipient, version = excluded.version, "
                    "next_dream_at = excluded.next_dream_at, "
                    "last_activity = excluded.last_activity, "
                    "dream_running = 0, retry_at = 0, error = NULL",
                    (scope, enabled, self._recipient, version, now + _DAY_S, now),
                )
                conn.execute(
                    "UPDATE memory_worker_turns SET user_text = '', assistant_text = '', "
                    "user_hash = '', assistant_hash = '', extract_status = 'invalidated', "
                    "dream_done = 1 WHERE scope = ? AND version <> ? AND extract_status "
                    "IN ('pending', 'running', 'done')",
                    (scope, version),
                )
        self._wake.set()
        return self.status(scope)

    # 记录项目运行开始时间并返回本次运行可用的授权版本
    def snapshot(self, scope: str) -> int | None:
        with self._store.connection() as conn:
            setting = self._setting(conn, scope)
            if setting is None or not setting["enabled"] or setting["recipient"] != self._recipient:
                return None
            conn.execute(
                "UPDATE memory_worker_settings SET last_activity = ? WHERE scope = ?",
                (time.time(), scope),
            )
            version: int = setting["version"]
            return version

    # 登记已经持久化的轮次并避免重复保存同一 Run
    def enqueue(
        self,
        scope: str,
        session_id: str,
        run_id: str,
        version: int,
        user_text: str,
        assistant_text: str,
    ) -> bool:
        with self._store.write() as conn:
            if not self._authorized(conn, scope, version):
                return False
            now = time.time()
            conn.execute(
                "UPDATE memory_worker_settings SET last_activity = ? WHERE scope = ?", (now, scope)
            )
            if has_credential(user_text + "\n" + assistant_text):
                return False
            user = _prefix(user_text, _TURN_BYTES // 2)
            assistant = _prefix(
                assistant_text, _TURN_BYTES - (len(encode_payload(user).encode()) - 2),
            )
            if not (user.strip() or assistant.strip()):
                return False
            inserted = conn.execute(
                "INSERT INTO memory_worker_turns "
                "(run_id, scope, version, session_id, created_at, user_text, assistant_text, "
                "user_hash, assistant_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(run_id) DO NOTHING",
                (
                    run_id, scope, version, session_id, now, user, assistant,
                    content_hash(user), content_hash(assistant),
                ),
            ).rowcount
        if inserted:
            self._wake.set()
        return bool(inserted)

    # 持续处理项目任务直至 daemon 关闭
    async def serve(self) -> None:
        while True:
            self._wake.clear()
            if not await self.process_once():
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=1)
                except TimeoutError:
                    pass

    # 领取并处理至多一个任务，阶段运行期间只允许一个记忆任务
    async def process_once(self) -> bool:
        pipeline = self._pipeline
        memory = self._memory
        if pipeline is None or memory is None:
            return False
        async with self._lock:
            job = self._claim()
            if job is None:
                return False
            started = time.monotonic()
            try:
                async with asyncio.timeout(_TIMEOUT_S):
                    drafts = await pipeline.prepare(
                        job.scope, job.job_id, job.mode, _sources(job.turns),
                        check_authorized=partial(self._check_authorized, job.scope, job.version),
                    )
                    self._commit(memory, job, drafts)
            except _AuthorizationExpired:
                self._release(job)
            except asyncio.CancelledError:
                self._release(job)
                raise
            except Exception as exc:
                error = type(exc).__name__
                self._release(job, error=error)
                log.warning("记忆任务失败 id=%s type=%s error=%s", job.job_id, job.mode, error)
            else:
                log.info(
                    "记忆任务完成 id=%s type=%s duration_ms=%d",
                    job.job_id, job.mode, (time.monotonic() - started) * 1000,
                )
            return True

    # 读取指定项目的后台设置
    @staticmethod
    def _setting(conn: sqlite3.Connection, scope: str) -> sqlite3.Row | None:
        row: sqlite3.Row | None = conn.execute(
            "SELECT * FROM memory_worker_settings WHERE scope = ?", (scope,)
        ).fetchone()
        return row

    # 检查授权版本和接收端是否仍匹配
    def _authorized(self, conn: sqlite3.Connection, scope: str, version: int) -> bool:
        setting = self._setting(conn, scope)
        return bool(
            setting is not None
            and setting["enabled"]
            and setting["version"] == version
            and setting["recipient"] == self._recipient
        )

    # 在流程读取或发送数据前复核任务授权。
    def _check_authorized(self, scope: str, version: int) -> None:
        with self._store.connection() as conn:
            if not self._authorized(conn, scope, version):
                raise _AuthorizationExpired

    # 领取到期的 Dreaming 批次或最早的待提取轮次
    def _claim(self) -> _Job | None:
        now = time.time()
        with self._store.write() as conn:
            scopes = conn.execute(
                "SELECT * FROM memory_worker_settings WHERE enabled = 1 AND recipient = ? "
                "ORDER BY next_dream_at, scope",
                (self._recipient,),
            ).fetchall()
            for setting in scopes:
                scope = setting["scope"]
                if self._is_busy(scope):
                    conn.execute(
                        "UPDATE memory_worker_settings SET last_activity = ? WHERE scope = ?",
                        (now, scope),
                    )
                    continue
                if (
                    setting["dream_running"]
                    or setting["next_dream_at"] > now
                    or setting["retry_at"] > now
                    or setting["last_activity"] > now - _IDLE_S
                ):
                    continue
                turns = self._dream_turns(conn, scope, setting["version"])
                if turns:
                    conn.execute(
                        "UPDATE memory_worker_settings SET dream_running = 1 WHERE scope = ?",
                        (scope,),
                    )
                    return _Job(
                        scope, setting["version"], "dream", turns,
                        f"dream:{scope}:{turns[0].run_id}",
                    )
                conn.execute(
                    "UPDATE memory_worker_settings SET next_dream_at = ? WHERE scope = ?",
                    (now + _DAY_S, scope),
                )
            row = conn.execute(
                "SELECT t.* FROM memory_worker_turns t JOIN memory_worker_settings s "
                "ON t.scope = s.scope AND t.version = s.version "
                "WHERE t.extract_status = 'pending' AND t.retry_at <= ? "
                "AND s.enabled = 1 AND s.recipient = ? ORDER BY t.created_at, t.run_id LIMIT 1",
                (now, self._recipient),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE memory_worker_turns SET extract_status = 'running' WHERE run_id = ?",
                (row["run_id"],),
            )
            return _Job(row["scope"], row["version"], "extract", (_turn(row),), row["run_id"])

    # 按实际序列化大小选择最多二十个未整理的轮次
    @staticmethod
    def _dream_turns(conn: sqlite3.Connection, scope: str, version: int) -> tuple[_Turn, ...]:
        rows = conn.execute(
            "SELECT * FROM memory_worker_turns WHERE scope = ? AND version = ? "
            "AND dream_done = 0 ORDER BY created_at, run_id LIMIT ?",
            (scope, version, _BATCH_TURNS),
        ).fetchall()
        turns: list[_Turn] = []
        remaining = BATCH_BYTES // 2 - 2
        for row in rows:
            turn = _turn(row)
            entries = source_payload(turn.sources())
            size = len(encode_payload(entries).encode()) - 2 + int(bool(turns))
            if size > remaining:
                break
            turns.append(turn)
            remaining -= size
        if rows and not turns:
            raise ValueError("首个待整理轮次超过 Dreaming 输入预算")
        return tuple(turns)

    # 将待审建议和成功处理位置写入同一 SQLite 事务
    def _commit(
        self, memory: MemoryManager, job: _Job, drafts: Sequence[SuggestionDraft],
    ) -> None:
        with self._store.write() as conn:
            if not self._authorized(conn, job.scope, job.version):
                raise _AuthorizationExpired
            memory.stage_suggestions(job.scope, drafts, connection=conn)
            if job.mode == "extract":
                conn.execute(
                    "UPDATE memory_worker_turns SET extract_status = 'done', retry_count = 0, "
                    "retry_at = 0 WHERE run_id = ?",
                    (job.turns[0].run_id,),
                )
            else:
                conn.executemany(
                    "UPDATE memory_worker_turns SET dream_done = 1 WHERE run_id = ?",
                    ((turn.run_id,) for turn in job.turns),
                )
                conn.execute(
                    "UPDATE memory_worker_settings SET dream_running = 0, next_dream_at = ?, "
                    "retry_count = 0, retry_at = 0 WHERE scope = ?",
                    (time.time() + _DAY_S, job.scope),
                )
            conn.execute(
                "UPDATE memory_worker_turns SET user_text = '', assistant_text = '', "
                "user_hash = '', assistant_hash = '' WHERE scope = ? AND version = ? "
                "AND extract_status IN ('done', 'dead_letter') AND dream_done = 1 AND "
                "(user_text <> '' OR assistant_text <> '')",
                (job.scope, job.version),
            )
            conn.execute(
                "UPDATE memory_worker_settings SET error = NULL WHERE scope = ?", (job.scope,)
            )

    # 释放失败或取消的任务，连续错误超过上限则转入 dead_letter 停止无限重试
    def _release(self, job: _Job, *, error: str | None = None) -> None:
        with self._store.write() as conn:
            if not self._authorized(conn, job.scope, job.version):
                return
            if job.mode == "extract":
                run_id = job.turns[0].run_id
                if error:
                    row = conn.execute(
                        "SELECT retry_count FROM memory_worker_turns WHERE run_id = ?", (run_id,),
                    ).fetchone()
                    retries = (int(row[0]) + 1) if row is not None else 1
                    if retries >= _MAX_JOB_RETRIES:
                        conn.execute(
                            "UPDATE memory_worker_turns SET extract_status = 'dead_letter', "
                            "retry_count = ?, retry_at = 0 WHERE run_id = ?",
                            (retries, run_id),
                        )
                        conn.execute(
                            "UPDATE memory_worker_turns SET user_text = '', assistant_text = '', "
                            "user_hash = '', assistant_hash = '' WHERE run_id = ? "
                            "AND dream_done = 1 AND (user_text <> '' OR assistant_text <> '')",
                            (run_id,),
                        )
                    else:
                        retry_at = time.time() + _RETRY_S * (2 ** (retries - 1))
                        conn.execute(
                            "UPDATE memory_worker_turns SET extract_status = 'pending', "
                            "retry_count = ?, retry_at = ? WHERE run_id = ?",
                            (retries, retry_at, run_id),
                        )
                else:
                    conn.execute(
                        "UPDATE memory_worker_turns SET extract_status = 'pending', retry_at = 0 "
                        "WHERE run_id = ?",
                        (run_id,),
                    )
            else:
                if error:
                    row = conn.execute(
                        "SELECT retry_count FROM memory_worker_settings WHERE scope = ?",
                        (job.scope,),
                    ).fetchone()
                    retries = (int(row[0]) + 1) if row is not None else 1
                    if retries >= _MAX_JOB_RETRIES:
                        conn.executemany(
                            "UPDATE memory_worker_turns SET dream_done = 1 WHERE run_id = ?",
                            ((turn.run_id,) for turn in job.turns),
                        )
                        conn.execute(
                            "UPDATE memory_worker_settings SET dream_running = 0, "
                            "retry_count = ?, retry_at = 0, next_dream_at = ? WHERE scope = ?",
                            (retries, time.time() + _DAY_S, job.scope),
                        )
                        conn.execute(
                            "UPDATE memory_worker_turns SET user_text = '', assistant_text = '', "
                            "user_hash = '', assistant_hash = '' WHERE scope = ? AND version = ? "
                            "AND extract_status IN ('done', 'dead_letter') AND dream_done = 1 "
                            "AND (user_text <> '' OR assistant_text <> '')",
                            (job.scope, job.version),
                        )
                    else:
                        retry_at = time.time() + _RETRY_S * min(16, 2 ** (retries - 1))
                        conn.execute(
                            "UPDATE memory_worker_settings SET dream_running = 0, "
                            "retry_count = ?, retry_at = ? WHERE scope = ?",
                            (retries, retry_at, job.scope),
                        )
                else:
                    conn.execute(
                        "UPDATE memory_worker_settings SET dream_running = 0, retry_at = 0 "
                        "WHERE scope = ?",
                        (job.scope,),
                    )
            if error:
                conn.execute(
                    "UPDATE memory_worker_settings SET error = ? WHERE scope = ?",
                    (error, job.scope),
                )


# 从数据库读取任务领取时的来源快照
def _turn(row: sqlite3.Row) -> _Turn:
    return _Turn(
        row["run_id"], row["session_id"], row["user_text"], row["assistant_text"],
        row["user_hash"], row["assistant_hash"],
    )


# 为本次模型请求整理可引用的来源
def _sources(turns: Sequence[_Turn]) -> dict[str, MemorySource]:
    return {key: source for turn in turns for key, source in turn.sources().items()}
