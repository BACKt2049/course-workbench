"""Stdlib-only multi-backend LLM client for WeChat Agent Bridge.

Supports:
- Local Ollama (`/api/tags`, `/api/chat`)
- DeepSeek official API (OpenAI-compatible)
- Local OpenAI-compatible servers (LM Studio / vLLM / llama.cpp)
- Custom OpenAI-compatible cloud APIs (SiliconFlow / DashScope / Moonshot / OpenAI)

Zero external pip dependencies. Never leaks raw API keys in logs or exceptions.
"""

from __future__ import annotations

import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from bridge.http_client import NoRedirect as NoModelRedirect, opener_for_url
from typing import Any

LLM_PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "rules": {
        "label": "内置本地规则（免费 · 离线立即可用）",
        "default_url": "",
        "default_model": "local-rules",
        "suggested_models": ["local-rules"],
        "requires_api_key": False,
        "privacy_hint": "完全在本机按规则识别截止时间与行动要求，无需安装 Ollama 或填写 API Key。",
    },
    "ollama": {
        "label": "本地部署 · Ollama（完全离线免费）",
        "default_url": "http://127.0.0.1:11434",
        "default_model": "qwen2.5:7b",
        "suggested_models": [],
        "requires_api_key": False,
        "privacy_hint": "完全在本机运行，聊天记录绝不离开你的电脑，无需 API Key 且零费用。",
    },
    "deepseek": {
        "label": "DeepSeek 官方 API",
        # Official docs: https://api-docs.deepseek.com/ (Base URL without /v1)
        "default_url": "https://api.deepseek.com",
        "default_model": "deepseek-flash",
        "suggested_models": [],
        "requires_api_key": True,
        "privacy_hint": "仅将过滤后的新消息摘要加密发送至 DeepSeek 官方 API 提炼待办，按量计费。",
    },
    "local_openai": {
        "label": "本地部署 · LM Studio / vLLM（OpenAI 兼容）",
        "default_url": "http://127.0.0.1:1234/v1",
        "default_model": "qwen2.5-7b-instruct",
        "suggested_models": [],
        "requires_api_key": False,
        "privacy_hint": "连接本机或局域网 OpenAI 兼容推理服务，数据不出内网，API Key 选填。",
    },
    "openai_compatible": {
        "label": "自定义 OpenAI 兼容 API（硅基流动/通义/Kimi等）",
        "default_url": "https://api.openai.com/v1",
        "default_model": "gpt-4o-mini",
        "suggested_models": [],
        "requires_api_key": True,
        "privacy_hint": "仅将过滤后的新消息摘要发送至你配置的自定义云端 API 服务商。",
    },
}

CLOUD_MODEL_TEMPLATES = [
    dict(id="deepseek", label="DeepSeek 官方", backend="deepseek",
         base_url="https://api.deepseek.com", model="deepseek-flash"),
    dict(id="zhipu", label="智谱 GLM", backend="openai_compatible",
         base_url="https://open.bigmodel.cn/api/paas/v4", model="glm-4.5-air", models=["glm-4.5-air", "glm-4-flash"]),
    dict(id="dashscope", label="通义千问 DashScope", backend="openai_compatible",
         base_url="https://dashscope.aliyuncs.com/compatible-mode/v1", model="qwen-plus"),
    dict(id="siliconflow", label="硅基流动 SiliconFlow", backend="openai_compatible",
         base_url="https://api.siliconflow.cn/v1", model="Qwen/Qwen2.5-7B-Instruct"),
    dict(id="gateway", label="自定义 OpenAI 兼容 API", backend="openai_compatible", base_url="", model=""),
]

_THINK_BLOCK_RE = re.compile(r"<think\b[^>]*>.*?</think>", flags=re.IGNORECASE | re.DOTALL)
_VERSION_SUFFIX_RE = re.compile(r"/v\d+$", flags=re.IGNORECASE)


def mask_api_key(key: str) -> str:
    """Safely mask secret API keys (e.g. `key-a***9f`) for UI display and logs."""
    raw = str(key or "").strip()
    if not raw:
        return ""
    if len(raw) <= 4:
        return "***"
    if len(raw) <= 8:
        return f"{raw[:2]}***{raw[-1:]}"
    return f"{raw[:5]}***{raw[-2:]}"


