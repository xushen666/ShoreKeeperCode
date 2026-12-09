from pathlib import Path

import pytest

from shorekeeper.core.access import AccessStore
from shorekeeper.core.evidence import EvidenceError, EvidenceRun
from shorekeeper.core.retrieval.hybrid import HybridRetriever
from tests.unit.memory_fixture import MemoryStore


# 功能：验证模型授权绑定会话、工作区和接收端，撤回后旧运行的授权失效
# 设计：使用同一个实际 SQLite 文件重启授权服务，并分别核对工作区、接收端和版本
def test_access_is_bound_to_session_workspace_and_recipient(tmp_path: Path) -> None:
    path = tmp_path / "data.db"
    store = AccessStore(path)
    grant = store.configure("session-a", "project-a", "endpoint", True, True, True)
    reopened = AccessStore(path)
    assert reopened.read("session-a", "project-a", "endpoint") == grant
    assert grant.scopes == ("project-a", "personal")
    assert not reopened.read("session-a", "project-b", "endpoint").scopes
    assert not reopened.read("session-a", "project-a", "new-endpoint").scopes
    assert not reopened.read("session-b", "project-a", "endpoint").scopes

    reopened.configure("session-a", "project-a", "endpoint", False, False, False)
    assert not reopened.initialize_default("session-a", "project-a", "endpoint").scopes
    replacement = reopened.configure("session-a", "project-a", "endpoint", True, True, True)
    assert replacement.revision > grant.revision


# 功能：验证预加载标明应用来源且只存在于本轮请求，答复引用必须来自有效记录
# 设计：用两个真实 SQLite 连接取得授权和记忆，删除活动修订后再次构造模型请求
def test_preloaded_evidence_is_transient_and_rechecked(tmp_path: Path) -> None:
    path = tmp_path / "data.db"
    memories = MemoryStore(path)
    record = memories.save_memory("project-a", "会议室是紫藤", "preference", important=True)
    access = AccessStore(path)
    grant = access.configure("session-a", "project-a", "endpoint", True, False, True)
    run = EvidenceRun(
        memories, HybridRetriever(memories, tmp_path / "chroma", None), access,
        "session-a", "project-a", "endpoint", grant,
    )
    history = [{"role": "user", "content": "会议室是哪里？"}]
    payload = run.request(history)[0]["content"][-1]["text"]
    assert payload.startswith("[Application-provided memory evidence]\n")
    assert record.text in payload
    assert record.text not in str(history)
    assert run.finish("在紫藤 [1]")[1][0].ref["source_id"] == record.memory_id
    with pytest.raises(EvidenceError, match="无法核验"):
        run.finish("在紫藤 [5]")
    memories.delete_memory("project-a", record.memory_id, record.revision)
    outgoing = str(run.request(history))
    assert "来源已不可用" in outgoing
    assert record.text not in outgoing


# 功能：验证 UTF-8 字节预算只接收完整片段
# 设计：分别保存两条符合存储限制的中文偏好，合成实际模型请求并检查保留数量
def test_preload_budget_counts_bytes_and_keeps_whole_records(tmp_path: Path) -> None:
    path = tmp_path / "data.db"
    memories = MemoryStore(path)
    records = [
        memories.save_memory("project-a", text, "preference", important=True)
        for text in ("甲" * 900, "乙" * 900)
    ]
    access = AccessStore(path)
    grant = access.configure("session-a", "project-a", "endpoint", True, False, True)
    run = EvidenceRun(
        memories, HybridRetriever(memories, tmp_path / "chroma", None), access,
        "session-a", "project-a", "endpoint", grant,
    )
    request = run.request([{"role": "user", "content": "有重要偏好吗？"}])
    payload = request[0]["content"][-1]["text"]
    assert len(payload.encode("utf-8")) <= 4800
    assert sum(record.text in payload for record in records) == 1
    with pytest.raises(EvidenceError, match="无法核验"):
        run.finish("两条偏好 [1] [2]")
