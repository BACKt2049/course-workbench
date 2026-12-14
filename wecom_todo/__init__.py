"""企业微信待办助手 (wecom_todo) — 严格只读企业微信多通道 AI 待办提炼后端。"""

from __future__ import annotations

from importlib import import_module
from typing import Any

__version__ = "3.1.0"
APP_NAME = "企业微信待办助手"
APP_SLUG = "wecom-todo-studio"

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "SQLITE_HEADER": (".config", "SQLITE_HEADER"),
    "WeComConfig": (".config", "WeComConfig"),
    "get_wecom_home_dir": (".config", "get_wecom_home_dir"),
    "get_wecom_config_path": (".config", "get_wecom_config_path"),
    "get_default_drop_dir": (".config", "get_default_drop_dir"),
    "get_default_inbox_db_path": (".config", "get_default_inbox_db_path"),
    "load_wecom_config": (".config", "load_wecom_config"),
    "save_wecom_config": (".config", "save_wecom_config"),
    "discover_wxwork_accounts": (".config", "discover_wxwork_accounts"),
    "WXBizMsgCrypt": (".wecom_crypto", "WXBizMsgCrypt"),
    "WeComCryptoError": (".wecom_crypto", "WeComCryptoError"),
    "compute_signature": (".wecom_crypto", "compute_signature"),
    "verify_signature": (".wecom_crypto", "verify_signature"),
    "encrypt_message": (".wecom_crypto", "encrypt_message"),
    "decrypt_message": (".wecom_crypto", "decrypt_message"),
    "WeComInboxStore": (".wecom_callback", "WeComInboxStore"),
    "WeComCallbackServer": (".wecom_callback", "WeComCallbackServer"),
    "run_callback_server": (".wecom_callback", "run_callback_server"),
    "parse_wecom_xml_message": (".wecom_callback", "parse_wecom_xml_message"),
    "parse_wecom_webhook_json": (".wecom_callback", "parse_wecom_webhook_json"),
    "WeComLocalDBReader": (".wecom_local_db", "WeComLocalDBReader"),
    "WeComDropReader": (".wecom_local_db", "WeComDropReader"),
    "read_plaintext_wecom_sqlite": (".wecom_local_db", "read_plaintext_wecom_sqlite"),
    "decrypt_wecom_sqlcipher_db": (".wecom_local_db", "decrypt_wecom_sqlcipher_db"),
    "create_encrypted_test_wecom_db": (".wecom_local_db", "create_encrypted_test_wecom_db"),
    "parse_wecom_clipboard_text": (".wecom_uia_reader", "parse_wecom_clipboard_text"),
    "read_windows_clipboard_text": (".wecom_uia_reader", "read_windows_clipboard_text"),
    "capture_wecom_uia_snapshot": (".wecom_uia_reader", "capture_wecom_uia_snapshot"),
    "WeComMessage": (".wecom_source", "WeComMessage"),
    "WeComMessageSource": (".wecom_source", "WeComMessageSource"),
    "WeComSourceManager": (".wecom_source", "WeComSourceManager"),
}

__all__ = ["__version__", "APP_NAME", "APP_SLUG", *_LAZY_EXPORTS.keys()]


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = target
    mod = import_module(mod_name, __name__)
    return getattr(mod, attr_name)
