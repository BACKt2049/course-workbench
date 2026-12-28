"""Deterministic lists, scoped model calls and recoverable result application."""

from collections import defaultdict, deque
from dataclasses import asdict
from datetime import datetime
from difflib import SequenceMatcher
from itertools import groupby
import unicodedata
import json
import re
import time
from urllib.parse import urlsplit

from . import ingestion, message_receipts
from .llm_client import LLMOutputError, llm_error_code, llm_http_status
from .task_service import digest, encode, now
from .task_time import DATE_TOKEN, infer_times, source_clock, intent_conflict, resolve
from .task_prompt import ACK
from .wechat_db_client import _parse_iso_to_unix

HEADER = re.compile(
    r"^\s*((?:(?:\d{1,2}[.月]\d{1,2}[日号]?|今天|明天|今日|明日|本周|下周)\s*)?"
    r"(?:任务|待办|计划|清单|目标|todo)(?:清单|列表)?)(?:\s*[:：]\s*|\s+|$)",
    re.I,
)
BULLET = re.compile(
    r"(?:^|(?<=\s))(?:(?:\d{1,3}|[一二三四五六七八九十]+)[.．、)）](?!\d)|(?:[-*•]\s*)?\[\s?\]|[-*•])\s*", re.M
)
CHECKBOX = re.compile(r"(?:^|(?<=\s))(?:[-*•]\s*)?\[\s?\]\s*", re.M)
_PLAN_DATE = re.compile(r"\d{1,2}(?:[./]\d{1,2}|月\d{1,2}[日号]?)")
_PLAN_LINE = re.compile(r"(\d{1,3})[.．、)）]\s*(\S.*)")
_PLAN_CLOCK = re.compile(r"(?<!\d)(?:[01]?\d|2[0-3])[:：][0-5]\d(?!\d)")
_PLAN_ACTION = re.compile(
    rf"^(?:今天|明天|今日|明日|今晚|明晚)?(?:上午|下午|晚上)?(?:{_PLAN_CLOCK.pattern}前?)?\s*"
    r"(?:完成(?!率|度)|提交|上交|准备|整理|复习|预习|背诵|撰写|修改|打印|核对|安排|联系|参加|报名|"
    r"学习|阅读|查阅|推进|启动|运行|调试|挂上|练习|编写|上传|填写|"
    r"[交写做看跑](?=\w*(?:作业|实验|论文|报告|代码|课件|测试))).+"
)
REJECT = re.compile(
    r"^(?:\[?转发|聊天记录|愿望|希望(?!你|您|大家|各位|同学们)|(?:今日|今天|本周)?(?:已完成|复盘|回顾|总结)|想做|帮.+转发)"
)
SIGNAL = re.compile(r"取消|不用了|暂缓|推迟|延后|算了|先停")
SUPPLEMENT = re.compile(r"补充|追加|另需|改为|改到|延期|延到|延至|更正|新增要求|更新模板")
VERSION = "task-9"
MAX_BATCH_ATTEMPTS = 5
_BLOCKED_HTTP = (401, 402, 403, 429)
_BLOCKED_CODES = {f"HTTP {status}" for status in _BLOCKED_HTTP}
MAX_LLM_TASKS_PER_CONVERSATION = 3
MAX_LLM_TASKS_PER_BATCH = MAX_LLM_TASKS_PER_CONVERSATION
MAX_RECENT_TITLES_PER_BUCKET = 25
SILENCE_GAP_SECONDS = 14400
MAX_BATCH_CHARS = 4000

_BARE_STOPWORD_TITLE = re.compile(
    r"^(?:好|好的|好滴|好嘞|收到|明白|了解|知道了|谢谢|感谢|辛苦|辛苦了|加油|哈哈+|嗯+|哦+|行|行吧|可以|没问题|"
    r"确认|确认一下|讨论|讨论一下|看看|看一下|了解一下|问一下|说一下|聊一下|联系|联系一下|同步|对齐|回复|回复一下|"
    r"通知|消息|提醒|注意|事项|待办|任务|安排|准备|整理|补充|更新|检查|跟进|处理|关注|查看|转发|群公告)$",
    re.I,
)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_RECENT_PREFIX = re.compile(r"^(?:已完成|未完成)\s+(?:(\d{4}-\d{2}-\d{2})(?:\s+\d{2}:\d{2})?\s+)?(.+)$")

_RULE_BULLET_LINE = re.compile(
    r"^\s*(?:(?:\d{1,2}|[一二三四五六七八九十]+)[.．、)）](?!\d)|(?:[-*•]\s*)?\[\s?\]|[-*•])\s+\S"
)
_RULE_OBLIGATION = re.compile(
    r"@所有人|@全体(?:成员)?|群公告|重要通知|课程通知|紧急通知|(?<![维修停水停电停网])通知[:：]|"
    r"请(?:大家|各位|同学们|全体|务必|尽快|按时|及时|于|在|按)|务必|必须|截止|ddl|最迟|最后期限|紧急[:：]|"
    r"(?:今天|今晚|明天|明晚|后天|本周|下周|周[一二三四五六日天]|星期[一二三四五六日天]|"
    r"\d{1,2}[月/.-]\d{1,2}[日号]?|\d{1,2}[:：]\d{2}|[一二三四五六七八九十两\d]+点)\s*之?前",
    re.I,
)
_RULE_STRONG_ACTION = re.compile(
    r"提交|上交|补交|上传|填报|填写|填表|报名|参加|参会|打印|核对|签到|打卡|复习|预习|"
    r"考试|测验|期中|期末|补考|答辩|调课|补课|停课|开会|例会|组会|汇报|评审|面试|领(?:取)?|"
    r"缴费|报销|审批|签字|带好|携带|下载(?:课件|资料|附件|表格|模板)|远程(?:协助|帮|安装)|"
    r"交(?:作业|报告|材料|表|卷|论文|到)"
)
_RULE_OBJECT = re.compile(
    r"作业|大作业|实验|报告|论文|周报|日报|月报|PPT|PDF|课件|资料|附件|模板|表单|表格|问卷|收集表|接龙|"
    r"报名表|登记表|申请表|名单|数据|材料|文档|代码|练习|试卷|试题|课程|选课|学分|奖学金|竞赛|比赛|"
    r"项目|评审|方案|合同|发票|报销|会议|例会|组会|讲座|分享会|宣讲会|答辩|考试|测验|调课|补课|"
    r"签到|考勤|打卡|面试|值班|软件|证件|学生证|准考证|实验室|礼堂|教室|办公室|雨课堂|学习通|教务",
    re.I,
)
_RULE_TIME_ANCHOR = re.compile(
    r"\d{1,2}[月/]\d{1,2}[日号]?|\d{1,2}[:：]\d{2}|"
    r"(?:今天|今晚|明天|明晚|后天|本周|下周|周[一二三四五六日天]|星期[一二三四五六日天])\s*"
    r"(?:上午|中午|下午|晚上|[一二三四五六七八九十两\d]+点|\d{1,2}[:：]\d{2}|之?前)|"
    r"(?:周|星期)[一二三四五六日天]\s*之?前|截止|ddl|最迟|到期",
    re.I,
)
_RULE_EVENT_NOTICE = re.compile(r"讲座|分享会|宣讲会|报告会|沙龙|招聘会|志愿招募")
_RULE_HARD_REJECT = re.compile(
    r"^(?:✅|\[[xX]\])|"
    r"维修通知|停水通知|停电通知|停网通知|断网通知|施工通知|物业通知|失物招领|寻物启事|捡到|遗失|"
    r"优惠券|返现|秒杀|限时特惠|立即购买|扫码领|转发抽|拼多多|砍一刀|免费领|广告|"
    r"^\s*作业\s*[:：]|"
    r"(?:请|让|叫|提醒)[他她]|转告|"
    r"^(?:例如|比如|假如|如果|据说|听说|仅供参考)|仅供参考",
    re.I,
)
_RULE_CANCELLED = re.compile(
    r"已(?:经)?取消|取消了|(?:^|[\s，,。；;！!])(?:不用了|算了|先停|免交)|"
    r"(?:活动|会议|开会|考试|上课|课程|作业|报告|打卡|签到)[^，,。；;！!\n]{0,8}(?:已?取消|暂停|暂缓|不用交|不用提交|无需提交|不必提交)"
)
_RULE_CLAUSE_SKIP = re.compile(
    r"(?:^|[\s，,。；;！!])(?:我|本人)?已(?:经)?(?:提交|交了|交完|完成|上传|报名|打卡|签到|核对|发给|发送|处理|搞定|办好|做好|解决|填完|打印)|"
    r"(?:我|本人|已经?|刚|刚才|刚刚|他|她|昨天|帮.{1,4}|已经把.{0,12})(?:已|已经)?(?:交了|提交了|完成了|上传了|报名了|打卡了|签到过|发给了|发给.{1,6}了|发过去了|搞定了|做好了)|"
    r"(?:提交|交|上传|报名|打卡|签到|填|写|做)(?:了|完|好了|过了)$|"
    r"(?:不用|无需|无须|不必|不再|取消|暂缓|(?:推迟|延后)(?!到|至)|算了|先停|免交)|"
    r"不要(?!迟交|迟到|遗漏|漏交|忘记|忘带)|"
    r"^(?:如果|假如|例如|比如|据说|听说)",
    re.I,
)
_RULE_QUESTION = re.compile(
    r"[?？]|请问|是不是|要不要|需不需要|能不能|可以吗|行吗|对吗|了吗|吗\s*[。！!~～]?$|呢\s*[。！!~～]?$"
)


