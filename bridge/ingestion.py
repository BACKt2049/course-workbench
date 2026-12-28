"""Durable, inclusive fetch cursors and a local per-conversation queue."""

from datetime import datetime, timedelta
import json
from pathlib import Path
import time

from .task_service import Conflict, digest, encode, now, uid
from .wechat_db_client import session_display_name, _parse_iso_to_unix

# The rescan button, automatic WeChat pickup and queue priority share this window.
WECHAT_PRIORITY_HOURS = 3

DEFAULTS = dict(
    collection="on",
    priority="normal",
    mode="related",
    model="configured",
    reminder="normal",
    retain_days=30,
    attachments=True,
    timezone="local",
    prompt="",
    keywords="",
    batch_size=40,
    auto_list=True,
    history=[],
)
OPTIONS = dict(
    collection=("on", "paused", "excluded"),
    priority=("normal", "focus"),
    mode=("related", "list", "course", "quiet"),
    model=("local", "configured"),
    reminder=("normal", "mute", "deadline"),
)


def validate_policy(policy):
    for key, value in policy.items():
        if (
            key == "history"
            and value != []
            and (not isinstance(value, list) or len(value) != 2 or any(type(i) is not int for i in value))
        ):
            raise ValueError("回看日期无效")
        if key not in DEFAULTS or type(value) is not type(DEFAULTS[key]):
            raise ValueError("规则字段无效")
        if key in OPTIONS and value not in OPTIONS[key]:
            raise ValueError("不支持此规则值")
        if key == "timezone" and value != "local":
            from zoneinfo import ZoneInfo

            try:
                ZoneInfo(value)
            except KeyError as exc:
                raise ValueError("时区不可用") from exc
        if isinstance(value, str) and len(value) > 2000:
            raise ValueError("规则过长")
    if not 1 <= policy.get("batch_size", 40) <= 100 or not 0 <= policy.get("retain_days", 30) <= 3650:
        raise ValueError("规则数值超出范围")
    return {**DEFAULTS, **policy}


def register(db, provider, account, talker, name):
    if not talker:
        raise ValueError("缺少会话 ID")
    sid = digest([provider, account, talker])
    db.execute(
        """INSERT INTO sources(source_id,provider,account_key,talker,name) VALUES(?,?,?,?,?)
                  ON CONFLICT(source_id) DO UPDATE SET name=excluded.name""",
        (sid, provider, account, talker, name),
    )
    return sid


def sources(db):
    return [
        dict(dict(row), policy={**DEFAULTS, **json.loads(row["policy"])}, roles=json.loads(row["roles"]))
        for row in db.execute("""
         SELECT s.*,x.since,x.chat_type,x.source_id IS NOT NULL selected,
         (SELECT json_group_array(role_id) FROM source_roles WHERE source_id=s.source_id) roles,
         (SELECT max(sent_at) FROM source_events WHERE source_id=s.source_id) latest_message,(SELECT count(*) FROM source_events m WHERE m.source_id=s.source_id
         AND m.state IN ('queued','failed')) pending FROM sources s LEFT JOIN selection x USING(source_id) ORDER BY name""")
    ]


def configure(db, sid, policy, revision, *, internal=False):
    if not internal and "history" in policy:
        raise ValueError("请在来源管理中选择回看日期")
    row = db.execute("SELECT * FROM sources WHERE source_id=?", (sid,)).fetchone()
    if not row:
        raise KeyError(sid)
    if row["revision"] != revision:
        raise Conflict()
    effective = validate_policy({**json.loads(row["policy"]), **policy})
    db.execute("UPDATE sources SET policy=?,revision=revision+1 WHERE source_id=?", (encode(effective), sid))
    if not internal:
        # Old editors may adjust a policy, but must not implicitly enroll a chat.
        previous = json.loads(row["policy"]).get("collection", "on")
        if previous != "on" and effective["collection"] == "on":
            from .providers import source_allowed

            if not source_allowed(db, sid):
                raise ValueError("请先在会话目录中选择该会话")
            kind = "group" if row["talker"].endswith("@chatroom") else "private"
            db.execute(
                """INSERT INTO selection VALUES(?,?,?) ON CONFLICT(source_id)
                            DO UPDATE SET since=excluded.since""",
                (sid, int(time.time()), kind),
            )
        # Invalidate in-flight bulk reads when a legacy editor changes policy.
        db.execute(
            """UPDATE provider_rules SET revision=revision+1 WHERE provider=? AND account_key=?""",
            (row["provider"], row["account_key"]),
        )
    if effective["collection"] == "excluded":
        hold(db, sid)
    if not internal:
        from .agent_work import retire_stale
        retire_stale(db)
    expire(db, sid, effective)
    return {"revision": revision + 1, "policy": effective}


