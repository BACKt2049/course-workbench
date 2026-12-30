"""Isolated Mobile To-Do Sync Server (port 5201).

Security architecture:
- Completely isolated from WeChat chat databases (port 5200 never leaves 127.0.0.1).
- Reads/writes ONLY curated to-do items and sync logs in ~/.wechat-agent-bridge/inbox.db.
- Enforces secret access token authentication via HttpOnly cookie or Bearer header
  with timing-safe comparison and per-IP failed-attempt rate limiting.
"""

from __future__ import annotations

import argparse
import hmac
import json
import logging
import os
import secrets
import sys
import threading
import time
from .task_service import public_task, Conflict
from .task_api import TaskAPI
from . import agent_protocol, devices
from datetime import datetime
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .config import DATA_DIR, ensure_data_dirs
from .storage import InboxStore
from .http_client import address_in_use, port_conflict

MOBILE_SYNC_STATE_PATH = DATA_DIR / "mobile_sync.json"
MOBILE_UI_HTML_PATH = Path(__file__).resolve().parent / "mobile_ui.html"
COOKIE_NAME = "wcb_mobile_auth"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 5201

# Fixed paths shared by the local workbench and mobile client. No generic filesystem routes.
CAMPUS_DIR = Path(__file__).with_name("tju")
CAMPUS_ASSETS = {
    "/tju/campus.css": "text/css; charset=utf-8",
    "/tju/campus.js": "text/javascript; charset=utf-8",
    "/tju/wordmark.png": "image/png",
    "/tju/campus.png": "image/png",
    "/tju/theme.css": "text/css; charset=utf-8",
    "/tju/workbench.css": "text/css; charset=utf-8",
    "/tju/mobile.css": "text/css; charset=utf-8",
}

APP_ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">
  <defs>
    <linearGradient id="g" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0%" stop-color="#014c83"/>
      <stop offset="60%" stop-color="#074777"/>
      <stop offset="100%" stop-color="#012e57"/>
    </linearGradient>
  </defs>
  <rect width="128" height="128" rx="30" fill="url(#g)"/>
  <path d="M36 66 L56 86 L94 44" fill="none" stroke="#ffffff" stroke-width="12" stroke-linecap="round" stroke-linejoin="round"/>
