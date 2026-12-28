"""Read-only local attention feed. Never polls a provider or consumes a reminder."""

from collections import Counter
from datetime import timedelta
import json

from . import agent_work, reminders, t3_feedback, unattended
from .agent_protocol import _active_handoff_map
from .task_service import inherited_policies
from .timer_engine import now_beijing

# One actionable row per task. Keep the deadline alongside any execution state.
STATES = {
    "blocked": ("需要补充", "查看执行记录，补充要求或排除故障后再委托。"),
    "expired": ("执行中断", "认领已超时，请核对进度后决定是否重新委托。"),
    "ready": ("待你验收", "核对成果和任务要求，再决定是否接受。"),
    "delivery": ("等待交付", "工作已完成，请核对是否已实际交付。"),
    "overdue": ("已逾期", "确认是否已完成，或重新安排时间。"),
    "due": ("临近截止", "核对剩余工作，优先安排临近截止的任务。"),
    "waiting": ("等待接手", "交接包已准备好，请核对接手方。"),
    "running": ("正在处理", "查看最新进展，也可以接管。"),
    "queued": ("已委托", "等待后台核对本次委托，可在任务中撤回。"),
}


def _recent_errors(db, at):
    # Group by source before applying current selection. Both naive local timestamps
    # and ISO timestamps with a UTC offset occur in existing stores.
    from .providers import allowed_sources

    rows = db.execute("""
        WITH failed AS (
            SELECT e.source_id, e.is_self, s.talker, e.error, e.state,
            CASE WHEN substr(e.sent_at, 12) GLOB '*[+-]*' OR e.sent_at LIKE '%Z'
                 THEN datetime(e.sent_at,'localtime') ELSE datetime(e.sent_at) END AS sent
            FROM source_events e JOIN sources s USING(source_id)
            WHERE s.provider='wechat' AND e.state IN ('failed','dead_letter')
              AND CASE WHEN json_valid(s.policy)
                  THEN coalesce(json_extract(s.policy,'$.reminder'),'normal')='normal' ELSE 0 END
        )
        SELECT source_id,count(*) AS n,sum(is_self=1 OR talker NOT LIKE '%@chatroom') AS direct,
               sum(error LIKE '%429%') AS limited, sum(state='dead_letter') AS stopped
        FROM failed WHERE sent BETWEEN ? AND ? GROUP BY source_id
        """, (reminders.stamp(at - timedelta(hours=3)), reminders.stamp(at))).fetchall()
    allowed = allowed_sources(db, {r["source_id"] for r in rows})
    return {k: sum(r[k] for r in rows if r["source_id"] in allowed)
            for k in ("n", "direct", "limited", "stopped")}


def _deadlines(db, at):
    # Reuse the scheduler's resolved wall times. A date without a time is not
    # overdue at the scheduler's 09:00 morning reminder.
    stamp = reminders.stamp(at)
    rows = db.execute("""
        WITH latest AS (
          SELECT task_id,ack_at,snoozed_until,
                 row_number() OVER (PARTITION BY task_id ORDER BY trigger_at DESC,rowid DESC) AS pos
          FROM reminders WHERE resolved_at='' AND kind='deadline' AND trigger_at<=?
        )
        SELECT r.task_id,r.trigger_at,r.basis FROM reminders r
        LEFT JOIN latest l ON l.task_id=r.task_id AND l.pos=1
        WHERE r.kind='deadline' AND r.phase='due' AND r.resolved_at='' AND r.trigger_at<=?
          AND coalesce(l.ack_at,'')='' AND coalesce(l.snoozed_until,'')<=?
        """, (stamp, reminders.stamp(at + timedelta(days=1)), stamp))
    result = {}
    for row in rows:
        due = row["trigger_at"]
        date_only = len(row["basis"]) == 10
        past = due[:10] < stamp[:10] if date_only else due < stamp
        result[row["task_id"]] = ("overdue" if past else "due", due[:10] if date_only else due[:16])
    return result


def _state(db, task, active, run, eligible):
    if task.status == "done":
        return "delivery" if task.delivery_status == "pending" else ""
    if active:
        return "waiting" if active["status"] == "waiting" else "running"
    if task.status == "review":
        return "ready"
    if run:
        outcome = json.loads(run["scope"]).get("outcome")
        if run["status"] == "running":
            outcome = agent_work.end_reason(db, run, task.revision)
        if outcome in ("blocked", "expired", "ready"):
            return outcome
    if (eligible and agent_work.claimable(task, None, False) and unattended.approved(db, task)
            and not unattended.attempted(db, task)):
        return "queued"
    return ""


