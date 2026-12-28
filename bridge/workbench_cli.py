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
from urllib.parse import urlencode

from . import __version__, agent_protocol, agent_work, devices, ingestion, extraction, recovery, t3_feedback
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


def rpc(api, request, *, collaboration=False):
    try:
        return _rpc(api, request, collaboration)
    except Conflict as exc:
        current = None
        if exc.current:
            current = agent_protocol.agent_task_context(
                api.store, exc.current["task_uuid"], surface="mcp", collaboration=collaboration
            )["task"]
        error = {"status": 409, "error": "Conflict", "current": current, **agent_protocol.conflict_details(exc)}
        return {"isError": True, "content": [{"type": "text", "text": encode(error)}]}


def _rpc(api, request, collaboration):
    method = request["method"]
    params = request.get("params", {})
    if method == "initialize":
        return dict(
            protocolVersion="2025-03-26",
            capabilities={"tools": {}},
            serverInfo={"name": "task-workbench", "version": __version__},
            instructions=(t3_feedback.GUIDE if collaboration else "") + agent_protocol.START_HERE
                         + (agent_work.GUIDE if collaboration else ""),
        )
    if method == "ping":
        return {}
    if method == "tools/list":

        def tool(name, description, required=None, **fields):
            req = list(fields) if required is None else list(required)
            write = name in ("snooze", "propose_task") or name in agent_work.TOOLS
            return dict(
                name=name,
                annotations=dict(readOnlyHint=not write, destructiveHint=False,
                                 idempotentHint=True, openWorldHint=False),
                description=description,
                inputSchema=dict(
                    type="object",
                    required=req,
                    properties={k: v if isinstance(v, dict) else dict(type=v) for k, v in fields.items()},
                    additionalProperties=False,
                ),
            )

        task_id = {"type": ["string", "integer"], "description": "从 snapshot 复制 @T<id>、数字 ID 或 UUID"}
        op_id = {"type": "string", "minLength": 1, "maxLength": 200,
                 "description": "每次新操作使用唯一值。仅重试完全相同的请求时复用"}
        tools = [
            tool("agent_skill", "读取北洋工作台自描述 AI 协议、红线与恢复指南"),
            tool(
                "snapshot",
                "首选入口。按 ownership 或 group_key 筛选，view=compact 节省上下文。按 next_cursor 翻页至 null。",
                required=[],
                **agent_protocol.SNAPSHOT_FIELDS,
                **(agent_work.FILTER if collaboration else {}),
            ),
            tool("tasks", "列出未取消、未忽略的任务，含已完成项。长队列请用 snapshot 分页"),
            tool("context", "读取单条任务最新版本、归属、可用动作及下一步建议", task_id=task_id),
            tool(
                "propose_task",
                "提交一条待人工确认的候选任务草稿（永不绕过人工直接接纳）",
                required=["title", "op_id"],
                title={"type": "string", "minLength": 1, "maxLength": 500},
                detail="string",
                deadline="string",
                priority={"type": "string", "enum": ["high", "normal", "low"]},
                reason="string",
                proposed_by="string",
                op_id=op_id,
            ),
            tool(
                "snooze",
                "将指定任务提醒延后 30 分钟",
                task_id=task_id,
                expected_revision={"type": "integer", "minimum": 1, "description": "从 context 读取的当前 revision"},
                op_id=op_id,
            ),
        ]
        if collaboration:
            tools.extend(agent_work.tool_specs(tool, task_id, op_id))
            tools.append(tool(t3_feedback.TOOL, "仅凭工作台通知编号复核交回状态。不可据此读取任务、认领或提交。",
                              event_id={"type": "string", "pattern": "^[0-9a-f]{32}$"}))
        if api.local:
            tools.append(tool("rsi_summary", "读取本机脱敏 RSI 纠错统计（不含聊天原文）"))
        return {"tools": tools}
    if method != "tools/call":
        raise KeyError(method)
    args = params.get("arguments", {})
    name = params["name"]

    if not isinstance(args, dict):
        raise ValueError("工具参数必须为对象")

    if name in ("agent_skill", "tasks", "rsi_summary") and args:
        raise ValueError("该工具不接受参数")
    if name == "agent_skill":
        data = {"skill": agent_protocol.agent_skill_guide(collaboration=collaboration)}
    elif name == "snapshot":
        fields = agent_protocol.SNAPSHOT_FIELDS | (agent_work.FILTER if collaboration else {})
        for key, value in args.items():
            field = fields.get(key)
            if not field or type(value) is not (int if field["type"] == "integer" else str):
                raise ValueError("snapshot 参数名或类型无效")
            if "enum" in field and value not in field["enum"]:
                raise ValueError("snapshot 参数值无效")
        if collaboration:
            options = dict(args)
            for key in ("include_done", "claimable_only"):
                options[key] = bool(options.get(key, 0))
            data = agent_protocol.agent_snapshot(api.store, surface="mcp", collaboration=True, **options)
        else:
            data = api.request("GET", "/api/v1/agent/snapshot?" + urlencode(dict(args, surface="mcp")))
    elif name == "tasks":
        data = agent_protocol.mcp_tasks(api.store, collaboration=collaboration)
    elif name == "context":
        if set(args) != {"task_id"}:
            raise ValueError("context 仅需要 task_id")
        data = agent_protocol.agent_task_context(api.store, args["task_id"], surface="mcp", collaboration=collaboration)
    elif name == t3_feedback.TOOL:
        if not collaboration:
            raise PermissionError("需要协作模式")
        if set(args) != {"event_id"}:
            raise ValueError("resolve_event 仅需要 event_id")
        data = t3_feedback.resolve(api.store, args["event_id"])
    elif name in agent_work.TOOLS:
        if not collaboration:
            raise PermissionError("需要协作模式")
        data = agent_work.execute(api.s, name, args)
    elif name == "propose_task":
        if "expected_revision" in args or not all(isinstance(value, str) for value in args.values()):
            raise ValueError("提议只接受字符串字段，不可指定 expected_revision")
        op_id = args.get("op_id", "")
        proposal = {k: v for k, v in args.items() if k != "op_id"}
        proposal["expected_revision"] = 0
        if "priority" in proposal and proposal["priority"] not in ("high", "normal", "low"):
            raise ValueError("无效优先级")
        # Even a privileged MCP server must recheck cached drafts through the remote projection.
        data = TaskAPI(api.store).request("POST", "/api/v1/agent/proposals", proposal, op_id)
    elif name == "snooze":
        if set(args) != {"task_id", "expected_revision", "op_id"}:
            raise ValueError("snooze 需要 task_id、expected_revision 和 op_id")
        ref = agent_protocol.resolve_task_ref(args["task_id"])
        data = agent_protocol.mcp_snooze(api.s, ref, args["expected_revision"], args["op_id"])
    elif name == "rsi_summary":
        if not api.local:
            raise PermissionError("仅本地模式可读取 RSI 统计")
        data = api.request("GET", "/api/v1/rsi/summary")
    else:
        raise KeyError(name)
    return {"content": [{"type": "text", "text": encode(data)}]}