def _clean_title(title: str) -> str:
    return re.sub(r"[\s《》【】\[\]()（）:：,，。！？!?·\-_]+", "", str(title or "").strip())


def _is_low_signal_title(title: str) -> bool:
    raw = str(title or "").strip()
    clean = _clean_title(raw)
    if len(clean) < 2:
        return True
    if ACK.fullmatch(raw) or _BARE_STOPWORD_TITLE.fullmatch(clean):
        return True
    if not _CJK_RE.search(clean) and len(clean) < 4:
        return True
    return False


def _task_day(item: dict) -> str:
    for key in ("deadline", "starts_at", "scheduled_date"):
        val = str(item.get(key) or "").strip()
        if len(val) >= 10 and val[4:5] == "-" and val[7:8] == "-":
            return val[:10]
    return ""


def _parse_recent_entry(entry: str) -> tuple[str, str]:
    text = str(entry or "").strip()
    m = _RECENT_PREFIX.match(text)
    if m:
        return m.group(2).strip(), (m.group(1) or "")
    return text, ""


def _is_duplicate_task(title: str, day: str, seen_records: list[tuple[str, str]], threshold: float = 0.68) -> bool:
    return _duplicate_title(title, day, seen_records, threshold) is not None


def _duplicate_title(title, day, seen_records, threshold=0.68):
    from .auto_todo_worker import _ordinal_tokens, is_fuzzy_duplicate

    new_ordinals = _ordinal_tokens(title)
    for old_title, old_day in seen_records:
        if day and old_day and day != old_day:
            continue
        # A generic unnumbered task ("提交实验报告") must not swallow a specifically numbered
        # round/week/lab task ("提交第3周实验报告" / "提交实验四报告").
        if new_ordinals and not _ordinal_tokens(old_title):
            continue
        if is_fuzzy_duplicate(title, [old_title], threshold=threshold):
            return old_title
    return None


def _dedup_records(db, provider=None, account_key=None, limit=300) -> list[tuple[str, str]]:
    """Return recent (title, day) records for local-only fuzzy dedup (never sent to any LLM)."""
    rows = db.execute(
        """SELECT t.title, t.deadline, t.starts_at, t.scheduled_date
           FROM tasks t
           WHERE NOT EXISTS (
               SELECT 1 FROM task_sources ts
               WHERE ts.task_id = t.task_uuid
                 AND ts.provider = ?
                 AND ? IS NOT NULL AND ? != ''
                 AND ts.account_key != ?
                 AND ts.account_key NOT IN ('default', 'self-import', 'paste', 'legacy')
           )
           ORDER BY t.id DESC LIMIT ?""",
        (provider or "", account_key, account_key, account_key or "", limit),
    ).fetchall()
    out = []
    for r in rows:
        day = ""
        for key in ("deadline", "starts_at", "scheduled_date"):
            val = str(r[key] or "").strip()
            if len(val) >= 10 and val[4:5] == "-" and val[7:8] == "-":
                day = val[:10]
                break
        out.append((r["title"], day))
    return out


def _format_recent_row(row) -> str:
    prefix = "已完成 " if row["status"] == "done" else "未完成 "
    when = (row["starts_at"] or row["scheduled_date"] or row["deadline"])[:16]
    title = " ".join(row["title"].split())[:48]
    return f"{prefix}{when} {title}" if when else f"{prefix}{title}"


def missed_request(messages, policy, recent=()):
    """Disabled: never override an explicit empty LLM result with a regex guess."""
    return []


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
    has_checkbox = bool(CHECKBOX.search(body))
    if not header and not has_checkbox and (len(marks) < 2 or body[: marks[0].start()].strip()):
        return "", []
    if has_checkbox and not header and (not marks or body[: marks[0].start()].strip()):
        return "", []
    pieces = BULLET.split(body) if marks else body.splitlines()
    return header[1] if header else "", [p.strip() for p in pieces if p.strip()]


def explicit_checklist(text):
    """Return (header, parts) only when the text carries an explicit checklist header or checkbox marker."""
    header, parts = checklist(text)
    if parts and (header or CHECKBOX.search(text)):
        return header, parts
    return "", []


def _dated_plan(message, policy):
    """Accept only coherent, sequential actions for the source day or the following day."""
    lines = [line.strip() for line in message["text"].splitlines() if line.strip()]
    if len(lines) < 3:
        return "", []
    header = unicodedata.normalize("NFKC", lines[0]).removesuffix(":")
    if not _PLAN_DATE.fullmatch(header):
        return "", []
    try:
        stamp = source_clock(message.get("t"), policy["timezone"])
        sent = datetime.fromisoformat(stamp).date()
        planned = datetime.fromisoformat(resolve(header, stamp)).date()
    except (TypeError, ValueError, OverflowError):
        return "", []
    if (planned - sent).days not in (0, 1):
        return "", []
    parts = []
    for number, line in enumerate(lines[1:], 1):
        match = _PLAN_LINE.fullmatch(line)
        if not match or int(match[1]) != number:
            return "", []
        part = match[2]
        if (_RULE_CLAUSE_SKIP.search(part) or _RULE_CANCELLED.search(part)
                or re.search(r"^(?:已|\[[xX]\])|✅|已完成|已提交|完成了|提交了|(?:完毕|了)[。！!]?$", part)):
            continue
        if (not _PLAN_ACTION.match(part) or _RULE_QUESTION.search(part)
                or _RULE_HARD_REJECT.search(part) or _is_low_signal_title(part)):
            return "", []
        parts.append(part)
    return header, parts


