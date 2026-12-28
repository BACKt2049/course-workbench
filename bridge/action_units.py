"""Identify gaps in explicitly numbered messages already eligible for extraction."""

import re

# Anchor on list boundaries so dates, URLs and version components stay intact.
_MARK = re.compile(
    r"(?<![^\s:：;；])(?:[(（](\d{1,2})[)）]|(\d{1,2}|[一二三四五六七八九十])[.．、)）](?!\d))"
)
_DIGITS = "〇一二三四五六七八九十"
_UNCERTAIN = re.compile(
    r"任选|可选|选项|自选|自愿|择一|[两二三四五六七八九十\d]选|选其|选择|或|按需|建议|"
    r"若|如果|例如|示例|样例|步骤|分工|供参考|请勿|不需要|暂不|已完成|已提交|完成了|提交了|✅"
)
_PREFIX = re.compile(
    r"^(?:请(?:大家|各位|同学们|你)?|务必)?\s*(?:于|在)?"
    r"(?:(?:(?:本|下)?(?:周|星期)[一二三四五六日天]|\d{1,2}[月/]\d{1,2}[日号]?|今天|明天)(?:之前|前)?)?\s*"
)


def _units(message):
    from .auto_todo_worker import MAX_COMPACT_MSG_CHARS
    from .extraction import (
        REJECT, _PLAN_ACTION, _RULE_CLAUSE_SKIP, _RULE_HARD_REJECT, _RULE_QUESTION, _is_low_signal_title,
    )

    text = message["text"].strip()
    if (len(text) > MAX_COMPACT_MSG_CHARS or message.get("truncated") or message.get("forwardTree")
            or message.get("appType") in (19, 57)):
        return []
    marks = list(_MARK.finditer(text))
    if (len(marks) < 2 or _UNCERTAIN.search(text) or REJECT.search(text) or _RULE_QUESTION.search(text)
            or _RULE_HARD_REJECT.search(text) or _RULE_CLAUSE_SKIP.search(text)):
        return []

    units = []
    for i, mark in enumerate(marks):
        token = mark[1] or mark[2]
        index = int(token) if token.isdecimal() else _DIGITS.index(token)
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        unit = text[mark.end():end].strip().rstrip("；;。").strip()
        action = _PREFIX.sub("", unit)
        if (index != i + 1 or "\n" in unit or unit in units or not _PLAN_ACTION.match(action)
                or _is_low_signal_title(action) or _RULE_CLAUSE_SKIP.search(action)):
            return []
        units.append(unit)
    return units


def _covered_unit(message, units, task):
    evidence = task.get("evidence")
    if not evidence or evidence[0][0] != message["event_id"]:
        return None
    quote = evidence[0][1].strip()
    if not quote or quote not in message["text"] or (len(quote) < 4 and quote not in units):
        return None

    # A quote may be a detail inside one action, a numbered line, or the
    # entire message (normalization's fallback when no quote was supplied).
    hits = [u for u in units if quote in u] or [u for u in units if u in quote]
    title = task["title"]
    named = [u for u in units if title == u] or [
        u for u in units if (len(title) >= 4 and title in u) or u in title
    ]
    if named:
        hits = [u for u in hits if u in named]
    return hits[0] if len(hits) == 1 else None


def missing_units(messages, tasks):
    """Return (original message, verbatim action) retry hints, never tasks to auto-accept.

    Only the primary reference anchors the candidate. Secondary references may
    describe timing or attachments and must not clear another message's gaps.
    """
    missing = []
    for message in messages:
        units = _units(message)
        if not units:
            continue
        covered = {_covered_unit(message, units, task) for task in tasks}
        missing.extend((message, u) for u in units if u not in covered)
    return missing
