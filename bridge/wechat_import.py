"""Explicit, local WeChat imports. The unique task source survives a lost JSON receipt."""

import base64
import json
import re
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile

from . import agent_bridge, extraction, handoffs, ingestion, parser, personal
from .task_service import digest, encode, now
from .task_workspace import TaskContextBuilder, clean_name, file_hash, inside, write

_GENERIC_IMAGE_STEM_RE = re.compile(
    r"^(?:img|image|pic|photo|wx|mmexport|sticker|emoji|screenshot|wechatimg|file)[-_]?\d*$|^[0-9a-f]{8,}$",
    re.I,
)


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


def _parse_for_extract(path, directory):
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
    return messages, materials


def _match_task_materials(materials, evidence_text, task_count):
    """Attach a ZIP material only when referenced in the task's evidence, or for 1 doc + 1 task."""
    if not materials:
        return []
    ev_fold = str(evidence_text or "").casefold()
    doc_materials = [m for m in materials if m.kind == "document"]
    single_doc = doc_materials[0] if (task_count == 1 and len(doc_materials) == 1) else None
    matched = []
    for item in materials:
        if item is single_doc:
            matched.append(item)
            continue
        name = str(item.name or "").strip()
        if not name:
            continue
        if name.casefold() in ev_fold:
            matched.append(item)
            continue
        stem = Path(name).stem.strip()
        if len(stem) >= 2 and stem.casefold() in ev_fold:
            if item.kind != "image" or (len(stem) >= 3 and not _GENERIC_IMAGE_STEM_RE.fullmatch(stem)):
                matched.append(item)
    return matched


def _attach_materials_to_tasks(
    store,
    db,
    tasks,
    materials,
    *,
    role="",
    running_copies=0,
    running_total=0,
    hashes=None,
    task_count_override=None,
):
    builder = TaskContextBuilder(store.service)
    if hashes is None:
        hashes = {}
    task_count = max(len(tasks), int(task_count_override or 0))
    plans = []
    for task in tasks:
        tid = task["task_uuid"]
        rows = db.execute(
            "SELECT body FROM evidence JOIN source_events USING(event_id) WHERE task_id=?", (tid,)
        ).fetchall()
        ev_text = "\n".join(r[0] for r in rows if r and r[0])
        assigned = _match_task_materials(materials, ev_text, task_count)
        running_copies += len(assigned)
        running_total += sum(m.size_bytes for m in assigned)
        if running_total > parser.MAX_TOTAL_BYTES or running_copies > parser.MAX_ENTRIES:
            raise ValueError("工作区附件总量超限，请分批导入")
        plans.append((task, assigned))
    for task, assigned in plans:
        tid = task["task_uuid"]
        if role:
            personal.assign(db, "task", tid, [role])
        for item in assigned:
            if item.path not in hashes:
                hashes[item.path] = builder.store_material(item.path)
            db.execute("INSERT OR IGNORE INTO attachments VALUES(?,?,?)", (tid, item.name, hashes[item.path]))
        builder.export(tid, task["revision"], db=db)
    return running_copies, running_total


def _folder_extract_candidates(folder):
    candidates = {
        str(p).casefold(): p
        for p in _files(folder)
        if p.suffix.lower() in (".zip", ".md", ".txt")
    }
    selected = []
    for file in candidates.values():
        if file.suffix.lower() == ".md" and str(file.with_suffix(".zip")).casefold() in candidates:
            continue
        selected.append(file)
    if not selected:
        raise ValueError("目录中未找到 ZIP、TXT 或 Markdown 导出文件")
    sizes = [p.stat().st_size for p in selected]
    if (
        len(selected) > parser.MAX_ENTRIES
        or sum(sizes) > parser.MAX_TOTAL_BYTES
        or max(sizes, default=0) > parser.MAX_ENTRY_BYTES
    ):
        raise ValueError("导入文件数量或大小超限")
    return sorted(((p.relative_to(folder).as_posix(), p) for p in selected), key=lambda pair: pair[0].casefold())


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


