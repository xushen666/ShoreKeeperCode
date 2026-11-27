from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from hashlib import sha256
from typing import Literal, Protocol

from pydantic import BaseModel

SourceKind = Literal["memory", "knowledge", "representation", "episode", "procedural"]
SourceKinds = SourceKind | Collection[SourceKind]
TrustLevel = Literal[
    "primary_tool",
    "verified_doc",
    "confirmed_memory",
    "derived_summary",
    "web_untrusted",
]
EvidenceSourceType = Literal[
    "rag_doc",
    "memory_note",
    "memory_representation",
    "episode",
    "procedural",
    "transcript",
    "file",
    "web",
    "database",
    "browser",
    "code_exec",
    "mcp",
]
_HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U000323af]")


class StoreError(ValueError):
    pass


class IndexUnavailable(StoreError):
    pass


# 计算文本的稳定来源指纹。
def content_hash(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


# 判断文本是否包含汉字，以便按检索所用文字分组。
def contains_han(text: str) -> bool:
    return bool(_HAN.search(text))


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
    score: float = 0.0


class EvidenceItem(BaseModel, frozen=True):
    evidence_id: str
    source_type: EvidenceSourceType
    uri: str
    title: str
    locator: str
    snippet: str
    content_hash: str
    trust_level: TrustLevel
    retrieved_at: str
    scope: str = "tool"
    ref: EvidenceRef | None = None


class IndexStatus(BaseModel):
    pending: int
    indexed: int
    awaiting_delete: int


class RetrievalStore(Protocol):
    # 查找授权范围内匹配关键词的活动证据。
    def keyword_search(
        self, scopes: Collection[str], source_kind: SourceKinds, query: str, limit: int,
    ) -> list[EvidenceHit]: ...

    # 根据向量 ID 复核来源类型和作用域，并只读取活动正文。
    def vector_hits(
        self, scopes: Collection[str], kind: SourceKinds, vector_ids: Sequence[str],
    ) -> dict[str, EvidenceHit]: ...

    # 复核活动证据的修订及正文指纹。
    def resolve(self, scopes: Collection[str], ref: EvidenceRef) -> EvidenceHit | None: ...

    # 读取需要写入和移除的向量批次。
    def index_work(
        self, scope: str, limit: int, source_kind: SourceKind | None = None,
    ) -> tuple[list[tuple[str, EvidenceHit]], list[str]]: ...

    # 记录已写入向量的活动修订。
    def mark_indexed(self, vector_ids: Sequence[str], *, scope: str | None = None) -> None: ...

    # 确认记录的废弃向量已移除。
    def mark_removed(self, vector_ids: Sequence[str]) -> None: ...

    # 将指定范围的活动证据标为待重新索引。
    def invalidate_index(self, scope: str | None) -> None: ...

    # 读取指定范围的索引同步状态。
    def index_status(self, scope: str, source_kind: SourceKind | None = None) -> IndexStatus: ...
