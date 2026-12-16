"""Deterministic lists, scoped model calls and recoverable result application."""

from collections import defaultdict, deque
from dataclasses import asdict
from datetime import datetime
from difflib import SequenceMatcher
import unicodedata
import json
import re
import time
from urllib.parse import urlsplit

from . import ingestion
from .llm_client import LLMOutputError, llm_error_code
from .task_service import digest, encode, now
from .task_time import NEGATED, infer_times, source_clock, intent_conflict
from .task_prompt import ACK

HEADER = re.compile(
    r"^\s*((?:(?:\d{1,2}[.月]\d{1,2}[日号]?|今天|明天|今日|明日|本周|下周)\s*)?"
    r"(?:任务|待办|计划|清单|目标|todo)(?:清单|列表)?)(?:\s*[:：]\s*|\s+|$)",
    re.I,
)
BULLET = re.compile(
    r"(?:^|(?<=\s))(?:(?:\d{1,3}|[一二三四五六七八九十]+)[.．、)）](?!\d)|[-*•]|\[ \])\s*", re.M
)
REJECT = re.compile(
    r"^(?:\[?转发|聊天记录|愿望|希望(?!你|您|大家|各位|同学们)|(?:今日|今天|本周)?(?:已完成|复盘|回顾|总结)|想做|帮.+转发)"
)
SIGNAL = re.compile(r"取消|不用了|暂缓|推迟|延后|算了|先停")
SUPPLEMENT = re.compile(r"补充|追加|另需|改为|改到|延期|延到|延至|更正|新增要求|更新模板")
VERSION = "task-6"
MAX_BATCH_ATTEMPTS = 5


REQUEST = re.compile(
    r"请你|请您|请大家|请全体|请各位|请同学们|希望你|麻烦你|要求你|务必|记得|别忘了?|提醒你|"
    r"请(?=于|在|提交|上交|填写|报名|签到|打卡)"
)
ACTION = re.compile(
    r"提交|上交|补交|上传|打印|填写|填报|核对|签到|打卡|报名|参会|开会|交作业|取快递|带上|吃药|发给我|发我|"
    r"喝(?:水(?P<after>[一二两三四五六七八九十半\d]{1,2}[大小]?杯)?|(?P<before>[一二两三四五六七八九十半\d]{1,2}[大小]?杯)水)"
)
NON_REQUEST = re.compile(
    r"[?？“”「」『』\"]|转发|引用|如果|假如|例如|比如|请问|据说|听说|优惠|广告|点击|链接|扫码|"
    r"自愿|可选|欢迎|返现|秒杀|限时|https?://|付款|仅供参考|[我还不谁]记得|记得吗|是否|曾经|"
    r"[@＠](?!全体|所有人)|转告|(?:请|让|叫|提醒)[他她]|已(?:经|交|发|提|完|打卡|报名|签|喝|吃)|"
    r"(?:交|填|发|上传|打印|报名|签到|打卡|喝|吃)(?:了|过|完)|搞定|没必要|暂停|暂缓|改期|推迟",
    re.I,
)


def missed_request(messages, policy, recent=()):
    """Only flag a single clear request for review. Never infer a task from a model error."""
    from .auto_todo_worker import format_message_role_label

    if (len(messages) != 1 or policy.get("collection", "on") != "on"
            or policy.get("mode", "related") != "related" or policy.get("prompt", "").strip()):
        return []
    msg = messages[0]
    text = msg["text"].strip()
    request = REQUEST.search(text)
    if (format_message_role_label(msg)[0] or msg.get("explicit_self") or msg.get("reply_id") or len(text) > 120
            or NEGATED.search(text) or NON_REQUEST.search(text) or REJECT.search(text) or not request):
        return []
    action = ACTION.search(text, request.end())
    if not action:
        return []
    # Keep private names, codes and other quoted text in local evidence only.
    subject = re.search(r"实验报告|报告|报名表|登记表|申请表|作业|问卷|材料|试卷|论文|周报|名单|表格|课件|证件|学生证|准考证", text)
    verb = "发送" if action[0] in ("发我", "发给我") else action[0]
    if verb.startswith("喝"):
        title = "喝" + (action["after"] or action["before"] or "") + "水"
    else:
        title = verb + (subject[0] if subject and subject[0] not in verb else "")
        if verb in ("带上", "发送") and not subject:
            return []
    fields = infer_times(text, msg["t"])
    day = (fields.get("scheduled_date") or fields.get("deadline") or fields.get("starts_at") or "")[:10]
    if any(title in t and (not day or day in t) for t in recent):
        return []
    fields["decision"] = "candidate"
    return [dict(title=title if len(title) >= 4 else title + "提醒", owner="我", priority="normal",
                 detail="请核对原消息中的具体要求。", evidence=[[msg["event_id"], text]], **fields)]


def model_rows(messages):
    """Short, unambiguous aliases are local to this one extraction request."""
    reserved = {m.get("event_id") for m in messages}
    aliases, rows = {}, []
    for i, m in enumerate(messages, 1):
        ref = m.get("event_id")
        if ref and len(str(ref)) > 20:
            alias = f"r{i}"
            while alias in reserved:
                alias = "_" + alias
            aliases[alias] = ref
            m = dict(m, event_id=alias)
        rows.append(m)
    return rows, aliases


def restore_refs(raw, messages):
    if not isinstance(raw, list):
        return raw
    _, aliases = model_rows(messages)
    def original(ref):
        return aliases.get(ref, ref) if isinstance(ref, str) else ref
    result = []
    for item in raw:
        if isinstance(item, dict):
            item = dict(item)
            if "message_id" in item:
                item["message_id"] = original(item["message_id"])
            if isinstance(item.get("message_ids"), list):
                item["message_ids"] = [original(ref) for ref in item["message_ids"]]
        result.append(item)
    return result


def checklist(text):
    header = HEADER.match(text)
    body = text[header.end() :] if header else text
    marks = list(BULLET.finditer(body))
    if not header and (len(marks) < 2 or body[: marks[0].start()].strip()):
        return "", []
    pieces = BULLET.split(body) if marks else body.splitlines()
    return header[1] if header else "", [p.strip() for p in pieces if p.strip()]


