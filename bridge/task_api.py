"""Versioned application boundary shared by authenticated HTTP, CLI and MCP."""

from dataclasses import asdict
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import __version__, updater, win_integration
from . import agent_bridge, ingestion, extraction, providers, personal, handoffs, routines, timer_engine, task_categories
from .actions import ActionService
from .task_service import can_clear, public_task, validate, digest, now, today_group
from .task_workspace import (
    TaskContextBuilder,
    assign_task_space,
    delete_space,
    save_space,
    set_grouping_mode,
    workspace_overview,
)


def system_status(store, *, diagnostics=False):
    mode = updater.detect_install_mode(Path(__file__).resolve().parents[1])
    result = {
        "version": __version__,
        "install_mode": mode,
        "data_directory": "本机个人目录" if store.db_path.parent.is_dir() else "目录不可用",
        "autostart": win_integration.get_autostart_status(),
        "supports_one_click_update": mode in ("git", "zip", "installer"),
    }
    if diagnostics:
        with store._connect() as db:
            result["database_version"] = db.execute("PRAGMA user_version").fetchone()[0]
            result["task_count"] = db.execute("SELECT count(*) FROM tasks").fetchone()[0]
            result["busy_actions"] = db.execute(
                "SELECT count(*) FROM action_runs WHERE status IN ('queued','running')"
            ).fetchone()[0]
    return result


