"""Preserve QQ provider settings and client API while sharing the bridge transport."""

from __future__ import annotations

from copy import deepcopy
import os
from typing import Any

from bridge import llm_client as _shared
from bridge.llm_client import (
    extract_json_object as extract_json_object,
    mask_api_key as mask_api_key,
    normalize_openai_chat_url as normalize_openai_chat_url,
    normalize_openai_models_url as normalize_openai_models_url,
    strip_thinking_blocks as strip_thinking_blocks,
)

# Preserve the QQ picker order and defaults without sharing mutable preset values.
LLM_PROVIDER_PRESETS = {
    name: deepcopy(_shared.LLM_PROVIDER_PRESETS[name])
    for name in ("ollama", "local_openai", "deepseek", "openai_compatible")
}
LLM_PROVIDER_PRESETS["ollama"]["privacy_hint"] = "完全在本机运行，QQ 群聊摘要绝不离开你的电脑，无需 API Key 且零费用。"
LLM_PROVIDER_PRESETS["deepseek"]["privacy_hint"] = "仅将过滤水群后的精华消息摘要发送至 DeepSeek 官方 API 提炼待办。"
LLM_PROVIDER_PRESETS["openai_compatible"]["default_model"] = "deepseek-flash"


def resolve_llm_settings(config: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize LLM settings from either top-level `config` (`config['llm']`) or flat dict."""
    raw_cfg = dict(config) if isinstance(config, dict) else {}
    cfg = dict(raw_cfg["llm"]) if isinstance(raw_cfg.get("llm"), dict) else raw_cfg

    provider = str(cfg.get("provider") or cfg.get("backend") or "ollama").strip().lower()
    preset = LLM_PROVIDER_PRESETS.get(provider, LLM_PROVIDER_PRESETS["ollama"])

    base_url = str(cfg.get("base_url") or preset["default_url"]).strip()
    model = str(cfg.get("model") or preset["default_model"]).strip()
    api_key = str(cfg.get("api_key") or "").strip()
    if not api_key:
        if provider == "deepseek":
            api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
        elif provider == "openai_compatible":
            api_key = os.environ.get("OPENAI_API_KEY", "").strip()

    raw_timeout = cfg.get("timeout_sec")
    default_timeout = 60.0 if provider in ("ollama", "local_openai") else 45.0
    try:
        timeout_sec = float(raw_timeout) if raw_timeout not in (None, "") else default_timeout
    except (TypeError, ValueError):
        timeout_sec = default_timeout
    if timeout_sec <= 0:
        timeout_sec = default_timeout

    return {
        "provider": provider,
        "base_url": base_url,
        "model": model,
        "api_key": api_key,
        "timeout_sec": timeout_sec,
        "keep_alive": str(cfg.get("keep_alive") or "30s").strip(),
        "requires_api_key": bool(preset.get("requires_api_key", False)),
        "provider_label": str(preset.get("label") or provider),
    }


class LLMClient:
    """Unified multi-backend LLM client (`ollama`, `local_openai`, `deepseek`, `openai_compatible`)."""

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.settings = resolve_llm_settings(config)

    @property
    def provider(self) -> str:
        return str(self.settings["provider"])

    @property
    def base_url(self) -> str:
        return str(self.settings["base_url"])

    @property
    def model(self) -> str:
        return str(self.settings["model"])

    def _bridge_settings(self) -> dict[str, Any]:
        return dict(self.settings, backend=self.provider)

    def fetch_models(self, timeout_sec: float = 8.0) -> dict[str, Any]:
        return _shared.list_available_models(self._bridge_settings(), timeout_sec)

    def test_connection(self, timeout_sec: float = 15.0) -> dict[str, Any]:
        return _shared.test_llm_connection(self._bridge_settings(), timeout_sec)

    def chat_json(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float = 0.05,
        max_tokens: int = 1024,
        num_ctx: int = 4096,
        ollama_format: Any = None,
    ) -> dict[str, Any]:
        return _shared.chat_json_completion(
            self._bridge_settings(), system_prompt, user_prompt,
            temperature=temperature, max_tokens=max_tokens, num_ctx=num_ctx, ollama_format=ollama_format,
        )


def list_available_models(config: dict[str, Any] | None, timeout_sec: float = 8.0) -> dict[str, Any]:
    return LLMClient(config).fetch_models(timeout_sec=timeout_sec)


def test_llm_connection(config: dict[str, Any] | None, timeout_sec: float = 15.0) -> dict[str, Any]:
    return LLMClient(config).test_connection(timeout_sec=timeout_sec)


def chat_json_completion(
    config: dict[str, Any] | None,
    system_prompt: str,
    user_prompt: str,
    *,
    temperature: float = 0.05,
    max_tokens: int = 1024,
    num_ctx: int = 4096,
    ollama_format: Any = None,
) -> dict[str, Any]:
    return LLMClient(config).chat_json(
        system_prompt,
        user_prompt,
        temperature=temperature,
        max_tokens=max_tokens,
        num_ctx=num_ctx,
        ollama_format=ollama_format,
    )
