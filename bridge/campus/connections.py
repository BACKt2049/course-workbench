"""Each provider gets one background job per workbench. QR images live in memory only."""

import json
import os
import sys
import threading
from . import platforms
from .model import SITES, apply_snapshot
from ..task_service import encode, now, uid
from ..task_workspace import inside


def session_path(service, site):
    if site not in SITES:
        raise KeyError(site)
    return inside(service.store.db_path.resolve().parent, "campus-sessions/" + site + ".session")


def save_session(path, state):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    value = encode(state).encode()
    if sys.platform == "win32":
        import win32crypt

        value = win32crypt.CryptProtectData(value, "Campus", None, None, None, 1)
    tmp = path.with_name(uid() + ".tmp")
    try:
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(value)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def read_session(path):
    try:
        raw = path.read_bytes()
        if sys.platform == "win32":
            import win32crypt

            raw = win32crypt.CryptUnprotectData(raw, None, None, None, 1)[1]
        return json.loads(raw)
    except Exception as e:
        raise platforms.LoginRequired() from e


class Connections:
    def __init__(self, service):
        self.service = service
        self.lock = threading.RLock()
        self.jobs = {}
        self.recent = {}

    def status(self):
        with self.service.store._connect() as db:
            previous = {
                r["provider"]: dict(r)
                for r in db.execute("SELECT provider,state,message,last_success FROM course_sync")
            }
        with self.lock:
            result = {}
            for site, label in SITES.items():
                saved = session_path(self.service, site).is_file()
                item = previous.get(
                    site,
                    dict(
                        state="ready" if saved else "offline", message="已保存登录" if saved else "尚未登录"
                    ),
                )
                if site in self.jobs:
                    item.update(self.jobs[site]["view"])
                result[site] = dict(item, connected=saved, label=label, busy=site in self.jobs)
            return result

    def startup(self):
        for site in SITES:
            if session_path(self.service, site).is_file():
                self.start(site, "sync", uid())

    def start(self, site, action, key):
        path = session_path(self.service, site)
        with self.lock:
            if key in self.recent:
                if self.recent[key] != (site, action):
                    raise ValueError()
                return {"started": False}
            if action == "cancel":
                if site in self.jobs:
                    self.jobs[site]["cancel"].set()
                    self.jobs[site]["view"] = dict(state="cancel", message="正在取消")
            elif site in self.jobs:
                return {"started": False}
            elif action == "logout":
                path.unlink(missing_ok=True)
                with self.service.transaction() as db:
                    self.record(db, site, "offline", "已退出，课程数据保留")
            elif action in ("login", "sync"):
                if action == "sync" and not path.is_file():
                    raise ValueError("请先扫码")
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                job = dict(
                    path=path, cancel=threading.Event(), view=dict(state="opening", message="正在打开平台")
                )
                self.jobs[site] = job
                threading.Thread(
                    target=self._run, args=(site, action, job), daemon=True, name="campus-" + site
                ).start()
            else:
                raise KeyError(action)
            self.recent[key] = (site, action)
            if len(self.recent) > 100:
                self.recent.pop(next(iter(self.recent)))
            return {"started": True}

    @staticmethod
    def record(db, site, state, message, account=""):
        stamp = now()
        success = stamp if state in ("success", "partial") else ""
        db.execute(
            """INSERT INTO course_sync VALUES(?,?,?,?,?,?) ON CONFLICT(provider) DO UPDATE SET
          state=excluded.state,message=excluded.message,updated=excluded.updated,
          last_success=coalesce(nullif(excluded.last_success,''),last_success),
          account=coalesce(nullif(excluded.account,''),account)""",
            (site, account, success, state, message, stamp),
        )

    def _run(self, site, action, job):
        path = job["path"]
        cancel = job["cancel"]

        def notify(state, message, qr=""):
            with self.lock:
                if cancel.is_set():
                    raise platforms.CampusError("已取消")
                job["view"] = dict(state=state, message=message, qr=qr)

        try:
            state = read_session(path) if action == "sync" else None
            account, data, session = platforms.fetch(site, self.service, state, notify, cancel)
            notify("sync", "正在保存")
            with self.service.transaction() as db:
                result = apply_snapshot(self.service, db, data, site, account)
                warning = data.get("warnings", 0)
                note = (
                    f"课表 {result['classes']} · 考试 {result['exams']}"
                    if site == "tju"
                    else f"任务新增 {result['added']} · 更新 {result['updated']} · 进度 {result['progress']}"
                )
                if site == "tju" and not result["classes"]:
                    note = f"课表未读到，已保留上次排课 · 考试 {result['exams']}"
                elif site == "tju" and not db.execute("SELECT term_start FROM campus_settings").fetchone()[0]:
                    note += " · 请在我的课表设置开学日"
                if warning:
                    note += f" · {warning} 项未完整读取，请重试"
                self.record(db, site, "partial" if warning else "success", note, account)
                if cancel.is_set():
                    raise platforms.CampusError("已取消")
                save_session(path, session)
        except Exception as exc:
            state = "error"
            message = "平台访问失败，请检查网络和登录状态，已保留原有数据"
            if cancel.is_set():
                message = "已取消"
            elif isinstance(exc, platforms.LoginRequired):
                if action == "sync":
                    path.unlink(missing_ok=True)
                state, message = "expired", "登录已失效，请重新扫码"
            elif isinstance(exc, platforms.CampusError):
                message = str(exc)
            elif "ERR_CERT" in str(exc):
                message = "平台证书校验失败，请检查网络和系统时间"
            with self.service.transaction() as db:
                self.record(db, site, state, message)
        finally:
            with self.lock:
                self.jobs.pop(site, None)


_guard = threading.Lock()


def sessions(service):
    with _guard:
        if not hasattr(service, "campus_connections"):
            service.campus_connections = Connections(service)
        return service.campus_connections
