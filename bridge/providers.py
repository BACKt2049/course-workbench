"""Account-scoped collection. Discovery never persists conversation previews."""

from datetime import date, datetime, time as daytime, timedelta
import time

from .task_service import Conflict, digest

PROVIDERS = ("wechat", "qq", "wecom")


def wechat_account(status):
    from .wechat_db_client import SNAPSHOT_MODES

    value = status.get("selfWxid")
    if status.get("readerMode") not in SNAPSHOT_MODES:
        value = value or status.get("wechatDbSrcPath") or status.get("dbSrcPath")
    if status.get("hasData") is False or status.get("dbCount") == 0 or not isinstance(value, str) or not value.strip() or value == "not configured":
        raise ValueError("无法确定当前微信账号，暂停采集")
    return digest(value)


def adapter_account(provider, adapter, config):
    """Resolve identity before requesting a bulk page. Pin auto adapters to that account."""
    if getattr(adapter, "account_key", ""):
        return digest(adapter.account_key)
    cfg = getattr(adapter, "config", None)
    if provider == "qq" and cfg is not None:
        probe = adapter.test_source()
        if not probe.get("ok"):
            from .source_status import SourceProbeError
            raise SourceProbeError(probe.get("reason") or "unavailable")
        mode = probe["source_mode"]
        identity = probe.get("user_id") if mode == "onebot" else probe.get("source_path")
        if not identity:
            raise ValueError("无法识别 QQ 账号")
        cfg["qq_source_mode"] = mode
        if mode == "local_db":
            cfg["local_db"]["db_path"] = identity
        return digest(identity)
    if provider == "wecom" and cfg is not None:
        mode = adapter.mode
        if mode in ("local_db", "auto"):
            cfg.wxwork_data_dir = cfg.resolved_wxwork_data_dir()
        if mode == "drop":
            return digest(cfg.drop_dir)
        return digest([mode, cfg.corp_id, cfg.wxwork_data_dir, cfg.inbox_db_path, cfg.drop_dir])
    path = config.get(provider + "_db_path") or config.get(provider + "_drop_dir")
    if not path:
        raise ValueError("无法确定来源账号")
    return digest(path)


def rule(db, provider, account):
    row = db.execute(
        "SELECT * FROM provider_rules WHERE provider=? AND account_key=?", (provider, account)
    ).fetchone()
    return (
        dict(row)
        if row
        else dict(provider=provider, account_key=account, revision=0, mode="selected", strict=0, since=0)
    )


def scope(db, provider, account):
    from .ingestion import sources

    settings = rule(db, provider, account)
    registered = {
        s["talker"]: s for s in sources(db) if s["provider"] == provider and s["account_key"] == account
    }
    return settings, registered


def permitted(settings, entry):
    if not settings["revision"]:
        return False
    if entry and entry["policy"]["collection"] != "on":
        return False
    return settings["mode"] == "all" or bool(entry and entry["selected"])


def any_selected(db, provider, account):
    settings, entries = scope(db, provider, account)
    return settings["mode"] == "all" or any(permitted(settings, src) for src in entries.values())


def allowed_sources(db, ids):
    """Resolve one batch from current account rules. Never reuse grants across reads."""
    from .task_service import encode

    if not ids:
        return set()
    rows = db.execute("""
        SELECT s.source_id, s.provider, s.account_key, json_extract(s.policy,'$.collection') collection,
               x.source_id IS NOT NULL selected, p.revision, p.mode, p.strict
        FROM sources s LEFT JOIN selection x USING(source_id)
        LEFT JOIN provider_rules p USING(provider,account_key)
        WHERE s.source_id IN (SELECT value FROM json_each(?))""", (encode(list(ids)),))
    allowed = set()
    for row in rows:
        if (row["collection"] or "on") != "on":
            continue
        if row["account_key"] not in ("self-import", "paste") and row["provider"] in PROVIDERS:
            if row["strict"] and row["provider"] in ("qq", "wecom"):
                continue
            if not row["revision"] or not (row["mode"] == "all" or row["selected"]):
                continue
        allowed.add(row["source_id"])
    return allowed