def is_local_self_checklist(conv, msg):
    """Use the same decision as extraction before isolating a fresh message from model failures."""
    if not msg.get("is_self"):
        return False
    text = msg["text"]
    dated = text.lstrip()[:1].isdecimal() and "\n" in text
    if not dated and not HEADER.match(text) and not CHECKBOX.search(text):
        return False
    return bool(classify(dict(conv, messages=[msg]))[0])


def _message_datetime(msg):
    raw = msg.get("t") or msg.get("time") or ""
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def _silent_break(left, right):
    if not isinstance(left, dict) or not isinstance(right, dict):
        try:
            t1, t2 = float(left.timestamp), float(right.timestamp)
        except (TypeError, ValueError, AttributeError):
            return False
        if t2 - t1 >= SILENCE_GAP_SECONDS:
            return True
        try:
            return datetime.fromtimestamp(t1).date() != datetime.fromtimestamp(t2).date()
        except (OSError, OverflowError, ValueError):
            return False
    before = _message_datetime(left)
    after = _message_datetime(right)
    if before is None or after is None:
        return False
    return (after - before).total_seconds() >= SILENCE_GAP_SECONDS or before.date() != after.date()


def _bounded(messages, batch_size, get_text):
    current, size = [], 0
    for m in messages:
        length = len(get_text(m)) + 120
        if current and (size + length > MAX_BATCH_CHARS or len(current) >= batch_size or _silent_break(current[-1], m)):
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


def classify(conv, *, included=None):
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
        date_list = False
        if (not parts and conv.get("provider") == "wechat" and policy["priority"] == "focus"
                and policy["mode"] != "quiet" and "\n" in text):
            header, parts = _dated_plan(m, policy)
            date_list = bool(header)
            if header and (not parts or m.get("forwardTree") or m.get("truncated") or m.get("reply_id")
                           or m.get("appType") in (19, 57) or (own and m.get("explicit_self") is not True)):
                reasons.append("非明确本人、转发引用、截断或无待办的日期清单")
                continue
        explicit_self_list = bool(header or CHECKBOX.search(text) or conv.get("account_key") == "self-import")
        if REJECT.search(text) or (
            parts and not own and (header or (group and policy["priority"] != "focus"))
            and not re.search(r"@所有人|请大家|请你|要求|全体|麻烦你|请各位|请同学们|请务必|请于|请在|请按", text)
        ):
            reasons.append("他人清单、转发、回顾或愿望")
        elif parts and own and explicit_self_list:
            stamp = source_clock(m["t"], policy["timezone"]) if date_list else m["t"]
            for part in parts:
                if len(part) > 500:
                    reasons.append("隔离超长清单项")
                    continue
                if re.match(r"^(?:已完成|已提交|已办|已取消|希望|愿望|\[[xX]\]|✅)", part):
                    continue
                if date_list and _PLAN_CLOCK.search(part) and not DATE_TOKEN.search(part):
                    # A clock without its own date belongs to the plan, even when written the night before.
                    fields = infer_times(f"{header} {part}", stamp)
                    fields["scheduled_date"] = resolve(header, stamp)[:10]
                else:
                    fields = infer_times(part, stamp, header=header)
                if date_list:
                    fields["date_list"] = True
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
    visible = {}
    keep, prompt = compact_conversation_for_llm(subset, included=visible)
    words = policy["keywords"].split()
    if not keep and any(word in m["text"] for word in words for m in ordinary):
        from .auto_todo_worker import format_conversation_for_completion_check

        keep, prompt = True, format_conversation_for_completion_check(subset)
        visible = {m["event_id"]: m["text"] for m in subset["messages"] if m.get("event_id")}
    if included is not None:
        for row, original in zip(subset["messages"], ordinary):
            if row.get("event_id") in visible:
                included[original["event_id"]] = visible[row["event_id"]]
    if ordinary:
        reasons.append("命中提炼规则" if keep else "未命中关键词")
    if keep:
        rule_line = f"内容模式 {policy['mode']}。" + (f"用户规则 {policy['prompt']}\n" if policy["prompt"] else "\n")
        prompt = f"{rule_line}{prompt}\n相对日期以对应消息时间为准。"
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
        return listed + standalone_items([], ordinary, recent=recent, max_items=MAX_LLM_TASKS_PER_BATCH)
    parsed = chat(system, prompt, temperature=0.05, max_tokens=EXTRACTION_TOKENS,
                  num_ctx=EXTRACTION_CONTEXT, ollama_format=schema)
    return listed + standalone_items(
        _extract_tasks_list(parsed),
        ordinary,
        recent=recent,
        policy=policy,
        max_items=MAX_LLM_TASKS_PER_BATCH,
    )


def standalone_items(raw, messages, *, policy=None, recent=(), max_items=None):
    # Accept the old single-message adapter shape only without conflicting refs.
    if not isinstance(raw, list):
        raise ValueError("任务输出必须是数组")
    if not raw:
        return []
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
    normalized = normalize(restore_refs(items, messages), messages)
    seen = [_parse_recent_entry(r) for r in (recent or ())]
    limit = max_items if max_items is not None else (MAX_LLM_TASKS_PER_BATCH if policy is not None else None)
    filtered = []
    for cand in normalized:
        title = cand["title"]
        if _is_low_signal_title(title):
            continue
        day = _task_day(cand)
        if _is_duplicate_task(title, day, seen):
            continue
        seen.append((title, day))
        filtered.append(cand)
        if limit is not None and len(filtered) >= limit:
            break
    return filtered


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


_ANCHOR_CJK_STOP = frozenset(
    "的了是在有和我就人都一个上也很到说要去你会着看自己这他她它吧呢呀啊吗哦嗯请把给对从为与及或但而并"
)


def _anchor_tokens(text: str) -> set[str]:
    """Extract CJK bigrams and alphanumeric words for deterministic message anchoring."""
    raw = str(text or "").lower()
    tokens = set(re.findall(r"[a-z0-9]{2,}", raw))
    for run in re.findall(r"[\u4e00-\u9fff]+", raw):
        if len(run) == 1:
            tokens.add(run)
        else:
            tokens.update(run[i : i + 2] for i in range(len(run) - 1))
    return tokens


def _anchor_cjk_chars(text: str) -> set[str]:
    return {ch for ch in _CJK_RE.findall(str(text or "")) if ch not in _ANCHOR_CJK_STOP}


