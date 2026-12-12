from __future__ import annotations

import os
from typing import Literal

from shorekeeper.core.config import LlmConfig
from shorekeeper.core.llm.openai_provider import (
    OpenAICompatibleProvider,
    is_local_base_url,
    openai_recipient,
)
from shorekeeper.core.llm.provider import AnthropicProvider, anthropic_recipient

_OPENAI_MODEL_PREFIXES = (
    "gpt-",
    "o1",
    "o3",
    "o4",
    "deepseek",
    "qwen",
    "glm",
    "moonshot",
    "kimi",
    "llama",
    "mistral",
    "ollama/",
)


# 根据显式配置、模型名称前缀和环境变量解析应使用的模型协议类型
def resolve_provider_kind(
    llm_cfg: LlmConfig,
    model_override: str | None = None,
) -> Literal["anthropic", "openai_compatible"]:
    if llm_cfg.provider == "anthropic":
        return "anthropic"
    if llm_cfg.provider == "openai_compatible":
        return "openai_compatible"

    model = (model_override or llm_cfg.default_model).strip().lower()
    if model.startswith("claude-"):
        return "anthropic"
    if model.startswith(_OPENAI_MODEL_PREFIXES):
        return "openai_compatible"

    has_openai_hint = bool(
        llm_cfg.base_url
        or os.environ.get("SK_LLM_BASE_URL")
        or os.environ.get("OPENAI_BASE_URL")
        or (os.environ.get("OPENAI_API_KEY") and not os.environ.get("ANTHROPIC_API_KEY"))
    )
    if has_openai_hint:
        return "openai_compatible"
    return "anthropic"


# 检查当前配置或环境变量是否已具备可用模型凭据（不触发 SystemExit）
def has_llm_credentials(llm_cfg: LlmConfig, model_override: str | None = None) -> bool:
    kind = resolve_provider_kind(llm_cfg, model_override)
    if kind == "openai_compatible":
        base_url = (
            llm_cfg.base_url
            or os.environ.get("SK_LLM_BASE_URL")
            or os.environ.get("OPENAI_BASE_URL")
            or ""
        ).strip()
        key = (
            llm_cfg.api_key
            or os.environ.get("SK_LLM_API_KEY")
            or os.environ.get("OPENAI_API_KEY")
            or ""
        ).strip()
        return bool(key) or is_local_base_url(base_url)

    key = (
        llm_cfg.api_key
        or os.environ.get("SK_LLM_API_KEY")
        or os.environ.get("ANTHROPIC_API_KEY")
        or ""
    ).strip()
    return bool(key)


# 返回经合法性校验的模型接收端展示字符串（endpoint · model）
def llm_recipient(llm_cfg: LlmConfig, model_override: str | None = None) -> str:
    model = model_override or llm_cfg.default_model
    kind = resolve_provider_kind(llm_cfg, model_override)
    if kind == "openai_compatible":
        return openai_recipient(model, llm_cfg.base_url)
    return anthropic_recipient(model, llm_cfg.base_url)


# 按配置创建对应的 Anthropic 或 OpenAI 兼容模型 Provider 实例
def create_llm_provider(
    llm_cfg: LlmConfig,
    *,
    model: str | None = None,
    max_tokens: int = 8192,
    private: bool = False,
    disable_thinking: bool = False,
) -> AnthropicProvider | OpenAICompatibleProvider:
    target_model = model or llm_cfg.default_model
    kind = resolve_provider_kind(llm_cfg, target_model)
    if kind == "openai_compatible":
        return OpenAICompatibleProvider(
            target_model,
            private=private,
            max_tokens=max_tokens,
            disable_thinking=disable_thinking,
            api_key=llm_cfg.api_key,
            base_url=llm_cfg.base_url,
            timeout_s=llm_cfg.timeout_s,
            context_window=(
                llm_cfg.context_window if target_model == llm_cfg.default_model else None
            ),
            pricing=llm_cfg.pricing,
        )
    return AnthropicProvider(
        target_model,
        private=private,
        max_tokens=max_tokens,
        disable_thinking=disable_thinking,
        api_key=llm_cfg.api_key,
        base_url=llm_cfg.base_url,
        timeout_s=llm_cfg.timeout_s,
    )