def hold(db, sid):
    """Withdraw unprocessed work. A later explicit fetch can requeue individual events."""
    db.execute(
        """UPDATE extraction_runs SET output=NULL,state='held'
         WHERE batch_id IN (SELECT batch_id FROM source_events
            WHERE source_id=? AND state IN ('queued','failed') AND batch_id IS NOT NULL)""",
        (sid,),
    )
    db.execute(
        """UPDATE source_events SET state='held',batch_id=NULL,error=''
                 WHERE source_id=? AND state IN ('queued','failed')""",
        (sid,),
    )


def expire(db, sid, policy):
    cutoff = (datetime.now() - timedelta(days=policy["retain_days"])).isoformat(sep=" ", timespec="seconds")
    ids = """SELECT event_id FROM source_events WHERE source_id=? AND saved_at<=?
             AND state IN ('done','filtered','held','dead_letter') AND body!=''"""
    db.execute(f"DELETE FROM message_info WHERE event_id IN ({ids})", (sid, cutoff))
    db.execute(f"DELETE FROM evidence WHERE event_id IN ({ids})", (sid, cutoff))
    db.execute(
        f"UPDATE extraction_runs SET output=NULL WHERE batch_id IN (SELECT batch_id FROM source_events WHERE event_id IN ({ids}))",
        (sid, cutoff),
    )
    db.execute(f"UPDATE source_events SET body='',sender='' WHERE event_id IN ({ids})", (sid, cutoff))


def purge_expired(db):
    """Also enforce retention for inactive and paused sources."""
    current = now()
    for row in db.execute(
        """SELECT s.source_id,s.policy FROM sources s WHERE EXISTS (
        SELECT 1 FROM source_events e WHERE e.source_id=s.source_id AND e.body!=''
        AND e.state IN ('done','filtered','held','dead_letter')
        AND e.saved_at<=datetime(?, '-'||coalesce(json_extract(s.policy,'$.retain_days'),30)||' days'))""",
        (current,),
    ).fetchall():
        expire(db, row[0], {**DEFAULTS, **json.loads(row[1])})


def _retry_files(db, sid, eid, storage, days, talker):
    from .message_info import cache_files, materials

    # Trust only the original retained metadata, never a replacement payload
    # supplied with a reused server ID. Replays do not reset the retention clock.
    row = db.execute(
        """SELECT i.*,m.sent_at FROM message_info i JOIN source_events m USING(event_id)
           WHERE event_id=? AND source_id=? AND m.body!='' AND m.state!='held'
             AND m.saved_at>datetime(?, '-'||?||' days')
             AND (json_array_length(i.payload,'$.files')>0 OR json_extract(i.payload,'$.media.mediaPath') IS NOT NULL)""",
        (eid, sid, now(), days),
    ).fetchone()
    if not row:
        return
    payload = json.loads(row["payload"])
    missing = [f for f in materials(payload) if not f.get("digest")]
    if not missing:
        return
    cache_files(db, {"files": missing}, storage, row["sent_at"], talker)
    if encode(payload) != row["payload"]:
        db.execute("UPDATE message_info SET payload=? WHERE event_id=?", (encode(payload), eid))
    if any(f.get("digest") for f in missing):
        return dict(event_id=eid, server_id=row["server_id"], reply_id=row["reply_id"], files=missing)