def _rpc_error(exc, request):
    # Do not echo IDs from task arguments, input values, server paths or exception messages.
    params = request.get("params", {})
    name = params.get("name") if isinstance(params, dict) else None
    if isinstance(exc, PermissionError):
        code, kind = -32003, "forbidden"
    elif isinstance(exc, KeyError):
        if request.get("method") != "tools/call":
            code, kind = -32601, "unknown_method"
        elif name in ("context", "snooze") or name in agent_work.TOOLS:
            code, kind = -32004, "task_not_found"
        else:
            code, kind = -32602, "unknown_tool"
    elif isinstance(exc, ValueError):
        code, kind = -32602, "invalid_arguments"
    else:
        code, kind = -32603, "internal_error"
    return {"code": code, "message": kind, "data": agent_protocol.recovery_hint(kind)}


def serve_mcp(store, *, collaboration=False):
    api = TaskAPI(store)
    for line in sys.stdin:
        response = {"jsonrpc": "2.0", "id": None}
        try:
            request = json.loads(line)
        except (ValueError, RecursionError):
            response["error"] = dict(code=-32700, message="invalid_json", data=agent_protocol.recovery_hint("invalid_json"))
        else:
            if (not isinstance(request, dict) or not isinstance(request.get("method"), str)
                    or request.get("jsonrpc", "2.0") != "2.0"
                    or type(request.get("id")) not in (int, str, type(None))):
                response["error"] = dict(code=-32600, message="invalid_request",
                                         data=agent_protocol.recovery_hint("invalid_request"))
            elif "id" not in request:
                continue
            else:
                response["id"] = request["id"]
                try:
                    params = request.get("params", {})
                    if not isinstance(params, dict) or (request["method"] == "tools/call"
                                                        and not isinstance(params.get("name"), str)):
                        raise ValueError("工具参数无效")
                    response["result"] = rpc(api, request, collaboration=collaboration)
                except Exception as exc:
                    response["error"] = _rpc_error(exc, request)
        print(encode(response), flush=True)


