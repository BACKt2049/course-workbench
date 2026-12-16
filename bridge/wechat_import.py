"""Explicit, local WeChat imports. The unique task source survives a lost JSON receipt."""

import base64
import json
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile

from . import agent_bridge, handoffs, ingestion, parser, personal
from .task_service import digest, encode, now
from .task_workspace import TaskContextBuilder, clean_name, file_hash, inside, write


def _local(path):
    if not isinstance(path, (str, Path)) or not str(path).strip() or str(path).startswith(("\\\\", "//")):
        raise ValueError("请选择本机文件或目录")
    path = Path(path).absolute()
    if ":" in str(path)[len(path.drive):] or any(
        p.is_symlink() or getattr(p, "is_junction", lambda: False)() for p in (path, *path.parents)
    ):
        raise ValueError("导入路径不能包含外部引用")
    if not path.is_dir() and (not path.is_file() or path.stat().st_nlink != 1):
        raise ValueError("请选择本机普通文件或目录")
    return path


def _files(folder):
    for path in sorted(folder.iterdir()):
        if path.name.startswith("~$") or path.suffix.lower() in (".tmp", ".part", ".crdownload"):
            continue
        path = _local(path)
        if path.is_dir():
            yield from _files(path)
        else:
            yield path


def _identity(path, files):
    if path.is_file():
        return file_hash(path)
    return digest([(p.relative_to(path).as_posix(), file_hash(p)) for p in files])


def _timestamp(stamp):
    if not stamp:
        return now()
    value = stamp.translate(str.maketrans("年月/", "---", "日"))
    fmt = "%Y-%m-%d %H:%M" + (":%S" if value.count(":") == 2 else "")
    try:
        return datetime.strptime(value, fmt).isoformat(sep=" ")
    except ValueError:
        return stamp


def _parse(path, files, temp):
    if path.is_file() and path.suffix.lower() == ".zip":
        try:
            texts, materials, _ = parser._extract_wechat_zip(path, temp)
        except BadZipFile as exc:
            raise ValueError("微信 ZIP 无效或校验失败") from exc
    elif path.is_file() and path.suffix.lower() in (".txt", ".md"):
        texts, materials = [parser.decode_bytes_safely(path.read_bytes())], []
    else:
        texts, materials, _ = parser._chat_materials(files)
    messages = parser.parse_wechat_chat_text("\n".join(texts))
    if not messages and not materials:
        raise ValueError("未找到聊天记录或材料")
    return messages, materials