def _anchor_evidence(item, messages, *, require_supplement=False):
    """Deterministically pick the best batch message for a 4-field LLM task."""
    from .auto_todo_worker import format_message_role_label, noise_line
    from .task_prompt import STRONG_SIGNAL_RE

    pool = [m for m in messages if str(m.get("text") or "").strip()]
    if require_supplement:
        pool = [m for m in pool if SUPPLEMENT.search(m["text"])]
    if not pool:
        raise ValueError("缺少有效补充消息" if require_supplement else "缺少可关联消息")

    title = str(item.get("title") or "").strip()
    detail = str(item.get("detail") or "").strip()
    deadline = str(item.get("deadline") or "").strip()
    title_clean = _clean_title(title)
    title_tokens = _anchor_tokens(title)
    extra_tokens = _anchor_tokens(f"{detail} {deadline}") - title_tokens
    cand_cjk = _anchor_cjk_chars(f"{title} {detail}")
    min_cjk_overlap = 1 if len(_anchor_cjk_chars(title)) <= 2 else 2

    best_msg = None
    best_score = None
    for idx, msg in enumerate(pool):
        text = str(msg.get("text") or "").strip()
        sender = str(msg.get("sender") or "").strip()
        msg_tokens = _anchor_tokens(text)
        sender_tokens = _anchor_tokens(sender) if sender else set()
        lexical_hit = False
        score = 0.0
        if title and title in text:
            score += 40.0
            lexical_hit = True
        elif len(title_clean) >= 4 and title_clean in _clean_title(text):
            score += 30.0
            lexical_hit = True
        if title_tokens:
            overlap = len(title_tokens & msg_tokens)
            if overlap:
                score += overlap * 4.0 + (overlap / len(title_tokens)) * 15.0
                lexical_hit = True
            s_overlap = len(title_tokens & sender_tokens)
            if s_overlap:
                score += s_overlap * 2.0
                lexical_hit = True
        if extra_tokens:
            e_overlap = len(extra_tokens & (msg_tokens | sender_tokens))
            if e_overlap:
                score += min(e_overlap, 8) * 1.5
                lexical_hit = True
        if not lexical_hit and cand_cjk:
            msg_cjk = _anchor_cjk_chars(f"{text} {sender}")
            cjk_overlap = len(cand_cjk & msg_cjk)
            if cjk_overlap >= min_cjk_overlap:
                score += cjk_overlap * 1.5
                lexical_hit = True
        if not lexical_hit:
            continue
        if STRONG_SIGNAL_RE.search(text):
            score += 3.0
        if not noise_line(text) and not ACK.fullmatch(text):
            score += 2.0
        if not format_message_role_label(msg)[0]:
            score += 0.5
        key = (score, -idx)
        if best_score is None or key > best_score:
            best_score = key
            best_msg = msg
    if best_msg is None:
        raise ValueError("无法匹配对应原消息")
    return best_msg


def _candidate(item, by_id):
    if not isinstance(item, dict) or not isinstance(item.get("title"), str) or not item["title"].strip():
        raise ValueError("无效标题")
    title = item["title"].strip()
    if any(not isinstance(item.get(k, ""), str) or len(item.get(k, "")) > 64000
           for k in ("detail", "deadline", "quote")) or len(title) > 500:
        raise ValueError("无效字段")
    if "message_id" in item and not isinstance(item["message_id"], str):
        raise ValueError("无效的消息引用")
    has_msg_id = "message_id" in item and bool(item["message_id"])
    has_msg_ids = "message_ids" in item
    if has_msg_ids:
        ids = item["message_ids"]
        if (not isinstance(ids, list) or not ids
                or any(not isinstance(i, str) or not i or i not in by_id for i in ids)):
            raise ValueError("无效的消息引用")
        if has_msg_id and item["message_id"] not in ids:
            raise ValueError("无效的消息引用")
    elif has_msg_id:
        if item["message_id"] not in by_id:
            raise ValueError("无效的消息引用")
        ids = [item["message_id"]]
    else:
        ids = []
    quote = item.get("quote", "").strip()
    evidence = [by_id[i] for i in dict.fromkeys(ids)]
    if len(evidence) > 4:
        raise ValueError("关联消息过多")
    if evidence and has_msg_id:
        primary = by_id[item["message_id"]]
        evidence = [primary] + [m for m in evidence if m is not primary]
    if not evidence:
        if quote:
            matches = [(m, quote) for m in by_id.values() if quote in m["text"]]
            if not matches:
                matches = [(m, q) for m in by_id.values() if (q := recover_fragment(m["text"], quote))]
            if not matches:
                raise ValueError("证据片段与原文不符")
            if "supplement_id" in item:
                supp_matches = [pair for pair in matches if SUPPLEMENT.search(pair[0]["text"])]
                if supp_matches:
                    matches = supp_matches
            evidence = [matches[0][0]]
            quote = matches[0][1]
        else:
            evidence = [_anchor_evidence(item, list(by_id.values()), require_supplement="supplement_id" in item)]
    first = evidence[0]
    if quote:
        candidates = evidence[:1] if has_msg_id else evidence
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
        evidence=[[m["event_id"], quote if quote and quote in m["text"] else m["text"][:2000]] for m in evidence],
        **fields,
    )


def normalize(raw, messages, reasons=None, *, targets=(), skipped=None):
    if not isinstance(raw, list):
        raise ValueError("任务输出必须是数组")
    by_id = {m["event_id"]: m for m in messages}
    out = []
    for index, item in enumerate(raw, 1):
        try:
            candidate = _candidate(item, by_id)
            if "supplement_id" in item:
                ref = item["supplement_id"]
                primary_id = candidate["evidence"][0][0]
                if (type(ref) is not int or ref not in targets or primary_id not in by_id
                        or not SUPPLEMENT.search(by_id[primary_id]["text"])):
                    raise ValueError("无效补充引用")
                candidate["supplement_id"] = ref
            out.append(candidate)
        except (ValueError, OverflowError) as exc:
            if reasons is not None:
                reasons.append(f"隔离第 {index} 项：{exc}")
            if skipped is not None:
                # Do not persist untrusted titles, invalid quotes or cross-batch identifiers.
                ref = item.get("message_id") if isinstance(item, dict) else None
                if len(by_id) == 1:
                    ref = next(iter(by_id))
                skipped.append(dict(code="invalid", event_id=ref if isinstance(ref, str) and ref in by_id else None,
                                    title=f"模型返回的第 {index} 项"))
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


def _rule_actionable(text: str) -> bool:
    stripped = str(text or "").strip()
    if (not stripped or re.fullmatch(r"(?:【[^】]{1,20}】|\[[^\]]{1,20}\])\s*[:：]?", stripped)
            or _RULE_QUESTION.search(stripped) or _RULE_HARD_REJECT.search(stripped)
            or _RULE_CANCELLED.search(stripped)):
        return False
    clauses = [c.strip() for c in re.split(r"[，,。；;！!\n]+", stripped) if c.strip()]
    positive = [c for c in clauses if not _RULE_CLAUSE_SKIP.search(c)]
    if not positive:
        return False
    body = "，".join(positive)
    has_action = bool(_RULE_STRONG_ACTION.search(body))
    has_object = bool(_RULE_OBJECT.search(body))
    has_time = bool(_RULE_TIME_ANCHOR.search(body))
    has_obligation = bool(_RULE_OBLIGATION.search(body))
    has_event = bool(_RULE_EVENT_NOTICE.search(body))
    return (
        (has_action and (has_object or has_time))
        or (has_obligation and has_object)
        or (has_event and has_time)
    )


def _rule_priority(text: str, high_re) -> str:
    if high_re.search(text):
        return "high"
    if _RULE_EVENT_NOTICE.search(text) and not re.search(r"务必|必须|截止|ddl|考试|答辩|提交|上交", text, re.I):
        return "low"
    return "normal"


def _rule_title_from_unit(unit: str) -> str:
    lines = [BULLET.sub("", ln.strip(), count=1).strip() for ln in unit.splitlines() if ln.strip()]
    for ln in lines:
        if _RULE_STRONG_ACTION.search(ln) or _RULE_OBLIGATION.search(ln) or _RULE_EVENT_NOTICE.search(ln):
            cleaned = re.sub(r"^(?:【[^】]{1,16}】|\[[^\]]{1,16}\])\s*", "", ln).strip()
            return (cleaned or ln)[:100]
    return (lines[0] if lines else unit.strip())[:100]


