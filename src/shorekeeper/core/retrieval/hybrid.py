from __future__ import annotations

import asyncio
import json
import re
from collections import defaultdict
from collections.abc import Collection, Sequence
from functools import partial
from itertools import zip_longest
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING, Literal

from shorekeeper.core.config import RetrievalConfig
from shorekeeper.core.events.bus import EventBus
from shorekeeper.core.llm.base import LLMProvider
from shorekeeper.core.retrieval.base import (
    EvidenceHit,
    EvidenceRef,
    IndexStatus,
    IndexUnavailable,
    RetrievalStore,
    SourceKind,
    SourceKinds,
    contains_han,
)
from shorekeeper.core.retrieval.embedding import (
    EmbeddingBackend,
    HttpEmbeddingClient,
    LocalEmbedding,
    has_local_embedding_files,
)
from shorekeeper.core.retrieval.rerank import CrossEncoderReranker, HttpRerankerClient
from shorekeeper.core.storage.chroma_store import ChromaStore

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray

_VECTOR_BATCH = 32
_VECTOR_LIMIT = 25
_ONLINE_LIMIT = 10
_BACKGROUND_NOTE_LIMIT = 20
_MAX_DISTANCE = 0.24
_MAX_NEAREST_DISTANCE = 0.22
_MAX_NEAREST_HAN_DISTANCE = 0.17
_MAX_CROSS_SCRIPT_NEAREST_DISTANCE = 0.21
_MIN_CROSS_SCRIPT_MARGIN = 0.008
_RANK_OFFSET = 60

RewriteStrategy = Literal["auto", "direct", "mqe", "hyde"]


class QueryRewriter:
    # 支持直查、多查询扩展（MQE）与假设性文档（HyDE）查询构造。
    def __init__(self, provider: LLMProvider | None = None) -> None:
        self._provider = provider

    # 按模式返回用于关键词检索与向量检索的查询变体列表。
    def rewrite(
        self,
        query: str,
        *,
        mode: Literal["basic", "smart"] = "basic",
        strategy: RewriteStrategy = "auto",
    ) -> list[str]:
        clean = query.strip()
        if not clean or mode == "basic" or strategy == "direct":
            return [clean] if clean else []
        chosen = strategy
        if chosen == "auto":
            lower = clean.casefold()
            is_explanatory = (
                len(clean) >= 24
                and ("如何" in clean or "为什么" in clean or "how" in lower or "why" in lower)
            )
            chosen = "hyde" if is_explanatory else "mqe"
        if self._provider is not None:
            rewritten = self._rewrite_with_llm(clean, chosen)
            if rewritten:
                return rewritten
        if chosen == "mqe":
            return self._heuristic_mqe(clean)
        return [clean, f"关于 {clean} 的说明、原理与配置规则。"]

    # 使用注入的 LLM 生成结构化子查询或假设答案文本。
    def _rewrite_with_llm(self, query: str, strategy: str) -> list[str]:
        assert self._provider is not None
        prompt = (
            "Generate 2 concise alternative search queries as a JSON string array for: " + query
            if strategy == "mqe"
            else "Write one concise factual passage (under 120 words) that directly answers: "
            + query
        )
        try:
            try:
                asyncio.get_running_loop()
                # 已处于事件循环线程内时直接跳过同步阻塞等待，由规则分解接管。
                return []
            except RuntimeError:
                pass
            coro = self._provider.chat(
                [{"role": "user", "content": prompt}],
                [],
                EventBus(),
                "query-rewrite",
                step=0,
                system="You optimize search queries. Return concise text only.",
            )
            response = asyncio.run(coro)
            text = response.text.strip()
            if strategy == "mqe":
                items = json.loads(text)
                if isinstance(items, list):
                    variants = [str(item).strip() for item in items if str(item).strip()]
                    return list(dict.fromkeys([query, *variants]))[:3]
            elif text:
                return [query, text]
        except Exception:
            return []
        return []

    # 无模型可用时的确定性多查询词项拆解。
    @staticmethod
    def _heuristic_mqe(query: str) -> list[str]:
        parts = [p.strip() for p in re.split(r"[，,；;、?？\s]+", query) if len(p.strip()) >= 2]
        variants = [query]
        if len(parts) >= 2:
            variants.append(" ".join(parts[:3]))
            variants.append(" ".join(parts[-2:]))
        return list(dict.fromkeys(variants))[:3]


