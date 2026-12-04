import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from shorekeeper.core.access import AccessStore, SessionAccess
from shorekeeper.core.bus.events import RunFinishedEvent, RunStartedEvent
from shorekeeper.core.memory.base import MAX_MEMORY_BYTES, MemorySource
from shorekeeper.core.memory.credentials import has_credential
from shorekeeper.core.retrieval.base import content_hash
from shorekeeper.core.session.model import Session
from shorekeeper.core.session.store import MessageContent, SessionStore

_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_HISTORY_BYTES = 1024 * 1024
_EVENT_BYTES = 8192
_MAX_SESSIONS = 8
_MAX_RUNS = 20
_MAX_RESULTS = 20
_MAX_OFFSET = 100
_USER = "用户消息"
_ASSISTANT = "助手最终回复"


@dataclass(frozen=True)
class TranscriptAccess:
    session_id: str
    recipient: str
    grant: SessionAccess
    scope: str | None = None


@dataclass(frozen=True)
class TranscriptSource:
    status: Literal["raw", "snapshot", "unavailable"]
    source: MemorySource | None = None


# 判断路径是否通过符号链接或 Windows 目录连接指向其他文件。
def _is_alias(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


# 读取运行结束事件；旧用户行还需要核对事件中原来的用户目标。
def _completed(events: Path, run_id: str, legacy_user: str | None) -> bool:
    try:
        with events.open("rb") as stream:
            position = max(0, stream.seek(0, 2) - _EVENT_BYTES)
            stream.seek(position)
            tail = stream.read(_EVENT_BYTES)
            if not tail.endswith(b"\n"):
                return False
            _, delimiter, final_line = tail[:-1].rpartition(b"\n")
            if position and not delimiter:
                return False
            last = json.loads(final_line)
            if not isinstance(last, dict) or last.get("type") != "run.finished":
                return False
            finished = RunFinishedEvent.model_validate(last)
            if finished.run_id != run_id or finished.status != "success":
                return False
            if legacy_user is None:
                return True
            stream.seek(0)
            line = stream.readline(_HISTORY_BYTES)
    except FileNotFoundError:
        return False
    if not line.endswith(b"\n"):
        return False
    started = RunStartedEvent.model_validate_json(line)
    return started.run_id == run_id and started.goal == legacy_user


# 从助手的最终消息提取公开文本块。
def _reply_text(content: MessageContent) -> str | None:
    if isinstance(content, str):
        return content
    if any(block["type"] in {"tool_use", "tool_result"} for block in content):
        return None
    return "\n".join(block["text"] for block in content if block["type"] == "text")


class TranscriptMemory:
    # 复用会话目录和已有授权存储，供本地应用回读来源。
    def __init__(self, sessions: SessionStore, access: AccessStore) -> None:
        self._sessions = sessions
        self._access = access

    # 读取指定会话的项目内元数据。
    def get_session(self, access: TranscriptAccess, session_id: str) -> Session | None:
        workspace = self._workspace(access)
        if workspace is None:
            return None
        session = self._in_workspace(workspace, session_id)
        if session is None or self._workspace(access) != workspace:
            return None
        run_ids = self._visible_runs(access, session, workspace)
        can_show_title = access.session_id == session.id or (
            workspace != "personal" and session.project_history_start == 0
        )
        title = session.title if can_show_title and not has_credential(session.title) else ""
        return replace(
            session, run_ids=run_ids, title=title,
            project_history_start=0 if session.project_history_start is not None else None,
        )

    # 回读指定已提交运行的用户文本和允许查看的助手最终回复。
    def get_run(
        self, access: TranscriptAccess, session_id: str, run_id: str,
    ) -> tuple[MemorySource, ...]:
        session = self.get_session(access, session_id)
        if session is None or run_id not in session.run_ids:
            return ()
        sources = self._run_sources(access, session, run_id, self._read_history(session))
        return sources if self._workspace(access) is not None else ()

    # 在调用者明确选择的项目会话近期轮次中检索并分页。
    def search(
        self, access: TranscriptAccess, query: str, *, session_ids: Sequence[str],
        offset: int = 0, limit: int = 10,
    ) -> list[MemorySource]:
        if len(session_ids) > _MAX_SESSIONS or not 0 <= offset <= _MAX_OFFSET:
            raise ValueError("历史检索超出会话数量或分页范围")
        if not 1 <= limit <= _MAX_RESULTS:
            raise ValueError("历史检索结果数需要在 1 至 20 之间")
        term = query.strip().casefold()
        workspace = self._workspace(access)
        if not term or workspace is None:
            return []
        sessions = [
            session for session_id in dict.fromkeys(session_ids)
            if (session := self._in_workspace(workspace, session_id)) is not None
        ]
        results: list[MemorySource] = []
        for session in sorted(sessions, key=lambda item: (item.updated_at, item.id), reverse=True):
            run_ids = self._visible_runs(access, session, workspace)[-_MAX_RUNS:]
            if not run_ids:
                continue
            history = self._read_history(session)
            for run_id in dict.fromkeys(reversed(run_ids)):
                results.extend(source for source in self._run_sources(
                    access, session, run_id, history,
                ) if term in source.text.casefold())
                if len(results) >= offset + limit:
                    break
            if len(results) >= offset + limit:
                break
        return results[offset:offset + limit] if self._workspace(access) == workspace else []

    # 回读已授权记录中登记的来源，核对原文或短快照的指纹。
    def get_source(self, access: TranscriptAccess, source: MemorySource) -> TranscriptSource:
        workspace = self._workspace(access)
        if workspace is None or source.session_id is None:
            return TranscriptSource("unavailable")
        session = self._in_workspace(workspace, source.session_id)
        if session is None or (source.run_id is not None and source.run_id not in session.run_ids):
            return TranscriptSource("unavailable")
        if (
            len(source.text.encode("utf-8")) > MAX_MEMORY_BYTES
            or content_hash(source.text) != source.content_hash
            or has_credential(source.text + "\n" + source.locator)
        ):
            return TranscriptSource("unavailable")
        if source.run_id is not None:
            visible = source.run_id in self._visible_runs(access, session, workspace)
            if not visible and (
                workspace == "personal" or session.project_history_start is not None
            ):
                return TranscriptSource("unavailable")
            if visible:
                for candidate in self._run_sources(
                    access, session, source.run_id, self._read_history(session),
                ):
                    if candidate.locator == source.locator and source.text in candidate.text:
                        if self._workspace(access) == workspace:
                            return TranscriptSource("raw", source if source.text else candidate)
                        return TranscriptSource("unavailable")
        elif workspace == "personal" and session.workspace_id is not None:
            return TranscriptSource("unavailable")
        if source.text and self._workspace(access) == workspace:
            return TranscriptSource("snapshot", source)
        return TranscriptSource("unavailable")

    # 结合发起会话的实际归属与授权版本核对查询范围。
    def _workspace(self, access: TranscriptAccess) -> str | None:
        session = self._session(access.session_id)
        if session is None:
            return None
        scope = access.scope or session.workspace_id or "personal"
        if scope not in access.grant.scopes or scope not in {session.workspace_id, "personal"}:
            return None
        current_grant = self._access.read(session.id, session.workspace_id, access.recipient)
        return scope if current_grant == access.grant else None

    # 从会话元数据核对归属，并拒绝读取通过外部路径解析的目录。
    def _session(self, session_id: str) -> Session | None:
        if _ID.fullmatch(session_id) is None:
            return None
        directory = self._sessions.session_dir(session_id)
        if _is_alias(directory) or _is_alias(directory / "meta.json"):
            return None
        try:
            return self._sessions.read_meta(session_id)
        except FileNotFoundError:
            return None

    # 核对项目归属，个人范围可查绑定之前的轮次。
    def _in_workspace(self, workspace: str, session_id: str) -> Session | None:
        session = self._session(session_id)
        return session if session is not None and (
            workspace == "personal" or session.workspace_id == workspace
        ) else None

    # 只跨会话共享能由绑定起点确认归属的运行。
    def _visible_runs(self, access: TranscriptAccess, session: Session, scope: str) -> list[str]:
        start = session.project_history_start
        if scope == "personal":
            if session.workspace_id is None:
                return session.run_ids
            return session.run_ids[:start] if start is not None else []
        if start is None:
            return session.run_ids if access.session_id == session.id else []
        return session.run_ids[start:]

    # 读取有限范围内的会话历史，排除链接到其他会话的文件。
    def _read_history(self, session: Session) -> list[dict[str, Any]]:
        path = self._sessions.session_dir(session.id) / "thread.jsonl"
        if _is_alias(path.parent) or _is_alias(path):
            return []
        return self._sessions.read_transcript_history(session.id, max_bytes=_HISTORY_BYTES)

    # 读取已提交的用户消息及最终回复，过滤工具输出、个人资料与凭证。
    def _run_sources(
        self, access: TranscriptAccess, session: Session, run_id: str,
        history: list[dict[str, Any]],
    ) -> tuple[MemorySource, ...]:
        if _ID.fullmatch(run_id) is None:
            return ()
        indexes = [index for index, row in enumerate(history) if row.get("run_id") == run_id]
        if not indexes:
            return ()
        first, final = history[indexes[0]], history[indexes[-1]]
        if final["role"] != "assistant" or (reply := _reply_text(final["content"])) is None:
            return ()
        last_user = history[indexes[0] - 1] if indexes[0] else {}
        first_is_user_text = first["role"] == "user" and isinstance(first["content"], str)
        legacy_user = last_user.get("content") if (
            not first_is_user_text and last_user.get("role") == "user" and "run_id" not in last_user
        ) else None
        if not isinstance(legacy_user, str):
            legacy_user = None
        runs = self._sessions.runs_dir(session.id)
        events = runs / run_id / "events.jsonl"
        if any(_is_alias(path) for path in (runs, events.parent, events)):
            return ()
        if not _completed(events, run_id, None):
            return ()
        user_text = first["content"] if first_is_user_text else (
            legacy_user if legacy_user is not None and _completed(events, run_id, legacy_user)
            else None
        )
        if access.session_id != session.id:
            reply = ""
        return tuple(
            MemorySource(
                session_id=session.id, run_id=run_id, locator=locator,
                text=text.encode("utf-8")[:MAX_MEMORY_BYTES].decode("utf-8", errors="ignore"),
            )
            for locator, text in ((_USER, user_text), (_ASSISTANT, reply))
            if isinstance(text, str) and text.strip() and not has_credential(text)
        )
