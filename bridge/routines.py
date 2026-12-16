"""Recurring daily/weekly routines and idempotent per-day check-in logs."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import json
import re
from uuid import uuid4

from .task_service import Conflict, encode, now

CADENCES = ("daily", "weekly", "weekdays", "weekends")
WEEKDAY_LABELS = {1: "周一", 2: "周二", 3: "周三", 4: "周四", 5: "周五", 6: "周六", 7: "周日"}
_CN_DAY = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "日": 7, "天": 7}
_CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_TIME_RE = re.compile(
    r"(?:(上午|早上|早晨|清晨|中午|下午|晚上|晚间|夜里)\s*)?"
    r"(?:(\d{1,2})\s*[:：]\s*(\d{2})|([一二三四五六七八九十两\d]{1,3})\s*点(?:\s*(半)|(\d{1,2})\s*分?)?)"
)
_WEEKLY_RE = re.compile(
    r"每?\s*(?:周|星期|礼拜)\s*([一二三四五六日天](?:[\s、,，/和与及]*(?:每?\s*(?:周|星期|礼拜))?[一二三四五六日天])*)"
)
_COUNT_UNIT_RE = re.compile(r"([一二两三四五六七八九十\d]{1,2})\s*(杯|次|组|轮|遍|颗|粒|袋|回)")
_EXPLICIT_COUNT_RE = re.compile(r"[xX×\*]\s*(\d{1,2})\b")


def ensure_schema(db) -> None:
    db.execute(
        """CREATE TABLE IF NOT EXISTS routines(
            routine_id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            cadence TEXT NOT NULL DEFAULT 'daily',
            weekdays TEXT NOT NULL DEFAULT '[]',
            time_of_day TEXT NOT NULL DEFAULT '',
            target_count INTEGER NOT NULL DEFAULT 1,
            unit TEXT NOT NULL DEFAULT '',
            remind_minutes INTEGER NOT NULL DEFAULT 15,
            note TEXT NOT NULL DEFAULT '',
            paused INTEGER NOT NULL DEFAULT 0,
            revision INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS routine_logs(
            routine_id TEXT NOT NULL REFERENCES routines(routine_id) ON DELETE CASCADE,
            log_date TEXT NOT NULL,
            count INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending',
            completed_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL,
            PRIMARY KEY(routine_id, log_date)
        )"""
    )
    db.execute("CREATE INDEX IF NOT EXISTS idx_routine_logs_date ON routine_logs(log_date)")


def _parse_cn_int(raw: str) -> int | None:
    text = raw.strip()
    if text.isdigit():
        return int(text)
    if text in _CN_NUM:
        return _CN_NUM[text]
    if text.startswith("十") and len(text) == 2 and text[1] in _CN_NUM:
        return 10 + _CN_NUM[text[1]]
    if len(text) == 2 and text[0] in _CN_NUM and text[1] == "十":
        return _CN_NUM[text[0]] * 10
    if len(text) == 3 and text[0] in _CN_NUM and text[1] == "十" and text[2] in _CN_NUM:
        return _CN_NUM[text[0]] * 10 + _CN_NUM[text[2]]
    return None


def _normalize_time(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", raw)
    if not m:
        raise ValueError("提醒时间格式需为 HH:MM")
    hour, minute = int(m.group(1)), int(m.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("提醒时间超出有效范围")
    return f"{hour:02d}:{minute:02d}"


def _normalize_weekdays(cadence: str, weekdays) -> list[int]:
    if cadence == "daily":
        return []
    if cadence == "weekdays":
        return [1, 2, 3, 4, 5]
    if cadence == "weekends":
        return [6, 7]
    if isinstance(weekdays, str):
        try:
            weekdays = json.loads(weekdays)
        except ValueError as exc:
            raise ValueError("星期设置无效") from exc
    if not isinstance(weekdays, (list, tuple, set)):
        raise ValueError("每周规则需要提供星期列表")
    cleaned = sorted({int(d) for d in weekdays if isinstance(d, int) or (isinstance(d, str) and d.isdigit())})
    if not cleaned or any(d < 1 or d > 7 for d in cleaned):
        raise ValueError("每周规则需至少选择一个有效星期（1-7）")
    return cleaned


def parse_routine_text(text: str) -> dict:
    """Parse concise Chinese natural-language routine input into structured fields."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("请输入日常名称")
    work = " ".join(text.strip().split())
    cadence = "daily"
    weekdays: list[int] = []
    time_of_day = ""
    target_count = 1
    unit = ""

    if re.search(r"每?\s*个?\s*工作日", work):
        cadence = "weekdays"
        weekdays = [1, 2, 3, 4, 5]
        work = re.sub(r"每?\s*个?\s*工作日", " ", work, count=1)
    elif re.search(r"每?\s*周末", work):
        cadence = "weekends"
        weekdays = [6, 7]
        work = re.sub(r"每?\s*周末", " ", work, count=1)
    elif m := _WEEKLY_RE.search(work):
        days = sorted({_CN_DAY[ch] for ch in m.group(1) if ch in _CN_DAY})
        if days:
            cadence = "weekly"
            weekdays = days
            work = work[: m.start()] + " " + work[m.end() :]
    elif re.search(r"(?:每天|每日|天天)", work):
        cadence = "daily"
        work = re.sub(r"(?:每天|每日|天天)", " ", work, count=1)

    if tm := _TIME_RE.search(work):
        period, h1, m1, h2, half, m2 = tm.groups()
        hour = int(h1) if h1 is not None else _parse_cn_int(h2 or "")
        minute = int(m1) if m1 is not None else (30 if half else (int(m2) if m2 is not None else 0))
        if hour is not None and 0 <= hour <= 23 and 0 <= minute <= 59:
            if period in ("下午", "晚上", "晚间", "夜里") and 1 <= hour <= 11:
                hour += 12
            elif period == "中午" and 1 <= hour <= 5:
                hour += 12
            elif period in ("早上", "早晨", "清晨", "上午") and hour == 12:
                hour = 0
            time_of_day = f"{hour:02d}:{minute:02d}"
            work = work[: tm.start()] + " " + work[tm.end() :]

    if xm := _EXPLICIT_COUNT_RE.search(work):
        val = int(xm.group(1))
        if 1 <= val <= 99:
            target_count = val
            unit = "次"
            work = work[: xm.start()] + " " + work[xm.end() :]
    elif cm := _COUNT_UNIT_RE.search(work):
        val = _parse_cn_int(cm.group(1))
        if val is not None and 1 <= val <= 20:
            target_count = val
            unit = cm.group(2)

    title = re.sub(r"^(?:必须|都要|需要|记得|定时|打卡|固定)\s*", "", " ".join(work.split())).strip(" ，,。；;")
    if not title:
        raise ValueError("请输入日常名称")
    return {
        "title": title[:120],
        "cadence": cadence,
        "weekdays": weekdays,
        "time_of_day": time_of_day,
        "target_count": target_count,
        "unit": unit,
        "remind_minutes": 15 if time_of_day else -1,
    }


def validate_routine_fields(body: dict, *, existing: dict | None = None) -> dict:
    if not isinstance(body, dict):
        raise ValueError("无效的日常配置")
    seed = dict(existing or {})
    if body.get("text") and not body.get("title"):
        parsed = parse_routine_text(body["text"])
        for k, v in parsed.items():
            if k not in body or body[k] in (None, ""):
                seed[k] = v
    title = str(body["title"] if "title" in body else seed.get("title", "")).strip()
    if not title or len(title) > 120:
        raise ValueError("日常名称长度需为 1-120 字")
    cadence = str(body["cadence"] if "cadence" in body else seed.get("cadence", "daily")).strip().lower()
    if cadence not in CADENCES:
        raise ValueError("周期类型无效")
    raw_days = body["weekdays"] if "weekdays" in body else seed.get("weekdays", [])
    weekdays = _normalize_weekdays(cadence, raw_days)
    time_of_day = _normalize_time(body["time_of_day"] if "time_of_day" in body else seed.get("time_of_day", ""))
    raw_target = body["target_count"] if "target_count" in body else seed.get("target_count", 1)
    if isinstance(raw_target, bool):
        raise ValueError("目标次数无效")
    try:
        target_count = int(raw_target)
    except (TypeError, ValueError) as exc:
        raise ValueError("目标次数必须是整数") from exc
    if not 1 <= target_count <= 99:
        raise ValueError("目标次数需在 1-99 之间")
    unit = str(body["unit"] if "unit" in body else seed.get("unit", "")).strip()[:12]
    raw_remind = body["remind_minutes"] if "remind_minutes" in body else seed.get(
        "remind_minutes", 15 if time_of_day else -1
    )
    if isinstance(raw_remind, bool):
        raise ValueError("提前提醒设置无效")
    try:
        remind_minutes = int(raw_remind)
    except (TypeError, ValueError) as exc:
        raise ValueError("提前提醒分钟数必须是整数") from exc
    if not -1 <= remind_minutes <= 180:
        raise ValueError("提前提醒需在 -1（不提醒）到 180 分钟之间")
    note = str(body["note"] if "note" in body else seed.get("note", "")).strip()[:500]
    paused = bool(body["paused"] if "paused" in body else seed.get("paused", False))
    return {
        "title": title,
        "cadence": cadence,
        "weekdays": weekdays,
        "time_of_day": time_of_day,
        "target_count": target_count,
        "unit": unit,
        "remind_minutes": remind_minutes,
        "note": note,
        "paused": paused,
    }


def _row_dict(row) -> dict:
    item = dict(row)
    try:
        days = json.loads(item.get("weekdays") or "[]")
    except ValueError:
        days = []
    item["weekdays"] = days if isinstance(days, list) else []
    item["paused"] = bool(item.get("paused"))
    return item


def is_scheduled_on(routine: dict, day: date) -> bool:
    if routine.get("paused"):
        return False
    cadence = routine.get("cadence", "daily")
    wd = day.isoweekday()
    if cadence == "daily":
        return True
    if cadence == "weekdays":
        return 1 <= wd <= 5
    if cadence == "weekends":
        return wd in (6, 7)
    return wd in (routine.get("weekdays") or [])


def cadence_label(routine: dict) -> str:
    cadence = routine.get("cadence", "daily")
    if cadence == "daily":
        base = "每天"
    elif cadence == "weekdays":
        base = "工作日"
    elif cadence == "weekends":
        base = "周末"
    else:
        days = [WEEKDAY_LABELS.get(int(d), "") for d in (routine.get("weekdays") or []) if int(d) in WEEKDAY_LABELS]
        base = "每" + "、".join(days) if days else "每周"
    if routine.get("time_of_day"):
        base += " " + routine["time_of_day"]
    return base


def compute_streak(routine: dict, logs_by_date: dict[str, dict], today: date) -> int:
    """Count consecutive scheduled days completed (skipped days neither increment nor break)."""
    probe = {**routine, "paused": False}
    streak = 0
    for offset in range(366):
        day = today - timedelta(days=offset)
        if not is_scheduled_on(probe, day):
            continue
        log = logs_by_date.get(day.isoformat())
        status = log["status"] if log else "pending"
        if status == "done":
            streak += 1
        elif offset == 0 or status == "skipped":
            continue
        else:
            break
    return streak


def _recent_7(routine: dict, logs_by_date: dict[str, dict], today: date) -> list[dict]:
    probe = {**routine, "paused": False}
    target = int(routine["target_count"])
    out = []
    for offset in range(6, -1, -1):
        day = today - timedelta(days=offset)
        iso = day.isoformat()
        log = logs_by_date.get(iso)
        out.append(
            {
                "date": iso,
                "weekday": WEEKDAY_LABELS[day.isoweekday()],
                "scheduled": is_scheduled_on(probe, day),
                "status": log["status"] if log else "pending",
                "count": int(log["count"]) if log else 0,
                "target_count": target,
            }
        )
    return out


def _enrich(db, routine: dict, today: date) -> dict:
    since = (today - timedelta(days=366)).isoformat()
    rows = db.execute(
        "SELECT log_date,count,status,completed_at,updated_at FROM routine_logs WHERE routine_id=? AND log_date>=?",
        (routine["routine_id"], since),
    ).fetchall()
    logs = {r["log_date"]: dict(r) for r in rows}
    today_iso = today.isoformat()
    today_log = logs.get(today_iso)
    scheduled_today = is_scheduled_on(routine, today)
    count = min(int(routine["target_count"]), int(today_log["count"])) if today_log else 0
    status = today_log["status"] if today_log else "pending"
    if status == "pending" and count >= int(routine["target_count"]):
        status = "done"
    due_at = f"{today_iso} {routine['time_of_day']}:00" if scheduled_today and routine.get("time_of_day") else ""
    return {
        **routine,
        "cadence_label": cadence_label(routine),
        "scheduled_today": scheduled_today,
        "today_date": today_iso,
        "today_count": count,
        "today_status": status,
        "today_due_at": due_at,
        "streak": compute_streak(routine, logs, today),
        "recent_7": _recent_7(routine, logs, today),
    }


def list_routines(db, *, today: date | None = None) -> dict:
    day = today or date.today()
    rows = db.execute("SELECT * FROM routines ORDER BY paused ASC, time_of_day='', time_of_day ASC, created_at ASC").fetchall()
    all_items = [_enrich(db, _row_dict(r), day) for r in rows]
    today_items = [r for r in all_items if r["scheduled_today"]]
    done_today = sum(1 for r in today_items if r["today_status"] == "done")
    return {
        "today": day.isoformat(),
        "routines": all_items,
        "today_routines": today_items,
        "stats": {
            "total": len(all_items),
            "today_total": len(today_items),
            "today_done": done_today,
            "today_pending": sum(1 for r in today_items if r["today_status"] == "pending"),
        },
    }


def get_routine(db, routine_id: str, expected_revision: int | None = None) -> dict:
    row = db.execute("SELECT * FROM routines WHERE routine_id=?", (routine_id,)).fetchone()
    if not row:
        raise KeyError(routine_id)
    item = _row_dict(row)
    if expected_revision is not None and item["revision"] != expected_revision:
        raise Conflict()
    return item


def create_routine(db, body: dict, *, today: date | None = None) -> dict:
    fields = validate_routine_fields(body)
    rid = str(uuid4())
    stamp = now()
    db.execute(
        """INSERT INTO routines(routine_id,title,cadence,weekdays,time_of_day,target_count,unit,
           remind_minutes,note,paused,revision,created_at,updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,1,?,?)""",
        (
            rid,
            fields["title"],
            fields["cadence"],
            encode(fields["weekdays"]),
            fields["time_of_day"],
            fields["target_count"],
            fields["unit"],
            fields["remind_minutes"],
            fields["note"],
            int(fields["paused"]),
            stamp,
            stamp,
        ),
    )
    from .reminders import refresh

    refresh(db, stamp)
    return _enrich(db, get_routine(db, rid), today or date.today())


def update_routine(db, routine_id: str, expected_revision: int, body: dict, *, today: date | None = None) -> dict:
    current = get_routine(db, routine_id, expected_revision)
    fields = validate_routine_fields(body, existing=current)
    stamp = now()
    db.execute(
        """UPDATE routines SET title=?,cadence=?,weekdays=?,time_of_day=?,target_count=?,unit=?,
           remind_minutes=?,note=?,paused=?,revision=revision+1,updated_at=? WHERE routine_id=?""",
        (
            fields["title"],
            fields["cadence"],
            encode(fields["weekdays"]),
            fields["time_of_day"],
            fields["target_count"],
            fields["unit"],
            fields["remind_minutes"],
            fields["note"],
            int(fields["paused"]),
            stamp,
            routine_id,
        ),
    )
    today_iso = (today or date.today()).isoformat()
    log = db.execute(
        "SELECT count,status FROM routine_logs WHERE routine_id=? AND log_date=?",
        (routine_id, today_iso),
    ).fetchone()
    if log and log["status"] != "skipped":
        clamped = min(fields["target_count"], int(log["count"]))
        new_status = "done" if clamped >= fields["target_count"] else "pending"
        db.execute(
            "UPDATE routine_logs SET count=?,status=?,completed_at=?,updated_at=? WHERE routine_id=? AND log_date=?",
            (clamped, new_status, stamp if new_status == "done" else "", stamp, routine_id, today_iso),
        )
    from .reminders import refresh

    refresh(db, stamp)
    return _enrich(db, get_routine(db, routine_id), today or date.today())


def delete_routine(db, routine_id: str, expected_revision: int) -> dict:
    get_routine(db, routine_id, expected_revision)
    stamp = now()
    db.execute("DELETE FROM routines WHERE routine_id=?", (routine_id,))
    from .reminders import refresh

    refresh(db, stamp)
    return {"deleted": True, "routine_id": routine_id}


def checkin(
    db,
    routine_id: str,
    *,
    day: str | None = None,
    delta: int | None = None,
    status: str | None = None,
    today: date | None = None,
) -> dict:
    routine = get_routine(db, routine_id)
    target_day = date.fromisoformat(day) if day else (today or date.today())
    day_iso = target_day.isoformat()
    target = int(routine["target_count"])
    row = db.execute(
        "SELECT count,status FROM routine_logs WHERE routine_id=? AND log_date=?",
        (routine_id, day_iso),
    ).fetchone()
    old_count = int(row["count"]) if row else 0
    stamp = now()

    if status == "skipped":
        new_count, new_status, completed_at = old_count, "skipped", ""
    elif status in ("reset", "pending"):
        new_count, new_status, completed_at = 0, "pending", ""
    elif status == "done":
        new_count, new_status, completed_at = target, "done", stamp
    elif status is not None:
        raise ValueError("无效的打卡状态")
    else:
        step = 1 if delta is None else int(delta)
        if not -99 <= step <= 99:
            raise ValueError("打卡步长超出范围")
        new_count = max(0, min(target, old_count + step))
        new_status = "done" if new_count >= target else "pending"
        completed_at = stamp if new_status == "done" else ""

    db.execute(
        """INSERT INTO routine_logs(routine_id,log_date,count,status,completed_at,updated_at)
           VALUES(?,?,?,?,?,?)
           ON CONFLICT(routine_id,log_date) DO UPDATE SET
             count=excluded.count,status=excluded.status,
             completed_at=excluded.completed_at,updated_at=excluded.updated_at""",
        (routine_id, day_iso, new_count, new_status, completed_at, stamp),
    )
    from .reminders import refresh

    refresh(db, stamp)
    return _enrich(db, routine, target_day)


def upcoming_today(db, *, at: datetime | None = None) -> dict | None:
    """Return the soonest pending timed routine for today (for Focus bar / Today summary)."""
    moment = at or datetime.now()
    if moment.tzinfo:
        moment = moment.astimezone().replace(tzinfo=None)
    today = moment.date()
    today_iso = today.isoformat()
    rows = db.execute(
        "SELECT * FROM routines WHERE paused=0 AND time_of_day!='' ORDER BY time_of_day ASC, created_at ASC"
    ).fetchall()
    logs = {
        r["routine_id"]: r["status"]
        for r in db.execute("SELECT routine_id,status FROM routine_logs WHERE log_date=?", (today_iso,))
    }
    candidates = []
    for raw in rows:
        item = _row_dict(raw)
        if not is_scheduled_on(item, today):
            continue
        if logs.get(item["routine_id"], "pending") in ("done", "skipped"):
            continue
        due_dt = datetime.fromisoformat(f"{today_iso} {item['time_of_day']}:00")
        delta_sec = (due_dt - moment).total_seconds()
        # Keep items from up to 30 min past due through rest of today
        if delta_sec >= -1800:
            candidates.append((delta_sec, _enrich(db, item, today)))
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0])
    return candidates[0][1]
