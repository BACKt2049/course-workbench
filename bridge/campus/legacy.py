"""Read the selected Course Workbench data folder. Never import its browser state."""

import json
import os
from pathlib import Path

from ..migration import backup_db
from ..task_service import Conflict, digest, uid
from ..task_workspace import inside, file_hash
from .model import apply_snapshot, save_material, URL, normalize_time


def selected_root():
    base = Path(os.getenv("LOCALAPPDATA") or Path.home() / "AppData/Local") / "课程工作台"
    if os.environ.get("WB_DATA"):
        return Path(os.environ["WB_DATA"]).expanduser()
    prefs = base / "app-settings.json"
    if prefs.is_file():
        config = json.loads(prefs.read_text(encoding="utf-8-sig"))
        if config.get("setupComplete") and config.get("dataDir"):
            return Path(config["dataDir"]).expanduser()
    return base


def read(root=None):
    root = Path(root) if root else selected_root()
    folder = inside(root, "data")
    records = {}
    for name in ("latest", "workspace"):
        path = inside(folder, name + ".json")
        if path.is_file():
            records[name] = json.loads(path.read_text(encoding="utf-8-sig"))
    if not records:
        raise ValueError("未找到课程工作台数据，请检查数据文件夹")
    view = records.get("workspace", {})
    latest = records.get("latest", {})
    deleted = {i.get("id") for i in view.get("deletedTasks", [])}

    def key(row):
        ref = row.get("sourceRef") or {}
        return (ref.get("accountKey", ""), row.get("id") or digest(ref if ref.get("homeworkId") else row))

    tasks = {}
    for source in (latest, view):
        for item in source.get("ddl", []):
            if str(item.get("id", "")).startswith("demo_") or item.get("id") in deleted:
                continue
            old = tasks.get(key(item), {})
            tasks[key(item)] = {**old, **item}
    data = {
        k: [x for x in view.get(k, latest.get(k, [])) if not str(x.get("id", "")).startswith("demo_")]
        for k in ("courses", "exams", "progress")
    }
    data["termStart"] = view.get("settings", {}).get("termStart", "")
    data["ddl"] = list(tasks.values())
    files = {}
    review = done = links = 0
    for row in data["ddl"]:
        ref = row.get("sourceRef") or {}
        review += int(
            not all(
                [ref.get("accountKey"), ref.get("courseId"), ref.get("homeworkId") or ref.get("externalId")]
            )
        )
        done += int(bool(row.get("done")))
        row["link"] = URL.get(row.get("src"), "")
        row["url"] = ""
        row["due"] = normalize_time(row.get("due"))
        for a in row.get("attachments") or []:
            if not a.get("local"):
                continue
            links += 1
            rel = Path(a["local"])
            if not rel.parts or rel.parts[0] != "att":
                raise ValueError("附件超出原材料目录")
            path = inside(folder, rel)
            if str(rel) not in files:
                files[str(rel)] = file_hash(path) if path.is_file() else ""
    preview = dict(
        signature=digest([data, files]),
        classes=len(data["courses"]),
        exams=len(data["exams"]),
        tasks=len(tasks),
        done=done,
        progress=len(data["progress"]),
        references=links,
        files=len(files),
        missing=sum(not x for x in files.values()),
        review=review,
        termStart=data["termStart"],
    )
    return preview, data, folder, files


def preview():
    try:
        return read()[0]
    except (ValueError, OSError, TypeError, AttributeError, KeyError, OverflowError):
        return {"error": "未找到可用的旧工作台数据，请检查原项目的数据目录。"}


def migrate(service, db, signature, root=None):
    report, data, folder, files = read(root)
    if report["signature"] != signature:
        raise Conflict()
    if db.execute("SELECT imported FROM campus_settings").fetchone()[0] == signature:
        return {"already": True, "report": report}
    destination = service.store.db_path
    backup_db(destination, destination.parent / "backups" / ("before-course-" + uid() + ".db"))
    for task in data["ddl"]:
        task["_materials"] = []
        for a in task.get("attachments") or []:
            rel = Path(a["local"]) if a.get("local") else None
            if rel and files.get(str(rel)):
                path = inside(folder, rel)
                mat = save_material(destination.parent, a.get("name") or path.name, path.read_bytes())
                if mat["digest"] != files[str(rel)]:
                    raise Conflict()
                task["_materials"].append(mat)
    progress = data.pop("progress")
    result = apply_snapshot(service, db, data, "tju", "school", legacy=True)
    accounts = {
        (x.get("sourceRef") or {}).get("accountKey") for x in data["ddl"] if x.get("src") == "zhs"
    } - {None, ""}
    account = next(iter(accounts)) if len(accounts) == 1 else "legacy"
    apply_snapshot(service, db, {"progress": progress}, "zhs", account, legacy=True)
    db.execute("UPDATE campus_settings SET imported=?", (signature,))
    return {"report": report, "counts": result}