def rule_items(messages, *, self_list=False, allow_header=False):
    """High-precision offline extractor; each candidate retains an exact substring from its source clock."""
    from .auto_todo_worker import noise_line
    from .sync_engine import _RE_HIGH_PRIORITY

    seen: list[tuple[str, str]] = []
    for msg in messages:
        text = str(msg.get("text") or "")
        whole = text.strip()
        if not whole:
            continue
        header, parts = checklist(text)
        listed = self_list or (allow_header and bool(header or CHECKBOX.search(text)))
        if listed:
            lines = parts if parts else [ln.strip() for ln in text.splitlines() if ln.strip()]
            for line in lines:
                quote = line.strip()
                title = BULLET.sub("", quote, count=1).strip()
                if not title or ACK.fullmatch(title) or REJECT.match(title) or re.match(
                    r"^(?:✅|\[[xX]\]|已(?:经)?(?:提交|交了|完成|办|取消|上传|报名|发给)|(?:不用|无需|不必|取消|暂缓|推迟)(?!到|至))",
                    title,
                ):
                    continue
                fields = infer_times(title[:2000], msg["t"], header=header)
                fields["decision"] = "candidate"
                yield dict(
                    title=title[:100],
                    detail=title[:2000] if len(title) > 100 else "",
                    owner="我",
                    priority="high" if _RE_HIGH_PRIORITY.search(title) else "normal",
                    evidence=[[msg["event_id"], quote[:2000]]],
                    **fields,
                )
            continue

        if noise_line(whole) or ACK.fullmatch(whole) or REJECT.search(whole) or _RULE_HARD_REJECT.search(whole):
            continue

        non_empty = [ln.strip() for ln in text.splitlines() if ln.strip()]
        bullet_lines = [ln for ln in non_empty if _RULE_BULLET_LINE.match(ln)]
        if len(bullet_lines) >= 2:
            intro = "" if _RULE_BULLET_LINE.match(non_empty[0]) else non_empty[0]
            if intro and (_RULE_HARD_REJECT.search(intro) or _RULE_CANCELLED.search(intro) or REJECT.search(intro)):
                continue
            for line in bullet_lines:
                quote = line.strip()
                title = BULLET.sub("", quote, count=1).strip()
                if not title or ACK.fullmatch(title) or REJECT.match(title) or _is_low_signal_title(title):
                    continue
                if not _rule_actionable(title):
                    continue
                fields = infer_times(title[:2000], msg["t"], header=intro)
                day = _task_day(fields)
                if _is_duplicate_task(title[:100], day, seen):
                    continue
                seen.append((title[:100], day))
                fields["decision"] = "candidate"
                yield dict(
                    title=title[:100],
                    detail=title[:2000] if len(title) > 100 else "",
                    owner="我",
                    priority=_rule_priority(title, _RE_HIGH_PRIORITY),
                    evidence=[[msg["event_id"], quote[:2000]]],
                    **fields,
                )
            continue

        if len(non_empty) >= 2:
            actionable_lines = [
                ln for ln in non_empty
                if not (noise_line(ln) or ACK.fullmatch(ln) or REJECT.search(ln)) and _rule_actionable(ln)
            ]
            if len(actionable_lines) >= 2:
                for line in actionable_lines:
                    title = _rule_title_from_unit(line)
                    if _is_low_signal_title(title):
                        continue
                    fields = infer_times(line[:2000], msg["t"])
                    day = _task_day(fields)
                    if _is_duplicate_task(title, day, seen):
                        continue
                    seen.append((title, day))
                    fields["decision"] = "candidate"
                    yield dict(
                        title=title,
                        detail=line[:2000] if len(line) > len(title) else "",
                        owner="我",
                        priority=_rule_priority(line, _RE_HIGH_PRIORITY),
                        evidence=[[msg["event_id"], line[:2000]]],
                        **fields,
                    )
                continue

        if not _rule_actionable(whole):
            continue
        title = _rule_title_from_unit(whole)
        if _is_low_signal_title(title):
            continue
        fields = infer_times(whole[:2000], msg["t"])
        day = _task_day(fields)
        if _is_duplicate_task(title, day, seen):
            continue
        seen.append((title, day))
        fields["decision"] = "candidate"
        yield dict(
            title=title,
            detail=whole[:2000] if len(whole) > len(title) else "",
            owner="我",
            priority=_rule_priority(whole, _RE_HIGH_PRIORITY),
            evidence=[[msg["event_id"], whole[:2000]]],
            **fields,
        )


def _skipped(task, code):
    eid, fragment = task["evidence"][0]
    item = dict(event_id=eid, code=code, title=task["title"])
    if code in ("similar", "capped") and len(task["evidence"]) == 1:
        item["fragment"] = fragment
    return item


def _fill_gaps(conv, messages, normalized, invoke, skipped, reasons):
    """One optional follow-up for missing numbered units, never for free-form guesses."""
    from .action_units import missing_units
    from .auto_todo_worker import format_conversation_for_completion_check

    gaps = missing_units(messages, normalized)
    if not gaps:
        return None
    answered = {task["evidence"][0][0] for task in normalized if "supplement_id" not in task}
    subset = [(m, text) for m, text in gaps if m["event_id"] in answered][:MAX_LLM_TASKS_PER_BATCH]
    result = None
    if subset and invoke:
        # Isolate each numbered action with a request-local id. Neither a guessed
        # quote nor a second answer about a successful item can create a task.
        rows = [dict(m, text=text, event_id=f"u{i}") for i, (m, text) in enumerate(subset, 1)]
        policy = conv["policy"]
        prompt = (f"内容模式 {policy['mode']}。用户规则 {policy['prompt']}\n"
                  "仅核对以下未覆盖的编号项。逐项判断是否需要我行动，标题逐字摘录对应动作，"
                  "不可改写动作或补充已有任务，不能确定就省略。\n"
                  + format_conversation_for_completion_check(dict(conv, messages=rows)))
        try:
            raw = invoke(prompt)
            if raw is not None:
                result = "ok"
        except Exception as exc:
            # Keep the successful initial answer even when the optional follow-up fails.
            reasons.append("编号项补查失败，已保留原结果")
            result = llm_error_code(exc)
            raw = []
        if isinstance(raw, list):
            targets = {row["event_id"]: pair for row, pair in zip(rows, subset)}
            for task in normalize(raw[:len(rows)], rows):
                (ref, _), *extra = task["evidence"]
                msg, unit = targets[ref]
                if extra or task["title"] != unit or (msg, unit) not in gaps:
                    continue
                # The line may rely on a shared heading or deadline. Always ask
                # for confirmation and infer dates from the original unit only.
                item = _candidate(dict(title=unit, quote=unit, message_id=msg["event_id"]),
                                  {msg["event_id"]: msg})
                item["decision"] = "candidate"
                normalized.append(item)
                gaps.remove((msg, unit))
                reasons.append("编号项已补齐，待确认")
    for msg, unit in gaps:
        skipped.append(dict(event_id=msg["event_id"], title=unit, fragment=unit, code="gap"))
    if gaps:
        reasons.append(f"有 {len(gaps)} 个编号项需核对")
    return result