def _import(store, db, path, receipts, body, *, scan=False, markdown=None):
    service = store.service
    builder = TaskContextBuilder(service)
    task_ref, target_agent, role = body.get("task_ref"), body.get("target_agent"), body.get("role")
    paths = list(_files(path)) if path.is_dir() else [path]
    if path.is_dir() or path.suffix.lower() != ".zip":
        sizes = [p.stat().st_size for p in paths]
        if (len(paths) > parser.MAX_ENTRIES or sum(sizes) > parser.MAX_TOTAL_BYTES
                or max(sizes, default=0) > parser.MAX_ENTRY_BYTES):
            raise ValueError("导入文件数量或大小超限")
    sha = _identity(path, paths)
    source = ("wechat", "self-import", "archive:" + sha, "archive", sha)
    sid = digest(source[:3])
    hit = service.lookup(db, source)
    task = service.get(task_ref, db) if task_ref is not None else None
    trust = agent_bridge.target(target_agent).trust if target_agent else None
    if hit:
        if task and hit["task_id"] != task.task_uuid:
            raise ValueError("该批材料已导入另一任务")
        task = service.get(hit["task_id"], db)
        files = json.loads(hit["metadata"])["files"]
    else:
        if task:
            builder.policies(task.task_uuid, trust, db)
        with TemporaryDirectory() as tmp:
            messages, materials = _parse(path, paths, Path(tmp))
            if task:
                service.add_source(db, task.task_uuid, source)
                task = service.update(db, task, "user", "import-wechat", {}, {"messages": len(messages)})
            else:
                task, _ = service.create(db=db, source=source, source_platform="wechat",
                                         title=path.stem, source_title="微信导入")
                if role:
                    personal.assign(db, "task", task.task_uuid, [role])
            ingestion.register(db, *source[:3], path.stem)
            # Exported names are labels, never proof of self-authorship or delivery.
            ingestion.stage(db, sid, (
                dict(seq=i, sender=m.sender, time=_timestamp(m.timestamp), content=m.content, isSelf=False)
                for i, m in enumerate(messages, 1)
            ))
            db.execute("UPDATE source_events SET state='done' WHERE source_id=? AND state='queued'", (sid,))
            db.execute("""INSERT INTO evidence SELECT ?,event_id,body FROM source_events
                          WHERE source_id=? AND state='done' AND body!=''""", (task.task_uuid, sid))
            attachments = [(task.task_uuid, item.name, builder.store_material(item.path)) for item in materials]
            db.executemany("INSERT OR IGNORE INTO attachments VALUES(?,?,?)", attachments)
            files = [row[2] for row in attachments]
            db.execute("UPDATE task_sources SET metadata=? WHERE id=?",
                       (encode(dict(files=files)), service.lookup(db, source)["id"]))
            if sha != _identity(path, paths):
                raise ValueError("导入期间源文件已变化")
    tid = task.task_uuid
    entry = receipts.setdefault(sha, {})
    entry["task_id"] = tid
    if markdown:
        entry["markdown"] = file_hash(markdown)
    if scan and hit:
        return None
    workspace = builder.folder(tid, db)
    if not hit or not workspace.is_dir():
        workspace, _ = builder.export(tid, task.revision, db=db)
    result = dict(task_id=tid, revision=task.revision, workspace=str(workspace), duplicate=bool(hit))
    if target_agent:
        # A target chosen for this import has no grant for earlier batches.
        events = [r[0] for r in db.execute(
            """SELECT e.event_id FROM evidence e JOIN source_events m USING(event_id)
               WHERE e.task_id=? AND m.source_id=?""", (tid, sid))]
        result["handoff"] = handoffs.prepare(service, db, tid, task.revision, dict(
            target=target_agent, primary_role=role, evidence=events, files=files))
    return result


