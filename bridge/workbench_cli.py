"""CLI, loopback web host and scoped JSON-RPC tools for the local task store."""

from dataclasses import dataclass, field
import json
import logging
from http.server import ThreadingHTTPServer
from pathlib import Path
import secrets
import sys
import threading
import time
import webbrowser

from . import devices, ingestion, extraction, recovery
from .config import INBOX_DB_PATH, BUNDLES_DIR
from .course import read_export
from .parser import build_bundle
from .storage import InboxStore
from .task_api import TaskAPI
from .task_workspace import TaskContextBuilder, file_hash
from .task_service import Conflict, digest, encode, now


@dataclass
class _WebHost:
    server: ThreadingHTTPServer
    token: str = field(repr=False)
    thread: threading.Thread
    port: int
    restarts: int

    def __iter__(self):
        # Older desktop smoke runners unpack (server, token).
        return iter((self.server, self.token))


_servers = {}
_server_lock = threading.RLock()


def _is_server_alive(entry):
    from .http_client import health_matches

    return (entry.thread.is_alive() and entry.server.fileno() >= 0
            and health_matches(entry.port, "local-workbench"))


def is_web_entry_live(db_path):
    with _server_lock:
        entry = _servers.get(db_path)
        return bool(entry and entry.thread.is_alive() and entry.server.fileno() >= 0)


def close_web(db_path=None):
    with _server_lock:
        for key in list(_servers) if db_path is None else [db_path]:
            entry = _servers.pop(key, None)
            if entry:
                if entry.thread.is_alive():
                    entry.server.shutdown()
                    entry.thread.join(timeout=1)
                entry.server.server_close()


def _watch(monitor, stop):
    next_report = 0
    while not stop.wait(2.5):
        try:
            monitor.tick()
        except Exception as exc:
            if time.monotonic() >= next_report:
                logging.warning("成果监控异常 %s", type(exc).__name__)
                next_report = time.monotonic() + 60


def open_web(store, port=0, foreground=False, *, embed=False, force_restart=False):
    from .mobile_todo_server import create_mobile_server

    with _server_lock:
        entry = _servers.get(store.db_path)
        if not entry or force_restart or not _is_server_alive(entry):
            close_web(store.db_path)
            token = secrets.token_urlsafe(32)
            server = create_mobile_server(
                store=store, token=token, port=port, local=True, allow_port_fallback=True,
                ui_html_path=Path(__file__).with_name("workbench.html"),
            )
            thread = threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True)
            entry = _WebHost(server, token, thread, server.server_port, entry.restarts + 1 if entry else 0)
            try:
                thread.start()
            except RuntimeError:
                server.server_close()
                raise
            _servers[store.db_path] = entry
            if not _is_server_alive(entry):
                close_web(store.db_path)
                raise OSError("本地工作台启动后健康检查失败")
    url = f"http://127.0.0.1:{entry.port}/"
    if embed:
        return url + "?k=" + entry.token
    if foreground:
        from .campus.connections import sessions
        sessions(store.service).startup()
    webbrowser.open(url + "?k=" + entry.token)
    if foreground:
        print("本地工作台已启动", url, flush=True)
        from .actions import ActionService
        from .handoffs import Monitor
        monitor = Monitor(ActionService(store.service))
        stop = threading.Event()

        threading.Thread(target=_watch, args=(monitor, stop), daemon=True).start()
        try:
            while entry.thread.is_alive():
                entry.thread.join(0.5)
        finally:
            stop.set()
            with _server_lock:
                if _servers.get(store.db_path) is entry:
                    close_web(store.db_path)


