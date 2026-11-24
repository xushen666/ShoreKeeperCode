from __future__ import annotations

import os
import re
from collections import defaultdict
from collections.abc import Collection as Scopes
from collections.abc import Sequence
from hashlib import file_digest
from itertools import zip_longest
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING, Literal, cast

from kama_claude.core.memory.store import (
    EvidenceHit,
    EvidenceRef,
    IndexStatus,
    MemoryStore,
    SourceKind,
    StoreError,
)

if TYPE_CHECKING:
    import numpy as np
    from chromadb.api.models.Collection import Collection
    from chromadb.api.types import Where
    from numpy.typing import NDArray

MODEL_REPOSITORY = "Xenova/multilingual-e5-small"
MODEL_REVISION = "761b726dd34fb83930e26aab4e9ac3899aa1fa78"
MODEL_FILES = {
    "tokenizer.json": "0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39",
    "onnx/model_quantized.onnx": "f80102d3f2a1229f387d3c81909990d8945513e347b0eab049f7de3c6f98c193",
}
_DIMENSIONS = 384
_CHROMA_COLLECTION = "kama-e5-small-761b726-v2"
_VECTOR_BATCH = 32
_VECTOR_LIMIT = 30
_MAX_DISTANCE = 0.24
_MAX_NEAREST_DISTANCE = 0.22
_MAX_NEAREST_HAN_DISTANCE = 0.17
_MAX_CROSS_SCRIPT_NEAREST_DISTANCE = 0.21
_MIN_CROSS_SCRIPT_MARGIN = 0.008
_HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U000323af]")
_RANK_OFFSET = 60


class IndexUnavailable(StoreError):
    pass


class _LocalEmbedding:
    # 检查固定版本的本地文件，并加载模型与 tokenizer。
    def __init__(self, root: Path | None) -> None:
        if root is None:
            raise IndexUnavailable("索引待重建，尚未配置本地 Embedding 模型")
        for name, checksum in MODEL_FILES.items():
            try:
                path = (root / name).resolve(strict=True)
                if os.name == "nt" and path.drive.startswith("\\\\"):
                    raise IndexUnavailable("索引待重建，Embedding 文件须存放在本地磁盘")
                with path.open("rb") as stream:
                    digest = file_digest(stream, "sha256").hexdigest()
            except OSError as exc:
                raise IndexUnavailable(f"索引待重建，缺少本地 Embedding 文件 {name}") from exc
            if digest != checksum:
                raise IndexUnavailable(f"索引待重建，Embedding 文件 {name} 的版本不符")

        from onnxruntime import InferenceSession, SessionOptions  # type: ignore[import-untyped]
        from tokenizers import Tokenizer

        self._tokenizer = Tokenizer.from_file(str(root / "tokenizer.json"))
        self._tokenizer.enable_truncation(max_length=512)
        pad_id = self._tokenizer.token_to_id("<pad>")
        if pad_id is None:
            raise IndexUnavailable("索引待重建，Embedding tokenizer 缺少填充标记")
        self._tokenizer.enable_padding(pad_id=pad_id, pad_token="<pad>")
        options = SessionOptions()
        options.intra_op_num_threads = 2
        self._model = InferenceSession(
            str(root / "onnx/model_quantized.onnx"),
            sess_options=options, providers=["CPUExecutionProvider"],
        )
        self._input_names = [item.name for item in self._model.get_inputs()]

    # 按 E5 的检索前缀与掩码均值生成归一化向量。
    def encode(self, texts: Sequence[str], *, query: bool = False) -> NDArray[np.float32]:
        import numpy as np

        prefix = "query: " if query else "passage: "
        tokens = self._tokenizer.encode_batch([prefix + text for text in texts])
        inputs = {
            "input_ids": np.asarray([token.ids for token in tokens], dtype=np.int64),
            "attention_mask": np.asarray(
                [token.attention_mask for token in tokens], dtype=np.int64,
            ),
            "token_type_ids": np.asarray([token.type_ids for token in tokens], dtype=np.int64),
        }
        output = self._model.run(
            ["last_hidden_state"], {name: inputs[name] for name in self._input_names},
        )
        hidden = cast("NDArray[np.float32]", output[0])
        if hidden.ndim != 3 or hidden.shape[-1] != _DIMENSIONS:
            raise IndexUnavailable("索引待重建，Embedding 输出维数不符")
        mask = inputs["attention_mask"][:, :, None]
        mean = (hidden * mask).sum(axis=1) / mask.sum(axis=1)
        normalized = mean / np.linalg.norm(mean, axis=1, keepdims=True)
        return normalized.astype(np.float32)