def source_allowed(db, sid):
    return sid in allowed_sources(db, [sid])


def lower_bound(settings, entry):
    if entry and entry["since"] is not None:
        return max(settings["since"], entry["since"])
    return settings["since"]


def in_window(settings, entry, stamp):
    if not stamp or not permitted(settings, entry):
        return False
    if stamp >= lower_bound(settings, entry):
        return True
    history = entry and entry["policy"].get("history")
    return bool(history and history[0] <= stamp < history[1])


def history_window(value):
    if not value:
        return []
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError("需要完整的回看日期范围")
    start, end = (date.fromisoformat(x) for x in value)
    if start > end or end > date.today():
        raise ValueError("回看范围无效")
    return [int(datetime.combine(d, daytime.min).timestamp()) for d in (start, end + timedelta(days=1))]


def configure(db, provider, body, revision):
    from .ingestion import register, configure as change, hold
    from .personal import assign

    account = body.get("account_key")
    if provider not in PROVIDERS or not isinstance(account, str) or not account:
        raise ValueError("请先刷新当前账号的会话目录")
    old, registered = scope(db, provider, account)
    if revision != old["revision"]:
        raise Conflict()
    mode = body.get("mode", old["mode"])
    strict = body.get("strict", bool(old["strict"]))
    if mode not in ("selected", "all") or type(strict) is not bool:
        raise ValueError("采集模式无效")
    stamp = int(time.time())
    since = stamp if not revision or mode != old["mode"] else old["since"]
    db.execute(
        """INSERT INTO provider_rules VALUES(?,?,?,?,?,?)
                ON CONFLICT(provider,account_key) DO UPDATE SET mode=excluded.mode,
                strict=excluded.strict,since=excluded.since,revision=excluded.revision""",
        (provider, account, mode, int(strict), since, revision + 1),
    )
    # Unconfirmed rows from earlier versions are never a grant to process old messages.
    if not revision:
        for src in registered.values():
            hold(db, src["source_id"])
    seen = set()
    for item in body.get("conversations", []):
        talker = item["talker"]
        if not isinstance(talker, str) or not talker.strip() or len(talker) > 512:
            raise ValueError("会话标识无效")
        if talker in seen or item.get("chat_type", "group") not in ("group", "private"):
            raise ValueError("重复的会话或无效的会话类型")
        seen.add(talker)
        current = registered.get(talker)
        if item.get("revision", 0) != (current["revision"] if current else 0):
            raise Conflict()
        sid = register(db, provider, account, talker, item.get("name") or talker)
        policy = dict(item.get("policy", {}))
        if "history" in policy:
            raise ValueError("请通过日期范围指定回看")
        selected = item.get("selected", True)
        if type(selected) is not bool:
            raise ValueError("选择无效")
        keep_selection = item.get("preserve_selection") is True
        if keep_selection:
            selected = bool(current and current["selected"])
        if not selected and mode == "all" and not keep_selection:
            policy["collection"] = "excluded"
        if "history" in item:
            policy["history"] = history_window(item["history"])
        if (not selected and mode != "all") or policy.get("collection", "on") != "on":
            policy["history"] = []
        effective = change(db, sid, policy, current["revision"] if current else 1, internal=True)
        if "roles" in item:
            assign(db, "source", sid, item["roles"])
        db.execute("DELETE FROM selection WHERE source_id=?", (sid,))
        if selected:
            start = current["since"] if current and current["selected"] and permitted(old, current) else stamp
            db.execute(
                "INSERT INTO selection VALUES(?,?,?)",
                (sid, start, item.get("chat_type") or (current or {}).get("chat_type") or "group"),
            )
        if not selected and mode == "selected":
            hold(db, sid)
        if not selected or effective["policy"]["collection"] != "on" or "history" in item:
            db.execute("UPDATE sources SET fetch_ts=0,fetch_seq=0 WHERE source_id=?", (sid,))
    if old["mode"] == "all" and mode == "selected":
        for (sid,) in db.execute(
            """SELECT source_id FROM sources WHERE provider=? AND account_key=?
                       AND source_id NOT IN (SELECT source_id FROM selection)""",
            (provider, account),
        ).fetchall():
            hold(db, sid)
            db.execute("UPDATE sources SET policy=json_remove(policy,'$.history') WHERE source_id=?", (sid,))
    if old["mode"] != mode or old["strict"] != strict:
        db.execute(
            "UPDATE sources SET revision=revision+1 WHERE provider=? AND account_key=?", (provider, account)
        )
    from .agent_work import retire_stale
    retire_stale(db)
    return rule(db, provider, account)