def _extract(store, db, body, path, directory, *, worker_cfg=None, llm_fn=None):
    from . import paste_extract

    if not path.is_file() or path.suffix.lower() not in (".zip", ".txt", ".md"):
        raise ValueError("提炼仅支持单个 ZIP、TXT 或 Markdown 文件")
    if path.stat().st_size > parser.MAX_ENTRY_BYTES:
        raise ValueError("文件过大")
    sha = file_hash(path)
    source = ("wechat", "self-import", "archive:" + sha)
    if body["mode"] == "extract_commit" and body.get("file_hash") != sha:
        raise ValueError("文件已变化，请重新预览")
    messages, materials = _parse_for_extract(path, directory)
    if file_hash(path) != sha:
        raise ValueError("文件已变化，请重新预览")
    policy, _ = paste_extract.policy_for(db, source, False)
    if not policy["attachments"]:
        materials = []
    chat_title = path.stem
    if body["mode"] == "extract_preview":
        result = paste_extract.preview(
            messages, source, body, db=db, worker_cfg=worker_cfg, llm_fn=llm_fn, chat_name=chat_title
        )
        task_count = len(result["items"])
        for item in result["items"]:
            msg_text = messages[int(item["message_id"])].content
            matched = _match_task_materials(materials, msg_text, task_count)
            item["chat_name"] = chat_title
            item["source_file"] = path.name
            item["matched_attachments"] = [m.name for m in matched]
        return dict(
            result,
            file_hash=sha,
            chat_name=chat_title,
            preview_count=task_count,
            attachments=[dict(name=m.name, size=m.size_bytes, kind=m.kind) for m in materials],
        )
    result = paste_extract.commit(store, db, body, source, messages, chat_title=chat_title)
    preview_count = body.get("preview_count")
    if isinstance(preview_count, bool) or not isinstance(preview_count, int) or preview_count < 0:
        preview_count = len(body.get("items") or [])
    _attach_materials_to_tasks(
        store,
        db,
        result["added_tasks"],
        materials,
        role=body.get("role", ""),
        task_count_override=max(preview_count, len(body.get("items") or [])),
    )
    return result


def _extract_folder(store, db, body, folder, directory, *, worker_cfg=None, llm_fn=None):
    from . import paste_extract

    entries = _folder_extract_candidates(folder)
    file_hashes = {rel: file_hash(p) for rel, p in entries}
    folder_hash = digest([(rel, file_hashes[rel]) for rel, _ in entries])

    if body["mode"] == "extract_preview":
        all_items = []
        file_summaries = []
        attachments_summary = []
        seen_records = list(extraction._dedup_records(db))
        total_messages = 0
        engines_seen = set()
        fallback_reason = ""

        for idx, (rel, path) in enumerate(entries):
            sha = file_hashes[rel]
            source = ("wechat", "self-import", "archive:" + sha)
            policy, _ = paste_extract.policy_for(db, source, False)
            sub_dir = directory / f"f{idx}"
            try:
                messages, materials = _parse_for_extract(path, sub_dir)
            except ValueError:
                file_summaries.append(dict(
                    file=rel, chat_name=path.stem, file_hash=sha,
                    messages_parsed=0, items_count=0, engine_used="skipped", fallback_reason="",
                ))
                continue
            if not messages:
                file_summaries.append(dict(
                    file=rel, chat_name=path.stem, file_hash=sha,
                    messages_parsed=0, items_count=0, engine_used="skipped", fallback_reason="",
                ))
                continue
            if not policy["attachments"]:
                materials = []
            res = paste_extract.preview(
                messages,
                source,
                body,
                db=db,
                worker_cfg=worker_cfg,
                llm_fn=llm_fn,
                chat_name=path.stem,
                extra_seen=seen_records,
            )
            total_messages += res["messages_parsed"]
            engines_seen.add(res["engine_used"])
            if res["fallback_reason"] and not fallback_reason:
                fallback_reason = res["fallback_reason"]
            task_count = len(res["items"])
            matched_names = set()
            for item in res["items"]:
                msg_text = messages[int(item["message_id"])].content
                matched = _match_task_materials(materials, msg_text, task_count)
                matched_names.update(m.name for m in matched)
                enriched = dict(
                    item,
                    source_file=rel,
                    chat_name=path.stem,
                    file_hash=sha,
                    source_id=res["source_id"],
                    source_revision=res["source_revision"],
                    input_hash=res["input_hash"],
                    file_task_count=task_count,
                    matched_attachments=[m.name for m in matched],
                )
                all_items.append(enriched)
                seen_records.append((item["title"], extraction._task_day(item)))
                if len(all_items) > 1000:
                    raise ValueError("候选过多，请拆分目录后分批导入")
            for m in materials:
                if m.name in matched_names:
                    attachments_summary.append(dict(name=m.name, size=m.size_bytes, kind=m.kind, source_file=rel))
            file_summaries.append(dict(
                file=rel,
                chat_name=path.stem,
                file_hash=sha,
                messages_parsed=res["messages_parsed"],
                items_count=task_count,
                engine_used=res["engine_used"],
                fallback_reason=res["fallback_reason"],
            ))

        if digest([(rel, file_hash(p)) for rel, p in entries]) != folder_hash:
            raise ValueError("目录文件已变化，请重新预览")
        if "llm_failed" in engines_seen and "llm" not in engines_seen and not all_items:
            overall_engine = "llm_failed"
        elif "llm" in engines_seen:
            overall_engine = "llm"
        else:
            overall_engine = "rules"
        llm_failed_count = sum(1 for f in file_summaries if f["engine_used"] == "llm_failed")
        return dict(
            items=all_items,
            messages_parsed=total_messages,
            files_scanned=len(entries),
            files=file_summaries,
            engine_used=overall_engine,
            fallback_reason=fallback_reason,
            llm_failed_count=llm_failed_count,
            folder_hash=folder_hash,
            file_hash=folder_hash,
            attachments=attachments_summary,
        )

    expected_hash = body.get("folder_hash") or body.get("file_hash")
    if expected_hash != folder_hash:
        raise ValueError("目录文件已变化，请重新预览")
    items = body.get("items")
    if not isinstance(items, list) or len(items) > 1000 or any(not isinstance(item, dict) for item in items):
        raise ValueError("候选列表无效")

    by_rel = {rel: p for rel, p in entries}
    by_hash = {file_hashes[rel]: rel for rel, _ in entries}
    grouped: dict[str, list[dict]] = {}
    for item in items:
        if item.get("selected", True) is not True:
            continue
        rel = item.get("source_file")
        if not rel and item.get("file_hash") in by_hash:
            rel = by_hash[item["file_hash"]]
        if not rel or rel not in by_rel:
            raise ValueError("候选项来源文件无效，请重新预览")
        if item.get("file_hash") and item["file_hash"] != file_hashes[rel]:
            raise ValueError("目录文件已变化，请重新预览")
        grouped.setdefault(rel, []).append(item)

    all_added = []
    committed_files = []
    running_copies = 0
    running_total = 0
    hashes = {}
    for idx, (rel, path) in enumerate(entries):
        file_items = grouped.get(rel)
        if not file_items:
            continue
        sha = file_hashes[rel]
        source = ("wechat", "self-import", "archive:" + sha)
        policy, _ = paste_extract.policy_for(db, source, False)
        messages, materials = _parse_for_extract(path, directory / f"c{idx}")
        if not policy["attachments"]:
            materials = []
        first = file_items[0]
        expected_sid = first.get("source_id", digest(source))
        expected_rev = first.get("source_revision", 1)
        expected_in_hash = first.get("input_hash")
        for other in file_items[1:]:
            if "source_id" in other and other["source_id"] != expected_sid:
                raise ValueError("来源已变化，请重新预览")
            if "source_revision" in other and other["source_revision"] != expected_rev:
                raise ValueError("来源已变化，请重新预览")
            if "input_hash" in other and expected_in_hash is not None and other["input_hash"] != expected_in_hash:
                raise ValueError("原文已变化，请重新预览")
        commit_body = dict(
            body,
            items=file_items,
            source_id=expected_sid,
            source_revision=expected_rev,
        )
        if "input_hash" in first:
            commit_body["input_hash"] = first["input_hash"]
        else:
            commit_body.pop("input_hash", None)
        res = paste_extract.commit(store, db, commit_body, source, messages, chat_title=path.stem)
        raw_ftc = first.get("file_task_count")
        file_task_count = raw_ftc if isinstance(raw_ftc, int) and not isinstance(raw_ftc, bool) and raw_ftc > 0 else len(file_items)
        running_copies, running_total = _attach_materials_to_tasks(
            store,
            db,
            res["added_tasks"],
            materials,
            role=body.get("role", ""),
            running_copies=running_copies,
            running_total=running_total,
            hashes=hashes,
            task_count_override=max(file_task_count, len(file_items)),
        )
        if res["added_tasks"]:
            committed_files.append(rel)
            all_added.extend(res["added_tasks"])

    if digest([(rel, file_hash(p)) for rel, p in entries]) != folder_hash:
        raise ValueError("导入期间目录文件已变化")
    return dict(added_count=len(all_added), added_tasks=all_added, files_committed=committed_files)


