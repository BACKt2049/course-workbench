"""Versioned task projections. A run receives a private copy, never the originals."""

from contextlib import nullcontext
from datetime import datetime
from hashlib import sha256
from itertools import count
from pathlib import Path
import json
import mimetypes
import re
import shutil
import sqlite3
import stat
from uuid import UUID

from .personal import details, folder_name
from .task_service import encode, uid
from .parser import AttachmentInfo, ParsedBundle, classify_file

ACTIONS = {
    "explain": "解释要求与不确定项",
    "organize": "整理材料目录和摘要",
    "draft": "生成可编辑的初稿",
    "check": "检查成果与验收条件",
}


def file_hash(path):
    h = sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


_MOUNT_POINT = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)


def inside(root, relative):
    base = root.resolve()
    part = Path(relative)
    if part.is_absolute() or part.drive or ".." in part.parts or ":" in str(part):
        raise ValueError("路径超出任务目录")
    path = base
    info = None
    for name in part.parts:
        path = path / name
        try:
            info = path.lstat()
        except FileNotFoundError:
            info = None
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) == _MOUNT_POINT:
            raise ValueError("目录含有外部引用")
    if not path.resolve().is_relative_to(base):
        raise ValueError("目录含有外部引用")
    if info and stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
        raise ValueError("不能使用硬链接")
    return path


def write(path, data):
    path.parent.mkdir(exist_ok=True, parents=True)
    tmp = path.with_name(uid() + ".tmp")
    try:
        tmp.write_bytes(data.encode("utf-8"))
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _workspace_manifest(path, tid):
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if (isinstance(data, dict) and data.get("task_id") == tid and data.get("run_id") is None
                    and isinstance(data.get("files"), dict)):
                return data
        except (ValueError, RecursionError):
            pass
    # Untracked files are user-owned. Never infer a base from the current disk.
    return {}


def _incoming(root, path, revision, checksum):
    """Reuse an identical projection, but never replace an edited conflict copy."""
    for index in count():
        suffix = f"-{index}" if index else ""
        name = f"{path.stem}.incoming-r{revision}{suffix}{path.suffix}"
        candidate = inside(root, path.relative_to(root).with_name(name))
        if not candidate.exists() or (candidate.is_file() and file_hash(candidate) == checksum):
            return candidate


# Imported file names may themselves carry an old export's UUID or digest.
_MACHINE_NAME = re.compile(
    r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}|[0-9a-f]{12,}", re.IGNORECASE
)


def clean_name(value, fallback, limit=40):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", value).strip(" .")
    name = _MACHINE_NAME.sub("", name).strip(" ._-") if _MACHINE_NAME.search(name) else name
    name = name[:limit].rstrip(" .") or fallback
    try:
        return folder_name(name)
    except ValueError:  # Windows device names such as CON or LPT1.txt
        return "_" + name


_MANUAL_SOURCE_TITLES = frozenset(
    {"", "手动新建", "手动添加", "桌面软件添加", "桌面小浮窗", "桌面工作台", "快速录入", "本地"}
)
GROUPING_MODES = ("adaptive", "contact", "project", "month")


def get_grouping_mode(db) -> str:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='workspace_prefs'").fetchone():
        return "adaptive"
    row = db.execute("SELECT value FROM workspace_prefs WHERE key='grouping_mode'").fetchone()
    val = str(row[0]).strip().lower() if row else "adaptive"
    return val if val in GROUPING_MODES else "adaptive"


def set_grouping_mode(db, mode: str) -> str:
    val = str(mode or "").strip().lower()
    if val not in GROUPING_MODES:
        raise ValueError("工作区归类模式无效")
    db.execute(
        "INSERT INTO workspace_prefs(key,value) VALUES('grouping_mode',?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (val,),
    )
    return val


