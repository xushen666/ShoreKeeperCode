from pathlib import Path

from kama_claude.core.memory.base import (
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
from kama_claude.core.memory.layers.notes import NoteMemory
from kama_claude.core.rag.document import DocumentChunk, DocumentRecord
from kama_claude.core.rag.pipeline import DocumentStore
from kama_claude.core.retrieval.base import (
    EvidenceHit,
    EvidenceRef,
    IndexStatus,
    SourceKind,
    StoreError,
    content_hash,
)
from kama_claude.core.storage.sqlite_store import SQLiteStore

__all__ = [
    "DocumentChunk", "DocumentRecord", "EvidenceHit", "EvidenceRef", "IndexStatus",
    "MemoryCategory", "MemoryRecord", "MemoryRepresentation", "MemorySource", "MemoryStore",
    "MemoryTarget", "NoteRef", "SourceKind", "StoreError", "SuggestionDraft",
    "SuggestionOperation", "SuggestionRecord", "content_hash",
]


class MemoryStore(SQLiteStore):
    # 将 S8 调用转发给共享数据库和各数据领域的唯一实现。
    def __init__(self, path: Path) -> None:
        super().__init__(path)
        notes = NoteMemory(self)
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