def import_request(store, db, body, revision=None, *, worker_cfg=None, llm_fn=None):
    ref = body.get("task_ref")
    if ref is not None:
        store.service.get(ref, db, revision)
    elif revision not in (0, None):
        raise ValueError("新建任务版本应为 0")
    mode = body.get("mode", "archive")
    if mode in ("extract_preview", "extract_commit"):
        path = body.get("path") or body.get("archive_path")
        folder_path = body.get("folder_path")
        if ref is not None:
            raise ValueError("提炼模式不能附加到已有任务")
        if "content" in body and (path or folder_path or body.get("scan")):
            raise ValueError("文件上传和路径导入不能同时使用")
        if folder_path and path:
            raise ValueError("请选择单个文件或单个目录")
        root = store.db_path.resolve().parent
        with TemporaryDirectory() as tmp:
            if "content" in body:
                file = _upload(body, tmp)
                return _extract(
                    store, db, body, file, Path(tmp) / "materials",
                    worker_cfg=worker_cfg, llm_fn=llm_fn,
                )
            target = _local(folder_path or path)
            if folder_path or body.get("scan") is True or target.is_dir():
                if not target.is_dir():
                    raise ValueError("请选择微信导出目录")
                if root.is_relative_to(target):
                    raise ValueError("导入目录不能包含工作台数据目录")
                return _extract_folder(
                    store, db, body, target, Path(tmp) / "materials",
                    worker_cfg=worker_cfg, llm_fn=llm_fn,
                )
            return _extract(
                store, db, body, target, Path(tmp) / "materials",
                worker_cfg=worker_cfg, llm_fn=llm_fn,
            )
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
