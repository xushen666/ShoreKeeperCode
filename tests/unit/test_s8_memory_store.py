import os
from pathlib import Path
from time import perf_counter

import pytest

from shorekeeper.core.rag.pipeline import import_document
from shorekeeper.core.retrieval.base import IndexUnavailable
from shorekeeper.core.retrieval.embedding import LocalEmbedding
from shorekeeper.core.retrieval.hybrid import HybridRetriever as ContextRetriever
from shorekeeper.core.storage.chroma_store import ChromaStore
from tests.unit.memory_fixture import (
    DocumentChunk,
    MemoryStore,
    MemoryTarget,
    StoreError,
    SuggestionDraft,
    content_hash,
)


# 功能：验证记忆重启后可读，其他项目无法读取，旧引用在更新或删除后失效。
# 设计：用真实 SQLite 和 FTS5，分别验证正文与检索数据中的活动修订。
def test_memory_revision_and_scope(tmp_path: Path) -> None:
    db_path = tmp_path / "memory.db"
    store = MemoryStore(db_path)
    old = store.save_memory("alpha", "部署平台使用 Kubernetes", "decision")
    old_hit = store.keyword_search({"alpha"}, "memory", "部署平台", 5)[0]
    store = MemoryStore(db_path)
    assert store.resolve({"alpha"}, old_hit.ref) == old_hit
    assert store.resolve({"beta"}, old_hit.ref) is None
    assert store.keyword_search({"beta"}, "memory", "Kubernetes", 5) == []
    new = store.save_memory(
        "alpha", "部署使用 Nomad", "decision", memory_id=old.memory_id,
        expected_revision=old.revision,
    )
    assert store.resolve({"alpha"}, old_hit.ref) is None
    new_hit = store.keyword_search({"alpha"}, "memory", "Nomad", 5)[0]
    store.delete_memory("alpha", new.memory_id, new.revision)
    assert store.resolve({"alpha"}, new_hit.ref) is None
    assert store.keyword_search({"alpha"}, "memory", "Nomad", 5) == []


