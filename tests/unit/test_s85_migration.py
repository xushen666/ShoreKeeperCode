from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path

import pytest

from shorekeeper.core.access import AccessStore, SessionAccess
from shorekeeper.core.dreaming.worker import DreamingWorker
from shorekeeper.core.memory.base import EpisodeRecord, ProceduralRule, SuggestionDraft
from shorekeeper.core.memory.manager import MemoryManager
from shorekeeper.core.rag.pipeline import DocumentStore
from shorekeeper.core.retrieval.base import EvidenceRef, StoreError
from shorekeeper.core.storage.sqlite_store import SQLiteStore, add_evidence

_SCOPE = "legacy-project"
_RECIPIENT = "http://127.0.0.1:11434/v1/ · 本地模型"
_UPDATED = "2026-04-15T00:00:00+00:00"
_NOTE_TEXT = "Use concise SQLite examples."
_DOCUMENT_TEXT = "The test guide covers SQLite backups."
_REVIEWED_DRAFT = (
    '{"operation":"create","text":"Rejected SQLite note","category":"fact",'
    '"reason":"Review candidate","sources":[],"targets":[]}'
)
_LEGACY_SCHEMA = """
CREATE TABLE memories (
    id TEXT PRIMARY KEY, scope TEXT NOT NULL, body_hash TEXT NOT NULL,
    status TEXT NOT NULL, updated_at TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE TABLE memory_suggestions (
    id TEXT PRIMARY KEY, scope TEXT NOT NULL, digest TEXT NOT NULL, payload TEXT NOT NULL,
    UNIQUE(scope, digest)
);
CREATE TABLE reviewed_suggestions (
    scope TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(scope, digest)
);
CREATE TABLE knowledge_documents (
    id TEXT PRIMARY KEY, scope TEXT NOT NULL, path TEXT NOT NULL, digest TEXT NOT NULL,
    payload TEXT NOT NULL, UNIQUE(scope, path)
);
CREATE TABLE active_evidence (
    vector_id TEXT PRIMARY KEY, source_id TEXT NOT NULL, source_kind TEXT NOT NULL,
    scope TEXT NOT NULL, revision INTEGER NOT NULL, locator TEXT NOT NULL,
    digest TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL,
    indexed INTEGER NOT NULL DEFAULT 0, UNIQUE(source_id, revision, locator)
);
CREATE VIRTUAL TABLE evidence_fts USING fts5(words, tokenize = 'unicode61');
CREATE TABLE vector_removals (id TEXT PRIMARY KEY, scope TEXT NOT NULL);
CREATE TABLE session_access (
    session_id TEXT PRIMARY KEY, workspace_id TEXT, recipient TEXT NOT NULL,
    project INTEGER NOT NULL, personal INTEGER NOT NULL, important INTEGER NOT NULL,
    revision INTEGER NOT NULL
);
CREATE TABLE memory_worker_settings (
    scope TEXT PRIMARY KEY, enabled INTEGER NOT NULL, recipient TEXT NOT NULL,
    version INTEGER NOT NULL, next_dream_at REAL NOT NULL, last_activity REAL NOT NULL,
    dream_running INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0, error TEXT
);
CREATE TABLE memory_worker_turns (
    run_id TEXT PRIMARY KEY, scope TEXT NOT NULL REFERENCES memory_worker_settings(scope),
    version INTEGER NOT NULL, session_id TEXT NOT NULL, created_at REAL NOT NULL,
    user_text TEXT NOT NULL, assistant_text TEXT NOT NULL, user_hash TEXT NOT NULL,
    assistant_hash TEXT NOT NULL, extract_status TEXT NOT NULL DEFAULT 'pending',
    dream_done INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0
);
"""


# 计算旧版负载和证据使用的 SHA-256 指纹。
def _hash(text: str) -> str:
    return sha256(text.encode()).hexdigest()


