"""Shared provider drafts, preflight checks and worker credential storage."""

from urllib.parse import urlsplit
import base64
import re
import sys
from .llm_client import (
    CLOUD_MODEL_TEMPLATES, LLM_PROVIDER_PRESETS, normalize_deepseek_base_url, normalize_openai_chat_url,
)

PRESETS = dict(LLM_PROVIDER_PRESETS)
for template in CLOUD_MODEL_TEMPLATES:
    if template["backend"] == "openai_compatible":
        PRESETS[template["id"]] = dict(
            PRESETS["openai_compatible"], label=template["label"], default_url=template["base_url"],
            default_model=template["model"], suggested_models=template.get("models") or [template["model"]],
        )
ZHIPU_URL = PRESETS["zhipu"]["default_url"]


class SecretUnavailable(ValueError):
    """An existing protected credential could not be read. Abort the write."""


def runtime_backend(code):
    return "openai_compatible" if code in PRESETS and code not in LLM_PROVIDER_PRESETS else code


def validate_profile(code, url, model):
    if code == "rules" or code not in PRESETS:
        return ""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        _ = parts.port
    except ValueError:
        return "接口地址格式有误，请检查域名和端口。"
    if (
        not host
        or parts.scheme not in ("http", "https")
        or parts.username is not None
        or parts.query
        or parts.fragment
        or any(c.isspace() for c in url)
        or "\\" in url
    ):
        return "请输入完整的接口地址，密钥只填在 API Key 一栏。"
    local = host in {"localhost", "127.0.0.1", "::1"}
    if not local and parts.scheme != "https":
        return "远程接口请使用 HTTPS。"
    if code in ("ollama", "local_openai") and not local:
        return "本机引擎仅连接回环地址。远程服务请选择兼容网关。"
    if code == "zhipu" and host != "open.bigmodel.cn":
        return "智谱预设只连接 open.bigmodel.cn，其他域名请选择兼容网关。"
    if code == "deepseek":
        canonical = normalize_deepseek_base_url(url)
        if canonical not in ("https://api.deepseek.com", "https://api.deepseek.com/beta"):
            return ("DeepSeek 官方 API 的接口地址应为 https://api.deepseek.com（官方文档不使用 /v1）；"
                    "其他服务商请选择「自定义 OpenAI 兼容 API」并填写对应地址。")
    if host == "api.openai.com" and model.lower().startswith(("glm", "deepseek", "qwen", "moonshot")):
        return "模型与地址不匹配。请切换智谱、DeepSeek 或兼容网关，再填写对应服务的密钥。"
    if url.rstrip("/").endswith(("/responses", "/messages")):
        return "当前使用 Chat Completions 协议，请填写兼容接口的基础地址。"
    return ""


def validate_model_name(model):
    value = str(model or "").strip()
    if not value:
        return "请先点击「获取模型」，并从服务商返回的列表中选择模型；不支持手动填写模型。"
    if len(value) > 256 or not re.fullmatch(r"[\w.:/@+\-]+", value):
        return "模型名称包含无效字符，请从「获取模型」返回的列表中选择。"
    return ""


def target(code, url):
    if code == "rules":
        return "内置规则 · 离线可用"
    return url.rstrip("/") + "/api/chat" if code == "ollama" else normalize_openai_chat_url(url)


def protect_secret(value):
    """Never downgrade to plaintext if Windows protection is unavailable."""
    if not value or sys.platform != "win32":
        return value
    try:
        import win32crypt

        blob = win32crypt.CryptProtectData(value.encode(), "Model profile", None, None, None, 1)
        return base64.b64encode(blob).decode("ascii")
    except Exception:
        raise ValueError("Windows 无法保护模型密钥，未保存配置") from None


def unprotect_secret(value):
    if not value or sys.platform != "win32":
        return ""
    try:
        import win32crypt

        blob = base64.b64decode(value, validate=True)
        return win32crypt.CryptUnprotectData(blob, None, None, None, 1)[1].decode()
    except Exception:
        return ""


def read_secret(cfg, field="api_key", fallback=""):
    # Unreadable DPAPI data must never select an unrelated legacy or environment key.
    protected = field + "_protected"
    if protected in cfg:
        return unprotect_secret(cfg[protected])
    return str(cfg.get(field) or "").strip() or fallback