def stage(db, sid, messages, *, storage=None):
    from .message_info import describe, cache_files, reconcile_files
    from .providers import source_allowed

    row = db.execute("SELECT policy,provider,talker FROM sources WHERE source_id=?", (sid,)).fetchone()
    policy = json.loads(row["policy"])
    if policy.get("collection", "on") != "on":
        return 0
    if storage and row["provider"] == "wechat" and not source_allowed(db, sid):
        return 0
    days = policy.get("retain_days", 30)
    wechat = row["provider"] == "wechat"
    can_cache = wechat and days and storage and policy.get("attachments", True)
    recovered = []
    last_info = None
    events, metadata = db.cursor(), db.cursor()
    count = 0
    for msg in messages:
        text = str(msg.get("text") or msg.get("content") or "").strip()
        stamp = str(msg.get("time") or msg.get("t") or "")
        sender = str(msg.get("sender") or "")
        own = msg.get("isSelf", msg.get("is_self", sender in ("我", "[我]"))) in (True, 1)
        server, reply, info = describe(msg, policy.get("attachments", True), wechat=wechat)
        if wechat and (reply or msg.get("type") == 49 or info["appType"] == 57):
            # Older bridges append a quoted preview. It belongs to the original author.
            text = text.split("\n▎回复 ", 1)[0].strip()
        if wechat:
            if info["voice"] and text in ("", "[语音]"):
                text = info["voice"]["transcript"].strip() or "[语音]"
            if not text and info["media"]:
                text = "[图片]" if info["media"]["kind"] == "image" else "[视频]"
            if not text and info["links"]:
                text = "[链接] " + (info["links"][0]["title"] or info["links"][0]["url"])
            if not text and info["forwardTree"]:
                text = "[合并转发]"
        if row["provider"] in ("qq", "wecom") and msg.get("chat_type") in ("private", "group"):
            info["chat_type"] = msg["chat_type"]
        if not text and info["files"]:
            text = "[文件] " + info["files"][0]["name"]
        external = (
            ("server:" + server if server else "") or msg.get("msg_id") or msg.get("seq") or msg.get("id")
        )
        key = str(external or digest([stamp, sender, own, text]))
        eid = digest([sid, key])
        filtered = (
            not text
            or msg.get("type") in (10000, 10002, 47)
            or text in ("[表情]", "[动画表情]")
            or (text in ("[图片]", "[视频]") and not info.get("media"))
        )
        evidence_only = wechat and text in ("[图片]", "[视频]", "[语音]", "[合并转发]")
        cur = events.execute(
            """INSERT OR IGNORE INTO source_events
            (event_id,source_id,external_id,fallback,sent_at,sender,is_self,body,digest,state,saved_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(event_id) DO UPDATE SET state=excluded.state,body=excluded.body,sender=excluded.sender,
              digest=excluded.digest,saved_at=excluded.saved_at,is_self=excluded.is_self,sent_at=excluded.sent_at
            WHERE source_events.state='held'""",
            (
                eid,
                sid,
                key,
                int(not external),
                stamp,
                sender,
                int(own),
                text if not filtered else "",
                digest(text),
                "filtered" if filtered else "done" if evidence_only else "queued",
                now(),
            ),
        )
        if cur.rowcount and not filtered:
            if can_cache:
                cache_files(db, info, storage, stamp, row["talker"])
            # Consecutive text messages often share identical metadata. Voice durations
            # can compare equal as int/float but serialize differently.
            if info != last_info or info.get("voice"):
                payload = encode(info)
                last_info = info
            metadata.execute("INSERT OR REPLACE INTO message_info VALUES(?,?,?,?)",
                             (eid, server, reply, payload))
            if evidence_only and can_cache:
                recovered.append(dict(info, event_id=eid, server_id=server, reply_id=reply))
        elif not cur.rowcount and can_cache:
            late = _retry_files(db, sid, eid, storage, days, row["talker"])
            if late:
                recovered.append(late)
        count += cur.rowcount
    if recovered:
        reconcile_files(db, sid, recovered)
    return count


def _retire_exhausted(db, sid):
    """Retire failures from before the limit, without spending a sixth request."""
    from .extraction import MAX_BATCH_ATTEMPTS

    batches = db.execute(
        """SELECT DISTINCT m.batch_id FROM source_events m JOIN extraction_runs r USING(batch_id)
           WHERE m.source_id=? AND m.state IN ('queued','failed')
             AND (r.state='dead_letter' OR (r.state='failed' AND r.attempts>=?))""",
        (sid, MAX_BATCH_ATTEMPTS),
    ).fetchall()
    for (batch,) in batches:
        db.execute("UPDATE extraction_runs SET state='dead_letter' WHERE batch_id=? AND state='failed'", (batch,))
        db.execute("""UPDATE source_events SET state='dead_letter' WHERE batch_id=? AND state IN ('queued','failed')
                   AND EXISTS (SELECT 1 FROM extraction_runs WHERE batch_id=? AND state='dead_letter')""",
                   (batch, batch))
    return bool(batches)


