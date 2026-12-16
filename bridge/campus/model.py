"""Local campus data. School wall times are always in Asia/Shanghai."""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
import json
import re
from hashlib import sha256
from ..task_service import encode, digest, uid, now, Conflict, validate
from ..task_workspace import inside, file_hash
from ..course import apply_tasks

ZONE = ZoneInfo("Asia/Shanghai")
SITES = {"tju": "天津大学教务", "zhs": "知到 · 智慧树"}
URL = {
    "tju": "https://classes.tju.edu.cn/eams/homeExt.action",
    "zhs": "https://onlineweb.zhihuishu.com/onlinestuh5",
}


def clock():
    return datetime.now(ZONE).replace(tzinfo=None)


def save_material(root, name, content, remote=""):
    name = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "_", str(name or "附件")).strip(". ")[:145] or "附件"
    key = sha256(content).hexdigest()
    dest = inside(root, "materials/" + key)
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(uid() + ".tmp")
        try:
            tmp.write_bytes(content)
            tmp.replace(dest)
        finally:
            tmp.unlink(missing_ok=True)
    if file_hash(dest) != key:
        raise ValueError("材料校验不通过")
    return dict(name=name, digest=key, id=str(remote or ""))


def weeks(value):
    if not value.strip():
        return set(range(1, 31))
    result = set()
    for item in re.split("[,，、;；\\s]+", value.strip()):
        found = re.fullmatch(r"(\d{1,2})(?:[-~至—－](\d{1,2}))?", item)
        if not found:
            raise ValueError("请填写周次，例如 1-8,10-16")
        start = int(found[1])
        end = int(found[2] or start)
        if not 1 <= start <= end <= 53:
            raise ValueError("周次范围无效")
        result.update(range(start, end + 1))
    return result


def clean_slot(raw):
    slot = {
        k: str(raw.get(k) or "").strip()[:180]
        for k in ("name", "category", "start", "end", "teacher", "room", "weeks", "parity", "note")
    }
    slot["parity"] = slot["parity"] or "每周"
    slot["weekday"] = int(raw["weekday"])
    if (
        not slot["name"]
        or slot["weekday"] not in range(1, 8)
        or slot["parity"] not in ("每周", "单周", "双周")
    ):
        raise ValueError("请检查课名、星期和单双周")
    for field in ("start", "end"):
        slot[field] = datetime.strptime(slot[field], "%H:%M").strftime("%H:%M")
    if slot["end"] <= slot["start"]:
        raise ValueError("下课时间应晚于上课时间")
    weeks(slot["weeks"])
    return slot


def term(value):
    d = date.fromisoformat(value)
    return (d - timedelta(days=d.weekday())).isoformat()


def configure(db, action, body, rev):
    if not db.execute("SELECT id FROM campus_settings WHERE revision=?", (rev,)).fetchone():
        raise Conflict()
    if action == "term":
        db.execute("UPDATE campus_settings SET term_start=?", (term(body["date"]),))
    elif action == "review":
        tid = body["task"]
        db.execute("DELETE FROM course_reviews WHERE task_id=?", (tid,))
    elif action == "slot":
        key = body.get("slot_id")
        if key:
            existing = db.execute("SELECT * FROM course_slots WHERE slot_id=?", (key,)).fetchone()
            if not existing:
                raise KeyError(key)
            if body.get("remove"):
                db.execute(
                    "UPDATE course_slots SET manual=? WHERE slot_id=?", (encode({"hidden": True}), key)
                )
            else:
                original = json.loads(existing["payload"])
                values = clean_slot(body)
                override = {k: v for k, v in values.items() if original.get(k) != v}
                db.execute("UPDATE course_slots SET manual=? WHERE slot_id=?", (encode(override), key))
        else:
            db.execute(
                "INSERT INTO course_slots(slot_id,provider,account,payload) VALUES(?,'manual','local',?)",
                (uid(), encode(clean_slot(body))),
            )
    else:
        raise KeyError(action)
    db.execute("UPDATE campus_settings SET revision=revision+1")
    return {"revision": rev + 1}


def normalize_time(raw):
    if not raw:
        return ""
    if str(raw).isdigit() and len(str(raw)) in (10, 13):
        d = datetime.fromtimestamp(int(raw) / (1000 if len(str(raw)) == 13 else 1), ZONE)
    else:
        d = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if len(str(raw)) == 10:
            return d.date().isoformat()
        if d.tzinfo:
            d = d.astimezone(ZONE)
    return d.strftime("%Y-%m-%d %H:%M")


