from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

import httpx

from shorekeeper.core.retrieval.base import IndexUnavailable


@dataclass(frozen=True)
class RerankMatch:
    index: int
    score: float


@runtime_checkable
class CrossEncoderReranker(Protocol):
    # 根据查询对候选文档重排，返回按相关度降序排列的下标与分数。
    def rerank(self, query: str, documents: Sequence[str], *, top_n: int) -> list[RerankMatch]: ...


class HttpRerankerClient:
    # 通过可配置的外部 HTTP API 调用 Cross-Encoder Rerank 服务（遵循 fail-fast）。
    def __init__(
        self,
        api_url: str,
        api_key: str,
        model: str,
        *,
        timeout_s: float = 30.0,
        client: httpx.Client | None = None,
    ) -> None:
        self._url = api_url.strip()
        self._api_key = api_key.strip()
        self._model = model.strip()
        self._timeout_s = timeout_s
        self._client = client
        if not self._url or not self._model:
            raise IndexUnavailable("外部 Rerank API 地址或模型名称未配置")

    # 调用标准 /rerank 接口并按 relevance_score 降序返回结果。
    def rerank(self, query: str, documents: Sequence[str], *, top_n: int) -> list[RerankMatch]:
        if not documents or top_n <= 0:
            return []
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        payload = {
            "model": self._model,
            "query": query,
            "documents": list(documents),
            "top_n": min(top_n, len(documents)),
        }
        try:
            if self._client is not None:
                resp = self._client.post(
                    self._url, json=payload, headers=headers, timeout=self._timeout_s,
                )
            else:
                with httpx.Client(timeout=self._timeout_s) as http:
                    resp = http.post(self._url, json=payload, headers=headers)
            resp.raise_for_status()
            body = resp.json()
            raw_results = body.get("results") or body.get("data") or []
            matches = [
                RerankMatch(index=int(item["index"]), score=float(item["relevance_score"]))
                for item in raw_results
            ]
        except Exception as exc:
            raise IndexUnavailable(f"外部 Rerank API 调用失败（{type(exc).__name__}）") from exc
        matches.sort(key=lambda m: m.score, reverse=True)
        return matches[:top_n]
