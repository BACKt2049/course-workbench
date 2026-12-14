"""Local personal organization and user decisions, in the task transaction."""

import os
import re
import sqlite3
from pathlib import PureWindowsPath
from urllib.parse import urlsplit

from .task_service import Conflict, uid


def folder_name(name):
    if (
        not isinstance(name, str)
        or not name
        or len(name) > 80
        or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
        or name != name.strip(" .")
        or (
            os.path.isreserved(name)
            if hasattr(os.path, "isreserved")
            else PureWindowsPath(name).is_reserved()
        )
    ):
        raise ValueError("归档目录须为有效的单层文件夹名")
    return name


def save_role(db, rid, revision, fields):
    row = db.execute("SELECT * FROM roles WHERE role_id=?", (rid,)).fetchone()
    if (rid and not row) or (row["revision"] if row else 0) != revision:
        raise Conflict()
    if set(fields) - {"name", "color", "icon", "folder"}:
        raise ValueError("不支持该身份字段")
    values = {**(dict(row) if row else {"color": "#165794", "icon": "人"}), **fields}
    name = values.get("name", "").strip()
    color, icon = values["color"], values["icon"].strip()
    if not name or len(name) > 40 or not re.fullmatch("#[0-9a-fA-F]{6}", color) or not 1 <= len(icon) <= 8:
        raise ValueError("请检查名称、颜色和图标")
    folder = folder_name(values.get("folder", name))
    rid = rid or uid()
    try:
        db.execute(
            """INSERT INTO roles VALUES(?,?,?,?,?,?)
                   ON CONFLICT(role_id) DO UPDATE SET name=excluded.name,color=excluded.color,
                   icon=excluded.icon,folder=excluded.folder,revision=excluded.revision""",
            (rid, name, color, icon, folder, revision + 1),
        )
    except sqlite3.IntegrityError as exc:
        raise ValueError("身份名称已存在") from exc
    return dict(db.execute("SELECT * FROM roles WHERE role_id=?", (rid,)).fetchone())


def assign(db, kind, ref, roles):
    if kind not in ("task", "source") or not isinstance(roles, list) or any(type(r) is not str for r in roles):
        raise ValueError("需要身份列表")
    roles = sorted(set(roles))
    valid = {r[0] for r in db.execute("SELECT role_id FROM roles")}
    if not set(roles) <= valid:
        raise ValueError("身份不存在")
    db.execute(f"DELETE FROM {kind}_roles WHERE {kind}_id=?", (ref,))
    db.executemany(f"INSERT INTO {kind}_roles VALUES(?,?)", [(ref, r) for r in roles])
    return roles


def details_batch(db, task_uuids):
    result = {tid: dict(roles=[], exam_review=None, primary_role="") for tid in task_uuids}
    ids = list(result)
    for offset in range(0, len(ids), 500):
        chunk = ids[offset:offset + 500]
        marks = ",".join("?" for _ in chunk)
        for tid, role in db.execute(
            f"SELECT task_id, role_id FROM task_roles WHERE task_id IN ({marks}) ORDER BY task_id, role_id",
            chunk,
        ):
            result[tid]["roles"].append(role)
        # Reuse numbered parameters for both ends of the relationship.
        refs = ",".join(f"?{n+1}" for n in range(len(chunk)))
        for exam, review in db.execute(
            f"SELECT exam, review FROM exam_reviews WHERE exam IN ({refs}) OR review IN ({refs})",
            chunk,
        ):
            for tid in (exam, review):
                if tid in result and (tid == exam or result[tid]["exam_review"] is None):
                    result[tid]["exam_review"] = dict(exam=exam, review=review)
        for tid, role in db.execute(
            f"SELECT task_id, role_id FROM handoff_dirs WHERE task_id IN ({marks})", chunk
        ):
            if role in result[tid]["roles"]:
                result[tid]["primary_role"] = role
    return result


def details(db, tid):
    roles = [
        r[0] for r in db.execute("SELECT role_id FROM task_roles WHERE task_id=? ORDER BY role_id", (tid,))
    ]
    exam = db.execute("SELECT exam,review FROM exam_reviews WHERE exam=? OR review=?", (tid, tid)).fetchone()
    primary = db.execute("SELECT role_id FROM handoff_dirs WHERE task_id=?", (tid,)).fetchone()
    return dict(
        roles=roles,
        exam_review=dict(exam) if exam else None,
        primary_role=primary[0] if primary and primary[0] in roles else "",
    )


