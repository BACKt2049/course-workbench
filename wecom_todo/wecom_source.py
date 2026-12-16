"""Unified WeCom (企业微信 / WXWork) Message Model & Multi-Pathway Read-Only Source.

Implements the exact interface expected by `bridge/hybrid_worker.py` (mirroring `qq_todo/qq_source.py`):
- `is_available() -> bool`
- `describe() -> dict[str, Any]`
- `test_source() -> dict[str, Any]`
- `fetch_recent_messages(since_ts=..., limit=...) -> tuple[list[WeComMessage], dict[str, Any]]`
- `list_sessions(limit=...) -> list[dict[str, Any]]`
- `ingest_clipboard_text(raw_text, chat_name=..., save_to_inbox=...) -> list[WeComMessage]`
"""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from bridge.source_status import FetchBatch
from .config import WeComConfig, discover_wxwork_accounts, load_wecom_config
from .wecom_callback import WeComInboxStore
from .wecom_local_db import WeComDropReader, WeComLocalDBReader
from .wecom_uia_reader import capture_wecom_uia_snapshot, parse_wecom_clipboard_text


@dataclass
class WeComMessage:
    """Normalized read-only WeCom message across Callback, Webhook, Local DB, Drop, Clipboard & UIA."""

    msg_id: str
    source_mode: str  # "wecom_callback" | "wecom_webhook" | "wecom_local_db" | "wecom_drop" | "wecom_clipboard" | "wecom_uia"
    chat_type: str  # "group" | "private" | "app"
    group_id: str
    group_name: str
    sender_id: str
    sender_name: str
    timestamp: int
    text: str
    is_self: bool = False
    platform: str = "wecom"
    msg_type: str = "text"

    @property
    def chat_id(self) -> str:
        return self.group_id

    @property
    def chat_name(self) -> str:
        return self.group_name

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["chat_id"] = self.group_id
        data["chat_name"] = self.group_name
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "WeComMessage":
        gid = str(raw.get("group_id") or raw.get("chat_id") or "").strip()
        gname = str(raw.get("group_name") or raw.get("chat_name") or gid or "企微会话").strip()
        return cls(
            msg_id=str(raw.get("msg_id") or "").strip(),
            source_mode=str(raw.get("source_mode") or "wecom_webhook").strip(),
            chat_type=str(raw.get("chat_type") or "group").strip(),
            group_id=gid,
            group_name=gname,
            sender_id=str(raw.get("sender_id") or "").strip(),
            sender_name=str(raw.get("sender_name") or raw.get("sender_id") or "企业成员").strip(),
            timestamp=int(raw.get("timestamp") or 0),
            text=str(raw.get("text") or "").strip(),
            is_self=bool(raw.get("is_self", False)),
            platform="wecom",
            msg_type=str(raw.get("msg_type") or "text").strip(),
        )


def _content_dedup_key(msg: WeComMessage) -> str:
    norm_text = " ".join(msg.text.split())
    return hashlib.sha1(
        f"{msg.group_name}|{msg.sender_name}|{msg.timestamp}|{norm_text}".encode(
            "utf-8", errors="ignore"
        )
    ).hexdigest()