def extract(conv, settings, invoke, check, existing, *, repair=None):
    from .auto_todo_worker import (
        COMPLETION_SIGNAL_RE,
        format_conversation_for_completion_check,
        _validate_completion_items,
    )

    conv = dict(
        conv, messages=[dict(m, t=source_clock(m["t"], conv["policy"]["timezone"])) for m in conv["messages"]]
    )
    included, skipped = {}, []
    items, ordinary, prompt, reasons = classify(conv, included=included)
    repair_result = None
    self_checklist_count = len(items)
    seen_records = [_parse_recent_entry(entry) for entry in conv.get("recent_titles", ())]
    resolutions = []
    if settings.get("backend") == "rules" and not settings.get("legacy_only"):
        # Auto-patrol never guesses tasks from ordinary chat with regex;
        # offline mode only accepts deterministic explicit self-checklists.
        if invoke is not None:
            for item in items:
                item["decision"] = "candidate"
        if ordinary:
            reasons.append("自动巡检需配置 AI 模型（内置规则仅处理本人清单）")
        return dict(
            tasks=items,
            resolutions=[],
            reasons=[*reasons, "内置规则"],
            model_used=False,
            retry=False,
            self_checklist_count=self_checklist_count,
        )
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
    model_used = False
    if prompt:
        batch_cap = max(0, int(conv.get("cycle_new_budget", MAX_LLM_TASKS_PER_CONVERSATION)))
        targets = {}
        if any(SUPPLEMENT.search(m["text"]) for m in ordinary):
            targets = {r["id"]: r["title"] for r in conv.get("supplement_targets", existing)[:10]}
        if batch_cap == 0 and not targets:
            reasons.append("已达单会话提炼上限，跳过后续普通提炼")
        else:
            model_allowed(conv["policy"], settings)
            model_used = True
            recent = conv.get("recent_titles") or []
            if recent:
                open_recent = [t for t in recent if not str(t).startswith("已完成")][-MAX_RECENT_TITLES_PER_BUCKET:]
                done_recent = [t for t in recent if str(t).startswith("已完成")][-MAX_RECENT_TITLES_PER_BUCKET:]
                blocks = []
                if open_recent:
                    blocks.append(
                        "同一会话中已有未完成事项（仅供去重，严禁重复输出，不作为新任务或证据）\n"
                        + "\n".join(open_recent)
                    )
                if done_recent:
                    blocks.append(
                        "同一会话中已完成事项（用户已打勾，严禁重开或再次提醒，不作为证据）\n"
                        + "\n".join(done_recent)
                    )
                if blocks:
                    prompt = "\n\n".join(blocks) + "\n\n" + prompt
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
            visible = [dict(m, text=included[m["event_id"]]) for m in ordinary if m["event_id"] in included]
            normalized = normalize(raw, visible, reasons, targets=targets, skipped=skipped)
            if conv.get("provider") == "wechat" and not settings.get("legacy_extractor"):
                # Never treat a list cut at the formatter boundary as complete.
                intact = [m for m in ordinary if m["text"].strip() == included.get(m["event_id"])]
                repair_result = _fill_gaps(conv, intact, normalized, repair, skipped, reasons)
            # One message can also request unrelated work. Suppress only duplicate titles.
            supplemented = {(t["evidence"][0][0], title) for t in normalized if "supplement_id" in t
                            for title in (t["title"], targets[t["supplement_id"]])}
            llm_new_count = 0
            capped_logged = False
            for t in normalized:
                if "supplement_id" in t:
                    items.append(t)
                    continue
                if (t["evidence"][0][0], t["title"]) in supplemented:
                    skipped.append(_skipped(t, "merged"))
                    continue
                if _is_low_signal_title(t["title"]):
                    skipped.append(_skipped(t, "weak"))
                    reasons.append("过滤低信号碎片")
                    continue
                day = _task_day(t)
                match = _duplicate_title(t["title"], day, seen_records)
                if match is not None:
                    skipped.append(_skipped(t, "same" if match == t["title"] else "similar"))
                    reasons.append("模糊去重跳过")
                    continue
                if llm_new_count >= batch_cap and not conv.get("protect_recent"):
                    skipped.append(_skipped(t, "capped"))
                    if not capped_logged:
                        reasons.append(f"单会话提炼超出上限，保留前 {MAX_LLM_TASKS_PER_CONVERSATION} 项")
                        capped_logged = True
                    continue
                seen_records.append((t["title"], day))
                items.append(t)
                llm_new_count += 1
            if raw == [] and not items:
                reasons.append("模型未返回待办")
            retry = bool(raw and not normalized)
    signals = [m for m in ordinary if COMPLETION_SIGNAL_RE.search(m["text"]) or SIGNAL.search(m["text"])]
    blocked = repair_result in _BLOCKED_CODES
    if signals and existing and check and not blocked:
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
            if item["action"] == "complete":
                from .auto_todo_worker import task_target_conflict

                if not m["is_self"] and conv.get("is_group"):
                    continue
                target = next((t.get("title", "") for t in existing if t["id"] == item["id"]), "")
                if re.search(r"[?？]|还没|并未|尚未|没有|未完成|未提交|不确定|是否|如果|失败", m["text"]):
                    skipped.append(dict(code="uncertain", title="完成判断", event_id=m["event_id"]))
                    continue
                if task_target_conflict(target, m["text"]):
                    skipped.append(dict(code="conflict", title="完成判断", event_id=m["event_id"]))
                    continue
            resolutions.append(item)
    return dict(
        tasks=items,
        skipped=skipped,
        sent_ids=list(included) if model_used else [],
        repair_result=repair_result,
        resolutions=resolutions,
        reasons=reasons,
        model_used=model_used,
        retry=retry and not resolutions,
        self_checklist_count=self_checklist_count,
    )


def bind(db, task, refs, sid):
    for eid, fragment in refs:
        row = db.execute(
            "SELECT body FROM source_events WHERE event_id=? AND source_id=?", (eid, sid)
        ).fetchone()
        if not row or not fragment or fragment not in row[0]:
            raise ValueError("原文已变化")
        db.execute("INSERT OR IGNORE INTO evidence VALUES(?,?,?)", (task.task_uuid, eid, fragment))


def _older_than_evidence(db, sid, task, refs):
    """Late WeChat backfill must not revise a task based on a newer message."""
    if not refs:
        return False
    incoming = db.execute(
        "SELECT sent_at FROM source_events WHERE source_id=? AND event_id IN (SELECT value FROM json_each(?))",
        (sid, encode([eid for eid, _ in refs])),
    )
    newest = max((_parse_iso_to_unix(r[0]) for r in incoming), default=0)
    prior = db.execute(
        """SELECT m.sent_at FROM evidence e JOIN source_events m USING(event_id)
           JOIN sources s USING(source_id)
           WHERE e.task_id=? AND m.source_id=? AND s.provider='wechat'""",
        (task.task_uuid, sid),
    )
    return any(_parse_iso_to_unix(r[0]) > newest for r in prior)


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
        if _older_than_evidence(db, sid, task, [item["evidence"]]):
            return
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
    if _older_than_evidence(db, sid, task, refs):
        return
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
    return task.id


def create_from_evidence(service, db, conv, fields, refs):
    from .message_info import link_files

    sid = conv["source_id"]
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
    link_files(db, task.task_uuid)
    return task, created


