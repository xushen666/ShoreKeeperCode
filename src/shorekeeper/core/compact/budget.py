from __future__ import annotations

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from shorekeeper.core.llm.types import UsageStats

TOOL_RESULT_LIMIT = 8_000
TOOL_RESULT_KEEP = 4_000

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U000323af]")

# 模型每百万 token 单价表：(input_usd_per_1m, output_usd_per_1m)
DEFAULT_MODEL_PRICING: dict[str, tuple[float, float]] = {
    "claude-opus-4": (15.0, 75.0),
    "claude-opus": (15.0, 75.0),
    "claude-sonnet": (3.0, 15.0),
    "claude-haiku": (0.8, 4.0),
    "gpt-4.1-mini": (0.4, 1.6),
    "gpt-4.1-nano": (0.1, 0.4),
    "gpt-4.1": (2.0, 8.0),
    "gpt-4o-mini": (0.15, 0.6),
    "gpt-4o": (2.5, 10.0),
    "o4-mini": (1.1, 4.4),
    "o3-mini": (1.1, 4.4),
    "o3": (2.0, 8.0),
    "o1": (15.0, 60.0),
    "deepseek-reasoner": (0.55, 2.19),
    "deepseek": (0.27, 1.10),
    "qwen": (0.3, 0.9),
    "glm": (0.3, 0.9),
    "ollama": (0.0, 0.0),
    "local": (0.0, 0.0),
}
_FALLBACK_PRICING = (3.0, 15.0)


# 解析模型对应的每百万输入/输出 token 单价（美元）
def resolve_model_pricing(
    model: str,
    custom_pricing: Mapping[str, tuple[float, float]] | None = None,
) -> tuple[float, float]:
    normalized = model.strip().casefold()
    if custom_pricing:
        for key, rates in sorted(custom_pricing.items(), key=lambda x: len(x[0]), reverse=True):
            if key.casefold() in normalized:
                return rates
    sorted_defaults = sorted(
        DEFAULT_MODEL_PRICING.items(), key=lambda x: len(x[0]), reverse=True
    )
    for prefix, rates in sorted_defaults:
        if prefix in normalized:
            return rates
    return _FALLBACK_PRICING


# 按单步 token 用量及缓存读写系数估算美元成本
def estimate_usage_cost_usd(
    model: str,
    usage: UsageStats,
    custom_pricing: Mapping[str, tuple[float, float]] | None = None,
) -> float:
    in_rate, out_rate = resolve_model_pricing(model, custom_pricing)
    cost = (
        usage.input_tokens * in_rate
        + usage.cache_read_input_tokens * in_rate * 0.1
        + usage.cache_creation_input_tokens * in_rate * 1.25
        + usage.output_tokens * out_rate
    ) / 1_000_000.0
    return round(cost, 8)


# 按中英文混合比例估算文本 token 数，避免中文被低估。
def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    cjk_count = len(_CJK_RE.findall(text))
    non_cjk_count = max(0, len(text) - cjk_count)
    return max(1, int(cjk_count / 1.5 + non_cjk_count / 4.0))


# 估算整段对话消息列表的 token 总量。
def estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    return sum(estimate_tokens(str(msg.get("content", ""))) for msg in messages)


# 对消息列表中超长的 tool_result 内容做内存截断，返回处理后的新列表。
def truncate_tool_results(
    messages: list[dict[str, Any]],
    limit: int = TOOL_RESULT_LIMIT,
    keep: int = TOOL_RESULT_KEEP,
) -> list[dict[str, Any]]:
    result = []
    for msg in messages:
        if msg.get("role") != "user":
            result.append(msg)
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            result.append(msg)
            continue
        new_blocks = []
        for block in content:
            if block.get("type") == "tool_result" and isinstance(block.get("content"), str):
                text = block["content"]
                if len(text) > limit:
                    omitted = len(text) - keep
                    block = dict(block)
                    block["content"] = (
                        text[:keep]
                        + f"\n[... {omitted} chars omitted. Full output in run events.]"
                    )
            new_blocks.append(block)
        result.append({**msg, "content": new_blocks})
    return result


# 在长 Run 中把较早轮次的冗长工具输出卸荷为精简摘要占位，保留最近几轮原貌。
def offload_old_tool_results(
    messages: list[dict[str, Any]],
    *,
    keep_recent_turns: int = 2,
    max_chars: int = 1600,
) -> list[dict[str, Any]]:
    tool_msg_indices = [
        idx
        for idx, msg in enumerate(messages)
        if msg.get("role") == "user"
        and isinstance(msg.get("content"), list)
        and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in msg["content"])
    ]
    if len(tool_msg_indices) <= keep_recent_turns:
        return messages
    cutoff_indices = set(tool_msg_indices[:-keep_recent_turns])
    updated: list[dict[str, Any]] = []
    for idx, msg in enumerate(messages):
        if idx not in cutoff_indices:
            updated.append(msg)
            continue
        new_blocks = []
        for block in msg["content"]:
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_result"
                and isinstance(block.get("content"), str)
                and len(block["content"]) > max_chars
            ):
                raw = block["content"]
                head = raw[:360].strip()
                new_block = dict(block)
                new_block["content"] = (
                    f"{head}\n[... earlier tool output offloaded ({len(raw)} chars total, "
                    f"tool_use_id={block.get('tool_use_id', '')}) ...]"
                )
                new_blocks.append(new_block)
            else:
                new_blocks.append(block)
        updated.append({**msg, "content": new_blocks})
    return updated