def list_spaces(db) -> list[dict]:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='workspace_spaces'").fetchone():
        return []
    rows = db.execute(
        """SELECT s.*, (SELECT count(*) FROM task_spaces ts WHERE ts.space_id=s.space_id) AS task_count
           FROM workspace_spaces s ORDER BY s.created_at ASC, s.name ASC"""
    ).fetchall()
    return [dict(r) for r in rows]


def save_space(db, space_id: str | None, body: dict) -> dict:
    from .task_service import now

    if not isinstance(body, dict):
        raise ValueError("无效的项目空间参数")
    name = str(body.get("name") or "").strip()
    if not name or len(name) > 40:
        raise ValueError("空间名称需为 1-40 字")
    folder = clean_name(str(body.get("folder") or name).strip(), "项目", 32)
    ext = str(body.get("external_path") or "").strip()
    if ext:
        p = Path(ext)
        if not p.is_absolute() or not p.is_dir():
            raise ValueError("绑定的本地文件夹必须为已存在的绝对目录")
        ext = str(p.resolve())
    stamp = now()
    if space_id:
        if not db.execute("SELECT 1 FROM workspace_spaces WHERE space_id=?", (space_id,)).fetchone():
            raise KeyError(space_id)
        try:
            db.execute(
                "UPDATE workspace_spaces SET name=?,folder=?,external_path=?,updated_at=? WHERE space_id=?",
                (name, folder, ext, stamp, space_id),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError("空间名称或目录名已存在") from exc
        sid = space_id
    else:
        sid = uid()
        try:
            db.execute(
                """INSERT INTO workspace_spaces(space_id,name,folder,external_path,created_at,updated_at)
                   VALUES(?,?,?,?,?,?)""",
                (sid, name, folder, ext, stamp, stamp),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError("空间名称或目录名已存在") from exc
    row = db.execute(
        """SELECT s.*, (SELECT count(*) FROM task_spaces ts WHERE ts.space_id=s.space_id) AS task_count
           FROM workspace_spaces s WHERE s.space_id=?""",
        (sid,),
    ).fetchone()
    return dict(row)


def delete_space(db, space_id: str) -> dict:
    if not db.execute("DELETE FROM workspace_spaces WHERE space_id=?", (space_id,)).rowcount:
        raise KeyError(space_id)
    return {"deleted": True, "space_id": space_id}


def assign_task_space(db, task_uuid: str, space_id: str | None) -> str:
    sid = str(space_id or "").strip()
    if not sid:
        db.execute("DELETE FROM task_spaces WHERE task_id=?", (task_uuid,))
        return ""
    if not db.execute("SELECT 1 FROM workspace_spaces WHERE space_id=?", (sid,)).fetchone():
        raise KeyError(sid)
    db.execute(
        "INSERT INTO task_spaces(task_id,space_id) VALUES(?,?) "
        "ON CONFLICT(task_id) DO UPDATE SET space_id=excluded.space_id",
        (task_uuid, sid),
    )
    return sid


def _contact_source_name(task) -> str:
    if task.source_platform in ("manual", "course"):
        return ""
    raw = str(task.source_title or "").strip()
    if raw in _MANUAL_SOURCE_TITLES:
        return ""
    cleaned = clean_name(raw, "", 32)
    return cleaned if cleaned else ""


def _task_month(task) -> str:
    for val in (task.deadline, task.scheduled_date, task.created_at):
        if isinstance(val, str) and re.fullmatch(r"\d{4}-\d{2}.*", val):
            return val[:7]
    return datetime.now().strftime("%Y-%m")


def category(db, task, role="", *, mode: str | None = None):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_spaces'").fetchone():
        sp = db.execute(
            "SELECT s.folder FROM task_spaces ts JOIN workspace_spaces s USING(space_id) WHERE ts.task_id=?",
            (task.task_uuid,),
        ).fetchone()
        if sp:
            return clean_name(sp[0], "项目", 32)
    policy = mode or get_grouping_mode(db)
    if policy == "month":
        return "月份/" + _task_month(task)
    if policy == "contact":
        contact = _contact_source_name(task)
        if contact:
            return "来源/" + contact
        if task.source_platform == "course":
            return "课程/" + clean_name(task.source_title, "未分类", 32)
        return "个人"
    if policy == "project":
        if task.source_platform == "course":
            return "课程/" + clean_name(task.source_title, "未分类", 32)
        if role:
            name = db.execute("SELECT folder FROM roles WHERE role_id=?", (role,)).fetchone()[0]
            return clean_name(name, "个人", 32)
        return "个人"
    # Default "adaptive": explicit course/role first; otherwise group by message contact/source for easy verification.
    if task.source_platform == "course":
        return "课程/" + clean_name(task.source_title, "未分类", 32)
    if role:
        name = db.execute("SELECT folder FROM roles WHERE role_id=?", (role,)).fetchone()[0]
        return clean_name(name, "个人", 32)
    contact = _contact_source_name(task)
    if contact:
        return "来源/" + contact
    return "个人"


def attachment_name(original, checksum, used):
    suffix = Path(original).suffix
    stem = original[:-len(suffix)] if suffix else original
    suffix = "." + clean_name(suffix, "bin", 12) if suffix else ""
    stem = clean_name(stem, "附件", 52)
    for index in count(1):
        number = f" ({index})" if index > 1 else ""
        name = f"{stem}{number}{suffix}"
        key = name.casefold()
        if key not in used:
            used[key] = checksum
            return name
        if used[key] == checksum:
            return None


def verify_manifest(root, tid, run_id, revision, checksum):
    content = inside(root, "manifest.json").read_bytes()
    if checksum is not None and sha256(content).hexdigest() != checksum:
        raise ValueError("清单已变化")
    data = json.loads(content)
    if (data.get("task_id"), data.get("run_id"), data.get("revision")) != (tid, run_id, revision):
        raise ValueError("交接版本不匹配")
    for rel, expected in data["files"].items():
        if file_hash(inside(root, rel)) != expected:
            raise ValueError("交接输入已被修改，请重新交接")
    return data


class TaskContextBuilder:
    def __init__(self, service):
        self.service = service
        self.root = service.store.db_path.resolve().parent

    def _destination(self, db, task, current=None):
        info = details(db, task.task_uuid)
        role = info["primary_role"] or (info["roles"][0] if len(info["roles"]) == 1 else "")
        group = category(db, task, role)
        dates = (task.deadline, task.scheduled_date, task.created_at)
        day = next((d[:10] for d in dates if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d[:10])),
                   datetime.now().date().isoformat())
        stem = f"{group}/{day}_{clean_name(task.title, '未命名任务')}"
        for index in count(1):
            rel = stem if index == 1 else f"{stem}-{index}"
            path = inside(self.root, "workspaces/" + rel)
            if path == current or (not path.exists() and not db.execute(
                "SELECT 1 FROM workspace_dirs WHERE rel_path=?", (rel,)
            ).fetchone()):
                return path

    def folder(self, tid, db=None, *, reserve=False):
        """Preview without side effects. Reserve in the caller's write transaction."""
        if db is None:
            with self.service.transaction() if reserve else self.service.store._connect() as conn:
                return self.folder(tid, conn, reserve=reserve)
        row = db.execute("SELECT rel_path FROM workspace_dirs WHERE task_id=?", (tid,)).fetchone()
        base = inside(self.root, "workspaces")
        if row:
            return inside(base, row[0])
        legacy = inside(base, str(UUID(tid)))
        path = legacy if legacy.is_dir() else self._destination(db, self.service.get(tid, db))
        if reserve:
            db.execute("INSERT INTO workspace_dirs VALUES(?,?)", (tid, path.relative_to(base).as_posix()))
        return path

    def rename_workspace(self, ref, revision=None):
        """Explicitly follow today's task metadata. All scopes remain relative."""
        moved = False
        try:
            with self.service.transaction() as db:
                task = self.service.get(ref, db, revision)
                tid = task.task_uuid
                if db.execute("""SELECT 1 FROM action_runs WHERE task_id=?
                                 AND status IN ('queued','running')""", (tid,)).fetchone():
                    raise ValueError("请等待正在运行的任务结束")
                old = self.folder(tid, db, reserve=True)
                if not old.is_dir():
                    raise ValueError("请先准备工作区")
                new = self._destination(db, task, old)
                if new != old:
                    new.parent.mkdir(parents=True, exist_ok=True)
                    db.execute("UPDATE workspace_dirs SET rel_path=? WHERE task_id=?",
                               (new.relative_to(self.root / "workspaces").as_posix(), tid))
                    old.rename(new)
                    moved = True
            return new
        except Exception:
            if moved:
                new.rename(old)
            raise

    def next_scope(self, db, tid, parent, label):
        base = self.folder(tid, db, reserve=True)
        stem = f"{parent}/{datetime.now():%Y%m%d-%H%M}_{label}"
        for index in count(1):
            scope = stem if index == 1 else f"{stem}-{index}"
            if not inside(base, scope).exists() and not db.execute(
                "SELECT 1 FROM action_runs WHERE task_id=? AND scope=?", (tid, scope)
            ).fetchone():
                return scope

    def attachments(self, ref, names=None, db=None):
        """Number before filtering so the picker, workspace and snapshots agree."""
        if names is None:
            names = {}
        for row in self.service.related(ref, "attachments", db):
            name = attachment_name(row["name"], row["digest"], names)
            if name:
                yield dict(row, workspace_name=name)

    def store_material(self, path):
        path = Path(path)
        if not path.is_file() or path.is_symlink():
            raise ValueError("请选择普通文件")
        checksum = file_hash(path)
        blob = inside(self.root, "materials/" + checksum)
        blob.parent.mkdir(parents=True, exist_ok=True)
        if not blob.exists():
            tmp = blob.with_name(uid())
            try:
                shutil.copyfile(path, tmp)
                if file_hash(tmp) != checksum:
                    raise ValueError("附件在复制过程中被修改")
                tmp.replace(blob)
            finally:
                tmp.unlink(missing_ok=True)
        return checksum

    def attach(self, ref, path, revision, *, db=None):
        path = Path(path)
        checksum = self.store_material(path)
        with self.service.transaction(db) as db:
            task = self.service.get(ref, db, revision)
            added = db.execute(
                "INSERT OR IGNORE INTO attachments VALUES(?,?,?)", (task.task_uuid, path.name, checksum)
            )
            if not added.rowcount:
                return task
            return self.service.update(
                db, task, "user", "attach", {}, {"name": path.name, "digest": checksum}
            )

    def policies(self, tid, agent=None, db=None):
        from .providers import allowed_sources

        with nullcontext(db) if db is not None else self.service.store._connect() as db:
            refs = self.service.related(tid, "sources", db)
            keys = [[r["provider"], r["account_key"], r["conversation"]] for r in refs]
            rows = db.execute("""
                SELECT s.source_id,s.policy FROM evidence e
                JOIN source_events m USING(event_id) JOIN sources s USING(source_id)
                WHERE e.task_id=?
                UNION
                SELECT s.source_id,s.policy FROM json_each(?) k JOIN sources s
                ON s.provider=json_extract(k.value,'$[0]') AND s.account_key=json_extract(k.value,'$[1]')
                AND s.talker=json_extract(k.value,'$[2]')""", (tid, encode(keys)))
            policies = {sid: json.loads(policy) for sid, policy in rows}
            if policies.keys() != allowed_sources(db, policies):
                raise PermissionError("含有未选择或已停用的会话")
        if agent not in (None, "", "local") and any(p.get("model") == "local" for p in policies.values()):
            raise PermissionError("来源仅允许本地处理")
        return refs, list(policies.values())

    def export(
        self,
        ref,
        revision,
        run_id=None,
        action=None,
        agent=None,
        *,
        scope=None,
        selected_files=None,
        selected_evidence=None,
        context=(),
        open_only=False,
        instruction="",
        db=None,
    ):
        with nullcontext(db) if db is not None else self.service.store._connect() as conn:
            task = self.service.get(ref, conn, revision)
            tid = task.task_uuid
            refs, policies = self.policies(tid, agent, conn)
            evidence = self.service.related(tid, "evidence", conn)
        rules = {raw: json.loads(raw) for raw in {r["policy"] for r in evidence}}
        fragments = [
            {
                k: r[k]
                for k in (
                    "event_id",
                    "sent_at",
                    "fragment",
                    "digest",
                    "sender",
                    "is_self",
                    "server_id",
                    "reply_id",
                )
            }
            for r in evidence
            if rules[r["policy"]].get("retain_days", 30)
            and (selected_evidence is None or r["event_id"] in selected_evidence)
        ]
        if selected_evidence is not None and set(selected_evidence) != {r["event_id"] for r in fragments}:
            raise ValueError("证据已变化，请刷新后重新选择")
        # Reject stale selections before creating any snapshot or copying task data.
        names, materials = {}, []
        if all(p.get("attachments", True) for p in policies):
            materials = [r for r in self.attachments(tid, names, db)
                         if selected_files is None or r["digest"] in selected_files]
        if selected_files is not None and set(selected_files) != {r["digest"] for r in materials}:
            raise ValueError("附件权限或内容已变化，请刷新后重新选择")
        with self.service.transaction(db) as conn:
            base = self.folder(tid, conn, reserve=True)
            root = base
            if run_id:
                scope = scope or self.next_scope(conn, tid, "runs", clean_name(action or "", "任务"))
                root = inside(base, scope)
                root.mkdir(parents=True, exist_ok=False)
        for name in ("work", "outputs", "attachments", "context"):
            folder = inside(root, name)
            if not folder.is_dir():
                folder.mkdir(parents=True, exist_ok=True)
        data = {k: getattr(task, k) for k in task.__dataclass_fields__
                if k not in ("manual_fields", "fingerprint", "time_raw")}
        data["sources"] = [{"id": r["id"], "provider": r["provider"], "version": r["version"]} for r in refs]
        requirements = (
            f"# {task.title}\n\n{task.detail}\n\n## 用户要求与验收标准\n\n{task.notes}\n\n"
            f"计划 {task.scheduled_date or '未定'}  \n开始 {task.starts_at or '未定'}  \n截止 {task.deadline or '未定'}  \n"
            f"来源 {task.source_title} · {', '.join(r['sent_at'] for r in fragments)}\n"
        )
        files = {
            "task.json": data,
            "requirements.md": requirements,
            "context/evidence.json": fragments,
        }
        selected = {r["event_id"] for r in fragments}
        rich = {}
        for row in evidence:
            eid = row["event_id"]
            if eid not in selected or eid in rich or not row["payload"]:
                continue
            payload = json.loads(row["payload"])
            fields = {k: payload[k] for k in ("links", "voice", "forwardTree", "truncated") if payload.get(k)}
            if payload.get("media") and rules[row["policy"]].get("attachments", True):
                fields["media"] = payload["media"]
            if fields:
                rich[eid] = dict(sent_at=row["sent_at"], **fields)
        if rich:
            files["context/links.json"] = rich
        if context:
            files["context/selected.json"] = encode(context)
        if instruction:
            files["handoff.md"] = instruction
        manifest_path = inside(root, "manifest.json")
        previous = {} if run_id else _workspace_manifest(manifest_path, tid)
        hashes = dict(previous.get("files", {})) if open_only else {}
        conflicts = []

        def project(name, source, checksum=None):
            path = inside(root, name)
            if open_only and path.exists():
                return
            material = isinstance(source, Path)
            if not material:
                if not isinstance(source, str):
                    source = encode(source)
                checksum = sha256(source.encode("utf-8")).hexdigest()
            hashes[name] = checksum
            if not run_id and path.exists():
                local = file_hash(path)
                if local == checksum:
                    return
                # Only clean generated text may be replaced in place.
                if not material and local == previous.get("files", {}).get(name):
                    write(path, source)
                    return
                path = _incoming(root, path, revision, checksum)
                conflicts.append(path.relative_to(root).as_posix())
                if path.exists():
                    return
            if material:
                if file_hash(source) != checksum:
                    raise ValueError("材料校验失败")
                with source.open("rb") as src, path.open("xb") as dst:
                    shutil.copyfileobj(src, dst)
            else:
                with path.open("xb") as dst:
                    dst.write(source.encode("utf-8"))

        if not run_id:
            version = inside(base, f"versions/{revision}/requirements.md")
            if not version.exists():
                write(version, requirements)
        for name, body in files.items():
            project(name, body)
        for row in materials:
            blob = inside(self.root, "materials/" + row["digest"])
            project("attachments/" + row["workspace_name"], blob, row["digest"])
        if run_id and action == "check":
            for row in self.service.related(tid, "artifacts", db):
                artifact = inside(base, row["path"])
                if file_hash(artifact) != row["digest"]:
                    raise ValueError("历史成果已变更")
                name = attachment_name(artifact.name, row["digest"], names)
                if name:
                    project("attachments/" + name, artifact, row["digest"])
        manifest = dict(
            version=1,
            task_id=tid,
            revision=revision,
            run_id=run_id,
            allowed=[action] if action else list(ACTIONS),
            files=hashes,
        )
        self.service.get(tid, db, revision)
        if conflicts:
            manifest["conflicts"] = conflicts
        if open_only and manifest_path.exists():
            if previous and hashes != previous["files"]:
                write(manifest_path, encode(dict(previous, files=hashes)))
        else:
            content = encode(manifest)
            if not previous or manifest_path.read_bytes() != content.encode():
                write(manifest_path, content)
        return root, file_hash(manifest_path)

    def bundle(self, task, run_id, root, checksum=None):
        if checksum is None and run_id:
            with self.service.store._connect() as db:
                run = db.execute("SELECT manifest_hash FROM action_runs WHERE run_id=?", (run_id,)).fetchone()
                if run:
                    checksum = run[0]
        manifest = verify_manifest(root, task.task_uuid, run_id, task.revision, checksum)
        attachments = []
        for rel in manifest["files"]:
            if not rel.startswith("attachments/"):
                continue
            path = inside(root, rel)
            kind = classify_file(path)
            attachments.append(AttachmentInfo(
                path.name, str(path), "other" if kind == "archive" else kind,
                path.stat().st_size, mimetypes.guess_type(path.name)[0] or "application/octet-stream",
            ))
        body = inside(root, "requirements.md").read_text(encoding="utf-8")
        return ParsedBundle(
            run_id, task.title, "task", task.updated_at, str(root), str(root / "requirements.md"), body, body,
            attachments=attachments,
        )


def workspace_overview(db, builder: TaskContextBuilder) -> dict:
    """Multi-dimensional projection of workspaces without mutating disk folders."""
    from .lead_time import evaluate_task_lead_time

    mode = get_grouping_mode(db)
    spaces = list_spaces(db)
    space_by_id = {s["space_id"]: s for s in spaces}
    task_space_map = (
        {r["task_id"]: r["space_id"] for r in db.execute("SELECT task_id,space_id FROM task_spaces")}
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_spaces'").fetchone()
        else {}
    )
    role_names = {r["role_id"]: r["name"] for r in db.execute("SELECT role_id,name FROM roles")}
    mapped_dirs = {r["task_id"]: r["rel_path"] for r in db.execute("SELECT task_id,rel_path FROM workspace_dirs")}
    att_counts = {
        r["task_id"]: int(r[1])
        for r in db.execute("SELECT task_id, count(*) FROM attachments GROUP BY task_id")
    }
    art_counts = {
        r["task_id"]: int(r[1])
        for r in db.execute("SELECT task_id, count(*) FROM artifacts GROUP BY task_id")
    }
    handoff_counts = {
        r["task_id"]: int(r[1])
        for r in db.execute("SELECT task_id, count(*) FROM action_runs WHERE action='desktop' GROUP BY task_id")
    }
    base = inside(builder.root, "workspaces")
    tasks = builder.service.store.list_tasks(include_archived=True)
    items = []
    total_materialized = 0
    total_attachments = 0
    total_artifacts = 0
    plat_labels = {"wechat": "微信", "qq": "QQ", "wecom": "企微", "course": "课程", "manual": "手动", "zhihu": "知乎", "import": "导入"}

    for t in tasks:
        tid = t.task_uuid
        rel = mapped_dirs.get(tid, "")
        disk_path = None
        if rel:
            cand = inside(base, rel)
            if cand.is_dir():
                disk_path = cand
        else:
            legacy = inside(base, str(UUID(tid)))
            if legacy.is_dir():
                disk_path = legacy
                rel = str(UUID(tid))
        materialized = disk_path is not None
        if (t.status == "cancelled" or t.decision == "ignored") and not materialized:
            continue
        info = details(db, tid)
        role_id = info["primary_role"] or (info["roles"][0] if len(info["roles"]) == 1 else "")
        sp_id = task_space_map.get(tid, "")
        sp = space_by_id.get(sp_id)
        suggested_dest = builder._destination(db, t, disk_path)
        suggested_rel = suggested_dest.relative_to(base).as_posix()
        contact = _contact_source_name(t)
        if t.source_platform == "course":
            contact_group = f"课程 · {t.source_title or '未分类'}"
        elif contact:
            contact_group = f"{plat_labels.get(t.source_platform, t.source_platform)} · {contact}"
        else:
            contact_group = "手动待办"

        if sp:
            project_group = f"空间 · {sp['name']}"
        elif t.source_platform == "course":
            project_group = f"课程 · {t.source_title or '未分类'}"
        elif role_id and role_id in role_names:
            project_group = f"身份 · {role_names[role_id]}"
        else:
            project_group = "未归类项目"

        if t.finished or t.status == "cancelled" or t.decision == "ignored":
            urgency_group = "已归档"
        elif t.deadline and evaluate_task_lead_time(t)["is_expired"]:
            urgency_group = "已逾期"
        elif t.priority == "high" or (t.deadline and evaluate_task_lead_time(t)["is_in_advance_window"]):
            urgency_group = "高优 / 临近"
        elif t.status in ("doing", "review") or t.delivery_status == "pending":
            urgency_group = "进行中 / 待交付"
        else:
            urgency_group = "普通待办"

        att_n = att_counts.get(tid, 0)
        art_n = art_counts.get(tid, 0)
        if materialized:
            total_materialized += 1
        total_attachments += att_n
        total_artifacts += art_n
        items.append(
            {
                "task_uuid": tid,
                "id": t.id,
                "revision": t.revision,
                "title": t.title,
                "status": t.status,
                "decision": t.decision,
                "priority": t.priority,
                "deadline": t.deadline,
                "updated_at": t.updated_at,
                "source_platform": t.source_platform,
                "source_title": t.source_title,
                "delivery_status": t.delivery_status,
                "space_id": sp_id,
                "space_name": sp["name"] if sp else "",
                "materialized": materialized,
                "rel_path": rel if materialized else "",
                "suggested_rel_path": suggested_rel,
                "can_organize": bool(materialized and rel != suggested_rel),
                "attachment_count": att_n,
                "artifact_count": art_n,
                "handoff_count": handoff_counts.get(tid, 0),
                "contact_group": contact_group,
                "project_group": project_group,
                "urgency_group": urgency_group,
            }
        )

    return {
        "grouping_mode": mode,
        "spaces": spaces,
        "summary": {
            "total_tasks": len(items),
            "materialized_count": total_materialized,
            "attachment_count": total_attachments,
            "artifact_count": total_artifacts,
        },
        "items": items,
    }
