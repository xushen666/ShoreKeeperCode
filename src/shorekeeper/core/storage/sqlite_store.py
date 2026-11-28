import re
import sqlite3
from collections.abc import Collection, Iterator, Sequence
from contextlib import closing, contextmanager
from pathlib import Path

from shorekeeper.core.retrieval.base import (
    EvidenceHit,
    EvidenceRef,
    IndexStatus,
    SourceKind,
    SourceKinds,
    StoreError,
    content_hash,
)

_CJK = r"\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U000323af"
_WORDS = re.compile(rf"[{_CJK}]+|[^\W_{_CJK}]+")
_IS_CJK = re.compile(rf"[{_CJK}]")
_STOP_WORDS = {"a", "an", "and", "are", "at", "do", "for", "how", "is", "of", "on", "or",
               "the", "to", "use", "was", "what", "when", "where", "which", "who", "with"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY, scope TEXT NOT NULL, body_hash TEXT NOT NULL,
    status TEXT NOT NULL, updated_at TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS memory_scope ON memories(scope, status, updated_at);
CREATE INDEX IF NOT EXISTS memory_hash ON memories(scope, body_hash, status);
CREATE TABLE IF NOT EXISTS memory_suggestions (
    id TEXT PRIMARY KEY, scope TEXT NOT NULL, digest TEXT NOT NULL, payload TEXT NOT NULL,
    UNIQUE(scope, digest)
);
CREATE TABLE IF NOT EXISTS reviewed_suggestions (
    scope TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(scope, digest)
);
CREATE TABLE IF NOT EXISTS knowledge_documents (
    id TEXT PRIMARY KEY, scope TEXT NOT NULL, path TEXT NOT NULL, digest TEXT NOT NULL,
    payload TEXT NOT NULL, UNIQUE(scope, path)
);
CREATE INDEX IF NOT EXISTS knowledge_hash ON knowledge_documents(scope, digest);
CREATE TABLE IF NOT EXISTS active_evidence (
    vector_id TEXT PRIMARY KEY, source_id TEXT NOT NULL, source_kind TEXT NOT NULL,
    scope TEXT NOT NULL, revision INTEGER NOT NULL, locator TEXT NOT NULL,
    digest TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL,
    indexed INTEGER NOT NULL DEFAULT 0, UNIQUE(source_id, revision, locator)
);
CREATE INDEX IF NOT EXISTS evidence_scope ON active_evidence(scope, source_kind, indexed);
CREATE VIRTUAL TABLE IF NOT EXISTS evidence_fts USING fts5(words, tokenize = 'unicode61');
CREATE TABLE IF NOT EXISTS vector_removals (id TEXT PRIMARY KEY, scope TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS vector_removal_scope ON vector_removals(scope);
CREATE TABLE IF NOT EXISTS memory_representations (
    id TEXT PRIMARY KEY, scope TEXT NOT NULL, status TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS representation_scope ON memory_representations(scope, status);
CREATE TABLE IF NOT EXISTS memory_representation_sources (
    representation_id TEXT NOT NULL REFERENCES memory_representations(id) ON DELETE CASCADE,
    memory_id TEXT NOT NULL, revision INTEGER NOT NULL, digest TEXT NOT NULL,
    PRIMARY KEY(representation_id, memory_id)
);
CREATE INDEX IF NOT EXISTS representation_source ON memory_representation_sources(memory_id);
"""

_EXT_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_profiles (
    scope TEXT NOT NULL,
    profile_key TEXT NOT NULL,
    value_json TEXT NOT NULL,
    revision INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(scope, profile_key)
);
CREATE TABLE IF NOT EXISTS memory_episodes (
    id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    session_id TEXT,
    run_id TEXT,
    status TEXT NOT NULL,
    importance REAL NOT NULL,
    access_count INTEGER NOT NULL DEFAULT 0,
    last_accessed_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS episode_scope ON memory_episodes(scope, status, created_at);
CREATE TABLE IF NOT EXISTS memory_procedural_rules (
    id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    status TEXT NOT NULL,
    priority REAL NOT NULL,
    revision INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS procedural_scope ON memory_procedural_rules(scope, status, priority);
CREATE TABLE IF NOT EXISTS memory_meta (
    memory_id TEXT PRIMARY KEY,
    importance REAL NOT NULL DEFAULT 0.5,
    access_count INTEGER NOT NULL DEFAULT 0,
    last_accessed_at TEXT NOT NULL,
    valid_until TEXT
);
CREATE TABLE IF NOT EXISTS memory_audit_log (
    audit_id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    target_type TEXT NOT NULL,
    target_id TEXT NOT NULL,
    action TEXT NOT NULL,
    previous_payload TEXT,
    new_payload TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_scope ON memory_audit_log(scope, created_at);
CREATE TABLE IF NOT EXISTS memory_stale_queue (
    representation_id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    queued_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS stale_queue_scope ON memory_stale_queue(scope, queued_at);
"""


# 将汉字和词项转换为 unicode61 索引及查询词项。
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


# 将活动证据行还原为带引用的正文。
def evidence_from_row(row: sqlite3.Row) -> EvidenceHit:
    return EvidenceHit(
        ref=EvidenceRef(
            source_kind=row["source_kind"], source_id=row["source_id"],
            revision=row["revision"], locator=row["locator"], content_hash=row["digest"],
        ),
        text=row["body"], title=row["title"], scope=row["scope"],
    )


# 移除旧证据和 FTS5 项并登记向量清理任务。
def remove_evidence(db: sqlite3.Connection, source_id: str) -> None:
    db.execute(
        "INSERT OR IGNORE INTO vector_removals SELECT vector_id, scope "
        "FROM active_evidence WHERE source_id = ?", (source_id,),
    )
    db.execute(
        "DELETE FROM evidence_fts WHERE rowid IN "
        "(SELECT rowid FROM active_evidence WHERE source_id = ?)", (source_id,),
    )
    db.execute("DELETE FROM active_evidence WHERE source_id = ?", (source_id,))


# 写入权威证据及关键词，登记待写入的向量。
def add_evidence(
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


class SQLiteStore:
    # 以一个 SQLite 事务初始化或升级基础表与扩展记忆表。
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.execute("PRAGMA journal_mode = WAL")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > 1:
                raise StoreError(f"不支持的知识库数据库版本 {version}")
            if version == 0:
                db.executescript(
                    f"BEGIN IMMEDIATE;\n{_SCHEMA}\n{_EXT_SCHEMA}\nPRAGMA user_version = 1;\nCOMMIT;"
                )
            else:
                db.executescript(f"BEGIN IMMEDIATE;\n{_EXT_SCHEMA}\nCOMMIT;")

    @contextmanager
    # 为每个调用提供独立连接，并在异常时回滚当前事务。
    def connection(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("PRAGMA secure_delete = ON")
            yield db

    @contextmanager
    # 在读取预期修订前取得写事务。
    def write(self) -> Iterator[sqlite3.Connection]:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    # 对授权作用域和指定来源类型执行 FTS5 检索，优先精确组合匹配再回退宽泛词项。
    def keyword_search(
        self, scopes: Collection[str], source_kind: SourceKinds, query: str, limit: int,
    ) -> list[EvidenceHit]:
        terms = list(dict.fromkeys(_keywords(query, query=True)))[:128]
        kinds = (source_kind,) if isinstance(source_kind, str) else source_kind
        if not terms or not scopes or not kinds:
            return []
        scope_slots = ",".join("?" for _ in scopes)
        kind_slots = ",".join("?" for _ in kinds)
        sql = (
            "SELECT e.* FROM evidence_fts f JOIN active_evidence e ON f.rowid = e.rowid "
            f"WHERE evidence_fts MATCH ? AND e.source_kind IN ({kind_slots}) "
            f"AND e.scope IN ({scope_slots}) ORDER BY bm25(evidence_fts), e.vector_id LIMIT ?"
        )
        rows: list[sqlite3.Row] = []
        seen_ids: set[str] = set()
        with self.connection() as db:
            if 2 <= len(terms) <= 8:
                strict_match = " AND ".join(f'"{term}"' for term in terms)
                for row in db.execute(sql, (strict_match, *kinds, *scopes, limit)).fetchall():
                    if content_hash(row["body"]) == row["digest"]:
                        rows.append(row)
                        seen_ids.add(row["vector_id"])
            if len(rows) < limit:
                broad_match = " OR ".join(f'"{term}"' for term in terms)
                for row in db.execute(sql, (broad_match, *kinds, *scopes, limit)).fetchall():
                    if (
                        row["vector_id"] not in seen_ids
                        and content_hash(row["body"]) == row["digest"]
                    ):
                        rows.append(row)
                        seen_ids.add(row["vector_id"])
                        if len(rows) >= limit:
                            break
        return [evidence_from_row(row) for row in rows[:limit]]

    # 复核证据的范围、活动修订、定位和正文指纹。
    def resolve(self, scopes: Collection[str], ref: EvidenceRef) -> EvidenceHit | None:
        if not scopes:
            return None
        scope_slots = ",".join("?" for _ in scopes)
        with self.connection() as db:
            row = db.execute(
                "SELECT * FROM active_evidence "
                "WHERE source_id = ? AND revision = ? AND locator = ? AND source_kind = ? "
                f"AND digest = ? AND scope IN ({scope_slots})",
                (ref.source_id, ref.revision, ref.locator, ref.source_kind, ref.content_hash,
                 *scopes),
            ).fetchone()
        if row is None or content_hash(row["body"]) != ref.content_hash:
            return None
        return evidence_from_row(row)

    # 用 SQLite 重新核对向量候选，包括范围、来源及正文指纹。
    def vector_hits(
        self, scopes: Collection[str], kind: SourceKinds, vector_ids: Sequence[str],
    ) -> dict[str, EvidenceHit]:
        kinds = (kind,) if isinstance(kind, str) else kind
        if not scopes or not kinds or not vector_ids:
            return {}
        id_slots = ",".join("?" for _ in vector_ids)
        kind_slots = ",".join("?" for _ in kinds)
        scope_slots = ",".join("?" for _ in scopes)
        with self.connection() as db:
            rows = db.execute(
                f"SELECT * FROM active_evidence WHERE vector_id IN ({id_slots}) "
                f"AND source_kind IN ({kind_slots}) AND scope IN ({scope_slots})",
                (*vector_ids, *kinds, *scopes),
            ).fetchall()
        return {
            row["vector_id"]: evidence_from_row(row) for row in rows
            if content_hash(row["body"]) == row["digest"]
        }

    # 获取活动记录的待写入向量及作用域的待清理向量。
    def index_work(
        self, scope: str, limit: int, source_kind: SourceKind | None = None,
    ) -> tuple[list[tuple[str, EvidenceHit]], list[str]]:
        with self.connection() as db:
            db.execute("BEGIN")
            rows = db.execute(
                "SELECT * FROM active_evidence WHERE scope = ? AND indexed = 0 "
                "AND (? IS NULL OR source_kind = ?) ORDER BY vector_id LIMIT ?",
                (scope, source_kind, source_kind, limit),
            ).fetchall()
            removed = db.execute(
                "SELECT id FROM vector_removals WHERE scope = ? ORDER BY id LIMIT ?",
                (scope, limit),
            ).fetchall()
        additions = [(row["vector_id"], evidence_from_row(row)) for row in rows]
        return additions, [row[0] for row in removed]

    # 确认活动向量已写入，若证据已撤下则重新登记清理。
    def mark_indexed(self, vector_ids: Sequence[str], *, scope: str | None = None) -> None:
        with self.write() as db:
            db.executemany(
                "UPDATE active_evidence SET indexed = 1 WHERE vector_id = ?",
                ((vector_id,) for vector_id in vector_ids),
            )
            if scope is not None:
                db.executemany(
                    "INSERT OR IGNORE INTO vector_removals SELECT ?, ? WHERE NOT EXISTS "
                    "(SELECT 1 FROM active_evidence WHERE vector_id = ?)",
                    ((vector_id, scope, vector_id) for vector_id in vector_ids),
                )

    # 删除已经完成的向量清理任务。
    def mark_removed(self, vector_ids: Sequence[str]) -> None:
        with self.write() as db:
            db.executemany("DELETE FROM vector_removals WHERE id = ?", ((v,) for v in vector_ids))

    # 登记需从活动证据重建的向量。
    def invalidate_index(self, scope: str | None) -> None:
        with self.write() as db:
            db.execute(
                "UPDATE active_evidence SET indexed = 0 WHERE ? IS NULL OR scope = ?",
                (scope, scope),
            )

    # 汇总作用域和来源类型的向量写入状态。
    def index_status(self, scope: str, source_kind: SourceKind | None = None) -> IndexStatus:
        with self.connection() as db:
            pending, indexed = db.execute(
                "SELECT count(*) - coalesce(sum(indexed), 0), coalesce(sum(indexed), 0) "
                "FROM active_evidence WHERE scope = ? AND (? IS NULL OR source_kind = ?)",
                (scope, source_kind, source_kind),
            ).fetchone()
            awaiting_delete = db.execute(
                "SELECT count(*) FROM vector_removals WHERE scope = ?", (scope,),
            ).fetchone()[0]
        return IndexStatus(pending=pending, indexed=indexed, awaiting_delete=awaiting_delete)
