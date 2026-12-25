"""Unified WeChat + QQ + WeCom (企业微信) 3-Way Hybrid Sync Engine.

Orchestrates WeChat (`bridge.auto_todo_worker.run_single_cycle`), QQ
(`qq_todo.qq_source.QQSourceManager`), and WeCom (`wecom_todo.wecom_source.WeComMessageSource`)
into the single shared `~/.wechat-agent-bridge/inbox.db` (`InboxStore`), with
independent watermarks (`qq_hybrid_watermarks.json`, `wecom_hybrid_watermarks.json`)
and full partial-failure isolation so any offline source never blocks the others.
"""

from __future__ import annotations

import copy
import json
from bridge.json_files import read_object, write_json
import os
import re
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from . import auto_todo_worker, llm_client
from .config import DATA_DIR, ensure_data_dirs
from .extraction import normalize_inbox_priority
from .source_status import fetch_failures, error_kind, fetch_incomplete, fetch_summary
from .storage import InboxStore
from .task_prompt import ACK, EXTRACTION_CONTEXT, EXTRACTION_TOKENS

HYBRID_CONFIG_PATH = DATA_DIR / "hybrid_sources.json"
QQ_HYBRID_WATERMARKS_PATH = DATA_DIR / "qq_hybrid_watermarks.json"
WECOM_HYBRID_WATERMARKS_PATH = DATA_DIR / "wecom_hybrid_watermarks.json"

DEFAULT_HYBRID_CONFIG: dict[str, Any] = {
    "wechat_enabled": True,
    "qq_enabled": True,
    "wecom_enabled": True,
    "qq_source_mode": "auto",  # "auto" | "local_db" | "onebot"
    "qq_db_path": "",
    "qq_db_key": "",
    "qq_onebot_url": "http://127.0.0.1:3000",
    "qq_onebot_token": "",
    "qq_watch_groups": [],
    "qq_max_groups": 8,
    "qq_lookback_hours": 24,
    "wecom_source_mode": "auto",  # "auto" | "callback" | "local_db" | "uia" | "drop"
    "wecom_callback_host": "127.0.0.1",
    "wecom_callback_port": 18796,
    "wecom_data_dir": "",
    "wecom_db_key": "",
    "wecom_drop_dir": "",
    "wecom_inbox_db_path": "",
    "wecom_watch_groups": [],
    "wecom_max_groups": 8,
    "wecom_lookback_hours": 24,
    "wecom_uia_enabled": False,
    "wecom_clipboard_watch": False,
    "auto_check_updates": True,
}

WECOM_STRONG_SIGNAL_RE = auto_todo_worker.STRONG_SIGNAL_RE

WECOM_NOISE_EXACT = frozenset(
    {
        "收到",
        "好的",
        "好",
        "ok",
        "OK",
        "1",
        "+1",
        "辛苦了",
        "谢谢",
        "感谢",
        "哈哈",
        "哈哈哈",
        "已阅",
        "了解",
        "明白",
        "👍",
        "👌",
        "[图片]",
        "[表情]",
        "[动画表情]",
        "[语音]",
    }
)

WECOM_EXTRACT_SYSTEM_PROMPT = auto_todo_worker.SYSTEM_PROMPT
WECOM_TODO_JSON_SCHEMA = auto_todo_worker.TODO_JSON_SCHEMA


def default_hybrid_config() -> dict[str, Any]:
    return copy.deepcopy(DEFAULT_HYBRID_CONFIG)


