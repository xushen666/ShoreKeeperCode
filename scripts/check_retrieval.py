from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from shorekeeper.core.compact.budget import estimate_tokens
from shorekeeper.core.compact.compactor import Compactor
from shorekeeper.core.events.bus import EventBus
from shorekeeper.core.llm.openai_provider import OpenAICompatibleProvider
from shorekeeper.core.rag.pipeline import RAGPipeline
from shorekeeper.core.retrieval.embedding import HttpEmbeddingClient
from shorekeeper.core.retrieval.hybrid import HybridRetriever
from shorekeeper.core.storage.sqlite_store import SQLiteStore

CASES = [
    ("灰度发布采用 canary 分批上线。", "canary", "如何逐步发布新版"),
    ("订单提交前通过行锁串行化修改。", "订单", "并发下单如何处理"),
    ("缓存按商品分类失效，避免全量清理。", "缓存", "如何减少无关商品的失效"),
    ("对话摘要存入检查点以便重启恢复。", "检查点", "重新打开后如何接续对话"),
    ("审批通过后才允许写入文件。", "审批", "如何避免未经确认的编辑"),
    ("备份保留七天，每晚执行一次。", "备份", "历史副本保存多久"),
    ("登录失败三次后账户暂时锁定。", "登录", "输错密码会怎样"),
    ("向量索引损坏时可从原始资料重建。", "向量索引", "语义搜索数据丢失如何恢复"),
]


# 用同一批真实索引中的文档和问题比较首次命中与前三名命中。
def compare(root: Path) -> None:
    db = SQLiteStore(root / "db.sqlite")
    emb = HttpEmbeddingClient(
        "https://dashscope.aliyuncs.com/compatible-mode/v1/embeddings",
        os.environ["DASHSCOPE_API_KEY"], "text-embedding-v4",
    )
    retriever = HybridRetriever(db, root / "vectors", embedding=emb)
    rag = RAGPipeline(db, retriever)
    scopes = ("example",)
    kinds = ("knowledge",)
    for index, (text, _, _) in enumerate(CASES):
        path = root / f"rule{index}.md"
        path.write_text(text, encoding="utf-8")
        rag.ingest("example", path, project_root=root)
    retriever.refresh("example")
    results: dict[str, list[int]] = {"fts": [], "vector": [], "rrf": []}
    for target, exact, intent in CASES:
        for query in (exact, intent):
            for name, hits in (
                ("fts", db.keyword_search(scopes, kinds, query, 3)),
                ("vector", retriever._semantic(scopes, kinds, query)[:3]),
                ("rrf", retriever.search(scopes, kinds, query, limit=3)),
            ):
                results[name].append(next(
                    (n for n, hit in enumerate(hits, 1) if target in hit.text), 0
                ))
    for name, ranks in results.items():
        print("BENCH", name, "top1", ranks.count(1), "top3", sum(bool(n) for n in ranks), ranks)


# 使用相同文本长度估算公式统计固定长会话和真实模型摘要。
async def compress(root: Path) -> None:
    provider = OpenAICompatibleProvider(
        os.getenv("BENCH_MODEL", "deepseek-v4-flash"),
        api_key=os.environ["DEEPSEEK_API_KEY"], base_url="https://api.deepseek.com",
        disable_thinking=True,
    )
    messages = [{"role": "user", "content": "检查订单测试，保持接口不变。"}]
    for i in range(1, 31):
        messages.extend([
            {"role": "user", "content": f"第{i}轮，请复核订单取消和商家接单的状态约束。"},
            {"role": "assistant", "content": f"第{i}轮检查通过。订单服务在事务内锁定订单，再判断状态。"
             "用例覆盖重复提交、越权取消与回滚。未修改公共接口。后续需补充缓存失效用例。"},
        ])
    result = await Compactor(EventBus(), root, "demo").compact_messages(messages, provider)
    if not result:
        raise RuntimeError("摘要生成失败")
    print("BENCH compact estimated", result.original_token_estimate,
          estimate_tokens(result.summary_text), "messages", len(messages))


# 两项验证独立运行，任何一项失败都返回非零退出码。
def main() -> int:
    failed = False
    with TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        for mode in sys.argv[1:] or ["compare", "compress"]:
            try:
                if mode == "compare":
                    compare(Path(tmp))
                elif mode == "compress":
                    asyncio.run(compress(Path(tmp)))
                else:
                    raise ValueError(mode)
            except Exception as exc:
                status = getattr(getattr(exc.__cause__, "response", None), "status_code", None)
                print("BENCH", mode, type(exc).__name__, type(exc.__cause__).__name__, status)
                failed = True
    return int(failed)


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    sys.exit(main())
