"""Durable local reminders. Timestamps use the same host wall clock as TaskService.

Planned -> due -> leased -> delivered (still visible) -> acknowledged.
An expired lease returns to due. Snooze revokes a lease and re-arms one event.
A changed basis closes the old event, including its lease. Never infer work,
review, delivery or platform state from a notification receipt.
"""

from datetime import datetime, time, timedelta
import json
import logging
import os
import re
from uuid import uuid4
from zoneinfo import ZoneInfo

from .lead_time import classify_lead_days
from .task_time import reminder_time, resolve

LABELS = {
    "deadline": "截止提醒", "schedule": "日程提醒", "routine": "日常提醒",
    "attention": "待确认", "artifact_review": "成果待验收", "delivery": "待交付", "source_health": "来源异常",
}
ACTIONS = {
    "7d": "提前一周，安排任务", "3d": "提前三天，检查进度", "1d": "提前一天，检查进度",
    "today": "核对当天截止要求", "1h": "提前一小时，检查准备情况", "due": "核对截止时间和完成情况",
    "start": "查看开始安排", "plan": "查看当天计划", "manual": "查看稍后提醒的任务",
    "routine_lead": "日常安排即将开始", "routine_due": "日常打卡时间到",
    "candidate": "确认是否接纳任务", "time": "核对时间", "review": "检查并验收成果",
    "pending": "核对实际交付情况", "conflict": "本机交付与平台状态冲突，请核对平台",
    "partial": "部分同步失败，请重试", "failed": "同步失败，请检查连接",
    "expired": "登录已失效，请重新连接", "truncated": "同步结果被截断，请检查覆盖范围",
}


def local(value=None):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    value = value or datetime.now()
    return value.astimezone().replace(tzinfo=None) if value.tzinfo else value


def stamp(value):
    return local(value).isoformat(sep=" ", timespec="seconds")


def ensure_schema(db, path):
    """v3 had a non-null task FK and UNIQUE(task_id,trigger_at). SQLite cannot
    relax either with ADD COLUMN. Rebuild only this table inside the upgrade.
    """
    from .migration import backup_db, verify
    from .storage import InboxStore

    def ready():
        return any(r["name"] == "lease_until" for r in db.execute("PRAGMA table_info(reminders)"))

    if ready():
        return
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
        if ready():
            return
        backup_db(path, path.parent / "backups" / f"{path.stem}-v3-{uuid4().hex}.db")
    db.execute("ALTER TABLE reminders RENAME TO reminders_v3")
    db.execute("""CREATE TABLE reminders(
        reminder_id TEXT PRIMARY KEY, task_id TEXT REFERENCES tasks(task_uuid), trigger_at TEXT NOT NULL,
        snoozed_until TEXT NOT NULL DEFAULT '', delivered_at TEXT NOT NULL DEFAULT '',
        channel TEXT NOT NULL DEFAULT 'desktop', source_id TEXT NOT NULL DEFAULT '',
        kind TEXT NOT NULL DEFAULT 'schedule', phase TEXT NOT NULL DEFAULT 'manual', basis TEXT NOT NULL DEFAULT '',
        lease TEXT NOT NULL DEFAULT '', lease_until TEXT NOT NULL DEFAULT '', attempts INTEGER NOT NULL DEFAULT 0,
        last_error TEXT NOT NULL DEFAULT '', ack_at TEXT NOT NULL DEFAULT '', resolved_at TEXT NOT NULL DEFAULT '')""")
    db.execute("""CREATE UNIQUE INDEX reminder_event ON reminders(ifnull(task_id,''),source_id,kind,phase,basis)
                  WHERE resolved_at=''""")
    db.execute("CREATE INDEX reminder_task ON reminders(task_id)")
    db.execute("CREATE INDEX reminder_due ON reminders(trigger_at) WHERE resolved_at=''")
    for row in db.execute("SELECT * FROM tasks"):
        task = InboxStore._row_to_task(row)
        schedule(db, task)
        # Adopt exact old timers without transferring a work receipt to delivery.
        for old in db.execute("""SELECT reminder_id,task_id,trigger_at,snoozed_until,delivered_at,channel
                                 FROM reminders_v3 WHERE task_id=?""", (task.task_uuid,)):
            match = db.execute("""SELECT reminder_id FROM reminders WHERE task_id=? AND trigger_at=?
                                  AND kind IN ('deadline','schedule') AND resolved_at=''
                                  ORDER BY kind LIMIT 1""", (task.task_uuid, old["trigger_at"])).fetchone()
            if match:
                db.execute("""UPDATE reminders SET reminder_id=?,snoozed_until=?,delivered_at=?,channel=?
                              WHERE reminder_id=?""", (old["reminder_id"], old["snoozed_until"],
                                                        old["delivered_at"], old["channel"], match[0]))
            else:
                manual = (old["snoozed_until"] and not old["delivered_at"] and not task.finished
                          and task.status != "cancelled" and task.decision != "ignored")
                db.execute("""INSERT INTO reminders(reminder_id,task_id,trigger_at,snoozed_until,delivered_at,
                              channel,basis,resolved_at) VALUES(?,?,?,?,?,?,?,?)""",
                           (*old, old["trigger_at"], "" if manual else stamp(None)))
    db.execute("DROP TABLE reminders_v3")
    for provider in ("qq", "wecom"):
        last = db.execute("SELECT status,synced_at FROM sync_logs WHERE trigger_type=? ORDER BY id DESC LIMIT 1",
                          ("hybrid_" + provider,)).fetchone()
        if last and last["status"] == "error":
            record_health(db, provider, "failed", last["synced_at"])
    verify(db)


