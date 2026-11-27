from __future__ import annotations

import os
from collections.abc import Collection, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Protocol
from uuid import uuid4

from kama_claude.core.rag.document import DocumentChunk, DocumentRecord, read_document
from kama_claude.core.retrieval.base import EvidenceHit, EvidenceRef, IndexStatus, StoreError
from kama_claude.core.retrieval.hybrid import HybridRetriever, RewriteStrategy
from kama_claude.core.storage.sqlite_store import SQLiteStore, add_evidence, remove_evidence


class DocumentWriter(Protocol):
    # 保存经完整解析的文档和证据片段。
    def save_document(
        self, scope: str, path: Path, path_key: str, digest: str, chunks: Sequence[DocumentChunk],
    ) -> DocumentRecord: ...


# 在文档快照完整解析后才提交活动记录。
def import_document(
    store: DocumentWriter, scope: str, path: Path, project_root: Path | None = None,
) -> DocumentRecord:
    target, digest, chunks = read_document(scope, path, project_root)
    return store.save_document(scope, target, os.path.normcase(str(target)), digest, chunks)


class DocumentStore:
    # 复用活动证据所在的权威数据库。
    def __init__(self, db: SQLiteStore) -> None:
        self._db = db

    # 返回作用域内目前导入的文档。
    def list_documents(self, scope: str) -> list[DocumentRecord]:
        with self._db.connection() as db:
            rows = db.execute(
                "SELECT payload FROM knowledge_documents WHERE scope = ? ORDER BY path", (scope,),
            ).fetchall()
        return [DocumentRecord.model_validate_json(row[0]) for row in rows]

    # 按作用域和来源读取某个文档的邻近上下文章节片段。
    def read_section(
        self, scopes: Collection[str], document_id: str, locator: str = "", *, window: int = 1,
    ) -> list[EvidenceHit]:
        if not scopes:
            return []
        slots = ",".join("?" for _ in scopes)
        with self._db.connection() as db:
            rows = db.execute(
                f"SELECT * FROM active_evidence WHERE source_id = ? AND source_kind = 'knowledge' "
                f"AND scope IN ({slots}) ORDER BY rowid",
                (document_id, *scopes),
            ).fetchall()
        if not rows:
            return []
        from kama_claude.core.storage.sqlite_store import evidence_from_row

        hits = [evidence_from_row(row) for row in rows]
        if not locator:
            return hits[: 1 + 2 * window]
        for idx, hit in enumerate(hits):
            if hit.ref.locator == locator or locator in hit.ref.locator:
                start = max(0, idx - window)
                end = min(len(hits), idx + window + 1)
                return hits[start:end]
        return []

    # 原子替换文档、活动片段及待同步的向量。
    def save_document(
        self, scope: str, path: Path, path_key: str, digest: str, chunks: Sequence[DocumentChunk],
    ) -> DocumentRecord:
        with self._db.write() as db:
            row = db.execute(
                "SELECT payload FROM knowledge_documents WHERE scope = ? AND path = ?",
                (scope, path_key),
            ).fetchone()
            current = DocumentRecord.model_validate_json(row[0]) if row is not None else None
            if current is not None and current.content_hash == digest:
                return current
            if current is None:
                duplicate = db.execute(
                    "SELECT payload FROM knowledge_documents WHERE scope = ? AND digest = ? "
                    "ORDER BY rowid LIMIT 1", (scope, digest),
                ).fetchone()
                if duplicate is not None:
                    return DocumentRecord.model_validate_json(duplicate[0])
            document = DocumentRecord(
                document_id=current.document_id if current else f"document-{uuid4().hex}",
                scope=scope, name=path.name, path=str(path), content_hash=digest,
                revision=current.revision + 1 if current else 1,
                updated_at=datetime.now(UTC).isoformat(), chunk_count=len(chunks),
            )
            db.execute(
                """INSERT INTO knowledge_documents VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET digest = excluded.digest,
                payload = excluded.payload""",
                (document.document_id, scope, path_key, digest, document.model_dump_json()),
            )
            remove_evidence(db, document.document_id)
            for chunk in chunks:
                add_evidence(
                    db, scope, "knowledge", document.document_id, document.revision,
                    chunk.locator, document.name, chunk.text,
                )
            return document

    # 核对当前修订后删除文档及活动片段，保留原始文件。
    def delete_document(self, scope: str, document_id: str, expected_revision: int) -> None:
        with self._db.write() as db:
            row = db.execute(
                "SELECT payload FROM knowledge_documents WHERE scope = ? AND id = ?",
                (scope, document_id),
            ).fetchone()
            if row is None:
                raise StoreError("文档不存在")
            if DocumentRecord.model_validate_json(row[0]).revision != expected_revision:
                raise StoreError("文档修订已变化，请重新读取后删除")
            db.execute("DELETE FROM knowledge_documents WHERE id = ?", (document_id,))
            remove_evidence(db, document_id)


class RAGPipeline:
    # 使用独立文档存储和应用共享的混合检索。
    def __init__(self, db: SQLiteStore, retriever: HybridRetriever) -> None:
        self._documents = DocumentStore(db)
        self._retriever = retriever

    # 列出作用域内导入的文档和当前修订。
    def list_documents(self, scope: str) -> list[DocumentRecord]:
        return self._documents.list_documents(scope)

    # 解析文件并在成功后提交活动修订。
    def ingest(self, scope: str, path: Path, project_root: Path | None = None) -> DocumentRecord:
        return import_document(self._documents, scope, path, project_root)

    # 移除当前文档修订及对应证据。
    def remove(self, scope: str, document_id: str, expected_revision: int) -> None:
        self._documents.delete_document(scope, document_id, expected_revision)

    # 按模式（basic / smart）执行混合检索与重排，返回获授权文档证据。
    def search(
        self,
        scopes: Collection[str],
        query: str,
        *,
        limit: int = 5,
        mode: Literal["basic", "smart"] = "basic",
        rewrite_strategy: RewriteStrategy = "auto",
    ) -> list[EvidenceHit]:
        return self._retriever.search(
            scopes, "knowledge", query, limit, mode=mode, rewrite_strategy=rewrite_strategy,
        )

    # 读取指定文档定位及其邻近上下文片段。
    def read_section(
        self, scopes: Collection[str], document_id: str, locator: str = "", *, window: int = 1,
    ) -> list[EvidenceHit]:
        return self._documents.read_section(scopes, document_id, locator, window=window)

    # 仅回读文档类型的活动引用。
    def resolve(self, scopes: Collection[str], ref: EvidenceRef) -> EvidenceHit | None:
        if ref.source_kind != "knowledge":
            return None
        return self._retriever.resolve(scopes, ref)

    # 从指定作用域的活动记录重建共享向量索引。
    def rebuild_index(self, scope: str) -> IndexStatus:
        return self._retriever.rebuild(scope)