def apply(store, conv, output, batch_id, limit, *, counts=None):
    service, sid = store.service, conv["source_id"]
    added, resolved = [], []
    non_checklist_created = 0
    cycle_budget = conv.get("cycle_new_budget")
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
        checklist_count = int(output.get("self_checklist_count") or 0)
        seen_records = _dedup_records(db, conv["provider"], conv["account_key"])
        outcomes = output.setdefault("outcomes", {})
        for idx in range(start, stop):
            raw = output["tasks"][idx]
            fields = dict(raw)
            refs = fields.pop("evidence")
            if "supplement_id" in fields:
                target = _supplement(service, db, sid, fields, refs)
                outcomes[str(idx)] = dict(code="updated" if target else "unchanged", task_id=target)
                continue
            is_self_checklist = idx < checklist_count
            day = _task_day(fields)
            if fields.pop("date_list", False) and is_self_checklist:
                # A daily plan can repeat an existing manual task. Never reschedule
                # it or expose its title/metadata to the model as chat context.
                matches = db.execute(
                    """SELECT id FROM tasks t WHERE title=? AND source_platform='manual'
                       AND decision='accepted' AND status IN ('todo','doing')
                       AND NOT EXISTS (SELECT 1 FROM task_sources s WHERE s.task_id=t.task_uuid
                                       AND s.kind='message') LIMIT 2""", (fields["title"],)
                ).fetchall()
                if len(matches) == 1:
                    output.setdefault("manual_matches", {})[str(idx)] = matches[0][0]
                    outcomes[str(idx)] = dict(code="manual", task_id=matches[0][0])
                    continue
                if matches:
                    fields["decision"] = "candidate"
            if not is_self_checklist:
                if _is_low_signal_title(fields["title"]):
                    outcomes[str(idx)] = dict(code="weak")
                    continue
                match = _duplicate_title(fields["title"], day, seen_records)
                if match is not None:
                    outcomes[str(idx)] = dict(code="same" if match == fields["title"] else "similar")
                    continue
                if cycle_budget is not None and non_checklist_created >= cycle_budget:
                    if conv.get("protect_recent") or output.get("defer_excess"):
                        # Keep the unconsumed items on the ready receipt for the next cycle.
                        stop = idx
                        if counts is not None:
                            counts["capped"] = True
                        break
                    outcomes[str(idx)] = dict(code="capped")
                    continue
            task, created = create_from_evidence(service, db, conv, fields, refs)
            outcomes[str(idx)] = dict(code="linked" if not created else
                                      "candidate" if task.decision == "candidate" else "created", task_id=task.id)
            if created:
                added.append(asdict(task))
                seen_records.append((task.title, _task_day(asdict(task))))
                if not is_self_checklist:
                    non_checklist_created += 1
        output["applied"] = stop
        remaining = len(output["tasks"]) - stop
        if remaining:
            db.execute(
                "UPDATE extraction_runs SET state='ready',output=?,updated_at=? WHERE batch_id=?",
                (encode(output), now(), batch_id),
            )
            db.execute("UPDATE source_events SET state='queued',error='' WHERE batch_id=?", (batch_id,))
            if counts is not None:
                counts["non_checklist_added"] = counts.get("non_checklist_added", 0) + non_checklist_created
            return added, [], stop - start, remaining
        from .delivery import observe

        observe(service, db, sid, [m["event_id"] for m in conv["messages"]])
        for item in output["resolutions"]:
            updated = resolve_status(service, db, item, sid)
            item["applied"] = bool(updated)
            if updated:
                resolved.append(dict(item, status=updated.status))
        output["review_counts"] = message_receipts.review_counts(output)
        if counts is not None:
            counts["review_count"] = sum(output["review_counts"].values())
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
    if counts is not None:
        counts["non_checklist_added"] = counts.get("non_checklist_added", 0) + non_checklist_created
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