def _worker_status(store, at):
    active = bool(t3_feedback.grant(store))
    path = store.db_path.parent / unattended.CONTROL / "last.json"
    result = dict(t3="unknown" if active else "off", last="", stale=True)
    try:
        if path.stat().st_size > 4096:
            return result
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not isinstance(raw.get("at"), str):
            return result
        when = reminders.local(raw["at"])
        result.update(last=reminders.stamp(when)[:16], stale=not timedelta(0) <= at-when <= timedelta(minutes=25))
        if active and raw.get("t3") in ("configuration", "paused", "idle", "sent", "retry", "failed",
                                        "rejected", "closed", "quiet"):
            result["t3"] = raw["t3"]
    except (OSError, ValueError, OverflowError, RecursionError):
        return result
    return result


def center(store, at=None):
    at = reminders.local(at)
    stamp = reminders.stamp(at)
    items = []
    with store._connect() as db:
        db.execute("BEGIN")
        seq = db.execute("SELECT seq FROM local_version WHERE id=1").fetchone()[0]
        errors = _recent_errors(db, at)
        deadlines = _deadlines(db, at)
        active = _active_handoff_map(db)
        restricted, returned = agent_work.work_state(db)
        used = unattended.used(db, now_beijing().date().isoformat())
        latest = {r["task_id"]: r for r in db.execute("""
            SELECT a.task_id,a.run_id,a.status,a.scope,a.input_revision,a.updated_at,a.agent
            FROM action_runs a JOIN tasks t ON t.task_uuid=a.task_id
            LEFT JOIN task_events e ON e.task_id=t.task_uuid AND e.revision=t.revision
            WHERE a.action='agent_claim' AND (t.revision=a.input_revision OR
                  (t.status='review' AND t.revision=a.input_revision+1 AND e.operation='ready'
                   AND e.actor='agent' AND json_extract(e.changes,'$.run_id')=a.run_id))
            ORDER BY a.rowid""")}
        # A separate background notifier must not repeat an existing desktop
        # receipt or bypass the user's snooze. Keep review visible in the feed.
        handled = {r[0] for r in db.execute("""
            SELECT task_id FROM reminders WHERE kind='artifact_review' AND resolved_at=''
              AND (ack_at!='' OR delivered_at!='' OR snoozed_until>? OR lease_until>?)
            """, (stamp, stamp))}
        ids = set(deadlines) | set(active) | set(latest)
        rows = db.execute("""
            SELECT * FROM tasks WHERE decision='accepted' AND status!='cancelled'
            AND submission_status NOT IN ('submitted','graded') AND delivery_status NOT IN ('confirmed','delivered')
            AND (defer_reason='' OR (deferred_until!='' AND deferred_until<=?))
            AND (task_uuid IN (SELECT value FROM json_each(?)) OR status='review'
                 OR delivery_status='pending' OR notes LIKE '%【交给 AI · v%') ORDER BY id
            """, (stamp, json.dumps(sorted(ids))))
        for row in rows:
            task = store._row_to_task(row)
            tid = task.task_uuid
            due, deadline = deadlines.get(tid, ("", ""))
            try:
                policies = {p["reminder"] for p in inherited_policies(db, tid).values()}
            except PermissionError:
                continue
            if "mute" in policies:
                continue
            run = latest.get(tid)
            state = _state(db, task, active.get(tid), run, tid not in restricted and tid not in returned)
            if not state or "deadline" in policies:
                state = due
            if not state:
                continue
            label, hint = STATES[state]
            owner = ""
            if state == "queued" or (state in ("running", "ready", "blocked", "expired")
                                     and run and run["agent"] == unattended.AGENT
                                     and (not active.get(tid) or active[tid]["run_id"] == run["run_id"])):
                owner = "Codex"
            elif state == "running":
                owner = "Agent"
            items.append(dict(task_id=tid, revision=task.revision, kind=state, label=label, hint=hint,
                              handled=state == "ready" and tid in handled,
                              owner=owner, deadline=deadline, overdue=due == "overdue"))
    order = list(STATES)
    items.sort(key=lambda e: (order.index(e["kind"]), e["deadline"] or "9999"))
    return dict(version_seq=str(seq), items=items, counts=dict(Counter(e["kind"] for e in items)),
                errors=errors, quiet=store.service.reminders.quiet(at), paused=unattended.paused(store),
                used=used, limit=unattended.LIMIT, worker=_worker_status(store, at))