def _normalize_hybrid_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    data = default_hybrid_config()
    if isinstance(raw, dict):
        for key in DEFAULT_HYBRID_CONFIG:
            if key in raw and raw[key] is not None:
                data[key] = copy.deepcopy(raw[key])

    mode = str(data.get("qq_source_mode") or "auto").strip().lower()
    data["qq_source_mode"] = mode if mode in ("auto", "local_db", "onebot") else "auto"
    data["wechat_enabled"] = bool(data.get("wechat_enabled", True))
    data["qq_enabled"] = bool(data.get("qq_enabled", True))
    data["wecom_enabled"] = bool(data.get("wecom_enabled", True))
    data["auto_check_updates"] = bool(data.get("auto_check_updates", True))
    data["qq_db_path"] = str(data.get("qq_db_path") or "").strip()
    data["qq_db_key"] = str(data.get("qq_db_key") or "").strip()
    data["qq_onebot_url"] = str(data.get("qq_onebot_url") or "http://127.0.0.1:3000").strip()
    data["qq_onebot_token"] = str(data.get("qq_onebot_token") or "").strip()

    watch = data.get("qq_watch_groups")
    if isinstance(watch, str):
        data["qq_watch_groups"] = [x.strip() for x in watch.replace("，", ",").split(",") if x.strip()]
    elif isinstance(watch, list):
        data["qq_watch_groups"] = [str(x).strip() for x in watch if str(x).strip()]
    else:
        data["qq_watch_groups"] = []

    try:
        data["qq_max_groups"] = max(1, min(100, int(data.get("qq_max_groups") or 8)))
    except (TypeError, ValueError):
        data["qq_max_groups"] = 8

    try:
        data["qq_lookback_hours"] = max(1, min(720, int(data.get("qq_lookback_hours") or 24)))
    except (TypeError, ValueError):
        data["qq_lookback_hours"] = 24

    wecom_mode = str(data.get("wecom_source_mode") or "auto").strip().lower()
    data["wecom_source_mode"] = (
        wecom_mode if wecom_mode in ("auto", "callback", "local_db", "uia", "drop") else "auto"
    )
    data["wecom_callback_host"] = str(data.get("wecom_callback_host") or "127.0.0.1").strip() or "127.0.0.1"
    try:
        data["wecom_callback_port"] = max(1, min(65535, int(data.get("wecom_callback_port") or 18796)))
    except (TypeError, ValueError):
        data["wecom_callback_port"] = 18796
    data["wecom_data_dir"] = str(data.get("wecom_data_dir") or "").strip()
    data["wecom_db_key"] = str(data.get("wecom_db_key") or "").strip()
    data["wecom_drop_dir"] = str(data.get("wecom_drop_dir") or "").strip()
    data["wecom_inbox_db_path"] = str(data.get("wecom_inbox_db_path") or "").strip()
    data["wecom_uia_enabled"] = bool(data.get("wecom_uia_enabled", False))
    data["wecom_clipboard_watch"] = bool(data.get("wecom_clipboard_watch", False))

    w_watch = data.get("wecom_watch_groups")
    if isinstance(w_watch, str):
        data["wecom_watch_groups"] = [x.strip() for x in w_watch.replace("，", ",").split(",") if x.strip()]
    elif isinstance(w_watch, list):
        data["wecom_watch_groups"] = [str(x).strip() for x in w_watch if str(x).strip()]
    else:
        data["wecom_watch_groups"] = []

    try:
        data["wecom_max_groups"] = max(1, min(100, int(data.get("wecom_max_groups") or 8)))
    except (TypeError, ValueError):
        data["wecom_max_groups"] = 8

    try:
        data["wecom_lookback_hours"] = max(1, min(720, int(data.get("wecom_lookback_hours") or 24)))
    except (TypeError, ValueError):
        data["wecom_lookback_hours"] = 24

    return data


def save_hybrid_config(
    cfg: dict[str, Any],
    config_path: Path | None = None,
) -> Path:
    """Atomically persist hybrid WeChat+QQ source settings to `hybrid_sources.json`."""
    ensure_data_dirs()
    path = Path(config_path) if config_path is not None else HYBRID_CONFIG_PATH
    return write_json(path, _normalize_hybrid_config(cfg), settings=True)