def pack(draft):
    result = dict(draft)
    if result.get("api_key") and sys.platform == "win32":
        result["protected"] = protect_secret(result.pop("api_key"))
    return result


def unpack(profile, *, require_readable=False):
    draft = dict(profile)
    if "protected" in draft:
        draft["api_key"] = unprotect_secret(draft.pop("protected"))
        if require_readable and not draft["api_key"]:
            raise SecretUnavailable("无法解密已保存的模型密钥，已保留配置")
    return draft


def same_endpoint(left, right):
    a, b = str(left or "").strip().rstrip("/"), str(right or "").strip().rstrip("/")
    if not a or not b:
        return a == b
    return a == b or normalize_openai_chat_url(a) == normalize_openai_chat_url(b)


def profile_id(backend, url):
    return next((t["id"] for t in CLOUD_MODEL_TEMPLATES
                 if t["backend"] == backend and t["base_url"] and same_endpoint(t["base_url"], url)), backend)


def active_profile(cfg):
    backend = cfg.get("backend", "ollama")
    active = cfg.get("active_profile")
    if active in PRESETS and runtime_backend(active) == backend:
        return active
    return profile_id(backend, cfg.get("api_base_url") or "")


def key_field(backend):
    return "deepseek_api_key" if backend == "deepseek" else "api_key"


def saved_key(cfg, profile, url, *, require_readable=False):
    saved = cfg.get("model_profiles", {}).get(profile, {})
    if not same_endpoint(saved.get("base_url", ""), url):
        return ""
    return unpack(saved, require_readable=require_readable).get("api_key", "")


def with_key(cfg, key):
    """Build an in-memory draft without credentials from a previous provider."""
    result = dict(cfg, api_key="", deepseek_api_key="")
    for field in ("api_key_protected", "deepseek_api_key_protected"):
        result.pop(field, None)
    if cfg.get("backend") in ("deepseek", "local_openai", "openai_compatible"):
        result[key_field(cfg["backend"])] = key
    return result


def apply_overrides(current, updates):
    """Merge worker CLI and desktop edits without carrying a key across endpoints."""
    draft = {**current, **updates}
    backend = draft["backend"]
    field = key_field(backend)
    url = "deepseek_url" if backend == "deepseek" else "api_base_url"
    changed = backend != current["backend"] or draft.get(url) != current.get(url)
    if changed and "active_profile" not in updates:
        draft.pop("active_profile", None)
    if field in updates:
        draft.pop(field + "_protected", None)
    elif changed:
        key = saved_key(current, active_profile(draft), draft.get(url) or "", require_readable=True)
        draft = with_key(draft, key)
    return for_storage(current, draft)


def for_storage(current, draft):
    """Seal the active and outgoing profiles only on an explicit save."""
    new_key = read_secret(draft, key_field(draft.get("backend")))
    result = with_key(draft, new_key)
    previous, active = active_profile(current), active_profile(draft)
    saved = dict(draft.get("model_profiles", {}))
    for field, url, model in (("deepseek_api_key", "deepseek_url", "deepseek_model"),
                              ("api_key", "api_base_url", "api_model")):
        old_key = read_secret(current, field)
        unreadable = field + "_protected" in current and not old_key
        # Older desktop builds duplicated DeepSeek credentials in both fields.
        if field == "deepseek_api_key":
            code = "deepseek"
        elif current.get("backend") in ("local_openai", "openai_compatible"):
            code = previous
        elif unreadable or (old_key and old_key != read_secret(current, "deepseek_api_key")):
            code = profile_id("openai_compatible", current.get(url) or "")
        else:
            continue
        if unreadable:
            # Allow explicit key replacement on the active profile; never lose an outgoing or unreplaced secret.
            if code != active or not new_key:
                raise SecretUnavailable("无法解密原模型密钥，已保留配置")
            continue
        if code != active and (old_key or code == previous):
            preset = PRESETS[code]
            saved[code] = pack(dict(base_url=current.get(url) or preset["default_url"],
                                    model=current.get(model) or preset["default_model"], api_key=old_key))
    if active in saved:
        archived = saved.pop(active)
        if not new_key:
            unpack(archived, require_readable=True)
    result["model_profiles"] = {code: pack(profile) for code, profile in saved.items()}
    if sys.platform == "win32":
        for field in ("api_key", "deepseek_api_key"):
            if result.get(field):
                result[field + "_protected"] = protect_secret(result[field])
                result[field] = ""
    return result