@pytest.fixture
# 使用 S8 表和旧序列化负载建立未迁移的 SQLite 数据库。
def legacy_database(tmp_path: Path) -> Path:
    path = tmp_path / "data.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(_LEGACY_SCHEMA)
        source = {"session_id": "session-old", "run_id": "run-old", "text": _NOTE_TEXT,
                  "content_hash": _hash(_NOTE_TEXT), "locator": "用户消息"}
        note = {"memory_id": "memory-old", "scope": _SCOPE, "text": _NOTE_TEXT,
                "category": "preference", "status": "active", "revision": 3,
                "updated_at": _UPDATED, "important": True, "sources": [source]}
        db.execute(
            "INSERT INTO memories VALUES (?, ?, ?, 'active', ?, ?)",
            ("memory-old", _SCOPE, _hash(_NOTE_TEXT), _UPDATED, json.dumps(note)),
        )
        document = {"document_id": "document-old", "scope": _SCOPE, "name": "guide.md",
                    "path": str(tmp_path / "guide.md"), "content_hash": _hash(_DOCUMENT_TEXT),
                    "revision": 2, "updated_at": _UPDATED, "chunk_count": 1}
        db.execute(
            "INSERT INTO knowledge_documents VALUES (?, ?, ?, ?, ?)",
            ("document-old", _SCOPE, document["path"], document["content_hash"], json.dumps(document)),
        )
        for source_id, kind, revision, locator, title, text in (
            ("memory-old", "memory", 3, "记忆正文", "preference", _NOTE_TEXT),
            ("document-old", "knowledge", 2, "第 1 行", "guide.md", _DOCUMENT_TEXT),
        ):
            row = db.execute(
                "INSERT INTO active_evidence VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
                (f"{source_id}:{revision}:{_hash(locator)}", source_id, kind, _SCOPE, revision,
                 locator, _hash(text), title, text),
            )
            db.execute("INSERT INTO evidence_fts(rowid, words) VALUES (?, 'sqlite')", (row.lastrowid,))
        theme = ('{"operation":"theme","text":"Old theme","category":"fact",'
                 '"reason":"Organize notes","sources":[],"targets":[]}')
        db.execute("INSERT INTO memory_suggestions VALUES (?, ?, ?, ?)",
                   ("suggestion-old", _SCOPE, _hash(theme), theme))
        db.execute("INSERT INTO reviewed_suggestions VALUES (?, ?)", (_SCOPE, _hash(_REVIEWED_DRAFT)))
        db.execute("INSERT INTO session_access VALUES ('session-old', ?, ?, 1, 0, 1, 5)",
                   (_SCOPE, _RECIPIENT))
        db.execute("INSERT INTO memory_worker_settings VALUES (?, 1, ?, 8, 25, 20, 1, 0, NULL)",
                   (_SCOPE, _RECIPIENT))
        db.execute(
            "INSERT INTO memory_worker_turns VALUES "
            "('run-old', ?, 8, 'session-old', 20, ?, '', ?, ?, 'running', 0, 0)",
            (_SCOPE, _NOTE_TEXT, _hash(_NOTE_TEXT), _hash("")),
        )
    return path


# 功能：验证 S8 持久数据跨重复迁移保持可读，旧主题留在待审列表。
# 设计：直接写入旧版 SQLite 表及负载，通过新接口读取笔记、文档、授权和任务，并检查审查去重。
def test_s8_database_preserves_records_across_repeated_migration(legacy_database: Path) -> None:
    SQLiteStore(legacy_database)
    database = SQLiteStore(legacy_database)
    manager = MemoryManager.for_store(database)
    access = AccessStore(database).read("session-old", _SCOPE, _RECIPIENT)
    assert access == SessionAccess((_SCOPE,), True, 5)

    note, = manager.list_memories(_SCOPE, active_only=True)
    assert (note.memory_id, note.revision, note.important) == ("memory-old", 3, True)
    assert note.sources[0].content_hash == _hash(_NOTE_TEXT)
    injected, = manager.preload(access, "")
    assert injected.ref.source_id == note.memory_id

    document, = DocumentStore(database).list_documents(_SCOPE)
    assert (document.document_id, document.revision, document.chunk_count) == ("document-old", 2, 1)
    chunk, = database.keyword_search((_SCOPE,), "knowledge", "SQLite", 3)
    assert chunk.text == _DOCUMENT_TEXT
    assert database.resolve((_SCOPE,), chunk.ref) == chunk
    assert database.index_status(_SCOPE).indexed == 2

    worker = DreamingWorker(database, None, _RECIPIENT, set[str]().__contains__)
    worker_status = worker.status(_SCOPE)
    assert (worker_status.version, worker_status.pending, worker_status.next_dream_at) == (8, 1, 25)
    assert not worker_status.running
    with database.connection() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        turn, = db.execute("SELECT user_text, user_hash, extract_status FROM memory_worker_turns")
        assert tuple(turn) == (_NOTE_TEXT, _hash(_NOTE_TEXT), "pending")

    draft = SuggestionDraft.model_validate_json(_REVIEWED_DRAFT)
    assert manager.stage_suggestions(_SCOPE, [draft]) == []
    pending, = manager.list_suggestions(_SCOPE)
    assert (pending.suggestion_id, pending.operation) == ("suggestion-old", "theme")
    with pytest.raises(StoreError, match="重新生成建议"):
        manager.review_suggestions(_SCOPE, [pending.suggestion_id], True)
    assert manager.list_suggestions(_SCOPE) == [pending]
    assert manager.review_suggestions(_SCOPE, [pending.suggestion_id], False) == []
    assert manager.list_suggestions(_SCOPE) == []
    assert manager.list_representations(_SCOPE) == []
    assert manager.list_memories(_SCOPE, active_only=True) == [note]


