from __future__ import annotations

import os
from collections.abc import Sequence
from hashlib import file_digest
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, cast, runtime_checkable

import httpx

from shorekeeper.core.retrieval.base import IndexUnavailable

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray

MODEL_REPOSITORY = "Xenova/multilingual-e5-small"
MODEL_REVISION = "761b726dd34fb83930e26aab4e9ac3899aa1fa78"
MODEL_FILES = {
    "tokenizer.json": "0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39",
    "onnx/model_quantized.onnx": "f80102d3f2a1229f387d3c81909990d8945513e347b0eab049f7de3c6f98c193",
}
_DIMENSIONS = 384


# 探测指定目录是否安装了本地 ONNX Embedding 模型文件（空目录或不存在视为未安装）
def has_local_embedding_files(root: Path | None) -> bool:
    if root is None or not root.exists():
        return False
    return any((root / name).exists() for name in MODEL_FILES)


@runtime_checkable
class EmbeddingBackend(Protocol):
    # 将输入文本列表编码为归一化二维 float32 向量。
    def encode(self, texts: Sequence[str], *, query: bool = False) -> NDArray[np.float32]: ...


class HttpEmbeddingClient:
    # 通过可配置的外部 HTTP API 调用 Embedding 服务（遵循 fail-fast）。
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
            raise IndexUnavailable("外部 Embedding API 地址或模型名称未配置")

    # 调用 OpenAI 兼容的 /embeddings 接口并返回归一化向量矩阵。
    def encode(self, texts: Sequence[str], *, query: bool = False) -> NDArray[np.float32]:
        import numpy as np

        if not texts:
            return np.zeros((0, 0), dtype=np.float32)
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        payload = {"model": self._model, "input": list(texts)}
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
            items = sorted(body["data"], key=lambda item: int(item["index"]))
            vectors: NDArray[np.float32] = np.asarray(
                [item["embedding"] for item in items], dtype=np.float32,
            )
        except Exception as exc:
            raise IndexUnavailable(f"外部 Embedding API 调用失败（{type(exc).__name__}）") from exc
        if vectors.ndim != 2 or vectors.shape[0] != len(texts):
            raise IndexUnavailable("外部 Embedding API 返回向量形状异常")
        norms = np.linalg.norm(vectors, axis=1, keepdims=True)
        norms = np.where(norms == 0, 1.0, norms)
        return (vectors / norms).astype(np.float32)


class LocalEmbedding:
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