def _strip_openai_endpoint_tail(base_url: str) -> tuple[str, bool]:
    """Strip trailing `/chat/completions` or `/models` and report whether a version path exists."""
    url = str(base_url or "").strip().rstrip("/")
    if not url:
        return "", False
    lower = url.lower()
    had_explicit_endpoint = False
    for suffix in ("/chat/completions", "/models"):
        if lower.endswith(suffix):
            url = url[: -len(suffix)].rstrip("/")
            lower = url.lower()
            had_explicit_endpoint = True
            break
    has_version = bool(_VERSION_SUFFIX_RE.search(url))
    return url, (has_version or had_explicit_endpoint)


def _is_official_deepseek(url: str) -> bool:
    try:
        parts = urllib.parse.urlsplit(str(url or "").strip())
    except ValueError:
        return False
    return parts.scheme.lower() == "https" and (parts.hostname or "").lower() == "api.deepseek.com"


def normalize_deepseek_base_url(url: str) -> str:
    """Return the canonical official DeepSeek base URL from https://api-docs.deepseek.com/.

    The official base URL is https://api.deepseek.com (the legacy /v1 suffix and
    /chat/completions or /models tails are accepted and removed).
    """
    raw = str(url or "").strip().rstrip("/")
    if not raw:
        return ""
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return raw
    if parts.scheme.lower() != "https" or (parts.hostname or "").lower() != "api.deepseek.com":
        return raw
    path = parts.path.rstrip("/")
    lower = path.lower()
    for suffix in ("/chat/completions", "/models"):
        if lower.endswith(suffix):
            path = path[:-len(suffix)]
            lower = path.lower()
            break
    if lower in ("", "/v1"):
        return "https://api.deepseek.com"
    if lower == "/beta":
        return "https://api.deepseek.com/beta"
    return f"https://api.deepseek.com{path}"


def normalize_openai_chat_url(base_url: str) -> str:
    """Normalize an OpenAI-compatible base URL into `.../chat/completions` without double `/v1`."""
    raw = str(base_url or "").strip().rstrip("/")
    if not raw:
        return ""
    if _is_official_deepseek(raw):
        return normalize_deepseek_base_url(raw) + "/chat/completions"
    if raw.lower().endswith("/chat/completions"):
        return raw
    root, keep_root = _strip_openai_endpoint_tail(raw)
    if not root:
        return ""
    if keep_root:
        return f"{root}/chat/completions"
    return f"{root}/v1/chat/completions"


def normalize_openai_models_url(base_url: str) -> str:
    """Normalize an OpenAI-compatible base URL into `.../models` without double `/v1`."""
    raw = str(base_url or "").strip().rstrip("/")
    if not raw:
        return ""
    if _is_official_deepseek(raw):
        return normalize_deepseek_base_url(raw) + "/models"
    if raw.lower().endswith("/models"):
        return raw
    root, keep_root = _strip_openai_endpoint_tail(raw)
    if not root:
        return ""
    if keep_root:
        return f"{root}/models"
    return f"{root}/v1/models"


def _opener_for_url(url: str) -> urllib.request.OpenerDirector:
    return opener_for_url(url, NoModelRedirect())


def _official_origin(url, hostname):
    parts = urllib.parse.urlsplit(url)
    return parts.scheme == "https" and parts.netloc.lower() in (hostname, hostname + ":443")


