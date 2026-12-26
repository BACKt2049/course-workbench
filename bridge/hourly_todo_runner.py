"""CLI & IPC helper for Agent-driven hourly WeChat -> To-Do synchronization and Web UI task CRUD.

All reads/writes go through InboxStore (~/.wechat-agent-bridge/inbox.db) so the desktop
FloatingTaskOverlay, the Web UI floating checklist on http://127.0.0.1:5200, and the
Antigravity hourly cron job always share the exact same live to-do list.
"""

from __future__ import annotations

import argparse
import json
from . import ingestion
import sqlite3
import sys
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import DATA_DIR, BridgeConfig, ensure_data_dirs
from .storage import InboxStore
from .wechat_db_client import (
    WeChatDBClient, open_wechat_reader,
)

AGENT_WATERMARKS_PATH = DATA_DIR / "agent_todo_watermarks.json"
PENDING_WATERMARKS_PATH = DATA_DIR / "agent_todo_watermarks.pending.json"


def _load_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def pull_new_messages_for_review(
    *,
    base_url: str = "",
    worker_cfg: dict | None = None,
    initial_hours: int = 12,
    max_sessions: int = 20,
    max_msgs_per_session: int = 25,
    do_refresh: bool = True,
    lookback_hours: int = 0,
    watermarks_path: Path = AGENT_WATERMARKS_PATH,
    pending_path: Path = PENDING_WATERMARKS_PATH,
    store: InboxStore | None = None,
    config: BridgeConfig | None = None,
    internal_queue: bool = False,
) -> dict[str, Any]:
    """Read only authorized conversations through the configured local reader."""
    from .providers import any_selected, wechat_account

    ensure_data_dirs()
    cfg = config or BridgeConfig()
    st = store or InboxStore()
    try:
        client = open_wechat_reader(worker_cfg, cfg, base_url=base_url, http_client=WeChatDBClient)
        if not client.is_alive(timeout=2.5):
            return {"ok": False, "error": "微信只读数据源不可用"}
        account = wechat_account(client.get_status())
    except (ValueError, OSError, RuntimeError, sqlite3.Error, OverflowError):
        return {"ok": False, "error": "微信只读数据源不可用"}

    with st._connect() as db:
        do_refresh = do_refresh and any_selected(db, "wechat", account)
    refreshed = False
    if do_refresh:
        try:
            r = client.refresh(timeout=120.0)
            refreshed = bool(r.get("success", True))
        except Exception:
            refreshed = False

    report, cursors = ingestion.fetch(st, client, cfg, _load_json_dict(watermarks_path),
                                     initial_hours, max_sessions, lookback_hours)
    sessions_out, existing_tasks = [], []
    if internal_queue:
        # run_queue reads the durable queue itself, using the latest authorization.
        sessions_with_new, total_new_msgs = ingestion.queued_counts(st, account=report["account_key"])
    else:
        # The CLI payload is destined for an external reviewer.
        from .extraction import model_tasks

        sessions_out = [
            s for s in ingestion.queued(st, account=report["account_key"]) if s["policy"]["model"] != "local"
        ]
        sessions_with_new = len(sessions_out)
        total_new_msgs = sum(len(c["messages"]) for c in sessions_out)
        with st._connect() as db:
            for session in sessions_out:
                for row in model_tasks(db, session["source_id"]):
                    task = {k: row[k] for k in ("id", "title", "owner", "status", "priority",
                                               "deadline", "source_bundle_id", "source_title")}
                    task["detail"] = row["detail"][:160]
                    existing_tasks.append(task)
    ingestion.save_json(pending_path, cursors)
    return {
        "ok": True,
        "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "refreshed": refreshed,
        "refresh_failed": do_refresh and not refreshed,
        **report,
        "sessions_with_new": sessions_with_new,
        "total_new_messages": total_new_msgs,
        "existing_tasks": existing_tasks[:80],
        "new_conversations": sessions_out,
    }


