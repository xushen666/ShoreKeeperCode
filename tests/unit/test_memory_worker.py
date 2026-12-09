from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from anthropic import AsyncAnthropic

from shorekeeper.core.dreaming.pipeline import _parse_suggestions
from shorekeeper.core.dreaming.worker import DreamingWorker
from shorekeeper.core.llm.provider import AnthropicProvider
from shorekeeper.core.memory.base import MemorySource
from shorekeeper.core.memory.manager import MemoryManager
from shorekeeper.core.storage.sqlite_store import SQLiteStore

_RECIPIENT = "http://127.0.0.1:11434/v1/ · 本地模型"


# 功能：验证每个 Run 只登记一次，重启后仍保留授权来源和待处理位置
# 设计：用真实 SQLite 重开工作者，核对字节预算、哈希和重复登记
def test_completed_run_is_persisted_once(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "data.db")
    worker = DreamingWorker(store, None, _RECIPIENT, set[str]().__contains__)
    assert worker.snapshot("p1") is None
    worker.configure("p1", enabled=True, recipient=_RECIPIENT)
    version = worker.snapshot("p1")
    assert version is not None
    assert worker.enqueue("p1", "session", "run", version, "雪" * 3000)
    reopened = DreamingWorker(store, None, _RECIPIENT, set[str]().__contains__)
    assert reopened.status("p1").pending == 1
    assert not reopened.enqueue("p1", "session", "run", version, "重复")
    with store.connection() as conn:
        user, user_hash = conn.execute(
            "SELECT user_text, user_hash FROM memory_worker_turns"
        ).fetchone()
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(memory_worker_turns)")}
    assert "assistant_text" not in columns
    assert 4093 <= len(user.encode()) <= 4096
    assert hashlib.sha256(user.encode()).hexdigest() == user_hash


# 功能：验证撤销与接收端变更后旧授权失效，项目输入不进入个人范围
# 设计：保留旧运行版本，使用同一 SQLite 文件重新授权并检查原文是否清除
def test_consent_versions_expire_and_clear_queued_input(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "data.db")
    worker = DreamingWorker(store, None, _RECIPIENT, set[str]().__contains__)
    worker.configure("p1", enabled=True, recipient=_RECIPIENT)
    old_version = worker.snapshot("p1")
    assert old_version is not None
    assert worker.enqueue("p1", "session", "run", old_version, "旧授权来源")
    with store.write() as conn:
        conn.execute("UPDATE memory_worker_turns SET extract_status = 'dead_letter'")
    changed = DreamingWorker(store, None, "http://127.0.0.1:9000/ · 新模型", set[str]().__contains__)
    assert changed.snapshot("p1") is None
    assert changed.status("p1").error == "模型接收端已变更，需重新授权"
    with pytest.raises(ValueError, match="接收端"):
        changed.configure("p1", enabled=True, recipient=_RECIPIENT)
    worker.configure("p1", enabled=False, recipient=_RECIPIENT)
    assert worker.status("p1").pending == 0
    worker.configure("p1", enabled=True, recipient=_RECIPIENT)
    assert not worker.enqueue("p1", "session", "another", old_version, "旧内容")
    assert not worker.enqueue("personal", "session", "another", old_version, "项目内容")
    with store.connection() as conn:
        assert conn.execute("SELECT user_text FROM memory_worker_turns").fetchone()[0] == ""


# 功能：验证个人可单独授权，旧配置操作保留已确认的模式。
# 设计：使用同一 SQLite 数据库配置两个范围，比较独立版本、待处理数量和模式变更。
def test_personal_authorization_is_independent(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "data.db")
    worker = DreamingWorker(store, None, _RECIPIENT, set[str]().__contains__)
    project = worker.configure("p1", enabled=True, recipient=_RECIPIENT)
    assert project.mode == "review"
    personal = worker.configure("personal", enabled=True, recipient=_RECIPIENT, mode="automatic")
    assert personal.mode == "automatic"
    legacy = worker.configure("personal", enabled=True, recipient=_RECIPIENT)
    assert legacy.version == personal.version and legacy.mode == "automatic"
    assert worker.enqueue("p1", "project-session", "prun", project.version, "项目规则")
    assert worker.enqueue("personal", "my-session", "mrun", personal.version, "我长期使用简体中文")
    worker.configure("personal", enabled=False, recipient=_RECIPIENT)
    assert worker.status("personal").queued == 0
    assert worker.status("p1").queued == 1
    assert worker.configure("personal", enabled=True, recipient=_RECIPIENT).mode == "review"