def resolve_llm_settings(config: dict[str, Any] | None) -> dict[str, Any]:
    """Resolve effective LLM settings from `auto_worker.json` with env fallbacks."""
    from .model_profiles import read_secret

    cfg = dict(config) if isinstance(config, dict) else {}
    backend = str(cfg.get("backend") or "ollama").strip().lower()
    preset = LLM_PROVIDER_PRESETS.get(backend)
    ollama_models_dir = str(cfg.get("ollama_models_dir") or os.environ.get("OLLAMA_MODELS", "")).strip()
    keep_alive = str(cfg.get("keep_alive") or "30s").strip()

    raw_timeout = cfg.get("timeout_sec")
    default_timeout = 90.0 if backend in ("ollama", "local_openai") else 45.0
    try:
        timeout_sec = float(raw_timeout) if raw_timeout not in (None, "") else default_timeout
    except (TypeError, ValueError):
        timeout_sec = default_timeout
    if timeout_sec <= 0:
        timeout_sec = default_timeout

    if backend == "rules":
        base_url = api_key = ""
        model = preset["default_model"]
        requires_api_key = False
        provider_label = preset["label"]
    elif backend == "deepseek":
        p = LLM_PROVIDER_PRESETS["deepseek"]
        base_url = normalize_deepseek_base_url(str(cfg.get("deepseek_url") or p["default_url"]).strip())
        model = str(cfg.get("deepseek_model") or p["default_model"]).strip()
        fallback = os.environ.get("DEEPSEEK_API_KEY", "").strip() if _official_origin(base_url, "api.deepseek.com") else ""
        api_key = read_secret(cfg, "deepseek_api_key", fallback)
        requires_api_key = bool(p["requires_api_key"])
        provider_label = str(p["label"])
    elif backend == "local_openai":
        p = LLM_PROVIDER_PRESETS["local_openai"]
        base_url = str(cfg.get("api_base_url") or p["default_url"]).strip()
        model = str(cfg.get("api_model") or p["default_model"]).strip()
        api_key = read_secret(cfg)
        requires_api_key = bool(p["requires_api_key"])
        provider_label = str(p["label"])
    elif backend == "openai_compatible":
        p = LLM_PROVIDER_PRESETS["openai_compatible"]
        base_url = str(cfg.get("api_base_url") or p["default_url"]).strip()
        model = str(cfg.get("api_model") or p["default_model"]).strip()
        fallback = os.environ.get("OPENAI_API_KEY", "").strip() if _official_origin(base_url, "api.openai.com") else ""
        api_key = read_secret(cfg, fallback=fallback)
        requires_api_key = bool(p["requires_api_key"])
        provider_label = str(p["label"])
    elif backend == "ollama":
        p = LLM_PROVIDER_PRESETS["ollama"]
        base_url = str(cfg.get("ollama_url") or p["default_url"]).strip()
        model = str(cfg.get("model") or p["default_model"]).strip()
        api_key = ""
        requires_api_key = bool(p["requires_api_key"])
        provider_label = str(p["label"])
    else:
        p = preset or LLM_PROVIDER_PRESETS["ollama"]
        base_url = str(cfg.get("api_base_url") or cfg.get("ollama_url") or p["default_url"]).strip()
        model = str(cfg.get("model") or cfg.get("api_model") or p["default_model"]).strip()
        api_key = read_secret(cfg)
        requires_api_key = bool(p.get("requires_api_key", False))
        provider_label = str(p.get("label") or backend)

    return {
        "backend": backend,
        "base_url": base_url,
        "model": model,
        "api_key": api_key,
        "timeout_sec": timeout_sec,
        "ollama_models_dir": ollama_models_dir,
        "requires_api_key": requires_api_key,
        "provider_label": provider_label,
        "keep_alive": keep_alive,
    }


def _ensure_resolved(settings: dict[str, Any] | None) -> dict[str, Any]:
    if isinstance(settings, dict) and "base_url" in settings and "backend" in settings and "model" in settings:
        resolved = dict(settings)
        backend = str(resolved.get("backend") or "ollama").strip().lower()
        preset = LLM_PROVIDER_PRESETS.get(backend, {})
        resolved["backend"] = backend
        resolved.setdefault("api_key", "")
        resolved.setdefault("timeout_sec", 90.0 if backend in ("ollama", "local_openai") else 45.0)
        resolved.setdefault("requires_api_key", bool(preset.get("requires_api_key", False)))
        resolved.setdefault("provider_label", str(preset.get("label") or backend))
        resolved.setdefault("ollama_models_dir", os.environ.get("OLLAMA_MODELS", "").strip())
        resolved.setdefault("keep_alive", "30s")
        return resolved
    return resolve_llm_settings(settings)


def strip_thinking_blocks(text: str) -> str:
    """Strip `<think>...</think>` blocks emitted by DeepSeek-R1 / Qwen3 thinking models."""
    cleaned = _THINK_BLOCK_RE.sub("", str(text or ""))
    # Handle truncated unclosed `<think>` prefix if JSON appears after or no closing tag exists
    if re.match(r"^\s*<think\b[^>]*>", cleaned, flags=re.IGNORECASE):
        brace_idx = cleaned.find("{")
        if brace_idx != -1:
            cleaned = cleaned[brace_idx:]
        else:
            cleaned = re.sub(r"^\s*<think\b[^>]*>", "", cleaned, flags=re.IGNORECASE)
    return cleaned.strip()


