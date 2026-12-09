from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from shorekeeper.core.retrieval.base import (
    EvidenceHit,
    IndexUnavailable,
    SourceKind,
    contains_han,
)

if TYPE_CHECKING:
    import numpy as np
    from chromadb.api.models.Collection import Collection as ChromaCollection
    from chromadb.api.types import Where
    from numpy.typing import NDArray

DEFAULT_COLLECTION_NAME = "sk-e5-small-761b726-v3"
type _Inclusion = dict[Literal["$in", "$nin"], list[str | int | float | bool]]


class ChromaStore:
    # 保存索引位置、集合名称与集合缺失时的同步状态更新入口。
    def __init__(
        self,
        path: Path,
        on_missing: Callable[[], None],
        *,
        collection_name: str = DEFAULT_COLLECTION_NAME,
    ) -> None:
        self._path = path
        self._on_missing = on_missing
        self._collection_name = collection_name
        self._vectors: ChromaCollection | None = None

    # 在同步开始前确认集合存在，必要时将活动记录标为待索引。
    def ensure_collection(self) -> None:
        self._collection()

    # 销毁当前集合以便在切换模型或重建索引时重新按新维度初始化。
    def reset_collection(self) -> None:
        from chromadb import PersistentClient
        from chromadb.config import Settings
        from chromadb.errors import NotFoundError

        client = PersistentClient(
            path=str(self._path.resolve()),
            settings=Settings(anonymized_telemetry=False, chroma_otel_granularity="none"),
        )
        try:
            client.delete_collection(self._collection_name)
        except NotFoundError:
            pass
        self._vectors = None

    # 打开禁用遥测和默认 Embedding 的本地 Chroma 集合。
    def _collection(self) -> ChromaCollection:
        if self._vectors is None:
            from chromadb import PersistentClient
            from chromadb.config import Settings
            from chromadb.errors import NotFoundError

            client = PersistentClient(
                path=str(self._path.resolve()),
                settings=Settings(anonymized_telemetry=False, chroma_otel_granularity="none"),
            )
            try:
                self._vectors = client.get_collection(
                    self._collection_name, embedding_function=None,
                )
            except NotFoundError:
                self._on_missing()
                self._vectors = client.create_collection(
                    self._collection_name, embedding_function=None,
                    configuration={"hnsw": {"space": "cosine"}},
                )
        return self._vectors

    # 仅写入向量和可用于过滤的定位信息。
    def upsert(
        self,
        batch: Sequence[tuple[str, EvidenceHit]],
        embeddings: NDArray[np.float32],
        *,
        encoded_texts: Sequence[str] | None = None,
    ) -> None:
        texts_for_han = (
            encoded_texts if encoded_texts is not None else [hit.text for _, hit in batch]
        )
        self._collection().upsert(
            ids=[vector_id for vector_id, _ in batch],
            embeddings=embeddings,
            metadatas=[
                {"scope": hit.scope, "kind": hit.ref.source_kind,
                 "source_id": hit.ref.source_id, "revision": hit.ref.revision,
                 "has_han": contains_han(text)}
                for (_, hit), text in zip(batch, texts_for_han, strict=True)
            ],
        )

    # 删除已经废弃的向量修订。
    def delete_ids(self, ids: list[str]) -> None:
        self._collection().delete(ids=ids)

    # 清理指定作用域的向量以便重新构建。
    def delete_scope(self, scope: str) -> None:
        self._collection().delete(where={"scope": scope})

    # 查询指定范围、证据类型及文字分组中的向量距离。
    def query(
        self, vector: NDArray[np.float32], scopes: Collection[str],
        kinds: Sequence[SourceKind], *, has_han: bool, limit: int,
    ) -> list[tuple[str, float]]:
        if not scopes or not kinds:
            return []
        scope_filter: _Inclusion = {"$in": [*sorted(scopes)]}
        kind_filter: _Inclusion = {"$in": [*kinds]}
        where: Where = {"$and": [
            {"scope": scope_filter},
            {"kind": kind_filter},
            {"has_han": has_han},
        ]}
        results = self._collection().query(
            query_embeddings=vector, n_results=limit, where=where, include=["distances"],
        )
        distances = results["distances"]
        if distances is None:
            raise IndexUnavailable("索引待重建，Chroma 查询缺少距离")
        return list(zip(results["ids"][0], distances[0], strict=True))