def commit_reviewed_todos(
    payload: dict[str, Any],
    *,
    trigger_type: str = "hourly",
    agent_name: str = "Antigravity 定时巡检",
    watermarks_path: Path = AGENT_WATERMARKS_PATH,
    pending_path: Path = PENDING_WATERMARKS_PATH,
    store: InboxStore | None = None,
) -> dict[str, Any]:
    """Persist AI-curated tasks into InboxStore, log the sync run, and advance watermarks."""
    ensure_data_dirs()
    st = store or InboxStore()

    raw_tasks = payload.get("new_tasks") or []
    added: list[dict[str, Any]] = []
    skipped_dups = 0

    from .extraction import resolve_status
    from .task_service import digest
    completed, changes = [], []
    with st.service.transaction() as db:
        for item in raw_tasks:
            if not isinstance(item, dict) or not item.get("title"):
                raise ValueError("无效任务")
            refs = item.get("event_ids", [])
            source = None
            if refs:
                messages = [db.execute("""SELECT m.*,s.talker,s.account_key,s.provider FROM source_events m
                            JOIN sources s USING(source_id) WHERE event_id=?""", (eid,)).fetchone() for eid in refs]
                if not all(messages) or len({m['source_id'] for m in messages}) != 1:
                    raise ValueError("无效的来源证据")
                m = messages[0]
                from .providers import source_allowed
                if m["provider"]!="wechat" or not source_allowed(db,m["source_id"]):
                    raise PermissionError("来源未授权")
                source = (m["provider"], m["account_key"], m["talker"], "message",
                          digest([sorted([[r["event_id"],r["body"]] for r in messages]), item["title"]]))
            task, created = st.service.create(db=db, source=source, actor="review", source_platform="wechat",
                **{k: item[k] for k in ("title","detail","owner","deadline","priority","source_title",
                    "source_bundle_id","scheduled_date","starts_at") if k in item})
            if refs:
                db.executemany("INSERT OR IGNORE INTO evidence VALUES(?,?,?)",
                               [(task.task_uuid, r["event_id"],r["body"]) for r in messages])
            if created:
                added.append(asdict(task))
            else:
                skipped_dups += 1
        for item in payload.get("completed_tasks", []):
            item = {"id": item} if isinstance(item, int) else item
            task = resolve_status(st.service, db, item)
            if task:
                changes.append(item)
                if task.status == "done":
                    completed.append(item)
        db.executemany("UPDATE source_events SET state='done' WHERE event_id=? AND state='queued'",
                       [(eid,) for eid in payload.get("reviewed_event_ids", [])])

    sessions_scanned = int(payload.get("sessions_scanned") or 0)
    summary = str(payload.get("summary") or "").strip()
    if not summary:
        parts = [f"检查 {sessions_scanned} 个活跃会话"]
        if added:
            parts.append(f"新增 {len(added)} 项待办")
        if completed:
            parts.append(f"自动画勾 {len(completed)} 项已完成待办")
        if not added and not completed:
            parts.append("暂无变动")
        summary = "，".join(parts) + "。"
    status = "success" if added or completed or sessions_scanned > 0 else "noop"
    log = st.record_sync_log(
        trigger_type=trigger_type,
        agent_name=agent_name,
        bundles_scanned=sessions_scanned,
        new_tasks_count=len(added),
        summary=summary,
        status=status,
    )

    if pending_path.is_file():
        pending = _load_json_dict(pending_path)
        if pending:
            _save_json(watermarks_path, pending)
        try:
            pending_path.unlink()
        except OSError:
            pass

    all_tasks = st.list_tasks(include_done=True)
    return {
        "ok": True,
        "added_count": len(added),
        "completed_count": len(completed),
        "skipped_duplicates": skipped_dups,
        "added_tasks": added,
        "completed_tasks": completed, "status_changes": changes,
        "todo_total": sum(1 for t in all_tasks if t.status == "todo"),
        "done_total": sum(1 for t in all_tasks if t.status == "done"),
        "log": asdict(log),
    }


