from __future__ import annotations

import os
from functools import partial
from pathlib import Path

import numpy as np
import pytest

from shorekeeper.core.retrieval.base import EvidenceHit, EvidenceRef, SourceKind, content_hash
from shorekeeper.core.retrieval.hybrid import HybridRetriever as ContextRetriever
from tests.unit.memory_fixture import DocumentChunk, MemoryStore


# 功能：验证 Chroma 按作用域、证据来源及检索文字过滤向量。
# 设计：使用真实的持久化集合写入相同向量，使结果差异只能来自元数据过滤。
def test_chroma_query_filters_scopes_and_source_kinds(tmp_path: Path) -> None:
    from shorekeeper.core.storage.chroma_store import ChromaStore

    store = MemoryStore(tmp_path / "memory.db")
    index = ChromaStore(tmp_path / "index", partial(store.invalidate_index, None))
    entries: list[tuple[str, str, SourceKind, str]] = [
        ("note", "alpha", "memory", "release checklist"),
        ("theme", "alpha", "representation", "release procedure"),
        ("document", "alpha", "knowledge", "release notes"),
        ("other", "beta", "memory", "release target"),
        ("han", "alpha", "memory", "发布顺序"),
    ]
    batch = [
        (
            item_id,
            EvidenceHit(
                ref=EvidenceRef(
                    source_kind=kind, source_id=item_id, revision=1,
                    locator="第 1 行", content_hash=content_hash(text),
                ),
                text=text, title=item_id, scope=scope,
            ),
        )
        for item_id, scope, kind, text in entries
    ]
    vectors = np.zeros((len(batch), 384), dtype=np.float32)
    vectors[:, 0] = 1
    index.upsert(batch, vectors)
    query = vectors[:1]

    notes = index.query(query, {"alpha"}, ("memory",), has_han=False, limit=10)
    assert notes == [("note", 0.0)]
    themes_and_notes = index.query(
        query, {"alpha"}, ("memory", "representation"), has_han=False, limit=10,
    )
    assert {item_id for item_id, _ in themes_and_notes} == {"note", "theme"}
    assert index.query(query, {"alpha"}, ("memory",), has_han=True, limit=10) == [("han", 0.0)]
    assert index.query(query, {"beta"}, ("memory",), has_han=False, limit=10) == [("other", 0.0)]


# 功能：验证项目没有活动笔记时，文档待索引不会阻塞后台笔记召回。
# 设计：保存真实文档并指定缺失的模型路径，检查检索未触发向量同步。
def test_notes_search_skips_unrelated_pending_index(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.db")
    text = "The release guide is available."
    store.save_document(
        "alpha", tmp_path / "guide.txt", "guide.txt", content_hash(text),
        [DocumentChunk(text=text, locator="第 1 行")],
    )
    retriever = ContextRetriever(store, tmp_path / "index", tmp_path / "missing")

    assert retriever.search_notes({"alpha"}, "release") == []
    assert retriever.index_status("alpha").pending == 1


# 功能：验证后台笔记召回上限为 20 条，在线结果上限保持 5 条。
# 设计：使用真实的本地 Embedding 和 Chroma，构造超过两个上限的同作用域相关笔记。
def test_notes_search_has_independent_limit(tmp_path: Path) -> None:
    configured_model = os.environ.get("SK_EMBEDDING_MODEL")
    if not configured_model:
        pytest.skip("需要 SK_EMBEDDING_MODEL 指向本地 Embedding 文件")
    store = MemoryStore(tmp_path / "memory.db")
    expected = {
        store.save_memory("alpha", f"Release checklist item {number}", "fact").memory_id
        for number in range(21)
    }
    text = "Release checklist instructions."
    store.save_document(
        "alpha", tmp_path / "guide.txt", "guide.txt", content_hash(text),
        [DocumentChunk(text=text, locator="第 1 行")],
    )
    retriever = ContextRetriever(store, tmp_path / "index", Path(configured_model))

    background = retriever.search_notes({"alpha"}, "release checklist", 30)
    assert len(background) == 20
    assert {hit.ref.source_id for hit in background} <= expected
    assert retriever.index_status("alpha").pending == 1
    assert len(retriever.search({"alpha"}, "memory", "release checklist")) == 5
    assert len(retriever.search({"alpha"}, "memory", "release checklist", 30)) == 10
