from __future__ import annotations

import re
import sqlite3
from collections.abc import Collection, Iterator, Sequence
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Literal, Self
from uuid import uuid4

from pydantic import BaseModel, Field, model_validator

MemoryCategory = Literal["fact", "decision", "preference", "experience"]
SourceKind = Literal["memory", "knowledge"]
SuggestionOperation = Literal["create", "update", "disable", "merge", "theme"]
_MAX_MEMORY_BYTES = 4_096
_CJK = r"\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U000323af"
_WORDS = re.compile(rf"[{_CJK}]+|[^\W_{_CJK}]+")
_IS_CJK = re.compile(rf"[{_CJK}]")
_STOP_WORDS = {"a", "an", "and", "are", "at", "do", "for", "how", "is", "of", "on", "or",
               "the", "to", "use", "was", "what", "when", "where", "which", "who", "with"}


class StoreError(ValueError):
    pass


# 计算文本的稳定来源指纹。
def content_hash(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


# 将汉字和词项转换为可供 unicode61 索引和查询的序列。
def _keywords(text: str, *, query: bool = False) -> list[str]:
    terms = []
    for word in _WORDS.findall(text.casefold()):
        if _IS_CJK.match(word):
            if not query or len(word) == 1:
                terms.extend(word)
            terms.extend(word[i:i + 2] for i in range(len(word) - 1))
        elif not query or word not in _STOP_WORDS:
            terms.append(word)
    return terms


class MemorySource(BaseModel):
    session_id: str | None = None
    run_id: str | None = None
    text: str = ""
    content_hash: str = ""
    locator: str = "用户录入"

    @model_validator(mode="after")
    # 核对来源快照大小和指纹，便于历史压缩后的查证。
    def _validate_snapshot(self) -> Self:
        if len(self.text.encode("utf-8")) > _MAX_MEMORY_BYTES:
            raise ValueError("记忆来源超过 4 KiB")
        digest = content_hash(self.text)
        if self.content_hash and self.content_hash != digest:
            raise ValueError("记忆来源指纹不符")
        self.content_hash = digest
        return self


class MemoryRecord(BaseModel):
    memory_id: str
    scope: str
    text: str
    category: MemoryCategory
    status: Literal["active", "disabled"] = "active"
    revision: int
    updated_at: str
    important: bool = False
    sources: list[MemorySource] = Field(default_factory=list)


class MemoryTarget(BaseModel):
    memory_id: str
    revision: int = Field(ge=1)


class SuggestionDraft(BaseModel):
    operation: SuggestionOperation
    text: str = ""
    category: MemoryCategory = "fact"
    reason: str = Field(min_length=1, max_length=1000)
    sources: list[MemorySource] = Field(default_factory=list, max_length=20)
    targets: list[MemoryTarget] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    # 校验建议操作包含足够且唯一的目标和正文。
    def _validate_operation(self) -> Self:
        count = len(self.targets)
        if len({target.memory_id for target in self.targets}) != count:
            raise ValueError("建议目标重复")
        if self.operation == "create" and count:
            raise ValueError("新增建议不能包含目标修订")
        if self.operation in {"update", "disable"} and count != 1:
            raise ValueError("更新和停用建议需要一个目标修订")
        if self.operation == "merge" and count < 2:
            raise ValueError("合并建议至少需要两个目标修订")
        if self.operation == "disable":
            if self.text.strip():
                raise ValueError("停用建议不使用新正文")
        else:
            self.text = _checked_text(self.text)
        return self


class SuggestionRecord(SuggestionDraft):
    suggestion_id: str
    scope: str
    current: list[MemoryRecord] = Field(default_factory=list)


class DocumentRecord(BaseModel):
    document_id: str
    scope: str
    name: str
    path: str
    content_hash: str
    revision: int
    updated_at: str
    chunk_count: int


class DocumentChunk(BaseModel):
    text: str
    locator: str


class EvidenceRef(BaseModel, frozen=True):
    source_kind: SourceKind
    source_id: str
    revision: int
    locator: str
    content_hash: str


class EvidenceHit(BaseModel):
    ref: EvidenceRef
    text: str
    title: str
    scope: str


class IndexStatus(BaseModel):
    pending: int
    indexed: int
    awaiting_delete: int


_SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    body_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS memory_scope ON memories(scope, status, updated_at);
CREATE INDEX IF NOT EXISTS memory_hash ON memories(scope, body_hash, status);
CREATE TABLE IF NOT EXISTS memory_suggestions (
    id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    digest TEXT NOT NULL,
    payload TEXT NOT NULL,
    UNIQUE(scope, digest)
);
CREATE TABLE IF NOT EXISTS reviewed_suggestions (
    scope TEXT NOT NULL,
    digest TEXT NOT NULL,
    PRIMARY KEY(scope, digest)
);
CREATE TABLE IF NOT EXISTS knowledge_documents (
    id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    path TEXT NOT NULL,
    digest TEXT NOT NULL,
    payload TEXT NOT NULL,
    UNIQUE(scope, path)
);
CREATE INDEX IF NOT EXISTS knowledge_hash ON knowledge_documents(scope, digest);
CREATE TABLE IF NOT EXISTS active_evidence (
    vector_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    scope TEXT NOT NULL,
    revision INTEGER NOT NULL,
    locator TEXT NOT NULL,
    digest TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    indexed INTEGER NOT NULL DEFAULT 0,
    UNIQUE(source_id, revision, locator)
);
CREATE INDEX IF NOT EXISTS evidence_scope ON active_evidence(scope, source_kind, indexed);
CREATE VIRTUAL TABLE IF NOT EXISTS evidence_fts USING fts5(words, tokenize = 'unicode61');
CREATE TABLE IF NOT EXISTS vector_removals (id TEXT PRIMARY KEY, scope TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS vector_removal_scope ON vector_removals(scope);
"""


# 规范化并检查单条记忆正文。
def _checked_text(text: str) -> str:
    text = text.strip()
    if not text or len(text.encode("utf-8")) > _MAX_MEMORY_BYTES:
        raise StoreError("记忆正文需要在 1 字节至 4 KiB 之间")
    return text


# 将活动证据数据库行还原为带引用的正文。
def _evidence(row: sqlite3.Row) -> EvidenceHit:
    return EvidenceHit(
        ref=EvidenceRef(
            source_kind=row["source_kind"], source_id=row["source_id"],
            revision=row["revision"], locator=row["locator"], content_hash=row["digest"],
        ),
        text=row["body"], title=row["title"], scope=row["scope"],
    )


# 删除旧证据及其关键词索引，并登记向量清理任务。
def _remove_evidence(db: sqlite3.Connection, source_id: str) -> None:
    db.execute(
        "INSERT OR IGNORE INTO vector_removals SELECT vector_id, scope "
        "FROM active_evidence WHERE source_id = ?", (source_id,),
    )
    db.execute(
        "DELETE FROM evidence_fts WHERE rowid IN "
        "(SELECT rowid FROM active_evidence WHERE source_id = ?)", (source_id,),
    )
    db.execute("DELETE FROM active_evidence WHERE source_id = ?", (source_id,))


# 写入活动证据和关键词索引，同步登记需要写入的向量。
def _add_evidence(
    db: sqlite3.Connection, scope: str, kind: SourceKind, source_id: str, revision: int,
    locator: str, title: str, text: str,
) -> None:
    vector_id = f"{source_id}:{revision}:{content_hash(locator)}"
    cursor = db.execute(
        """INSERT INTO active_evidence
        (vector_id, source_id, source_kind, scope, revision, locator, digest, title, body)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (vector_id, source_id, kind, scope, revision, locator, content_hash(text), title, text),
    )
    db.execute(
        "INSERT INTO evidence_fts(rowid, words) VALUES (?, ?)",
        (cursor.lastrowid, " ".join(_keywords(f"{title} {locator} {text}"))),
    )


# 读取指定作用域内的活动或停用记忆。
def _get_memory(db: sqlite3.Connection, scope: str, memory_id: str) -> MemoryRecord:
    row = db.execute(
        "SELECT payload FROM memories WHERE scope = ? AND id = ?", (scope, memory_id),
    ).fetchone()
    if row is None:
        raise StoreError("记忆不存在")
    return MemoryRecord.model_validate_json(row[0])


# 更新记忆与活动证据，旧向量在事务提交后清理。
def _put_memory(db: sqlite3.Connection, record: MemoryRecord) -> None:
    db.execute(
        """INSERT INTO memories(id, scope, body_hash, status, updated_at, payload)
        VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET
        body_hash = excluded.body_hash, status = excluded.status,
        updated_at = excluded.updated_at, payload = excluded.payload""",
        (record.memory_id, record.scope, content_hash(record.text), record.status,
         record.updated_at, record.model_dump_json()),
    )
    _remove_evidence(db, record.memory_id)
    if record.status == "active":
        _add_evidence(
            db, record.scope, "memory", record.memory_id, record.revision, "记忆正文",
            record.category, record.text,
        )


# 保存手写或经审核的活动记忆，完全重复的新增内容复用已有记录。
def _save_memory(
    db: sqlite3.Connection, scope: str, text: str, category: MemoryCategory,
    sources: list[MemorySource], existing: MemoryRecord | None, important: bool,
) -> MemoryRecord:
    text = _checked_text(text)
    if existing is None:
        row = db.execute(
            "SELECT payload FROM memories WHERE scope = ? AND body_hash = ? AND status = 'active'",
            (scope, content_hash(text)),
        ).fetchone()
        if row is not None:
            return MemoryRecord.model_validate_json(row[0])
    record = MemoryRecord(
        memory_id=existing.memory_id if existing else f"memory-{uuid4().hex}",
        scope=scope, text=text, category=category, important=important,
        revision=(existing.revision + 1) if existing else 1,
        updated_at=datetime.now(UTC).isoformat(), sources=sources or [MemorySource()],
    )
    _put_memory(db, record)
    return record


# 确认建议目标仍属于当前范围并保持相同的活动修订。
def _targets(
    db: sqlite3.Connection, scope: str, suggestion: SuggestionDraft,
) -> list[MemoryRecord]:
    targets = []
    for target in suggestion.targets:
        record = _get_memory(db, scope, target.memory_id)
        if record.revision != target.revision or record.status != "active":
            raise StoreError("记忆修订已变化，请重新审核建议")
        targets.append(record)
    return targets


# 按已经审核的建议停用、更新或发布记忆。
def _accept(
    db: sqlite3.Connection, scope: str, suggestion: SuggestionDraft, edited: str | None,
) -> MemoryRecord | None:
    targets = _targets(db, scope, suggestion)
    if suggestion.operation == "disable" and edited is not None:
        raise StoreError("停用建议无正文可编辑")
    retired = targets if suggestion.operation == "disable" else targets[1:]
    if suggestion.operation in {"disable", "merge"}:
        for record in retired:
            record.status = "disabled"
            record.revision += 1
            record.updated_at = datetime.now(UTC).isoformat()
            _put_memory(db, record)
    if suggestion.operation == "disable":
        return targets[0]
    prior = targets[0] if suggestion.operation in {"merge", "update"} else None
    return _save_memory(
        db, scope, suggestion.text if edited is None else edited, suggestion.category,
        suggestion.sources, prior, bool(prior and prior.important),
    )


class MemoryStore:
    # 创建 SQLite 活动数据、独立待审记录及关键词索引。
    def __init__(self, path: Path) -> None:
        self._path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(_SCHEMA)

    @contextmanager
    # 提供独立连接，支持后台批次与进度使用同一事务提交。
    def connection(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self._path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("PRAGMA secure_delete = ON")
            yield db

    @contextmanager
    # 在读取修订前取得写事务，防止两个调用同时采用旧修订。
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    # 查询指定范围内的记忆，按最后修改时间排列。
    def list_memories(
        self, scope: str, *, active_only: bool = False, limit: int | None = None,
    ) -> list[MemoryRecord]:
        with self.connection() as db:
            rows = db.execute(
                "SELECT payload FROM memories WHERE scope = ? AND (? = 0 OR status = 'active') "
                "ORDER BY updated_at DESC, id LIMIT ?",
                (scope, active_only, -1 if limit is None else limit),
            ).fetchall()
        return [MemoryRecord.model_validate_json(row[0]) for row in rows]

    # 查看指定范围内的一条记忆和来源快照。
    def get_memory(self, scope: str, memory_id: str) -> MemoryRecord:
        with self.connection() as db:
            return _get_memory(db, scope, memory_id)

    # 手动发布记忆，也可按当前修订编辑已有记录。
    def save_memory(
        self, scope: str, text: str, category: MemoryCategory, *, memory_id: str | None = None,
        expected_revision: int | None = None, important: bool = False,
        sources: Sequence[MemorySource] | None = None,
    ) -> MemoryRecord:
        with self._write() as db:
            existing = _get_memory(db, scope, memory_id) if memory_id else None
            if existing is not None and existing.revision != expected_revision:
                raise StoreError("记忆修订已变化，请重新读取后编辑")
            snapshots = existing.sources if existing else []
            if sources is not None:
                snapshots = list(sources)
            return _save_memory(db, scope, text, category, snapshots, existing, important)

    # 删除记忆正文、来源及引用该记忆的待审建议。
    def delete_memory(self, scope: str, memory_id: str, expected_revision: int) -> None:
        with self._write() as db:
            record = _get_memory(db, scope, memory_id)
            if record.revision != expected_revision:
                raise StoreError("记忆修订已变化，请重新读取后删除")
            db.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
            _remove_evidence(db, memory_id)
            db.execute(
                """DELETE FROM memory_suggestions WHERE scope = ? AND EXISTS (
                SELECT 1 FROM json_each(payload, '$.targets')
                WHERE json_extract(value, '$.memory_id') = ?)""", (scope, memory_id),
            )

    # 把经过作用域校验的草稿登记在待审区，复用内容完全相同的草稿。
    def add_suggestions(
        self, scope: str, suggestions: Sequence[SuggestionDraft], *,
        connection: sqlite3.Connection | None = None,
    ) -> list[str]:
        if connection is None:
            with self._write() as db:
                return self.add_suggestions(scope, suggestions, connection=db)
        added = []
        for draft in suggestions:
            _targets(connection, scope, draft)
            if draft.operation in {"create", "theme"} and connection.execute(
                "SELECT 1 FROM memories WHERE scope = ? AND body_hash = ? AND status = 'active'",
                (scope, content_hash(draft.text)),
            ).fetchone():
                continue
            payload = draft.model_dump_json()
            digest = content_hash(payload)
            suggestion_id = f"suggestion-{uuid4().hex}"
            row = connection.execute(
                """INSERT OR IGNORE INTO memory_suggestions(id, scope, digest, payload)
                SELECT ?, ?, ?, ? WHERE NOT EXISTS (
                SELECT 1 FROM reviewed_suggestions WHERE scope = ? AND digest = ?)""",
                (suggestion_id, scope, digest, payload, scope, digest),
            )
            if row.rowcount:
                added.append(suggestion_id)
        return added

    # 展示待审建议与审核时可核对的当前目标记录。
    def list_suggestions(self, scope: str) -> list[SuggestionRecord]:
        with self.connection() as db:
            db.execute("BEGIN")
            rows = db.execute(
                "SELECT id, payload FROM memory_suggestions WHERE scope = ? ORDER BY rowid",
                (scope,),
            ).fetchall()
            suggestions = []
            for row in rows:
                draft = SuggestionDraft.model_validate_json(row["payload"])
                current = [_get_memory(db, scope, target.memory_id) for target in draft.targets]
                suggestions.append(
                    SuggestionRecord(
                        suggestion_id=row["id"], scope=scope, current=current, **draft.model_dump(),
                    )
                )
            return suggestions

    # 在一个事务中审核一批建议，任一过期修订使整批保持待审。
    def review_suggestions(
        self, scope: str, ids: Sequence[str], accept: bool, *, text: str | None = None,
    ) -> list[MemoryRecord]:
        if text is not None and (len(ids) != 1 or not accept):
            raise StoreError("只能编辑一项待确认建议")
        if len(set(ids)) != len(ids):
            raise StoreError("审核批次包含重复建议")
        results: list[MemoryRecord] = []
        with self._write() as db:
            for suggestion_id in ids:
                row = db.execute(
                    "SELECT * FROM memory_suggestions WHERE scope = ? AND id = ?",
                    (scope, suggestion_id),
                ).fetchone()
                if row is None:
                    raise StoreError("待审建议不存在")
                if accept:
                    draft = SuggestionDraft.model_validate_json(row["payload"])
                    result = _accept(db, scope, draft, text)
                    if result is not None:
                        results.append(result)
                db.execute("INSERT INTO reviewed_suggestions VALUES (?, ?)", (scope, row["digest"]))
                db.execute("DELETE FROM memory_suggestions WHERE id = ?", (suggestion_id,))
        return results

    # 处理一项建议的确认、编辑或拒绝。
    def review_suggestion(
        self, scope: str, suggestion_id: str, accept: bool, *, text: str | None = None,
    ) -> MemoryRecord | None:
        results = self.review_suggestions(scope, [suggestion_id], accept, text=text)
        return results[0] if results else None

    # 返回作用域内目前导入的文档版本。
    def list_documents(self, scope: str) -> list[DocumentRecord]:
        with self.connection() as db:
            rows = db.execute(
                "SELECT payload FROM knowledge_documents WHERE scope = ? ORDER BY path", (scope,),
            ).fetchall()
        return [DocumentRecord.model_validate_json(row[0]) for row in rows]

    # 用已经完整解析的文本原子替换文档活动版本。
    def save_document(
        self, scope: str, path: Path, path_key: str, digest: str, chunks: Sequence[DocumentChunk],
    ) -> DocumentRecord:
        with self._write() as db:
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
            _remove_evidence(db, document.document_id)
            for chunk in chunks:
                _add_evidence(
                    db, scope, "knowledge", document.document_id, document.revision,
                    chunk.locator, document.name, chunk.text,
                )
            return document

    # 删除文档及活动片段，原始文件由用户保留。
    def delete_document(self, scope: str, document_id: str, expected_revision: int) -> None:
        with self._write() as db:
            row = db.execute(
                "SELECT payload FROM knowledge_documents WHERE scope = ? AND id = ?",
                (scope, document_id),
            ).fetchone()
            if row is None:
                raise StoreError("文档不存在")
            if DocumentRecord.model_validate_json(row[0]).revision != expected_revision:
                raise StoreError("文档修订已变化，请重新读取后删除")
            db.execute("DELETE FROM knowledge_documents WHERE id = ?", (document_id,))
            _remove_evidence(db, document_id)

    # 对授权范围执行 FTS5 检索，结果绑定来源活动修订。
    def keyword_search(
        self, scopes: Collection[str], source_kind: SourceKind, query: str, limit: int,
    ) -> list[EvidenceHit]:
        terms = list(dict.fromkeys(_keywords(query, query=True)))[:128]
        if not terms or not scopes:
            return []
        placeholders = ",".join("?" for _ in scopes)
        match = " OR ".join(f'"{term}"' for term in terms)
        with self.connection() as db:
            rows = db.execute(
                "SELECT e.* FROM evidence_fts f JOIN active_evidence e ON f.rowid = e.rowid "
                f"WHERE evidence_fts MATCH ? AND e.source_kind = ? AND e.scope IN ({placeholders}) "
                "ORDER BY bm25(evidence_fts), e.vector_id LIMIT ?",
                (match, source_kind, *scopes, limit),
            ).fetchall()
        return [_evidence(row) for row in rows]

    # 复核指定证据的范围、活动状态、修订、定位和内容指纹。
    def resolve(self, scopes: Collection[str], ref: EvidenceRef) -> EvidenceHit | None:
        if not scopes:
            return None
        placeholders = ",".join("?" for _ in scopes)
        with self.connection() as db:
            row = db.execute(
                "SELECT * FROM active_evidence "
                "WHERE source_id = ? AND revision = ? AND locator = ? AND source_kind = ? "
                f"AND digest = ? AND scope IN ({placeholders})",
                (ref.source_id, ref.revision, ref.locator, ref.source_kind, ref.content_hash,
                 *scopes),
            ).fetchone()
        if row is None or content_hash(row["body"]) != ref.content_hash:
            return None
        return _evidence(row)

    # 只返回明确标记的重要偏好，以供可选预加载使用。
    def important(self, scopes: Collection[str]) -> list[EvidenceHit]:
        if not scopes:
            return []
        placeholders = ",".join("?" for _ in scopes)
        with self.connection() as db:
            rows = db.execute(
                "SELECT e.* FROM active_evidence e JOIN memories m ON e.source_id = m.id "
                f"WHERE e.scope IN ({placeholders}) AND e.title = 'preference' "
                "AND json_extract(m.payload, '$.important') = 1 ORDER BY m.updated_at DESC, m.id "
                "LIMIT 3", tuple(scopes),
            ).fetchall()
        return [_evidence(row) for row in rows]

    # 从结构化正文复核向量索引返回的 ID，清除跨范围或已失效的结果。
    def vector_hits(
        self, scopes: Collection[str], kind: SourceKind, vector_ids: Sequence[str],
    ) -> dict[str, EvidenceHit]:
        if not scopes or not vector_ids:
            return {}
        id_slots = ",".join("?" for _ in vector_ids)
        scope_slots = ",".join("?" for _ in scopes)
        with self.connection() as db:
            rows = db.execute(
                f"SELECT * FROM active_evidence WHERE vector_id IN ({id_slots}) "
                f"AND source_kind = ? AND scope IN ({scope_slots})", (*vector_ids, kind, *scopes),
            ).fetchall()
        return {
            row["vector_id"]: _evidence(row) for row in rows
            if content_hash(row["body"]) == row["digest"]
        }

    # 读取待插入和待清理的向量批次，正文以当前活动记录为准。
    def index_work(
        self, scope: str, limit: int,
    ) -> tuple[list[tuple[str, EvidenceHit]], list[str]]:
        with self.connection() as db:
            rows = db.execute(
                "SELECT * FROM active_evidence WHERE scope = ? AND indexed = 0 "
                "ORDER BY vector_id LIMIT ?", (scope, limit),
            ).fetchall()
            removed = db.execute(
                "SELECT id FROM vector_removals WHERE scope = ? ORDER BY id LIMIT ?",
                (scope, limit),
            ).fetchall()
        return [(row["vector_id"], _evidence(row)) for row in rows], [row[0] for row in removed]

    # 仅将确实写入的活动版本标为已索引。
    def mark_indexed(self, vector_ids: Sequence[str]) -> None:
        with self._write() as db:
            db.executemany(
                "UPDATE active_evidence SET indexed = 1 WHERE vector_id = ?",
                ((vector_id,) for vector_id in vector_ids),
            )

    # 完成已经从 Chroma 中删除的向量清理记录。
    def mark_removed(self, vector_ids: Sequence[str]) -> None:
        with self._write() as db:
            db.executemany("DELETE FROM vector_removals WHERE id = ?", ((v,) for v in vector_ids))

    # 标记该作用域需要按当前活动证据重建。
    def invalidate_index(self, scope: str | None) -> None:
        with self._write() as db:
            db.execute(
                "UPDATE active_evidence SET indexed = 0 WHERE ? IS NULL OR scope = ?",
                (scope, scope),
            )

    # 展示指定作用域的向量同步状态。
    def index_status(self, scope: str) -> IndexStatus:
        with self.connection() as db:
            pending, indexed = db.execute(
                "SELECT count(*) - coalesce(sum(indexed), 0), coalesce(sum(indexed), 0) "
                "FROM active_evidence WHERE scope = ?", (scope,),
            ).fetchone()
            awaiting_delete = db.execute(
                "SELECT count(*) FROM vector_removals WHERE scope = ?", (scope,),
            ).fetchone()[0]
        return IndexStatus(pending=pending, indexed=indexed, awaiting_delete=awaiting_delete)