def list_tasks_payload(store: InboxStore | None = None) -> dict[str, Any]:
    st = store or InboxStore()
    from .task_service import public_task
    tasks = [dict(public_task(t),source_title=t.source_title) for t in st.list_tasks(include_done=True)]
    logs = [asdict(log) for log in st.list_sync_logs(limit=15)]
    todo_cnt = sum(1 for t in tasks if t["status"] == "todo")
    done_cnt = sum(1 for t in tasks if t["status"] == "done")
    mobile_sync: dict[str, str] = {}
    mobile_state_path = DATA_DIR / "mobile_sync.json"
    if mobile_state_path.is_file():
        ms = _load_json_dict(mobile_state_path)
        if ms.get("public_url") and ms.get("magic_url"):
            mobile_sync = {
                "public_url": str(ms["public_url"]),
                "magic_url": str(ms["magic_url"]),
            }
    return {
        "ok": True,
        "tasks": tasks,
        "sync_logs": logs,
        "counts": {"todo": todo_cnt, "done": done_cnt, "total": len(tasks)},
        "mobile_sync": mobile_sync,
    }


def main(argv: list[str] | None = None) -> int:
    # Force UTF-8 stdio on Windows so PowerShell pipes & Node.js callers always decode Chinese cleanly
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8-sig")

    parser = argparse.ArgumentParser(prog="hourly-todo-runner")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_pull = sub.add_parser("pull")
    p_pull.add_argument("--url", default="")
    p_pull.add_argument("--initial-hours", type=int, default=12)
    p_pull.add_argument("--max-sessions", type=int, default=20)
    p_pull.add_argument("--no-refresh", action="store_true")

    p_commit = sub.add_parser("commit")
    p_commit.add_argument("--json", dest="json_str", default="")
    p_commit.add_argument("--file", dest="json_file", default="")
    p_commit.add_argument("--trigger", default="hourly")
    p_commit.add_argument("--agent", default="Antigravity 定时巡检")

    sub.add_parser("list-tasks")

    p_add = sub.add_parser("add-task")
    p_add.add_argument("--title", required=True)
    p_add.add_argument("--detail", default="")
    p_add.add_argument("--owner", default="")
    p_add.add_argument("--deadline", default="")
    p_add.add_argument("--priority", default="normal")
    p_add.add_argument("--source-title", default="手动添加")

    p_tog = sub.add_parser("toggle-task")
    p_tog.add_argument("--id", type=int, required=True)
    p_tog.add_argument("--done", choices=["true", "false"], required=True)

    p_del = sub.add_parser("delete-task")
    p_del.add_argument("--id", type=int, required=True)

    sub.add_parser("clear-done")

    args = parser.parse_args(argv)
    store = InboxStore()

    if args.cmd == "pull":
        res = pull_new_messages_for_review(
            base_url=args.url,
            initial_hours=args.initial_hours,
            max_sessions=args.max_sessions,
            do_refresh=not args.no_refresh,
            store=store,
        )
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    if args.cmd == "commit":
        raw = args.json_str
        if args.json_file:
            raw = Path(args.json_file).read_text(encoding="utf-8-sig")
        elif not raw:
            raw = sys.stdin.read()
        data = json.loads(raw.lstrip("\ufeff"))
        res = commit_reviewed_todos(data, trigger_type=args.trigger, agent_name=args.agent, store=store)
        print(json.dumps(res, ensure_ascii=False))
        return 0

    if args.cmd == "list-tasks":
        print(json.dumps(list_tasks_payload(store), ensure_ascii=False))
        return 0

    if args.cmd == "add-task":
        task, created = store.add_task(
            title=args.title.strip(),
            detail=args.detail.strip(),
            owner=args.owner.strip(),
            deadline=args.deadline.strip(),
            priority=args.priority.strip() or "normal",
            source_title=args.source_title.strip(),
            deduplicate=False,
        )
        print(json.dumps({"ok": True, "created": created, "task": asdict(task)}, ensure_ascii=False))
        return 0

    if args.cmd == "toggle-task":
        store.toggle_task(args.id, args.done == "true")
        print(json.dumps({"ok": True, "id": args.id, "done": args.done == "true"}, ensure_ascii=False))
        return 0

    if args.cmd == "delete-task":
        store.delete_task(args.id)
        print(json.dumps({"ok": True, "id": args.id}, ensure_ascii=False))
        return 0

    if args.cmd == "clear-done":
        n = store.clear_completed_tasks()
        print(json.dumps({"ok": True, "cleared": n}, ensure_ascii=False))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