def _queue_sources(db, provider, account):
    from .providers import rule, permitted

    rules = {}
    for src in sources(db):
        key = src["account_key"]
        if (
            src["provider"] != provider
            or (account is not None and key != account)
            or src["policy"]["collection"] != "on"
            or not src["pending"]
            or key == "self-import"
        ):
            continue
        if key not in rules:
            rules[key] = rule(db, provider, key)
        settings = rules[key]
        if (account is not None or settings["revision"]) and not permitted(settings, src):
            continue
        if settings["strict"] and provider in ("qq", "wecom"):
            continue
        if _retire_exhausted(db, src["source_id"]):
            # The aggregate in sources() predates legacy batch retirement.
            src["pending"] = db.execute(
                "SELECT count(*) FROM source_events WHERE source_id=? AND state IN ('queued','failed')",
                (src["source_id"],),
            ).fetchone()[0]
        if src["pending"]:
            yield src


def queued_counts(store, provider="wechat", account=None):
    """Count eligible sessions and messages without materializing the patrol payload."""
    sessions = messages = 0
    with store._connect() as db:
        for src in _queue_sources(db, provider, account):
            sessions += 1
            messages += src["pending"]
    return sessions, messages


def queued(store, provider="wechat", account=None, *, include_retry_state=False):
    convs = []
    with store._connect() as db:
        for src in _queue_sources(db, provider, account):
            rows = db.execute(
                """SELECT e.*,i.server_id,i.reply_id,i.payload FROM source_events e LEFT JOIN message_info i
                               USING(event_id) WHERE source_id=? AND state IN ('queued','failed')
                               ORDER BY sent_at,e.rowid""",
                (src["source_id"],),
            ).fetchall()
            msgs = [
                dict(
                    event_id=r["event_id"],
                    batch_id=r["batch_id"],
                    sender=r["sender"],
                    server_id=r["server_id"],
                    reply_id=r["reply_id"],
                    **json.loads(r["payload"] or "{}"),
                    t=r["sent_at"],
                    text=r["body"],
                    is_self=bool(r["is_self"]),
                )
                for r in rows
            ]
            if include_retry_state:
                for msg, row in zip(msgs, rows):
                    if row["state"] == "failed":
                        msg["_retry_failed"] = True
            if msgs:
                convs.append(
                    dict(
                        src,
                        messages=msgs,
                        total_new=len(msgs),
                        is_group=(src["chat_type"] or msgs[0].get("chat_type")) == "group"
                        or src["talker"].endswith("@chatroom"),
                    )
                )
    return sorted(convs, key=lambda c: (c["policy"]["priority"] != "focus", c.get("last_processed") or ""))


def save_json(path, data):
    tmp = Path(path).with_suffix(f".{uid()}.tmp")
    tmp.parent.mkdir(exist_ok=True, parents=True)
    tmp.write_text(encode(data), encoding="utf-8")
    tmp.replace(path)


