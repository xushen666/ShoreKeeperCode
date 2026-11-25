from __future__ import annotations

import os
from pathlib import Path

import pytest

from kama_claude.core.retrieval.base import StoreError
from kama_claude.core.retrieval.hybrid import HybridRetriever
from kama_claude.core.storage.sqlite_store import SQLiteStore, add_evidence


# 功能：验证失败导入保留旧文档，成功重导和删除立即撤销旧证据。
# 设计：使用临时项目里的真实 Markdown 文件和解析子进程，直接从活动索引取引用复核。
def test_rag_pipeline_keeps_parse_failure_atomic(tmp_path: Path) -> None:
    from kama_claude.core.rag.pipeline import RAGPipeline

    db = SQLiteStore(tmp_path / "memory.db")
    rag = RAGPipeline(db, HybridRetriever(db, tmp_path / "index"))
    path = tmp_path / "guide.md"
    path.write_text("# Release\n\nCurrent rollout uses canary deployment.\n", encoding="utf-8")
    original = rag.ingest("alpha", path, project_root=tmp_path)
    first = db.keyword_search({"alpha"}, "knowledge", "canary", 5)[0]
    assert first.ref.locator.startswith("Release ·")
    assert rag.resolve({"alpha"}, first.ref) == first
    assert rag.resolve({"beta"}, first.ref) is None

    path.write_bytes(b"\xff\xfe")
    with pytest.raises(StoreError, match="UTF-8"):
        rag.ingest("alpha", path, project_root=tmp_path)
    assert rag.list_documents("alpha") == [original]
    assert rag.resolve({"alpha"}, first.ref) == first

    path.write_text("# Release\n\nCurrent rollout uses blue-green deployment.\n", encoding="utf-8")
    updated = rag.ingest("alpha", path, project_root=tmp_path)
    second = db.keyword_search({"alpha"}, "knowledge", "blue-green", 5)[0]
    assert updated.document_id == original.document_id
    assert updated.revision == original.revision + 1
    assert rag.resolve({"alpha"}, first.ref) is None
    assert rag.resolve({"alpha"}, second.ref) == second

    rag.remove("alpha", updated.document_id, updated.revision)
    assert rag.list_documents("alpha") == []
    assert rag.resolve({"alpha"}, second.ref) is None
    assert path.is_file()


# 功能：验证 RAG 检索及证据回读限制来源类型和授权作用域。
# 设计：在真实 SQLite 和向量索引上保存关键词重叠的资料与记忆，核对返回的来源 ID。
def test_rag_pipeline_search_only_returns_authorized_documents(tmp_path: Path) -> None:
    from kama_claude.core.rag.pipeline import RAGPipeline

    configured_model = os.environ.get("KAMA_EMBEDDING_MODEL")
    if not configured_model:
        pytest.skip("需要 KAMA_EMBEDDING_MODEL 指向本地 Embedding 文件")
    db = SQLiteStore(tmp_path / "memory.db")
    rag = RAGPipeline(db, HybridRetriever(db, tmp_path / "index", Path(configured_model)))
    path = tmp_path / "guide.txt"
    path.write_text("Current rollout uses canary deployment.\n", encoding="utf-8")
    document = rag.ingest("alpha", path, project_root=tmp_path)
    rag.ingest("beta", path, project_root=tmp_path)
    with db.write() as connection:
        add_evidence(
            connection, "alpha", "memory", "note", 1, "用户录入", "decision",
            "Current rollout uses canary deployment.",
        )
    note = db.keyword_search({"alpha"}, "memory", "canary", 5)[0]

    assert rag.resolve({"alpha"}, note.ref) is None
    assert [hit.ref.source_id for hit in rag.search({"alpha"}, "canary")] == [document.document_id]