def task_plan(task):
    """Yield (kind, phase, basis, trigger_at). Basis changes start a fresh lifecycle."""
    from .task_service import delivery_conflict

    if task.status == "cancelled" or task.decision == "ignored":
        return
    changed = task.updated_at or task.created_at or stamp(None)
    if task.decision == "candidate":
        yield "attention", "candidate", "", changed
        return
    if delivery_conflict(task):
        yield "delivery", "conflict", task.submission_status, changed
        return
    if task.status == "done":
        if task.delivery_status == "pending":
            yield "delivery", "pending", "", changed
            trigger = reminder_time(task)
            if trigger and trigger > (task.completed_at or changed):
                yield "delivery", "due", trigger, trigger
        return
    if task.delivery_status in ("confirmed", "delivered"):
        return

    zone = None

    def at(value):
        nonlocal zone
        when = datetime.fromisoformat(value)
        if len(value) <= 10:
            when = when.replace(hour=9)
        if not when.tzinfo and task.timezone != "local":
            if zone is None:
                zone = ZoneInfo(task.timezone)
            when = when.replace(tzinfo=zone)
        return when

    if task.due_precision == "review":
        yield "attention", "time", task.deadline, changed
    elif task.deadline:
        # Course exports and old messages can still contain natural-language dates.
        value = task.deadline
        try:
            due = at(value)
        except ValueError:
            value = resolve(value, task.created_at)
            if value:
                due = at(value)
            else:
                yield "attention", "time", task.deadline, changed
        if value:
            morning = due.replace(hour=9, minute=0, second=0, microsecond=0)
            lead, _ = classify_lead_days(title=task.title, due_text=task.deadline)
            for days in (7, 3, 1):
                if days <= lead:
                    yield "deadline", f"{days}d", value, stamp(morning - timedelta(days=days))
            if len(value) > 10:
                hour = due - timedelta(hours=1)
                if morning < hour:
                    yield "deadline", "today", value, stamp(morning)
                yield "deadline", "1h", value, stamp(hour)
            yield "deadline", "due", value, stamp(due)
    if task.scheduled_date:
        yield "schedule", "plan", task.scheduled_date, stamp(at(task.scheduled_date))
    if task.starts_at:
        start = at(task.starts_at)
        if len(task.starts_at) > 10 and re.search(r"提前(?:一|1)小时提醒", task.time_raw):
            yield "schedule", "1h", task.starts_at, stamp(start - timedelta(hours=1))
        yield "schedule", "start", task.starts_at, stamp(start)


def reconcile(db, rows, wanted, now):
    # Keep receipts, snoozes and pending leases across unrelated edits and refreshes.
    for row in rows:
        key = (row["task_id"], row["source_id"], row["kind"], row["phase"], row["basis"])
        if key in wanted and (row["kind"] not in ("deadline", "schedule") or wanted[key] == row["trigger_at"]):
            del wanted[key]
        else:
            db.execute("UPDATE reminders SET resolved_at=?,lease='',lease_until='' WHERE reminder_id=?",
                       (now, row["reminder_id"]))
    if wanted:
        db.executemany("""INSERT INTO reminders(reminder_id,task_id,source_id,kind,phase,basis,trigger_at)
                      VALUES(?,?,?,?,?,?,?)""", [(str(uuid4()), *key, when) for key, when in wanted.items()])


