"""Explicit, local WeChat imports. The unique task source survives a lost JSON receipt."""

import json
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile

from . import agent_bridge, handoffs, ingestion, parser, personal
from .task_service import digest, encode, now
from .task_workspace import TaskContextBuilder, file_hash, inside, write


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


def import_request(store, db, body, revision=None):
    ref = body.get("task_ref")
    if ref is not None:
        store.service.get(ref, db, revision)
    elif revision not in (0, None):
        raise ValueError("新建任务版本应为 0")
    root = store.db_path.resolve().parent
    receipt = inside(root, "import_receipts.json")
    original = receipt.read_text(encoding="utf-8") if receipt.exists() else "{}"
    receipts = json.loads(original)
    if not isinstance(receipts, dict) or any(not isinstance(r, dict) or not r.get("task_id")
                                              for r in receipts.values()):
        raise ValueError("导入回执损坏，请核对原件")
    scan = "folder_path" in body or body.get("scan") is True
    path = _local(body.get("folder_path") or body.get("path") or body.get("archive_path"))
    if root.is_relative_to(path):
        raise ValueError("导入目录不能包含工作台数据目录")
    if scan:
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
