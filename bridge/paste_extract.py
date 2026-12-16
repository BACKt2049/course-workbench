"""Local text previews. Only confirmed fragments are staged, in the task transaction."""

from dataclasses import asdict
from datetime import datetime
import json
import re

from . import auto_todo_worker as worker, extraction, ingestion, llm_client, parser
from .task_prompt import EXTRACTION_CONTEXT, EXTRACTION_TOKENS
from .task_service import digest, now
from .task_time import source_clock

LABELS = {"wechat": "微信", "qq": "QQ", "wecom": "企微", "manual": "手动"}
DEFAULT_NAMES = {"wechat": "微信粘贴导入", "qq": "QQ 粘贴导入", "wecom": "企业微信消息", "manual": "手动导入消息"}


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


def _model(rows, source, settings, llm_fn):
    label = LABELS[source[0]]
    lines = "\n".join(f"[message_id={m['event_id']}] [{m['t']}] {m['sender']}: {m['text']}" for m in rows)
    if len(lines) > 12000:
        raise ValueError("单次模型输入过长")
    prompt = (f"当前时间：{now()}\n会话名称：{source[2]}（{label}导入）\n"
              f"用户导入的{label}聊天记录：\n{lines}\n请引用对应的 message_id 和连续原文 quote。")
    result = (llm_fn or llm_client.chat_json_completion)(
        settings, worker.SYSTEM_PROMPT.replace("微信、QQ 或企业微信", label), prompt, temperature=0.05, max_tokens=EXTRACTION_TOKENS,
        num_ctx=EXTRACTION_CONTEXT, ollama_format=worker.TODO_JSON_SCHEMA)
    return extraction.standalone_items(worker._extract_tasks_list(result), rows)


def preview(messages, source, body, *, db=None, worker_cfg=None, llm_fn=None):
    self_list = body.get("self_list") is True
    policy, revision = policy_for(db, source, self_list)
    engine = body.get("engine", "auto")
    if engine not in ("rules", "auto", "llm"):
        raise ValueError("未知提炼方式")
    stamp = now()
    rows = [dict(event_id=str(i), text=m.content, sender=m.sender,
                 t=source_clock(m.timestamp or stamp, policy["timezone"])) for i, m in enumerate(messages)]
    cfg = worker_cfg if worker_cfg is not None else worker.read_worker_config()
    if not cfg and not llm_fn:
        cfg = {"backend": "rules"}
    used, reason, tasks = "rules", "", None
    if (engine != "rules" and not self_list and not worker.is_local_patrol_disabled(cfg)
            and str(cfg.get("backend", "")).strip().lower() != "rules"
            and not any(extraction.HEADER.match(m.content) for m in messages)):
        try:
            settings = llm_client.resolve_llm_settings(cfg)
            extraction.model_allowed(policy, settings)
            tasks = _model(rows, source, settings, llm_fn)
            used = "llm"
        except Exception as exc:
            used, reason = "rules_fallback", llm_client.llm_error_code(exc)
    if tasks is None:
        tasks = extraction.rule_items(rows, self_list=self_list, allow_header=True)
    items = []
    for task in tasks:
        ref, quote = task["evidence"][0]
        msg = rows[int(ref)]
        fields = {k: task.get(k, "") for k in ("title", "detail", "deadline", "scheduled_date", "starts_at")}
        items.append(dict(fields, priority=task.get("priority", "normal"), decision="candidate",
                          message_id=ref, quote=quote, sender=msg["sender"], sent_at=msg["t"]))
        if len(items) > 1000:
            raise ValueError("候选过多，请拆分记录")
    return dict(items=items, messages_parsed=len(rows), engine_used=used, fallback_reason=reason,
                input_hash=input_hash(messages),
                source_revision=revision, source_id=digest(source))


def input_hash(messages):
    return digest([(m.sender, m.timestamp, m.content) for m in messages])


def preview_chat_extraction(raw_text, *, source_platform="wechat", chat_name="", worker_cfg=None,
                            engine="auto", self_list=False):
    body = dict(raw_text=raw_text, source_platform=source_platform, chat_name=chat_name,
                engine=engine, self_list=self_list)
    source, messages = paste_input(body)
    return preview(messages, source, body, worker_cfg=worker_cfg)


def preview_paste(db, body, **kwargs):
    source, messages = paste_input(body)
    return preview(messages, source, body, db=db, **kwargs)


def commit(store, db, body, source, messages):
    policy, revision = policy_for(db, source, body.get("self_list") is True)
    if body.get("source_revision", revision) != revision or body.get("source_id", digest(source)) != digest(source):
        raise ValueError("来源已变化，请重新预览")
    if "input_hash" in body and body["input_hash"] != input_hash(messages):
        raise ValueError("原文已变化，请重新预览")
    items = body["items"]
    if not isinstance(items, list) or len(items) > 1000 or any(not isinstance(item, dict) for item in items):
        raise ValueError("候选列表无效")
    platform, account, name = source
    label = LABELS[platform]
    title = "微信导出提炼" if account == "self-import" else name if name.startswith(label) else f"{label} · {name}"
    if not any(item.get("selected", True) is True for item in items):
        return dict(added_count=0, added_tasks=[])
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
        if ref not in message_keys:
            message_keys[ref] = digest([msg.sender, msg.timestamp, msg.content])
        key = message_keys[ref]
        eid = digest([sid, key])
        fields = {k: item[k] for k in ("title", "detail", "deadline", "scheduled_date", "starts_at", "priority")
                  if k in item}
        task, created = store.service.create(
            db=db, **fields, owner="我", decision="accepted", timezone=policy["timezone"],
            source=(*source, "extract", digest([key, quote])), source_platform=platform,
            source_title=title, source_bundle_id=f"{platform}:{account}:{key}")
        if created:
            if key not in recorded:
                ingestion.stage(db, sid, [dict(msg_id=key, text=msg.content, time=msg.timestamp or now(),
                                               sender=msg.sender, isSelf=False)])
                db.execute("UPDATE source_events SET state='done' WHERE event_id=?", (eid,))
                recorded.add(key)
            extraction.bind(db, task, [[eid, quote]], sid)
            added.append(dict(asdict(task), source_app=platform))
    ingestion.expire(db, sid, policy)
    return dict(added_count=len(added), added_tasks=added)


def commit_chat_extraction(store, db, payload):
    return commit(store, db, payload, *paste_input(payload))
