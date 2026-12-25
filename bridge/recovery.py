"""Portable task data snapshot; restoration always targets a fresh directory."""

import json
from pathlib import Path
import shutil
import sqlite3
from contextlib import closing, ExitStack
from tempfile import TemporaryDirectory

from .storage_paths import (
    ROOTS, read_storage_pointer, write_storage_pointer, wecom_root_history,
)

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


def _prepare_target(target, sources, install_dir, pointer_path):
    previous = read_storage_pointer(pointer_path)
    if not target.is_absolute():
        raise ValueError("请选择绝对路径")
    target = target.resolve()
    if install_dir and target.is_relative_to(install_dir.resolve()):
        raise ValueError("请选择安装目录以外的位置")
    protected = [p.resolve() for p in sources]
    if previous:
        protected.append(Path(previous["data_root"]).resolve())
    if any(target.is_relative_to(p) or p.is_relative_to(target) for p in protected):
        raise ValueError("新目录与当前数据或备份目录重叠")
    if pointer_path.resolve().is_relative_to(target):
        raise ValueError("新目录不能包含数据指针")
    target.mkdir(parents=True, exist_ok=True)
    if any(target.iterdir()):
        raise ValueError("目标目录必须为空")
    return target, previous


def _publish(target, pointer_path, previous):
    if read_storage_pointer(pointer_path) != previous:
        raise ValueError("数据目录设置已变化，请重启后重试")
    write_storage_pointer(target, pointer_path)


def _entries(root):
    try:
        root.stat()
    except FileNotFoundError:
        return

    # iterdir propagates permission errors instead of silently omitting subtrees.
    def visit(folder):
        for item in folder.iterdir():
            rel = item.relative_to(root)
            src = inside(root, rel)
            if src.is_dir():
                yield rel, None
                yield from visit(src)
            elif not src.is_file():
                raise ValueError("无法迁移特殊文件")
            elif src.name.lower() != "ipc_token.txt" and not src.name.lower().endswith(
                ("-wal", "-shm", "-journal", ".tmp", ".pid")
            ):
                yield rel, src
    yield from visit(root)


def _counts(db):
    return dict(db.execute("SELECT status,count(*) FROM tasks GROUP BY status"))


def _copy_checked(src, dst):
    checksum = file_hash(src)
    shutil.copyfile(src, dst)
    if file_hash(dst) != checksum:
        raise ValueError("迁移文件 SHA-256 校验失败")
    return checksum


def _lock_databases(roots, locks):
    counts = {}
    databases = set()
    for name in ROOTS:
        for filename in ("inbox.db", "wecom_inbox.db"):
            path = inside(roots[name], filename)
            if not path.is_file():
                continue
            db = locks.enter_context(closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)))
            db.execute("BEGIN IMMEDIATE")
            databases.add(path)
            if name == "bridge" and filename == "inbox.db":
                if db.execute("PRAGMA user_version").fetchone()[0] > VERSION:
                    raise ValueError("需要更新客户端")
                runs = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='action_runs'")
                if runs.fetchone() and db.execute(
                    "SELECT 1 FROM action_runs WHERE status IN ('queued','running')"
                ).fetchone():
                    raise ValueError("请等待正在运行的任务结束")
                counts = _counts(db)
    return databases, counts


def _transfer(roots, stage, databases, counts):
    files, sources = {}, {}
    for name, root in roots.items():
        dest = stage / name
        dest.mkdir()
        for rel, src in _entries(root):
            dst = inside(dest, rel)
            key = dst.relative_to(stage).as_posix()
            if src is None:
                dst.mkdir()
            elif src in databases:
                # A live WAL database and its consistent snapshot differ byte-for-byte.
                with TemporaryDirectory(dir=dest) as tmp:
                    snapshot = Path(tmp) / rel
                    backup_db(src, snapshot)
                    files[key] = _copy_checked(snapshot, dst)
                with closing(sqlite3.connect(dst.as_uri() + "?mode=ro&immutable=1", uri=True)) as copy:
                    verify(copy)
                    if key == "bridge/inbox.db" and counts != _counts(copy):
                        raise ValueError("任务状态数量不一致")
            elif rel in (Path("inbox.db"), Path("wecom_inbox.db")):
                raise ValueError("迁移期间新增数据库，请重新迁移")
            else:
                files[key] = _copy_checked(src, dst)
                sources[src] = files[key]
    if any(file_hash(src) != checksum for src, checksum in sources.items()) or set(files) != {
        (Path(name) / rel).as_posix()
        for name, root in roots.items() for rel, src in _entries(root) if src is not None
    }:
        raise ValueError("迁移期间源文件发生变化，请暂停写入后重试")
    manifest = dict(created=now(), files=files, statuses=counts,
                    wecom_roots=sorted(wecom_root_history(roots["wecom"])))
    (stage / "migration_manifest.json").write_text(encode(manifest), encoding="utf-8")
    return len(files)


def _promote(stage, target):
    # Only publish complete trees. If a user added a file during the operation, preserve it.
    if any(item != stage for item in target.iterdir()):
        raise ValueError("目标目录在操作期间发生变化，请重新选择空目录")
    for item in list(stage.iterdir()):
        item.rename(target / item.name)


def migrate_storage(current_roots: dict[str, Path], target_root: Path, *,
                    pointer_path: Path, install_dir: Path | None = None) -> dict:
    if set(current_roots) != set(ROOTS):
        raise ValueError("需要提供 bridge、qq 和 wecom 三个数据目录")
    roots = {name: p.resolve() for name, p in current_roots.items()}
    if len(set(roots.values())) != len(roots):
        raise ValueError("三个数据目录不能相同")
    target, previous = _prepare_target(target_root, roots.values(), install_dir, pointer_path)
    try:
        with ExitStack() as locks:
            databases, counts = _lock_databases(roots, locks)
            with TemporaryDirectory(dir=target) as tmp:
                stage = Path(tmp)
                total = _transfer(roots, stage, databases, counts)
                _promote(stage, target)
            _publish(target, pointer_path, previous)
    except sqlite3.Error as exc:
        raise ValueError("数据库忙或损坏，迁移未完成") from exc
    return dict(verified=True, counts=counts, files=total, old_roots=roots, data_root=target)


def restore_from_backup(backup_dir: Path, target_root: Path, *,
                        pointer_path: Path, install_dir: Path | None = None,
                        current_roots: dict[str, Path] | None = None) -> dict:
    sources = [backup_dir]
    if current_roots is not None:
        sources.extend(current_roots.values())
    target, previous = _prepare_target(target_root, sources, install_dir, pointer_path)
    with TemporaryDirectory(dir=target) as tmp:
        stage = Path(tmp)
        try:
            result = restore(backup_dir, stage / "bridge")
        except (KeyError, IndexError, TypeError, AttributeError, RuntimeError, sqlite3.Error) as exc:
            raise ValueError("备份清单或数据库无效") from exc
        for name in ("qq", "wecom"):
            (stage / name).mkdir()
        _promote(stage, target)
    _publish(target, pointer_path, previous)
    return dict(result, data_root=target)
