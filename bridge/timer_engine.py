"""Local focus timer. Only explicit commands settle elapsed time."""

from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import math
import re
from types import SimpleNamespace
from uuid import uuid4

from . import task_time
from .task_service import delivery_conflict

BEIJING = timezone(timedelta(hours=8))
DEFAULT_SECONDS = 1500


def now_beijing():
    return datetime.now(BEIJING)


def parse_timestamp(value, zone=BEIJING):
    if not value:
        return None
    try:
        instant = datetime.fromisoformat(value)
        if instant.tzinfo is None:
            instant = instant.replace(tzinfo=zone)
        return instant.timestamp()
    except (ValueError, OSError, OverflowError):
        return None


def subtask_elapsed(sub, now_ts):
    start = parse_timestamp(sub.get("started_at"))
    return max(0.0, sub.get("elapsed_seconds", 0)) + (max(0.0, now_ts - start) if start is not None else 0)


def subtask_remaining(sub, now_ts):
    return sub.get("duration_seconds", DEFAULT_SECONDS) - subtask_elapsed(sub, now_ts)


def format_duration(seconds):
    total = math.ceil(max(0, seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    return (f"{days}天 " if days else "") + f"{hours:02}:{minutes:02}:{secs:02}"


def _deadline(task):
    value = task.get("deadline") or ""
    if task.get("due_precision") == "review":
        return None
    if len(value) == 10:
        value += " 23:59:59"
    return parse_timestamp(value, None if task.get("timezone") == "local" else BEIJING)


def evaluate_focus_state(task, subtasks, now_ts):
    task = task if isinstance(task, dict) else vars(task)
    due = _deadline(task)
    remaining = due - now_ts if due is not None else None
    start = parse_timestamp(task.get("starts_at"), None if task.get("timezone") == "local" else BEIJING)
    if start is None:
        start = parse_timestamp(task.get("created_at"), None if "timezone" in task else BEIJING)
    progress = 0
    if due is not None:
        if now_ts >= due:
            progress = 100
        elif start is not None and start < due:
            progress = max(0, 100 * (now_ts - start) / (due - start))
    pending = [s for s in subtasks if not s.get("done")]
    current = next((s for s in pending if s.get("started_at")), pending[0] if pending else None)
    return dict(remaining_seconds=remaining, time_progress=progress, done=len(subtasks) - len(pending),
                total=len(subtasks), active_subtask=current, near_deadline=remaining is not None and 0 < remaining <= 300,
                overdue=remaining is not None and remaining <= 0)


_CLOCK = r"(?:上午|早上|中午|下午|晚上|晚间)?\s*(?:\d{1,2}[:：]\d{2}|[一二三四五六七八九十两\d]{1,3}点(?:半|\d{1,2}分?)?)"
_DAY = rf"(?:{task_time.RELATIVE.pattern}|\d{{4}}[-/]\d{{1,2}}[-/]\d{{1,2}}|\d{{1,2}}月\d{{1,2}}[日号]?)"
_TIME = re.compile(rf"(?:截止(?:到)?\s*)?(?:{_DAY}(?:{_CLOCK})?|{_CLOCK})(?:之?前|截止)?")
_BUDGET = re.compile(r"(\d+)\s*(分钟|小时|[m分h时s秒])\s*", re.I)


def parse_quick_task(text, now_dt=None):
    if not isinstance(text, str) or not text.strip():
        raise ValueError("请输入任务标题")
    # Split subtasks only on whitespace-preceded or leading `/`, preserving C/C++, TCP/IP, 12/18 and URLs.
    pieces = []
    offset = 0
    for token in re.finditer(r"https?://\S+|(?:^|\s)/(?!/)", text, re.I):
        if token.group().endswith("/"):
            slash = token.end() - 1
            pieces.append(text[offset:slash])
            offset = token.end()
    pieces.append(text[offset:])
    head, *parts = pieces
    result = dict(title=head.strip(), deadline="", scheduled_date="", starts_at="", subtasks=[])
    ref = now_dt or now_beijing()
    if ref.tzinfo:
        ref = ref.astimezone(BEIJING).replace(tzinfo=None)
    match = _TIME.search(head)
    value = ""
    if match:
        token = match.group().strip()
        if re.fullmatch(r"\d{1,2}[:：]\d{2}", token):
            token = "今天" + token
        value = task_time.resolve(token, ref)
    if value:
        result["title"] = re.sub(r"\s+", " ", head[:match.start()] + " " + head[match.end():]).strip()
        if task_time.DUE.search(head):
            result["deadline"] = value
        elif task_time.MEETING.search(head):
            result["starts_at"] = value
        elif " " in value:
            result["deadline"] = value
        else:
            result["scheduled_date"] = value
    if not result["title"]:
        raise ValueError("请输入任务标题")
    for part in parts:
        title = part.strip()
        duration = DEFAULT_SECONDS
        if budget := _BUDGET.match(title):
            amount, unit = budget.groups()
            duration = int(amount) * (3600 if unit.lower() in ("小时", "时", "h")
                                      else 60 if unit.lower() in ("分钟", "分", "m") else 1)
            title = title[budget.end():].strip()
        result["subtasks"].append(_fields(title, duration))
    return result


def pick_focus_task(tasks, subtasks_by_task, *, next_class_minutes=None, now_ts=None):
    now_ts = now_beijing().timestamp() if now_ts is None else now_ts
    today = datetime.fromtimestamp(now_ts, BEIJING).date().isoformat()
    choices = []
    for task in tasks:
        row = task if isinstance(task, dict) else vars(task)
        tid = row["task_uuid"]
        status = row.get("status", "todo")
        if status in ("cancelled", "ignored") or row.get("decision") == "ignored":
            continue
        pending = [s for s in subtasks_by_task.get(tid, []) if not s.get("done")]
        if any(s.get("started_at") for s in pending):
            return dict(task_id=tid, reason="正在计时")
        due = _deadline(row)
        if due is None:
            due = math.inf
        if delivery_conflict(SimpleNamespace(status=status, delivery_status=row.get("delivery_status"),
                                             submission_status=row.get("submission_status"))):
            rank, reason = 0, "交付冲突"
        elif status == "done" and row.get("delivery_status") != "pending":
            continue
        elif row.get("decision", "accepted") != "accepted":
            continue
        elif due <= now_ts:
            rank, reason = 1, "已逾期"
        elif due <= now_ts + 86400:
            rank, reason = 2, "临近截止"
        elif status == "doing" or row.get("delivery_status") == "pending":
            rank, reason = 3, "待交付" if status == "done" else "进行中"
        elif row.get("pinned"):
            rank, reason = 4, "已固定"
        elif (row.get("starts_at") or "").startswith(today) or row.get("scheduled_date") == today:
            rank, reason = 5, "今天计划"
        else:
            rank, reason = 6, "最近截止" if math.isfinite(due) else "待办"
        choices.append(((rank, due, tid), reason, pending))
    if not choices:
        return None
    (_, _, tid), reason, pending = min(choices, key=lambda item: item[0])
    if next_class_minutes:
        for sub in pending:
            if 0 < subtask_remaining(sub, now_ts) <= next_class_minutes * 60:
                reason += f" · 课前空档可做「{sub['title']}」"
                break
    return dict(task_id=tid, reason=reason)


def list_subtasks(db, tid):
    return [dict(row) for row in db.execute(
        "SELECT * FROM task_subtasks WHERE task_id=? ORDER BY position,created_at", (tid,))]


def timer_state(db, service):
    rows = db.execute("""SELECT * FROM tasks WHERE decision!='ignored' AND status!='cancelled' ORDER BY id""")
    tasks = [asdict(service.store._row_to_task(row)) for row in rows]
    grouped = {t["task_uuid"]: [] for t in tasks}
    running = None
    for row in db.execute("SELECT * FROM task_subtasks ORDER BY task_id,position,created_at"):
        if row["task_id"] in grouped:
            sub = dict(row)
            grouped[sub["task_id"]].append(sub)
            if sub["started_at"]:
                running = sub
    for task in tasks:
        task["subtasks"] = grouped[task["task_uuid"]]
    at = now_beijing()
    upcoming_routine = None
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='routines'").fetchone():
        from . import routines

        upcoming_routine = routines.upcoming_today(db)
    return dict(tasks=tasks, running=running, recommended=pick_focus_task(tasks, grouped, now_ts=at.timestamp()),
                upcoming_routine=upcoming_routine, server_time=at.isoformat())


def _fields(title, duration):
    if not isinstance(title, str) or not 1 <= len(title.strip()) <= 500:
        raise ValueError("子任务标题应为 1 到 500 字")
    if type(duration) is not int or not 1 <= duration <= 31_536_000:
        raise ValueError("预算时长需为 1 秒至 365 天内的正整数")
    return dict(title=title.strip(), duration_seconds=duration)


def _add(db, tid, pos, fields, stamp):
    sid = str(uuid4())
    db.execute("""INSERT INTO task_subtasks(subtask_id,task_id,title,position,duration_seconds,created_at,updated_at)
                  VALUES(?,?,?,?,?,?,?)""",
               (sid, tid, fields["title"], pos, fields["duration_seconds"], stamp, stamp))
    return sid


def quick_create(service, db, body):
    if set(body) - {"text", "priority", "source_title"}:
        raise ValueError("快录仅支持文本、优先级与来源标题")
    source_title = str(body.get("source_title") or "快速录入").strip() or "快速录入"
    if len(source_title) > 80:
        raise ValueError("来源标题不能超过 80 字")
    fields = parse_quick_task(body.get("text"))
    subs = fields.pop("subtasks")
    task, _ = service.create(db=db, source_platform="manual", source_title=source_title,
                             timezone="Asia/Shanghai", priority=body.get("priority", "normal"), **fields)
    stamp = now_beijing().isoformat()
    for pos, sub in enumerate(subs):
        _add(db, task.task_uuid, pos, sub, stamp)
    return dict(task=asdict(task), subtasks=list_subtasks(db, task.task_uuid), server_time=stamp)


def pause_running(db, at, tid=None):
    sql = "SELECT * FROM task_subtasks WHERE started_at != ''"
    rows = db.execute(sql + " AND task_id=?", (tid,)) if tid else db.execute(sql)
    affected = set()
    for row in rows.fetchall():
        affected.add(row["task_id"])
        db.execute("""UPDATE task_subtasks SET elapsed_seconds=?,started_at='',updated_at=? WHERE subtask_id=?""",
                   (subtask_elapsed(dict(row), at.timestamp()), at.isoformat(), row["subtask_id"]))
    return affected


def mutate(service, db, task, body):
    tid = task.task_uuid
    action = body.get("action")
    sid = body.get("subtask_id")
    if not isinstance(action, str) or action not in (
            "add", "edit", "delete", "reorder", "start", "quick_start", "pause", "complete", "restore"):
        raise ValueError("未知子任务操作")
    if action == "edit" and not {"title", "duration_seconds"}.intersection(body):
        raise ValueError("请选择要修改的子任务字段")
    at = now_beijing()
    stamp = at.isoformat()
    subs = list_subtasks(db, tid)
    ids = [s["subtask_id"] for s in subs]
    sub = next((s for s in subs if s["subtask_id"] == sid), None)
    changes = {}
    if action in ("start", "quick_start", "complete"):
        if task.decision != "accepted":
            raise ValueError("请先接纳任务再开始或完成子任务")
        if task.status in ("done", "cancelled", "ignored"):
            raise ValueError("请先恢复母任务")
    if action == "quick_start":
        if any(s["started_at"] for s in subs):
            return dict(task=asdict(task), subtasks=subs, server_time=stamp)
        sub = next((s for s in subs if not s["done"]), None)
        if sub:
            sid = sub["subtask_id"]
        else:
            fields = _fields(body.get("title", task.title.strip()[:40]), body.get("duration_seconds", DEFAULT_SECONDS))
            sid = _add(db, tid, len(ids), fields, stamp)
    if action == "add":
        fields = _fields(body.get("title"), body.get("duration_seconds", DEFAULT_SECONDS))
        _add(db, tid, len(ids), fields, stamp)
    elif action == "reorder":
        order = body.get("order")
        if not isinstance(order, list) or not all(isinstance(i, str) for i in order) or sorted(order) != sorted(ids):
            raise ValueError("排序必须包含本任务的全部子任务且不重复")
        ids = order
    elif sub is None and action != "quick_start":
        raise ValueError("找不到本任务的子任务")
    elif action == "delete":
        db.execute("DELETE FROM task_subtasks WHERE subtask_id=?", (sid,))
        ids.remove(sid)
    elif action == "edit":
        fields = _fields(body.get("title", sub["title"]), body.get("duration_seconds", sub["duration_seconds"]))
        db.execute("UPDATE task_subtasks SET title=?,duration_seconds=?,updated_at=? WHERE subtask_id=?",
                   (fields["title"], fields["duration_seconds"], stamp, sid))
    elif action in ("start", "quick_start"):
        if sub and sub["done"]:
            raise ValueError("请先恢复子任务")
        for other in pause_running(db, at) - {tid}:
            service.update(db, service.get(other, db), "user", "subtask_pause", {}, {"auto": True})
        db.execute("UPDATE task_subtasks SET started_at=?,updated_at=? WHERE subtask_id=?", (stamp, stamp, sid))
        if task.status == "todo":
            changes["status"] = "doing"
    elif action in ("pause", "complete", "restore"):
        if action == "restore" and not sub["done"]:
            raise ValueError("只能恢复已完成的子任务")
        if action != "restore" and sub["done"]:
            raise ValueError("子任务已完成")
        done = action == "complete"
        db.execute("""UPDATE task_subtasks SET started_at='',elapsed_seconds=?,done=?,completed_at=?,updated_at=?
                      WHERE subtask_id=?""",
                   (subtask_elapsed(sub, at.timestamp()), done, stamp if done else "", stamp, sid))
        if done and all(s["done"] or s is sub for s in subs) and task.status != "review":
            changes["status"] = "done"
            if task.source_platform == "course" or task.delivery_status in ("required", "pending"):
                changes["delivery_status"] = "pending"
    if action in ("delete", "reorder"):
        db.executemany("UPDATE task_subtasks SET position=?,updated_at=? WHERE subtask_id=? AND position!=?",
                       [(pos, stamp, item, pos) for pos, item in enumerate(ids)])
    if "status" in changes:
        changes["manual_fields"] = ",".join(sorted(set(filter(None, task.manual_fields.split(","))) | {"status"}))
    updated = service.update(db, task, "user", "subtask_" + action, changes, {"subtask_id": sid})
    return dict(task=asdict(updated), subtasks=list_subtasks(db, tid), server_time=stamp)
