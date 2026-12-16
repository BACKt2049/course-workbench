"""Conservative WeChat delivery attribution. Observations cannot change platform state."""

import json
import re

from .task_service import encode, now

SIGNAL = re.compile(
    r"^(?:老师好[，, ]*)?(?:我|本人)?(?:已(?:经)?(?:提交|交付|上交|发送|发出)|提交完毕|提交成功|交付完成)(?:了)?(?:$|[，,。！! ]|[^？?]{1,48}$)"
)
UNCERTAIN = re.compile(
    r"[?？]|还没|尚未|失败|没有|未提交|如果|能否|是否|别人|同学|撤回|不确定|取消|测试|待提交|误发|草稿|模板"
)


def manual_delivery(task, state):
    manual = set(filter(None, task.manual_fields.split(","))) | {"delivery_status"}
    return {"delivery_status": state, "manual_fields": ",".join(sorted(manual))}


def transition(service, db, task, event, reason, state):
    prior = encode({"delivery_status": task.delivery_status})
    cursor = db.execute(
        """INSERT OR IGNORE INTO delivery_events(task_id,event_id,state,reason,created_at,prior)
                         VALUES(?,?,?,?,?,?)""",
        (task.task_uuid, event, state, reason, now(), prior),
    )
    if not cursor.rowcount:
        return task
    changes = {} if state == "candidate" else {"delivery_status": state}
    if event is None:
        changes = manual_delivery(task, state)
    return service.update(
        db, task, "wechat" if event else "user", "delivery-" + state, changes, {"delivery": cursor.lastrowid}
    )


def observe(service, db, sid, events):
    source = db.execute("SELECT provider FROM sources WHERE source_id=?", (sid,)).fetchone()
    if not source or source[0] != "wechat":
        return
    for eid in events:
        row = db.execute(
            """SELECT m.*,i.reply_id,i.payload FROM source_events m JOIN message_info i USING(event_id)
            WHERE m.source_id=? AND m.event_id=? AND m.is_self=1""",
            (sid, eid),
        ).fetchone()
        if not row:
            continue
        info = json.loads(row["payload"])
        text = row["body"].split("\n▎回复", 1)[0].strip()
        file_signal = any(
            f["name"] and f["size"] > 0 and not UNCERTAIN.search(f["name"]) for f in info["files"]
        )
        if not info["explicit_self"] or UNCERTAIN.search(text) or not (SIGNAL.search(text) or file_signal):
            continue
        matched = []
        if row["reply_id"]:
            matched = db.execute(
                """SELECT DISTINCT e.task_id FROM evidence e JOIN source_events m USING(event_id)
                        JOIN message_info i USING(event_id)
                        JOIN tasks t ON t.task_uuid=e.task_id
                        WHERE t.decision!='ignored' AND t.status!='cancelled'
                        AND m.source_id=? AND m.state!='held' AND i.server_id=? AND m.event_id!=? AND julianday(m.sent_at)<=julianday(?)""",
                (sid, row["reply_id"], eid, row["sent_at"]),
            ).fetchall()
            if (
                not matched
                and db.execute(
                    """SELECT 1 FROM source_events m JOIN message_info i USING(event_id)
                    WHERE m.source_id=? AND i.server_id=?""",
                    (sid, row["reply_id"]),
                ).fetchone()
            ):
                # The user replied to an unrelated, known message.
                continue
        exact = len(matched) == 1
        if not matched:
            matched = db.execute(
                """SELECT DISTINCT e.task_id FROM evidence e JOIN source_events m USING(event_id)
                WHERE m.source_id=? AND m.state!='held' AND m.event_id!=? AND julianday(m.sent_at)<=julianday(?)""",
                (sid, eid, row["sent_at"]),
            ).fetchall()
        for hit in matched:
            task = service.get(hit[0], db)
            if (
                task.delivery_status not in ("required", "pending")
                or task.status == "cancelled"
                or task.decision != "accepted"
            ):
                continue
            transition(
                service,
                db,
                task,
                eid,
                ("本人精确引用 · " + ("交付文件" if file_signal else "明确提交"))
                if exact
                else "缺少唯一引用，请确认",
                "delivered" if exact else "candidate",
            )


def decide(service, db, task, body):
    action = body.get("action")
    if task.status == "cancelled" or task.decision != "accepted":
        raise ValueError("请先接纳或恢复任务")
    row = db.execute(
        "SELECT * FROM delivery_events WHERE task_id=? AND id=?", (task.task_uuid, body.get("id"))
    ).fetchone()
    if action == "confirm" and task.delivery_status in ("required", "pending"):
        if body.get("id") is None:
            return transition(service, db, task, None, "本人手动确认", "confirmed")
        if row and row["state"] == "candidate":
            db.execute(
                "UPDATE delivery_events SET state='confirmed',prior=? WHERE id=?",
                (encode({"delivery_status": task.delivery_status}), row["id"]),
            )
            return service.update(
                db,
                task,
                "user",
                "confirm-delivery",
                manual_delivery(task, "confirmed"),
                {"delivery": row["id"]},
            )
    if action == "dismiss" and row and row["state"] == "candidate":
        db.execute("UPDATE delivery_events SET state='dismissed' WHERE id=?", (row["id"],))
        return service.update(db, task, "user", "dismiss-delivery", {}, {"delivery": row["id"]})
    if (
        action == "undo"
        and row
        and row["state"] in ("delivered", "confirmed")
        and task.delivery_status == row["state"]
    ):
        db.execute("UPDATE delivery_events SET state='revoked' WHERE id=?", (row["id"],))
        prior = manual_delivery(task, "pending" if task.status == "done" else "required")
        return service.update(db, task, "user", "revoke-delivery", prior, {"delivery": row["id"]})
    raise ValueError("当前交付记录不可操作")