def schedule(db, task):
    tid = task.task_uuid
    wanted = {(tid, "", kind, phase, basis): trigger for kind, phase, basis, trigger in task_plan(task)}
    active = task.status != "cancelled" and not task.finished and task.decision != "ignored"
    rows = db.execute("""SELECT * FROM reminders WHERE task_id=? AND resolved_at=''
                         AND NOT (? AND (phase='manual' OR kind='artifact_review'))""", (tid, active)).fetchall()
    reconcile(db, rows, wanted, task.updated_at or stamp(None))


def record_health(db, provider, reason, now):
    rows = db.execute("""SELECT * FROM reminders WHERE resolved_at='' AND kind='source_health'
                         AND source_id=?""", (provider,)).fetchall()
    wanted = {(None, provider, "source_health", reason, ""): now} if reason else {}
    reconcile(db, rows, wanted, now)


def patrol_failure(db):
    from .providers import allowed_sources

    latest = db.execute("SELECT report FROM patrols ORDER BY rowid DESC LIMIT 1").fetchone()
    if not latest:
        return ""
    try:
        report = json.loads(latest[0])
    except (ValueError, RecursionError):
        logging.warning("最近一次巡检记录无法解析")
        return "failed"
    if not isinstance(report, dict):
        return "failed"
    offline = report.get("offline") or report.get("refresh_failed")
    failed = report.get("failed_fetch") or []
    errors = report.get("llm_errors") or []
    ids = [sid for sid in failed if isinstance(sid, str)] if isinstance(failed, list) else []
    if isinstance(errors, list):
        ids.extend(e["source_id"] for e in errors if isinstance(e, dict) and e.get("source_id"))
    if report.get("source_id"):
        ids.append(report["source_id"])
    if ids and not offline and not allowed_sources(db, [sid for sid in ids if isinstance(sid, str)]):
        return ""
    state = report.get("status") or report.get("state")
    for reason in ("truncated", "expired", "partial", "failed"):
        if report.get(reason) or state == reason:
            return reason
    return "failed" if report.get("ok") is False or state == "error" or failed or errors or offline else ""


def refresh(db, now):
    """Project changing non-task records without reading messages, files or credentials."""
    from .actions import ActionService
    from .storage import InboxStore

    record_health(db, "wechat", patrol_failure(db), now)
    wanted = {}
    for provider, state in db.execute("SELECT provider,state FROM course_sync"):
        if state in ("expired", "partial", "truncated", "failed", "error"):
            reason = "failed" if state == "error" else state
            wanted[None, provider, "source_health", reason, ""] = now
    for run in db.execute("""SELECT t.*,a.task_id,a.run_id,r.input_revision,group_concat(a.artifact_id) AS outputs
                          FROM (SELECT * FROM artifacts WHERE verification='verified' AND decision='pending'
                                ORDER BY artifact_id) a
                          JOIN action_runs r USING(run_id,task_id)
                          JOIN tasks t ON t.task_uuid=a.task_id
                          GROUP BY a.task_id,a.run_id"""):
        task = InboxStore._row_to_task(run)
        if (task.decision == "accepted" and task.status not in ("done", "cancelled") and
                (task.revision == run["input_revision"] or ActionService._own_result(db, task, run))):
            wanted[task.task_uuid, "", "artifact_review", "review", run["outputs"]] = now
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='routines'").fetchone():
        from .routines import is_scheduled_on

        today = local(now).date()
        today_iso = today.isoformat()
        logs = {
            r["routine_id"]: r["status"]
            for r in db.execute("SELECT routine_id,status FROM routine_logs WHERE log_date=?", (today_iso,))
        }
        for raw in db.execute("SELECT * FROM routines WHERE paused=0 AND time_of_day!='' AND remind_minutes>=0"):
            item = dict(raw)
            try:
                item["weekdays"] = json.loads(item["weekdays"] or "[]")
            except ValueError:
                item["weekdays"] = []
            if not is_scheduled_on(item, today):
                continue
            if logs.get(item["routine_id"], "pending") in ("done", "skipped"):
                continue
            due_dt = datetime.fromisoformat(f"{today_iso} {item['time_of_day']}:00")
            basis = f"{today_iso} {item['time_of_day']}"
            sid = "routine:" + item["routine_id"]
            lead_min = int(item["remind_minutes"] or 0)
            if lead_min > 0:
                wanted[None, sid, "routine", "routine_lead", basis] = stamp(due_dt - timedelta(minutes=lead_min))
            wanted[None, sid, "routine", "routine_due", basis] = stamp(due_dt)
    rows = db.execute("""SELECT * FROM reminders WHERE resolved_at='' AND
                         (kind IN ('artifact_review','routine') OR
                          (kind='source_health' AND source_id NOT IN ('wechat','qq','wecom')))""").fetchall()
    reconcile(db, rows, wanted, now)