@pytest.mark.parametrize(("column", "value"), [
    ("scope", "another-project"),
    ("revision", 2),
    ("digest", "unexpected-digest"),
    ("body", "A different note"),
])
# 功能：禁止将与原始记忆不一致的活动索引迁入新数据库。
# 设计：用真实 v0 数据库修改范围、修订或正文，检查回滚并核对迁移前备份。
def test_s8_rejects_inconsistent_memory_evidence(
    legacy_database: Path, column: str, value: str | int,
) -> None:
    with closing(sqlite3.connect(legacy_database)) as db, db:
        db.execute(
            f"UPDATE active_evidence SET {column} = ? WHERE source_id = 'memory-old'", (value,),
        )
    with pytest.raises(StoreError, match="旧笔记与活动索引不匹配"):
        SQLiteStore(legacy_database)
    for path in (legacy_database, legacy_database.with_name("data.db.v0.bak")):
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("PRAGMA user_version").fetchone() == (0,)
            assert db.execute("SELECT scope FROM memories").fetchone() == (_SCOPE,)
            assert db.execute(
                f"SELECT {column} FROM active_evidence WHERE source_id = 'memory-old'",
            ).fetchone() == (value,)


# 功能：缺失可重建索引的旧活动记忆在升级后仍可搜索。
# 设计：从真实 v0 库移除旧索引行，再验证迁移恢复活动记忆并登记待写入向量。
def test_s8_rebuilds_missing_memory_evidence(legacy_database: Path) -> None:
    with closing(sqlite3.connect(legacy_database)) as db, db:
        db.execute(
            "DELETE FROM evidence_fts WHERE rowid IN "
            "(SELECT rowid FROM active_evidence WHERE source_id = 'memory-old')"
        )
        db.execute("DELETE FROM active_evidence WHERE source_id = 'memory-old'")
    database = SQLiteStore(legacy_database)
    hit, = database.keyword_search((_SCOPE,), "memory", "SQLite", 1)
    assert hit.text == _NOTE_TEXT
    assert hit.ref.source_id == "memory-old"
    assert hit.ref.revision == 3
    assert database.index_status(_SCOPE, "memory").pending == 1


# 功能：验证 SQLite 迁移失败时撤销新表，保留旧数据并允许修复后重试。
# 设计：预置名称冲突的旧表，使迁移在创建主题表后建立索引时抛出真实 SQLite 错误。
def test_s8_schema_conflict_rolls_back_migration(legacy_database: Path) -> None:
    with closing(sqlite3.connect(legacy_database)) as db, db:
        db.execute("CREATE TABLE memory_representation_sources (legacy TEXT NOT NULL)")
        db.execute("INSERT INTO memory_representation_sources VALUES ('keep')")
    with pytest.raises(sqlite3.OperationalError, match="no such column: memory_id"):
        SQLiteStore(legacy_database)
    with closing(sqlite3.connect(legacy_database)) as db, db:
        assert db.execute("PRAGMA user_version").fetchone() == (0,)
        assert db.execute("SELECT id FROM memories").fetchall() == [("memory-old",)]
        assert db.execute("SELECT legacy FROM memory_representation_sources").fetchall() == [("keep",)]
        assert db.execute(
            "SELECT name FROM sqlite_master WHERE name = 'memory_representations'",
        ).fetchone() is None
        db.execute("ALTER TABLE memory_representation_sources RENAME TO preserved_legacy_sources")

    database = SQLiteStore(legacy_database)
    with database.connection() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert db.execute("SELECT legacy FROM preserved_legacy_sources").fetchone()[0] == "keep"
    assert MemoryManager.for_store(database).get_memory(_SCOPE, "memory-old").revision == 3