def ingest(args, store):
    manifest = (
        json.loads(Path(args.ingest_manifest).read_text(encoding="utf-8-sig")) if args.ingest_manifest else {}
    )
    text = args.text or manifest.get("text", "")
    paths = args.ingest or manifest.get("file_paths") or manifest.get("files") or []
    if not text and not paths:
        raise ValueError("清单缺少 text 或 file_paths")
    if args.self_list:
        if paths and (text or len(paths) != 1):
            raise ValueError("本人清单请提供一段文字或一个纯文本文件")
        if not text and len(paths) == 1:
            text = Path(paths[0]).read_text(encoding="utf-8-sig")
        tasks = extraction.import_list(
            store,
            text.strip(),
            "manual",
            args.source,
            args.event_id or manifest.get("event_id"),
            manifest.get("time"),
        )
        return {"task_ids": [t["task_uuid"] for t in tasks]}
    if not isinstance(paths, list) or any(
        not Path(path).is_file() or Path(path).is_symlink() for path in paths
    ):
        raise ValueError("请选择存在的普通文件或 ZIP")
    fingerprint = digest([text, [(Path(p).name, file_hash(Path(p))) for p in paths]])
    event = str(args.event_id or manifest.get("event_id") or fingerprint)
    key = ("import", "manual", args.source, "bundle", event)
    builder = TaskContextBuilder(store.service)
    with store.service.transaction() as db:
        sid = ingestion.register(db, *key[:3], args.source)
        policy = ingestion.validate_policy(
            json.loads(db.execute("SELECT policy FROM sources WHERE source_id=?", (sid,)).fetchone()[0])
        )
        if policy["collection"] != "on" or policy["mode"] == "list":
            raise ValueError("此来源暂停采集或只允许本人清单")
        prior = store.service.lookup(db, key)
        if prior:
            if prior["version"] != fingerprint:
                raise ValueError("该导入编号已有不同材料")
            previous = store.service.get(prior["task_id"], db)
            return {"bundle_id": previous.source_bundle_id, "task_ids": []}
        bundle = build_bundle(bundles_root=BUNDLES_DIR, source=args.source, text=text, file_paths=paths)
        store.save_bundle(bundle, db=db)
        body = text or bundle.plain_text or bundle.title
        ingestion.stage(
            db, sid, [dict(text=body, sender="导入", time=manifest.get("time") or now(), msg_id=event)]
        )
        title = "整理导入材料" if paths else "核对导入的聊天记录"
        task, _ = store.service.create(
            db=db,
            source=key,
            actor="import",
            title=title,
            decision="candidate",
            source_platform="import",
            source_title=args.source,
            source_bundle_id=bundle.bundle_id,
        )
        db.execute("UPDATE task_sources SET version=? WHERE task_id=?", (fingerprint, task.task_uuid))
        eid = digest([sid, event])
        if policy["retain_days"] and body.strip():
            db.execute(
                """INSERT INTO evidence SELECT ?,event_id,body FROM source_events
                        WHERE event_id=? AND body!=''""",
                (task.task_uuid, eid),
            )
        if policy["attachments"]:
            for item in bundle.attachments:
                task = builder.attach(task.id, item.path, task.revision, db=db)
        db.execute("UPDATE source_events SET state='done' WHERE event_id=?", (eid,))
        ingestion.expire(db, sid, policy)
    return {"bundle_id": bundle.bundle_id, "task_ids": [task.task_uuid]}


def rpc(api, request):
    method = request["method"]
    params = request.get("params", {})
    if method == "initialize":
        return dict(
            protocolVersion="2025-03-26",
            capabilities={"tools": {}},
            serverInfo={"name": "task-workbench", "version": "1"},
        )
    if method == "ping":
        return {}
    if method == "tools/list":

        def tool(name, description, **fields):
            return dict(
                name=name,
                description=description,
                inputSchema=dict(
                    type="object",
                    required=list(fields),
                    properties={k: dict(type=v) for k, v in fields.items()},
                    additionalProperties=False,
                ),
            )

        return {
            "tools": [
                tool("tasks", "列出任务摘要"),
                tool("context", "读取指定任务摘要与时间", task_id="string"),
                tool(
                    "snooze",
                    "将指定任务提醒延后 30 分钟",
                    task_id="string",
                    expected_revision="integer",
                    op_id="string",
                ),
            ]
        }
    if method != "tools/call":
        raise KeyError(method)
    args = params.get("arguments", {})
    name = params["name"]
    from uuid import UUID

    if name == "tasks":
        data = api.request("GET", "/api/v1/tasks")
    elif name == "context":
        data = api.request("GET", "/api/v1/tasks/" + str(UUID(args["task_id"])))
    elif name == "snooze":
        data = api.request(
            "POST",
            "/api/v1/tasks/" + str(UUID(args["task_id"])) + "/actions",
            {"action": "snooze", "expected_revision": args["expected_revision"]},
            args["op_id"],
        )
    else:
        raise KeyError(name)
    return {"content": [{"type": "text", "text": encode(data)}]}