class ReminderEngine:
    def __init__(self, service, quiet_hours="default"):
        self.s = service
        if quiet_hours == "default":
            quiet_hours = os.getenv("WECHAT_BRIDGE_QUIET_HOURS", "23:00-07:00")
        if isinstance(quiet_hours, str):
            quiet_hours = quiet_hours.split("-")
        try:
            self.quiet_hours = None
            if quiet_hours:
                start, end = quiet_hours
                self.quiet_hours = time.fromisoformat(start), time.fromisoformat(end)
                if any(bound.tzinfo for bound in self.quiet_hours):
                    raise ValueError("请使用本机时间")
        except ValueError:
            logging.warning("免打扰时间格式无效，使用 23:00-07:00")
            self.quiet_hours = time(23), time(7)

    def quiet(self, at):
        if not self.quiet_hours:
            return False
        start, end = self.quiet_hours
        current = at.time()
        return start <= current < end if start <= end else current >= start or current < end

    @staticmethod
    def _due(db, now, *, external=False, legacy=False):
        refresh(db, now)
        # Rank before filtering receipts. Acknowledging the latest milestone must
        # never uncover last week's warning; snoozing must not move the next one.
        has_routines = bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='routines'").fetchone())
        routine_join = "LEFT JOIN routines rt ON r.kind='routine' AND r.source_id='routine:' || rt.routine_id" if has_routines else ""
        title_expr = "coalesce(t.title, rt.title, '') AS title" if has_routines else "t.title"
        rows = db.execute(f"""WITH ranked AS (
            SELECT r.rowid AS rid, {title_expr}, t.decision,
              row_number() OVER (
                PARTITION BY r.task_id,r.source_id,r.kind,
                  CASE WHEN r.phase IN ('manual','plan') THEN r.phase ELSE '' END
                ORDER BY r.trigger_at DESC,r.rowid DESC
              ) AS stage
            FROM reminders r LEFT JOIN tasks t ON t.task_uuid=r.task_id {routine_join}
            WHERE r.resolved_at='' AND r.trigger_at<=?
              AND (r.task_id IS NULL OR (t.status!='cancelled' AND t.decision!='ignored'
                   AND (t.defer_reason='' OR (t.deferred_until!='' AND t.deferred_until<=?))))
        ) SELECT r.*,ranked.title FROM ranked JOIN reminders r ON r.rowid=ranked.rid
          WHERE stage=1 AND ack_at='' AND snoozed_until<=?
          AND (NOT ? OR (delivered_at='' AND lease_until<=? AND NOT EXISTS (
            SELECT 1 FROM task_sources a JOIN sources s ON s.provider=a.provider
               AND s.account_key=a.account_key AND s.talker=a.conversation
            WHERE a.task_id=r.task_id AND (json_extract(s.policy,'$.reminder')='mute'
               OR (json_extract(s.policy,'$.reminder')='deadline' AND r.kind!='deadline')))))
          AND (NOT ? OR (decision='accepted' AND (kind IN ('delivery','deadline')
               OR (kind='schedule' AND phase!='plan'))))
          ORDER BY trigger_at DESC, reminder_id""", (now, now, now, external, now, legacy))
        for r in rows:
            kind, phase = r["kind"], r["phase"]
            if r["delivered_at"]:
                state = "delivered"
            elif r["lease"] and r["lease_until"] > now:
                state = "leased"
            else:
                state = "retry" if r["lease"] or r["last_error"] else "due"
            yield dict(id=r["reminder_id"], task_id=r["task_id"], source_id=r["source_id"],
                       title=r["title"] or r["source_id"], kind=kind, phase=phase, trigger_at=r["trigger_at"],
                       label="交付冲突" if phase == "conflict" else LABELS[kind],
                       suggestion=ACTIONS[phase], severity="high" if phase in ("failed", "expired", "due", "conflict") else "normal",
                       delivered_at=r["delivered_at"], attempts=r["attempts"], last_error=r["last_error"],
                       lease_until=r["lease_until"], state=state)

    def center(self, now=None):
        at = local(now)
        with self.s.transaction() as db:
            items = list(self._due(db, stamp(at)))
        counts = dict.fromkeys(LABELS, 0)
        for item in items:
            counts[item["kind"]] += 1
        return dict(reminders=items, counts=counts, total=len(items), quiet=self.quiet(at))

    def claim_due(self, now=None, limit=None, lease_seconds=90, *, legacy=False):
        at = local(now)
        if not legacy and self.quiet(at):
            return []
        if type(lease_seconds) is not int or lease_seconds <= 0 or (
            limit is not None and (type(limit) is not int or limit <= 0)
        ):
            raise ValueError("领取数量和租约时长必须为正数")
        lease, until = str(uuid4()), stamp(at + timedelta(seconds=lease_seconds))
        items = []
        with self.s.transaction() as db:
            for item in self._due(db, stamp(at), external=True, legacy=legacy):
                item.update(lease=lease, lease_until=until, attempts=item["attempts"] + 1, state="leased")
                items.append(item)
                if limit is not None and len(items) >= limit:
                    break
            db.executemany("""UPDATE reminders SET lease=?,lease_until=?,attempts=attempts+1
                              WHERE reminder_id=?""", [(lease, until, item["id"]) for item in items])
        return items

    def mark_delivered(self, ids, lease, now=None):
        if not lease:
            return 0
        at = stamp(now)
        with self.s.transaction() as db:
            return db.executemany("""UPDATE reminders SET delivered_at=?,lease='',lease_until='',last_error=''
                                     WHERE reminder_id=? AND lease=? AND lease_until>?""",
                                  [(at, rid, lease, at) for rid in ids]).rowcount

    def mark_failed(self, ids, lease):
        # Leave the expiry as retry backoff. Don't store exception messages.
        if not lease:
            return
        with self.s.transaction() as db:
            db.executemany("""UPDATE reminders SET last_error='托盘通知失败',lease='' WHERE reminder_id=? AND lease=?""",
                           [(rid, lease) for rid in ids])

    def ack(self, rid, now=None, db=None):
        with self.s.transaction(db) as db:
            if not db.execute("""UPDATE reminders SET ack_at=?,lease='',lease_until=''
                                 WHERE reminder_id=? AND resolved_at=''""", (stamp(now), rid)).rowcount:
                raise KeyError(rid)
            return {"id": rid, "acknowledged": True}

    def snooze(self, rid, minutes=30, now=None, db=None):
        if type(minutes) is not int or minutes < 1:
            raise ValueError("请按分钟指定推迟时长")
        try:
            until = stamp(local(now) + timedelta(minutes=minutes))
        except OverflowError as exc:
            raise ValueError("超出可推迟的时间范围") from exc
        with self.s.transaction(db) as db:
            if not db.execute("""UPDATE reminders SET snoozed_until=max(trigger_at,snoozed_until,?),
                                 delivered_at='',lease='',lease_until=''
                                 WHERE reminder_id=? AND resolved_at='' AND ack_at=''""", (until, rid)).rowcount:
                raise KeyError(rid)
            return {"id": rid, "snoozed_until": db.execute(
                "SELECT snoozed_until FROM reminders WHERE reminder_id=?", (rid,)).fetchone()[0]}

    def claim_tasks(self, at):
        """Legacy synchronous pull: returning tasks consumes them. Never used by the tray."""
        items = self.claim_due(at, legacy=True)
        if not items:
            return []
        with self.s.store._connect() as db:
            tasks = [self.s.get(tid, db) for tid in dict.fromkeys(i["task_id"] for i in items)]
        self.mark_delivered([i["id"] for i in items], items[0]["lease"], now=at)
        return tasks