def _silent_break(left, right):
    if not isinstance(left, dict) or not isinstance(right, dict):
        try:
            return float(right.timestamp) - float(left.timestamp) >= 900
        except (TypeError, ValueError, AttributeError):
            return False
    try:
        before, after = (datetime.fromisoformat(m.get("t") or m.get("time") or "") for m in (left, right))
        return (after - before).total_seconds() >= 900
    except (TypeError, ValueError):
        return False


def _bounded(messages, batch_size, get_text):
    current, size = [], 0
    for m in messages:
        length = len(get_text(m)) + 120
        if current and (size + length > 3000 or len(current) >= batch_size or _silent_break(current[-1], m)):
            yield current
            current, size = [], 0
        current.append(m)
        size += length
    if current:
        yield current


def chunks(conv):
    # Keep receipts intact, but don't let a retry jump ahead of earlier backfill.
    retries = defaultdict(list)
    for m in conv["messages"]:
        if m.get("batch_id"):
            retries[m["batch_id"]].append(m)
    fresh = []
    for msg in conv["messages"]:
        batch = msg.get("batch_id")
        if not batch:
            fresh.append(msg)
        elif batch in retries:
            yield from _bounded(fresh, conv["policy"]["batch_size"], lambda m: m["text"])
            fresh = []
            yield retries.pop(batch)
    yield from _bounded(fresh, conv["policy"]["batch_size"], lambda m: m["text"])


def standalone_noise(text, exact, signal):
    cleaned = " ".join(str(text or "").split())
    return not cleaned or bool(exact.match(cleaned)) or (len(cleaned) < 2 and not signal.search(cleaned))


def standalone_groups(messages, is_noise, fallback):
    groups = defaultdict(list)
    filtered = 0
    for msg in messages:
        if is_noise(msg.text) and not (msg.is_self and ACK.fullmatch(msg.text.strip())):
            filtered += 1
            continue
        key = (msg.chat_type, msg.group_id or msg.sender_id, msg.group_name or msg.group_id or fallback)
        groups[key].append(msg)
    return groups, filtered


def standalone_batches(grouped, meta):
    """Cover the entire authorized fetch before its cursor advances, oldest first."""
    for key, messages in grouped.items():
        policy = ingestion.validate_policy(meta.get("policies", {}).get(str(key[1]), {}))
        ordered = sorted(messages, key=lambda m: m.timestamp)
        for batch in _bounded(ordered, policy["batch_size"], lambda m: m.text):
            yield key, batch


def model_allowed(policy, settings):
    if policy["model"] == "local" and settings["backend"] != "rules":
        url = urlsplit(settings["base_url"])
        if settings["backend"] not in ("ollama", "local_openai") or url.hostname not in (
            "localhost",
            "127.0.0.1",
            "::1",
        ):
            raise PermissionError("此来源只允许本地模型")


def delivery_reply(message, own):
    from .delivery import SIGNAL

    return bool((own or message.get("explicit_self")) and (
        SIGNAL.search(message["text"].strip()) or (message.get("reply_id") and message.get("files"))
    ))


def classify(conv):
    from .auto_todo_worker import (
        compact_conversation_for_llm, format_message_role_label, is_ad_or_ignored_conversation, noise_line,
    )

    policy = ingestion.validate_policy(conv.get("policy", {}))
    if policy["collection"] != "on" or is_ad_or_ignored_conversation(conv):
        return [], [], "", ["来源未启用或广告"]
    ordinary, lists, reasons = [], [], []
    group = conv.get("is_group") or conv.get("chat_type") == "group" or str(conv.get("talker", "")).endswith("@chatroom")
    for index, m in enumerate(conv["messages"]):
        text = m["text"]
        own = format_message_role_label(m)[0]
        if delivery_reply(m, own):
            reasons.append("本人交付回复")
            continue
        if (own and ordinary and ordinary[-1] is conv["messages"][index - 1]
                and ACK.fullmatch(text.strip()) and policy["mode"] not in ("quiet", "list")
                and not format_message_role_label(ordinary[-1])[0]):
            # A short acceptance is context for a request, never evidence by itself.
            ordinary[-1] = dict(ordinary[-1], accepted_reply=text.strip())
            continue
        if noise_line(text.strip()) or ACK.fullmatch(text.strip()):
            reasons.append("噪音或广告")
            continue
        header, parts = checklist(text)
        if REJECT.search(text) or (
            parts and not own and (header or (group and policy["priority"] != "focus"))
            and not re.search(r"@所有人|请大家|请你|要求|全体|麻烦你|请各位|请同学们|请务必|请于|请在|请按", text)
        ):
            reasons.append("他人清单、转发、回顾或愿望")
        elif parts and own:
            for part in parts:
                if len(part) > 500:
                    reasons.append("隔离超长清单项")
                    continue
                if re.match(r"^(?:已完成|已提交|已办|已取消|希望|愿望|\[[xX]\]|✅)", part):
                    continue
                fields = infer_times(part, m["t"], header=header)
                if not policy["auto_list"]:
                    fields["decision"] = "candidate"
                lists.append(dict(title=part, owner="我", evidence=[[m["event_id"], part]], **fields))
            reasons.append("本人清单")
        elif policy["mode"] == "list":
            reasons.append("仅本人清单")
        elif policy["mode"] == "quiet" and not re.search(r"截止|提交|@|请你", text):
            reasons.append("低打扰")
        else:
            ordinary.append(m)
    subset = dict(conv, messages=model_rows(ordinary)[0], policy=policy)
    keep, prompt = compact_conversation_for_llm(subset)
    words = policy["keywords"].split()
    if not keep and any(word in m["text"] for word in words for m in ordinary):
        from .auto_todo_worker import format_conversation_for_completion_check

        keep, prompt = True, format_conversation_for_completion_check(subset)
    if ordinary:
        reasons.append("命中提炼规则" if keep else "未命中关键词")
    if keep:
        prompt = (
            f"内容模式 {policy['mode']}。用户规则 {policy['prompt']}\n{prompt}\n"
            "每项请返回 message_id 和原文连续片段 quote。日期以对应消息时间为准。"
        )
    return lists, ordinary, prompt if keep else "", reasons


