"""Threaded Read-Only WeCom Callback / Webhook Receiver & SQLite Inbox Store.

Endpoints:
- `GET  <callback_path>` (default `/wecom/callback`): Official WeCom URL verification
  (`msg_signature`, `timestamp`, `nonce`, `echostr` -> verifies SHA1, decrypts, returns plaintext).
- `POST <callback_path>`: Official WeCom encrypted callback XML receiver -> verifies signature,
  decrypts inner XML, normalizes message, persists deduplicated record to `wecom_inbox.db`.
- `POST <webhook_json_path>` (default `/wecom/webhook`): Clean JSON webhook receiver for n8n /
  forwarders / manual curl tests (optional `X-WeCom-Secret` header check).
- `GET  /health`: JSON health and inbox status probe.

Strictly read-only passive receiver — zero outbound WeCom sending APIs exist here.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sqlite3
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from bridge.http_client import address_in_use, port_conflict
from .config import WeComConfig, get_default_inbox_db_path, load_wecom_config
from .wecom_crypto import WXBizMsgCrypt, WeComCryptoError


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _coerce_timestamp(value: Any, default_ts: int | None = None) -> int:
    if value is None or value == "":
        return int(time.time()) if default_ts is None else int(default_ts)
    if isinstance(value, (int, float)):
        ts = int(value)
        if ts > 10**11:
            ts //= 1000
        return max(0, ts)
    raw = str(value).strip()
    if raw.isdigit():
        ts = int(raw)
        if ts > 10**11:
            ts //= 1000
        return max(0, ts)
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y/%m/%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y/%m/%d %H:%M",
        "%Y-%m-%d",
    ):
        try:
            return int(datetime.strptime(raw[:19], fmt).timestamp())
        except ValueError:
            continue
    return int(time.time()) if default_ts is None else int(default_ts)


def _deterministic_msg_id(
    prefix: str,
    chat_id: str,
    sender_id: str,
    timestamp: int,
    text: str,
) -> str:
    digest = hashlib.sha1(
        f"{chat_id}|{sender_id}|{timestamp}|{text}".encode("utf-8", errors="ignore")
    ).hexdigest()[:16]
    return f"{prefix}_{digest}"


def normalize_wecom_record(raw: dict[str, Any], *, default_source_mode: str = "wecom_webhook") -> dict[str, Any]:
    """Normalize any WeCom dict into the canonical inbox record shape."""
    source_mode = str(raw.get("source_mode") or default_source_mode).strip() or default_source_mode
    text = str(raw.get("text") or raw.get("content") or "").strip()
    timestamp = _coerce_timestamp(raw.get("timestamp") or raw.get("create_time"))
    sender_id = str(raw.get("sender_id") or raw.get("from_user") or raw.get("userid") or "").strip()
    sender_name = str(raw.get("sender_name") or raw.get("sender") or sender_id or "企业成员").strip()

    chat_id = str(raw.get("chat_id") or raw.get("group_id") or raw.get("room_id") or "").strip()
    chat_name = str(raw.get("chat_name") or raw.get("group_name") or "").strip()
    chat_type = str(raw.get("chat_type") or "").strip().lower()
    if chat_type not in ("group", "private", "app"):
        chat_type = "group" if (chat_id or chat_name) else "private"

    if not chat_id:
        chat_id = chat_name or sender_id or "wecom_default"
    if not chat_name:
        if chat_type == "private":
            chat_name = sender_name or f"企微私聊 {chat_id}"
        elif chat_type == "app":
            chat_name = f"企微应用 {chat_id}"
        else:
            chat_name = f"企微群聊 {chat_id}"

    msg_id = str(raw.get("msg_id") or raw.get("msgid") or "").strip()
    if not msg_id:
        msg_id = _deterministic_msg_id("wc", chat_id, sender_id or sender_name, timestamp, text)

    msg_type = str(raw.get("msg_type") or "text").strip().lower() or "text"
    is_self = bool(raw.get("is_self", False))
    raw_payload = raw.get("raw_payload")
    if isinstance(raw_payload, (dict, list)):
        raw_payload_str = json.dumps(raw_payload, ensure_ascii=False)[:4000]
    else:
        raw_payload_str = str(raw_payload or "")[:4000]

    return {
        "msg_id": msg_id,
        "platform": "wecom",
        "source_mode": source_mode,
        "chat_type": chat_type,
        "chat_id": chat_id,
        "chat_name": chat_name,
        "group_id": chat_id,
        "group_name": chat_name,
        "sender_id": sender_id or sender_name,
        "sender_name": sender_name,
        "timestamp": timestamp,
        "msg_type": msg_type,
        "text": text,
        "is_self": is_self,
        "raw_payload": raw_payload_str,
    }


def parse_wecom_xml_message(xml_str: str) -> dict[str, Any]:
    """Parse inner decrypted WeCom callback XML into a normalized message record."""
    root = ET.fromstring(str(xml_str or "").strip())

    def _tag(name: str) -> str:
        node = root.find(name)
        return (node.text or "").strip() if node is not None else ""

    msg_type = (_tag("MsgType") or "text").lower()
    from_user = _tag("FromUserName") or _tag("From")
    to_user = _tag("ToUserName")
    agent_id = _tag("AgentID")
    chat_id = _tag("ChatId") or _tag("RoomId")
    chat_name = _tag("ChatName") or _tag("RoomName")
    sender_name = _tag("FromUserAlias") or _tag("SenderName") or from_user or "企业成员"
    create_time = _coerce_timestamp(_tag("CreateTime"))
    msg_id = _tag("MsgId")

    if msg_type == "text":
        text = _tag("Content")
    elif msg_type == "markdown":
        text = _tag("Content") or _tag("Markdown")
    elif msg_type == "image":
        pic = _tag("PicUrl")
        text = f"[图片] {pic}".strip() if pic else "[图片]"
    elif msg_type == "voice":
        text = _tag("Recognition") or "[语音]"
    elif msg_type == "video":
        text = "[视频]"
    elif msg_type == "file":
        fname = _tag("FileName") or _tag("Title")
        text = f"[文件: {fname}]" if fname else "[文件]"
    elif msg_type == "link":
        title = _tag("Title")
        desc = _tag("Description")
        url = _tag("Url")
        text = " | ".join(p for p in (title, desc, url) if p) or "[链接]"
    elif msg_type == "location":
        label = _tag("Label")
        text = f"[位置: {label}]" if label else "[位置]"
    elif msg_type == "event":
        event = _tag("Event")
        event_key = _tag("EventKey")
        text = f"[事件: {event}] {event_key}".strip() if event else ""
    else:
        text = _tag("Content") or f"[{msg_type}]"

    if chat_id:
        chat_type = "group"
        resolved_chat_id = chat_id
        resolved_chat_name = chat_name or f"企微群聊 {chat_id}"
    elif agent_id:
        chat_type = "app"
        resolved_chat_id = f"agent_{agent_id}"
        resolved_chat_name = chat_name or f"企微应用 #{agent_id}"
    else:
        chat_type = "private"
        resolved_chat_id = from_user or to_user or "wecom_direct"
        resolved_chat_name = chat_name or sender_name or "企微会话"

    if not msg_id:
        msg_id = _deterministic_msg_id(
            "wcb",
            resolved_chat_id,
            from_user,
            create_time,
            text,
        )

    return normalize_wecom_record(
        {
            "msg_id": msg_id,
            "source_mode": "wecom_callback",
            "chat_type": chat_type,
            "chat_id": resolved_chat_id,
            "chat_name": resolved_chat_name,
            "sender_id": from_user,
            "sender_name": sender_name,
            "timestamp": create_time,
            "msg_type": msg_type,
            "text": text,
            "is_self": False,
            "raw_payload": xml_str[:4000],
        },
        default_source_mode="wecom_callback",
    )


def _extract_json_message_text(item: dict[str, Any]) -> tuple[str, str]:
    """Extract `(text, msg_type)` from diverse WeCom webhook / n8n / smart-bot JSON shapes."""
    msg_type = str(item.get("msg_type") or item.get("msgtype") or "text").strip().lower() or "text"

    # Official smart-bot / group-bot nested shapes: {"msgtype": "text", "text": {"content": "..."}}
    if isinstance(item.get("text"), dict):
        content = str(item["text"].get("content") or "").strip()
        if content:
            return content, "text"
    if isinstance(item.get("markdown"), dict):
        content = str(item["markdown"].get("content") or "").strip()
        if content:
            return content, "markdown"
    if isinstance(item.get("file"), dict):
        fname = str(item["file"].get("name") or item["file"].get("filename") or "").strip()
        return (f"[文件: {fname}]" if fname else "[文件]"), "file"

    for key in ("text", "content", "message", "body"):
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip(), msg_type
    return "", msg_type


def parse_wecom_webhook_json(payload: Any) -> list[dict[str, Any]]:
    """Parse single or batch JSON webhook payload into normalized WeCom message records."""
    items: list[dict[str, Any]] = []
    if isinstance(payload, list):
        items = [x for x in payload if isinstance(x, dict)]
    elif isinstance(payload, dict):
        if isinstance(payload.get("messages"), list):
            items = [x for x in payload["messages"] if isinstance(x, dict)]
        elif isinstance(payload.get("data"), list):
            items = [x for x in payload["data"] if isinstance(x, dict)]
        else:
            items = [payload]

    records: list[dict[str, Any]] = []
    for item in items:
        text, msg_type = _extract_json_message_text(item)
        if not text:
            continue

        from_obj = item.get("from") if isinstance(item.get("from"), dict) else {}
        sender_id = str(
            item.get("sender_id")
            or item.get("userid")
            or item.get("from_user")
            or from_obj.get("userid")
            or from_obj.get("id")
            or ""
        ).strip()
        sender_name = str(
            item.get("sender_name")
            or item.get("sender")
            or item.get("username")
            or from_obj.get("name")
            or from_obj.get("alias")
            or sender_id
            or "企业成员"
        ).strip()
        chat_id = str(
            item.get("chat_id")
            or item.get("chatid")
            or item.get("group_id")
            or item.get("room_id")
            or ""
        ).strip()
        chat_name = str(
            item.get("chat_name")
            or item.get("chatname")
            or item.get("group_name")
            or item.get("room_name")
            or ""
        ).strip()
        chat_type = str(item.get("chat_type") or item.get("chattype") or "").strip().lower()
        if chat_type == "single":
            chat_type = "private"
        if chat_type not in ("group", "private", "app"):
            chat_type = "group" if (chat_id or chat_name) else "private"

        ts = _coerce_timestamp(
            item.get("timestamp")
            or item.get("create_time")
            or item.get("createtime")
            or item.get("time")
        )
        msg_id = str(item.get("msg_id") or item.get("msgid") or item.get("id") or "").strip()

        rec = normalize_wecom_record(
            {
                "msg_id": msg_id,
                "source_mode": str(item.get("source_mode") or "wecom_webhook"),
                "chat_type": chat_type,
                "chat_id": chat_id,
                "chat_name": chat_name,
                "sender_id": sender_id,
                "sender_name": sender_name,
                "timestamp": ts,
                "msg_type": msg_type,
                "text": text,
                "is_self": bool(item.get("is_self", False)),
                "raw_payload": item,
            },
            default_source_mode="wecom_webhook",
        )
        records.append(rec)
    return records


class WeComInboxStore:
    """Thread-safe SQLite (WAL mode) inbox store deduplicated by `msg_id`."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = (
            Path(db_path).expanduser() if db_path is not None else get_default_inbox_db_path()
        )
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=10000")
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS wecom_messages (
                        msg_id TEXT PRIMARY KEY,
                        source_mode TEXT NOT NULL,
                        chat_type TEXT NOT NULL,
                        chat_id TEXT NOT NULL,
                        chat_name TEXT NOT NULL,
                        sender_id TEXT NOT NULL,
                        sender_name TEXT NOT NULL,
                        timestamp INTEGER NOT NULL,
                        msg_type TEXT NOT NULL DEFAULT 'text',
                        text TEXT NOT NULL,
                        is_self INTEGER NOT NULL DEFAULT 0,
                        raw_payload TEXT NOT NULL DEFAULT '',
                        received_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_wecom_msg_ts ON wecom_messages(timestamp DESC);
                    CREATE INDEX IF NOT EXISTS idx_wecom_msg_chat ON wecom_messages(chat_id, timestamp DESC);
                    """
                )
                conn.commit()
            finally:
                conn.close()

    def insert_message(self, record: dict[str, Any]) -> tuple[bool, str]:
        """Insert a normalized message record idempotently; returns `(inserted, msg_id)`."""
        norm = normalize_wecom_record(record)
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO wecom_messages (
                        msg_id, source_mode, chat_type, chat_id, chat_name,
                        sender_id, sender_name, timestamp, msg_type, text,
                        is_self, raw_payload, received_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        norm["msg_id"],
                        norm["source_mode"],
                        norm["chat_type"],
                        norm["chat_id"],
                        norm["chat_name"],
                        norm["sender_id"],
                        norm["sender_name"],
                        int(norm["timestamp"]),
                        norm["msg_type"],
                        norm["text"],
                        1 if norm["is_self"] else 0,
                        norm["raw_payload"],
                        _now_iso(),
                    ),
                )
                conn.commit()
                return (cur.rowcount > 0), norm["msg_id"]
            finally:
                conn.close()

    def insert_messages(self, records: list[dict[str, Any]]) -> dict[str, Any]:
        inserted = 0
        duplicates = 0
        msg_ids: list[str] = []
        inserted_records: list[dict[str, Any]] = []
        for rec in records:
            ok, mid = self.insert_message(rec)
            msg_ids.append(mid)
            if ok:
                inserted += 1
                inserted_records.append(rec)
            else:
                duplicates += 1
        return {
            "inserted": inserted,
            "duplicates": duplicates,
            "msg_ids": msg_ids,
            "inserted_records": inserted_records,
        }

    def fetch_messages(
        self,
        *,
        since_ts: int = 0,
        limit: int = 500,
        chat_id: str = "",
    ) -> list[dict[str, Any]]:
        since_val = max(0, int(since_ts or 0))
        lim = max(1, int(limit or 500))
        with self._lock:
            conn = self._connect()
            try:
                if chat_id:
                    rows = conn.execute(
                        """
                        SELECT * FROM wecom_messages
                        WHERE timestamp >= ? AND chat_id = ?
                        ORDER BY timestamp DESC, msg_id DESC
                        LIMIT ?
                        """,
                        (since_val, chat_id, lim),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT * FROM wecom_messages
                        WHERE timestamp >= ?
                        ORDER BY timestamp DESC, msg_id DESC
                        LIMIT ?
                        """,
                        (since_val, lim),
                    ).fetchall()
            finally:
                conn.close()

        out: list[dict[str, Any]] = []
        for r in reversed(rows):
            out.append(
                {
                    "msg_id": str(r["msg_id"]),
                    "platform": "wecom",
                    "source_mode": str(r["source_mode"]),
                    "chat_type": str(r["chat_type"]),
                    "chat_id": str(r["chat_id"]),
                    "chat_name": str(r["chat_name"]),
                    "group_id": str(r["chat_id"]),
                    "group_name": str(r["chat_name"]),
                    "sender_id": str(r["sender_id"]),
                    "sender_name": str(r["sender_name"]),
                    "timestamp": int(r["timestamp"]),
                    "msg_type": str(r["msg_type"]),
                    "text": str(r["text"]),
                    "is_self": bool(r["is_self"]),
                }
            )
        return out

    def list_sessions(self, limit: int = 100) -> list[dict[str, Any]]:
        lim = max(1, int(limit or 100))
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT chat_id, chat_name, chat_type, source_mode,
                           MAX(timestamp) AS last_ts,
                           COUNT(*) AS message_count
                    FROM wecom_messages
                    GROUP BY chat_id
                    ORDER BY last_ts DESC
                    LIMIT ?
                    """,
                    (lim,),
                ).fetchall()
            finally:
                conn.close()
        return [
            {
                "chat_id": str(r["chat_id"]),
                "chat_name": str(r["chat_name"]),
                "chat_type": str(r["chat_type"]),
                "source_mode": str(r["source_mode"]),
                "last_ts": int(r["last_ts"] or 0),
                "message_count": int(r["message_count"] or 0),
            }
            for r in rows
        ]

    def count(self) -> int:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT COUNT(*) FROM wecom_messages").fetchone()
                return int(row[0]) if row else 0
            finally:
                conn.close()


class _WeComHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"
    allow_reuse_port = False
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        *,
        config: WeComConfig,
        store: WeComInboxStore,
        crypt: WXBizMsgCrypt | None,
        on_message: Callable[[dict[str, Any]], None] | None,
        quiet: bool,
    ) -> None:
        self.wecom_config = config
        self.inbox_store = store
        self.wecom_crypt = crypt
        self.on_message = on_message
        self.quiet = quiet
        try:
            super().__init__(server_address, handler_cls)
        except OSError as exc:
            if not address_in_use(exc):
                raise
            raise port_conflict(server_address[1], "wecom-callback", "/health") from exc


class _WeComCallbackHandler(BaseHTTPRequestHandler):
    timeout = 15

    def handle(self):
        try:
            super().handle()
        except (ConnectionError, TimeoutError):
            self.close_connection = True

    server: _WeComHTTPServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:
        if not self.server.quiet:
            super().log_message(format, *args)

    def _send_text(self, status: int, body: str, content_type: str = "text/plain; charset=utf-8") -> None:
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, status: int, obj: dict[str, Any]) -> None:
        self._send_text(
            status,
            json.dumps(obj, ensure_ascii=False),
            content_type="application/json; charset=utf-8",
        )

    def _read_body(self, max_bytes: int = 2 * 1024 * 1024) -> tuple[bytes, bool]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return b"", False
        if length > max_bytes:
            # Drain a bounded amount in chunks so Windows TCP clients cleanly receive HTTP 413 instead of RST
            remaining = min(length, max_bytes * 4)
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 65536))
                if not chunk:
                    break
                remaining -= len(chunk)
            self.close_connection = True
            return b"", True
        return self.rfile.read(length), False

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        route = parsed.path.rstrip("/") or "/"
        cfg = self.server.wecom_config
        cb_route = cfg.callback_path.rstrip("/") or "/"

        if route == "/health":
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "service": "wecom-callback",
                    "mode": cfg.source_mode,
                    "inbox_count": self.server.inbox_store.count(),
                    "callback_path": cfg.callback_path,
                    "webhook_json_path": cfg.webhook_json_path,
                    "crypto_configured": self.server.wecom_crypt is not None,
                },
            )
            return

        if route == cb_route:
            params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            msg_sig = (params.get("msg_signature") or [""])[0]
            timestamp = (params.get("timestamp") or [""])[0]
            nonce = (params.get("nonce") or [""])[0]
            echostr = (params.get("echostr") or [""])[0]

            if not (msg_sig and timestamp and nonce and echostr):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "error": "Missing required query parameters: msg_signature, timestamp, nonce, echostr"},
                )
                return

            if self.server.wecom_crypt is None:
                self._send_json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"ok": False, "error": "WeCom token / encoding_aes_key not configured"},
                )
                return

            try:
                plain_echo = self.server.wecom_crypt.verify_url(msg_sig, timestamp, nonce, echostr)
            except WeComCryptoError as exc:
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": str(exc)})
                return

            self._send_text(HTTPStatus.OK, plain_echo)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown path: {route}"})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        route = parsed.path.rstrip("/") or "/"
        cfg = self.server.wecom_config
        cb_route = cfg.callback_path.rstrip("/") or "/"
        wh_route = cfg.webhook_json_path.rstrip("/") or "/"

        if route == cb_route:
            self._handle_callback_post(parsed.query)
            return

        if route == wh_route:
            self._handle_webhook_post(parsed.query)
            return

        self._read_body()
        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown path: {route}"})

    def _handle_callback_post(self, query_str: str) -> None:
        params = urllib.parse.parse_qs(query_str, keep_blank_values=True)
        msg_sig = (params.get("msg_signature") or [""])[0]
        timestamp = (params.get("timestamp") or [""])[0]
        nonce = (params.get("nonce") or [""])[0]
        body, too_large = self._read_body()

        if too_large:
            self._send_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                {"ok": False, "error": "Request body exceeds 2MB limit"},
            )
            return
        if not body:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Empty XML body"})
            return
        if self.server.wecom_crypt is None:
            self._send_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"ok": False, "error": "WeCom token / encoding_aes_key not configured"},
            )
            return
        if not (msg_sig and timestamp and nonce):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": "Missing msg_signature, timestamp, or nonce"},
            )
            return

        try:
            inner_xml = self.server.wecom_crypt.decrypt_msg(body, msg_sig, timestamp, nonce)
        except WeComCryptoError as exc:
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": str(exc)})
            return

        try:
            record = parse_wecom_xml_message(inner_xml)
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Invalid inner XML: {exc}"})
            return

        # Skip routine WeCom system events (enter_agent / subscribe / view / LOCATION) so they do not pollute the inbox
        if record.get("msg_type") != "event" and record.get("text"):
            inserted, _mid = self.server.inbox_store.insert_message(record)
            if inserted and self.server.on_message is not None:
                try:
                    self.server.on_message(record)
                except Exception:
                    pass

        self._send_text(HTTPStatus.OK, "success")

    def _handle_webhook_post(self, query_str: str) -> None:
        # Always drain request body first so Windows TCP sockets never RST before the client reads 401/400
        body, too_large = self._read_body()
        if too_large:
            self._send_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                {"ok": False, "error": "Request body exceeds 2MB limit"},
            )
            return
        cfg = self.server.wecom_config
        if cfg.webhook_secret:
            params = urllib.parse.parse_qs(query_str, keep_blank_values=True)
            provided = (
                self.headers.get("X-WeCom-Secret")
                or self.headers.get("X-Webhook-Secret")
                or ""
            ).strip()
            if not provided:
                auth = (self.headers.get("Authorization") or "").strip()
                if auth.lower().startswith("bearer "):
                    provided = auth[7:].strip()
            if not provided:
                provided = (params.get("secret") or [""])[0].strip()

            if not provided or not hmac.compare_digest(provided, cfg.webhook_secret):
                self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Invalid X-WeCom-Secret"})
                return

        if not body:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Empty JSON body"})
            return

        try:
            payload = json.loads(body.decode("utf-8"))
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Invalid JSON: {exc}"})
            return

        records = parse_wecom_webhook_json(payload)
        if not records:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": "No valid message text found in webhook JSON payload"},
            )
            return

        res = self.server.inbox_store.insert_messages(records)
        if self.server.on_message is not None and res["inserted_records"]:
            for rec in res["inserted_records"]:
                try:
                    self.server.on_message(rec)
                except Exception:
                    pass

        self._send_json(
            HTTPStatus.OK,
            {
                "ok": True,
                "inserted": res["inserted"],
                "duplicates": res["duplicates"],
                "msg_ids": res["msg_ids"],
                "inbox_count": self.server.inbox_store.count(),
            },
        )


class WeComCallbackServer:
    """Lightweight threaded HTTP server receiving official WeCom callbacks & JSON webhooks."""

    def __init__(
        self,
        config: WeComConfig | dict[str, Any] | None = None,
        *,
        host: str | None = None,
        port: int | None = None,
        store: WeComInboxStore | None = None,
        on_message: Callable[[dict[str, Any]], None] | None = None,
        quiet: bool = True,
    ) -> None:
        cfg = (
            config
            if isinstance(config, WeComConfig)
            else WeComConfig.from_dict(config) if isinstance(config, dict) else load_wecom_config()
        )
        if host is not None:
            cfg.callback_host = str(host).strip() or "127.0.0.1"
        if port is not None:
            cfg.callback_port = int(port)

        self.config = cfg
        self.store = store if store is not None else WeComInboxStore(cfg.inbox_db_path)
        self.on_message = on_message
        self.quiet = quiet
        self._crypt: WXBizMsgCrypt | None = None
        if cfg.is_callback_crypto_configured:
            self._crypt = WXBizMsgCrypt(cfg.token, cfg.encoding_aes_key, cfg.corp_id)

        self._httpd: _WeComHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def is_running(self) -> bool:
        return self._httpd is not None and (self._thread is None or self._thread.is_alive())

    @property
    def port(self) -> int:
        if self._httpd is not None:
            return int(self._httpd.server_address[1])
        return int(self.config.callback_port)

    @property
    def host(self) -> str:
        if self._httpd is not None:
            return str(self._httpd.server_address[0])
        return str(self.config.callback_host)

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def _build_httpd(self) -> _WeComHTTPServer:
        return _WeComHTTPServer(
            (self.config.callback_host, int(self.config.callback_port)),
            _WeComCallbackHandler,
            config=self.config,
            store=self.store,
            crypt=self._crypt,
            on_message=self.on_message,
            quiet=self.quiet,
        )

    def start(self) -> str:
        """Start the callback HTTP server in a background daemon thread and return `base_url`."""
        if self._httpd is not None:
            return self.base_url
        self._httpd = self._build_httpd()
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="WeComCallbackServer",
            daemon=True,
        )
        self._thread.start()
        return self.base_url

    def serve_forever(self) -> None:
        """Run the callback HTTP server in the foreground until interrupted (Ctrl+C)."""
        if self._httpd is None:
            self._httpd = self._build_httpd()
        try:
            self._httpd.serve_forever(poll_interval=0.25)
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()

    def stop(self) -> None:
        """Cleanly shut down the HTTP server and release its socket."""
        httpd = self._httpd
        thread = self._thread
        self._httpd = None
        self._thread = None
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:
                pass
            try:
                httpd.server_close()
            except Exception:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

    def __enter__(self) -> "WeComCallbackServer":
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()


def run_callback_server(
    config: WeComConfig | dict[str, Any] | None = None,
    *,
    host: str | None = None,
    port: int | None = None,
    quiet: bool = False,
) -> int:
    """Start the blocking WeCom read-only callback/webhook gateway with a clear console banner."""
    server = WeComCallbackServer(config=config, host=host, port=port, quiet=quiet)
    cfg = server.config
    crypto_status = "已就绪 (WXBizMsgCrypt AES-256-CBC)" if cfg.is_callback_crypto_configured else "未配置 Token/EncodingAESKey (仅 JSON Webhook 可用)"
    print("=" * 64)
    print("  企业微信 (WeCom) 本地只读回调 & Webhook 接收网关")
    print("=" * 64)
    print(f"  监听地址    : http://{cfg.callback_host}:{cfg.callback_port}")
    print(f"  官方回调    : GET/POST {cfg.callback_path}")
    print(f"  JSON Webhook: POST {cfg.webhook_json_path}")
    print("  健康检查    : GET /health")
    print(f"  加解密状态  : {crypto_status}")
    print(f"  本地收件箱  : {server.store.db_path}")
    print("  安全约束    : 严格只读被动接收，绝不代发消息。按 Ctrl+C 退出。")
    print("=" * 64)
    server.serve_forever()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="企业微信 (WeCom) 本地只读回调与 Webhook 网关")
    parser.add_argument("--host", default=None, help="监听主机（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=None, help="监听端口（默认 18796）")
    parser.add_argument("--config", default=None, help="自定义 wecom_config.json 路径")
    parser.add_argument("--quiet", action="store_true", help="静默 HTTP 请求日志")
    args = parser.parse_args(argv)

    cfg = load_wecom_config(path=args.config)
    return run_callback_server(cfg, host=args.host, port=args.port, quiet=args.quiet)


if __name__ == "__main__":
    raise SystemExit(main())