def fetch(store, client, config, watermarks, initial_hours, max_sessions, lookback_hours):
    from .providers import wechat_account, scope, permitted, lower_bound, wechat_directory, rule

    status = client.get_status()
    account = wechat_account(status)
    with store._connect() as db:
        settings, registered = scope(db, "wechat", account)
    index = {}
    if settings["mode"] == "all":
        index = {s["username"]: s for s in wechat_directory(client)}
    explicit = {talker for talker, src in registered.items() if src["selected"]}
    selected = sorted(
        set(index) | explicit,
        key=lambda k: (registered.get(k, {}).get("policy", {}).get("priority") != "focus", k),
    )
    result = dict(
        sessions_checked=0,
        saved=0,
        fetched=0,
        excluded=0,
        failed_fetch=[],
        uncovered=[],
        account_key=account,
        truncated=False,
    )
    cursors = {}
    for talker in dict.fromkeys(selected):
        entry = registered.get(talker)
        if not permitted(settings, entry):
            result["excluded"] += 1
            continue
        name = (
            session_display_name(index[talker])
            if talker in index
            else registered.get(talker, {}).get("name", talker)
        )
        with store.service.transaction() as db:
            if settings != rule(db, "wechat", account):
                raise Conflict()
            sid = register(db, "wechat", account, talker, name)
            row = db.execute("SELECT * FROM sources WHERE source_id=?", (sid,)).fetchone()
            policy = {**DEFAULTS, **json.loads(row["policy"])}
            expire(db, sid, policy)
        if policy["collection"] != "on":
            result["excluded"] += 1
            continue
        result["sessions_checked"] += 1
        ts, seq = row["fetch_ts"], row["fetch_seq"]
        start_cursor = (
            min(ts, int(time.time() - lookback_hours * 3600)) if lookback_hours and lookback_hours > 0 else ts
        )
        since = max(start_cursor, lower_bound(settings, entry))
        windows = [(since, None)]
        if policy["history"]:
            start, stop = policy["history"]
            if start < since:
                windows.insert(0, (start, min(since, stop) - 1))
        try:
            for start, end in windows:
                offset, previous = 0, None
                while True:
                    with store._connect() as db:
                        if (
                            settings != rule(db, "wechat", account)
                            or db.execute(
                                "SELECT revision FROM sources WHERE source_id=?", (sid,)
                            ).fetchone()[0]
                            != row["revision"]
                        ):
                            raise Conflict()
                    if wechat_account(client.get_status()) != account:
                        raise Conflict()
                    page = client.get_messages(
                        talker,
                        limit=120,
                        offset=offset,
                        reverse=False,
                        start_time=start,
                        **({"end_time": end} if end is not None else {}),
                    )
                    if not isinstance(page, list):
                        raise ValueError("invalid page")
                    if page and page == previous:
                        result["truncated"] = True
                        raise ValueError("repeated page")
                    previous = page
                    if wechat_account(client.get_status()) != account:
                        raise Conflict()
                    allowed = []
                    for message in page:
                        if (message.get("talker") or talker) != talker:
                            continue
                        stamp = _parse_iso_to_unix(str(message.get("time") or ""))
                        if stamp and stamp >= start and (end is None or stamp <= end):
                            allowed.append(message)
                            if end is None:
                                ts, seq = max((ts, seq), (stamp, int(message.get("seq") or 0)))
                    result["fetched"] += len(allowed)
                    with store.service.transaction() as db:
                        if (
                            settings != rule(db, "wechat", account)
                            or db.execute(
                                "SELECT revision FROM sources WHERE source_id=?", (sid,)
                            ).fetchone()[0]
                            != row["revision"]
                        ):
                            raise Conflict()
                        storage = status.get("wechatDbSrcPath")
                        if storage:
                            from .wechat_sqlite_reader import NativeWeChatReader
                            if isinstance(client, NativeWeChatReader):
                                storage = client.media_dir
                        saved = stage(db, sid, allowed, storage=storage)
                        # Stage each page idempotently, but only acknowledge the whole
                        # range on the last live page. An earlier shard may arrive mid-read.
                        if end is None and len(page) < 120:
                            changed = db.execute(
                                """UPDATE sources SET fetch_ts=?,fetch_seq=?,last_fetch=?,error='',
                                   policy=json_remove(policy,'$.history')
                                   WHERE source_id=? AND fetch_ts=? AND fetch_seq=?""",
                                (ts, seq, now(), sid, row["fetch_ts"], row["fetch_seq"]),
                            )
                            if not changed.rowcount:
                                raise Conflict()
                    result["saved"] += saved
                    offset += len(page)
                    if len(page) < 120:
                        break
            cursors[talker] = {"last_ts": ts, "last_seq": seq, "account_key": account}
        except Exception as exc:
            result["failed_fetch"].append(sid)
            with store._connect() as db:
                db.execute(
                    "UPDATE sources SET error=? WHERE source_id=?", ("拉取失败 " + type(exc).__name__, sid)
                )
    if selected and wechat_account(client.get_status()) != account:
        raise Conflict()
    return result, cursors