def standalone_input(messages, chat_type, key, name, meta):
    """Apply the same authorized policy to standalone chat adapters."""
    from datetime import datetime

    policy = ingestion.validate_policy(meta.get("policies", {}).get(str(key), {}))
    rows = [
        dict(event_id=str(m.msg_id or digest([m.timestamp, m.sender_id, m.text])),
             t=source_clock(datetime.fromtimestamp(m.timestamp).astimezone().isoformat(), policy["timezone"]),
             text=m.text, sender=m.sender_name, is_self=m.is_self, reply_id=getattr(m, "reply_id", ""))
        for m in messages
    ]
    conv = dict(messages=rows, policy=policy, name=name, talker=str(key), is_group=chat_type != "private")
    lists, ordinary, prompt, _ = classify(conv)
    return lists, ordinary, prompt


def standalone_candidates(chat, system, schema, prompt, listed, ordinary, body, policy, *, recent=()):
    from .auto_todo_worker import _extract_tasks_list
    from .task_prompt import EXTRACTION_CONTEXT, EXTRACTION_TOKENS

    if not body:
        return listed + standalone_items([], ordinary, recent=recent)
    parsed = chat(system, prompt, temperature=0.05, max_tokens=EXTRACTION_TOKENS,
                  num_ctx=EXTRACTION_CONTEXT, ollama_format=schema)
    return listed + standalone_items(_extract_tasks_list(parsed), ordinary, recent=recent, policy=policy)


def standalone_items(raw, messages, *, policy=None, recent=()):
    # Accept the old single-message adapter shape only without conflicting refs.
    if not isinstance(raw, list):
        raise ValueError("任务输出必须是数组")
    if not raw and policy is not None:
        return missed_request(messages, policy, recent)
    items = []
    for item in raw:
        if isinstance(item, dict):
            item = item.copy()
            legacy = "due_text" in item or item.keys() == {"title"}
            if legacy and len(messages) == 1 and not item.keys() & {"message_id", "message_ids", "quote"}:
                item["message_id"] = messages[0]["event_id"]
            if item.get("priority") == "medium":
                item["priority"] = "normal"
            item.setdefault("deadline", item.get("due_text", ""))
        items.append(item)
    return normalize(restore_refs(items, messages), messages)


def _fold(text):
    chars, positions = [], []
    for i, ch in enumerate(text):
        for c in unicodedata.normalize("NFKC", ch):
            if not c.isspace() and c not in "，,。.!！?？；;：:、‘’“”'\"()（）":
                chars.append(c)
                positions.append(i)
    return "".join(chars), positions


def recover_fragment(text, quote):
    """Match only inside an identified message, always return an original slice."""
    if quote in text:
        return quote
    target, _ = _fold(quote)
    body, offsets = _fold(text)
    if not target:
        return ""
    start = body.find(target)
    size = len(target)
    if start >= 0:
        return text[offsets[start]:offsets[start + size - 1] + 1]
    if not 5 <= size <= 256:
        return ""
    # Anchor windows on matching blocks, bounding work for long/repetitive messages.
    matcher = SequenceMatcher(None, "", target, autojunk=False)
    best, fragment = 0.0, ""
    for clause in re.split(r"[。；;！？!?\n]", text[:8192]):
        value, indices = _fold(clause)
        matcher.set_seq1(value)
        anchors = sorted(matcher.get_matching_blocks(), key=lambda b: -b.size)[:8]
        for block in anchors:
            if block.size < 2:
                break
            for shift in (-1, 0, 1):
                left = max(0, block.a - block.b + shift)
                for width in (size, size - 1, size + 1):
                    part = value[left:left + width]
                    if len(part) < size * .75:
                        continue
                    matcher.set_seq1(part)
                    if matcher.quick_ratio() < max(.8, best):
                        continue
                    score = matcher.ratio()
                    if score >= .8 and score > best and not intent_conflict(target, part):
                        best = score
                        fragment = clause[indices[left]:indices[left + len(part) - 1] + 1]
    return fragment


def _candidate(item, by_id):
    if not isinstance(item, dict) or not isinstance(item.get("title"), str) or not item["title"].strip():
        raise ValueError("无效标题")
    title = item["title"].strip()
    if any(not isinstance(item.get(k, ""), str) or len(item.get(k, "")) > 64000
           for k in ("detail", "deadline", "quote")) or len(title) > 500:
        raise ValueError("无效字段")
    ids = item.get("message_ids", [item["message_id"]] if "message_id" in item else [])
    if (not isinstance(ids, list)
            or any(not isinstance(i, str) or not i or i not in by_id for i in ids)
            or ("message_id" in item and item["message_id"] not in ids)):
        raise ValueError("无效的消息引用")
    quote = item.get("quote", "").strip()
    if "quote" in item and not quote:
        raise ValueError("证据为空")
    evidence = [by_id[i] for i in dict.fromkeys(ids)]
    if len(evidence) > 4:
        raise ValueError("关联消息过多")
    if evidence and "message_id" in item:
        primary = by_id[item["message_id"]]
        evidence = [primary] + [m for m in evidence if m is not primary]
    if "message_ids" in item and not ids:
        raise ValueError("无效的消息引用")
    if not evidence:
        # Legacy adapters may omit IDs. Only an unambiguous exact match is usable.
        evidence = [m for m in by_id.values() if (quote or title) in m["text"]]
        if len(evidence) != 1:
            raise ValueError("缺少唯一引用")
    first = evidence[0]
    if quote:
        candidates = evidence[:1] if "message_id" in item else evidence
        matches = [(m, quote) for m in candidates if quote in m["text"]]
        if not matches:
            matches = [(m, q) for m in candidates if (q := recover_fragment(m["text"], quote))]
        if not matches:
            raise ValueError("证据片段与原文不符")
        first, quote = matches[0]
        evidence = [first] + [m for m in evidence if m is not first]
    if len(evidence) > 1:
        from .message_info import same_author

        # A model's extra file reference must not bypass the group sender boundary.
        evidence = [first] + [m for m in evidence[1:] if not (m.get("files") or first.get("files"))
                              or same_author(first, m)
                              or (first.get("reply_id") and first["reply_id"] == m.get("server_id"))]
    for value in (title, item.get("detail", ""), item.get("deadline", "")):
        if re.search(r"[\ud800-\udfff]", value):
            raise ValueError("无效字符")
    # Replacing an established deadline requires a date in the evidence itself.
    proposed = "" if "supplement_id" in item else item.get("deadline", "")
    fields = infer_times(quote or first["text"], first["t"], proposed=proposed)
    if quote and not fields["deadline"] and not fields.get("decision"):
        clauses = re.split(r"[。；;\n]", first["text"])
        context = [clause for clause in clauses if quote in clause]
        if len(context) == 1:
            fields = infer_times(context[0], first["t"], proposed=proposed)
    for extra in evidence[1:]:
        timing = infer_times(extra["text"], extra["t"])
        if timing["deadline"] and not timing.get("decision"):
            if fields["deadline"] and timing["deadline"] != fields["deadline"]:
                fields["decision"] = "candidate"
            elif not fields["deadline"]:
                fields.update(timing)
    priority = item.get("priority", "normal")
    if priority not in ("high", "low", "normal"):
        raise ValueError("无效的优先级")
    return dict(
        title=title, detail=item.get("detail", ""), owner="我",
        priority="low" if title.startswith("[活动通知/可选]") else priority,
        evidence=[[m["event_id"], quote if quote and quote in m["text"] else m["text"]] for m in evidence],
        **fields,
    )