def save_exam(service, db, body, rev):
    limits = {"title": 180, "course": 180, "date": 10, "time": 5, "place": 180,
              "seat": 40, "notes": 4000, "task_uuid": 36}
    if body.keys() - limits.keys() or any(
        not isinstance(v, str) or len(v) > limits[k] for k, v in body.items()
    ):
        raise ValueError("请检查考试字段和长度")
    fields = {k: body.get(k, "").strip() for k in limits}
    day, at = fields["date"], fields["time"]
    if not fields["title"]:
        raise ValueError("请填写考试名称")
    if not re.fullmatch(r"\d{4}-\d\d-\d\d", day) or (at and not re.fullmatch(r"\d\d:\d\d", at)):
        raise ValueError("请检查考试日期和时间")
    try:
        start = normalize_time(day + (" " + at if at else ""))
    except ValueError:
        raise ValueError("请检查考试日期和时间") from None
    values = validate(dict(title=fields["title"], starts_at=start, notes=fields["notes"]))
    values["source_title"] = fields["course"] or "手动考试"
    location = dict(place=fields["place"], seat=fields["seat"])
    ref = fields["task_uuid"]
    if ref:
        task = service.get(ref, db, rev)
        src = db.execute("""SELECT metadata FROM task_sources WHERE task_id=? AND provider='manual-exam'
                            AND account_key='local' AND kind='exam'""", (task.task_uuid,)).fetchone()
        if not src or task.kind != "exam" or task.decision == "ignored" or task.status == "cancelled":
            raise ValueError("只能修改手动添加的有效考试")
        previous = json.loads(src["metadata"])
        changes = {k: v for k, v in values.items() if v != getattr(task, k)}
        if changes or location != previous:
            changes["manual_fields"] = ",".join(sorted(set(filter(None, task.manual_fields.split(","))) | set(changes)))
            task = service.update(db, task, "user", "exam-edit", changes,
                                  {"previous_location": previous, "location": location})
    else:
        if rev != 0:
            raise Conflict()
        task, _ = service.create(db=db, **values, source_platform="course", kind="exam",
                                 source=("manual-exam", "local", "personal", "exam", uid()),
                                 timezone="Asia/Shanghai", initiator="自己")
    db.execute("""UPDATE task_sources SET metadata=?, version=?, last_seen=?
                  WHERE task_id=? AND provider='manual-exam' AND account_key='local' AND kind='exam'""",
               (encode(location), digest(location), now(), task.task_uuid))
    return {"task_uuid": task.task_uuid, "revision": task.revision}


def exam_task(exam, account, semester):
    name = exam["courseName"]
    cid = str(exam.get("courseId") or name)
    batch = exam.get("batch") or exam.get("type") or "考试"
    external = exam.get("externalId") or digest([semester, cid, batch])
    return dict(
        title=name + " · " + (exam.get("type") or "考试"),
        courseName=name,
        type="考试",
        starts_at=normalize_time(exam["time"]),
        place=exam.get("place", ""),
        seat=exam.get("seat", ""),
        detail=" · ".join(str(x) for x in [exam.get("place"), exam.get("note")] if x),
        link=URL["tju"],
        sourceRef=dict(provider="tju", accountKey=account, courseId=cid, kind="exam", externalId=external),
    )


def exam_rows(db, exams, account):
    """Use the old term key for a single exam, distinguish coexisting sittings."""
    if not exams:
        return []
    groups, explicit = {}, {}
    for exam in exams:
        when = date.fromisoformat(exam["time"][:10])
        season = when.year * 2 + (1 if 8 <= when.month else -1 if when.month < 2 else 0)
        row = exam_task(exam, account, season)
        ref = row["sourceRef"]
        key = (ref["courseId"], ref["externalId"])
        if exam.get("externalId"):
            explicit[key] = row
        else:
            groups.setdefault(key, {})[row["starts_at"], row["title"]] = row
    previous = {}
    for cid, external, raw in db.execute(
        """SELECT conversation,external_id,metadata FROM task_sources
           WHERE provider='tju' AND account_key=? AND kind='exam'""", (account,)
    ):
        key = (cid, external.partition(":sitting:")[0])
        if key in groups:
            meta = json.loads(raw)
            previous.setdefault(key, {})[(meta.get("starts_at"), meta.get("title"))] = external
    rows = list(explicit.values())
    for key, entries in groups.items():
        base = key[1]
        old = previous.get(key, {})
        # Match unchanged dates first, even when the school changes row order.
        # One remaining pair is a reschedule. Never collapse multiple sittings.
        missing = sorted(entries.keys() - old.keys())
        free = sorted(old[k] for k in old.keys() - entries.keys())
        ids = {k: old[k] for k in entries.keys() & old.keys()}
        if len(missing) == len(free) == 1:
            ids[missing.pop()] = free[0]
        if missing and base not in old.values():
            ids[missing.pop(0)] = base
        for k in missing:
            ids[k] = base + ":sitting:" + uid()
        for k, row in entries.items():
            row["sourceRef"]["externalId"] = ids[k]
            rows.append(row)
    return rows