class LLMOutputError(ValueError):
    messages = {
        "empty_content": "模型未返回内容",
        "reasoning_exhausted": "推理耗尽输出额度",
        "truncated_json": "模型输出被截断",
        "invalid_json": "模型输出不是有效 JSON",
        "non_object_json": "模型返回格式不是 JSON 对象",
        "missing_tasks_key": "模型返回缺少 tasks 字段",
        "invalid_tasks_type": "模型返回的 tasks 字段不是列表",
        "missing_completed_key": "模型返回缺少 completed 字段",
        "invalid_completed_type": "模型返回的 completed 字段不是列表",
    }

    def __init__(self, code):
        self.code = code if code in self.messages else "invalid_json"
        super().__init__(self.messages[self.code])


def llm_http_status(exc):
    """Return only an HTTP status, never request URLs, headers or response text."""
    for error in (exc, exc.__cause__):
        if isinstance(error, urllib.error.HTTPError) and isinstance(error.code, int) and 400 <= error.code < 600:
            return int(error.code)
    return None


def llm_error_code(exc):
    status = llm_http_status(exc)
    if status:
        return f"HTTP {status}"
    if isinstance(exc, LLMOutputError) and exc.code in LLMOutputError.messages:
        return "ValueError:" + exc.code
    name = type(exc).__name__
    return name if re.fullmatch(r"[A-Za-z]{0,48}(?:Error|Exception|Timeout)", name) else "Exception"


def extract_json_object(raw_text: str, *, strict: bool = False) -> dict[str, Any]:
    """Extract a JSON object from LLM text, safely handling `<think>` tags and code fences."""
    text = strip_thinking_blocks(raw_text)
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
        if strict:
            raise LLMOutputError("non_object_json")
        if isinstance(parsed, list):
            return {"tasks": parsed}
    except json.JSONDecodeError:
        # Never salvage a complete inner object from a truncated array or envelope.
        if strict and text.lstrip().startswith(("{", "[")):
            raise LLMOutputError("invalid_json") from None
        match = re.search(r"\{.*\}", text, flags=re.DOTALL)
        if match:
            try:
                parsed = json.loads(match.group(0))
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
    if strict:
        raise LLMOutputError("invalid_json" if text else "empty_content")
    return {}


def _read_http_error_body(exc: urllib.error.HTTPError) -> str:
    try:
        body = exc.read().decode("utf-8", errors="replace").strip()
    except Exception:
        body = ""
    return body[:300]


def _connection_hint(backend: str) -> str:
    if backend == "deepseek":
        return "DeepSeek 官方 API 的 Base URL 应为 https://api.deepseek.com（官方文档不再使用 /v1；旧地址会自动规范化）。"
    if backend == "ollama":
        return "Ollama 默认地址为 http://127.0.0.1:11434，请确认服务已启动。"
    if backend == "local_openai":
        return "LM Studio 默认地址为 http://127.0.0.1:1234/v1；vLLM 等通常以 /v1 结尾。"
    return "OpenAI 兼容服务通常填写以 /v1 结尾的 Base URL，请以服务商文档为准。"