def normalize(raw, messages, reasons=None, *, targets=()):
    if not isinstance(raw, list):
        raise ValueError("任务输出必须是数组")
    by_id = {m["event_id"]: m for m in messages}
    out = []
    for index, item in enumerate(raw, 1):
        try:
            candidate = _candidate(item, by_id)
            if "supplement_id" in item:
                ref = item["supplement_id"]
                if (type(ref) is not int or ref not in targets or not item.get("message_id")
                        or not SUPPLEMENT.search(by_id[item["message_id"]]["text"])):
                    raise ValueError("无效补充引用")
                candidate["supplement_id"] = ref
            out.append(candidate)
        except (ValueError, OverflowError) as exc:
            if reasons is not None:
                reasons.append(f"隔离第 {index} 项：{exc}")
    return out


def status_action(item):
    if item.get("action") not in ("complete", "cancel", "defer"):
        return None
    reason = item.get("reason", "")
    if item.get("action") == "defer" or re.search("暂缓|延期|推迟|改天|先停|之后再", reason):
        return "defer"
    if item.get("action") == "cancel" or re.search("取消|不用|算了|不再需要|无需", reason):
        return "cancel"
    return "complete"


def rule_items(messages, *, self_list=False, allow_header=False):
    """Each candidate retains the exact fragment from its own source clock."""
    from .sync_engine import _RE_ACTION_KEYWORDS, _RE_HIGH_PRIORITY
    from .task_time import DUE, MEETING

    for msg in messages:
        text = msg["text"]
        header, parts = checklist(text)
        listed = self_list or (allow_header and header)
        lines = parts if listed and parts else text.splitlines()
        for line in lines:
            quote = line.strip()
            title = BULLET.sub("", quote, count=1).strip()
            if not title or ACK.fullmatch(title) or REJECT.match(title) or re.search(
                r"^(?:✅|\[[xX]\])|已(?:经)?(?:提交|交了|完成|取消|上传|报名|发给)|不用|无需|不必|取消|暂缓|推迟", title
            ):
                continue
            if not listed and (re.search(r"[?？]|请问|例如|比如|广告|返现|秒杀", title)
                               or not (ACTION.search(title) or REQUEST.search(title)
                                       or _RE_ACTION_KEYWORDS.search(title) or DUE.search(title)
                                       or MEETING.search(title) or re.search(r"请.{0,12}(?:完成|交|填|参加|带)", title))):
                continue
            fields = infer_times(title[:2000], msg["t"], header=header if listed else "")
            fields["decision"] = "candidate"
            yield dict(title=title[:100], detail=title[:2000] if len(title) > 100 else "", owner="我",
                       priority="high" if _RE_HIGH_PRIORITY.search(title) else "normal",
                       evidence=[[msg["event_id"], quote[:2000]]], **fields)


def extract(conv, settings, invoke, check, existing):
    from .auto_todo_worker import (
        COMPLETION_SIGNAL_RE,
        format_conversation_for_completion_check,
        _validate_completion_items,
    )

    conv = dict(
        conv, messages=[dict(m, t=source_clock(m["t"], conv["policy"]["timezone"])) for m in conv["messages"]]
    )
    items, ordinary, prompt, reasons = classify(conv)
    resolutions = []
    if settings.get("backend") == "rules" and not settings.get("legacy_only"):
        # Preserve explicit self-list acceptance in the offline list importer.
        if invoke is not None:
            for item in items:
                item["decision"] = "candidate"
        items.extend(rule_items(ordinary))
        return dict(tasks=items, resolutions=[], reasons=[*reasons, "内置规则"], model_used=False, retry=False)
    if settings.get("legacy_only") and ordinary:
        # The legacy sync entry point only runs the offline extractor, in the same
        # per-message transaction and evidence path as the main worker.
        from .sync_engine import extract_tasks_by_rules
        from .parser import ParsedBundle

        for m in ordinary:
            bundle = ParsedBundle(m["event_id"], conv["name"], "wechat_db", m["t"], "", "", m["text"], "")
            for item in extract_tasks_by_rules([bundle])[1]:
                items.extend(normalize([dict(item, message_id=m["event_id"])], [m]))
        prompt = ""
    retry = False
    if prompt:
        model_allowed(conv["policy"], settings)
        if conv.get("recent_titles"):
            prompt = "同一会话中已有的事项（仅供去重，不作为新任务或证据）\n" + "\n".join(
                conv["recent_titles"][-10:]
            ) + "\n\n" + prompt
        targets = {}
        if any(SUPPLEMENT.search(m["text"]) for m in ordinary):
            targets = {r["id"]: r["title"] for r in conv.get("supplement_targets", existing)[:10]}
            if targets:
                prompt = "可补充事项（只提供编号和标题）\n" + "\n".join(
                    f"supplement_id={key} " + " ".join(title.split())[:48] for key, title in targets.items()
                ) + "\n" + prompt
        raw = restore_refs(invoke(prompt), ordinary)
        # Older injected extractors and the QQ/WeCom due_text format had no
        # reference field. Bind only when there is exactly one input message.
        if len(ordinary) == 1 and isinstance(raw, list):
            raw = [
                dict(item, message_id=ordinary[0]["event_id"])
                if isinstance(item, dict) and (settings.get("legacy_extractor") or "due_text" in item)
                and not item.keys() & {"message_id", "message_ids", "quote"} else item
                for item in raw
            ]
        normalized = normalize(raw, ordinary, reasons, targets=targets)
        # One message can also request unrelated work. Suppress only duplicate titles.
        supplemented = {(t["evidence"][0][0], title) for t in normalized if "supplement_id" in t
                        for title in (t["title"], targets[t["supplement_id"]])}
        items.extend(t for t in normalized
                     if "supplement_id" in t or (t["evidence"][0][0], t["title"]) not in supplemented)
        if raw == [] and not items:
            # The original batch may include a delivery reply that classify()
            # intentionally omitted. Never recover a request in isolation then.
            if len(conv["messages"]) == 1:
                items.extend(missed_request(ordinary, conv["policy"], conv.get("recent_titles", ())))
            reasons.append("明确请求转待确认" if items else "模型未返回待办")
        retry = bool(raw and not items)
    signals = [m for m in ordinary if COMPLETION_SIGNAL_RE.search(m["text"]) or SIGNAL.search(m["text"])]
    if signals and existing and check:
        model_allowed(conv["policy"], settings)
        answers = check(format_conversation_for_completion_check(dict(conv, messages=ordinary)), existing)
        for item in _validate_completion_items(answers, existing):
            requested = item.get("message_id")
            if requested:
                matched = [m for m in signals if m["event_id"] == requested]
                if not matched:
                    reasons.append("隔离无效完成引用")
                    continue
                m = matched[0]
            elif len(signals) == 1:
                m = signals[0]
            else:
                reasons.append("隔离不明确完成引用")
                continue
            item["evidence"] = [m["event_id"], m["text"]]
            item["action"] = status_action({**item, "reason": item["reason"] + " " + m["text"]})
            if not item["action"]:
                continue
            if item["action"] == "complete" and not m["is_self"] and conv.get("is_group"):
                continue
            resolutions.append(item)
    return dict(tasks=items, resolutions=resolutions, reasons=reasons, model_used=bool(prompt), retry=retry and not resolutions)


