from pathlib import Path

from shorekeeper.core.access import AccessStore
from shorekeeper.core.bus.events import RunFinishedEvent, RunStartedEvent
from shorekeeper.core.events.writer import EventWriter
from shorekeeper.core.memory.base import MemorySource
from shorekeeper.core.memory.layers.transcripts import TranscriptAccess, TranscriptMemory
from shorekeeper.core.session.model import Session
from shorekeeper.core.session.store import SessionStore

_TIME = "2026-11-25T00:00:00+00:00"


# 建立真实的会话与授权文件，并返回发起会话的授权版本。
def _setup(tmp_path: Path) -> tuple[SessionStore, AccessStore, TranscriptMemory, TranscriptAccess]:
    sessions = SessionStore(tmp_path / "sessions")
    access = AccessStore(tmp_path / "data.db")
    for session_id, workspace in (("current", "project"), ("older", "project"), ("foreign", "other")):
        sessions.write_meta(Session(session_id, "chat", "active", "", _TIME, _TIME,
                                    workspace_id=workspace, project_history_start=0))
    grant = access.configure("current", "project", "recipient", True, False, False)
    return sessions, access, TranscriptMemory(sessions, access), TranscriptAccess(
        "current", "recipient", grant,
    )


# 将消息和运行事件写入项目使用的本地文件格式。
async def _commit(
    sessions: SessionStore, session_id: str, run_id: str, user: str, answer: str, *,
    legacy: bool = False, succeeded: bool = True,
) -> None:
    session = sessions.read_meta(session_id)
    session.run_ids.append(run_id)
    sessions.write_meta(session)
    sessions.append_message(session_id, "user", user, None if legacy else run_id)
    async with EventWriter(sessions.runs_dir(session_id) / run_id / "events.jsonl") as events:
        await events.handle(RunStartedEvent(run_id=run_id, goal=user, ts=_TIME))
        await events.handle(RunFinishedEvent(run_id=run_id, status="success" if succeeded else "failed",
                                            steps=1, ts=_TIME))
    sessions.append_message(session_id, "user", [
        {"type": "tool_result", "tool_use_id": "test-call", "content": "工具独有片段"},
    ], run_id)
    messages = [{"role": "assistant", "content": [{"type": "text", "text": answer}]}]
    sessions.append_messages(session_id, messages, run_id)


# 功能：项目历史搜索只返回已完成轮次中的允许正文，并按指定范围分页。
# 设计：在同项目和另一个项目中写入相同关键词，同时写入失败轮次、工具输出和助手答复。
async def test_search_uses_explicit_project_sessions_and_committed_text(tmp_path: Path) -> None:
    sessions, _, transcripts, access = _setup(tmp_path)
    await _commit(sessions, "older", "public-run", "SQLite 改造", "SQLite 完成")
    await _commit(sessions, "older", "second-run", "SQLite 继续查询", "SQLite 继续答复")
    await _commit(sessions, "older", "failure", "SQLite 未提交", "SQLite 中断", succeeded=False)
    await _commit(sessions, "foreign", "foreign-run", "SQLite 其他项目", "SQLite 其他项目")

    targets = ("older", "foreign")
    first = transcripts.search(access, "sqlite", session_ids=targets, limit=1)
    rest = transcripts.search(access, "sqlite", session_ids=targets, offset=1, limit=5)
    assert [result.text for result in first + rest] == ["SQLite 继续查询", "SQLite 改造"]
    assert [(result.session_id, result.run_id) for result in first + rest] == [
        ("older", "second-run"), ("older", "public-run"),
    ]
    assert transcripts.search(access, "工具独有片段", session_ids=targets) == []
    assert transcripts.get_session(access, "foreign") is None
    assert transcripts.get_run(access, "foreign", "foreign-run") == ()