class TaskAPI:
    def __init__(self, store, local=False):
        self.store = store
        self.s = store.service
        self.local = local
        self.dto = asdict if local else public_task
        self.actions = ActionService(self.s)

    def request(self, method, url, body=None, key="", wait=False):
        body = dict(body or {})
        path = urlsplit(url)
        parts = path.path.strip("/").split("/")
        if parts[:2] != ["api", "v1"]:
            raise KeyError(url)
        route = parts[2:]
        if route[:1] == ["system"]:
            if not self.local:
                raise PermissionError()
            match method, route[1:]:
                case "GET", ["status"] | ["diagnostics"]:
                    return system_status(self.store, diagnostics=route[1] == "diagnostics")
                case "POST", ["autostart"]:
                    if set(body) != {"enabled"} or type(body["enabled"]) is not bool:
                        raise ValueError("自启设置无效")
                    return win_integration.set_autostart(body["enabled"])
                case "POST", ["updates", "check"]:
                    info = updater.check_for_updates()
                    if not info["ok"]:
                        return {"ok": False, "error": "检查更新失败，请稍后重试"}
                    return {k: info[k] for k in (
                        "has_update", "current_version", "latest_version", "install_mode", "release_url",
                        "installer_name", "installer_url", "installer_sha256",
                    ) if k in info}
                case _:
                    raise KeyError(route)
        if not self.local and (route in (["imports", "wechat"], ["version"], ["timer", "state"], ["tasks", "quick"])
                               or len(route) == 3 and route[0] == "tasks" and route[2] == "subtasks"):
            raise PermissionError()
        if not self.local and (route[:1] == ["setup"] or route[:2] == ["imports", "paste"]):
            raise PermissionError()
        if not self.local and route[:1] == ["categories"]:
            raise PermissionError()
        if self.local:
            if route[:1] == ["setup"]:
                from . import engine_setup

                if method == "GET" and route == ["setup", "status"]:
                    from . import auto_todo_worker as worker

                    with self.store._connect() as db:
                        selected, all_chats = worker.wechat_scope(db)
                        count = db.execute("SELECT count(*) FROM tasks").fetchone()[0]
                    return engine_setup.status_from_counts(selected, all_chats, count)
                if method == "POST" and route[1:] in (["wechat-source"], ["test-wechat"]):
                    return engine_setup.configure_wechat(body, test=route[1] == "test-wechat")
                if method == "POST" and route[1:] in (["engine"], ["test-engine"]):
                    return engine_setup.configure(body, test=route[1] == "test-engine")
                if method == "POST" and route[1:] == ["models"]:
                    return engine_setup.list_models(body)
                raise KeyError(route)
            # Read-only previews must bypass the durable idempotency cache and write lock.
            if method == "POST" and route == ["imports", "paste", "preview"]:
                from .paste_extract import preview_paste

                with self.store._connect() as db:
                    return preview_paste(db, body)
            if method == "POST" and route == ["imports", "wechat"] and body.get("mode") == "extract_preview":
                from .wechat_import import import_request

                with self.store._connect() as db:
                    return import_request(self.store, db, body, body.get("expected_revision"))
            if method == "POST" and route == ["categories", "classify"]:
                from .category_ai import classify_pending

                return classify_pending(
                    self.store,
                    task_uuids=body.get("task_uuids"),
                    retry=bool(body.get("retry")),
                )
        if route[:1] == ["reminders"]:
            if not self.local:
                raise PermissionError()
            engine = self.s.reminders
            if method == "GET" and len(route) == 1:
                return engine.center()
            if method == "POST" and len(route) == 3 and route[2] in ("ack", "snooze"):
                _, rid, action = route

                def handle(db):
                    if action == "ack":
                        return engine.ack(rid, db=db)
                    return engine.snooze(rid, body.get("minutes", 30), db=db)

                return self.s.command(key, [self.local, method, route, body], handle)
            raise KeyError(route)
        if route[:1] == ["campus"]:
            from .campus import api as campus

            if method == "GET":
                return campus.read(self.s, self.local, route[1:], parse_qs(path.query))
            if not self.local or method != "POST":
                raise PermissionError()
            if type(body.get("expected_revision")) is not int or not key or len(key) > 200:
                raise ValueError("缺少版本或操作键")
            return campus.write(self.s, route[1:], body, body.pop("expected_revision"), key)
        if method == "GET":
            return self.read(route, parse_qs(path.query))
        if type(body.get("expected_revision")) is not int or not key:
            raise ValueError("需要 expected_revision 和 Idempotency-Key")
        rev = body.pop("expected_revision")
        payload = [self.local, method, route, rev, body]
        if self.local and method == "POST":
            match route:
                case ["tasks", ref, "handoffs", rid, op] if op in ("open", "folder", "clipboard"):

                    def launch(db):
                        task = self.s.get(ref, db, rev)
                        run = self.actions.get(rid, db)
                        if task.task_uuid != run["task_id"]:
                            raise PermissionError()
                        if op == "open":
                            if (
                                run["stale"]
                                or run["status"] != "waiting"
                                or task.status in ("cancelled", "done")
                            ):
                                raise ValueError("此交接版本已失效，请重新交接")
                            target = agent_bridge.target(handoffs.run_target(run))
                            self.actions.builder.policies(task.task_uuid, target.trust)
                        result = handoffs.launch(self.actions.builder, run, op == "folder", clipboard=op == "clipboard")
                        if result.get("error"):
                            db.execute("UPDATE action_runs SET progress=?,updated_at=? WHERE run_id=?",
                                       (result["error"], now(), rid))
                        return result

                    return self.s.command(key, payload, launch)
                case ["tasks", ref, "runs"]:
                    return self.actions.start(ref, rev, body["action"], key, wait=wait)
                case ["sources", sid, "preview"]:
                    return self.preview(sid, body, rev)
                case ["tasks", ref, "workspace", "organize"]:
                    def organize(db):
                        task = self.s.get(ref, db, rev)
                        if "space_id" in body:
                            assign_task_space(db, task.task_uuid, body.get("space_id"))
                        return {"task_uuid": task.task_uuid, "revision": task.revision}

                    res = self.s.command(key, payload, organize)
                    moved_path = ""
                    if body.get("move") is True:
                        moved_path = str(TaskContextBuilder(self.s).rename_workspace(res["task_uuid"], res["revision"]))
                    return {"task_uuid": res["task_uuid"], "moved_path": moved_path}
                case ["tasks", ref, "workspace"]:

                    def export(db):
                        task = self.s.get(ref, db, rev)
                        if body.get("primary_role"):
                            handoffs.archive(db, task, body["primary_role"])
                        opening = body.get("open") is True
                        folder, checksum = TaskContextBuilder(self.s).export(ref, rev, open_only=opening, db=db)
                        result = {"path": str(folder), "manifest_hash": checksum, "revision": rev}
                        if not opening:
                            manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
                            result["conflicts"] = manifest.get("conflicts", [])
                        return result

                    result = self.s.command(key, payload, export)
                    if body.get("open") is True:
                        folder = TaskContextBuilder(self.s).folder(self.s.get(ref).task_uuid)
                        agent_bridge.open_path(folder)
                    return result
                case ["runs", rid, "cancel"]:

                    def cancel(db):
                        run = self.actions.get(rid, db)
                        self.s.get(run["task_id"], db, rev)
                        db.execute(
                            """UPDATE action_runs SET status='cancelled',updated_at=?
                                    WHERE run_id=? AND status IN ('running','queued')""",
                            (now(), rid),
                        )
                        return self.actions.get(rid, db)

                    return self.s.command(key, payload, cancel)
        return self.s.command(key, payload, lambda db: self.write(db, method, route, rev, body))

    def read(self, route, qs):
        with self.store._connect() as db:
            match route:
                case ["version"] if self.local:
                    seq = db.execute("SELECT seq FROM local_version WHERE id=1").fetchone()[0]
                    return dict(ok=True, seq=str(seq), server_time=timer_engine.now_beijing().isoformat())
                case ["timer", "state"] if self.local:
                    db.execute("BEGIN")
                    return timer_engine.timer_state(db, self.s)
                case ["routines"]:
                    return routines.list_routines(db)
                case ["tasks"]:
                    tasks = self.store.list_tasks(include_archived=self.local)
                    if self.local:
                        extras = personal.details_batch(db, (t.task_uuid for t in tasks))
                        rows = [
                            dict(asdict(t), today_group=today_group(t), **extras[t.task_uuid])
                            for t in tasks
                        ]
                        task_categories.attach_task_categories(db, rows)
                        role = qs.get("role", [""])[0]
                        if role:
                            rows = [
                                t for t in rows if (not t["roles"] if role == "none" else role in t["roles"])
                            ]
                        if qs.get("undated") == ["1"]:
                            rows = [t for t in rows if not t["deadline"]]
                        return {"tasks": rows}
                    return {"tasks": [self.dto(t) for t in tasks]}
                case ["tasks", ref]:
                    db.execute("BEGIN")
                    task = self.s.get(ref, db)
                    payload = dict(
                        self.dto(task), **(personal.details(db, task.task_uuid) if self.local else {})
                    )
                    if self.local:
                        task_categories.attach_task_categories(db, [payload])
                    return {
                        "task": payload,
                        **({"subtasks": timer_engine.list_subtasks(db, task.task_uuid)} if self.local else {}),
                    }
                case ["changes"]:
                    cursor = int(qs.get("cursor", ["0"])[0])
                    events = [
                        dict(r)
                        for r in db.execute(
                            """SELECT event_id,task_id,revision,operation
                        FROM task_events WHERE event_id>? ORDER BY event_id LIMIT 500""",
                            (cursor,),
                        )
                    ]
                    return {"changes": events, "cursor": events[-1]["event_id"] if events else cursor}
            if not self.local:
                raise KeyError(route)
            match route:
                case ["sync-status"]:
                    from datetime import datetime
                    from .source_status import sync_summary

                    rows = db.execute("""SELECT id,synced_at,status,summary,trigger_type,bundles_scanned,new_tasks_count
                        FROM sync_logs
                        WHERE id IN (
                            SELECT max(id) FROM sync_logs
                            WHERE trigger_type IN ('auto_worker','hybrid_qq','hybrid_wecom')
                            GROUP BY trigger_type
                        )
                        ORDER BY id DESC""").fetchall()
                    if not rows:
                        return {"sync": None}
                    latest = rows[0]
                    recent = [latest]
                    try:
                        latest_at = datetime.fromisoformat(latest["synced_at"])
                    except (TypeError, ValueError):
                        latest_at = None
                    if latest_at is not None:
                        recent = []
                        for row in rows:
                            try:
                                if abs((latest_at - datetime.fromisoformat(row["synced_at"])).total_seconds()) <= 180:
                                    recent.append(row)
                            except (TypeError, ValueError):
                                continue
                        recent = recent or [latest]
                    rank = {"error": 2, "partial": 1}
                    chosen = max(recent, key=lambda r: (rank.get(r["status"], 0), r["id"]))
                    return {"sync": dict(synced_at=latest["synced_at"], status=chosen["status"],
                                         summary=sync_summary(chosen))}
                case ["workspaces", "overview"]:
                    return workspace_overview(db, self.actions.builder)
                case ["roles"]:
                    return {"roles": [dict(r) for r in db.execute("SELECT * FROM roles ORDER BY rowid")]}
                case ["categories"]:
                    return {"categories": task_categories.list_categories(db)}
                case ["tasks", ref, "roles"]:
                    return personal.details(db, self.s.get(ref, db).task_uuid)
                case ["handoff-targets"]:
                    return {"targets": agent_bridge.targets()}
                case ["tasks", ref, "handoffs"]:
                    tid = self.s.get(ref, db).task_uuid
                    builder = self.actions.builder
                    try:
                        _, policies = builder.policies(tid)
                    except PermissionError:
                        return {"handoffs": [], "unavailable": True}
                    return {
                        "workspace": str(builder.folder(tid, db)),
                        "local_only": any(p.get("model") == "local" for p in policies),
                        "allow_files": all(p.get("attachments", True) for p in policies),
                        "handoffs": [
                            handoffs.response(builder, r, db)
                            for r in db.execute(
                                "SELECT * FROM action_runs WHERE task_id=? AND action='desktop' ORDER BY rowid DESC",
                                (tid,),
                            )
                        ]
                    }
                case ["tasks", ref, "context"]:
                    tid = self.s.get(ref, db).task_uuid
                    evidence = self.s.related(tid, "evidence")
                    if any(
                        not e["enabled"]
                        or json.loads(e["policy"]).get("model") == "local"
                        or not json.loads(e["policy"]).get("retain_days", 30)
                        for e in evidence
                    ):
                        return {"context": []}
                    return {
                        "context": [
                            dict(r)
                            for r in db.execute(
                                """SELECT event_id,sent_at,sender,body
                        FROM source_events WHERE body!='' AND state!='held' AND source_id IN
                        (SELECT m.source_id FROM evidence e JOIN source_events m USING(event_id) WHERE e.task_id=?)
                        AND event_id NOT IN (SELECT event_id FROM evidence WHERE task_id=?)
                        ORDER BY sent_at DESC LIMIT 40""",
                                (tid, tid),
                            )
                        ]
                    }
                case ["tasks", ref, "attachments"]:
                    return {"attachments": list(self.actions.builder.attachments(ref))}
                case ["tasks", ref, section]:
                    return {section: self.s.related(ref, section)}
                case ["providers"]:
                    return providers.status(db)
                case ["providers", provider, "conversations"]:
                    return providers.discover(self.store, provider, qs)
                case ["sources"]:
                    sources = ingestion.sources(db)
                    enabled = providers.allowed_sources(db, [s["source_id"] for s in sources])
                    return {"sources": [dict(s, enabled=s["source_id"] in enabled) for s in sources]}
                case ["sources", sid]:
                    return self.source(db, sid)
                case ["sources", sid, "messages"]:
                    return {
                        "messages": [
                            dict(r)
                            for r in db.execute(
                                """SELECT event_id,sent_at,sender,body,is_self,state,error
                        FROM source_events WHERE source_id=? AND body!='' AND state!='held' ORDER BY rowid DESC LIMIT 100""",
                                (sid,),
                            )
                        ]
                    }
                case ["results"]:
                    rows = db.execute("""SELECT a.*,r.created_at,r.action,r.input_revision FROM artifacts a
                                      JOIN action_runs r ON a.run_id=r.run_id ORDER BY a.rowid DESC LIMIT 200""")
                    return {"results": [dict(r) for r in rows]}
                case ["runs", rid]:
                    return self.actions.get(rid, db)
                case ["runs"]:
                    ids = db.execute("SELECT run_id FROM action_runs ORDER BY rowid DESC LIMIT 200")
                    return {"runs": [self.actions.get(r[0], db) for r in ids]}
                case ["patrols"]:
                    return {
                        "patrols": [
                            dict(started_at=r["started_at"], **json.loads(r["report"]))
                            for r in db.execute("SELECT * FROM patrols ORDER BY rowid DESC LIMIT 50")
                        ],
                        "last_task": db.execute("SELECT max(created_at) FROM task_events").fetchone()[0],
                    }
        raise KeyError(route)

    @staticmethod
    def source(db, sid):
        for item in ingestion.sources(db):
            if item["source_id"] == sid:
                return item
        raise KeyError(sid)

    def write(self, db, method, route, rev, body):
        actor = "user" if self.local else "mobile"
        match method, route:
            case "POST", ["routines"] if rev == 0:
                return {"routine": routines.create_routine(db, body)}
            case "PATCH", ["routines", rid]:
                return {"routine": routines.update_routine(db, rid, rev, body)}
            case "POST", ["routines", rid, "delete"]:
                return routines.delete_routine(db, rid, rev)
            case "POST", ["routines", rid, "checkin"]:
                return {
                    "routine": routines.checkin(
                        db,
                        rid,
                        day=body.get("date"),
                        delta=body.get("delta"),
                        status=body.get("status"),
                    )
                }
            case "PATCH", ["workspaces", "prefs"] if self.local:
                return {"grouping_mode": set_grouping_mode(db, body.get("grouping_mode", ""))}
            case "POST", ["workspaces", "spaces"] if self.local and rev == 0:
                return {"space": save_space(db, None, body)}
            case "PATCH", ["workspaces", "spaces", sid] if self.local:
                return {"space": save_space(db, sid, body)}
            case "POST", ["workspaces", "spaces", sid, "delete"] if self.local:
                return delete_space(db, sid)
            case "POST", ["tasks", "quick"] if self.local:
                if rev != 0:
                    raise ValueError("新任务的 expected_revision 必须为 0")
                return timer_engine.quick_create(self.s, db, body)
            case "POST", ["tasks", ref, "subtasks"] if self.local:
                return timer_engine.mutate(self.s, db, self.s.get(ref, db, rev), body)
            case "POST", ["imports", "paste", "commit"] if self.local and rev == 0:
                from .paste_extract import commit_chat_extraction

                return commit_chat_extraction(self.store, db, body)
            case "POST", ["imports", "wechat"] if self.local:
                from .wechat_import import import_request

                return import_request(self.store, db, body, rev)
            case "POST", ["tasks", ref, "evidence"] if self.local:
                t = personal.link_evidence(self.s, db, self.s.get(ref, db, rev), body)
            case "POST", ["tasks", ref, "deliveries"] if self.local:
                from .delivery import decide

                t = decide(self.s, db, self.s.get(ref, db, rev), body)
            case "POST", ["tasks", ref, "handoffs"] if self.local:
                return handoffs.prepare(self.s, db, ref, rev, body)
            case "POST", ["tasks", ref, "attachments"] if self.local:
                t = handoffs.attach(self.s, db, ref, rev, body)
            case "POST", ["roles"] if self.local:
                return {"role": personal.save_role(db, None, rev, body)}
            case "PATCH", ["roles", rid] if self.local:
                return {"role": personal.save_role(db, rid, rev, body)}
            case "POST", ["categories"] if self.local and rev == 0:
                category = task_categories.save_category(db, None, rev, body)
                return {"category": category, "categories": task_categories.list_categories(db)}
            case "PATCH", ["categories", cid] if self.local:
                category = task_categories.save_category(db, cid, rev, body)
                return {"category": category, "categories": task_categories.list_categories(db)}
            case "POST", ["categories", cid, "delete"] if self.local:
                return task_categories.delete_category(db, cid, rev)
            case "POST", ["imports", "zhihu"] if self.local and rev == 0:
                t = personal.import_zhihu(self.s, db, body)
            case (("PATCH" | "POST"), ["tasks", ref, ("roles" | "delivery" | "exam-review") as op]) if (
                self.local
            ):
                t = personal.change(self.s, db, self.s.get(ref, db, rev), op, body)
            case "POST", ["tasks"] if rev == 0:
                if not self.local and set(body) - {
                    "title",
                    "priority",
                    "deadline",
                    "detail",
                    "scheduled_date",
                    "starts_at",
                }:
                    raise PermissionError()
                roles = body.pop("roles", None) if self.local else None
                t, _ = self.s.create(
                    db=db, actor=actor, source_platform="manual", source_title="手动新建", **validate(body)
                )
                if roles is not None:
                    personal.assign(db, "task", t.task_uuid, roles)
            case "PATCH", ["tasks", ref]:
                if not self.local and set(body) - {
                    "title",
                    "priority",
                    "deadline",
                    "detail",
                    "scheduled_date",
                    "starts_at",
                }:
                    raise PermissionError()
                if not self.local and "detail" in body:
                    previous = self.s.get(ref, db, rev)
                    if previous.source_platform not in ("manual", "course") and previous.detail:
                        raise PermissionError()
                # One command/transaction for the drawer. Keep role history and
                # manual field protection separate, and return the final revision.
                roles = body.pop("roles", None) if self.local else None
                t = (self.s.change(ref, "edit", body, expected=rev, db=db, actor=actor)
                     if body or roles is None else self.s.get(ref, db, rev))
                if roles is not None:
                    t = personal.change(self.s, db, t, "roles", {"roles": roles})
            case "POST", ["tasks", "clear-done"] if rev == 0:
                for item in body["tasks"]:
                    task = self.s.get(item["task_uuid"], db, item["revision"])
                    if not can_clear(task):
                        raise ValueError("仅清理完成项")
                    self.s.change(task.id, "ignore", db=db, actor=actor)
                return {"removed": len(body["tasks"])}
            case "POST", ["tasks", ref, "actions"]:
                action = body.pop("action")
                if not self.local and action not in (
                    "complete",
                    "restore",
                    "ignore",
                    "accept",
                    "snooze",
                    "cancel",
                ):
                    raise PermissionError()
                t = self.s.change(ref, action, body, expected=rev, db=db, actor=actor)
            case "POST", ["tasks", ref, "review"] if self.local:
                if type(body["accept"]) is not bool:
                    raise ValueError("需要验收决定")
                t = self.actions.review(ref, rev, body["artifact_id"], body["accept"], db=db)
            case "POST", ["tasks", ref, "category-suggestion"] if self.local:
                task = self.s.get(ref, db, rev)
                t = task_categories.adopt_suggestion(self.s, db, task, expected=rev, actor=actor)
            case "POST", ["providers", "wechat", "selection"] if self.local:
                items = body.get("conversations")
                if (body.get("mode", "selected") != "selected" or not isinstance(items, list)
                        or not items or any(not isinstance(item, dict) or type(item.get("selected")) is not bool
                                            for item in items)):
                    raise ValueError("请明确选择需要变更的微信会话")
                return providers.configure(db, "wechat", dict(body, mode="selected"), rev)
            case "PATCH", ["providers", provider] | ["providers", provider, "conversations"] if self.local:
                return providers.configure(db, provider, body, rev)
            case "PATCH", ["sources", sid] if self.local:
                return ingestion.configure(db, sid, body, rev)
            case "POST", ["sources"] if self.local and not rev:
                account = body.get("account_key")
                if not account:
                    raise ValueError("需要选择来源账号")
                sid = digest(["wechat", account, body["talker"]])
                if db.execute("SELECT 1 FROM sources WHERE source_id=?", (sid,)).fetchone():
                    return self.source(db, sid)
                if body.get("confirm") is not True:
                    raise ValueError("请使用会话目录确认采集范围")
                providers.configure(
                    db,
                    "wechat",
                    dict(
                        account_key=account,
                        conversations=[
                            dict(
                                talker=body["talker"],
                                name=body.get("name"),
                                chat_type="group" if body["talker"].endswith("@chatroom") else "private",
                                policy={"priority": "focus"},
                            )
                        ],
                    ),
                    providers.rule(db, "wechat", account)["revision"],
                )
                return self.source(db, sid)
            case _:
                raise KeyError(route)
        payload = dict(self.dto(t), **(personal.details(db, t.task_uuid) if self.local else {}))
        if self.local:
            task_categories.attach_task_categories(db, [payload])
        return {"task": payload}

    def preview(self, sid, body, rev):
        from .patrol import model_calls
        from .auto_todo_worker import read_worker_config
        from .task_service import Conflict

        with self.store._connect() as db:
            conv = self.source(db, sid)
            if rev != conv["revision"]:
                raise Conflict()
            policy = conv["policy"]
            if not providers.source_allowed(db, sid):
                return {"reasons": ["未选择、暂停或排除采集"], "tasks": []}
            row = db.execute(
                """SELECT e.*, i.reply_id, i.payload FROM source_events e LEFT JOIN message_info i USING(event_id)
                   WHERE e.event_id=? AND e.source_id=? AND e.body!='' AND e.state!='held'""",
                (body["event_id"], sid),
            ).fetchone()
            if not row:
                raise KeyError(sid)
        policy = ingestion.validate_policy({**policy, **body.get("policy", {})})
        if policy["collection"] != "on":
            return {"reasons": ["暂停或排除采集"], "tasks": []}
        if conv["policy"]["model"] == "local":
            policy["model"] = "local"
        info = json.loads(row["payload"] or "{}")
        conv.update(
            policy=policy,
            is_group=conv["chat_type"] == "group" or conv["talker"].endswith("@chatroom"),
            messages=[
                dict(
                    event_id=row["event_id"],
                    sender=row["sender"],
                    is_self=bool(row["is_self"]),
                    explicit_self=info.get("explicit_self") is True,
                    reply_id=row["reply_id"],
                    appType=info.get("appType"),
                    forwardTree=bool(info.get("forwardTree")),
                    truncated=bool(info.get("truncated")),
                    files=info.get("files", []),
                    t=row["sent_at"],
                    text=row["body"],
                )
            ],
        )
        settings, call = model_calls(read_worker_config())
        return extraction.extract(conv, settings, call, None, [])