# 功能：验证待审内容不可检索，含过期建议的批量审核整体拒绝。
# 设计：用同一事务确认一项新增和一项过期更新，核对新增没有先行提交。
def test_suggestion_review_is_atomic(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.db")
    current = store.save_memory("alpha", "代理服务端口为 3000", "fact")
    create = SuggestionDraft(operation="create", text="异步重试", reason="用户决定")
    stale = SuggestionDraft(
        operation="update", text="代理服务端口为 3001", reason="用户纠正",
        targets=[MemoryTarget(memory_id=current.memory_id, revision=current.revision)],
    )
    store.add_suggestions("alpha", [create, stale])
    suggestions = store.list_suggestions("alpha")
    assert len(suggestions) == 2
    assert store.keyword_search({"alpha"}, "memory", "异步重试", 5) == []
    store.save_memory(
        "alpha", "代理服务端口为 3002", "fact", memory_id=current.memory_id,
        expected_revision=current.revision,
    )
    with pytest.raises(StoreError, match="修订"):
        store.review_suggestions("alpha", [s.suggestion_id for s in suggestions], True)
    assert len(store.list_suggestions("alpha")) == 2
    assert len(store.list_memories("alpha")) == 1
    create_id = next(s.suggestion_id for s in suggestions if s.operation == "create")
    store.review_suggestion("alpha", create_id, True)
    assert store.keyword_search({"alpha"}, "memory", "异步重试", 5)


# 功能：验证 Markdown 和 TXT 的定位、重复导入和改版失效。
# 设计：用工作区真实文件和无效文件版本，检验解析失败保留活动修订。
def test_document_import_revisions(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    store = MemoryStore(tmp_path / "memory.db")
    md_path = root / "service.md"
    md_path.write_text("# 发布流程\n\n使用 blue-green 部署。\n", encoding="utf-8")
    md = import_document(store, "alpha", Path("service.md"), root)
    assert import_document(store, "alpha", md_path, root) == md
    hit = store.keyword_search({"alpha"}, "knowledge", "blue-green", 5)[0]
    assert hit.title == "service.md"
    assert hit.ref.locator == "发布流程 · 第 1–3 行"
    md_path.write_bytes(b"\xff")
    with pytest.raises(StoreError, match="UTF-8"):
        import_document(store, "alpha", md_path, root)
    assert store.resolve({"alpha"}, hit.ref) == hit
    md_path.write_text("# 发布流程\n\n使用 canary 发布。\n", encoding="utf-8")
    changed = import_document(store, "alpha", md_path, root)
    assert changed.document_id == md.document_id
    assert changed.revision == md.revision + 1
    assert store.resolve({"alpha"}, hit.ref) is None
    txt_path = root / "details.txt"
    txt_path.write_text("retention policy\n30 days\n", encoding="utf-8")
    import_document(store, "alpha", txt_path, root)
    assert store.keyword_search({"alpha"}, "knowledge", "retention", 5)[0].ref.locator == (
        "第 1–2 行"
    )


# 功能：验证项目导入拒绝实际路径越界，个人导入保持可显式共享。
# 设计：导入同一真实文件时使用项目与个人两个作用域，确认授权范围由查询者提供。
def test_document_import_scope(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    path = tmp_path / "private.txt"
    path.write_text("filter validation memo", encoding="utf-8")
    store = MemoryStore(tmp_path / "memory.db")
    with pytest.raises(StoreError, match="项目目录"):
        import_document(store, "alpha", path, root)
    import_document(store, "personal", path)
    assert not store.keyword_search({"alpha"}, "knowledge", "validation", 5)
    assert store.keyword_search({"alpha", "personal"}, "knowledge", "validation", 5)


# 功能：验证 PDF 引用按物理页码定位，并拒绝无文本层的文件。
# 设计：用 pypdf 写入独立三页和空白 PDF，使用与应用相同的真实解析入口。
def test_pdf_uses_physical_page_numbers(tmp_path: Path) -> None:
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    for word in ("bootstrap", "aardvark", "shutdown"):
        page = writer.add_blank_page(width=200, height=200)
        font = DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        })
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
        })
        page[NameObject("/Contents")] = DecodedStreamObject()
        page[NameObject("/Contents")].set_data(f"BT /F1 12 Tf 10 100 Td ({word}) Tj ET".encode())
    pdf_path = tmp_path / "runbook.pdf"
    writer.write(pdf_path)
    store = MemoryStore(tmp_path / "memory.db")
    imported = import_document(store, "personal", pdf_path)
    hit = store.keyword_search({"personal"}, "knowledge", "aardvark", 5)[0]
    assert hit.ref.locator == "第 2 页"
    assert hit.ref.source_id == imported.document_id
    assert hit.text == "aardvark"
    blank = PdfWriter()
    blank.add_blank_page(width=200, height=200)
    blank.write(pdf_path)
    with pytest.raises(StoreError, match="文本层"):
        import_document(store, "personal", pdf_path)
    assert store.resolve({"personal"}, hit.ref) == hit