# 功能：验证明显的凭证不进入后台来源队列
# 设计：将凭证格式放在字节截断之外，核对入队前检查的是整条输入
def test_credential_turn_is_not_queued(tmp_path: Path) -> None:
    worker = DreamingWorker(
        SQLiteStore(tmp_path / "data.db"), None, _RECIPIENT, set[str]().__contains__
    )
    worker.configure("p1", enabled=True, recipient=_RECIPIENT)
    version = worker.snapshot("p1")
    assert version is not None
    text = "长" * 3000 + "\nANTHROPIC_API_KEY=example-credential-placeholder"
    assert not worker.enqueue("p1", "session", "run", version, text)
    assert worker.status("p1").pending == 0


# 功能：验证重启释放中断的提取和 Dreaming 任务并保留原处理位置
# 设计：预置 SQLite 中进程终止后的运行中状态，重新打开真实工作者并读取数据库
def test_interrupted_tasks_resume_after_restart(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "data.db")
    worker = DreamingWorker(store, None, _RECIPIENT, set[str]().__contains__)
    worker.configure("p1", enabled=True, recipient=_RECIPIENT)
    version = worker.snapshot("p1")
    assert version is not None
    assert worker.enqueue("p1", "session", "run", version, "测试项目决定")
    with store.connection() as conn:
        conn.execute("UPDATE memory_worker_turns SET extract_status = 'running'")
        conn.execute("UPDATE memory_worker_settings SET dream_running = 1, next_dream_at = 23")
    assert worker.status("p1").running
    recovered = DreamingWorker(store, None, _RECIPIENT, set[str]().__contains__)
    status = recovered.status("p1")
    assert not status.running
    assert status.pending == 1
    assert status.next_dream_at == 23
    with store.connection() as conn:
        assert conn.execute("SELECT dream_done FROM memory_worker_turns").fetchone()[0] == 0


# 功能：验证整理建议只能引用本批允许的来源和当前记忆。
# 设计：从真实 SQLite 取得引用，分别验证有效修订、未知修订和被取消的主题操作。
def test_dreaming_rejects_invalid_target_revisions(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "data.db")
    manager = MemoryManager.for_store(store)
    note = manager.save_memory("p1", "SQLite is the project authority", "decision")
    hit, = store.keyword_search(["p1"], "memory", "SQLite", 1)
    source_id = "run:user"
    sources = {source_id: MemorySource(text="Specify how the project stores its data")}
    proposal = dict(
        operation="update",
        text="SQLite is the project database.",
        category="decision",
        reason="Summarize the recorded storage decision",
        source_ids=[source_id],
        targets=[{"memory_id": note.memory_id, "revision": note.revision}],
    )
    result = _parse_suggestions(json.dumps([proposal]), "dream", sources, {note.memory_id: hit.ref})
    assert not result.automatic
    draft, = result.pending
    assert draft.targets[0].memory_id == note.memory_id
    assert draft.sources == [sources[source_id]]
    proposal["targets"] = [{"memory_id": note.memory_id, "revision": note.revision + 1}]
    with pytest.raises(ValueError, match="未知或失效"):
        _parse_suggestions(json.dumps([proposal]), "dream", sources, {note.memory_id: hit.ref})
    with pytest.raises(ValueError, match="未知或失效"):
        _parse_suggestions(json.dumps([proposal]), "dream", sources, {})
    proposal["operation"] = "theme"
    with pytest.raises(ValueError, match="operation"):
        _parse_suggestions(json.dumps([proposal]), "dream", sources, {note.memory_id: hit.ref})