def load_or_create_hybrid_config(
    config_path: Path | None = None,
    *,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Load `hybrid_sources.json` (creating it with defaults if missing)."""
    ensure_data_dirs()
    path = Path(config_path) if config_path is not None else HYBRID_CONFIG_PATH
    merged = _normalize_hybrid_config(read_object(path))
    if overrides:
        for k, v in overrides.items():
            if v is not None and k in DEFAULT_HYBRID_CONFIG:
                merged[k] = v
        merged = _normalize_hybrid_config(merged)
    if not path.is_file() or overrides:
        save_hybrid_config(merged, config_path=path)
    return merged


def build_qq_source_config(hybrid_cfg: dict[str, Any]) -> dict[str, Any]:
    """Convert flat `hybrid_sources.json` fields into `QQSourceManager`'s config structure."""
    cfg = _normalize_hybrid_config(hybrid_cfg)
    db_path = cfg["qq_db_path"]
    if not db_path and cfg["qq_source_mode"] != "onebot":
        from qq_todo.config import detect_qq_nt_dbs

        detected = detect_qq_nt_dbs()
        if detected:
            db_path = str(detected[0].get("path") or "")

    return {
        "qq_source_mode": cfg["qq_source_mode"],
        "local_db": {
            "db_path": db_path,
            "db_key": cfg["qq_db_key"],
            "header_skip_bytes": 1024,
            "page_size": 4096,
            "kdf_iter": 4000,
            "hmac_alg": "HMAC_SHA1",
            "kdf_alg": "PBKDF2_HMAC_SHA512",
            "include_private_chats": True,
        },
        "onebot": {
            "base_url": cfg["qq_onebot_url"],
            "access_token": cfg["qq_onebot_token"],
            "timeout_sec": 12,
            "max_groups": max(cfg["qq_max_groups"], 20),
            "messages_per_group": 40,
            "include_private_chats": True,
        },
        "sync": {
            "enabled": cfg["qq_enabled"],
            "lookback_hours": cfg["qq_lookback_hours"],
            "group_whitelist": [],
            "group_blacklist": [],
        },
    }


def test_qq_source(
    hybrid_cfg: dict[str, Any] | None = None,
    *,
    qq_manager: Any | None = None,
) -> dict[str, Any]:
    """Probe the configured QQ source (`auto` / `local_db` / `onebot`) cleanly."""
    from qq_todo.qq_source import QQSourceManager

    mgr = qq_manager
    if mgr is None:
        cfg = hybrid_cfg if isinstance(hybrid_cfg, dict) else load_or_create_hybrid_config()
        mgr = QQSourceManager(build_qq_source_config(cfg))
    try:
        return mgr.test_source()
    except Exception as exc:
        return {"ok": False, "source_mode": getattr(mgr, "mode", "auto"), "message": type(exc).__name__}


def build_wecom_source_config(hybrid_cfg: dict[str, Any] | None = None) -> Any:
    """Build a `WeComConfig` combining persisted WeCom settings and hybrid overrides.

    Preserves user-customized values from `wecom_config.json` and `WECOM_*` environment
    variables whenever `hybrid_sources.json` still carries untouched default placeholders.
    """
    raw_hybrid = hybrid_cfg if isinstance(hybrid_cfg, dict) else load_or_create_hybrid_config()
    hcfg = _normalize_hybrid_config(raw_hybrid)
    from wecom_todo.config import load_wecom_config
    from .storage_paths import relocated_wecom_path

    base_cfg = load_wecom_config()
    if (
        not os.environ.get("WECOM_SOURCE_MODE")
        and hcfg.get("wecom_source_mode")
        and hcfg["wecom_source_mode"] != DEFAULT_HYBRID_CONFIG["wecom_source_mode"]
    ):
        base_cfg.source_mode = hcfg["wecom_source_mode"]
    if (
        not os.environ.get("WECOM_CALLBACK_HOST")
        and hcfg.get("wecom_callback_host")
        and hcfg["wecom_callback_host"] != DEFAULT_HYBRID_CONFIG["wecom_callback_host"]
    ):
        base_cfg.callback_host = hcfg["wecom_callback_host"]
    if (
        not os.environ.get("WECOM_CALLBACK_PORT")
        and hcfg.get("wecom_callback_port")
        and int(hcfg["wecom_callback_port"]) != int(DEFAULT_HYBRID_CONFIG["wecom_callback_port"])
    ):
        base_cfg.callback_port = int(hcfg["wecom_callback_port"])
    if hcfg.get("wecom_data_dir"):
        base_cfg.wxwork_data_dir = hcfg["wecom_data_dir"]
    if hcfg.get("wecom_db_key"):
        base_cfg.db_key = hcfg["wecom_db_key"]
    if hcfg.get("wecom_drop_dir"):
        base_cfg.drop_dir = relocated_wecom_path(hcfg["wecom_drop_dir"], "wecom_drop")
    if hcfg.get("wecom_inbox_db_path"):
        base_cfg.inbox_db_path = relocated_wecom_path(hcfg["wecom_inbox_db_path"], "wecom_inbox.db")
    if not os.environ.get("WECOM_UIA_ENABLED") and hcfg.get("wecom_uia_enabled"):
        base_cfg.uia_enabled = True
    if not os.environ.get("WECOM_CLIPBOARD_WATCH") and hcfg.get("wecom_clipboard_watch"):
        base_cfg.clipboard_watch = True
    return base_cfg


def _create_wecom_source(hybrid_cfg: dict[str, Any] | None = None) -> Any:
    from wecom_todo.wecom_source import WeComMessageSource

    return WeComMessageSource(build_wecom_source_config(hybrid_cfg))


def test_wecom_source(
    hybrid_cfg: dict[str, Any] | None = None,
    *,
    wecom_source: Any | None = None,
) -> dict[str, Any]:
    """Probe the configured WeCom (企业微信) read-only message source cleanly."""
    hcfg = _normalize_hybrid_config(hybrid_cfg if isinstance(hybrid_cfg, dict) else load_or_create_hybrid_config())
    try:
        src = wecom_source if wecom_source is not None else _create_wecom_source(hcfg)
    except Exception as exc:
        return {
            "ok": False,
            "source_mode": hcfg["wecom_source_mode"],
            "message": f"企微模块初始化失败：{type(exc).__name__}",
        }

    try:
        if hasattr(src, "test_source") and callable(src.test_source):
            res = src.test_source()
            if isinstance(res, dict):
                res.setdefault("source_mode", getattr(src, "mode", hcfg["wecom_source_mode"]))
                return res
        avail = bool(src.is_available()) if hasattr(src, "is_available") else True
        desc = src.describe() if hasattr(src, "describe") else {}
        if isinstance(desc, dict):
            msg = str(desc.get("summary") or desc.get("message") or desc.get("mode") or "")
            return {
                "ok": avail,
                "source_mode": str(desc.get("source_mode") or desc.get("mode") or hcfg["wecom_source_mode"]),
                "message": msg or ("企微只读源已就绪" if avail else "暂未检测到可用企微数据源（支持回调/导出目录/粘贴提纯）"),
                "details": desc,
            }
        return {
            "ok": avail,
            "source_mode": hcfg["wecom_source_mode"],
            "message": str(desc or ("企微只读源已就绪" if avail else "企微数据源未就绪")),
        }
    except Exception as exc:
        return {
            "ok": False,
            "source_mode": hcfg["wecom_source_mode"],
            "message": type(exc).__name__,
        }


def _load_watermarks(path: Path) -> dict[str, Any]:
    return read_object(path)


def _save_watermarks(path: Path, data: dict[str, Any]) -> None:
    write_json(path, data)


def _fetch_recent_window(source, since_ts, mode=None):
    """Some adapters have a limit but no offset. Re-read a larger time window until it fits."""
    for limit in (600, 2400, 9600, 38400):
        output = source.fetch_recent_messages(since_ts=since_ts, limit=limit)
        messages, meta = (_extract_wecom_messages_from_result(output, default_mode=mode)
                          if mode is not None else output)
        truncated = len(messages) >= limit or bool(meta.get("truncated"))
        if not truncated or fetch_incomplete(meta):
            break
    return messages, meta, truncated


def _selected_window(store, source, provider, config, watermarks_path, lookback_hours=0):
    from . import providers
    account = providers.adapter_account(provider, source, config)
    with store._connect() as db:
        settings, registered = providers.scope(db, provider, account)
    active = [entry for entry in registered.values() if providers.permitted(settings, entry)]
    if settings["strict"]:
        raise ValueError("严格模式已停用批量接口")
    if not active and settings["mode"] != "all":
        return [], {"account":account, "settings":settings}, False, {}
    watermarks = _load_watermarks(watermarks_path)
    if watermarks.get("account") != account or watermarks.get("revision") != settings["revision"]:
        watermarks = {}
    since = max(settings["since"], int(watermarks.get("last_message_ts",0))-60)
    if lookback_hours>0:
        since=max(settings["since"],min(since,int(time.time()-lookback_hours*3600)))
    for entry in active:
        if entry["policy"]["history"]:
            since = min(since,entry["policy"]["history"][0])
            watermarks = {}
    messages, meta, truncated = _fetch_recent_window(source, since, None if provider=="qq" else source.mode)
    if providers.adapter_account(provider, source, config) != account:
        raise ValueError("账号发生变化")
    identity = meta.get("account_key") or meta.get("self_id")
    if identity and identity != account and providers.digest(identity) != account:
        raise ValueError("来源与当前账号不符")
    allowed = []
    for msg in messages:
        key = str(_msg_get(msg,"chat_id","group_id","room_id","sender_id","from_user")).strip()
        stamp = int(_msg_get(msg,"timestamp","create_time",default=0))
        entry = registered.get(key)
        if entry and entry["chat_type"] and entry["chat_type"]!=_msg_get(msg,"chat_type",default="group"):
            continue
        if key and providers.in_window(settings,entry,stamp):
            allowed.append(msg)
    return allowed, dict(meta, account=account, settings=settings, truncated=truncated), truncated, watermarks


def _process_groups(store, grouped, platform, settings, source_meta, limit, llm_fn, *,
                    max_seconds=None, on_progress=None, cancel_check=None):
    from . import ingestion, extraction
    from .task_service import now
    label = "QQ" if platform == "qq" else "企微"
    from .providers import rule
    account = source_meta["account"]
    with store.service.transaction() as db:
        if rule(db, platform, account) != source_meta["settings"]:
            raise ValueError("采集范围已变更")
        if not source_meta.get("truncated") and not fetch_incomplete(source_meta):
            db.execute("""UPDATE sources SET policy=json_remove(policy,'$.history')
                       WHERE provider=? AND account_key=? AND json_extract(policy,'$.history[0]') IS NOT NULL""",
                       (platform,account))
        for (chat_type, chat_id, name), messages in grouped.items():
            title = name if name.startswith(label) else f"{label} · {name}"
            sid = ingestion.register(db, platform, account, chat_id, title)
            policy = json.loads(db.execute("SELECT policy FROM sources WHERE source_id=?", (sid,)).fetchone()[0])
            if policy.get("collection", "on") != "on":
                continue
            normalized = []
            for msg in messages:
                stamp = int(_msg_get(msg, "timestamp", "create_time", default=0))
                normalized.append(dict(chat_type=chat_type, msg_id=_msg_get(msg, "msg_id", "message_id", "seq"),
                    time=datetime.fromtimestamp(stamp).isoformat(sep=" "),
                    sender=_msg_get(msg, "sender_name", "sender", "sender_id"),
                    sender_id=_msg_get(msg,"sender_id"), server_id=_msg_get(msg,"server_id","serverId"),
                    reply_id=_msg_get(msg,"reply_id","replyId"),attachments=_msg_get(msg,"attachments",default=[]),
                    file=_msg_get(msg,"file"),
                    text=_msg_get(msg, "text", "content"), is_self=bool(_msg_get(msg, "is_self", default=False))))
            ingestion.stage(db, sid, normalized)
            db.execute("UPDATE sources SET last_fetch=? WHERE source_id=?", (now(), sid))

    def invoke(prompt):
        if not llm_fn and settings["backend"] == "ollama":
            auto_todo_worker.ensure_ollama_running(settings["base_url"])
        data = (llm_fn or llm_client.chat_json_completion)(
            settings, auto_todo_worker.SYSTEM_PROMPT, label + " · " + prompt, temperature=0.05, max_tokens=EXTRACTION_TOKENS, num_ctx=EXTRACTION_CONTEXT,
            ollama_format=auto_todo_worker.TODO_JSON_SCHEMA)
        items = auto_todo_worker._extract_tasks_list(data)
        return [
            dict(item, priority=normalize_inbox_priority(item.get("priority", "normal"), item["title"]),
                 deadline=item.get("deadline") or item["due_text"])
            if isinstance(item, dict) and "due_text" in item and isinstance(item.get("title"), str)
            else item for item in items
        ]

    result = extraction.run_queue(store, {"account_key":account}, settings, invoke, None, limit, platform,
                                  max_seconds=max_seconds, on_progress=on_progress, cancel_check=cancel_check)
    for new in result["added_tasks"]:
        new["source_app"] = platform
    return result


def _msg_get(msg: Any, *keys: str, default: Any = "") -> Any:
    if isinstance(msg, dict):
        for k in keys:
            val = msg.get(k)
            if val is not None and val != "":
                return val
        return default
    for k in keys:
        val = getattr(msg, k, None)
        if val is not None and val != "":
            return val
    return default


def _is_wecom_noise(text: str) -> bool:
    clean = " ".join(str(text or "").strip().split())
    if not clean or len(clean) < 2:
        return True
    if clean in WECOM_NOISE_EXACT or clean.lower() in WECOM_NOISE_EXACT:
        return True
    if re.fullmatch(r"[\[\]（）()0-9+\-!！。.,，~～\s]+", clean):
        return True
    return False


def _extract_wecom_messages_from_result(raw_result: Any, default_mode: str = "wecom") -> tuple[list[Any], dict[str, Any]]:
    if isinstance(raw_result, tuple) and len(raw_result) == 2:
        msgs, meta = raw_result
        if isinstance(msgs, list) and isinstance(meta, dict):
            return msgs, meta
    if isinstance(raw_result, list):
        return raw_result, {"source_mode": default_mode}
    raise ValueError("企微消息页格式错误")


def _run_bulk_source(
    store: InboxStore,
    platform: str,
    *,
    worker_cfg: dict[str, Any],
    hybrid_cfg: dict[str, Any],
    source: Any,
    watermarks_path: Path,
    lookback_hours: int = 0,
    llm_fn: Callable[..., dict[str, Any]] | None = None,
    max_seconds: float | None = None,
    max_batches: int | None = None,
    on_progress: Callable[[str], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Stage successful chats, but commit the shared cursor only for a complete read."""
    t0 = time.perf_counter()
    label = "QQ" if platform == "qq" else "企微"
    try:
        if platform == "qq":
            from qq_todo.auto_todo_worker import is_noise_message
            from qq_todo.qq_source import QQSourceManager
            if source is None:
                source = QQSourceManager(build_qq_source_config(hybrid_cfg))
        else:
            is_noise_message = _is_wecom_noise
            if source is None:
                source = _create_wecom_source(hybrid_cfg)
        messages, source_meta, truncated, watermarks = _selected_window(
            store, source, platform, hybrid_cfg, watermarks_path, lookback_hours)
        group_wms = watermarks.get("groups", {})
    except Exception as exc:
        reason = error_kind(exc)
        summary = f"{label}数据源读取失败：{reason}，请检查账号、连接、采集授权和水位文件"
        store.record_sync_log(
            trigger_type="hybrid_" + platform, agent_name=label + " 混合同步",
            bundles_scanned=0, new_tasks_count=0, summary=summary, status="error",
        )
        return dict(ok=False, status="failed", partial=False, failed_count=1, failures=[reason],
                    source_mode=getattr(source, "mode", hybrid_cfg[platform + "_source_mode"]),
                    fetched_count=0, filtered_noise_count=0, groups_evaluated=0,
                    added_count=0, completed_count=0, added_tasks=[], error=summary)

    source_mode = str(source_meta.get("source_mode") or getattr(source, "mode", platform))
    filtered_noise_count = 0
    grouped: dict[tuple[str, str, str], list[Any]] = defaultdict(list)
    next_group_wms = dict(group_wms)
    max_msg_ts = int(watermarks.get("last_message_ts") or 0)

    for msg in messages:
        m_ts = int(_msg_get(msg, "timestamp", "create_time", default=0))
        if m_ts > max_msg_ts:
            max_msg_ts = m_ts
        chat_id = str(
            _msg_get(msg, "chat_id", "group_id", "room_id", "sender_id", "from_user", default="")
        ).strip()
        chat_name = str(
            _msg_get(msg, "chat_name", "group_name", "session_name", default=chat_id or label)
        ).strip()
        chat_type = str(_msg_get(msg, "chat_type", default="group")).strip().lower()

        prev_group_ts = int(group_wms.get(chat_id) or 0)
        if lookback_hours <= 0 and prev_group_ts > 0 and m_ts > 0 and m_ts < prev_group_ts:
            continue

        if m_ts > int(next_group_wms.get(chat_id) or 0):
            next_group_wms[chat_id] = m_ts

        msg_text = str(_msg_get(msg, "text", "content", default="")).strip()
        if is_noise_message(msg_text) and not (_msg_get(msg, "is_self") and ACK.fullmatch(msg_text)):
            filtered_noise_count += 1
            continue
        grouped[(chat_type, chat_id, chat_name)].append(msg)

    max_groups = int(hybrid_cfg[platform + "_max_groups"])
    llm_settings = llm_client.resolve_llm_settings(worker_cfg)
    if max_batches is not None:
        max_groups = min(max_groups, max(1, int(max_batches)))
    result = _process_groups(store, grouped, platform, llm_settings, source_meta, max_groups, llm_fn,
                             max_seconds=max_seconds, on_progress=on_progress, cancel_check=cancel_check)
    groups_evaluated = result["processed_batches"]
    added_tasks = result["added_tasks"]
    llm_errors = [err["error"] for err in result["llm_errors"]]
    fetch_error = fetch_summary(source_meta)
    incomplete = bool(llm_errors or truncated or fetch_error)
    if not incomplete:
        _save_watermarks(
            watermarks_path,
            {
                "account": source_meta["account"],
                "revision": source_meta["settings"]["revision"],
                "last_message_ts": max_msg_ts,
                "last_sync_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "source_mode": source_mode,
                "groups": next_group_wms,
            },
        )

    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    ok = not incomplete
    agent_label = f"{label} 同步 ({llm_settings['model']})"
    partial = bool(incomplete and (messages or source_meta.get("partial") or source_meta.get("status") == "partial"))
    summary = (f"{label} 同步（{source_mode}）：拉取 {len(messages)} 条消息，过滤 {filtered_noise_count} 条噪音，"
               f"评估 {groups_evaluated} 批，新增 {len(added_tasks)} 项待办，死信 {result['dead_letter_count']} 批。")
    if incomplete:
        reasons = [fetch_error, "数据源返回上限" if truncated else "", *llm_errors[:2]]
        summary += "保留水位待重试：" + "；".join(filter(None, reasons))

    store.record_sync_log(
        trigger_type="hybrid_" + platform,
        agent_name=agent_label,
        bundles_scanned=groups_evaluated,
        new_tasks_count=len(added_tasks),
        summary=summary,
        status=("success" if added_tasks else "noop") if ok else "error",
        health="truncated" if truncated else "partial" if partial else "",
    )

    return {
        "ok": ok,
        "status": "success" if ok else "partial" if partial else "failed",
        "partial": partial,
        "failed_count": int(source_meta.get("failed_count") or bool(fetch_error)) + len(llm_errors) + int(truncated),
        "failures": fetch_failures(source_meta),
        "source_mode": source_mode,
        "fetched_count": len(messages),
        "filtered_noise_count": filtered_noise_count,
        "groups_evaluated": groups_evaluated,
        "added_count": len(added_tasks),
        "completed_count": 0,
        "added_tasks": added_tasks,
        "llm_errors": llm_errors,
        "pending": result["pending"],
        "dead_letter_count": result["dead_letter_count"],
        "budget_stopped": result["budget_stopped"],
        "truncated": truncated,
        "elapsed_ms": elapsed_ms,
        "summary": summary,
        "error": "" if ok else summary,
    }


def ingest_wecom_text(
    raw_text: str,
    *,
    store: InboxStore | None = None,
    chat_name: str = "企业微信消息",
    source_platform: str = "wecom",
    worker_cfg: dict[str, Any] | None = None,
    llm_fn: Callable[..., dict[str, Any]] | None = None,
    use_llm: bool = True,
) -> dict[str, Any]:
    """Legacy adapter for the explicit extract-and-add action."""
    from . import paste_extract

    st = store or InboxStore()
    plat = str(source_platform or "wecom").strip().lower()
    if plat not in paste_extract.LABELS:
        plat = "wecom"
    if not str(raw_text or "").strip():
        return dict(ok=False, messages_parsed=0, added_count=0, added_tasks=[], extractor="none",
                    error="粘贴内容为空", summary="粘贴内容为空。")
    body = dict(raw_text=raw_text, chat_name=chat_name, source_platform=plat,
                engine="auto" if use_llm else "rules")
    source, messages = paste_extract.paste_input(body)
    # An explicitly injected adapter without configuration is a standalone model.
    if llm_fn and worker_cfg is None:
        worker_cfg = {}
    try:
        with st._connect() as db:
            result = paste_extract.preview(messages, source, body, db=db, worker_cfg=worker_cfg, llm_fn=llm_fn)
        if result["engine_used"] == "llm_failed":
            added = dict(added_count=0, added_tasks=[])
        else:
            with st.service.transaction() as db:
                added = paste_extract.commit(st, db, {**body, **result}, source, messages)
    except PermissionError:
        return dict(ok=False, added_count=0, added_tasks=[], messages_parsed=len(messages),
                    extractor="none", error="来源规则已阻止导入", summary="来源规则已阻止导入")
    used = result["engine_used"]
    mode = {
        "llm": "AI 模型",
        "rules": "内置规则",
        "llm_failed": "AI 不可用（未回退规则）",
        "rules_fallback": "AI 不可用，已改用内置规则",
    }.get(used, str(used))
    label = paste_extract.LABELS[plat]
    if used == "llm_failed":
        reason = result["fallback_reason"]
        summary = f"{label} · {mode} · 解析 {len(messages)} 条消息，AI 失败（{reason}），未写入待办。"
        st.record_sync_log(trigger_type=f"{plat}_paste", agent_name=f"{label}粘贴{mode}",
                           bundles_scanned=len(messages), new_tasks_count=0,
                           summary=summary, status="error")
        return dict(added, ok=False, messages_parsed=len(messages), extractor="none",
                    engine_used=used, fallback_reason=reason, llm_fallback_reason=reason,
                    summary=summary, error=reason)
    summary = f"{label} · {mode} · 解析 {len(messages)} 条消息，新增 {added['added_count']} 项待办。"
    st.record_sync_log(trigger_type=f"{plat}_paste", agent_name=f"{label}粘贴{mode}",
                       bundles_scanned=len(messages), new_tasks_count=added["added_count"],
                       summary=summary, status="success" if added["added_count"] else "noop")
    return dict(added, ok=True, messages_parsed=len(messages), extractor="llm" if used == "llm" else "rules",
                engine_used=used, fallback_reason=result["fallback_reason"], llm_fallback_reason=result["fallback_reason"],
                summary=summary, error="")


def run_hybrid_cycle(
    store: InboxStore | None = None,
    *,
    sources: tuple[str, ...] | list[str] = ("wechat", "qq", "wecom"),
    force: bool = True,
    worker_cfg: dict[str, Any] | None = None,
    hybrid_cfg: dict[str, Any] | None = None,
    qq_manager: Any | None = None,
    qq_watermarks_path: Path | None = None,
    wecom_source: Any | None = None,
    wecom_watermarks_path: Path | None = None,
    wechat_runner: Callable[..., dict[str, Any]] | None = None,
    llm_fn: Callable[..., dict[str, Any]] | None = None,
    lookback_hours: int = 0,
    max_seconds: float | None = None,
    max_batches: int | None = None,
    on_progress: Callable[[str], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Run one unified WeChat + QQ + WeCom 3-way sync cycle with full partial-failure isolation."""
    ensure_data_dirs()
    st = store or InboxStore()
    w_cfg = worker_cfg if isinstance(worker_cfg, dict) else auto_todo_worker.load_or_create_worker_config()
    h_cfg = _normalize_hybrid_config(
        hybrid_cfg if isinstance(hybrid_cfg, dict) else load_or_create_hybrid_config()
    )
    req_sources = tuple(str(s).strip().lower() for s in sources if str(s).strip())

    results = {}
    errors: list[str] = []
    parts: list[str] = []
    for platform, label, error_label in (("wechat", "微信", "WeChat"), ("qq", "QQ", "QQ"), ("wecom", "企微", "WeCom")):
        if platform not in req_sources:
            continue
        if not h_cfg[platform + "_enabled"]:
            results[platform] = dict(ok=True, skipped=True, reason=label + "同步已在混合配置中关闭",
                                     added_count=0, completed_count=0)
            parts.append(label + "已跳过")
            continue
        try:
            if platform == "wechat":
                runner = wechat_runner or auto_todo_worker.run_single_cycle
                wx_kw: dict[str, Any] = dict(store=st, force_refresh=force, ignore_quiet_hours=force,
                                             lookback_hours=lookback_hours)
                if max_seconds is not None:
                    wx_kw["max_seconds"] = max_seconds
                if max_batches is not None:
                    wx_kw["max_batches"] = max_batches
                if on_progress is not None:
                    wx_kw["on_progress"] = on_progress
                if cancel_check is not None:
                    wx_kw["cancel_check"] = cancel_check
                result = runner(w_cfg, **wx_kw)
            else:
                if callable(on_progress):
                    on_progress(f"正在同步 {label} 消息…")
                is_qq = platform == "qq"
                result = _run_bulk_source(
                    st, platform, worker_cfg=w_cfg, hybrid_cfg=h_cfg,
                    source=qq_manager if is_qq else wecom_source,
                    watermarks_path=(qq_watermarks_path or QQ_HYBRID_WATERMARKS_PATH) if is_qq
                                    else (wecom_watermarks_path or WECOM_HYBRID_WATERMARKS_PATH),
                    lookback_hours=lookback_hours, llm_fn=llm_fn,
                    max_seconds=max_seconds, max_batches=max_batches, on_progress=on_progress, cancel_check=cancel_check,
                )
        except Exception as exc:
            reason = error_kind(exc)
            result = dict(ok=False, status="failed", failed_count=1, failures=[reason],
                          error=f"{label}同步异常：{reason}", added_count=0, completed_count=0)
        results[platform] = result
        if result.get("ok"):
            parts.append(f"{label} +{result.get('added_count') or 0}")
        else:
            errors.append(f"{error_label}: {result.get('error') or '同步失败'}")
            if platform == "wechat" and result.get("fetch_ok") and result.get("llm_errors"):
                parts.append("微信拉取正常(部分提炼异常)")
            else:
                parts.append(label + ("部分失败" if result.get("partial") else "离线/失败"))

    attempted = [r for r in results.values() if not r.get("skipped")]
    # Existing callers use ok for availability across platforms, status for completeness.
    overall_ok = not attempted or any(r.get("ok") for r in attempted)
    partial_failure = bool(errors and (overall_ok or any(r.get("partial") for r in attempted)))
    failed_count = sum(r.get("failed_count", int(not r.get("ok"))) for r in attempted)
    added = {name: int(r.get("added_count") or 0) for name, r in results.items()}
    total_added = sum(added.values())
    total_completed = sum(int(r.get("completed_count") or 0) for r in results.values())
    total_pending = sum(int(r.get("pending") or 0) for r in results.values())
    dead_letters = sum(int(r.get("dead_letter_count") or 0) for r in results.values())

    summary = f"混合同步完成（{' | '.join(parts)}），共新增 {total_added} 项待办"
    if total_completed:
        summary += f"、自动画勾 {total_completed} 项"
    if total_pending:
        summary += f"（尚余 {total_pending} 条待处理，可再点继续或等下轮）"
    if dead_letters:
        summary += f"（死信 {dead_letters} 批）"
    summary += "。"
    if errors:
        summary += " 注意：" + "；".join(errors)

    # One consolidated best-effort pass after all platforms have been synced.
    # The helper proposes new categories when the tree is empty/unsuitable.
    classification = None
    try:
        from .category_ai import classify_pending_quiet

        classification = classify_pending_quiet(st, w_cfg, limit=8)
    except Exception as exc:
        classification = {"error": type(exc).__name__, "message": "AI 分类暂未完成"}

    return {
        "ok": overall_ok,
        "status": "partial" if partial_failure else "success" if overall_ok else "failed",
        "failed_count": failed_count,
        "partial_failure": partial_failure,
        "sources_requested": list(req_sources),
        "added_count": total_added,
        "completed_count": total_completed,
        "pending": total_pending,
        "dead_letter_count": dead_letters,
        "budget_stopped": any(r.get("budget_stopped") for r in results.values()),
        "wechat_added": added.get("wechat", 0),
        "qq_added": added.get("qq", 0),
        "wecom_added": added.get("wecom", 0),
        "wechat": results.get("wechat"),
        "qq": results.get("qq"),
        "wecom": results.get("wecom"),
        "errors": errors,
        "error": "" if overall_ok else "；".join(errors),
        "summary": summary,
        **({"category_classification": classification} if classification else {}),
    }


class HybridAutoTodoWorker:
    """Object-oriented 3-way (WeChat + QQ + WeCom) Hybrid Todo Sync Worker."""

    def __init__(
        self,
        store: InboxStore | None = None,
        *,
        worker_cfg: dict[str, Any] | None = None,
        hybrid_cfg: dict[str, Any] | None = None,
        sources: tuple[str, ...] | list[str] = ("wechat", "qq", "wecom"),
        qq_manager: Any | None = None,
        wecom_source: Any | None = None,
        wechat_runner: Callable[..., dict[str, Any]] | None = None,
        llm_fn: Callable[..., dict[str, Any]] | None = None,
    ) -> None:
        self.store = store or InboxStore()
        self.worker_cfg = worker_cfg
        self.hybrid_cfg = hybrid_cfg
        self.sources = tuple(sources)
        self.qq_manager = qq_manager
        self.wecom_source = wecom_source
        self.wechat_runner = wechat_runner
        self.llm_fn = llm_fn

    def run_once(
        self,
        *,
        sources: tuple[str, ...] | list[str] | None = None,
        force: bool = True,
        lookback_hours: int = 0,
        qq_watermarks_path: Path | None = None,
        wecom_watermarks_path: Path | None = None,
    ) -> dict[str, Any]:
        return run_hybrid_cycle(
            store=self.store,
            sources=sources if sources is not None else self.sources,
            force=force,
            worker_cfg=self.worker_cfg,
            hybrid_cfg=self.hybrid_cfg,
            qq_manager=self.qq_manager,
            qq_watermarks_path=qq_watermarks_path,
            wecom_source=self.wecom_source,
            wecom_watermarks_path=wecom_watermarks_path,
            wechat_runner=self.wechat_runner,
            llm_fn=self.llm_fn,
            lookback_hours=lookback_hours,
        )

    def ingest_wecom_text(
        self,
        raw_text: str,
        *,
        chat_name: str = "企业微信消息",
        use_llm: bool = True,
    ) -> dict[str, Any]:
        return ingest_wecom_text(
            raw_text,
            store=self.store,
            chat_name=chat_name,
            worker_cfg=self.worker_cfg,
            llm_fn=self.llm_fn,
            use_llm=use_llm,
        )

    def test_sources(self) -> dict[str, dict[str, Any]]:
        return {
            "qq": test_qq_source(self.hybrid_cfg, qq_manager=self.qq_manager),
            "wecom": test_wecom_source(self.hybrid_cfg, wecom_source=self.wecom_source),
        }