# 功能：验证缺少模型时可查看已提交的数据与待重建状态。
# 设计：启动真实 Chroma 客户端并指定空模型目录，让失败发生在实际配置入口。
def test_index_failure_preserves_committed_data(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.db")
    memory = store.save_memory("personal", "密码管理使用单独账户", "decision")
    broken_model = tmp_path / "missing"
    (broken_model / "onnx").mkdir(parents=True)
    (broken_model / "onnx" / "model_quantized.onnx").write_bytes(b"incomplete")
    retriever = ContextRetriever(store, tmp_path / "index", broken_model)
    with pytest.raises(IndexUnavailable, match="缺少本地 Embedding 文件"):
        retriever.refresh("personal")
    assert retriever.index_status("personal").pending == 1
    assert store.get_memory("personal", memory.memory_id) == memory
    with pytest.raises(IndexUnavailable, match="索引待重建"):
        retriever.search({"personal"}, "memory", "密码管理")


# 功能：验证跨语言语义召回、范围过滤、旧向量清理及仅重建当前修订。
# 设计：使用固定版本的本地模型与持久化 Chroma，查询与原文不共享关键词。
def test_local_hybrid_search(tmp_path: Path) -> None:
    configured_model = os.environ.get("SK_EMBEDDING_MODEL")
    if not configured_model:
        pytest.skip("需要 SK_EMBEDDING_MODEL 指向本地 Embedding 文件")
    model_dir = Path(configured_model)
    db_path = tmp_path / "memory.db"
    store = MemoryStore(db_path)
    original = store.save_memory("alpha", "每天下午五点备份数据库。", "decision")
    store.save_memory("beta", "Database backups are scheduled at 9 a.m.", "decision")
    store.save_memory("personal", "The maintainer likes hiking.", "preference")
    query = "When should the database be backed up?"
    assert not store.keyword_search({"alpha"}, "memory", query, 5)
    retriever = ContextRetriever(store, tmp_path / "index", model_dir)
    found = retriever.search({"alpha"}, "memory", query)
    assert found[0].ref.source_id == original.memory_id
    assert all(item.scope == "alpha" for item in found)
    assert retriever.index_status("alpha").indexed == 1
    assert retriever.index_status("beta").pending == 1
    restored = ContextRetriever(MemoryStore(db_path), tmp_path / "index", model_dir)
    resolved = restored.resolve({"alpha"}, found[0].ref)
    assert resolved == found[0].model_copy(update={"score": 0.0})
    current = store.save_memory(
        "alpha", "备份数据库改为每天早上九点。", "decision", memory_id=original.memory_id,
        expected_revision=original.revision,
    )
    status = restored.rebuild("alpha")
    assert (status.indexed, status.pending, status.awaiting_delete) == (1, 0, 0)
    assert restored.resolve({"alpha"}, found[0].ref) is None
    updated = restored.search({"alpha"}, "memory", query)[0]
    assert updated.ref.revision == current.revision
    store.delete_memory("alpha", current.memory_id, current.revision)
    restored.refresh("alpha")
    assert restored.resolve({"alpha"}, updated.ref) is None
    assert restored.search({"alpha"}, "memory", query) == []


# 功能：验证旧向量集合升级时会从活动修订生成新索引，并保留原始引用。
# 设计：提前写入真实 v2 向量和 SQLite 索引标记，再从正常刷新入口检索中英文同义内容。
def test_local_refresh_reindexes_v2_vectors(tmp_path: Path) -> None:
    configured_model = os.environ.get("SK_EMBEDDING_MODEL")
    if not configured_model:
        pytest.skip("需要 SK_EMBEDDING_MODEL 指向本地 Embedding 文件")
    model_dir = Path(configured_model)
    store = MemoryStore(tmp_path / "memory.db")
    path = tmp_path / "backup.txt"
    path.write_text("每天下午五点备份数据库。\n", encoding="utf-8")
    document = import_document(store, "personal", path)
    queue, _ = store.index_work("personal", 1)
    vector_id, evidence = queue[0]
    old_text = f"[{evidence.title}] [{evidence.ref.locator}]\n{evidence.text}"
    index_path = tmp_path / "index"
    old = ChromaStore(
        index_path, lambda: store.invalidate_index(None), collection_name="sk-e5-small-761b726-v2",
    )
    old.upsert(queue, LocalEmbedding(model_dir).encode([old_text]), encoded_texts=[old_text])
    store.mark_indexed([vector_id], scope="personal")
    assert store.index_status("personal").pending == 0
    retriever = ContextRetriever(store, index_path, model_dir)
    assert retriever.refresh("personal").indexed == 1

    query = "When should the database be backed up?"
    assert not store.keyword_search({"personal"}, "knowledge", query, 5)
    [hit] = retriever.search({"personal"}, "knowledge", query)
    assert hit.ref.source_id == document.document_id
    assert hit.ref == evidence.ref


# 功能：验证中英文同义查询、术语定位、活动修订和证据不足。
# 设计：为二十条查询标明文档和定位，通过实际向量和关键词检索统计召回率与延迟。
def test_local_retrieval_labeled_queries(tmp_path: Path) -> None:
    configured_model = os.environ.get("SK_EMBEDDING_MODEL")
    if not configured_model:
        pytest.skip("需要 SK_EMBEDDING_MODEL 指向本地 Embedding 文件")
    corpus = {
        "backup": "每天下午五点备份数据库，保留最近七份数据库备份。",
        "release": "Service releases use blue-green deployment. Roll back to the old pool on failure.",
        "retention": "审计记录保留 180 天。AuditTrail 原始文件不可修改。",
        "limits": "Requests to the payment gateway time out after 1200 milliseconds.",
        "cache": "应用用 Redis 保存登录会话，缓存键以 user-session 开头。",
        "index": "Full document indexing uses PostgreSQL GIN. The index is rebuilt on Mondays.",
        "rotation": "生产访问令牌每月轮换，旧 token 在两小时内撤销。",
        "metrics": "The latency dashboard uses p95 and p99 percentiles in milliseconds.",
        "freeze": "财务结算日期为每月最后一个工作日。冻结日禁止写入总账。",
        "pager": "On-call notifications are sent to the pager during overnight hours.",
    }
    cases = [
        ("数据库什么时候备份", "backup"),
        ("When should the database be backed up?", "backup"),
        ("blue-green", "release"),
        ("服务上线失败如何恢复旧版本", "release"),
        ("AuditTrail", "retention"),
        ("How long are audit logs kept?", "retention"),
        ("payment gateway timeout", "limits"),
        ("支付接口等待多久结束", "limits"),
        ("user-session", "cache"),
        ("Where are login sessions cached?", "cache"),
        ("PostgreSQL GIN", "index"),
        ("全文索引在哪天重新建立", "index"),
        ("旧 token 撤销", "rotation"),
        ("How frequently are access credentials rotated?", "rotation"),
        ("p99", "metrics"),
        ("延迟指标使用什么百分位数", "metrics"),
        ("总账冻结", "freeze"),
        ("on-call pager", "pager"),
        ("mangosteen orchid pollination", None),
        ("海豚如何睡觉", None),
    ]
    store = MemoryStore(tmp_path / "memory.db")
    index = ContextRetriever(store, tmp_path / "index", Path(configured_model))
    expected_refs = {}
    for title, text in corpus.items():
        path = tmp_path / f"{title}.txt"
        locator = "第 1 行"
        record = store.save_document(
            "personal", path, str(path), content_hash(text),
            [DocumentChunk(text=text, locator=locator)],
        )
        expected_refs[title] = (record.document_id, record.revision, locator)
    revised = "Requests to the payment gateway time out after 800 milliseconds."
    path = tmp_path / "limits.txt"
    updated = store.save_document(
        "personal", path, str(path), content_hash(revised),
        [DocumentChunk(text=revised, locator="第 2 行")],
    )
    expected_refs["limits"] = (updated.document_id, updated.revision, "第 2 行")
    index.refresh("personal")
    missed = []
    unrelated = []
    answered = 0
    correct = 0
    elapsed = []
    for query, expected in cases:
        start = perf_counter()
        hits = index.search({"personal"}, "knowledge", query)
        elapsed.append(perf_counter() - start)
        actual = {(h.ref.source_id, h.ref.revision, h.ref.locator) for h in hits}
        if expected is None:
            if actual:
                unrelated.append((query, [hit.title for hit in hits]))
            continue
        answered += 1
        if expected_refs[expected] in actual:
            correct += 1
        else:
            missed.append(query)
    print(
        f"Recall@5（含定位核对）{correct}/{answered}，"
        f"平均查询耗时 {sum(elapsed) * 1000 / len(elapsed):.1f} ms，验证查询 {len(cases)} 条"
    )
    if missed:
        print("未召回标注片段的查询", missed)
    assert not unrelated
    assert correct >= 16, missed
