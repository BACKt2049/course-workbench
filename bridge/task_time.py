"""Resolve explicit task times at the source timestamp. Keep date precision."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import re

from .lead_time import parse_deadline_datetime

DUE = re.compile(
    r"截止|最迟|最后期限|期限|到期|(?:[点时日号\d半天晚]|(?:周|星期)[一二三四五六日天])\s*之?前(?!往)|ddl", re.I
)
MEETING = re.compile(r"开会|会议|见面|讲座|上课|面试|赴约|活动|考试|预约|开始|远程(?:协助|帮|安装)|分享会|答辩|讨论会")
PLAN = re.compile(r"计划|任务|待办|清单|目标|安排|todo", re.I)
AMBIGUOUS = re.compile(r"(?<![午上晚间早晨夜十\d])(?:[一二三四五六七八九两]|[1-9])点(?:半)?")


def ambiguous_time(text):
    compact = re.sub(r"\s+", "", text)
    # “多喝一点水” and “早一点睡” express degree, not clock time.
    compact = re.sub(r"(?<=[喝吃加留买带用放多少早晚快慢])一点(?!半|钟|[一二三四五六七八九十\d])", "", compact)
    return bool(AMBIGUOUS.search(compact))


RELATIVE = re.compile(r"今天|今日|当天|今早|今晚|明日|明天|明晚|明早|大?后天|[本这下]?(?:周|星期)[一二三四五六日天]")
NEGATED = re.compile(r"不用|不必|无需|无须|不要|不再|取消|禁止|免交|别(?!忘)|不(?!忘)")
AMOUNTS = re.compile(r"(?:\d+(?:\.\d+)?|[零一二三四五六七八九十百千万两半]+)[大小]?(?:杯|瓶|份|次|个|张|页|本|件|斤|克|升|毫升|天|小时|遍|组|套|人|条|篇|元|块|包|碗|封|节|公里|米)")
DATE_TOKEN = re.compile(RELATIVE.pattern + r"|\d{1,4}[-月./]\d{1,2}(?:[-./]\d{1,2})?[日号]?|\d+[日号]")


def intent_conflict(left, right):
    """Veto weak matches. This never establishes identity."""
    return (bool(NEGATED.search(left)) != bool(NEGATED.search(right))
            or AMOUNTS.findall(left) != AMOUNTS.findall(right)
            or DATE_TOKEN.findall(left) != DATE_TOKEN.findall(right))


def source_clock(stamp, timezone):
    try:
        instant = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return str(stamp)
    if instant.tzinfo:
        instant = instant.astimezone(None if timezone == "local" else ZoneInfo(timezone))
    return instant.replace(tzinfo=None).isoformat(sep=" ")


def reference(stamp):
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return datetime.now()


def resolve(text, stamp):
    ref = reference(stamp)
    text = re.sub(r"(?<!\d)(\d{1,2})\.(\d{1,2})(?!\d)", r"\1月\2日", text)
    text = text.replace("今日", "今天").replace("明日", "明天")
    day, _, _, clock = parse_deadline_datetime(text, now=ref, created_at=str(ref))
    if day:
        return day.isoformat() + (f" {clock}" if clock else "")
    return ""


def precision(text, stamp, legacy=False):
    if not text:
        return ""
    if legacy:
        if not re.fullmatch(r"\d{4}-\d\d-\d\d([ T]\d\d:\d\d(:\d\d)?)?", text):
            return "review"
        try:
            datetime.fromisoformat(text)
        except ValueError:
            return "review"
    value = resolve(text, stamp)
    if not value or ambiguous_time(text):
        return "review"
    return "minute" if " " in value else "date"


def _time_clauses(text):
    for sentence in re.split(r"[。；;\n]", text):
        # A comma often separates a day, a time and an action (“明天，下午三点开会”).
        # Keep different dates independent.
        if len(DATE_TOKEN.findall(sentence)) == 1:
            yield sentence
        else:
            yield from re.split(r"[，,]", sentence)


def infer_times(text, stamp, *, header="", proposed=""):
    basis = [header] if header else []
    fields = {"time_origin": "message", "deadline": ""}
    if header:
        fields["scheduled_date"] = resolve(header, stamp)[:10]
    for clause in _time_clauses(text):
        value = resolve(clause, stamp)
        ambiguous = ambiguous_time(clause)
        if value or re.search(r"提前(?:一|1)小时提醒", clause) or ambiguous:
            basis.append(clause)
        if ambiguous:
            fields.update(decision="candidate")
            continue
        if DUE.search(clause):
            fields["deadline"] = value or resolve(proposed, stamp)
            if not fields["deadline"]:
                fields["decision"] = "candidate"
        elif value and MEETING.search(clause):
            fields["starts_at"] = value
        elif value and (header or PLAN.search(clause) or RELATIVE.search(clause)):
            fields["scheduled_date"] = value[:10]
        elif value and proposed and not header:
            fields.update(decision="candidate")
    if not header and (fields["deadline"] or fields.get("starts_at") or fields.get("decision")):
        fields.pop("scheduled_date", None)
    fields["time_raw"] = " ".join(basis)
    return fields


def reminder_time(task):
    if task.due_precision == "review":
        return ""
    value = task.deadline or ""
    if value and task.time_origin == "manual":
        value = resolve(value, task.created_at)
    if len(value) <= 10:
        value = task.starts_at or ""
    if len(value) <= 10:
        return ""
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return ""
    if re.search(r"提前(?:一|1)小时提醒", task.time_raw):
        at -= timedelta(hours=1)
    if task.timezone != "local" and at.tzinfo is None:
        at = at.replace(tzinfo=ZoneInfo(task.timezone)).astimezone().replace(tzinfo=None)
    return at.isoformat(sep=" ", timespec="seconds")
