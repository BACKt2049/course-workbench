"""The paired phone receives only timetable and course summaries."""

from collections import defaultdict
from datetime import date, timedelta
from difflib import SequenceMatcher
import json
import re
from ..task_time import intent_conflict
from . import legacy, model
from .connections import sessions


def compact(text):
    return re.sub(r"[\W_]+|提交|请于|完成|上传|作业要求", "", text.lower())


def course_groups(slots, progress, tasks):
    """Unambiguous display links only. Keep raw course names and platform identities."""
    by_base = {}
    exact = {s["name"] for s in slots}

    def base(name):
        title = re.sub(r"\s+", "", name.casefold())
        title = re.sub(r"[-_]\d{3,}$", "", title)
        return re.sub(r"[（(](?!上[）)]|下[）)]|[ivx一二三四五]+[）)])[^(（)]{2,24}[）)]$", "", title)

    for name in exact:
        by_base.setdefault(base(name), set()).add(name)
    for rows, key in ((progress, "name"), (tasks, "source_title")):
        for entry in rows:
            name = entry[key] or "未归类课程"
            options = by_base.get(base(name), set())
            entry["courseGroup"] = next(iter(options)) if name not in exact and len(options) == 1 else name


def load_course_details(db, rows):
    """Load local-only counts and filenames for the same list shown on Today."""
    items = {row["task_uuid"]: row for row in rows}
    ids = list(items)
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        marks = ",".join("?" for _ in chunk)
        for task_id, name in db.execute(
            f"SELECT task_id, name FROM attachments WHERE task_id IN ({marks})", chunk
        ):
            items[task_id]["attachments"].append(name)
        for field, table in (("artifacts", "artifacts"), ("chat", "evidence")):
            for task_id, count in db.execute(
                f"SELECT task_id, count(*) FROM {table} WHERE task_id IN ({marks}) GROUP BY task_id", chunk
            ):
                items[task_id][field] = count


def suggestions(db, rows):
    if not rows:
        return []
    # A shared WeChat account is required for weak matches. A course may
    # already carry a WeChat source after an explicit manual link.
    accounts = defaultdict(set)
    for task_id, account in db.execute("""SELECT task_id, account_key FROM task_sources
            WHERE provider='wechat' AND account_key NOT IN ('', 'legacy', 'default')"""):
        accounts[task_id].add(account)
    exact = defaultdict(dict)
    by_account = defaultdict(dict)
    for chat in db.execute("""SELECT task_uuid,revision,title,source_title,deadline FROM tasks
            WHERE source_platform='wechat' AND decision!='ignored' AND status NOT IN ('done','cancelled')"""):
        uid = chat["task_uuid"]
        exact[chat["source_title"], chat["title"]][uid] = chat
        for account in accounts[uid]:
            by_account[account][uid] = chat

    pairs = []
    for item in rows:
        if item["status"] == "done":
            continue
        title = compact(item["title"])
        group = item.get("courseGroup") or item["source_title"]
        name = compact(group).split("课序号")[0]
        if len(title) < 2:
            continue
        # Exact course and title equality offers a manual association only.
        candidates = dict(exact.get((group, item["title"]), {})) if group and len(title) >= 4 else {}
        for account in accounts[item["task_uuid"]]:
            candidates.update(by_account[account])
        for chat in candidates.values():
            if intent_conflict(item["title"], chat["title"]) or (
                item["deadline"] and chat["deadline"] and item["deadline"][:10] != chat["deadline"][:10]
            ):
                continue
            other = compact(chat["title"])
            course = name and name in (other + compact(chat["source_title"]))
            due = bool(item["deadline"] and item["deadline"][:10] == chat["deadline"][:10])
            if (title == other and len(title) >= 4) or (
                (course or due) and (title in other or SequenceMatcher(None, title, other).ratio() >= 0.61)
            ):
                pairs.append({"course": item["task_uuid"], "chat": dict(chat)})
    return pairs


