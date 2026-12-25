"""Local text previews. Only confirmed fragments are staged, in the task transaction."""

from dataclasses import asdict
from datetime import datetime
import json
import re
from urllib.parse import urlsplit

from . import auto_todo_worker as worker, extraction, ingestion, llm_client, parser
from .task_prompt import EXTRACTION_CONTEXT, EXTRACTION_TOKENS
from .task_service import digest, now
from .task_time import source_clock

LABELS = {"wechat": "微信", "qq": "QQ", "wecom": "企微", "manual": "手动"}
DEFAULT_NAMES = {"wechat": "微信粘贴导入", "qq": "QQ 粘贴导入", "wecom": "企业微信消息", "manual": "手动导入消息"}
_PLACEHOLDER_SENDERS = {"微信内容", "聊天记录", "消息", "系统消息", "QQ消息", "企微消息", "手动消息", "微信消息"}

CHUNK_MAX_CHARS = 3800
CHUNK_MAX_MSGS = 24
CHUNK_MAX_LINES = 36
CHUNK_GAP_SECONDS = 14400
MAX_CHUNKS_PER_CHAT = 20
MAX_PROMPT_TITLES_PER_BUCKET = 25


def paste_input(body):
    platform = body.get("source_platform", "wechat")
    name = body.get("chat_name", "").strip()
    text = body.get("raw_text", body.get("text", "")).strip()
    if platform not in LABELS or not text or len(text) > 500_000 or len(name) > 200:
        raise ValueError("请检查平台、群名和粘贴内容")
    if platform != "wecom" and name == "企业微信消息":
        name = ""
    name = name or DEFAULT_NAMES[platform]
    messages = parser.parse_wechat_chat_text(text)
    if len(messages) == 1 and messages[0].sender == "微信内容" and not extraction.HEADER.match(text):
        # Preserve WeCom clipboard formats without treating clock times or URLs as speaker names.
        if platform == "wecom" or re.search(r"(?m)^\[\d{4}-\d{2}-\d{2} ", text):
            from wecom_todo.wecom_uia_reader import parse_wecom_clipboard_text
            records = parse_wecom_clipboard_text(text, default_chat=name, default_ts=0)
            if records:
                if not body.get("chat_name") or name == DEFAULT_NAMES[platform]:
                    name = records[0]["chat_name"]
                messages = [parser.ChatMessage(r["sender_name"],
                            datetime.fromtimestamp(r["timestamp"]).isoformat() if r["timestamp"] > 86400 else "",
                            r["text"]) for r in records]
    if len(messages) == 1 and messages[0].sender == "微信内容":
        # Split only a fully speaker-labelled transcript; don't eat times or URL schemes.
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        parts = [re.fullmatch(r"([^\s:：/?]{1,16})[：:]\s*(?!/)(.+)", line) for line in lines]
        if (len(parts) > 1 and not extraction.HEADER.match(text)
                and all(p and not re.search(r"\d$|时间|截止|注意|通知|附件|地点|备注|紧急", p[1]) for p in parts)):
            messages = [parser.ChatMessage(p[1], "", p[2].strip()) for p in parts]
        elif platform != "wechat":
            messages[0].sender = LABELS[platform] + "消息"
    return (platform, "paste", name), messages


def policy_for(db, source, self_list):
    row = db.execute("SELECT revision,policy FROM sources WHERE source_id=?", (digest(source),)).fetchone() if db else None
    policy = ingestion.validate_policy(json.loads(row["policy"]) if row else {})
    if policy["collection"] != "on" or (policy["mode"] == "list" and not self_list):
        raise PermissionError("此来源已暂停或仅允许本人清单")
    return policy, row["revision"] if row else 1


def _is_self_sender(sender: str, self_name: str = "") -> bool:
    s = str(sender or "").strip()
    sn = str(self_name or "").strip()
    return s in ("我", "[我]") or (bool(sn) and s == sn)