# 功能：确认后台不读取向量索引，模型失败后保留队列而不发布记忆。
# 设计：配置损坏的向量索引和已关闭的真实客户端，核对错误来自模型且没有留下候选。
async def test_dreaming_model_failure_keeps_queue(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "data.db")
    broken_model = tmp_path / "missing-model"
    (broken_model / "onnx").mkdir(parents=True)
    (broken_model / "onnx" / "model_quantized.onnx").write_bytes(b"incomplete")
    manager = MemoryManager.for_store(store, model_path=broken_model)
    note = manager.save_memory("p1", "SQLite is the project authority", "decision")
    client = AsyncAnthropic(api_key="")
    await client.close()
    provider = AnthropicProvider("offline-model", client=client, private=True)
    worker = DreamingWorker(
        store, provider, _RECIPIENT, set[str]().__contains__, memory_manager=manager,
    )
    version = worker.configure("p1", enabled=True, recipient=_RECIPIENT).version
    assert worker.enqueue("p1", "session", "run", version, "SQLite authority has changed")
    assert await worker.process_once()
    status = worker.status("p1")
    assert status.error is not None and status.error != "IndexUnavailable"
    assert status.pending == 1
    assert not status.running
    assert not await worker.process_once()
    assert manager.list_memories("p1", active_only=True) == [note]
    assert manager.list_suggestions("p1") == []


# 功能：验证到期整理即使没有新轮次也会提出停用候选。
# 设计：真实 SQLite 保留一个过期的活动记录，用关闭的模型客户端核对该路径仅操作本地数据。
async def test_dreaming_stages_expired_memory_without_a_model_call(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "data.db")
    manager = MemoryManager.for_store(store)
    note = manager.save_memory("p1", "发布演练于昨天结束", "fact")
    with store.write() as conn:
        conn.execute(
            "UPDATE memories SET payload = json_set(payload, '$.valid_until', ?) WHERE id = ?",
            ("2000-01-01T00:00:00Z", note.memory_id),
        )
    client = AsyncAnthropic(api_key="")
    await client.close()
    provider = AnthropicProvider("offline-model", client=client, private=True)
    worker = DreamingWorker(store, provider, _RECIPIENT, set[str]().__contains__, memory_manager=manager)
    worker.configure("p1", enabled=True, recipient=_RECIPIENT)
    with store.write() as conn:
        conn.execute("UPDATE memory_worker_settings SET next_dream_at = 1, last_activity = 1")
    assert await worker.process_once()
    assert worker.status("p1").error is None
    candidate, = manager.list_suggestions("p1")
    assert candidate.operation == "disable"
    assert candidate.targets[0].memory_id == note.memory_id
    assert manager.get_memory("p1", note.memory_id).status == "active"


@pytest.mark.parametrize(
    ("source_text", "candidate", "category", "automatic"),
    [
        ("我长期偏好使用简体中文。请复述。", "我长期偏好使用简体中文。", "preference", True),
        ("我长期偏好使用简体中文。请复述。", "我长期偏好使用简体中文", "preference", True),
        ("这是长期设置。我长期偏好使用简体中文。", "我长期偏好使用简体中文。", "preference", True),
        ("我长期偏好使用中文。我长期偏好使用中文。", "我长期偏好使用中文。", "preference", False),
        ("他说我长期偏好使用简体中文。", "我长期偏好使用简体中文。", "preference", False),
        ("我长期偏好使用简体中文。请复述。", "我长期偏好使用简体中文。请复述。", "preference", False),
        ("我长期偏好使用简体中文。", "我长期偏好使用中文。", "preference", False),
        ("我长期偏好使用简体中文吗？", "我长期偏好使用简体中文吗？", "preference", False),
        ("我长期偏好使用简体中文？", "我长期偏好使用简体中文", "preference", False),
        ("本项目已决定可能使用 SQLite。", "本项目已决定可能使用 SQLite。", "decision", False),
        ("本项目已决定使用 SQLite。", "本项目已决定使用 SQLite。", "rule", False),
    ],
)
# 功能：验证只有精确匹配用户原文的明确陈述可以提交自动写入。
# 设计：模型不提供位置，检查唯一原文片段、重复位置、转述、改写及类别。
def test_automatic_candidate_requires_verifiable_statement(
    source_text: str, candidate: str, category: str, automatic: bool,
) -> None:
    proposal = {
        "operation": "create", "text": candidate, "category": category, "reason": "核对来源",
        "source_ids": ["run:user"], "targets": [],
    }
    sources = {"run:user": MemorySource(text=source_text, locator="用户消息")}
    result = _parse_suggestions(json.dumps([proposal]), "extract", sources, {})
    assert bool(result.automatic) is automatic
    assert bool(result.pending) is not automatic
