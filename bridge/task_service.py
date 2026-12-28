"""Shared task commands. A write owns one SQLite transaction, including its receipt."""

from contextlib import contextmanager, nullcontext
from dataclasses import asdict
from datetime import date, datetime, timedelta
from hashlib import sha256
import json
import re
from uuid import uuid4

from .storage import InboxStore, normalize_source_platform, task_fingerprint
from .reminders import ReminderEngine, schedule
from .task_time import precision, reminder_time, resolve


def timer_only(operation, changes):
    return not changes and operation in ("subtask_start", "subtask_quick_start", "subtask_pause")


def now():
    return datetime.now().isoformat(sep=" ", timespec="seconds")


_JSON = json.JSONEncoder(ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def encode(data):
    return _JSON.encode(data)


def digest(data):
    return sha256(encode(data).encode()).hexdigest()


def uid():
    return str(uuid4())


PUBLIC = (
    "id",
    "task_uuid",
    "revision",
    "title",
    "owner",
    "detail",
    "deadline",
    "scheduled_date",
    "starts_at",
    "due_precision",
    "priority",
    "status",
    "decision",
    "created_at",
    "updated_at",
    "completed_at",
    "source_platform",
    "submission_status",
    "delivery_status",
    "pinned",
    "deferred_until",
)
EDITABLE = {
    "title",
    "owner",
    "detail",
    "priority",
    "scheduled_date",
    "starts_at",
    "deadline",
    "notes",
    "pinned",
    "initiator",
    "category_id",
}
STATES = {"complete": "done", "cancel": "cancelled", "start": "doing", "restore": "todo"}


def delivery_conflict(t):
    return (t.status == "done" and t.delivery_status == "confirmed"
            and t.submission_status in ("not_submitted", "returned", "withdrawn"))


def can_clear(t):
    return t.decision == "accepted" and t.finished and not delivery_conflict(t)


def today_group(t):
    from .lead_time import evaluate_task_lead_time

    if t.status == "cancelled" or t.decision == "ignored":
        return ""
    if t.decision == "candidate":
        return "待确认"
    if delivery_conflict(t):
        return "交付冲突"
    if t.finished:
        return ""
    if t.due_precision == "review":
        return "待确认"
    if t.defer_reason and (not t.deferred_until or t.deferred_until > now()):
        return ""
    if t.delivery_status == "pending":
        return "待交付"
    if t.status == "review":
        return "待验收"
    if t.status == "doing":
        return "进行中"
    if t.pinned:
        return "已固定"
    if t.deadline:
        lt = evaluate_task_lead_time(t)
        if lt["is_expired"]:
            return "已逾期"
        if lt["is_in_advance_window"]:
            return "临近截止"
    day = date.today().isoformat()
    if getattr(t, "timezone", "") == "Asia/Shanghai":
        from .campus.model import clock

        day = clock().date().isoformat()
    if t.starts_at.startswith(day):
        return "今天开始"
    return "今天计划" if t.scheduled_date == day else ""


# A link or merge can copy evidence or move bindings between both records.
# Splits and exam reviews inherit restrictions only from parent to child.
# Use UNION for the recursive walk so cycles visit each task only once.
_SOURCE_GRAPH = """
    WITH RECURSIVE relations(child, parent, op) AS (
        SELECT task_id, json_extract(changes, '$.other'), operation FROM task_events
        WHERE operation IN ('link','merge','split_from')
    ), edges(src, dst) AS (
        SELECT parent, child FROM relations
        UNION ALL SELECT child, parent FROM relations WHERE op IN ('link','merge')
        UNION ALL SELECT exam, review FROM exam_reviews
    ), bindings(task, source_id) AS (
        SELECT a.task_id, s.source_id FROM task_sources a JOIN sources s
          ON s.provider=a.provider AND s.account_key=a.account_key AND s.talker=a.conversation
        UNION ALL
        SELECT e.task_id, m.source_id FROM evidence e JOIN source_events m USING(event_id)
    )
"""


def local_only_task_ids(db):
    """Propagate local-only restrictions across the task graph for batch reads."""
    rows = db.execute(_SOURCE_GRAPH + """, locked(id) AS (
            SELECT task FROM bindings JOIN sources USING(source_id) WHERE CASE
                WHEN policy IS NULL OR NOT json_valid(policy) THEN 1
                WHEN json_type(policy) != 'object' THEN 1
                WHEN json_type(policy, '$.model') IS NULL THEN 0
                ELSE json_extract(policy, '$.model') IS NOT 'configured' END
            UNION SELECT dst FROM edges JOIN locked ON src=locked.id
        )
        SELECT id FROM locked WHERE id IS NOT NULL
    """)
    return {row[0] for row in rows}


def agent_restricted_tasks(db):
    """Batch equivalent of the external handoff policy gate, including revocations."""
    from .ingestion import validate_policy
    from .providers import allowed_sources

    candidates = set()
    for sid, raw in db.execute("SELECT source_id, policy FROM sources"):
        try:
            policy = json.loads(raw)
            if isinstance(policy, dict) and validate_policy(policy)["model"] == "configured":
                candidates.add(sid)
        except (ValueError, TypeError, RecursionError):
            # A malformed source cannot grant access.
            candidates.discard(sid)
    allowed = allowed_sources(db, candidates)
    rows = db.execute(_SOURCE_GRAPH + """, blocked(id) AS (
            SELECT task FROM bindings WHERE source_id NOT IN (SELECT value FROM json_each(?))
            UNION SELECT dst FROM edges JOIN blocked ON src=blocked.id
        ) SELECT id FROM blocked""", (encode(sorted(allowed)),))
    return {row[0] for row in rows}


_INHERITED_SOURCES = _SOURCE_GRAPH + """, ancestors(id) AS (
            SELECT ? UNION SELECT src FROM edges JOIN ancestors ON dst=ancestors.id
        )
        SELECT source_id, policy, revision FROM sources WHERE source_id IN
            (SELECT source_id FROM bindings WHERE task IN ancestors) ORDER BY source_id
    """


def source_revision_digest(db, task_uuid):
    """Bind the claim to the source versions, even on an older installed desktop."""
    return digest([(sid, rev) for sid, _, rev in db.execute(_INHERITED_SOURCES, (task_uuid,))])


def inherited_policies(db, task_uuid):
    """Look upstream for restrictions only. Never grant access to inherited evidence."""
    from .ingestion import validate_policy

    rows = db.execute(_INHERITED_SOURCES, (task_uuid,))
    policies = {}
    for sid, raw, _ in rows:
        try:
            policy = json.loads(raw)
            if not isinstance(policy, dict):
                raise ValueError("无效来源策略")
            policies[sid] = validate_policy(policy)
        except (ValueError, TypeError, RecursionError) as exc:
            raise PermissionError("来源规则不可用，请先核对设置") from exc
    return policies


def private_text(value):
    return re.search(
        r"(?i)(?:[a-z]:[\\/]|\\\\|/(?:home|users|mnt|var|tmp|opt|private|storage|data|etc|root)/|file://|data:image/|sk-[\w-]{12,}|Bearer\s+|(?:token|api_key|secret)\s*=)",
        value,
    )


def public_task(task):
    row = asdict(task) if not isinstance(task, dict) else task
    out = {key: row[key] for key in PUBLIC}
    # An extractor or an imported bundle can copy its input verbatim into detail.
    if row["source_platform"] not in ("manual", "course"):
        out["detail"] = ""
    if out["delivery_status"] == "pending" and out["status"] == "done":
        out["status"] = "doing"
    for k, value in out.items():
        if isinstance(value, str) and private_text(value):
            out[k] = "（仅本机显示）"
    return out


class Conflict(ValueError):
    def __init__(self, task=None):
        self.current = public_task(task) if task else None
        super().__init__("版本已更新，请刷新后核对" if task else "操作键已用于不同请求")


def validate(fields):
    if set(fields) - EDITABLE:
        raise ValueError("包含不可编辑的字段")
    for k, v in fields.items():
        if k == "pinned":
            if v not in (0, 1):
                raise ValueError("置顶参数错误")
        elif not isinstance(v, str) or len(v) > 64000:
            raise ValueError("无效的字段")
        else:
            fields[k] = v.strip()
    if "title" in fields and not fields["title"]:
        raise ValueError("请输入任务标题")
    if fields.get("priority", "normal") not in ("high", "normal", "low"):
        raise ValueError("无效优先级")
    if "title" in fields and len(fields["title"]) > 500:
        raise ValueError("标题超过 500 字，请将正文写入要求")
    if "category_id" in fields and len(fields["category_id"]) > 80:
        raise ValueError("分类参数无效")
    if fields.get("scheduled_date"):
        date.fromisoformat(fields["scheduled_date"])
    if fields.get("starts_at"):
        datetime.fromisoformat(fields["starts_at"])
    return fields


class TaskService:
    def __init__(self, store):
        self.store = store
        self.reminders = ReminderEngine(self)

    @contextmanager
    def transaction(self, db=None):
        if db is not None:
            yield db
            return
        with self.store._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn

    def command(self, key, payload, execute, *, on_replay=None):
        if not isinstance(key, str) or not key.strip() or len(key) > 200:
            raise ValueError("需要 Idempotency-Key")
        with self.transaction() as db:
            fingerprint = digest(payload)
            cached = db.execute("SELECT digest,result FROM commands WHERE key=?", (key,)).fetchone()
            if cached:
                if cached[0] != fingerprint:
                    raise Conflict()
                receipt = json.loads(cached[1])
                return on_replay(db, receipt) if on_replay else receipt
            result = execute(db)
            db.execute("INSERT INTO commands VALUES (?,?,?)", (key, fingerprint, encode(result)))
            return result

    def get(self, ref, db=None, expected=None):
        if db is None:
            with self.store._connect() as conn:
                return self.get_in(conn, ref, expected)
        return self.get_in(db, ref, expected)

    @staticmethod
    def get_in(db, ref, expected=None):
        column = "id" if str(ref).isdigit() else "task_uuid"
        row = db.execute(f"SELECT * FROM tasks WHERE {column}=?", (ref,)).fetchone()
        if not row:
            raise KeyError("找不到任务")
        task = InboxStore._row_to_task(row)
        if expected is not None and (type(expected) is not int or task.revision != expected):
            raise Conflict(task)
        return task

    @staticmethod
    def record(db, task, actor, op, changes):
        db.execute(
            """INSERT INTO task_events(task_id,revision,actor,operation,changes,created_at)
                   VALUES(?,?,?,?,?,?)""",
            (task.task_uuid, task.revision, actor, op, encode(changes), now()),
        )

    schedule = staticmethod(schedule)

    def create(
        self,
        *,
        title,
        db=None,
        source=None,
        actor="user",
        source_title="",
        source_bundle_id="",
        source_platform=None,
        source_app=None,
        deduplicate=True,
        decision="accepted",
        kind="task",
        time_raw="",
        time_origin="manual",
        timezone="local",
        submission_status="unknown",
        requires_delivery=False,
        **fields,
    ):
        fields = validate(dict(fields, title=title))
        platform = normalize_source_platform(
            source_platform or source_app, source_bundle_id=source_bundle_id, source_title=source_title
        )
        if source is None and source_bundle_id and source_bundle_id != "manual" and deduplicate:
            source = (platform, "legacy", source_bundle_id, "bundle", digest(title))
        with self.transaction(db) as db:
            if source:
                hit = self.lookup(db, source)
                if hit:
                    return self.get(hit["task_id"], db), False
            if "category_id" in fields:
                from .task_categories import category_changes, validate_category_id

                category_id = validate_category_id(db, fields.pop("category_id"))
                if category_id:
                    fields.update(category_changes(category_id))
            stamp = now()
            due = fields.get("deadline", "")
            due_precision = precision(due, stamp)
            if due and time_origin == "manual" and due_precision != "review":
                fields["deadline"] = resolve(due, stamp) or due
            values = dict(
                fields,
                task_uuid=uid(),
                source_title=source_title,
                source_bundle_id=source_bundle_id,
                source_platform=platform,
                fingerprint=task_fingerprint(fields["title"]),
                created_at=stamp,
                updated_at=stamp,
                kind=kind,
                decision=decision,
                due_precision=due_precision,
                time_raw=time_raw or due,
                time_origin=time_origin,
                timezone=timezone,
                submission_status=submission_status,
            )
            if platform == "manual":
                values.setdefault("initiator", "自己")
            if requires_delivery or platform == "course" and kind in ("homework", "assignment"):
                values["delivery_status"] = "required"
            marks = ",".join("?" for _ in values)
            db.execute(f"INSERT INTO tasks({','.join(values)}) VALUES({marks})", tuple(values.values()))
            task = self.get(values["task_uuid"], db)
            if source:
                self.add_source(db, task.task_uuid, source)
            if platform == "course":
                db.execute("INSERT OR IGNORE INTO task_roles VALUES(?, 'student')", (task.task_uuid,))
            if source:
                db.execute(
                    """INSERT OR IGNORE INTO task_roles SELECT ?,r.role_id FROM source_roles r
                            JOIN sources s USING(source_id) WHERE s.provider=? AND s.account_key=? AND s.talker=?""",
                    (task.task_uuid, *source[:3]),
                )
            self.record(db, task, actor, "create", {"fields": fields})
            self.schedule(db, task)
            return task, True

    @staticmethod
    def lookup(db, source):
        return db.execute(
            """SELECT * FROM task_sources WHERE provider=? AND account_key=?
                           AND conversation=? AND kind=? AND external_id=?""",
            source,
        ).fetchone()

    @staticmethod
    def add_source(db, tid, source):
        db.execute(
            """INSERT INTO task_sources(task_id,provider,account_key,conversation,kind,external_id,
                   version,last_seen,metadata) VALUES(?,?,?,?,?,?,'',?,'{}')""",
            (tid, *source, now()),
        )

    @classmethod
    def update(cls, db, task, actor, operation, changes, context=None):
        if "title" in changes:
            changes["fingerprint"] = task_fingerprint(changes["title"])
        if "deadline" in changes and operation != "undo":
            stamp = now()
            changes["due_precision"] = precision(changes["deadline"], stamp)
            changes["time_raw"] = changes["deadline"]
            changes["time_origin"] = actor
            if operation == "edit" and changes["due_precision"] != "review":
                changes["deadline"] = resolve(changes["deadline"], stamp) or changes["deadline"]
        if (
            changes.get("status") == "done"
            and task.delivery_status in ("required", "pending")
            and "delivery_status" not in changes
        ):
            changes.update(delivery_status="pending")
        # A changed or rejected output needs review before delivery is pending again.
        if changes.get("status") in ("todo", "doing", "review", "cancelled") and task.delivery_status == "pending":
            changes.setdefault("delivery_status", "required")
        if "status" in changes and operation != "undo":
            changes["completed_at"] = now() if changes["status"] == "done" else ""
        if changes.get("status") in ("done", "cancelled") or changes.get("decision") == "ignored":
            from .timer_engine import pause_running, now_beijing

            pause_running(db, now_beijing(), task.task_uuid)
        before = {k: getattr(task, k) for k in changes}
        if before == changes and not context:
            return task
        # A new input revision invalidates every pending result of the previous run.
        if (changes.get("status", task.status) == "review" and operation != "snooze"
                and not timer_only(operation, changes)
                and not (context and ("run_id" in context or "delivery" in context))):
            before["status"] = task.status
            changes["status"] = "doing"
        assignments = ",".join(f"{k}=?" for k in changes)
        prefix = assignments + "," if assignments else ""
        result = db.execute(
            f"UPDATE tasks SET {prefix}revision=revision+1,updated_at=? WHERE id=? AND revision=?",
            (*changes.values(), now(), task.id, task.revision),
        )
        if not result.rowcount:
            raise Conflict(cls.get_in(db, task.id))
        # A new input revision always takes precedence over a cooperative worker.
        db.execute("""UPDATE action_runs SET status='cancelled', updated_at=?, error='任务版本已变化，已停止协作'
                      WHERE task_id=? AND action='agent_claim' AND status='running'""",
                   (now(), task.task_uuid))
        updated = cls.get_in(db, task.id)
        cls.record(db, updated, actor, operation, {"before": before, "after": changes, **(context or {})})
        if {"deadline", "starts_at", "scheduled_date", "timezone", "title", "time_raw", "due_precision",
                "delivery_status", "submission_status", "decision", "status"} & changes.keys():
            cls.schedule(db, updated)
        return updated

    def change(self, ref, action, fields=None, *, expected=None, db=None, actor="user", context=None):
        fields = dict(fields or {})
        with self.transaction(db) as db:
            task = self.get(ref, db, expected)
            if action == "edit":
                changes = validate(fields)
                if "category_id" in changes:
                    from .task_categories import category_changes, validate_category_id

                    category_id = validate_category_id(db, changes.pop("category_id"))
                    changes.update(category_changes(category_id))
            elif action in STATES:
                changes = {
                    "status": STATES[action],
                    "decision": "accepted",
                    "deferred_until": "",
                    "defer_reason": "",
                }
            elif action in ("ignore", "accept"):
                changes = {"decision": "ignored" if action == "ignore" else "accepted"}
            elif action == "defer":
                until = fields.get("until", "")
                if until:
                    until = datetime.fromisoformat(until).isoformat(sep=" ", timespec="seconds")
                changes = {"deferred_until": until, "defer_reason": str(fields.get("reason") or "暂缓")}
            elif action == "snooze":
                if (task.status == "cancelled" or task.finished or task.decision == "ignored"
                        or task.delivery_status in ("confirmed", "delivered")):
                    return task
                trigger = (datetime.now() + timedelta(minutes=30)).isoformat(sep=" ", timespec="seconds")
                postponed = db.execute(
                    """UPDATE reminders SET snoozed_until=?,lease='',lease_until='',delivered_at='' WHERE task_id=?
                       AND resolved_at='' AND ack_at=''
                       AND trigger_at<=? AND snoozed_until<=?""",
                    (trigger, task.task_uuid, trigger, trigger),
                )
                if not postponed.rowcount:
                    if db.execute(
                        """SELECT 1 FROM reminders WHERE task_id=? AND delivered_at=''
                           AND resolved_at='' AND ack_at=''""", (task.task_uuid,)
                    ).fetchone():
                        return task
                    # Explicit "remind me later" for an unscheduled task.
                    db.execute(
                        "INSERT INTO reminders(reminder_id,task_id,trigger_at,snoozed_until,basis) VALUES(?,?,?,?,?)",
                        (uid(), task.task_uuid, trigger, trigger, trigger),
                    )
                changes, context = {}, {"remind_at": trigger}
            elif action == "undo":
                event = db.execute(
                    "SELECT * FROM task_events WHERE task_id=? AND revision=?",
                    (task.task_uuid, task.revision),
                ).fetchone()
                if event["operation"] not in (
                    "complete",
                    "restore",
                    "cancel",
                    "defer",
                    "ignore",
                    "edit",
                    "start",
                    "accept",
                ):
                    raise ValueError("此操作不能直接撤销")
                changes = json.loads(event["changes"])["before"]
                context = {"undo": event["event_id"]}
            elif action in ("split", "link", "merge"):
                if action == "split":
                    child, _ = self.create(db=db, actor=actor, **validate(fields))
                    db.execute(
                        "INSERT INTO evidence SELECT ?,event_id,fragment FROM evidence WHERE task_id=?",
                        (child.task_uuid, task.task_uuid),
                    )
                    self.update(db, child, actor, "split_from", {}, {"other": task.task_uuid})
                    other = child
                else:
                    if type(fields.get("other_revision")) is not int:
                        raise ValueError("需要关联任务版本")
                    other = self.get(fields["other"], db, fields["other_revision"])
                    if other.id == task.id:
                        raise ValueError("不能关联自身")
                    db.execute(
                        "INSERT OR IGNORE INTO evidence SELECT ?,event_id,fragment FROM evidence WHERE task_id=?",
                        (task.task_uuid, other.task_uuid),
                    )
                    if action == "link":
                        db.execute(
                            "INSERT OR IGNORE INTO evidence SELECT ?,event_id,fragment FROM evidence WHERE task_id=?",
                            (other.task_uuid, task.task_uuid),
                        )
                    if action == "merge":
                        db.execute(
                            "UPDATE task_sources SET task_id=? WHERE task_id=?",
                            (task.task_uuid, other.task_uuid),
                        )
                        db.execute(
                            "INSERT OR IGNORE INTO attachments SELECT ?,name,digest FROM attachments WHERE task_id=?",
                            (task.task_uuid, other.task_uuid),
                        )
                    self.update(
                        db,
                        other,
                        actor,
                        action,
                        {"decision": "ignored"} if action == "merge" else {},
                        {"other": task.task_uuid},
                    )
                changes, context = {}, {"other": other.task_uuid}
            else:
                raise ValueError("不支持此操作")
            if actor in ("user", "mobile", "cli", "mcp") and changes and action != "undo":
                changes["manual_fields"] = ",".join(
                    sorted(set(filter(None, task.manual_fields.split(","))) | set(changes))
                )
            return self.update(db, task, actor, action, changes, context)

    def clear_done(self):
        with self.transaction() as db:
            rows = db.execute(
                "SELECT * FROM tasks WHERE status='done' AND decision='accepted' AND delivery_status!='pending'"
            ).fetchall()
            cleared = 0
            for row in rows:
                if can_clear(self.store._row_to_task(row)):
                    self.change(row["id"], "ignore", db=db)
                    cleared += 1
            return cleared

    def related(self, ref, section, db=None):
        queries = {
            "evidence": """SELECT e.rowid AS evidence_id,m.event_id,m.source_id,m.sender,m.is_self,m.sent_at,m.body,
                         m.fallback,m.digest,e.fragment,s.name,s.provider,s.policy,i.server_id,i.reply_id,i.payload FROM evidence e
                         JOIN source_events m USING(event_id) JOIN sources s USING(source_id) LEFT JOIN message_info i USING(event_id)
                         WHERE e.task_id=? ORDER BY m.sent_at""",
            "deliveries": """SELECT d.id,d.state,d.reason,d.created_at,m.sender,m.sent_at,m.body,i.reply_id,i.server_id
                             FROM delivery_events d LEFT JOIN source_events m USING(event_id)
                             LEFT JOIN message_info i USING(event_id) WHERE d.task_id=? ORDER BY d.id DESC""",
            "history": "SELECT * FROM task_events WHERE task_id=? ORDER BY event_id DESC",
            "sources": """WITH target(id) AS (SELECT ?)
                         SELECT a.* FROM task_sources a,target
                         WHERE a.task_id=target.id OR a.task_id IN (
                         SELECT json_extract(changes,'$.other') FROM task_events WHERE task_id=target.id
                         AND operation IN ('link','split_from'))""",
            "attachments": "SELECT * FROM attachments WHERE task_id=? ORDER BY rowid",
            "runs": "SELECT * FROM action_runs WHERE task_id=? ORDER BY rowid DESC",
            "artifacts": "SELECT * FROM artifacts WHERE task_id=? ORDER BY rowid DESC",
            "suggestions": """SELECT b.task_uuid,b.title,b.source_title,b.status FROM tasks a JOIN tasks b
                              ON a.fingerprint=b.fingerprint AND a.id<>b.id WHERE a.task_uuid=? AND b.decision!='ignored'
                              AND (a.deadline='' OR b.deadline='' OR a.deadline=b.deadline)
                              AND (a.scheduled_date='' OR b.scheduled_date='' OR a.scheduled_date=b.scheduled_date)
                              AND (a.starts_at='' OR b.starts_at='' OR a.starts_at=b.starts_at)
                              AND ((a.scheduled_date='' AND a.starts_at='' AND a.deadline='')
                                   OR (b.scheduled_date='' AND b.starts_at='' AND b.deadline='')
                                   OR substr(coalesce(nullif(a.scheduled_date,''),nullif(a.starts_at,''),a.deadline),1,10)
                                    = substr(coalesce(nullif(b.scheduled_date,''),nullif(b.starts_at,''),b.deadline),1,10))
                              AND EXISTS (SELECT 1 FROM task_sources x JOIN task_sources y
                                  ON x.provider=y.provider AND x.account_key=y.account_key
                                  WHERE x.task_id=a.task_uuid AND y.task_id=b.task_uuid
                                  AND x.account_key NOT IN ('','legacy','default'))""",
        }
        with nullcontext(db) if db is not None else self.store._connect() as db:
            task = self.get(ref, db)
            if section == "reminders":
                # Legacy detail exposes the original precise timer or explicit task snooze.
                # The event feed (including date-only stages) lives at /v1/reminders.
                rows = db.execute("""SELECT reminder_id,task_id,trigger_at,snoozed_until,delivered_at,channel
                                   FROM reminders WHERE task_id=? AND resolved_at='' AND
                                   (phase='manual' OR (phase='plan' AND snoozed_until!='')
                                    OR (trigger_at=? AND kind IN ('deadline','schedule','delivery')))
                                   ORDER BY kind LIMIT 1""", (task.task_uuid, reminder_time(task)))
                return [dict(row) for row in rows]
            result = [dict(r) for r in db.execute(queries[section], (task.task_uuid,))]
            if section == "runs":
                from .agent_work import visible_run
                return [visible_run(db, r, task.revision) for r in result]
            if section == "suggestions":
                from .task_time import intent_conflict
                result = [r for r in result if not intent_conflict(task.title, r["title"])]
            if section == "evidence":
                from .providers import allowed_sources

                enabled = allowed_sources(db, {r["source_id"] for r in result})
                for item in result:
                    item["enabled"] = item["source_id"] in enabled
            return result

    def claim_reminders(self, at=None):
        return self.reminders.claim_tasks(at or now())