def _infer_is_group(rows: list[dict], chat_name: str = "", explicit=None) -> bool:
    if isinstance(explicit, bool):
        return explicit
    others = {
        str(r.get("sender") or "").strip()
        for r in rows
        if not r.get("is_self") and str(r.get("sender") or "").strip() not in ("", *_PLACEHOLDER_SENDERS)
    }
    if len(others) > 1:
        return True
    name = str(chat_name or "").strip()
    return name.endswith("@chatroom") or "群" in name


def _parse_ts(stamp: str) -> datetime | None:
    text = str(stamp or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _attach_self_acks(rows: list[dict]) -> list[dict]:
    """Attach immediate `[我]` confirmation replies onto the preceding non-self message."""
    attached: list[dict] = []
    for idx, row in enumerate(rows):
        text = str(row.get("text") or "").strip()
        if (
            row.get("is_self")
            and attached
            and attached[-1]["_idx"] == idx - 1
            and not attached[-1].get("is_self")
            and not worker.noise_line(str(attached[-1].get("text") or "").strip())
            and extraction.ACK.fullmatch(text)
        ):
            attached[-1] = dict(attached[-1], accepted_reply=text)
            continue
        attached.append(dict(row, _idx=idx))
    for item in attached:
        item.pop("_idx", None)
    return attached


def _chunk_rows(rows: list[dict]) -> list[list[dict]]:
    """Split substantive rows into day/cluster-cohesive chunks of ~3500-4000 chars."""
    chunks: list[list[dict]] = []
    current: list[dict] = []
    current_chars = 0
    current_lines = 0
    prev_dt: datetime | None = None
    max_msg_chars = getattr(worker, "MAX_COMPACT_MSG_CHARS", 500)

    for row in rows:
        text = str(row.get("text") or "").strip()
        reply = str(row.get("accepted_reply") or "")
        cost = min(len(text), max_msg_chars) + 80 + (len(reply) + 24 if reply else 0)
        row_lines = 2 if reply else 1
        cur_dt = _parse_ts(row.get("t", ""))
        should_split = False
        if current:
            if (
                len(current) >= CHUNK_MAX_MSGS
                or current_lines + row_lines > CHUNK_MAX_LINES
                or current_chars + cost > CHUNK_MAX_CHARS
            ):
                should_split = True
            elif prev_dt and cur_dt:
                if prev_dt.date() != cur_dt.date() or (cur_dt - prev_dt).total_seconds() >= CHUNK_GAP_SECONDS:
                    should_split = True
        if should_split:
            chunks.append(current)
            current = []
            current_chars = 0
            current_lines = 0
        current.append(row)
        current_chars += cost
        current_lines += row_lines
        if cur_dt is not None:
            prev_dt = cur_dt

    if current:
        chunks.append(current)
    return chunks


def _is_local_model_settings(settings: dict) -> bool:
    backend = str(settings.get("backend") or "").strip().lower()
    if backend == "rules":
        return True
    if backend not in ("ollama", "local_openai"):
        return False
    host = urlsplit(str(settings.get("base_url") or "")).hostname
    return host in ("localhost", "127.0.0.1", "::1")


def _prompt_recent_titles(db, settings: dict, limit: int = MAX_PROMPT_TITLES_PER_BUCKET) -> tuple[list[str], list[str]]:
    """Fetch recent open + done titles for LLM dedup, excluding local-only tasks when sending to cloud LLMs."""
    if db is None:
        return [], []
    local_ok = _is_local_model_settings(settings)
    privacy_clause = "" if local_ok else (
        " AND NOT EXISTS ("
        "SELECT 1 FROM evidence e JOIN source_events se USING(event_id) JOIN sources s USING(source_id) "
        "WHERE e.task_id = t.task_uuid AND json_extract(s.policy, '$.model') = 'local')"
        " AND NOT EXISTS ("
        "SELECT 1 FROM task_sources ts JOIN sources s "
        "ON s.provider = ts.provider AND s.account_key = ts.account_key AND s.talker = ts.conversation "
        "WHERE ts.task_id = t.task_uuid AND json_extract(s.policy, '$.model') = 'local')"
    )
    open_rows = db.execute(
        f"""SELECT t.title, t.starts_at, t.scheduled_date, t.deadline
            FROM tasks t
            WHERE t.status IN ('todo', 'doing') AND t.decision IN ('accepted', 'candidate'){privacy_clause}
            ORDER BY t.id DESC LIMIT ?""",
        (limit,),
    ).fetchall()
    done_rows = db.execute(
        f"""SELECT t.title, t.starts_at, t.scheduled_date, t.deadline
            FROM tasks t
            WHERE t.status = 'done'{privacy_clause}
            ORDER BY t.id DESC LIMIT ?""",
        (limit,),
    ).fetchall()

    def fmt(row) -> str:
        when = (row["starts_at"] or row["scheduled_date"] or row["deadline"] or "")[:16]
        title = " ".join(str(row["title"] or "").split())[:48]
        return f"{when} {title}" if when else title

    return [fmt(r) for r in reversed(open_rows)], [fmt(r) for r in reversed(done_rows)]


def _per_chat_cap() -> int:
    return int(getattr(extraction, "MAX_LLM_TASKS_PER_CONVERSATION", 3))


def _model(
    rows,
    source,
    settings,
    llm_fn,
    *,
    policy=None,
    db=None,
    chat_name="",
    is_group=None,
    extra_seen=None,
):
    label = LABELS[source[0]]
    attached = _attach_self_acks(rows)
    substantive = [
        m for m in attached
        if not worker.noise_line(str(m.get("text") or "").strip())
        and not extraction.ACK.fullmatch(str(m.get("text") or "").strip())
    ]
    if not substantive:
        return []

    display_name = str(chat_name or "").strip() or source[2]
    group_flag = _infer_is_group(rows, display_name, explicit=is_group)
    eff_policy = dict(policy or ingestion.validate_policy({}))
    chunks = _chunk_rows(substantive)

    qualifying: list[tuple[list[dict], str]] = []
    for chunk in chunks:
        conv_chunk = dict(
            name=f"{display_name}（{label}导入）",
            talker=source[2],
            is_group=group_flag,
            policy=eff_policy,
            messages=chunk,
        )
        keep, digest_text = worker.compact_conversation_for_llm(conv_chunk)
        if keep and digest_text:
            qualifying.append((chunk, digest_text))

    if not qualifying:
        return []
    if len(qualifying) > MAX_CHUNKS_PER_CHAT:
        qualifying = qualifying[-MAX_CHUNKS_PER_CHAT:]

    seen_records = list(extraction._dedup_records(db)) if db is not None else []
    if extra_seen:
        seen_records.extend(extra_seen)
    open_titles, done_titles = _prompt_recent_titles(db, settings)
    prompt_open = list(open_titles)
    cap = _per_chat_cap()
    system = worker.SYSTEM_PROMPT.replace("微信、QQ 或企业微信", label)
    merged: list[dict] = []

    for chunk, digest_text in qualifying:
        if len(merged) >= cap:
            break
        prompt = worker.extraction_input(
            digest_text,
            prompt_open[-MAX_PROMPT_TITLES_PER_BUCKET:],
            done_titles[-MAX_PROMPT_TITLES_PER_BUCKET:],
        )
        result = (llm_fn or llm_client.chat_json_completion)(
            settings,
            system,
            prompt,
            temperature=0.05,
            max_tokens=EXTRACTION_TOKENS,
            num_ctx=EXTRACTION_CONTEXT,
            ollama_format=worker.TODO_JSON_SCHEMA,
        )
        normalized = extraction.standalone_items(
            worker._extract_tasks_list(result),
            chunk,
            policy=eff_policy,
            max_items=cap - len(merged),
        )
        for cand in normalized:
            if extraction._is_low_signal_title(cand["title"]):
                continue
            day = extraction._task_day(cand)
            if extraction._is_duplicate_task(cand["title"], day, seen_records):
                continue
            seen_records.append((cand["title"], day))
            prompt_open.append(cand["title"])
            merged.append(cand)
            if len(merged) >= cap:
                break
    return merged


def _is_explicit_list_input(messages, self_list: bool, *, engine: str = "auto") -> bool:
    if self_list:
        return True
    if engine == "llm":
        return False
    return len(messages) == 1 and bool(extraction.explicit_checklist(messages[0].content)[1])


def preview(messages, source, body, *, db=None, worker_cfg=None, llm_fn=None, chat_name="", extra_seen=None):
    self_list = body.get("self_list") is True
    self_name = str(body.get("self_name") or "").strip()
    policy, revision = policy_for(db, source, self_list)
    engine = body.get("engine", "auto")
    if engine not in ("rules", "auto", "llm"):
        raise ValueError("未知提炼方式")
    stamp = now()
    rows = [
        dict(
            event_id=str(i),
            text=m.content,
            sender=m.sender,
            is_self=_is_self_sender(m.sender, self_name),
            t=source_clock(m.timestamp or stamp, policy["timezone"]),
        )
        for i, m in enumerate(messages)
    ]
    cfg = worker_cfg if worker_cfg is not None else worker.read_worker_config()
    if not cfg and not llm_fn:
        cfg = {"backend": "rules"}

    is_explicit_list = _is_explicit_list_input(messages, self_list, engine=engine)
    backend = str(cfg.get("backend", "")).strip().lower()
    ai_disabled = worker.is_local_patrol_disabled(cfg) or backend == "rules"
    display_name = str(chat_name or body.get("chat_name") or "").strip()

    used, reason, tasks = "rules", "", []
    if is_explicit_list or engine == "rules" or (engine == "auto" and ai_disabled):
        raw_tasks = list(extraction.rule_items(rows, self_list=self_list, allow_header=True))
        if is_explicit_list:
            tasks = raw_tasks
        else:
            seen_records = list(extraction._dedup_records(db)) if db is not None else []
            if extra_seen:
                seen_records.extend(extra_seen)
            for cand in raw_tasks:
                if extraction._is_low_signal_title(cand["title"]):
                    continue
                day = extraction._task_day(cand)
                if extraction._is_duplicate_task(cand["title"], day, seen_records):
                    continue
                seen_records.append((cand["title"], day))
                tasks.append(cand)
    elif engine == "llm" and ai_disabled:
        used, reason, tasks = "llm_failed", "llm_not_configured", []
    else:
        try:
            settings = llm_client.resolve_llm_settings(cfg)
            extraction.model_allowed(policy, settings)
            tasks = _model(
                rows,
                source,
                settings,
                llm_fn,
                policy=policy,
                db=db,
                chat_name=display_name,
                is_group=body.get("is_group"),
                extra_seen=extra_seen,
            )
            used, reason = "llm", ""
        except Exception as exc:
            # Never silently fall back to noisy regex behind the user's back when AI fails.
            used, reason, tasks = "llm_failed", llm_client.llm_error_code(exc), []

    items = []
    for task in tasks:
        ref, quote = task["evidence"][0]
        msg = rows[int(ref)]
        fields = {k: task.get(k, "") for k in ("title", "detail", "deadline", "scheduled_date", "starts_at")}
        items.append(dict(
            fields,
            priority=task.get("priority", "normal"),
            decision="candidate",
            message_id=ref,
            quote=quote,
            sender=msg["sender"],
            sent_at=msg["t"],
        ))
        if len(items) > 1000:
            raise ValueError("候选过多，请拆分记录")
    return dict(
        items=items,
        messages_parsed=len(rows),
        engine_used=used,
        fallback_reason=reason,
        input_hash=input_hash(messages),
        source_revision=revision,
        source_id=digest(source),
    )


def input_hash(messages):
    return digest([(m.sender, m.timestamp, m.content) for m in messages])


def preview_chat_extraction(raw_text, *, source_platform="wechat", chat_name="", worker_cfg=None,
                            engine="auto", self_list=False, self_name=""):
    body = dict(raw_text=raw_text, source_platform=source_platform, chat_name=chat_name,
                engine=engine, self_list=self_list, self_name=self_name)
    source, messages = paste_input(body)
    return preview(messages, source, body, worker_cfg=worker_cfg)


def preview_paste(db, body, **kwargs):
    source, messages = paste_input(body)
    return preview(messages, source, body, db=db, **kwargs)


def commit(store, db, body, source, messages, *, chat_title=""):
    self_list = body.get("self_list") is True
    policy, revision = policy_for(db, source, self_list)
    if body.get("source_revision", revision) != revision or body.get("source_id", digest(source)) != digest(source):
        raise ValueError("来源已变化，请重新预览")
    if "input_hash" in body and body["input_hash"] != input_hash(messages):
        raise ValueError("原文已变化，请重新预览")
    items = body["items"]
    if not isinstance(items, list) or len(items) > 1000 or any(not isinstance(item, dict) for item in items):
        raise ValueError("候选列表无效")
    platform, account, name = source
    label = LABELS[platform]
    if account == "self-import":
        title = f"微信导出 · {chat_title}" if chat_title else "微信导出提炼"
    else:
        title = name if name.startswith(label) else f"{label} · {name}"
    if not any(item.get("selected", True) is True for item in items):
        return dict(added_count=0, added_tasks=[])
    is_explicit_list = _is_explicit_list_input(messages, self_list, engine=body.get("engine", "auto"))
    seen_records = [] if is_explicit_list else extraction._dedup_records(db)
    sid = ingestion.register(db, *source, title)
    added = []
    message_keys = {}
    recorded = set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("候选项无效")
        if item.get("selected", True) is not True:
            continue
        raw_ref = item.get("message_id")
        if isinstance(raw_ref, bool):
            raise ValueError("消息引用无效")
        ref = int(raw_ref)
        if not 0 <= ref < len(messages):
            raise ValueError("消息引用无效")
        msg, quote = messages[ref], item["quote"]
        if not quote or quote not in msg.content:
            raise ValueError("原文已变化，请重新预览")
        fields = {k: item[k] for k in ("title", "detail", "deadline", "scheduled_date", "starts_at", "priority")
                  if k in item}
        if not is_explicit_list:
            cand_title = str(fields.get("title") or "").strip()
            day = extraction._task_day(fields)
            if cand_title and extraction._is_duplicate_task(cand_title, day, seen_records):
                continue
        if ref not in message_keys:
            message_keys[ref] = digest([msg.sender, msg.timestamp, msg.content])
        key = message_keys[ref]
        eid = digest([sid, key])
        task, created = store.service.create(
            db=db, **fields, owner="我", decision="accepted", timezone=policy["timezone"],
            source=(*source, "extract", digest([key, quote])), source_platform=platform,
            source_title=title, source_bundle_id=f"{platform}:{account}:{key}")
        if created:
            if key not in recorded:
                # Exported names are labels, never proof of self-authorship or delivery.
                ingestion.stage(db, sid, [dict(msg_id=key, text=msg.content, time=msg.timestamp or now(),
                                               sender=msg.sender, isSelf=False)])
                db.execute("UPDATE source_events SET state='done' WHERE event_id=?", (eid,))
                recorded.add(key)
            extraction.bind(db, task, [[eid, quote]], sid)
            added.append(dict(asdict(task), source_app=platform))
            seen_records.append((task.title, extraction._task_day(asdict(task))))
    ingestion.expire(db, sid, policy)
    return dict(added_count=len(added), added_tasks=added)


def commit_chat_extraction(store, db, payload):
    return commit(store, db, payload, *paste_input(payload))