def status(db):
    result = []
    for provider in PROVIDERS:
        stats = dict(
            db.execute(
                """SELECT max(last_fetch) collected,max(last_processed) processed,
            (SELECT count(*) FROM source_events e JOIN sources x USING(source_id)
             WHERE x.provider=?) messages FROM sources WHERE provider=?""",
                (provider, provider),
            ).fetchone()
        )
        stats.update(
            dict(
                db.execute(
                    """SELECT count(*) tasks,max(created_at) stored FROM tasks
                                      WHERE source_platform=?""",
                    (provider,),
                ).fetchone()
            )
        )
        result.append(dict(provider=provider, **stats))
    return {"providers": result}


def discover(store, provider, query):
    from .config import BridgeConfig
    from .hybrid_worker import load_or_create_hybrid_config, build_qq_source_config, _create_wecom_source
    from .wechat_db_client import (
        WeChatConnectionError, open_wechat_reader, reader_settings, connection_state, diagnose_wechat_connection,
        session_display_name, status_code, workbench_version,
    )

    if provider not in PROVIDERS:
        raise KeyError(provider)
    legacy, items = [], {}
    connected = True
    needs_restart = False
    diagnosis = None
    try:
        if provider == "wechat":
            from .auto_todo_worker import read_worker_config

            config = BridgeConfig().data
            reader_cfg = reader_settings(read_worker_config(), config)
            legacy = config.get("wechat_db_watch_sessions") or []
            url = reader_cfg["wechat_db_url"]
            cli_dir = reader_cfg.get("wechat_cli_dir", "")
            diagnosis = diagnose_wechat_connection(url, cli_dir, worker_cfg=reader_cfg)
            if diagnosis["code"] != "ready":
                raise WeChatConnectionError(diagnosis)
            client = open_wechat_reader(reader_cfg)
            status = client.get_status()
            code = status_code(status)
            if code != "ready":
                raise WeChatConnectionError(connection_state(code, **diagnosis))
            account = wechat_account(status)
            needs_restart = workbench_version(status) < 4
            for row in wechat_directory(client):
                key = row["username"]
                items[key] = (session_display_name(row), "group" if key.endswith("@chatroom") else "private")
            after = client.get_status()
            code = status_code(after)
            if code != "ready" or account != wechat_account(after):
                raise WeChatConnectionError(connection_state(
                    "account_unknown" if code == "ready" else code, **diagnosis))
        else:
            config = load_or_create_hybrid_config()
            legacy = config.get(provider + "_watch_groups") or []
            if provider == "qq":
                from qq_todo.qq_source import QQSourceManager

                client = QQSourceManager(build_qq_source_config(config))
            else:
                client = _create_wecom_source(config)
            account = adapter_account(provider, client, config)
            with store._connect() as db:
                strict = rule(db, provider, account)["strict"]
            if not strict and provider == "wecom":
                connected = client.is_available()
            if not strict and connected:
                for row in client.list_sessions(limit=2000):
                    key = str(row.get("chat_id") or row.get("group_id") or "")
                    if key:
                        items[key] = (
                            row.get("chat_name") or row.get("group_name") or key,
                            row.get("chat_type", "group"),
                        )
            if account != adapter_account(provider, client, config):
                raise Conflict()
    except WeChatConnectionError:
        raise
    except Exception as exc:
        if diagnosis:
            failure = diagnose_wechat_connection(url, cli_dir, worker_cfg=reader_cfg)
            if failure["code"] == "ready":
                problems = {"native": "db_not_decrypted", "bundled": "bundled_query_failed",
                            "live": "decrypt_failed"}
                failure = connection_state(problems.get(failure["reader_mode"], "port_occupied"), **failure)
            raise WeChatConnectionError(failure) from None
        raise ValueError("无法读取会话目录，请检查本机连接或账号后重试") from exc
    with store._connect() as db:
        settings, registered = scope(db, provider, account)
    visible = len(items)
    for key, src in registered.items():
        items.setdefault(key, (src["name"], src["chat_type"] or "group"))
    result = []
    for key, (name, kind) in items.items():
        src = registered.get(key)
        if query.get("type", [kind])[0] not in ("all", kind):
            continue
        if query.get("q", [""])[0].casefold() not in (name + key).casefold():
            continue
        result.append(
            {
                **(src or {}),
                "talker": key,
                "name": name,
                "chat_type": kind,
                "enabled": permitted(settings, src),
                "legacy": key in legacy or name in legacy,
            }
        )
    if diagnosis and settings["mode"] == "selected" and not any(
        permitted(settings, src) for src in registered.values()
    ):
        diagnosis = connection_state("ready_empty_selection", **diagnosis)
    return dict(
        settings,
        **({"diagnosis": diagnosis} if diagnosis else {}),
        connected=connected,
        visible=visible,
        conversations=result,
        legacy=legacy,
        needs_restart=needs_restart,
        blocked=bool(settings["strict"] and provider != "wechat"),
    )