@pytest.mark.parametrize("sensitive_index", [False, True], ids=["clean", "sensitive-index"])
# 功能：验证旧画像、经历和规则统一迁移，引用只保留可读的旧索引内容。
# 设计：写入 v1 SQLite，分别迁移正常索引和仅在索引中含合成凭证标记的记录。
def test_v1_classified_records_keep_scope_and_legacy_references(
    legacy_database: Path, sensitive_index: bool,
) -> None:
    body = (
        "password: synthetic-test-marker" if sensitive_index
        else "适用场景: 更新存储\n操作规则: 用 SQLite 事务"
    )
    ref = EvidenceRef(
        source_kind="procedural", source_id="rule-old", revision=2,
        locator="操作规则", content_hash=_hash(body),
    )
    with closing(sqlite3.connect(legacy_database)) as db, db:
        db.executescript("""
            CREATE TABLE memory_profiles (
                scope TEXT NOT NULL, profile_key TEXT NOT NULL, value_json TEXT NOT NULL,
                revision INTEGER NOT NULL, updated_at TEXT NOT NULL,
                PRIMARY KEY(scope, profile_key)
            );
            CREATE TABLE memory_episodes (
                id TEXT PRIMARY KEY, scope TEXT NOT NULL, session_id TEXT, run_id TEXT,
                status TEXT NOT NULL, importance REAL NOT NULL, access_count INTEGER NOT NULL,
                last_accessed_at TEXT NOT NULL, created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL, payload TEXT NOT NULL
            );
            CREATE TABLE memory_procedural_rules (
                id TEXT PRIMARY KEY, scope TEXT NOT NULL, status TEXT NOT NULL,
                priority REAL NOT NULL, revision INTEGER NOT NULL, updated_at TEXT NOT NULL,
                payload TEXT NOT NULL
            );
            PRAGMA user_version = 1;
        """)
        db.execute(
            "INSERT INTO memory_profiles VALUES (?, 'default', ?, 4, ?)",
            ("personal", json.dumps({"language": "简体中文"}), _UPDATED),
        )
        episode = EpisodeRecord(
            episode_id="episode-old", scope=_SCOPE, summary="改用 SQLite",
            session_id="session-old", run_id="run-old", last_accessed_at=_UPDATED,
            created_at=_UPDATED, updated_at=_UPDATED,
        )
        db.execute(
            "INSERT INTO memory_episodes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (episode.episode_id, episode.scope, episode.session_id, episode.run_id, episode.status,
             episode.importance, episode.access_count, episode.last_accessed_at,
             episode.created_at, episode.updated_at, episode.model_dump_json()),
        )
        rule = ProceduralRule(
            rule_id="rule-old", scope=_SCOPE, title="存储更新约定",
            trigger_condition="更新存储", instruction="用 SQLite 事务", revision=2,
            updated_at=_UPDATED, source_episodes=[episode.episode_id],
        )
        db.execute(
            "INSERT INTO memory_procedural_rules VALUES (?, ?, ?, ?, ?, ?, ?)",
            (rule.rule_id, rule.scope, rule.status, rule.priority, rule.revision,
             rule.updated_at, rule.model_dump_json()),
        )
        add_evidence(db, _SCOPE, "procedural", rule.rule_id, rule.revision, "操作规则", rule.title, body)

    manager = MemoryManager.for_store(SQLiteStore(legacy_database))
    profile, = manager.list_memories("personal", category="preference")
    assert profile.revision == 4 and "简体中文" in profile.text
    assert MemoryManager.for_store(SQLiteStore(legacy_database)).list_memories("personal") == [profile]
    experience, = manager.list_memories(_SCOPE, category="experience")
    assert experience.memory_id == episode.episode_id
    unified, = manager.list_memories(_SCOPE, category="rule")
    assert unified.memory_id == rule.rule_id and unified.revision == rule.revision
    assert rule.title in unified.text and unified.sources[0].run_id == "run-old"
    evidence = manager.resolve(SessionAccess((_SCOPE,)), ref)
    if sensitive_index:
        assert evidence is None
        with SQLiteStore(legacy_database).write() as db:
            assert db.execute("SELECT count(*) FROM legacy_memory_evidence").fetchone()[0] == 0
            db.execute(
                "INSERT INTO legacy_memory_evidence VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (ref.source_id, ref.source_kind, _SCOPE, ref.revision, ref.locator,
                 ref.content_hash, rule.title, body),
            )
        assert manager.resolve(SessionAccess((_SCOPE,)), ref) is None
    else:
        assert evidence is not None and evidence.text == body
    assert manager.resolve(SessionAccess(("other",)), ref) is None
    manager.save_memory(_SCOPE, "修改后的规则", "rule", memory_id=unified.memory_id, expected_revision=2)
    assert manager.resolve(SessionAccess((_SCOPE,)), ref) is None
    with closing(sqlite3.connect(legacy_database.with_name("data.db.v1.bak"))) as backup:
        assert backup.execute("PRAGMA user_version").fetchone() == (1,)
        assert backup.execute("SELECT id FROM memory_procedural_rules").fetchone() == ("rule-old",)