def bind(db, task, refs, sid):
    for eid, fragment in refs:
        row = db.execute(
            "SELECT body FROM source_events WHERE event_id=? AND source_id=?", (eid, sid)
        ).fetchone()
        if not row or not fragment or fragment not in row[0]:
            raise ValueError("原文已变化")
        db.execute("INSERT OR IGNORE INTO evidence VALUES(?,?,?)", (task.task_uuid, eid, fragment))


def resolve_status(service, db, item, sid=None):
    try:
        task = service.get(item["id"], db)
    except KeyError:
        return
    if (
        task.delivery_status != "none"
        or task.status != "todo"
        or task.decision != "accepted"
        or "status" in task.manual_fields
    ):
        return
    action = status_action(item)
    if not action:
        return
    if sid:
        bind(db, task, [item["evidence"]], sid)
    return service.change(
        task.id,
        action,
        {"reason": item.get("reason", "")},
        actor="model",
        db=db,
        context={"reason": item.get("reason", ""), "event_id": item.get("evidence", [""])[0]},
    )


def _supplement(service, db, sid, fields, refs):
    from .message_info import link_files

    ref = fields["supplement_id"]
    if not any(r["id"] == ref for r in model_tasks(db, sid, supplements=True)):
        return
    task = service.get(ref, db)
    if all(
        db.execute("SELECT 1 FROM evidence WHERE task_id=? AND event_id=?", (task.task_uuid, eid)).fetchone()
        for eid, _ in refs
    ):
        return
    bind(db, task, refs, sid)
    added = link_files(db, task.task_uuid)
    manual = set(task.manual_fields.split(","))
    changes = {}
    if fields["deadline"] and "deadline" not in manual and not fields.get("decision"):
        changes["deadline"] = fields["deadline"]
    detail = fields["detail"].strip() or refs[0][1]
    if "detail" not in manual and detail not in task.detail:
        amended = (task.detail + "\n" + detail).strip()
        if len(amended) <= 64000:
            changes["detail"] = amended
    service.update(db, task, "model", "supplement", changes,
                   {"event_ids": [eid for eid, _ in refs], "files": added})


def apply(store, conv, output, batch_id, limit):
    service, sid = store.service, conv["source_id"]
    added, resolved = [], []
    with service.transaction() as db:
        if not db.execute(
            "SELECT 1 FROM sources WHERE source_id=? AND revision=?", (sid, conv["revision"])
        ).fetchone():
            raise ValueError("规则已变化")
        row = db.execute("SELECT state,output FROM extraction_runs WHERE batch_id=?", (batch_id,)).fetchone()
        if row["state"] in ("done", "dead_letter"):
            return [], [], 0, 0
        # The receipt and its task writes commit together. Never split an evidence fragment.
        saved = json.loads(row["output"])
        if saved != output:
            raise ValueError("结果已被其他巡检更新")
        start = saved.get("applied", 0)
        stop = min(start + limit, len(output["tasks"]))
        for raw in output["tasks"][start:stop]:
            fields = dict(raw)
            refs = fields.pop("evidence")
            if "supplement_id" in fields:
                _supplement(service, db, sid, fields, refs)
                continue
            identity = digest([sorted(refs), fields["title"]])
            key = (conv["provider"], conv["account_key"], conv["talker"], "message", identity)
            if refs:
                sender = db.execute(
                    "SELECT sender,is_self,body FROM source_events WHERE event_id=? AND source_id=?",
                    (refs[0][0], sid),
                ).fetchone()
                if sender:
                    fields["initiator"] = "自己" if sender["is_self"] else sender["sender"]
                    if not sender["is_self"] and re.search(r"提交|交付|上交|发给我|发到群", sender["body"]):
                        fields["requires_delivery"] = True
            task, created = service.create(
                db=db,
                actor="extract",
                source=key,
                source_platform=conv["provider"],
                source_title=conv["name"],
                source_bundle_id=(
                    sid if conv["provider"] == "wechat" else f"{conv['provider']}:{conv['talker']}"
                ),
                timezone=conv["policy"]["timezone"],
                **fields,
            )
            bind(db, task, refs, sid)
            from .message_info import link_files

            link_files(db, task.task_uuid)
            if created:
                added.append(asdict(task))
        output["applied"] = stop
        remaining = len(output["tasks"]) - stop
        if remaining:
            db.execute(
                "UPDATE extraction_runs SET state='ready',output=?,updated_at=? WHERE batch_id=?",
                (encode(output), now(), batch_id),
            )
            db.execute("UPDATE source_events SET state='queued',error='' WHERE batch_id=?", (batch_id,))
            return added, [], stop - start, remaining
        from .delivery import observe

        observe(service, db, sid, [m["event_id"] for m in conv["messages"]])
        for item in output["resolutions"]:
            updated = resolve_status(service, db, item, sid)
            if updated:
                resolved.append(dict(item, status=updated.status))
        db.execute(
            "UPDATE extraction_runs SET state='done',output=?,updated_at=? WHERE batch_id=?",
            (encode(output), now(), batch_id),
        )
        db.execute(
            "UPDATE source_events SET state=?,error='' WHERE batch_id=?",
            (
                "done" if output["tasks"] or output["resolutions"] or output["model_used"] else "filtered",
                batch_id,
            ),
        )
        db.execute("UPDATE sources SET last_processed=? WHERE source_id=?", (now(), sid))
        ingestion.expire(db, sid, conv["policy"])
    return added, resolved, stop - start, 0