def _format_connection_error(exc: Exception, *, backend: str = "", listing: bool = False) -> str:
    """Convert network/HTTP exceptions into concise Chinese diagnostics without leaking secrets."""
    hint = _connection_hint(backend)
    if isinstance(exc, urllib.error.HTTPError):
        code = int(getattr(exc, "code", 0) or 0)
        if code == 401:
            return ("API Key 无效或未被服务商接受（HTTP 401）。请核对：① API Key 是否复制完整、未过期；"
                    f"② 接口地址与密钥是否属于同一服务商；③ 账户是否有调用权限。{hint}")
        if code == 402:
            return "账户余额不足（HTTP 402）。请先到服务商控制台充值后重试。"
        if code == 403:
            return "无权访问该接口或模型（HTTP 403）。请检查 API Key 权限，以及账户是否已开通对应模型。"
        if code == 404:
            if listing:
                return ("接口地址错误或服务商不支持模型列表接口（HTTP 404）。"
                        f"请检查 Base URL 是否填写正确。{hint}")
            return ("接口地址或模型不可用（HTTP 404）。请先点击「获取模型」，从服务商返回的列表中选择模型；"
                    f"若列表也无法获取，请检查 Base URL。{hint}")
        if code == 429:
            return "请求过于频繁或配额受限（HTTP 429）。请稍后重试，或检查账户配额与限流设置。"
        if 500 <= code <= 599:
            return f"服务商暂时不可用（HTTP {code}）。请稍后重试，并确认服务商服务状态。"
        return f"接口返回异常（HTTP {code}）。请检查接口地址、API Key 与服务商状态。"

    if isinstance(exc, json.JSONDecodeError):
        return "服务商返回的内容不是有效 JSON，可能接口地址指向了网页或代理返回了错误页面。" + hint

    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "连接超时。请检查网络、系统代理、防火墙或目标服务是否响应。"

    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, (TimeoutError, socket.timeout)) or "timed out" in str(reason).lower():
            return "连接超时。请检查网络、系统代理、防火墙或目标服务是否响应。"
        lower = str(reason).lower()
        if "refused" in lower or "10061" in lower or "actively refused" in lower:
            if backend == "ollama":
                return "连接被拒绝：本地 Ollama 服务未启动（默认端口 11434），请先启动 Ollama 后再获取模型。"
            if backend == "local_openai":
                return "连接被拒绝：本地 OpenAI 兼容服务未启动或端口填写有误，请先启动服务。"
            return f"连接被拒绝。请检查接口地址、端口与网络；{hint}"
        return f"网络请求失败（{type(reason).__name__}）。请检查网络、代理与 DNS；{hint}"

    if "timed out" in str(exc).lower():
        return "连接超时。请检查网络、系统代理、防火墙或目标服务是否响应。"
    return f"请求异常（{type(exc).__name__}）。请检查接口地址与网络后重试。"


def list_available_models(settings: dict[str, Any], timeout_sec: float = 8.0) -> dict[str, Any]:
    """Query available model names from Ollama `/api/tags` or OpenAI-compatible `/models`."""
    cfg = _ensure_resolved(settings)
    backend = cfg["backend"]
    base_url = str(cfg.get("base_url") or "").strip()
    api_key = str(cfg.get("api_key") or "").strip()

    if backend == "rules":
        return {"ok": True, "models": ["local-rules"], "error": ""}
    if not base_url:
        return {"ok": False, "models": [], "error": "请先填写接口地址（Base URL）。"}

    headers = {"Accept": "application/json"}
    if backend == "ollama":
        url = f"{base_url.rstrip('/')}/api/tags"
    else:
        url = normalize_openai_models_url(base_url)
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

    req = urllib.request.Request(url, headers=headers, method="GET")
    opener = _opener_for_url(url)
    try:
        with opener.open(req, timeout=timeout_sec) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception as exc:
        return {
            "ok": False,
            "models": [],
            "error": _format_connection_error(exc, backend=backend, listing=True),
        }

    models: list[str] = []
    seen: set[str] = set()
    if backend == "ollama":
        raw_items = data.get("models") if isinstance(data, dict) else []
        for item in raw_items or []:
            name = str((item or {}).get("name") or "").strip() if isinstance(item, dict) else ""
            if name and name not in seen:
                seen.add(name)
                models.append(name)
    else:
        raw_items = data.get("data") if isinstance(data, dict) else (data if isinstance(data, list) else [])
        for item in raw_items or []:
            if isinstance(item, dict):
                mid = str(item.get("id") or item.get("name") or "").strip()
            else:
                mid = str(item or "").strip()
            if mid and mid not in seen:
                seen.add(mid)
                models.append(mid)
    if backend != "ollama" and not models:
        return {
            "ok": False,
            "models": [],
            "error": "服务商返回了空模型列表。请确认 API Key 已开通模型权限，并确认该接口支持 /models；"
                     + _connection_hint(backend),
        }
    return {"ok": True, "models": models, "error": ""}


def _ollama_model_installed(target_model: str, installed_models: list[str]) -> bool:
    target = str(target_model or "").strip().lower()
    if not target:
        return False
    lowered = {m.strip().lower() for m in installed_models if m}
    if target in lowered:
        return True
    if ":" not in target and f"{target}:latest" in lowered:
        return True
    return False