# 功能：旧格式用户消息可回读，旧助手原文留在其原会话的本地查看范围内。
# 设计：还原旧格式的未标记用户行和助手行，使用同项目授权访问并核对角色和定位信息。
async def test_legacy_user_text_keeps_its_run_location(tmp_path: Path) -> None:
    sessions, access_store, transcripts, access = _setup(tmp_path)
    await _commit(sessions, "older", "legacy", "SQLite 原始问题", "SQLite 旧答复", legacy=True)

    source, = transcripts.get_run(access, "older", "legacy")
    assert (source.session_id, source.run_id, source.locator, source.text) == (
        "older", "legacy", "用户消息", "SQLite 原始问题",
    )
    grant = access_store.configure("older", "project", "recipient", True, False, False)
    assert [part.text for part in transcripts.get_run(
        TranscriptAccess("older", "recipient", grant), "older", "legacy",
    )] == ["SQLite 原始问题", "SQLite 旧答复"]


# 功能：压缩后回读带指纹的有效来源快照，缺失正文时报告不可用。
# 设计：用 SessionStore 压缩真实历史，在同一来源上验证原文、快照、缺失和撤权的状态变化。
async def test_source_resolves_raw_snapshot_and_unavailable(tmp_path: Path) -> None:
    sessions, access_store, transcripts, access = _setup(tmp_path)
    await _commit(sessions, "older", "recorded", "完整来源", "保留的原始答复")
    source = MemorySource(session_id="older", run_id="recorded", locator="用户消息", text="完整来源")
    missing = MemorySource(session_id="older", run_id="recorded", locator="用户消息")
    assert transcripts.get_source(access, source).status == "raw"

    sessions.write_compacted("older", [{"role": "user", "content": "压缩摘要"}])
    result = transcripts.get_source(access, source)
    assert result.status == "snapshot"
    assert result.source == source
    assert transcripts.get_source(access, missing).status == "unavailable"
    assert transcripts.search(access, "压缩摘要", session_ids=("older",)) == []
    assert transcripts.get_source(access, source.model_copy(update={"text": "其他正文"})).status == "unavailable"

    access_store.configure("current", "project", "recipient", False, False, False)
    assert transcripts.get_source(access, source).status == "unavailable"
    assert transcripts.search(access, "来源", session_ids=("older",)) == []


# 功能：凭证与超长历史的限额在本地回读时也生效。
# 设计：写入格式化的测试字符串和长 UTF-8 正文，验证凭证不会作为来源返回，片段可独立解码。
async def test_transcript_sources_filter_credentials_and_bound_bytes(tmp_path: Path) -> None:
    sessions, _, transcripts, access = _setup(tmp_path)
    restricted = "测试密钥：" + "示例凭证文本"
    await _commit(sessions, "current", "recorded", "项目配置" * 1400, restricted)
    source, = transcripts.get_run(access, "current", "recorded")
    assert source.locator == "用户消息"
    assert 4090 <= len(source.text.encode("utf-8")) <= 4096
    assert transcripts.search(access, "示例凭证文本", session_ids=("current",)) == []
    assert transcripts.get_source(access, MemorySource(
        session_id="current", run_id="recorded", locator="助手最终回复", text=restricted,
    )).status == "unavailable"


# 功能：既有会话缺少项目历史起点时可在原会话查阅，跨会话只能回读可信快照。
# 设计：去掉真实 meta.json 中新增的起点字段，比较同项目不同会话的结果。
async def test_legacy_project_scope_requires_proof_to_cross_sessions(tmp_path: Path) -> None:
    sessions, permission, transcripts, access = _setup(tmp_path)
    await _commit(sessions, "older", "legacy", "历史未登记项目起点", "原有答复", legacy=True)
    old = sessions.read_meta("older")
    old.project_history_start = None
    sessions.write_meta(old)

    assert transcripts.get_run(access, "older", "legacy") == ()
    source = MemorySource(session_id="older", run_id="legacy", locator="用户消息", text="历史未登记项目起点")
    assert transcripts.get_source(access, source).status == "snapshot"
    grant = permission.configure("older", "project", "recipient", True, False, False)
    local = TranscriptAccess("older", "recipient", grant)
    assert [part.text for part in transcripts.get_run(local, "older", "legacy")] == [
        "历史未登记项目起点", "原有答复",
    ]