def _split_unapplied(db, batch, sid, messages):
    # Called in the revision-checked failure transaction. Keep child boundaries even
    # when this turn consumes the last slot or the next turn is cancelled.
    if not db.execute(
        """DELETE FROM extraction_runs WHERE batch_id=? AND source_id=? AND output IS NULL
           AND state IN ('pending','failed')""", (batch, sid)
    ).rowcount:
        return None
    count = db.execute(
        """UPDATE source_events SET batch_id='',state='queued',error=''
           WHERE source_id=? AND batch_id=? AND state IN ('queued','failed')""", (sid, batch)
    ).rowcount
    if count != len(messages):
        raise ValueError("批次已变化")
    mid = len(messages) // 2
    children = []
    for half in (messages[:mid], messages[mid:]):
        child = digest([m["event_id"] for m in half])
        db.executemany(
            "UPDATE source_events SET batch_id=? WHERE event_id=? AND source_id=? AND batch_id=''",
            [(child, m["event_id"], sid) for m in half],
        )
        children.append([dict(m, batch_id=child) for m in half])
    return children


def process(store, conv, settings, invoke, check, existing, *, budget=None, stats=None):
    allow_split = stats is not None and len(conv["messages"]) > 1
    if stats is None:
        stats = {}
    stats.update(batches=0, processed=0, elapsed=0)
    sid = conv["source_id"]
    ids = [m["event_id"] for m in conv["messages"]]
    batch = conv["messages"][0].get("batch_id") or digest(ids)
    opts = encode(dict(policy=conv["policy"], backend=settings["backend"], prompt_version=VERSION, schema=2))
    with store.service.transaction() as db:
        if not db.execute(
            "SELECT 1 FROM sources WHERE source_id=? AND revision=?", (sid, conv["revision"])
        ).fetchone():
            raise ValueError("规则已变化")
        claimed = db.executemany(
            """UPDATE source_events SET batch_id=? WHERE event_id=? AND state IN ('queued','failed')
               AND (coalesce(batch_id,'')='' OR batch_id=?)""",
            [(batch, i, batch) for i in ids],
        )
        if claimed.rowcount != len(ids):
            raise ValueError("批次已变化")
        db.execute(
            """INSERT INTO extraction_runs(batch_id,source_id,input_hash,model,settings,state,updated_at)
                      VALUES(?,?,?,?,?,'pending',?) ON CONFLICT(batch_id) DO UPDATE SET
                      attempts=attempts+(state!='ready' OR coalesce(json_extract(output,'$.retry'),0))
                      WHERE state NOT IN ('done','dead_letter')""",
            (
                batch,
                sid,
                digest([(m["event_id"], m["text"]) for m in conv["messages"]]),
                settings["model"],
                opts,
                now(),
            ),
        )
        row = db.execute("SELECT * FROM extraction_runs WHERE batch_id=?", (batch,)).fetchone()
        if row["state"] in ("done", "dead_letter"):
            return [], [], False
        # Delivery is deterministic and must still work when a model is unavailable.
        # Recheck at commit to cover requirements extracted in this very batch.
        from .delivery import observe

        observe(store.service, db, sid, ids)
        from .message_info import reconcile_files

        reconcile_files(db, sid, conv["messages"])
    start = time.monotonic()
    try:
        cached = json.loads(row["output"]) if row["output"] else None
        if cached and row["settings"] != opts:
            # Finish an already committed batch across a prompt upgrade. Changes
            # to the policy, backend or schema must still invalidate the cache.
            previous = json.loads(row["settings"])
            previous["prompt_version"] = VERSION
            if not cached.get("applied") or encode(previous) != opts:
                cached = None
        if cached and not cached.get("retry"):
            output = cached
            used = False
        else:
            output = extract(conv, settings, invoke, check, existing)
            used = output["model_used"]
            stats["elapsed"] = int((time.monotonic() - start) * 1000)
            with store.service.transaction() as db:
                # Consent may have changed while waiting for a remote model.
                if not db.execute(
                    "SELECT 1 FROM sources WHERE source_id=? AND revision=?", (sid, conv["revision"])
                ).fetchone():
                    raise ValueError("规则已变化")
                db.execute(
                    """UPDATE extraction_runs SET state='ready',output=?,latency_ms=?,settings=?,model=?
                              WHERE batch_id=? AND state NOT IN ('done','dead_letter')""",
                    (encode(output), int((time.monotonic() - start) * 1000), opts, settings["model"], batch),
                )
                # One bounded retry for a wholly quarantined answer, without failing
                # the batch or blocking the next chunk from this source.
                if output["retry"] and row["attempts"] <= 1:
                    return [], [], used
        added, resolved = [], []
        while budget is None or stats["batches"] < budget:
            created, changed, processed, remaining = apply(
                store, conv, output, batch, conv["policy"]["batch_size"]
            )
            added.extend(created)
            resolved.extend(changed)
            stats["batches"] += 1
            stats["processed"] += processed
            stats["remaining"] = remaining
            if not remaining:
                break
        return added, resolved, used
    except Exception as exc:
        with store.service.transaction() as db:
            if not db.execute(
                "SELECT 1 FROM sources WHERE source_id=? AND revision=?", (sid, conv["revision"])
            ).fetchone():
                raise
            # A concurrent runner may have committed part of this batch or
            # already replaced it with children while our request was pending.
            current = db.execute("SELECT state,output FROM extraction_runs WHERE batch_id=?", (batch,)).fetchone()
            if not current or current["output"] != row["output"] or current["state"] in ("done", "held", "dead_letter"):
                raise
            if allow_split and isinstance(exc, LLMOutputError):
                children = _split_unapplied(db, batch, sid, conv["messages"])
                if children:
                    stats["children"] = children
                    return [], [], False
            state = "dead_letter" if row["attempts"] >= MAX_BATCH_ATTEMPTS else "failed"
            db.execute(
                "UPDATE source_events SET state=?,error=? WHERE batch_id=? AND state IN ('queued','failed')",
                (state, llm_error_code(exc), batch),
            )
            db.execute(
                "UPDATE extraction_runs SET state=?,updated_at=? WHERE batch_id=? AND state NOT IN ('done','held','dead_letter')",
                (state, now(), batch),
            )
        raise


