from pathlib import Path

from shorekeeper.core.memory.base import (
    MemoryCategory,
    MemoryRecord,
    MemoryRepresentation,
    MemorySource,
    MemoryTarget,
    NoteRef,
    SuggestionDraft,
    SuggestionOperation,
    SuggestionRecord,
)
from shorekeeper.core.memory.store import MemoryRecords
from shorekeeper.core.rag.document import DocumentChunk, DocumentRecord
from shorekeeper.core.rag.pipeline import DocumentStore
from shorekeeper.core.retrieval.base import (
    EvidenceHit,
    EvidenceRef,
    IndexStatus,
    SourceKind,
    StoreError,
    content_hash,
)
from shorekeeper.core.storage.sqlite_store import SQLiteStore

__all__ = [
    "DocumentChunk", "DocumentRecord", "EvidenceHit", "EvidenceRef", "IndexStatus",
    "MemoryCategory", "MemoryRecord", "MemoryRepresentation", "MemorySource", "MemoryStore",
    "MemoryTarget", "NoteRef", "SourceKind", "StoreError", "SuggestionDraft",
    "SuggestionOperation", "SuggestionRecord", "content_hash",
]


class MemoryStore(SQLiteStore):
    # 将测试用的真实 SQLite 连接交给记忆和外部资料存储。
    def __init__(self, path: Path) -> None:
        super().__init__(path)
        notes = MemoryRecords(self)
        self.list_memories = notes.list_memories
        self.get_memory = notes.get_memory
        self.save_memory = notes.save_memory
        self.delete_memory = notes.delete_memory
        self.add_suggestions = notes.add_suggestions
        self.list_suggestions = notes.list_suggestions
        self.review_suggestions = notes.review_suggestions
        self.review_suggestion = notes.review_suggestion
        documents = DocumentStore(self)
        self.list_documents = documents.list_documents
        self.save_document = documents.save_document
        self.delete_document = documents.delete_document
