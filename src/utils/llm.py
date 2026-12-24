"""统一大模型客户端配置与协议适配层（支持 DeepSeek 与 Kimi K3 系列）。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

from openai import OpenAI

DEEPSEEK_BASE_URL = "https://api.deepseek.com"
KIMI_BASE_URL = "https://api.moonshot.cn/v1"

DEFAULT_DEEPSEEK_MODEL = "deepseek-flash"
DEFAULT_KIMI_MODEL = "kimi-k3.1-pro"
DEFAULT_KIMI_REASONING_EFFORT = "low"
VALID_KIMI_REASONING_EFFORTS = frozenset({"low", "high", "max"})
VALID_PROVIDERS = frozenset({"deepseek", "kimi"})
KIMI_MIN_TIMEOUT = 90.0


@dataclass(frozen=True)
class LLMConfig:
    provider: str
    api_key: str
    base_url: str
    model: str
    timeout: float
    reasoning_effort: str | None = None

    @property
    def is_kimi(self) -> bool:
        return self.provider == "kimi"

    @property
    def env_key_name(self) -> str:
        return "KIMI_API_KEY" if self.is_kimi else "DEEPSEEK_API_KEY"

    def describe(self) -> str:
        if self.is_kimi and self.reasoning_effort:
            return f"provider={self.provider} model={self.model} reasoning_effort={self.reasoning_effort}"
        return f"provider={self.provider} model={self.model}"


def resolve_llm_config(
    *,
    provider: str | None = None,
    provider_env: str | None = None,
    default_provider: str = "deepseek",
    deepseek_model: str | None = None,
    kimi_model: str | None = None,
    timeout: float = 30.0,
    kimi_reasoning_effort: str | None = None,
) -> LLMConfig:
    """按优先级解析当前 Agent 的大模型配置：显式参数 > 环境变量 > 常量默认值。"""
    raw_provider = provider
    if not raw_provider and provider_env:
        raw_provider = os.getenv(provider_env)
    if not raw_provider:
        raw_provider = os.getenv("LLM_PROVIDER")
    resolved_provider = (raw_provider or default_provider).strip().lower()
    if resolved_provider not in VALID_PROVIDERS:
        raise ValueError(f"不支持的 LLM Provider '{resolved_provider}'，可选值：{', '.join(sorted(VALID_PROVIDERS))}")

    if resolved_provider == "kimi":
        api_key = (os.getenv("KIMI_API_KEY") or os.getenv("MOONSHOT_API_KEY") or "").strip()
        base_url = (os.getenv("KIMI_BASE_URL") or KIMI_BASE_URL).strip()
        model = (kimi_model or "").strip() or (os.getenv("KIMI_MODEL") or DEFAULT_KIMI_MODEL).strip()
        effort_raw = ((kimi_reasoning_effort or "").strip() or (os.getenv("KIMI_REASONING_EFFORT") or DEFAULT_KIMI_REASONING_EFFORT).strip()).lower()
        reasoning_effort: str | None = None
        if model.startswith("kimi-k3"):
            if effort_raw not in VALID_KIMI_REASONING_EFFORTS:
                raise ValueError(f"无效的 KIMI_REASONING_EFFORT '{effort_raw}'，K3 系列仅支持：low / high / max")
            reasoning_effort = effort_raw
        return LLMConfig(
            provider="kimi",
            api_key=api_key,
            base_url=base_url,
            model=model,
            timeout=max(float(timeout), KIMI_MIN_TIMEOUT),
            reasoning_effort=reasoning_effort,
        )

    api_key = (os.getenv("DEEPSEEK_API_KEY") or "").strip()
    base_url = (os.getenv("DEEPSEEK_BASE_URL") or DEEPSEEK_BASE_URL).strip()
    model = (deepseek_model or "").strip() or (os.getenv("DEEPSEEK_MODEL") or DEFAULT_DEEPSEEK_MODEL).strip()
    return LLMConfig(
        provider="deepseek",
        api_key=api_key,
        base_url=base_url,
        model=model,
        timeout=float(timeout),
        reasoning_effort=None,
    )


def create_llm_client(config: LLMConfig, *, max_retries: int = 2) -> OpenAI:
    """根据 LLMConfig 构建 OpenAI 兼容客户端。"""
    return OpenAI(
        api_key=config.api_key,
        base_url=config.base_url,
        timeout=config.timeout,
        max_retries=max_retries,
    )


def build_chat_completion_kwargs(
    config: LLMConfig,
    *,
    temperature: float | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """
    构造 chat.completions.create 关键字参数，屏蔽 Provider 协议差异：
    - Kimi K3 系列固定 temperature=1.0（传其他值会返回 HTTP 400），因此省略 temperature 并注入 reasoning_effort；
    - DeepSeek 保持传入业务期望的 temperature。
    """
    params: dict[str, Any] = {"model": config.model, **kwargs}
    if config.is_kimi:
        if config.reasoning_effort and config.model.startswith("kimi-k3"):
            params["reasoning_effort"] = config.reasoning_effort
    elif temperature is not None:
        params["temperature"] = temperature
    return params


def build_assistant_message(msg: Any, *, include_reasoning: bool = False) -> dict[str, Any]:
    """
    构造多轮 ReAct 历史中的 assistant 消息字典。
    仅当 include_reasoning=True（如 Kimi K3 保留式思考）且返回体携带非空字符串 reasoning_content 时透传该字段，
    避免向不支持回传该字段的 Provider 触发参数错误。
    """
    assistant_msg: dict[str, Any] = {"role": "assistant"}
    content = getattr(msg, "content", None)
    if content:
        assistant_msg["content"] = content
    if include_reasoning:
        reasoning_content = getattr(msg, "reasoning_content", None)
        if isinstance(reasoning_content, str) and reasoning_content:
            assistant_msg["reasoning_content"] = reasoning_content
    tool_calls = getattr(msg, "tool_calls", None) or []
    if tool_calls:
        assistant_msg["tool_calls"] = [
            {
                "id": tc.id,
                "type": "function",
                "function": {
                    "name": tc.function.name,
                    "arguments": tc.function.arguments,
                },
            }
            for tc in tool_calls
        ]
    return assistant_msg