def model_tasks(db, sid, *, supplements=False):
    """Require single-chat provenance. A manual status change alone does not edit the content."""
    rows = db.execute(
        """SELECT DISTINCT t.id,t.manual_fields,t.status,t.title,t.detail,t.starts_at,t.scheduled_date,t.deadline,
                           t.owner,t.priority,t.source_bundle_id,t.source_title
           FROM sources s JOIN task_sources a ON a.provider=s.provider AND a.account_key=s.account_key
                AND a.conversation=s.talker AND a.kind='message'
           JOIN tasks t ON t.task_uuid=a.task_id
           WHERE s.source_id=? AND t.decision='accepted' AND t.status IN ('todo','doing','done')
             AND t.source_platform IN (s.provider,'manual')
             AND NOT EXISTS (SELECT 1 FROM task_events h WHERE h.task_id=t.task_uuid AND h.operation='link')
             AND NOT EXISTS (SELECT 1 FROM task_sources b WHERE b.task_id=t.task_uuid
                 AND (b.provider!=s.provider OR b.account_key!=s.account_key OR b.conversation!=s.talker
                      OR b.kind!='message'))
             AND NOT EXISTS (SELECT 1 FROM evidence e JOIN source_events m USING(event_id)
                             WHERE e.task_id=t.task_uuid AND m.source_id!=s.source_id)
           ORDER BY t.id DESC""", (sid,)
    )
    shared = {"title", "detail", "owner", "priority", "deadline", "starts_at", "scheduled_date"}
    if supplements:
        return [{"id": r["id"], "title": r["title"]} for r in rows
                if r["status"] in ("todo", "doing") and "title" not in r["manual_fields"].split(",")]
    return [r for r in rows if shared.isdisjoint(r["manual_fields"].split(","))]


