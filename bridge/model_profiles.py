"""Provider drafts and preflight checks for the desktop inference settings."""

from urllib.parse import urlsplit
import base64
import sys
from .llm_client import LLM_PROVIDER_PRESETS, normalize_openai_chat_url

ZHIPU_URL = "https://open.bigmodel.cn/api/paas/v4"
PRESETS = dict(LLM_PROVIDER_PRESETS)
PRESETS["zhipu"] = dict(
    PRESETS["openai_compatible"],
    default_url=ZHIPU_URL,
    default_model="",
    suggested_models=[],
    privacy_hint="请填写智谱开放平台的模型 ID 和该平台的 API Key。",
)
PRESETS["gateway"] = dict(PRESETS["openai_compatible"], default_url="", default_model="", suggested_models=[])


def runtime_backend(code):
    return "openai_compatible" if code in ("zhipu", "gateway") else code


def validate_profile(code, url, model):
    if code not in PRESETS:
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
    if host == "api.openai.com" and model.lower().startswith(("glm", "deepseek", "qwen", "moonshot")):
        return "模型与地址不匹配。请切换智谱、DeepSeek 或兼容网关，再填写对应服务的密钥。"
    if url.rstrip("/").endswith(("/responses", "/messages")):
        return "当前使用 Chat Completions 协议，请填写兼容接口的基础地址。"
    return ""


def target(code, url):
    return url.rstrip("/") + "/api/chat" if code == "ollama" else normalize_openai_chat_url(url)


def pack(draft):
    result = dict(draft)
    if result.get("api_key") and sys.platform == "win32":
        import win32crypt

        secret = win32crypt.CryptProtectData(
            result.pop("api_key").encode(), "Model profile", None, None, None, 1
        )
        result["protected"] = base64.b64encode(secret).decode()
    return result


def unpack(profile):
    draft = dict(profile)
    secret = draft.pop("protected", None)
    if secret:
        try:
            import win32crypt

            draft["api_key"] = win32crypt.CryptUnprotectData(base64.b64decode(secret), None, None, None, 1)[
                1
            ].decode()
        except Exception:
            draft["api_key"] = ""
    return draft