def wechat_directory(client):
    seen = set()
    offset = 0
    while True:
        page = client.list_sessions(limit=200, **({"offset": offset} if offset else {}))
        if not isinstance(page, list):
            raise ValueError("会话目录格式错误")
        count = len(seen)
        offset += len(page)
        for row in page:
            key = row.get("username")
            if key and key not in seen:
                seen.add(key)
                if row.get("accountType", "normal") == "normal" and not row.get("isHidden"):
                    yield row
        if len(page) < 200 or len(seen) == count:
            return


def standalone_batch(store, provider, adapter, since, llm, limit=500):
    """Constrain the older standalone workers to the same account and model policy."""
    from .extraction import model_allowed
    from copy import copy, deepcopy

    # Pin auto mode only for this read, without changing the user's settings.
    if hasattr(adapter, "config"):
        adapter = copy(adapter)
        adapter.config = deepcopy(adapter.config)
    account = adapter_account(provider, adapter, {})
    with store._connect() as db:
        rules, entries = scope(db, provider, account)
    if rules["strict"]:
        raise ValueError("严格模式禁止批量读取，请在来源管理中核对")
    active = [e for e in entries.values() if permitted(rules, e)]
    if not active and rules["mode"] != "all":
        return [], {"source_mode": adapter.mode, "account_key": account, "selection_empty": True}
    cursor = account + "-" + str(rules["revision"])
    start = max(since(cursor) if callable(since) else since, rules["since"])
    for entry in active:
        if entry["policy"]["history"]:
            start = min(start, entry["policy"]["history"][0])
    messages, meta = adapter.fetch_recent_messages(since_ts=start, limit=limit)
    identity = meta.get("account_key") or meta.get("self_id")
    if identity and identity != account and digest(identity) != account:
        raise Conflict()
    if adapter_account(provider, adapter, {}) != account:
        raise Conflict()
    with store._connect() as db:
        if scope(db, provider, account) != (rules, entries):
            raise Conflict()
    result = []
    for msg in messages:
        key = str(msg.group_id or msg.sender_id or "")
        entry = entries.get(key)
        if not key or not in_window(rules, entry, msg.timestamp):
            continue
        if entry:
            if entry["chat_type"] and entry["chat_type"] != msg.chat_type:
                continue
            model_allowed(entry["policy"], llm)
            if entry["policy"]["mode"] == "list" and not msg.is_self:
                continue
        result.append(msg)
    return result, dict(
        meta,
        account_key=account,
        policies={key: entry["policy"] for key, entry in entries.items() if permitted(rules, entry)},
        cursor=cursor,
        truncated=len(messages) >= limit or bool(meta.get("truncated")),
    )