def run_queue(
    store,
    pulled,
    settings,
    invoke,
    check,
    budget=100,
    provider="wechat",
    *,
    max_seconds=None,
    on_progress=None,
    cancel_check=None,
):
    from .providers import source_allowed

    # Account-scoped adapters must be authorized before even staging raw text.
    # Old direct imports had no account identifier or stored provider settings.
    imports = set()
    for conv in pulled.get("new_conversations", []):
        if conv.get("source_id"):
            continue
        account = conv.get("account_key") or pulled.get("account_key") or "default"
        if "account_key" in pulled and account != pulled["account_key"]:
            continue
        with store.service.transaction() as db:
            sid = digest([provider, account, conv["talker"]])
            if not source_allowed(db, sid):
                if not (settings.get("direct_import") and account == "default"
                        and "account_key" not in conv and "account_key" not in pulled
                        and not db.execute("SELECT 1 FROM provider_rules WHERE provider=?", (provider,)).fetchone()):
                    continue
                imports.add(sid)
            ingestion.register(db, provider, account, conv["talker"], conv.get("name", conv["talker"]))
            ingestion.stage(db, sid, conv["messages"])
    added, resolved, errors, sent, processed = [], [], [], 0, 0
    completed_sources, filtered, elapsed, item_count = set(), 0, 0, 0
    convs = ingestion.queued(store, provider, pulled.get("account_key"))
    total_queued = sum(len(c["messages"]) for c in convs)
    handled_msgs = 0
    started = time.monotonic()
    budget_stopped = False

    def source_batches(conv):
        # Initialize lazily. Each suspended iterator owns its incremental context.
        with store._connect() as db:
            if not source_allowed(db, conv["source_id"]):
                local_import = (invoke is None and check is None and settings["backend"] == "rules"
                                and "account_key" not in pulled)
                if not (conv["source_id"] in imports or local_import) or db.execute(
                    "SELECT 1 FROM provider_rules WHERE provider=?", (provider,)
                ).fetchone():
                    return
            scoped = model_tasks(db, conv["source_id"])
            if any(SUPPLEMENT.search(m["text"]) for m in conv["messages"]):
                conv["supplement_targets"] = model_tasks(db, conv["source_id"], supplements=True)
            conv["recent_titles"] = [
                ("已完成 " if row["status"] == "done" else "未完成 ")
                + (row["starts_at"] or row["scheduled_date"] or row["deadline"])[:16]
                + " " + " ".join(row["title"].split())[:48] for row in reversed(scoped[:10])
            ]
            existing = [
                {key: r[key] for key in ("id", "title", "detail", "deadline")}
                for r in scoped if r["status"] == "todo"
            ]
            if not existing and conv["source_id"] in imports:
                legacy_ids = {t.get("id") for t in pulled.get("existing_tasks", [])}
                existing = [dict(r) for r in db.execute(
                    """SELECT id,title,detail,deadline FROM tasks t WHERE status='todo' AND decision='accepted'
                       AND source_title=? AND source_bundle_id='' AND manual_fields='' AND source_platform=?
                       AND NOT EXISTS (SELECT 1 FROM task_sources WHERE task_id=t.task_uuid)
                       AND NOT EXISTS (SELECT 1 FROM evidence WHERE task_id=t.task_uuid)""",
                    (conv["name"], provider),
                ) if r["id"] in legacy_ids]
        blocks = deque(chunks(conv))
        while blocks:
            msgs = blocks.popleft()
            if settings.get("legacy_only") and msgs[0].get("batch_id"):
                return
            yield conv, msgs, existing, blocks

    # ingestion.queued is stable, focus first. Failed streams are not requeued.
    active = deque(source_batches(conv) for conv in convs)
    while active and processed < budget:
        stream = active.popleft()
        item = next(stream, None)
        if item is None:
            continue
        conv, msgs, existing, blocks = item
        if callable(cancel_check) and cancel_check():
            budget_stopped = True
            break
        if processed > 0 and max_seconds is not None and (time.monotonic() - started) >= max_seconds:
            budget_stopped = True
            break
        if callable(on_progress):
            rem = max(0, total_queued - handled_msgs)
            on_progress(f"AI 提炼中 · 第 {processed + 1} 批（待处理约 {rem} 条）")
        stats = {}
        try:
            created, changed, used = process(
                store,
                dict(conv, messages=msgs),
                settings,
                invoke,
                check,
                existing,
                budget=1,
                stats=stats,
            )
            if stats.get("children"):
                blocks.extendleft(reversed(stats["children"]))
                active.append(stream)
                continue
            if stats.get("remaining"):
                blocks.appendleft(msgs)
            added.extend(created)
            resolved.extend(changed)
            sent += int(used)
            completed_sources.add(conv["source_id"])
            if not used and not created and not changed:
                filtered += len(msgs)
            existing.extend(t for t in created if t["decision"] == "accepted")
            if "supplement_targets" in conv:
                conv["supplement_targets"][:0] = [
                    {"id": t["id"], "title": t["title"]} for t in created if t["decision"] == "accepted"
                ]
            conv["recent_titles"].extend("未完成 " + " ".join(t["title"].split())[:48]
                                         for t in created if t["decision"] == "accepted")
            active.append(stream)
        except Exception as exc:
            errors.append({"source_id": conv["source_id"], "error": llm_error_code(exc)})
            # A failed model must not hide delivery replies across a silence boundary.
            from .delivery import observe

            replies = [m["event_id"] for m in conv["messages"]
                       if m.get("explicit_self") and delivery_reply(m, True)]
            if replies:
                with store.service.transaction() as db:
                    if db.execute("SELECT 1 FROM sources WHERE source_id=? AND revision=?",
                                  (conv["source_id"], conv["revision"])).fetchone():
                        observe(store.service, db, conv["source_id"], replies)
        finally:
            elapsed += stats.get("elapsed", 0)
            processed += max(stats.get("batches", 0), 1)
            item_count += stats.get("processed", 0)
            if not stats.get("children") and not stats.get("remaining"):
                handled_msgs += len(msgs)
    with store._connect() as db:
        remaining_items = db.execute(
            """SELECT coalesce(sum(json_array_length(r.output,'$.tasks') -
              coalesce(json_extract(r.output,'$.applied'),0)),0) FROM extraction_runs r
              JOIN sources s ON r.source_id=s.source_id WHERE s.provider=? AND r.state NOT IN ('done','dead_letter') AND r.output IS NOT NULL""",
            (provider,),
        ).fetchone()[0]
        pending = sum(s["pending"] for s in ingestion.sources(db) if s["provider"] == provider)
        dead_letters = db.execute(
            """SELECT count(*) FROM extraction_runs r JOIN sources s USING(source_id)
               WHERE s.provider=? AND r.state='dead_letter' AND (? IS NULL OR s.account_key=?)""",
            (provider, pulled.get("account_key"), pulled.get("account_key")),
        ).fetchone()[0]
    completed = [r for r in resolved if r["status"] == "done"]
    return dict(
        added_count=len(added),
        added_tasks=added,
        completed_count=len(completed),
        completed_tasks=completed,
        status_changes=resolved,
        pending=pending,
        dead_letter_count=dead_letters,
        llm_errors=errors,
        candidates_sent_to_llm=sent,
        processed_batches=processed,
        remaining_items=remaining_items,
        filtered_count=filtered,
        candidate_count=item_count,
        latency_ms=elapsed,
        successful_sources=len(completed_sources - {e["source_id"] for e in errors}),
        budget_stopped=budget_stopped or (processed >= budget and handled_msgs < total_queued),
    )


def import_list(store, text, provider, name, event_id=None, stamp=None):
    """Offline, explicit self-authorship. Replays use a source-scoped receipt."""
    if not checklist(text)[1] or REJECT.search(text):
        raise ValueError("未找到可执行的本人清单，请使用“今日任务”标题或编号列表")
    external = event_id or digest(text)
    with store.service.transaction() as db:
        sid = ingestion.register(db, provider, "self-import", name, name)
        src = dict(db.execute("SELECT * FROM sources WHERE source_id=?", (sid,)).fetchone())
        src["policy"] = ingestion.validate_policy(json.loads(src["policy"]))
        if src["policy"]["collection"] != "on":
            raise ValueError("已暂停此来源")
        ingestion.stage(
            db, sid, [dict(is_self=True, time=stamp or now(), text=text, sender="我", msg_id=external)]
        )
        eid = digest([sid, str(external)])
        row = db.execute("SELECT * FROM source_events WHERE event_id=?", (eid,)).fetchone()
        if row["digest"] != digest(text.strip()):
            raise ValueError("该事件 ID 已用于另一份输入")
        if row["state"] == "done":
            return []
    src["messages"] = [dict(event_id=eid, t=row["sent_at"], is_self=True, text=row["body"], sender="我")]
    return process(store, src, dict(backend="rules", model="offline"), None, None, [])[0]


def normalize_entity(text: str) -> str:
    return re.sub(r"[\s·()（）\[\]【】<>《》「」“”\"'_\-]+", "", str(text or "").strip().lower())


def normalize_inbox_priority(raw: str, title: str = "") -> str:
    if title.startswith("[活动通知/可选]"):
        return "low"
    val = str(raw or "normal").strip().lower()
    if val in ("high", "urgent", "p0", "p1"):
        return "high"
    if val in ("low", "p3"):
        return "low"
    return "normal"