def change(service, db, task, action, body):
    tid = task.task_uuid
    if action == "roles":
        before = details(db, tid)["roles"]
        after = assign(db, "task", tid, body["roles"])
        if before == after:
            return task
        return service.update(db, task, "user", "roles", {}, dict(old_roles=before, roles=after))
    if action == "delivery":
        required = body["required"]
        if type(required) is not bool or task.delivery_status in ("delivered", "confirmed"):
            raise ValueError("请先撤销已交付记录")
        changes = {"delivery_status": "required" if required else "none"}
        if required and task.status == "done":
            changes.update(delivery_status="pending")
        changes["manual_fields"] = ",".join(
            sorted(set(filter(None, task.manual_fields.split(","))) | {"delivery_status"})
        )
        return service.update(db, task, "user", "delivery", changes)
    if action == "exam-review":
        if task.kind != "exam":
            raise ValueError("仅考试能创建复习任务")
        if details(db, tid)["exam_review"]:
            return task
        child, _ = service.create(
            db=db,
            title=body.get("title") or "复习 · " + task.title,
            scheduled_date=body.get("scheduled_date", ""),
            kind="review",
            source_platform="manual",
            timezone="Asia/Shanghai",
        )
        assign(db, "task", child.task_uuid, details(db, tid)["roles"] or ["student"])
        db.execute("INSERT INTO exam_reviews VALUES(?,?)", (tid, child.task_uuid))
        return service.update(db, task, "user", "exam-review", {}, dict(review=child.task_uuid))
    raise ValueError("未知操作")


def import_zhihu(service, db, body):
    link = body["url"].strip()
    url = urlsplit(link)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username
        or not (url.hostname == "zhihu.com" or url.hostname.endswith(".zhihu.com"))
    ):
        raise ValueError("请输入知乎 HTTPS 链接")
    return service.create(
        db=db,
        title=body["title"],
        source_platform="zhihu",
        source_title="知乎",
        detail=link + "\n" + body.get("excerpt", ""),
        notes=body.get("notes", ""),
        deadline=body.get("deadline", ""),
        initiator="自己",
    )[0]


def link_evidence(service, db, task, body):
    """Explicitly associate a historical task with a retained, selected message."""
    from .providers import source_allowed
    from .extraction import bind
    from .message_info import link_files

    if body.get("confirm") is not True:
        raise ValueError("请先核对并确认原消息")
    sid = body["source_id"]
    if not source_allowed(db, sid):
        raise PermissionError("未授权会话")
    row = db.execute(
        """SELECT m.*,s.provider,s.account_key,s.talker FROM source_events m
        JOIN sources s USING(source_id) WHERE m.source_id=? AND m.event_id=? AND m.body!='' AND m.state!='held'
        AND coalesce(json_extract(s.policy,'$.retain_days'),30)>0""",
        (sid, body["event_id"]),
    ).fetchone()
    if not row or task.source_platform not in ("manual", row["provider"]):
        raise ValueError("原消息不可用或平台不符")
    tid = task.task_uuid
    source = (row["provider"], row["account_key"], row["talker"], "confirmed", tid + ":" + row["event_id"])
    if service.lookup(db, source):
        return task
    if db.execute(
        """SELECT 1 FROM task_sources WHERE task_id=? AND provider=? AND
                    account_key NOT IN (?,'legacy','default')""",
        (tid, row["provider"], row["account_key"]),
    ).fetchone():
        raise ValueError("不能跨账号关联消息")
    if db.execute("SELECT 1 FROM evidence WHERE task_id=? AND event_id=?", (tid, row["event_id"])).fetchone():
        return task
    service.add_source(db, tid, source)
    bind(db, task, [(row["event_id"], row["body"])], sid)
    link_files(db, tid)
    changes = {}
    if not task.initiator and "initiator" not in task.manual_fields:
        changes["initiator"] = "自己" if row["is_self"] else row["sender"]
    return service.update(db, task, "user", "link-evidence", changes, {"event_id": row["event_id"]})