class HybridRetriever:
    # 组装本地或外部 Embedding/Rerank 后端与 Chroma/SQLite 混合检索流水线。
    def __init__(
        self,
        store: RetrievalStore,
        index_path: Path,
        model_path: Path | None = None,
        *,
        embedding: EmbeddingBackend | None = None,
        reranker: CrossEncoderReranker | None = None,
        rewriter: QueryRewriter | None = None,
        config: RetrievalConfig | None = None,
    ) -> None:
        self.store = store
        self._model_path = model_path
        self._lock = RLock()
        self._embedding: EmbeddingBackend | None = embedding
        self._reranker: CrossEncoderReranker | None = reranker
        self._rewriter = rewriter or QueryRewriter()
        self._config = config
        if self._embedding is None and config is not None and config.embedding_api_url.strip():
            self._embedding = HttpEmbeddingClient(
                config.embedding_api_url,
                config.embedding_api_key,
                config.embedding_model,
                timeout_s=config.timeout_s,
            )
        self.lexical_only: bool = (
            self._embedding is None and not has_local_embedding_files(model_path)
        )
        collection_tag = self._resolve_collection_tag(self._embedding)
        self._vectors = ChromaStore(
            index_path,
            partial(store.invalidate_index, None),
            collection_name=collection_tag,
        )
        if self._reranker is None and config is not None and config.rerank_api_url.strip():
            self._reranker = HttpRerankerClient(
                config.rerank_api_url,
                config.rerank_api_key,
                config.rerank_model,
                timeout_s=config.timeout_s,
            )

    # 根据当前向量后端计算独立的 Chroma 集合名，防止切换模型引起维度冲突
    @staticmethod
    def _resolve_collection_tag(embedding: EmbeddingBackend | None) -> str:
        if isinstance(embedding, HttpEmbeddingClient):
            slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", embedding._model).strip("-") or "ext"
            return f"sk-ext-{slug[:40]}"
        return "sk-e5-small-761b726-v2"

    # 生成显式的向量并复用后端实例（未配置或异常时按 fail-fast 抛出）。
    def _encode(self, texts: Sequence[str], *, query: bool = False) -> NDArray[np.float32]:
        if self._embedding is None:
            self._embedding = LocalEmbedding(self._model_path)
        return self._embedding.encode(texts, query=query)

    # 同步活动证据与废弃向量，纯词法模式下跳过向量计算并直接返回当前索引状态。
    def refresh(self, scope: str) -> IndexStatus:
        if self.lexical_only:
            return self.index_status(scope)
        with self._lock:
            self._refresh_scope(scope)
        return self.index_status(scope)

    # 清理废弃向量并写入待处理的活动修订（向量文本附带标题与定位前缀）。
    def _refresh_scope(self, scope: str, source_kind: SourceKind | None = None) -> None:
        try:
            while True:
                pending, deletions = self.store.index_work(scope, _VECTOR_BATCH, source_kind)
                if not pending and not deletions:
                    return
                self._vectors.ensure_collection()
                if deletions:
                    self._vectors.delete_ids(deletions)
                    self.store.mark_removed(deletions)
                if pending:
                    texts = [
                        f"[{hit.title}] [{hit.ref.locator}]\n{hit.text}"
                        if hit.ref.source_kind == "knowledge" else hit.text
                        for _, hit in pending
                    ]
                    self._vectors.upsert(pending, self._encode(texts), encoded_texts=texts)
                    self.store.mark_indexed([vector_id for vector_id, _ in pending], scope=scope)
        except IndexUnavailable:
            raise
        except Exception as exc:
            raise IndexUnavailable(f"索引待重建（{type(exc).__name__}）") from None

    # 用当前作用域的活动记录替换向量，并保留其他作用域索引。
    def rebuild(self, scope: str) -> IndexStatus:
        if self.lexical_only:
            self.store.invalidate_index(scope)
            return self.index_status(scope)
        with self._lock:
            self.store.invalidate_index(scope)
            try:
                self._vectors.delete_scope(scope)
            except Exception:
                self._vectors.reset_collection()
            try:
                return self.refresh(scope)
            except IndexUnavailable as exc:
                if "dimension" in str(exc).lower() or "InvalidDimension" in str(exc):
                    self._vectors.reset_collection()
                    return self.refresh(scope)
                raise

    # 读取已经提交的向量索引状态。
    def index_status(self, scope: str) -> IndexStatus:
        return self.store.index_status(scope)

    # 对候选引用重新读取当前 SQLite 修订与内容指纹。
    def resolve(self, scopes: Collection[str], ref: EvidenceRef) -> EvidenceHit | None:
        return self.store.resolve(scopes, ref)

    # 判断指定范围是否有需要检索的活动证据或待清理的向量。
    def _has_index_work(
        self, scopes: Collection[str], source_kind: SourceKind | None,
    ) -> bool:
        for scope in scopes:
            status = self.store.index_status(scope, source_kind)
            if status.pending or status.indexed or (source_kind is None and status.awaiting_delete):
                return True
        return False

    # 读取一组向量候选，本地 E5 模型保留原有距离阈值，外部 API 交给 RRF 与 Rerank 过滤。
    def _group_candidates(
        self, vector: NDArray[np.float32], scopes: Collection[str], kinds: Sequence[SourceKind],
        has_han: bool, *, cross_script: bool,
    ) -> list[str]:
        candidates = self._vectors.query(
            vector, scopes, kinds, has_han=has_han != cross_script, limit=_VECTOR_LIMIT,
        )
        if not candidates:
            return []
        if isinstance(self._embedding, LocalEmbedding):
            nearest = candidates[0][1]
            if nearest > _MAX_DISTANCE:
                return []
            if cross_script:
                clear_match = (
                    len(candidates) > 1 and candidates[1][1] - nearest >= _MIN_CROSS_SCRIPT_MARGIN
                )
                if nearest > _MAX_CROSS_SCRIPT_NEAREST_DISTANCE and not clear_match:
                    return []
            else:
                nearest_limit = _MAX_NEAREST_HAN_DISTANCE if has_han else _MAX_NEAREST_DISTANCE
                if nearest > nearest_limit:
                    return []
            return [candidate for candidate, distance in candidates if distance <= _MAX_DISTANCE]
        return [candidate for candidate, distance in candidates if distance <= 0.85]

    # 交错合并两种文字分组，防止同文字的候选占满前几项。
    def _semantic(
        self, scopes: Collection[str], kinds: Sequence[SourceKind], query: str,
    ) -> list[EvidenceHit]:
        has_han = contains_han(query)
        vector = self._encode([query], query=True)
        same = self._group_candidates(vector, scopes, kinds, has_han, cross_script=False)
        cross = self._group_candidates(vector, scopes, kinds, has_han, cross_script=True)
        ids = [item for pair in zip_longest(same, cross) for item in pair if item is not None]
        hits = self.store.vector_hits(scopes, kinds, ids)
        return [hits[candidate] for candidate in ids if candidate in hits]

    # 按在线预算与查询模式搜索所选证据类型。
    def search(
        self,
        scopes: Collection[str],
        source_kind: SourceKinds,
        query: str,
        limit: int = 5,
        *,
        mode: Literal["basic", "smart"] = "basic",
        rewrite_strategy: RewriteStrategy = "auto",
    ) -> list[EvidenceHit]:
        kinds = (source_kind,) if isinstance(source_kind, str) else tuple(sorted(source_kind))
        return self._search(
            scopes, kinds, query, min(limit, _ONLINE_LIMIT),
            mode=mode, rewrite_strategy=rewrite_strategy,
        )

    # 按后台预算搜索活动笔记，并只同步相关来源的待写入向量。
    def search_notes(
        self, scopes: Collection[str], query: str, limit: int = _BACKGROUND_NOTE_LIMIT,
    ) -> list[EvidenceHit]:
        return self._search(
            scopes, ("memory",), query, min(limit, _BACKGROUND_NOTE_LIMIT), index_kind="memory",
        )

    # 执行 Query Rewrite -> Hybrid -> RRF -> Cross-Encoder Rerank -> 权威核验。
    def _search(
        self,
        scopes: Collection[str],
        kinds: Sequence[SourceKind],
        query: str,
        limit: int,
        *,
        index_kind: SourceKind | None = None,
        mode: Literal["basic", "smart"] = "basic",
        rewrite_strategy: RewriteStrategy = "auto",
    ) -> list[EvidenceHit]:
        query = query.strip()
        if not scopes or not kinds or not query or limit <= 0:
            return []
        queries = self._rewriter.rewrite(query, mode=mode, strategy=rewrite_strategy)
        with self._lock:
            try:
                if not self._has_index_work(scopes, index_kind):
                    return []
                scores: dict[EvidenceRef, float] = defaultdict(float)
                if self.lexical_only:
                    for q in queries:
                        keyword = self.store.keyword_search(scopes, kinds, q, _VECTOR_LIMIT)
                        for rank, hit in enumerate(keyword, start=1):
                            scores[hit.ref] += 1 / (_RANK_OFFSET + rank)
                else:
                    self._vectors.ensure_collection()
                    for scope in sorted(scopes):
                        self._refresh_scope(scope, index_kind)
                    for q in queries:
                        keyword = self.store.keyword_search(scopes, kinds, q, _VECTOR_LIMIT)
                        semantic = self._semantic(scopes, kinds, q)
                        for hits in (keyword, semantic):
                            for rank, hit in enumerate(hits, start=1):
                                scores[hit.ref] += 1 / (_RANK_OFFSET + rank)
            except IndexUnavailable:
                raise
            except Exception as exc:
                raise IndexUnavailable(f"索引查询失败（{type(exc).__name__}）") from None

        ordered = sorted(
            scores, key=lambda ref: (-scores[ref], ref.source_id, ref.revision, ref.locator),
        )[:_VECTOR_LIMIT]
        candidates: list[EvidenceHit] = []
        for ref in ordered:
            current = self.resolve(scopes, ref)
            if current is not None:
                current.score = scores[ref]
                candidates.append(current)
        if not candidates:
            return []
        if self._reranker is not None:
            docs = [f"[{hit.title}] {hit.ref.locator}\n{hit.text}" for hit in candidates]
            reranked = self._reranker.rerank(query, docs, top_n=limit)
            final_hits: list[EvidenceHit] = []
            for match in reranked:
                if 0 <= match.index < len(candidates):
                    item = candidates[match.index]
                    item.score = match.score
                    final_hits.append(item)
            return final_hits
        return candidates[:limit]
