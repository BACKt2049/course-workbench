"""Portable task data snapshot; restoration always targets a fresh directory."""

import json
from pathlib import Path
import shutil
import sqlite3
from contextlib import closing

from .migration import backup_db, verify, VERSION
from .task_service import encode, now
from .task_workspace import TaskContextBuilder, file_hash, inside

FOLDERS = ("workspaces", "materials", "bundles", "results")


def inventory(root, directories=None):
    files = {}
    for name in FOLDERS:
        folder = inside(root, name)
        if folder.exists():
            for item in folder.rglob("*"):
                rel = item.relative_to(root)
                if inside(root, rel).is_file():
                    files[rel.as_posix()] = file_hash(item)
                elif directories is not None and name == "workspaces" and item.is_dir():
                    directories.append(rel.as_posix())
    return files


def backup(path, target):
    path, target = Path(path).resolve(), Path(target).resolve()
    if any(target.is_relative_to(path.parent / f) for f in FOLDERS):
        raise ValueError("备份目录位于任务材料内")
    target.mkdir(parents=True, exist_ok=False)
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=15)) as db:
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version > VERSION:
            raise ValueError("需要更新客户端")
        if (
            version
            and db.execute("SELECT 1 FROM action_runs WHERE status IN ('queued','running')").fetchone()
        ):
            raise ValueError("请等待正在运行的任务结束")
        backup_db(path, target / "inbox.db")
        with closing(sqlite3.connect(target / "inbox.db")) as copy:
            if version:
                copy.execute("DELETE FROM devices")
                copy.commit()
                copy.execute("VACUUM")
            counts = dict(copy.execute("SELECT status,count(*) FROM tasks GROUP BY status"))
        directories = []
        files = inventory(path.parent, directories)
        for rel in directories:
            inside(target, rel).mkdir(parents=True, exist_ok=True)
        for rel, checksum in files.items():
            to = inside(target, rel)
            to.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(inside(path.parent, rel), to)
            if file_hash(to) != checksum:
                raise ValueError("备份时文件已变化")
        if files != inventory(path.parent):
            raise ValueError("备份时工作区被修改")
        files["inbox.db"] = file_hash(target / "inbox.db")
        manifest = dict(version=version, created=now(), statuses=counts, files=files, directories=directories)
        (target / "backup.json").write_text(encode(manifest), encoding="utf-8")
        return {"counts": counts, "version": version, "files": len(files)}


def restore(source, target):
    from .storage import InboxStore

    source, target = Path(source).resolve(), Path(target).resolve()
    meta = json.loads((source / "backup.json").read_text(encoding="utf-8"))
    if meta["version"] > VERSION or "inbox.db" not in meta["files"]:
        raise ValueError("不支持此备份版本")
    target.mkdir(parents=True, exist_ok=False)
    for rel in meta.get("directories", []):
        if not rel.startswith("workspaces/"):
            raise ValueError("不支持的工作区目录")
        inside(target, rel).mkdir(parents=True, exist_ok=True)
    for rel, checksum in meta["files"].items():
        if rel != "inbox.db" and Path(rel).parts[0] not in FOLDERS:
            raise ValueError("不支持的文件类型")
        src, dst = inside(source, rel), inside(target, rel)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        if file_hash(dst) != checksum:
            raise ValueError("文件哈希校验失败")
    store = InboxStore(target / "inbox.db")
    with store._connect() as db:
        verify(db)
        counts = dict(db.execute("SELECT status,count(*) FROM tasks GROUP BY status"))
        if counts != meta["statuses"]:
            raise ValueError("状态数量不一致")
        builder = TaskContextBuilder(store.service)
        for task, rel, checksum in db.execute("SELECT task_id,path,digest FROM artifacts WHERE verification!='missing'"):
            if file_hash(inside(builder.folder(task, db), rel)) != checksum:
                raise ValueError("成果校验失败")
        for row in db.execute("SELECT DISTINCT digest FROM attachments"):
            if file_hash(inside(target, "materials/" + row[0])) != row[0]:
                raise ValueError("附件校验失败")
        return {"counts": counts, "version": VERSION, "verified": True}
