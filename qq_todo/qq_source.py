"""Unified QQ message model and dual-mode read-only source dispatcher."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from bridge.source_status import FetchBatch, error_kind
from .config import load_config


@dataclass
class QQMessage:
    """Normalized read-only QQ message across Local DB and OneBot sources."""

    msg_id: str
    source_mode: str  # "qq_local_db" | "qq_onebot"
    chat_type: str  # "group" | "private"
    group_id: str
    group_name: str
    sender_id: str
    sender_name: str
    timestamp: int
    text: str
    is_self: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class QQSourceManager:
    """Dispatch read-only QQ message retrieval across `local_db`, `onebot`, or `auto`."""

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config = config if isinstance(config, dict) else load_config()

    @property
    def mode(self) -> str:
        raw = str(self.config.get("qq_source_mode") or "local_db").strip().lower()
        return raw if raw in ("local_db", "onebot", "auto") else "local_db"

    def _make_local_reader(self):
        from .qq_local_db import QQLocalDBReader

        return QQLocalDBReader(self.config.get("local_db") or {})

    def _make_onebot_client(self):
        from .qq_onebot_client import QQOneBotClient

        return QQOneBotClient(self.config.get("onebot") or {})

    def test_source(self) -> dict[str, Any]:
        """Test connectivity/readability of the configured QQ source mode."""
        mode = self.mode
        if mode == "local_db":
            res = self._make_local_reader().test_connection()
            res.setdefault("source_mode", "local_db")
            return res

        if mode == "onebot":
            res = self._make_onebot_client().test_connection()
            res.setdefault("source_mode", "onebot")
            return res

        # auto: prefer local_db, fall back to onebot
        local_res = self._make_local_reader().test_connection()
        if local_res.get("ok"):
            local_res["source_mode"] = "local_db"
            local_res["resolved_from"] = "auto"
            return local_res

        onebot_res = self._make_onebot_client().test_connection()
        if onebot_res.get("ok"):
            onebot_res["source_mode"] = "onebot"
            onebot_res["resolved_from"] = "auto"
            onebot_res["local_db_note"] = "本地数据库不可用"
            return onebot_res

        return {
            "ok": False,
            "source_mode": "auto",
            "reason": onebot_res.get("reason") or local_res.get("reason"),
            "message": (
                f"自动模式检测失败：\n"
                f"1) 本地数据库：{local_res.get('message', '不可用')}\n"
                f"2) OneBot 接口：{onebot_res.get('message', '不可用')}"
            ),
            "local_db": local_res,
            "onebot": onebot_res,
        }

    def list_sessions(self, limit: int = 100) -> list[dict[str, Any]]:
        if self.mode == "onebot":
            client=self._make_onebot_client()
            groups=[dict(chat_id=str(g["group_id"]),chat_name=g.get("group_name"),chat_type="group")
                    for g in client.list_groups()[:client.max_groups]]
            private=[dict(chat_id=str(f["user_id"]),chat_name=f.get("remark") or f.get("nickname"),chat_type="private")
                     for f in client.list_friends()[:client.max_groups]]
            return (groups+private)[:limit]
        return self._make_local_reader().list_sessions(limit)

    def fetch_recent_messages(
        self,
        since_ts: int,
        *,
        limit: int = 500,
    ) -> tuple[list[QQMessage], dict[str, Any]]:
        """Fetch recent messages according to `qq_source_mode` with group whitelist/blacklist filtering."""
        mode = self.mode
        sync_cfg = self.config.get("sync") or {}
        whitelist = {str(x).strip() for x in (sync_cfg.get("group_whitelist") or []) if str(x).strip()}
        blacklist = {str(x).strip() for x in (sync_cfg.get("group_blacklist") or []) if str(x).strip()}

        def _filter_groups(messages: list[QQMessage]) -> list[QQMessage]:
            if not whitelist and not blacklist:
                return messages
            filtered: list[QQMessage] = []
            for m in messages:
                if m.chat_type != "group":
                    filtered.append(m)
                    continue
                keys = {m.group_id.strip(), m.group_name.strip()}
                if whitelist and not (keys & whitelist):
                    continue
                if blacklist and (keys & blacklist):
                    continue
                filtered.append(m)
            return filtered

        meta = {"resolved_from": "auto"} if mode == "auto" else {}
        if mode != "onebot":
            try:
                reader = self._make_local_reader()
                if mode == "local_db" or reader.test_connection().get("ok"):
                    raw = reader.fetch_recent_messages(since_ts=since_ts, limit=limit)
                    msgs = _filter_groups(raw)
                    return msgs, dict(meta, **raw.meta, source_mode="qq_local_db",
                                      raw_count=len(msgs), truncated=len(raw) >= limit)
                meta["fallback_reason"] = "local_db unavailable"
            except Exception as exc:
                if mode == "local_db":
                    failed = FetchBatch()
                    failed.fail("local_db", exc)
                    return [], dict(failed.meta, source_mode="qq_local_db", raw_count=0)
                meta["fallback_reason"] = error_kind(exc)

        try:
            client = self._make_onebot_client()
            per_group = int((self.config.get("onebot") or {}).get("messages_per_group") or 40)
            batch = client.fetch_recent_messages(since_ts=since_ts, limit_per_group=per_group)
        except Exception as exc:
            batch = FetchBatch()
            batch.fail("onebot", exc)
        msgs = _filter_groups(batch)
        return msgs[:limit], dict(meta, **batch.meta, source_mode="qq_onebot",
                                 raw_count=len(msgs), truncated=len(msgs) > limit)