def apply_snapshot(service, db, data, provider, account, *, legacy=False):
    """Commit an independent provider observation without clearing unrelated data."""
    settings = db.execute("SELECT * FROM campus_settings").fetchone()
    start = settings["term_start"]
    if not start and data.get("termStart"):
        start = term(data["termStart"])
        db.execute("UPDATE campus_settings SET term_start=?", (start,))
    if data.get("courses") and not legacy and data.get("complete"):
        db.execute("UPDATE course_slots SET active=0 WHERE provider=? AND account=?", (provider, account))
    seen = set()
    for raw in data.get("courses", []):
        item = clean_slot(raw)
        source = "manual" if legacy and raw.get("src") != "tju" else provider
        code = raw.get("id") or digest([item[k] for k in ("weekday", "name", "start", "weeks", "parity")])
        key = digest([source, account, code])
        if key in seen:
            key = digest([key, item])
        seen.add(key)
        db.execute(
            """INSERT INTO course_slots(slot_id,provider,account,payload) VALUES(?,?,?,?)
            ON CONFLICT(slot_id) DO UPDATE SET payload=excluded.payload,active=1""",
            (key, source, account, encode(item)),
        )
    for record in data.get("progress", []):
        name = str(record.get("courseName") or "").strip()
        if not name or record.get("percent") is None:
            continue
        key = record.get("courseId") or digest(name)
        db.execute(
            """INSERT OR REPLACE INTO course_progress VALUES(?,?,?,?,?,?)""",
            (provider, account, key, name, min(100, max(0, float(record["percent"]))), now()),
        )
    rows = list(data.get("ddl", []))
    sittings = exam_rows(db, data.get("exams", []), account)
    rows.extend(sittings)
    result = apply_tasks(service, db, rows, legacy=legacy, campus=True)
    result.update(classes=len(seen), progress=len(data.get("progress", [])), exams=len(sittings))
    db.execute("UPDATE campus_settings SET revision=revision+1")
    return result


def occur(slots, start, first, last):
    if not start:
        return []
    anchor = date.fromisoformat(start)
    rows = []
    for slot in slots:
        for w in weeks(slot["weeks"]):
            if (slot["parity"] == "单周" and not w % 2) or (slot["parity"] == "双周" and w % 2):
                continue
            day = anchor + timedelta(weeks=w - 1, days=slot["weekday"] - 1)
            if first <= day <= last:
                rows.append(dict(slot, day=day.isoformat(), week=w))
    rows.sort(key=lambda i: (i["day"], i["start"], i["end"]))
    for i, x in enumerate(rows):
        for y in rows[i + 1 :]:
            if x["day"] != y["day"] or x["end"] <= y["start"]:
                break
            x["conflict"] = y["conflict"] = True
    return rows


def get_slots(db):
    return [
        dict(data, slot_id=r["slot_id"], provider=r["provider"])
        for r in db.execute("SELECT * FROM course_slots WHERE active=1 ORDER BY rowid")
        if not (data := {**json.loads(r["payload"]), **json.loads(r["manual"])}).get("hidden")
    ]


def summary(db, first=None, last=None, instant=None):
    t = instant or clock()
    day = t.date()
    settings = db.execute("SELECT * FROM campus_settings").fetchone()
    start = settings["term_start"]
    slots = get_slots(db)
    week = (day - date.fromisoformat(start)).days // 7 + 1 if start else None
    upcoming = occur(slots, start, day, day + timedelta(weeks=6))
    current = next(
        (x for x in upcoming if x["day"] == day.isoformat() and x["start"] <= t.strftime("%H:%M") < x["end"]),
        None,
    )
    following = next(
        (x for x in upcoming if x["day"] + " " + x["start"] > t.strftime("%Y-%m-%d %H:%M")), None
    )
    exam = db.execute(
        """SELECT title,coalesce(nullif(starts_at,''),deadline) AS at,task_uuid FROM tasks
        WHERE kind='exam' AND source_platform='course' AND decision='accepted' AND status NOT IN ('cancelled','done')
        AND (length(at)=10 AND at>=? OR length(at)>10 AND replace(at,'T',' ')>=?)
        ORDER BY at LIMIT 1""",
        (day.isoformat(), t.strftime("%Y-%m-%d %H:%M")),
    ).fetchone()
    return dict(
        termStart=start,
        week=week,
        revision=settings["revision"],
        today=day.isoformat(),
        now=t.strftime("%H:%M"),
        current=current,
        next=following,
        exam=dict(exam) if exam else None,
        events=occur(slots, start, first, last) if first and last else [],
        hasSlots=bool(slots),
    )