class WeComMessageSource:
    """Unified read-only WeCom message source dispatching across callback/local_db/drop/uia/auto."""

    def __init__(
        self,
        config: WeComConfig | dict[str, Any] | None = None,
        *,
        inbox_store: WeComInboxStore | None = None,
    ) -> None:
        if isinstance(config, WeComConfig):
            self.config = config
        elif isinstance(config, dict):
            self.config = WeComConfig.from_dict(config)
        else:
            self.config = load_wecom_config()
        self._inbox_store = inbox_store

    @property
    def mode(self) -> str:
        return self.config.source_mode

    def _get_inbox_store(self, *, create_if_missing: bool = False) -> WeComInboxStore | None:
        if self._inbox_store is not None:
            return self._inbox_store
        db_path = Path(self.config.inbox_db_path).expanduser()
        if not create_if_missing and not db_path.is_file():
            return None
        self._inbox_store = WeComInboxStore(db_path)
        return self._inbox_store

    def _make_local_reader(self) -> WeComLocalDBReader:
        return WeComLocalDBReader(self.config)

    def _make_drop_reader(self) -> WeComDropReader:
        return WeComDropReader(self.config.drop_dir, cfg=self.config)

    def _filter_messages(self, messages: list[WeComMessage]) -> list[WeComMessage]:
        whitelist = {x.strip() for x in self.config.group_whitelist if x.strip()}
        blacklist = {x.strip() for x in self.config.group_blacklist if x.strip()}
        include_private = bool(self.config.include_private_chats)

        filtered: list[WeComMessage] = []
        for m in messages:
            if not m.text:
                continue
            if not include_private and m.chat_type == "private":
                continue
            if m.chat_type == "group" and (whitelist or blacklist):
                keys = {m.group_id.strip(), m.group_name.strip()}
                if whitelist and not (keys & whitelist):
                    continue
                if blacklist and (keys & blacklist):
                    continue
            filtered.append(m)
        return filtered

    def describe(self) -> dict[str, Any]:
        """Return structured diagnostic status across all WeCom read-only pathways."""
        store = self._get_inbox_store(create_if_missing=False)
        inbox_count = store.count() if store is not None else 0
        inbox_ready = (store is not None) or self.config.is_callback_crypto_configured

        drop_reader = self._make_drop_reader()
        drop_info = drop_reader.test_connection()
        drop_ready = bool(drop_info.get("file_count", 0) > 0)

        local_reader = self._make_local_reader()
        local_info = local_reader.test_connection()
        local_ready = bool(local_info.get("ok"))

        accounts = discover_wxwork_accounts()
        uia_enabled = bool(self.config.uia_enabled)

        active_pathways: list[str] = []
        if inbox_count > 0 or self.config.is_callback_crypto_configured:
            active_pathways.append("callback")
        if drop_ready:
            active_pathways.append("drop")
        if local_ready:
            active_pathways.append("local_db")
        if uia_enabled:
            active_pathways.append("uia")

        mode = self.mode
        if mode == "callback":
            available = inbox_ready
        elif mode == "drop":
            available = bool(drop_info.get("ok"))
        elif mode == "local_db":
            available = local_ready
        elif mode == "uia":
            available = uia_enabled
        else:
            # auto mode is available whenever any pathway has data/config or inbox exists
            available = bool(active_pathways or inbox_ready or drop_info.get("ok"))

        summary_parts: list[str] = []
        if inbox_count > 0:
            summary_parts.append(f"回调/收件箱 {inbox_count} 条")
        elif self.config.is_callback_crypto_configured:
            summary_parts.append("回调密钥已就绪")
        if drop_info.get("file_count", 0) > 0:
            summary_parts.append(f"投递目录 {drop_info['file_count']} 个文件")
        if local_ready:
            summary_parts.append("本地库可读")
        if uia_enabled:
            summary_parts.append("只读 UIA 已开启")
        if not summary_parts:
            summary_parts.append("待接入（支持回调网关 / wecom_drop 拖拽 / 复制消息粘贴提纯）")

        return {
            "ok": available,
            "available": available,
            "platform": "wecom",
            "mode": mode,
            "source_mode": mode,
            "active_pathways": active_pathways,
            "inbox_db_path": str(Path(self.config.inbox_db_path).expanduser()),
            "inbox_count": inbox_count,
            "callback_crypto_configured": self.config.is_callback_crypto_configured,
            "callback_endpoint": f"http://{self.config.callback_host}:{self.config.callback_port}{self.config.callback_path}",
            "webhook_endpoint": f"http://{self.config.callback_host}:{self.config.callback_port}{self.config.webhook_json_path}",
            "drop_dir": str(Path(self.config.drop_dir).expanduser()),
            "drop_file_count": int(drop_info.get("file_count", 0)),
            "local_db": local_info,
            "wxwork_accounts_count": len(accounts),
            "uia_enabled": uia_enabled,
            "message": f"企业微信（模式={mode}）：" + " · ".join(summary_parts),
        }

    def is_available(self) -> bool:
        """Return True if the configured WeCom pathway(s) are ready/readable."""
        return bool(self.describe().get("available", False))

    def test_source(self) -> dict[str, Any]:
        """Mirror `QQSourceManager.test_source()` for hybrid worker & UI probes."""
        return self.describe()

    def fetch_recent_messages(
        self,
        since_ts: int = 0,
        *,
        limit: int = 500,
    ) -> tuple[list[WeComMessage], dict[str, Any]]:
        """Fetch and merge normalized WeCom messages according to `config.source_mode`."""
        since_val = max(0, int(since_ts or 0))
        lim = max(1, int(limit or 500))
        mode = self.mode

        batch = FetchBatch[WeComMessage]()
        used_sources: list[str] = []
        raw_count = 0
        for path in ("callback", "drop", "local_db", "uia"):
            if mode not in ("auto", path) or (path == "uia" and mode == "auto" and not self.config.uia_enabled):
                continue
            try:
                if path == "callback":
                    store = self._get_inbox_store(create_if_missing=False)
                    if store is None:
                        if mode == "callback":
                            raise FileNotFoundError()
                        continue
                    rows = store.fetch_messages(since_ts=since_val, limit=lim)
                elif path == "uia":
                    rows, info = capture_wecom_uia_snapshot()
                    if not info.get("ok"):
                        raise ConnectionError()
                else:
                    reader = self._make_drop_reader() if path == "drop" else self._make_local_reader()
                    rows = reader.fetch_recent_messages(since_ts=since_val, limit=lim)
                    if isinstance(rows, FetchBatch):
                        batch.failures.extend(rows.failures)
                        if not rows.completed and not rows:
                            if path == "drop" and mode == "drop" and not Path(self.config.drop_dir).is_dir():
                                raise FileNotFoundError()
                            continue
                raw_count += len(rows)
                if rows:
                    used_sources.append("wecom_" + path)
                batch.extend(WeComMessage.from_dict(row) for row in rows)
                batch.completed += 1
            except Exception as exc:
                batch.fail(path, exc)

        by_id: dict[str, WeComMessage] = {}
        seen_fp: set[str] = set()
        for msg in batch:
            if not msg.text:
                continue
            if since_val > 0 and msg.timestamp > 0 and msg.timestamp < since_val:
                continue
            if msg.msg_id and msg.msg_id in by_id:
                continue
            fp = _content_dedup_key(msg)
            if fp in seen_fp:
                continue
            seen_fp.add(fp)
            key = msg.msg_id or fp
            by_id[key] = msg

        merged = self._filter_messages(list(by_id.values()))
        merged.sort(key=lambda m: (m.timestamp, m.msg_id))
        result = merged[-lim:]

        resolved_source = (
            used_sources[0]
            if len(used_sources) == 1
            else ("wecom_merged" if len(used_sources) > 1 else f"wecom_{mode}")
        )
        meta: dict[str, Any] = {
            **batch.meta,
            "platform": "wecom",
            "mode": mode,
            "source_mode": resolved_source,
            "sources_used": used_sources,
            "raw_count": len(result),
            "truncated": len(merged) > lim or raw_count >= lim,
            "notes": batch.failures.copy(),
        }
        return result, meta

    def list_sessions(self, limit: int = 100) -> list[dict[str, Any]]:
        """Aggregate known WeCom chat sessions across active sources."""
        lim = max(1, int(limit or 100))
        sessions: dict[str, dict[str, Any]] = {}
        store_counts: dict[str, int] = {}

        store = self._get_inbox_store(create_if_missing=False)
        if store is not None and self.mode in ("callback","auto"):
            for item in store.list_sessions(limit=lim):
                cid = str(item["chat_id"])
                sessions[cid] = dict(item)
                store_counts[cid] = int(item.get("message_count") or 0)

        if self.mode=="callback":
            return sorted(sessions.values(),key=lambda s:int(s.get("last_ts") or 0),reverse=True)[:lim]
        msgs, _meta = self.fetch_recent_messages(since_ts=0, limit=max(lim * 5, 300))
        fetched_counts: dict[str, int] = {}
        for m in msgs:
            gid = m.group_id
            fetched_counts[gid] = fetched_counts.get(gid, 0) + 1
            existing = sessions.get(gid)
            if existing is None:
                sessions[gid] = {
                    "chat_id": gid,
                    "chat_name": m.group_name,
                    "chat_type": m.chat_type,
                    "source_mode": m.source_mode,
                    "last_ts": m.timestamp,
                    "message_count": fetched_counts[gid],
                }
            else:
                if m.timestamp > int(existing.get("last_ts") or 0):
                    existing["last_ts"] = m.timestamp
                existing["message_count"] = max(store_counts.get(gid, 0), fetched_counts[gid])

        ordered = sorted(sessions.values(), key=lambda s: int(s.get("last_ts") or 0), reverse=True)
        return ordered[:lim]

    def ingest_clipboard_text(
        self,
        raw_text: str,
        *,
        chat_name: str = "企业微信粘贴导入",
        save_to_inbox: bool = True,
    ) -> list[WeComMessage]:
        """Parse copied WeCom chat messages and optionally persist them to `wecom_inbox.db`."""
        parsed_dicts = parse_wecom_clipboard_text(
            raw_text,
            default_chat=chat_name,
            source_mode="wecom_clipboard",
        )
        if not parsed_dicts:
            return []

        if save_to_inbox:
            store = self._get_inbox_store(create_if_missing=True)
            if store is not None:
                store.insert_messages(parsed_dicts)

        return [WeComMessage.from_dict(d) for d in parsed_dicts]


# Alias matching `QQSourceManager` naming
WeComSourceManager = WeComMessageSource