def read(service, local, route, qs):
    if local and route == ["status"]:
        return {"platforms": sessions(service).status()}
    if local and route == ["preview"]:
        with service.store._connect() as db:
            revision = db.execute("SELECT revision FROM campus_settings").fetchone()[0]
        return {"preview": legacy.preview(), "revision": revision}
    if route != ["overview"]:
        raise KeyError(route)
    today = model.clock().date()
    first = date.fromisoformat(qs["from"][0]) if qs.get("from") else today - timedelta(days=today.weekday())
    last = date.fromisoformat(qs["to"][0]) if qs.get("to") else first + timedelta(days=6)
    if not 0 <= (last - first).days <= 62:
        raise ValueError("日期范围过大")
    with service.store._connect() as db:
        db.execute("BEGIN")
        result = model.summary(db, first, last)
        result["slots"] = model.get_slots(db)
        result["progress"] = [
            dict(r) for r in db.execute("SELECT name,percent FROM course_progress ORDER BY name")
        ]
        tasks = []
        archived_exams = 0
        for row in db.execute("""SELECT t.*,a.provider,a.metadata,r.reason FROM tasks t
            LEFT JOIN task_sources a ON a.task_id=t.task_uuid AND a.provider!='wechat'
            LEFT JOIN course_reviews r ON r.task_id=t.task_uuid
            WHERE t.source_platform='course'
              AND (t.kind='exam' OR (t.decision!='ignored' AND t.status!='cancelled'))
            GROUP BY t.task_uuid ORDER BY coalesce(nullif(t.starts_at,''),nullif(t.deadline,''),'9999')"""):
            if row["decision"] == "ignored" or row["status"] == "cancelled":
                archived_exams += 1
                continue
            meta = json.loads(row["metadata"] or "{}")
            item = {
                k: row[k]
                for k in (
                    "task_uuid",
                    "title",
                    "source_title",
                    "status",
                    "deadline",
                    "starts_at",
                    "kind",
                    "delivery_status",
                    "submission_status",
                    "decision",
                    "revision",
                )
            }
            item.update(place=meta.get("place", ""), provider=meta.get("provider", row["provider"]))
            if local:
                if row["provider"] == "manual-exam":
                    item["notes"] = row["notes"]
                item.update(
                    seat=meta.get("seat", ""),
                    review=row["reason"],
                    attachments=[],
                    artifacts=0,
                    chat=0,
                )
            else:
                item = public_task_values(item)
            tasks.append(item)
        course_groups(result["slots"], result["progress"], tasks)
        result["courseTasks"] = tasks
        if local:
            result["archivedExams"] = archived_exams
            load_course_details(db, tasks)
            result["matches"] = suggestions(db, tasks)
            result["imported"] = bool(db.execute("SELECT imported FROM campus_settings").fetchone()[0])
        else:
            for slot in [*result["events"], *result["slots"], result.get("current"), result.get("next")]:
                if slot:
                    slot.pop("note", None)
            result = public_task_values(result)
        return result


def public_task_values(value):
    if isinstance(value, dict):
        return {k: public_task_values(v) for k, v in value.items()}
    if isinstance(value, list):
        return [public_task_values(v) for v in value]
    if isinstance(value, str) and re.search(
        r"(?i)[a-z]:[\\/]|\\\\|/(home|users|var|tmp|mnt)/|Bearer\s+\S+|https?://", value
    ):
        return "（仅本机显示）"
    return value


def write(service, route, body, rev, key):
    if len(route) == 2 and route[0] in model.SITES:
        return sessions(service).start(route[0], route[1], key)

    def commit(db):
        if route == ["exam"]:
            return model.save_exam(service, db, body, rev)
        if route == ["import"]:
            if not db.execute("SELECT 1 FROM campus_settings WHERE revision=?", (rev,)).fetchone():
                from ..task_service import Conflict

                raise Conflict()
            return legacy.migrate(service, db, body["signature"])
        if route == ["merge"]:
            course = service.get(body["task"], db, rev)
            other = service.get(body["other"], db, body["other_revision"])
            if (
                course.source_platform != "course"
                or other.source_platform != "wechat"
                or other.decision == "ignored"
                or other.status in ("cancelled", "done")
            ):
                raise ValueError()
            merged = service.change(course.id, "merge", body, expected=rev, db=db)
            return {"task_uuid": merged.task_uuid}
        if len(route) == 1:
            return model.configure(db, route[0], body, rev)
        raise KeyError()

    return service.command(key, ["campus", route, rev, body], commit)