def process(store, conv, settings, invoke, check, existing, *, budget=None, stats=None, can_repair=None):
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
            def repair(prompt):
                # A policy or account change while waiting for the first answer
                # cancels the extra request. Preview never uses this path.
                from .providers import source_allowed

                if can_repair and not can_repair():
                    return None
                with store._connect() as db:
                    db.execute("BEGIN")
                    if not source_allowed(db, sid) or not db.execute(
                        "SELECT 1 FROM sources WHERE source_id=? AND revision=?", (sid, conv["revision"])
                    ).fetchone():
                        raise PermissionError()
                return invoke(prompt)

            output = extract(conv, settings, invoke, check, existing, repair=repair)
            stats["repair_result"] = output.get("repair_result")
            if conv.get("protect_recent"):
                # A receipt may outlive the rolling window while waiting for another patrol.
                output["defer_excess"] = True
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
        counts = {}
        while budget is None or stats["batches"] < budget:
            created, changed, processed, remaining = apply(
                store, conv, output, batch, conv["policy"]["batch_size"], counts=counts
            )
            added.extend(created)
            resolved.extend(changed)
            stats["batches"] += 1
            stats["processed"] += processed
            stats["remaining"] = remaining
            if not remaining or counts.get("capped"):
                break
        stats["review_count"] = counts.get("review_count", 0)
        stats["capped"] = counts.get("capped", False)
        stats["non_checklist_added"] = counts.get("non_checklist_added", 0)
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
            status = llm_http_status(exc)
            service_error = status in (401, 402, 403, 408, 429) or (status is not None and status >= 500)
            # A service outage says nothing about the content of a recent message.
            # Undo only this claim's attempt. Preserve all prior content failures.
            refund = int(conv.get("protect_recent", False) and service_error)
            state = "dead_letter" if row["attempts"] - refund >= MAX_BATCH_ATTEMPTS else "failed"
            db.execute(
                "UPDATE source_events SET state=?,error=? WHERE batch_id=? AND state IN ('queued','failed')",
                (state, llm_error_code(exc), batch),
            )
            db.execute(
                """UPDATE extraction_runs SET state=?,updated_at=?,attempts=max(0,attempts-?)
                   WHERE batch_id=? AND state NOT IN ('done','held','dead_letter')""",
                (state, now(), refund, batch),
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


_LOCAL, _OWN, _DIRECT, _PRIORITY, _DAY_OWN, _DAY_DIRECT, _DAY, _RETRY, _HISTORY = range(9)
_HOT = (_OWN, _DIRECT, _PRIORITY)
_TODAY = (_DAY_OWN, _DAY_DIRECT, _DAY)


def _recent_lanes(conv, clock, recent_ids, priority_ids):
    """Use send time, not the import time of a possibly very large backfill."""
    from .auto_todo_worker import COMPLETION_SIGNAL_RE

    lanes = defaultdict(deque)
    parents = {}
    ordered = []
    direct = conv.get("is_group") is False and not conv["talker"].startswith("gh_")
    for block in chunks(conv):
        priorities = {}
        for msg in block:
            age = clock - _parse_iso_to_unix(msg["t"])
            if -300 <= age <= 86400:
                recent_ids.add(msg["event_id"])
                if age <= ingestion.WECHAT_PRIORITY_HOURS * 3600:
                    priority_ids.add(msg["event_id"])
                    window = _HOT
                else:
                    window = _TODAY
                # Promote the whole context block, including replies from others.
                priorities[msg["event_id"]] = window[0 if msg.get("is_self") else 1 if direct else 2]

        if not priorities:
            ordered.append([_HISTORY, block])
        elif block[0].get("batch_id"):
            # Existing receipts (including ready/partially applied ones) are indivisible.
            if all(is_local_self_checklist(conv, m) for m in block):
                lane = _LOCAL
            elif block[0].get("_retry_failed"):
                lane = _RETRY
            else:
                lane = min(priorities.values())
            ordered.append([lane, block])
        else:
            # Preserve the context of a request and acknowledgement across a time
            # boundary. Only deterministic self lists get their own transaction.
            def local(m):
                return m["event_id"] in priorities and is_local_self_checklist(conv, m)

            for own_list, group in groupby(block, local):
                msgs = list(group)
                lane = _LOCAL if own_list else min(priorities.get(m["event_id"], _HISTORY) for m in msgs)
                ordered.append([lane, msgs])

    # Keep an explicit reply behind its pending parent even across a time boundary.
    # Assign the parent the same priority without moving the rest of the backlog.
    for entry in ordered:
        for msg in entry[1]:
            if msg.get("server_id"):
                parents[msg["server_id"]] = entry
    for index in reversed(range(len(ordered))):
        lane, msgs = ordered[index]
        for msg in msgs:
            parent = parents.get(msg.get("reply_id"))
            # Old clients often omit reply IDs for a cancellation or correction.
            # Keep the immediately preceding request in front of that follow-up.
            if (not parent and not msg.get("reply_id") and index and lane in (*_HOT, *_TODAY)
                    and (SIGNAL.search(msg["text"]) or SUPPLEMENT.search(msg["text"])
                         or COMPLETION_SIGNAL_RE.search(msg["text"]))):
                parent = ordered[index - 1]
            if parent and lane != _LOCAL:
                parent[0] = min(parent[0], lane)
    for lane, msgs in ordered:
        lanes[lane].append(msgs)
    return lanes


def _next_lane(lanes, processed):
    if lanes[_LOCAL]:
        return _LOCAL
    # In a busy patrol reserve every fifth budget slot for older work.
    if processed % 5 == 4 and lanes[_HISTORY]:
        return _HISTORY
    # Give private chats and group notices a turn even under sustained self traffic.
    if processed % 5 == 1 and lanes[_DIRECT]:
        return _DIRECT
    if processed % 5 == 2 and lanes[_PRIORITY]:
        return _PRIORITY
    if processed % 5 == 3:
        for lane in (_RETRY, *_TODAY):
            if lanes[lane]:
                return lane
    return next(lane for lane in (*_HOT, *_TODAY, _RETRY, _HISTORY) if lanes[lane])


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
    recent_first = provider == "wechat" and not settings.get("legacy_only")
    convs = ingestion.queued(store, provider, pulled.get("account_key"), include_retry_state=recent_first)
    total_queued = sum(len(c["messages"]) for c in convs)
    handled_msgs = 0
    started = time.monotonic()
    budget_stopped = False

    def source_batches(conv, blocks):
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
            open_scoped = [row for row in scoped if row["status"] != "done"][:MAX_RECENT_TITLES_PER_BUCKET]
            done_scoped = [row for row in scoped if row["status"] == "done"][:MAX_RECENT_TITLES_PER_BUCKET]
            conv["recent_titles"] = [_format_recent_row(row) for row in reversed(open_scoped)] + [
                _format_recent_row(row) for row in reversed(done_scoped)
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
        if blocks is None:
            blocks = deque(chunks(conv))
        while blocks:
            msgs = blocks.popleft()
            if settings.get("legacy_only") and msgs[0].get("batch_id"):
                return
            yield conv, msgs, existing, blocks

    # Within each lane keep the existing focus-first, least-recently-served
    # round robin. Other providers and the legacy importer retain their FIFO.
    lanes = [deque() for _ in range(_HISTORY + 1)]
    priority_ids, recent_ids, recent_sources = set(), set(), set()
    failed_sources, capped = set(), set()
    model_blocked = False
    clock = time.time()
    for conv in convs:
        if recent_first:
            for lane, blocks in _recent_lanes(conv, clock, recent_ids, priority_ids).items():
                if lane != _HISTORY:
                    recent_sources.add(conv["source_id"])
                lanes[lane].append(source_batches(dict(conv), blocks))
        else:
            lanes[_HISTORY].append(source_batches(conv, None))
    conv_llm_added = defaultdict(int)
    scheduled = review_count = 0
    while any(lanes) and processed < budget:
        lane = _next_lane(lanes, scheduled)
        active = lanes[lane]
        stream = active.popleft()
        item = next(stream, None)
        if item is None:
            continue
        conv, msgs, existing, blocks = item
        sid = conv["source_id"]
        if sid in failed_sources or sid in capped:
            continue
        remaining_cap = max(0, MAX_LLM_TASKS_PER_CONVERSATION - conv_llm_added[sid])
        if not remaining_cap and sid in recent_sources:
            capped.add(sid)
            budget_stopped = True
            continue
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
                dict(conv, messages=msgs, cycle_new_budget=remaining_cap, protect_recent=lane != _HISTORY),
                settings,
                invoke,
                check,
                existing,
                budget=1,
                stats=stats,
                can_repair=lambda: (not callable(cancel_check) or not cancel_check())
                and (max_seconds is None or time.monotonic() - started < max_seconds),
            )
            if stats.get("children"):
                blocks.extendleft(reversed(stats["children"]))
                active.append(stream)
                continue
            if stats.get("capped"):
                capped.add(sid)
                budget_stopped = True
            elif stats.get("remaining"):
                blocks.appendleft(msgs)
            conv_llm_added[conv["source_id"]] += stats.get("non_checklist_added", 0)
            added.extend(created)
            resolved.extend(changed)
            repair_result = stats.get("repair_result")
            sent += int(used) + int(bool(repair_result))
            review_count += stats.get("review_count", 0)
            completed_sources.add(conv["source_id"])
            if repair_result and repair_result != "ok":
                errors.append({"source_id": sid, "error": repair_result})
                if recent_first and repair_result in _BLOCKED_CODES:
                    model_blocked = True
                    break
            if not used and not created and not changed:
                filtered += len(msgs)
            existing.extend(t for t in created if t["decision"] == "accepted")
            if "supplement_targets" in conv:
                conv["supplement_targets"][:0] = [
                    {"id": t["id"], "title": t["title"]} for t in created if t["decision"] == "accepted"
                ]
            for t in created:
                if t["decision"] == "accepted":
                    when = (t.get("starts_at") or t.get("scheduled_date") or t.get("deadline") or "")[:16]
                    title = " ".join(t["title"].split())[:48]
                    conv["recent_titles"].append(f"未完成 {when} {title}" if when else f"未完成 {title}")
            if blocks:
                active.append(stream)
        except Exception as exc:
            failed_sources.add(sid)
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
            if recent_first and llm_http_status(exc) in _BLOCKED_HTTP:
                # Local plans run first. Stop spending requests on a blocked backend
                # for the rest of this patrol, leaving every unclaimed batch intact.
                model_blocked = True
                break
        finally:
            scheduled += int(lane != _LOCAL)
            elapsed += stats.get("elapsed", 0)
            processed += max(stats.get("batches", 0), 1)
            item_count += stats.get("processed", 0)
            if not stats.get("children") and not stats.get("remaining"):
                handled_msgs += len(msgs)
    with store._connect() as db:
        # Count only the sources admitted into this patrol, including when the
        # same desktop has other accounts with unconsumed work.
        scope = encode([c["source_id"] for c in convs])
        remaining_items = db.execute(
            """SELECT coalesce(sum(json_array_length(r.output,'$.tasks') -
              coalesce(json_extract(r.output,'$.applied'),0)),0) FROM extraction_runs r
              WHERE r.source_id IN (SELECT value FROM json_each(?))
              AND r.state NOT IN ('done','dead_letter') AND r.output IS NOT NULL""",
            (scope,),
        ).fetchone()[0]
        pending = db.execute(
            """SELECT count(*) FROM source_events WHERE source_id IN (SELECT value FROM json_each(?))
               AND state IN ('queued','failed')""", (scope,)
        ).fetchone()[0]
        recent_pending, recent_failed, priority_pending = db.execute(
            """SELECT count(*),coalesce(sum(state='failed'),0),
                      count(*) FILTER (WHERE event_id IN (SELECT value FROM json_each(?)))
               FROM source_events WHERE event_id IN (SELECT value FROM json_each(?))
               AND state IN ('queued','failed')""",
            (encode(list(priority_ids)), encode(list(recent_ids))),
        ).fetchone()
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
        recent_pending=recent_pending,
        priority_pending=priority_pending,
        recent_failed=recent_failed,
        model_blocked=model_blocked,
        dead_letter_count=dead_letters,
        llm_errors=errors,
        candidates_sent_to_llm=sent,
        review_count=review_count,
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