def _upload(body, directory):
    name, content = body.get("name"), body.get("content")
    if (not isinstance(name, str) or Path(name).name != name or any(c in name for c in "/\\:\0")
            or Path(name).suffix.lower() not in (".zip", ".txt", ".md")):
        raise ValueError("请选择 ZIP、TXT 或 Markdown 文件")
    limit = min(16 << 20, parser.MAX_ENTRY_BYTES)
    if not isinstance(content, str) or not content or len(content) > 4 * ((limit + 2) // 3):
        raise ValueError("上传内容为空或超过大小限制")
    try:
        data = base64.b64decode(content, validate=True)
    except ValueError:
        raise ValueError("上传内容无效") from None
    if not data or len(data) > limit:
        raise ValueError("上传内容为空或超过大小限制")
    path = Path(directory) / (clean_name(Path(name).stem, "微信导入", 120) + Path(name).suffix)
    path.write_bytes(data)
    return path


def _extract(store, db, body, path, directory):
    from . import paste_extract

    if not path.is_file() or path.suffix.lower() not in (".zip", ".txt", ".md"):
        raise ValueError("提炼仅支持单个 ZIP、TXT 或 Markdown 文件")
    if path.stat().st_size > parser.MAX_ENTRY_BYTES:
        raise ValueError("文件过大")
    sha = file_hash(path)
    source = ("wechat", "self-import", "archive:" + sha)
    if body["mode"] == "extract_commit" and body.get("file_hash") != sha:
        raise ValueError("文件已变化，请重新预览")
    messages, materials = _parse(path, [path], directory)
    if not messages:
        # A ZIP with a single plain chat export can lack timestamp headers.
        notes = [item for item in materials if Path(item.name).suffix.lower() in (".txt", ".md")]
        if len(notes) == 1:
            materials.remove(notes[0])
            messages, _ = _parse(Path(notes[0].path), [], directory)
    for msg in messages:
        if msg.timestamp:
            msg.timestamp = _timestamp(msg.timestamp)
    if file_hash(path) != sha:
        raise ValueError("文件已变化，请重新预览")
    policy, _ = paste_extract.policy_for(db, source, False)
    if not policy["attachments"]:
        materials = []
    if body["mode"] == "extract_preview":
        result = paste_extract.preview(messages, source, body, db=db)
        return dict(result, file_hash=sha, attachments=[dict(name=m.name, size=m.size_bytes) for m in materials])
    result = paste_extract.commit(store, db, body, source, messages)
    builder = TaskContextBuilder(store.service)
    # The ZIP expansion limits also apply to copies across workspaces.
    referenced = {m.name for m in materials if any(m.name in msg.content for msg in messages)}
    plans = []
    copies = total = 0
    for task in result["added_tasks"]:
        tid = task["task_uuid"]
        row = db.execute("SELECT body FROM evidence JOIN source_events USING(event_id) WHERE task_id=?", (tid,)).fetchone()
        assigned = [m for m in materials if m.name not in referenced or (row and m.name in row[0])]
        copies += len(assigned)
        total += sum(m.size_bytes for m in assigned)
        if total > parser.MAX_TOTAL_BYTES or copies > parser.MAX_ENTRIES:
            raise ValueError("工作区附件总量超限，请分批导入")
        plans.append((task, assigned))
    hashes = {}
    for task, assigned in plans:
        tid = task["task_uuid"]
        if body.get("role"):
            personal.assign(db, "task", tid, [body["role"]])
        for item in assigned:
            if item.path not in hashes:
                hashes[item.path] = builder.store_material(item.path)
            db.execute("INSERT OR IGNORE INTO attachments VALUES(?,?,?)", (tid, item.name, hashes[item.path]))
        builder.export(tid, task["revision"], db=db)
    return result


def import_request(store, db, body, revision=None):
    ref = body.get("task_ref")
    if ref is not None:
        store.service.get(ref, db, revision)
    elif revision not in (0, None):
        raise ValueError("新建任务版本应为 0")
    mode = body.get("mode", "archive")
    if mode in ("extract_preview", "extract_commit"):
        path = body.get("path") or body.get("archive_path")
        if ref is not None or "folder_path" in body or body.get("scan") or ("content" in body and path):
            raise ValueError("请选择一个导出文件")
        with TemporaryDirectory() as tmp:
            file = _upload(body, tmp) if "content" in body else _local(path)
            return _extract(store, db, body, file, Path(tmp) / "materials")
    if mode != "archive":
        raise ValueError("未知导入方式")
    root = store.db_path.resolve().parent
    receipt = inside(root, "import_receipts.json")
    original = receipt.read_text(encoding="utf-8") if receipt.exists() else "{}"
    receipts = json.loads(original)
    if not isinstance(receipts, dict) or any(not isinstance(r, dict) or not r.get("task_id")
                                              for r in receipts.values()):
        raise ValueError("导入回执损坏，请核对原件")
    scan = "folder_path" in body or body.get("scan") is True
    original_path = body.get("folder_path") or body.get("path") or body.get("archive_path")
    if "content" in body and (original_path or scan):
        raise ValueError("文件上传和路径导入不能同时使用")
    path = None if "content" in body else _local(original_path)
    if path and root.is_relative_to(path):
        raise ValueError("导入目录不能包含工作台数据目录")
    if path is None:
        with TemporaryDirectory() as directory:
            result = _import(store, db, _upload(body, directory), receipts, body)
    elif scan:
        if not path.is_dir():
            raise ValueError("请选择微信流输出目录")
        candidates = {str(p).casefold(): p for p in _files(path) if p.suffix.lower() in (".zip", ".md", ".txt")}
        paired = {r.get("markdown") for r in receipts.values()}
        results = []
        for file in candidates.values():
            markdown = None
            if file.suffix.lower() == ".md":
                if str(file.with_suffix(".zip")).casefold() in candidates or file_hash(file) in paired:
                    continue
            if file.suffix.lower() == ".zip":
                markdown = candidates.get(str(file.with_suffix(".md")).casefold())
            item = _import(store, db, file, receipts, body, scan=True, markdown=markdown)
            if item:
                results.append(item)
        result = dict(imports=results)
    else:
        result = _import(store, db, path, receipts, body)
    if original != encode(receipts):
        write(receipt, encode(receipts))
    return result


def import_wechat_archive(store, archive_path, *, task_ref=None, target_agent=None, role=None):
    with store.service.transaction() as db:
        return import_request(store, db, dict(path=archive_path, task_ref=task_ref,
                                              target_agent=target_agent, role=role))


def scan_wechatbridge_folder(store, folder_path):
    with store.service.transaction() as db:
        return import_request(store, db, dict(folder_path=folder_path))["imports"]
