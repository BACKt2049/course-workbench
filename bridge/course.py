"""Shared transaction for v1 exports, legacy snapshots and online course observations."""

import json
from pathlib import Path
from urllib.parse import urlsplit
from .task_service import digest, encode, now

SUBMISSIONS = {"submitted", "not_submitted", "graded", "returned", "withdrawn"}


def read_export(path, service, account_key=None):
    return sync_export(json.loads(Path(path).read_text(encoding="utf-8-sig")), service, account_key)


def sync_export(data, service, account_key=None):
    if data.get("version") != 1 or not isinstance(data.get("tasks"), list):
        raise ValueError("需要课程工作台 v1 任务导出")
    account = str(data.get("accountKey") or "")
    if account_key and account_key != account:
        raise ValueError("账号范围不符")
    with service.transaction() as db:
        return apply_tasks(service, db, data["tasks"], account)


def safe_link(raw):
    value = str(raw or "")
    link = urlsplit(value)
    return value if link.scheme in ("http", "https") and link.hostname and not link.username else ""


def apply_tasks(service, db, rows, account="", *, legacy=False, campus=False):
    counts = dict(added=0, updated=0, unchanged=0, review=0)
    for row in rows:
        ref = row.get("sourceRef") or {}
        owner = str(ref.get("accountKey") or account)
        if account and owner != account:
            raise ValueError("不能混合不同账号的导出")
        kind = str(ref.get("kind") or ("exam" if row.get("type") == "考试" else "homework"))
        provider = str(ref.get("provider") or row.get("src") or "")
        cid = str(ref.get("courseId") or "")
        external = str(ref.get("homeworkId") or ref.get("externalId") or "")
        identity = (provider, owner, cid, kind, external)
        incomplete = not all(identity)
        if incomplete:
            counts["review"] += 1
            token = row.get("id") if campus else None
            identity = ("course:unverified", owner, cid, kind, digest([provider, token or row]))
        prev = service.lookup(db, identity)
        old = json.loads(prev["metadata"]) if prev else {}
        status = row.get("submissionStatus")
        if status not in SUBMISSIONS:
            status = old.get("submission_status", "unknown") if campus else "unknown"
        due = str(row.get("due") or "").strip()
        fields = dict(
            title=str(row.get("title") or "").strip(),
            detail=str(row.get("requirements") or row.get("detail") or row.get("content") or ""),
            deadline=due or old.get("deadline", ""),
            source_title=str(row.get("courseName") or "课程"),
            submission_status=status,
        )
        if campus:
            fields["starts_at"] = str(row.get("starts_at") or "")
            if not fields["detail"]:
                fields["detail"] = old.get("detail", "")
        if not fields["title"]:
            raise ValueError("课程任务缺少标题")
        attachments = []
        for item in row.get("attachments") or []:
            if not isinstance(item, dict):
                raise ValueError("附件必须包含名称和来源信息")
            attachments.append(
                dict(name=str(item.get("name") or "附件"), url="" if campus else safe_link(item.get("url")))
            )
        meta = dict(**fields, url=safe_link(row.get("url") or row.get("link")), attachments=attachments)
        if campus:
            meta.update(
                attachments=attachments or old.get("attachments", []),
                place=row.get("place", ""),
                seat=row.get("seat", ""),
                provider=provider,
                submission_evidence=row.get("submissionEvidence") or old.get("submission_evidence", ""),
            )
        version = digest(meta)
        if not prev:
            task, _ = service.create(
                db=db,
                **fields,
                source_platform="course",
                actor="course",
                source=identity,
                time_origin="course",
                timezone="Asia/Shanghai" if campus else "local",
                kind=kind,
                decision="candidate" if incomplete else "accepted",
                notes=str(row.get("note") or "") if legacy else "",
            )
            counts["added"] += 1
        else:
            task = service.get(prev["task_id"], db)
            counts["unchanged" if prev["version"] == version or legacy else "updated"] += 1
        manual = set(task.manual_fields.split(","))
        changes = {}
        if prev and prev["version"] != version and not legacy:
            changes = {k: v for k, v in fields.items() if k not in manual and v != getattr(task, k)}
            if not due:
                changes.pop("deadline", None)
        if legacy and not prev and row.get("workStatusExplicit", bool(row.get("done"))):
            work = (
                "done"
                if row.get("done") or row.get("workStatus") == "done"
                else "doing"
                if row.get("workStatus") == "in_progress"
                else "todo"
            )
            changes.update(status=work, manual_fields="status")
        elif "status" not in manual and not (legacy and prev):
            if status in ("submitted", "graded") and task.status in ("todo", "doing"):
                changes["status"] = "done"
            elif status in ("returned", "withdrawn") and task.status == "done" and old.get("automatic_done"):
                changes["status"] = "todo"
        if "delivery_status" not in manual and task.delivery_status != "none" and not (legacy and prev):
            if status in ("submitted", "graded") and task.delivery_status in ("required", "pending"):
                changes["delivery_status"] = "confirmed"
            elif status in ("returned", "withdrawn") and task.delivery_status == "confirmed":
                changes["delivery_status"] = (
                    "pending" if changes.get("status", task.status) == "done" else "required"
                )
        if changes or (prev and prev["version"] != version and not legacy):
            task = service.update(db, task, "course", "sync", changes, {"previous": old, "incoming": meta})
        if not (legacy and prev):
            meta["automatic_done"] = bool(
                task.status == "done"
                and "status" not in task.manual_fields.split(",")
                and (changes.get("status") == "done" or old.get("automatic_done"))
            )
            db.execute(
                """UPDATE task_sources SET version=?,metadata=?,last_seen=? WHERE provider=?
                AND account_key=? AND conversation=? AND kind=? AND external_id=?""",
                (version, encode(meta), now(), *identity),
            )
        if incomplete and not prev:
            db.execute(
                "INSERT OR IGNORE INTO course_reviews VALUES(?,?)", (task.task_uuid, "缺少完整平台编号")
            )
        if campus:
            for material in row.get("_materials", []):
                db.execute(
                    "INSERT OR IGNORE INTO attachments VALUES(?,?,?)",
                    (task.task_uuid, material["name"], material["digest"]),
                )
                if db.execute("SELECT changes()").fetchone()[0]:
                    task = service.update(db, task, "course", "attach", {}, material)
                if material.get("id"):
                    db.execute(
                        "INSERT OR REPLACE INTO course_materials VALUES(?,?,?)",
                        (task.task_uuid, material["id"], material["digest"]),
                    )
    return counts
