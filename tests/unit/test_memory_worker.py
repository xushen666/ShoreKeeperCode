from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from kama_claude.core.memory.store import MemoryStore
from kama_claude.core.memory.worker import MemoryWorker

_RECIPIENT = "http://127.0.0.1:11434/v1/ · 本地模型"


# 功能：验证每个 Run 只登记一次，重启后仍保留授权来源和待处理位置
# 设计：用真实 SQLite 重开工作者，核对字节预算、哈希和重复登记
def test_completed_run_is_persisted_once(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "data.db")
    worker = MemoryWorker(store, None, _RECIPIENT, set[str]().__contains__)
    assert worker.snapshot("p1") is None
    worker.configure("p1", enabled=True, recipient=_RECIPIENT)
    version = worker.snapshot("p1")
    assert version is not None
    assert worker.enqueue("p1", "session", "run", version, "雪" * 3000, "完成" * 3000)
    reopened = MemoryWorker(store, None, _RECIPIENT, set[str]().__contains__)
    assert reopened.status("p1").pending == 1
    assert not reopened.enqueue("p1", "session", "run", version, "重复", "重复")
    with store.connection() as conn:
        user, assistant, user_hash, assistant_hash = conn.execute(
            "SELECT user_text, assistant_text, user_hash, assistant_hash FROM memory_worker_turns"
        ).fetchone()
    assert len(user.encode()) + len(assistant.encode()) <= 4096
    assert hashlib.sha256(user.encode()).hexdigest() == user_hash
    assert hashlib.sha256(assistant.encode()).hexdigest() == assistant_hash


# 功能：验证撤销与接收端变更后旧授权失效，项目输入不进入个人范围
# 设计：保留旧运行版本，使用同一 SQLite 文件重新授权并检查原文是否清除
def test_consent_versions_expire_and_clear_queued_input(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "data.db")
    worker = MemoryWorker(store, None, _RECIPIENT, set[str]().__contains__)
    worker.configure("p1", enabled=True, recipient=_RECIPIENT)
    old_version = worker.snapshot("p1")
    assert old_version is not None
    assert worker.enqueue("p1", "session", "run", old_version, "旧授权来源", "完成")
    changed = MemoryWorker(store, None, "http://127.0.0.1:9000/ · 新模型", set[str]().__contains__)
    assert changed.snapshot("p1") is None
    with pytest.raises(ValueError, match="接收端"):
        changed.configure("p1", enabled=True, recipient=_RECIPIENT)
    worker.configure("p1", enabled=False, recipient=_RECIPIENT)
    assert worker.status("p1").pending == 0
    worker.configure("p1", enabled=True, recipient=_RECIPIENT)
    assert not worker.enqueue("p1", "session", "another", old_version, "旧内容", "完成")
    assert not worker.enqueue("personal", "session", "another", old_version, "项目内容", "完成")
    with store.connection() as conn:
        assert conn.execute("SELECT user_text FROM memory_worker_turns").fetchone()[0] == ""


# 功能：验证明显的凭证不进入后台来源队列
# 设计：将凭证格式放在字节截断之外，核对入队前检查的是整条输入
def test_credential_turn_is_not_queued(tmp_path: Path) -> None:
    worker = MemoryWorker(
        MemoryStore(tmp_path / "data.db"), None, _RECIPIENT, set[str]().__contains__
    )
    worker.configure("p1", enabled=True, recipient=_RECIPIENT)
    version = worker.snapshot("p1")
    assert version is not None
    text = "长" * 3000 + "\nANTHROPIC_API_KEY=example-credential-placeholder"
    assert not worker.enqueue("p1", "session", "run", version, text, "完成")
    assert worker.status("p1").pending == 0


# 功能：验证重启释放中断的提取和 Dreaming 任务并保留原处理位置
# 设计：预置 SQLite 中进程终止后的运行中状态，重新打开真实工作者并读取数据库
def test_interrupted_tasks_resume_after_restart(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "data.db")
    worker = MemoryWorker(store, None, _RECIPIENT, set[str]().__contains__)
    worker.configure("p1", enabled=True, recipient=_RECIPIENT)
    version = worker.snapshot("p1")
    assert version is not None
    assert worker.enqueue("p1", "session", "run", version, "测试项目决定", "完成")
    with store.connection() as conn:
        conn.execute("UPDATE memory_worker_turns SET extract_status = 'running'")
        conn.execute("UPDATE memory_worker_settings SET dream_running = 1, next_dream_at = 23")
    assert worker.status("p1").running
    recovered = MemoryWorker(store, None, _RECIPIENT, set[str]().__contains__)
    status = recovered.status("p1")
    assert not status.running
    assert status.pending == 1
    assert status.next_dream_at == 23
    with store.connection() as conn:
        assert conn.execute("SELECT dream_done FROM memory_worker_turns").fetchone()[0] == 0