</svg>"""

MANIFEST_JSON = {
    "name": "北洋任务工作台",
    "short_name": "北洋待办",
    "description": "微信、QQ、企微与课程任务的个人清单",
    "start_url": "/",
    "display": "standalone",
    "background_color": "#f3f6fa",
    "theme_color": "#014c83",
    "icons": [
        {
            "src": "/icon.svg",
            "sizes": "any",
            "type": "image/svg+xml",
            "purpose": "any maskable",
        }
    ],
}


def load_or_create_mobile_state(
    state_path: Path = MOBILE_SYNC_STATE_PATH,
    *,
    rotate_token: bool = False,
    port: int = DEFAULT_PORT,
) -> dict[str, Any]:
    ensure_data_dirs()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {}
    if state_path.is_file():
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("移动同步配置损坏，已保留原文件")

    if rotate_token or not str(data.get("token") or "").strip():
        data["token"] = secrets.token_urlsafe(18)
        data["token_created_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    data["port"] = int(port)
    data["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    state_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return data


def update_public_url(
    public_url: str,
    state_path: Path = MOBILE_SYNC_STATE_PATH,
) -> dict[str, Any]:
    data = load_or_create_mobile_state(state_path)
    data["public_url"] = public_url.rstrip("/")
    data["magic_url"] = f"{data['public_url']}/?k={data['token']}"
    data["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    state_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return data


class _RateLimiter:
    """Simple per-IP sliding-window failed auth limiter."""

    def __init__(self, max_failures: int = 10, window_sec: float = 300.0):
        self.max_failures = max_failures
        self.window_sec = window_sec
        self._lock = threading.Lock()
        self._hits: dict[str, list[float]] = {}

    def is_blocked(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            arr = [t for t in self._hits.get(key, []) if now - t < self.window_sec]
            self._hits[key] = arr
            return len(arr) >= self.max_failures

    def record_failure(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            arr = [t for t in self._hits.get(key, []) if now - t < self.window_sec]
            arr.append(now)
            self._hits[key] = arr

    def clear(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)


def _tasks_payload(store: InboxStore) -> dict[str, Any]:
    # Legacy routes keep the mobile projection even on the local workbench server.
    tasks = TaskAPI(store, local=False).read(["tasks"], {})["tasks"]
    logs = [dict(synced_at=log.synced_at, status=log.status) for log in store.list_sync_logs(limit=10)]
    todo_cnt = sum(1 for t in tasks if t["status"] != "done")
    done_cnt = sum(1 for t in tasks if t["status"] == "done")
    high_cnt = sum(1 for t in tasks if t["status"] != "done" and t["priority"] == "high")
    return {
        "ok": True,
        "server_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "tasks": tasks,
        "sync_logs": logs,
        "counts": {
            "todo": todo_cnt,
            "done": done_cnt,
            "high": high_cnt,
            "total": len(tasks),
        },
    }


class _MobileHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"
    allow_reuse_port = False

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            super().handle_error(request, client_address)


def _workbench_overflow(store, snapshot):
    """Only the local list needs permissions beyond the bounded agent page."""
    seen = {item["id"] for item in snapshot["items"]}
    if len(seen) >= snapshot["total_active"] + snapshot["total_done"]:
        return []
    with store._connect() as db:
        db.execute("BEGIN")
        if str(db.execute("SELECT seq FROM local_version WHERE id=1").fetchone()[0]) != snapshot["version_seq"]:
            return []  # Never combine grants from two versions.
        runs = agent_protocol._active_handoff_map(db)
        locked = agent_protocol._local_only_task_ids(db)
        rows = []
        for row in db.execute("SELECT * FROM tasks"):
            if row["id"] in seen:
                continue
            task = store._row_to_task(row)
            status = runs.get(task.task_uuid, {}).get("status")
            running = status in ("queued", "running")
            owner, _ = agent_protocol.task_ownership(
                task, active_running=running, handoff_waiting=status == "waiting"
            )
            local_only = task.task_uuid in locked
            rows.append(dict(
                ref=f"@T{task.id}", task_uuid=task.task_uuid, revision=task.revision,
                ownership=owner, local_only=local_only,
                allowed_actions=agent_protocol.allowed_actions(
                    task, local=True, active_running=running, local_only=local_only
                ),
            ))
        return rows


def create_mobile_server(
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    token: str,
    store: InboxStore | None = None,
    ui_html_path: Path = MOBILE_UI_HTML_PATH,
    local: bool = False,
    allow_port_fallback: bool = False,
) -> ThreadingHTTPServer:
    inbox_store = store or InboxStore()
    if local and host != '127.0.0.1':
        raise ValueError("本地任务面板仅允许回环地址")
    service = "local-workbench" if local else "mobile-todo-sync"
    api = TaskAPI(inbox_store,local=local)
    cookie_name = "wcb_local" if local else COOKIE_NAME
    limiter = _RateLimiter()
    expected_token = token.strip()
    if not expected_token:
        raise ValueError("Mobile sync server requires a non-empty access token")

    class MobileTodoHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 15

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Suppress noisy access logs containing query strings
            return

        def parse_request(self):
            # Retire keep-alive connections when the listening session has been replaced.
            if self.server.fileno() < 0:
                self.close_connection = True
                return False
            return super().parse_request()

        def _client_ip(self) -> str:
            forwarded = self.headers.get("CF-Connecting-IP") or self.headers.get("X-Forwarded-For")
            if forwarded:
                return forwarded.split(",")[0].strip()
            return self.client_address[0] if self.client_address else "unknown"

        def _is_https(self) -> bool:
            proto = (self.headers.get("X-Forwarded-Proto") or "").lower()
            cf_visitor = (self.headers.get("CF-Visitor") or "").lower()
            return proto == "https" or '"https"' in cf_visitor

        def _valid_token(self, candidate: str) -> bool:
            if not candidate:
                return False
            return hmac.compare_digest(candidate.encode("utf-8"), expected_token.encode("utf-8"))

        def _extract_auth_token(self) -> str:
            auth_hdr = self.headers.get("Authorization") or ""
            if auth_hdr.startswith("Bearer "):
                return auth_hdr[7:].strip()
            cookie_hdr = self.headers.get("Cookie") or ""
            if cookie_hdr:
                jar = cookies.SimpleCookie()
                try:
                    jar.load(cookie_hdr)
                    if cookie_name in jar:
                        return jar[cookie_name].value.strip()
                except cookies.CookieError:
                    return ""
            return ""

        def _is_authenticated(self) -> bool:
            value = self._extract_auth_token()
            return self._valid_token(value) or (not local and bool(value) and devices.valid(inbox_store,value))

        def _session(self, candidate):
            if local:
                return expected_token if self._valid_token(candidate) else None
            return devices.authenticate(inbox_store.service, candidate, self._valid_token(candidate))

        def _make_cookie_header(self, value: str, *, clear: bool = False) -> str:
            parts = [f"{cookie_name}={value}", "Path=/", "HttpOnly", "SameSite=Strict"]
            if clear:
                parts.append("Max-Age=0")
            else:
                parts.append("Max-Age=2592000")  # 30 days
            if self._is_https():
                parts.append("Secure")
            return "; ".join(parts)

        def _send_bytes(
            self,
            status: int,
            body: bytes,
            content_type: str,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Cache-Control", "no-store")
                if extra_headers:
                    for k, v in extra_headers.items():
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)
            except (ConnectionError, TimeoutError):
                self.close_connection = True

        def _send_json(
            self,
            status: int,
            payload: dict[str, Any],
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, raw, "application/json; charset=utf-8", extra_headers)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            route = urlparse(self.path).path.rstrip("/")
            upload = local and (route.endswith("/attachments") or route == "/api/v1/imports/wechat")
            paste = local and route.startswith("/api/v1/imports/paste/")
            bulk_wechat_scope = local and self.command == "PATCH" and route == "/api/v1/providers/wechat/conversations"
            max_bytes = (28 << 20) if upload else (5 << 20) if paste else (2 << 20) if bulk_wechat_scope else 65536
            if length <= 0 or length > max_bytes:
                return {}
            raw = self.rfile.read(length)
            try:
                parsed = json.loads(raw.decode("utf-8"))
                return parsed if isinstance(parsed, dict) else {}
            except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
                return {}

        def _require_auth(self) -> bool:
            if self._is_authenticated():
                return True
            self._send_json(401, {"ok": False, "error": "Unauthorized"}, {"Connection": "close"})
            # Closing with unread POST bytes can reset the socket on Windows,
            # losing the 401. Discard only a bounded body, without parsing it.
            size = self.headers.get("Content-Length", "")
            if self.command in ("POST", "PATCH") and len(size) <= 5 and size.isdecimal() and int(size) <= 65536:
                self.connection.settimeout(1)
                try:
                    self.rfile.read(int(size))
                except (TimeoutError, ConnectionError):
                    return False
            return False

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path == "/api/health":
                self._send_json(200, {"ok": True, "service": service, "port": self.server.server_port, "pid": os.getpid()})
                return

            if local and path in {
                "/tju/agent_surface.js",
                "/tju/personal.js",
                "/tju/quick_bar.js",
                "/tju/timer_ui.js",
                "/tju/routines_ui.js",
                "/tju/workspaces.js",
                "/tju/categories_ui.js",
            }:
                self._send_bytes(200, (CAMPUS_DIR / path.rsplit("/", 1)[1]).read_bytes(), "text/javascript; charset=utf-8")
                return
            if path in CAMPUS_ASSETS:
                content = (CAMPUS_DIR / path.rsplit("/", 1)[1]).read_bytes()
                self._send_bytes(200, content, CAMPUS_ASSETS[path])
                return

            if path == "/task-client.js":
                raw = Path(__file__).with_name("task_client.js").read_bytes()
                self._send_bytes(200, raw, "text/javascript; charset=utf-8")
                return

            if path == "/manifest.webmanifest":
                raw = json.dumps(MANIFEST_JSON, ensure_ascii=False).encode("utf-8")
                self._send_bytes(200, raw, "application/manifest+json; charset=utf-8")
                return

            if path == "/icon.svg":
                self._send_bytes(200, APP_ICON_SVG.encode("utf-8"), "image/svg+xml; charset=utf-8")
                return

            if path in ("/", "/index.html") or (local and path.startswith("/tasks/")):
                # Magic link login: /?k=<token> -> set HttpOnly cookie and redirect to clean /
                magic_k = (qs.get("k") or [""])[0].strip()
                if magic_k:
                    ip = self._client_ip()
                    if not limiter.is_blocked(ip) and (session := self._session(magic_k)):
                        limiter.clear(ip)
                        self.send_response(302)
                        self.send_header("Location", "/")
                        self.send_header("Set-Cookie", self._make_cookie_header(session))
                        self.send_header("Cache-Control", "no-store")
                        self.send_header("Referrer-Policy", "no-referrer")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    limiter.record_failure(ip)

                html_text = ui_html_path.read_text(encoding="utf-8")
                authed_flag = "true" if self._is_authenticated() else "false"
                html_text = html_text.replace("__INITIAL_AUTH__", authed_flag)
                self._send_bytes(200, html_text.encode("utf-8"), "text/html; charset=utf-8")
                return

            if path.startswith("/api/v1/"):
                return self._v1()
            if path == "/api/tasks":
                if not self._require_auth():
                    return
                self._send_json(200, _tasks_payload(inbox_store))
                return

            self._send_json(404, {"ok": False, "error": "Not found"})

        def do_PATCH(self):
            return self._v1()

        def _v1(self):
            try:
                parsed = urlparse(self.path)
                parts = parsed.path.strip("/").split("/")
                snapshot = local and parts == ["api", "v1", "agent", "snapshot"]
                context = local and parts[:4] == ["api", "v1", "agent", "tasks"]
                if snapshot or context or parts[:3] in (["api", "v1", "system"], ["api", "v1", "rsi"]):
                    host = self.headers.get("Host")
                    if (not local or self.client_address[0] != "127.0.0.1"
                            or len(self.headers.get_all("Host", [])) != 1
                            or len(self.headers.get_all("Origin", [])) > 1
                            or host not in {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
                            or self.headers.get("Origin", f"http://{host}") != f"http://{host}"
                            or any(h.lower().startswith(("forwarded", "x-forwarded-", "cf-connecting-ip", "x-real-ip"))
                                   for h in self.headers)):
                        self.close_connection = True
                        if self.command != "GET":
                            self._read_json_body()
                        raise PermissionError()
                if not self._require_auth():
                    return
                if self.command != "GET" and self.headers.get_content_type() != "application/json":
                    raise ValueError()
                payload = api.request(self.command,self.path,
                            self._read_json_body() if self.command != "GET" else None,
                            self.headers.get("Idempotency-Key",""))
                query = parse_qs(parsed.query) if snapshot else {}
                if (snapshot and payload.get("surface") == "http_local" and query.get("workbench") == ["1"]
                        and query.get("include_done") == ["1"] and query.get("limit") == ["100"]):
                    payload["workbench_rows"] = _workbench_overflow(inbox_store, payload)
                self._send_json(200, {"ok":True,**payload})
            except (ConnectionError, TimeoutError):
                self.close_connection = True
            except Conflict as exc:
                hint = agent_protocol.conflict_details(exc) if parts[2:3] in (["tasks"], ["agent"]) else {}
                self._send_json(409, {"ok": False, "error": str(exc), "current": exc.current, **hint})
            except KeyError:
                self._send_json(404,{"ok":False,"error":"记录或接口不存在"})
            except PermissionError:
                self._send_json(403,{"ok":False,"error":"此来源或客户端无权限"})
            except (ValueError, TypeError, AttributeError) as exc:
                diagnosis = getattr(exc, "diagnosis", None)
                if local and isinstance(exc, ValueError) and isinstance(diagnosis, dict):
                    self._send_json(400, dict(ok=False, error=str(exc), code=diagnosis["code"], diagnosis=diagnosis))
                else:
                    self._send_json(400, {"ok": False, "error": "请核对字段、版本和操作键"})
            except Exception as exc:
                group = self.path.partition("?")[0].removeprefix("/api/v1/").partition("/")[0]
                if group not in {
                    "tasks", "routines", "workspaces", "reminders", "roles", "timer",
                    "sources", "campus", "runs", "results", "patrols", "imports", "setup", "version", "providers", "system",
                }:
                    group = "*"
                logging.warning("%s /api/v1/%s/* %s", self.command, group, type(exc).__name__)
                self._send_json(500,{"ok":False,"error":"操作失败，数据未确认，请重试"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path

            if path.startswith("/api/v1/"):
                return self._v1()
            if path == "/api/auth":
                ip = self._client_ip()
                if limiter.is_blocked(ip):
                    self._send_json(429, {"ok": False, "error": "尝试次数过多，请 5 分钟后再试"})
                    return
                body = self._read_json_body()
                candidate = str(body.get("token") or "").strip()
                if session := self._session(candidate):
                    limiter.clear(ip)
                    self._send_json(
                        200,
                        {"ok": True},
                        extra_headers={"Set-Cookie": self._make_cookie_header(session)},
                    )
                    return
                limiter.record_failure(ip)
                self._send_json(401, {"ok": False, "error": "访问口令不正确"})
                return

            if path == "/api/logout":
                with inbox_store._connect() as db:
                    db.execute("DELETE FROM devices WHERE token_hash=?",(devices.fingerprint(self._extract_auth_token()),))
                self._send_json(
                    200,
                    {"ok": True},
                    extra_headers={"Set-Cookie": self._make_cookie_header("", clear=True)},
                )
                return

            if not self._require_auth():
                return

            if path == "/api/tasks":
                body = self._read_json_body()
                title = str(body.get("title") or "").strip()
                if not title:
                    self._send_json(400, {"ok": False, "error": "待办标题不能为空"})
                    return
                priority = str(body.get("priority") or "normal").strip().lower()
                if priority not in ("high", "normal", "low"):
                    priority = "normal"
                task, created = inbox_store.add_task(
                    title=title,
                    detail=str(body.get("detail") or "").strip(),
                    deadline=str(body.get("deadline") or "").strip(),
                    priority=priority,
                    source_title="手机端添加", source_platform="manual",
                    deduplicate=False,
                )
                with inbox_store._connect() as db:
                    row = TaskAPI._redact_remote(db, public_task(task))
                self._send_json(200, {"ok": True, "created": created, "task": row})
                return

            if path == "/api/tasks/clear-done":
                removed = inbox_store.clear_completed_tasks()
                self._send_json(200, {"ok": True, "removed": removed})
                return

            # /api/tasks/<id>/toggle
            parts = [p for p in path.split("/") if p]
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "tasks" and parts[3] == "toggle":
                try:
                    task_id = int(parts[2])
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "Invalid task id"})
                    return
                body = self._read_json_body()
                if type(body.get("done")) is not bool:
                    return self._send_json(400,{"ok":False,"error":"需要明确目标状态"})
                done = body["done"]
                try:
                    service = inbox_store.service
                    with service.transaction() as db:
                        task = service.get(task_id, db)
                        if task.delivery_status != "pending":
                            task = service.change(task_id, "complete" if done else "restore", actor="mobile", db=db)
                except KeyError:
                    return self._send_json(404,{"ok":False})
                self._send_json(200, {"ok": True, "id": task_id, "done": task.finished,
                                      "delivery_status": task.delivery_status})
                return

            self._send_json(404, {"ok": False, "error": "Not found"})

        def do_DELETE(self) -> None:
            if urlparse(self.path).path.startswith("/api/v1/system/"):
                return self._v1()
            if not self._require_auth():
                return
            parsed = urlparse(self.path)
            parts = [p for p in parsed.path.split("/") if p]
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "tasks":
                try:
                    task_id = int(parts[2])
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "Invalid task id"})
                    return
                try:
                    inbox_store.delete_task(task_id)
                except KeyError:
                    return self._send_json(404,{"ok":False})
                self._send_json(200, {"ok": True, "id": task_id})
                return
            self._send_json(404, {"ok": False, "error": "Not found"})

    port = int(port)
    try:
        return _MobileHTTPServer((host, port), MobileTodoHandler)
    except OSError as exc:
        if not port or not address_in_use(exc):
            raise
        if not allow_port_fallback:
            raise port_conflict(port, service) from exc
        server = _MobileHTTPServer((DEFAULT_HOST, 0), MobileTodoHandler)
        logging.warning("端口 %d 已占用，回环服务改用 %d", port, server.server_port)
        return server


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(prog="mobile-todo-server")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--rotate-token", action="store_true")
    parser.add_argument("--show-token", action="store_true")
    args = parser.parse_args(argv)

    state = load_or_create_mobile_state(rotate_token=args.rotate_token, port=args.port)
    token = str(state["token"])

    if args.show_token:
        print(json.dumps({"ok": True, "port": args.port, "token": token, "public_url": state.get("public_url", "")}, ensure_ascii=False))
        return 0

    server = create_mobile_server(host=args.host, port=args.port, token=token)
    print(f"Mobile To-Do Sync Server running at http://{args.host}:{args.port}", flush=True)
    print(f"Protected by secret token (saved in {MOBILE_SYNC_STATE_PATH})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