def options(parser):
    parser.add_argument("--self-list", action="store_true", help="标注本人清单，离线逐条导入")
    parser.add_argument("--event-id", help="导入事件 ID，同名新一期使用新 ID")
    parser.add_argument("--course-import", metavar="FILE")
    parser.add_argument("--account-key")
    parser.add_argument("--web", action="store_true", help="启动本机 Web 工作台和提醒中心（今天 → 提醒中心）")
    parser.add_argument("--web-port", type=int, default=0)
    parser.add_argument("--task-mcp", action="store_true", help="启动任务 MCP 标准输入输出服务，先调用 snapshot")
    parser.add_argument("--agent-skill", action="store_true", help="输出面向 AI Agent 的自描述操作契约与红线手册")
    parser.add_argument("--task-api", nargs=2, metavar=("METHOD", "PATH"), help="本机 API，先读 GET /api/v1/agent/manifest")
    parser.add_argument("--sync-wechat-once", action="store_true", help="按已授权范围手动同步一次微信，仅输出状态和计数")
    parser.add_argument("--body", default="{}", help="任务 API 请求的 JSON 对象")
    parser.add_argument("--op-id", help="写操作幂等键，重试相同请求时复用")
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
            args.agent_skill,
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
        if args.agent_skill:
            from .agent_protocol import agent_skill_guide

            print(agent_skill_guide(), flush=True)
            return 0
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
                body = json.loads(args.body)
                if not isinstance(body, dict):
                    raise ValueError("请求正文需要 JSON 对象")
                result = api.request(*args.task_api, body=body, key=args.op_id, wait=True)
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
        current = exc.current
        if args.task_api and current:
            with store._connect() as db:
                TaskAPI._redact_remote(db, current)
        print(encode({"error": str(exc), "current": current, **agent_protocol.conflict_details(exc)}))
        return 2
    except Exception as exc:
        if args.task_api:
            if isinstance(exc, json.JSONDecodeError):
                code = "invalid_json"
            elif isinstance(exc, PermissionError):
                code = "forbidden"
            elif isinstance(exc, KeyError):
                code = "task_not_found"
            else:
                code = "invalid_arguments" if isinstance(exc, (ValueError, TypeError)) else "internal_error"
            print(encode(dict(error=type(exc).__name__, message="请核对命令和任务状态",
                              **agent_protocol.recovery_hint(code))))
            return 1
        print(
            encode(
                {
                    "error": type(exc).__name__,
                    "message": str(exc) if isinstance(exc, ValueError) else "操作失败，请检查输入或配置",
                }
            )
        )
        return 1