class ContextRetriever:
    # 保留模型和本地索引配置，在首次使用时打开资源。
    def __init__(
        self, store: MemoryStore, index_path: Path, model_path: Path | None = None,
    ) -> None:
        self.store = store
        self._index_path = index_path
        self._model_path = model_path
        self._lock = RLock()
        self._vectors: Collection | None = None
        self._embedding: _LocalEmbedding | None = None

    # 打开禁止遥测和默认 Embedding 的本地 Chroma 集合。
    def _collection(self) -> Collection:
        if self._vectors is None:
            from chromadb import PersistentClient
            from chromadb.config import Settings
            from chromadb.errors import NotFoundError

            client = PersistentClient(
                path=str(self._index_path.resolve()),
                settings=Settings(anonymized_telemetry=False, chroma_otel_granularity="none"),
            )
            try:
                self._vectors = client.get_collection(_CHROMA_COLLECTION, embedding_function=None)
            except NotFoundError:
                self.store.invalidate_index(None)
                self._vectors = client.create_collection(
                    _CHROMA_COLLECTION, embedding_function=None,
                    configuration={"hnsw": {"space": "cosine"}},
                )
        return self._vectors

    # 生成显式的本地向量并在当前 daemon 中复用模型实例。
    def _encode(self, texts: Sequence[str], *, query: bool = False) -> NDArray[np.float32]:
        if self._embedding is None:
            self._embedding = _LocalEmbedding(self._model_path)
        return self._embedding.encode(texts, query=query)

    # 保留尚未完成的同步任务，错误消息只包含索引状态和异常类别。
    def refresh(self, scope: str) -> IndexStatus:
        with self._lock:
            try:
                self._refresh(scope)
            except IndexUnavailable:
                raise
            except Exception as exc:
                raise IndexUnavailable(f"索引待重建（{type(exc).__name__}）") from None
        return self.index_status(scope)

    # 先清理废弃向量，再为待处理的活动修订生成向量。
    def _refresh(self, scope: str) -> None:
        while True:
            pending, deletions = self.store.index_work(scope, _VECTOR_BATCH)
            if not pending and not deletions:
                return
            vectors = self._collection()
            if deletions:
                vectors.delete(ids=deletions)
                self.store.mark_removed(deletions)
            if pending:
                ids = [vector_id for vector_id, _ in pending]
                vectors.upsert(
                    ids=ids, embeddings=self._encode([hit.text for _, hit in pending]),
                    metadatas=[
                        {"scope": hit.scope, "kind": hit.ref.source_kind,
                         "source_id": hit.ref.source_id, "revision": hit.ref.revision,
                         "has_han": bool(_HAN.search(hit.text))}
                        for _, hit in pending
                    ],
                )
                self.store.mark_indexed(ids)

    # 用当前作用域的活动记录替换向量，并保留其他作用域索引。
    def rebuild(self, scope: str) -> IndexStatus:
        with self._lock:
            self.store.invalidate_index(scope)
            try:
                self._collection().delete(where={"scope": scope})
            except Exception as exc:
                raise IndexUnavailable(f"索引待重建（{type(exc).__name__}）") from None
            return self.refresh(scope)

    # 读取已经提交的向量索引状态。
    def index_status(self, scope: str) -> IndexStatus:
        return self.store.index_status(scope)

    # 对候选引用重新读取当前 SQLite 修订与内容指纹。
    def resolve(self, scopes: Scopes[str], ref: EvidenceRef) -> EvidenceHit | None:
        return self.store.resolve(scopes, ref)

    # 查询同一文字分组，并根据首位距离与相邻分数过滤弱候选。
    def _group_candidates(
        self, vector: NDArray[np.float32], where: Where, has_han: bool, cross_script: bool,
    ) -> list[str]:
        results = self._collection().query(
            query_embeddings=vector, n_results=_VECTOR_LIMIT,
            where=where, include=["distances"],
        )
        distances = results["distances"]
        if distances is None:
            raise IndexUnavailable("索引待重建，Chroma 查询缺少距离")
        group = distances[0]
        if not group or group[0] > _MAX_DISTANCE:
            return []
        if cross_script:
            clear_match = len(group) > 1 and group[1] - group[0] >= _MIN_CROSS_SCRIPT_MARGIN
            if group[0] > _MAX_CROSS_SCRIPT_NEAREST_DISTANCE and not clear_match:
                return []
        else:
            nearest_limit = _MAX_NEAREST_HAN_DISTANCE if has_han else _MAX_NEAREST_DISTANCE
            if group[0] > nearest_limit:
                return []
        return [
            candidate for candidate, distance in zip(results["ids"][0], group, strict=True)
            if distance <= _MAX_DISTANCE
        ]

    # 交错合并两种文字分组，防止同文字的候选占满前几项。
    def _semantic(self, scopes: Scopes[str], kind: SourceKind, query: str) -> list[EvidenceHit]:
        scope_values: list[str | int | float | bool] = [*sorted(scopes)]
        inclusion: dict[Literal["$in", "$nin"], list[str | int | float | bool]] = {
            "$in": scope_values,
        }
        scope_filter: Where = {"scope": inclusion}
        has_han = bool(_HAN.search(query))
        vector = self._encode([query], query=True)
        same = self._group_candidates(
            vector, {"$and": [scope_filter, {"kind": kind}, {"has_han": has_han}]},
            has_han, False,
        )
        cross = self._group_candidates(
            vector, {"$and": [scope_filter, {"kind": kind}, {"has_han": not has_han}]},
            has_han, True,
        )
        ids = [item for pair in zip_longest(same, cross) for item in pair if item is not None]
        hits = self.store.vector_hits(scopes, kind, ids)
        return [hits[candidate] for candidate in ids if candidate in hits]

    # 合并关键词与语义来源，复核正文后按倒数排名和裁剪数量。
    def search(
        self, scopes: Scopes[str], source_kind: SourceKind, query: str, limit: int = 5,
    ) -> list[EvidenceHit]:
        query = query.strip()
        if not scopes or not query or limit <= 0:
            return []
        with self._lock:
            try:
                if all(self.index_status(scope) == IndexStatus(
                    pending=0, indexed=0, awaiting_delete=0,
                ) for scope in scopes):
                    return []
                self._collection()
                for scope in sorted(scopes):
                    self.refresh(scope)
                keyword = self.store.keyword_search(scopes, source_kind, query, _VECTOR_LIMIT)
                semantic = self._semantic(scopes, source_kind, query)
            except IndexUnavailable:
                raise
            except Exception as exc:
                raise IndexUnavailable(f"索引查询失败（{type(exc).__name__}）") from None
        scores: dict[EvidenceRef, float] = defaultdict(float)
        for hits in (keyword, semantic):
            for rank, hit in enumerate(hits, start=1):
                scores[hit.ref] += 1 / (_RANK_OFFSET + rank)
        ordered = sorted(
            scores, key=lambda ref: (-scores[ref], ref.source_id, ref.revision, ref.locator),
        )
        limit = min(limit, 5)
        found = []
        for ref in ordered:
            current = self.resolve(scopes, ref)
            if current is not None:
                found.append(current)
            if len(found) == limit:
                break
        return found