def test_llm_connection(settings: dict[str, Any], timeout_sec: float = 15.0) -> dict[str, Any]:
    """Perform a lightweight real connectivity test for the configured LLM provider."""
    cfg = _ensure_resolved(settings)
    backend = cfg["backend"]
    base_url = str(cfg.get("base_url") or "").strip()
    model = str(cfg.get("model") or "").strip()
    api_key = str(cfg.get("api_key") or "").strip()
    requires_api_key = bool(cfg.get("requires_api_key"))

    if backend == "rules":
        return dict(ok=True, engine_state="offline_ready", latency_ms=0, message="内置本地规则已就绪", models=[])

    t0 = time.perf_counter()
    if not base_url:
        return {"ok": False, "latency_ms": 0, "message": "请先填写接口地址（Base URL）。", "models": []}
    if not model:
        return {"ok": False, "latency_ms": 0,
                "message": "请先点击「获取模型」，并从服务商返回的模型列表中选择模型；不支持手动填写模型名称。",
                "models": []}

    if backend == "ollama":
        res = list_available_models(cfg, timeout_sec=timeout_sec)
        latency_ms = int((time.perf_counter() - t0) * 1000)
        if not res["ok"]:
            return {"ok": False, "engine_state": "offline", "latency_ms": latency_ms, "message": res["error"], "models": []}
        models = res["models"]
        if not models:
            return {
                "ok": False,
                "latency_ms": latency_ms,
                "engine_state": "model_missing",
                "message": "Ollama 服务已运行，但尚未安装任何模型。请先运行 `ollama pull <模型名>` 安装模型，再点击「获取模型」重新选择。",
                "models": [],
            }
        if _ollama_model_installed(model, models):
            return {
                "ok": True,
                "latency_ms": latency_ms,
                "engine_state": "ready",
                "message": f"连接成功！Ollama 已就绪，模型「{model}」已安装（共 {len(models)} 个本地模型）。",
                "models": models,
            }
        installed_hint = "、".join(models[:6]) if models else "（当前尚未拉取任何模型）"
        return {
            "ok": False,
            "latency_ms": latency_ms,
            "engine_state": "model_missing",
            "message": f"Ollama 服务已运行，但未找到模型「{model}」。请先运行 `ollama pull {model}`，或选择已安装模型：{installed_hint}。",
            "models": models,
        }

    if requires_api_key and not api_key:
        return {
            "ok": False,
            "latency_ms": 0,
            "message": "请先填写该服务的 API Key（或配置对应环境变量）；若已保存密钥，请勾选保留原密钥后再测试连接。",
            "models": [],
        }

    listed = list_available_models(cfg, timeout_sec=timeout_sec)
    latency_ms = int((time.perf_counter() - t0) * 1000)
    if not listed["ok"]:
        return {
            "ok": False,
            "engine_state": "failed",
            "latency_ms": latency_ms,
            "message": "获取模型列表失败，未发送测试请求：" + listed["error"],
            "models": [],
        }
    models = listed["models"]
    if model not in models:
        available = "、".join(models[:8])
        return {
            "ok": False,
            "engine_state": "failed",
            "latency_ms": latency_ms,
            "message": f"模型「{model}」不在服务商返回的模型列表中（共 {len(models)} 个可用模型）。"
                       f"可用模型：{available or '（空）'}。请点击「获取模型」重新选择，不能手动填写模型。",
            "models": models,
        }

    chat_url = normalize_openai_chat_url(base_url)
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "Reply OK"}],
        "max_tokens": 8,
    }
    req = urllib.request.Request(
        chat_url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    opener = _opener_for_url(chat_url)
    try:
        with opener.open(req, timeout=timeout_sec) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception as exc:
        latency_ms = int((time.perf_counter() - t0) * 1000)
        return {
            "ok": False,
            "latency_ms": latency_ms,
            "message": _format_connection_error(exc, backend=backend),
            "models": [],
        }

    latency_ms = int((time.perf_counter() - t0) * 1000)
    if not isinstance(body, dict) or not (body.get("choices") or body.get("id")):
        return {
            "ok": False,
            "latency_ms": latency_ms,
            "message": "接口已响应，但返回格式不符合 OpenAI Chat Completions 协议。请确认该地址是 OpenAI 兼容接口，而不是网页或其他 API。",
            "models": models,
        }

    return {
        "ok": True,
        "latency_ms": latency_ms,
        "message": f"连接成功！模型「{model}」响应正常（耗时 {latency_ms} ms）。",
        "models": models,
    }


def ollama_payload(model, system, user, *, keep_alive, schema, temperature, tokens, context):
    return {
        "model": model, "stream": False, "keep_alive": keep_alive, "format": schema,
        "options": {"temperature": temperature, "num_predict": tokens, "num_ctx": context},
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
    }


def post_json(open_request, url, payload, timeout, headers=None):
    req = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                 headers={"Content-Type": "application/json", **(headers or {})}, method="POST")
    with open_request(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def complete_object(post, payload, *, ollama=False):
    """At most one larger output window, shared by both worker transports."""
    tokens = int(payload["options"]["num_predict"] if ollama else payload["max_tokens"])
    for attempt in range(2):
        try:
            data = post(payload)
        except (json.JSONDecodeError, RecursionError):
            raise LLMOutputError("invalid_json") from None
        if not isinstance(data, dict):
            raise LLMOutputError("non_object_json")
        choices = data.get("choices")
        choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
        message = (data if ollama else choice).get("message")
        message = message if isinstance(message, dict) else {}
        limited = (data.get("done_reason") if ollama else choice.get("finish_reason")) == "length"
        if limited and not attempt and tokens < 4096:
            tokens = min(max(tokens * 2, 3072), 4096)
            if ollama:
                payload = dict(payload, options=dict(payload["options"], num_predict=tokens))
            else:
                payload = dict(payload, max_tokens=tokens)
            continue
        content = str(message.get("content") or "").strip()
        if limited and not content and (message.get("reasoning_content") or message.get("reasoning")):
            raise LLMOutputError("reasoning_exhausted")
        try:
            return extract_json_object(content, strict=True)
        except (LLMOutputError, RecursionError) as exc:
            if limited:
                raise LLMOutputError("truncated_json") from None
            if isinstance(exc, RecursionError):
                raise LLMOutputError("invalid_json") from None
            raise


def chat_json_completion(
    settings: dict[str, Any],
    system_prompt: str,
    user_prompt: str,
    *,
    temperature: float = 0.05,
    max_tokens: int = 1024,
    num_ctx: int = 4096,
    ollama_format: Any = None,
) -> dict[str, Any]:
    """Call Ollama `/api/chat` or OpenAI-compatible `/chat/completions` and return parsed JSON dict."""
    cfg = _ensure_resolved(settings)
    backend = cfg["backend"]
    base_url = str(cfg.get("base_url") or "").strip()
    model = str(cfg.get("model") or "").strip()
    api_key = str(cfg.get("api_key") or "").strip()
    timeout_sec = float(cfg.get("timeout_sec") or (90.0 if backend in ("ollama", "local_openai") else 45.0))

    if backend == "rules":
        raise ValueError("内置规则不提供模型接口")
    if backend == "ollama":
        url = f"{base_url.rstrip('/')}/api/chat"
        payload = ollama_payload(
            model, system_prompt, user_prompt, keep_alive=str(cfg.get("keep_alive") or "30s"),
            schema=ollama_format if ollama_format is not None else "json", temperature=temperature,
            tokens=max_tokens, context=num_ctx,
        )
        opener = _opener_for_url(url)
        try:
            return complete_object(lambda body: post_json(opener.open, url, body, timeout_sec), payload, ollama=True)
        except LLMOutputError:
            raise
        except Exception as exc:
            raise RuntimeError(_format_connection_error(exc, backend="ollama")) from exc

    if cfg.get("requires_api_key") and not api_key:
        raise RuntimeError(f"未配置 {cfg.get('provider_label') or backend} 的 API Key")

    chat_url = normalize_openai_chat_url(base_url)
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    base_payload: dict[str, Any] = {
        "model": model,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    opener = _opener_for_url(chat_url)

    use_format = True

    def _post(body_obj: dict[str, Any]) -> dict[str, Any]:
        nonlocal use_format
        if use_format:
            try:
                return post_json(opener.open, chat_url, dict(body_obj, response_format={"type": "json_object"}),
                                 timeout_sec, headers)
            except urllib.error.HTTPError as exc:
                err_body = _read_http_error_body(exc).lower()
                if exc.code not in (400, 422) and not any(
                    tok in err_body for tok in ("response_format", "json_object", "not supported", "unsupported")
                ):
                    raise
                use_format = False
        return post_json(opener.open, chat_url, body_obj, timeout_sec, headers)

    try:
        return complete_object(_post, base_payload)
    except LLMOutputError:
        raise
    except Exception as exc:
        raise RuntimeError(_format_connection_error(exc, backend=backend)) from exc