def serve_mcp(store):
    api = TaskAPI(store)
    for line in sys.stdin:
        response = {"jsonrpc": "2.0", "id": None}
        try:
            request = json.loads(line)
            if "id" not in request:
                continue
            response["id"] = request["id"]
            response["result"] = rpc(api, request)
        except Exception as exc:
            response["error"] = {"code": -32602, "message": type(exc).__name__}
        print(encode(response), flush=True)


def options(parser):
    parser.add_argument("--self-list", action="store_true", help="标注本人清单，离线逐条导入")
    parser.add_argument("--event-id", help="导入事件 ID，同名新一期使用新 ID")
    parser.add_argument("--course-import", metavar="FILE")
    parser.add_argument("--account-key")
    parser.add_argument("--web", action="store_true", help="启动本机 Web 工作台和提醒中心（今天 → 提醒中心）")
    parser.add_argument("--web-port", type=int, default=0)
    parser.add_argument("--task-mcp", action="store_true")
    parser.add_argument("--task-api", nargs=2, metavar=("METHOD", "PATH"))
    parser.add_argument("--sync-wechat-once", action="store_true", help="按已授权范围手动同步一次微信，仅输出状态和计数")
    parser.add_argument("--body", default="{}")
    parser.add_argument("--op-id")
    parser.add_argument("--pair", action="store_true", help="生成五分钟一次性手机配对码")
    parser.add_argument("--devices", action="store_true")
    parser.add_argument("--revoke")
    parser.add_argument("--backup")
    parser.add_argument("--restore", nargs=2, metavar=("BACKUP", "NEW_DIR"))


def handle(args):
    if not any(
        [
            args.ingest,
            args.ingest_manifest,
            args.text,
            args.course_import,
            args.web,
            args.task_mcp,
            args.task_api,
            args.sync_wechat_once,
            args.pair,
            args.devices,
            args.revoke,
            args.backup,
            args.restore,
        ]
    ):
        return None
    for stream in (sys.stdout, sys.stdin):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    try:
        if args.backup:
            result = recovery.backup(INBOX_DB_PATH, args.backup)
        elif args.restore:
            result = recovery.restore(*args.restore)
        else:
            store = InboxStore()
            if args.web:
                open_web(store, args.web_port, foreground=True)
                return 0
            if args.task_mcp:
                serve_mcp(store)
                return 0
            if args.sync_wechat_once:
                from .auto_todo_worker import read_worker_config, run_single_cycle

                report = run_single_cycle(read_worker_config(), store=store, ignore_quiet_hours=True)
                result = {k: report[k] for k in ("ok", "skip_code", "sessions_checked", "saved", "added_count")
                          if k in report}
            elif args.course_import:
                result = read_export(args.course_import, store.service, args.account_key)
            elif args.task_api:
                api = TaskAPI(store, local=True)
                result = api.request(*args.task_api, body=json.loads(args.body), key=args.op_id, wait=True)
                if result.get("run_id"):
                    result = api.actions.get(result["run_id"])
            elif args.pair or args.devices or args.revoke:
                with store._connect() as db:
                    if args.pair:
                        result = {"pairing_code": devices.issue(db, "pair"), "ttl": 300}
                    elif args.revoke:
                        result = {
                            "revoked": db.execute(
                                "DELETE FROM devices WHERE device_id=?", (args.revoke,)
                            ).rowcount
                        }
                    else:
                        result = {
                            "devices": [
                                dict(r)
                                for r in db.execute("SELECT device_id,kind,created_at,expires FROM devices")
                            ]
                        }
            else:
                result = ingest(args, store)
        print(encode(result))
        return 1 if args.sync_wechat_once and result.get("ok") is False else 0
    except Conflict as exc:
        print(encode({"error": str(exc), "current": exc.current}))
        return 2
    except Exception as exc:
        print(
            encode(
                {
                    "error": type(exc).__name__,
                    "message": str(exc) if isinstance(exc, ValueError) else "操作失败，请检查输入或配置",
                }
            )
        )
        return 1
