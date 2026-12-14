"""Isolated SQLite storage for QQ 待办助手 (`~/.qq-todo-studio/inbox.db`).

Enforces two core product invariants:
1. Completed tasks (`status == "done"`) always sort cleanly at the bottom.
2. AI auto-extraction (`upsert_ai_task`) NEVER reopens a task the user has already ticked done.
"""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from .config import get_db_path
from .lead_time import evaluate_task_lead_time, task_lead_sort_key


# The standalone table predates plans, starts and pending confirmation.
# Keep them in its existing metadata table, keyed by immutable local task ID.
_TASKS = """SELECT t.*, coalesce(p.value, '') AS scheduled_date, coalesce(s.value, '') AS starts_at,
                   coalesce(d.value, 'accepted') AS decision FROM tasks t
            LEFT JOIN sync_meta p ON p.key='scheduled_date:' || t.id
            LEFT JOIN sync_meta s ON s.key='starts_at:' || t.id
            LEFT JOIN sync_meta d ON d.key='decision:' || t.id"""


def task_fingerprint(title: str) -> str:
    """Stable normalized SHA-1 prefix for deduplicating Chinese/English task titles."""
    norm = "".join(
        ch.lower() for ch in str(title or "").strip() if ch.isalnum() or "\u4e00" <= ch <= "\u9fff"
    )
    return hashlib.sha1(norm.encode("utf-8", errors="ignore")).hexdigest()[:16]


def _normalize_priority(priority: str) -> str:
    val = str(priority or "medium").strip().lower()
    if val in ("high", "urgent", "p0", "p1"):
        return "high"
    if val in ("low", "p3"):
        return "low"
    return "medium"


def _normalize_status(status: str) -> str:
    val = str(status or "pending").strip().lower()
    return "done" if val == "done" else "pending"


def _normalize_source_type(source_type: str) -> str:
    val = str(source_type or "manual").strip().lower()
    if val in ("qq_local_db", "local_db"):
        return "qq_local_db"
    if val in ("qq_onebot", "onebot"):
        return "qq_onebot"
    return "manual"


class TodoStore:
    """Thread-safe lightweight SQLite repository for QQ To-Do tasks and sync metadata."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else get_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    priority TEXT NOT NULL DEFAULT 'medium',
                    category TEXT NOT NULL DEFAULT '自主计划',
                    source_type TEXT NOT NULL DEFAULT 'manual',
                    source_chat TEXT NOT NULL DEFAULT '',
                    source_msg_id TEXT NOT NULL DEFAULT '',
                    due_text TEXT NOT NULL DEFAULT '',
                    due_ts INTEGER,
                    fingerprint TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status, id DESC);
                CREATE INDEX IF NOT EXISTS idx_tasks_fp ON tasks(fingerprint);
                CREATE INDEX IF NOT EXISTS idx_tasks_source ON tasks(source_type);

                CREATE TABLE IF NOT EXISTS sync_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );
                """
            )

    def _row_to_dict(self, row: sqlite3.Row, *, now: datetime | None = None) -> dict[str, Any]:
        base = {
            "id": int(row["id"]),
            "title": str(row["title"]),
            "detail": str(row["detail"] or ""),
            "status": _normalize_status(str(row["status"])),
            "priority": _normalize_priority(str(row["priority"])),
            "category": str(row["category"] or "自主计划"),
            "source_type": _normalize_source_type(str(row["source_type"])),
            "source_chat": str(row["source_chat"] or ""),
            "due_text": str(row["due_text"] or ""),
            "scheduled_date": row["scheduled_date"],
            "starts_at": row["starts_at"],
            "decision": row["decision"],
            "due_ts": int(row["due_ts"]) if row["due_ts"] is not None else None,
            "created_at": str(row["created_at"] or ""),
            "updated_at": str(row["updated_at"] or ""),
            "completed_at": str(row["completed_at"] or ""),
        }
        lt = evaluate_task_lead_time(base, now=now)
        if base["due_ts"] is None and lt.get("due_ts") is not None:
            base["due_ts"] = int(lt["due_ts"])
        base["lead_badge"] = str(lt.get("advance_badge") or "")
        return base

    def get_task(self, task_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(_TASKS + " WHERE t.id = ?", (int(task_id),)).fetchone()
            return self._row_to_dict(row) if row is not None else None

    def add_manual_task(
        self,
        title: str,
        detail: str = "",
        priority: str = "medium",
        due_text: str = "",
        category: str = "自主计划",
    ) -> dict[str, Any]:
        """Create a new manual task directly from the desktop studio or floating widget."""
        clean_title = " ".join(str(title or "").strip().split())[:140]
        if not clean_title:
            raise ValueError("待办标题不能为空")
        prio = _normalize_priority(priority)
        clean_detail = str(detail or "").strip()[:500]
        clean_due = str(due_text or "").strip()[:60]
        clean_cat = str(category or "自主计划").strip()[:40] or "自主计划"
        fp = task_fingerprint(clean_title)
        now_dt = datetime.now()
        now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")

        lt = evaluate_task_lead_time(
            {
                "title": clean_title,
                "detail": clean_detail,
                "due_text": clean_due,
                "category": clean_cat,
                "status": "pending",
                "created_at": now_str,
            },
            now=now_dt,
        )
        due_ts = lt.get("due_ts")

        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO tasks (
                    title, detail, status, priority, category,
                    source_type, source_chat, source_msg_id,
                    due_text, due_ts, fingerprint,
                    created_at, updated_at, completed_at
                ) VALUES (?, ?, 'pending', ?, ?, 'manual', '手动新建', '', ?, ?, ?, ?, ?, '')
                """,
                (
                    clean_title,
                    clean_detail,
                    prio,
                    clean_cat,
                    clean_due,
                    due_ts,
                    fp,
                    now_str,
                    now_str,
                ),
            )
            row = conn.execute(_TASKS + " WHERE t.id = ?", (cur.lastrowid,)).fetchone()
            return self._row_to_dict(row, now=now_dt)

    def upsert_ai_task(
        self,
        *,
        title: str,
        detail: str = "",
        priority: str = "medium",
        due_text: str = "",
        category: str = "QQ 群通知",
        source_type: str = "qq_local_db",
        source_chat: str = "",
        source_msg_id: str = "",
        source_scope: str = "",
        scheduled_date: str = "",
        starts_at: str = "",
        decision: str = "accepted",
    ) -> tuple[dict[str, Any], bool]:
        """Insert or enrich an AI-extracted QQ task while NEVER reopening completed tasks.

        Returns `(task_dict, created_bool)`.
        """
        clean_title = " ".join(str(title or "").strip().split())[:140]
        if not clean_title:
            raise ValueError("待办标题不能为空")
        prio = _normalize_priority(priority)
        clean_detail = str(detail or "").strip()[:500]
        clean_due = str(due_text or "").strip()[:60]
        clean_cat = str(category or "QQ 群通知").strip()[:40] or "QQ 群通知"
        src_type = _normalize_source_type(source_type)
        src_chat = str(source_chat or "").strip()[:80]
        message = str(source_msg_id or "").strip()
        if len(source_scope + message) > 160:
            message = hashlib.sha256(message.encode()).hexdigest()
        src_msg = source_scope + message
        if scheduled_date:
            scheduled_date = datetime.strptime(scheduled_date, "%Y-%m-%d").date().isoformat()
        if starts_at:
            datetime.fromisoformat(starts_at)
        if decision not in ("accepted", "candidate"):
            raise ValueError("无效的接纳状态")
        fp = task_fingerprint(clean_title)
        now_dt = datetime.now()
        now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")

        lt = evaluate_task_lead_time(
            {
                "title": clean_title,
                "detail": clean_detail,
                "due_text": clean_due,
                "scheduled_date": scheduled_date,
                "starts_at": starts_at,
                "decision": decision,
                "category": clean_cat,
                "status": "pending",
                "created_at": now_str,
            },
            now=now_dt,
        )
        due_ts = lt.get("due_ts")

        with self._connect() as conn:
            if fp:
                existing = conn.execute(
                    _TASKS + """ WHERE fingerprint = ?
                       AND source_msg_id=? AND title=? ORDER BY id DESC LIMIT 1""",
                    (fp, src_msg, clean_title),
                ).fetchone()
                if existing is not None:
                    # Hard invariant: never reopen or overwrite a completed task
                    if _normalize_status(str(existing["status"])) == "done":
                        return self._row_to_dict(existing, now=now_dt), False

                    updates: list[str] = []
                    params: list[Any] = []
                    if clean_detail and not str(existing["detail"] or "").strip():
                        updates.append("detail = ?")
                        params.append(clean_detail)
                    if clean_due and not str(existing["due_text"] or "").strip():
                        updates.append("due_text = ?")
                        params.append(clean_due)
                        updates.append("due_ts = ?")
                        params.append(due_ts)
                    if src_chat and not str(existing["source_chat"] or "").strip():
                        updates.append("source_chat = ?")
                        params.append(src_chat)
                    if updates:
                        updates.append("updated_at = ?")
                        params.append(now_str)
                        params.append(int(existing["id"]))
                        conn.execute(
                            f"UPDATE tasks SET {', '.join(updates)} WHERE id = ?",
                            tuple(params),
                        )
                        existing = conn.execute(
                            _TASKS + " WHERE t.id = ?",
                            (existing["id"],),
                        ).fetchone()
                    return self._row_to_dict(existing, now=now_dt), False

            cur = conn.execute(
                """
                INSERT INTO tasks (
                    title, detail, status, priority, category,
                    source_type, source_chat, source_msg_id,
                    due_text, due_ts, fingerprint,
                    created_at, updated_at, completed_at
                ) VALUES (?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '')
                """,
                (
                    clean_title,
                    clean_detail,
                    prio,
                    clean_cat,
                    src_type,
                    src_chat,
                    src_msg,
                    clean_due,
                    due_ts,
                    fp,
                    now_str,
                    now_str,
                ),
            )
            task_id = cur.lastrowid
            timing = {"scheduled_date": scheduled_date, "starts_at": starts_at}
            if decision == "candidate":
                timing["decision"] = decision
            conn.executemany(
                "INSERT INTO sync_meta VALUES(?,?,?)",
                [(f"{key}:{task_id}", value, now_str) for key, value in timing.items() if value],
            )
            row = conn.execute(_TASKS + " WHERE t.id = ?", (task_id,)).fetchone()
            return self._row_to_dict(row, now=now_dt), True

    def scoped_tasks(self,scope: str) -> list[dict[str,Any]]:
        with self._connect() as conn:
            return [self._row_to_dict(r) for r in conn.execute(
                _TASKS + " WHERE substr(source_msg_id,1,length(?))=? ORDER BY id DESC",
                (scope,scope))]

    def list_tasks(
        self,
        include_done: bool = True,
        search: str = "",
        source_filter: str = "all",
    ) -> list[dict[str, Any]]:
        """Return tasks filtered by status/search/source, sorted by urgency with done at bottom."""
        clauses: list[str] = []
        params: list[Any] = []

        if not include_done:
            clauses.append("status != 'done'")

        sf = str(source_filter or "all").strip().lower()
        if sf in ("qq", "qq_group", "ai"):
            clauses.append("source_type IN ('qq_local_db', 'qq_onebot')")
        elif sf in ("qq_local_db", "local_db"):
            clauses.append("source_type = 'qq_local_db'")
        elif sf in ("qq_onebot", "onebot"):
            clauses.append("source_type = 'qq_onebot'")
        elif sf == "manual":
            clauses.append("source_type = 'manual'")

        q = str(search or "").strip()
        if q:
            like = f"%{q}%"
            clauses.append("(title LIKE ? OR detail LIKE ? OR source_chat LIKE ? OR category LIKE ?)")
            params.extend([like, like, like, like])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        now_dt = datetime.now()

        with self._connect() as conn:
            rows = conn.execute(f"{_TASKS} {where_sql}", tuple(params)).fetchall()

        tasks = [self._row_to_dict(r, now=now_dt) for r in rows]

        pending_items = [t for t in tasks if t["status"] != "done"]
        done_items = [t for t in tasks if t["status"] == "done"]

        pending_items.sort(key=lambda t: task_lead_sort_key(t, now=now_dt))
        done_items.sort(
            key=lambda t: (t.get("completed_at") or "", int(t.get("id") or 0)),
            reverse=True,
        )
        return pending_items + done_items

    def set_task_status(self, task_id: int, status: str) -> dict[str, Any] | None:
        """Set task status to `'pending'` or `'done'` and return updated task dict."""
        norm_status = _normalize_status(status)
        now_dt = datetime.now()
        now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        completed_at = now_str if norm_status == "done" else ""

        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE tasks
                SET status = ?, updated_at = ?, completed_at = ?
                WHERE id = ?
                """,
                (norm_status, now_str, completed_at, int(task_id)),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(_TASKS + " WHERE t.id = ?", (int(task_id),)).fetchone()
            return self._row_to_dict(row, now=now_dt) if row is not None else None

    def toggle_task(self, task_id: int) -> dict[str, Any] | None:
        """Toggle a task between `'pending'` and `'done'` and return the updated dict."""
        current = self.get_task(task_id)
        if current is None:
            return None
        next_status = "pending" if current["status"] == "done" else "done"
        return self.set_task_status(task_id, next_status)

    def delete_task(self, task_id: int) -> bool:
        """Delete a task by id; returns True if a row was removed."""
        with self._connect() as conn:
            conn.executemany(
                "DELETE FROM sync_meta WHERE key=?",
                [(f"{key}:{int(task_id)}",) for key in ("scheduled_date", "starts_at", "decision")],
            )
            cur = conn.execute("DELETE FROM tasks WHERE id = ?", (int(task_id),))
            return int(cur.rowcount or 0) > 0

    def get_sync_meta(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM sync_meta WHERE key = ?",
                (str(key),),
            ).fetchone()
            return str(row["value"]) if row is not None else default

    def set_sync_meta(self, key: str, value: Any) -> None:
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO sync_meta (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (str(key), str(value), now_str),
            )

    def get_stats(self) -> dict[str, Any]:
        """Return dashboard KPIs and last-sync metadata."""
        now_dt = datetime.now()
        all_tasks = self.list_tasks(include_done=True)
        total = len(all_tasks)
        done = sum(1 for t in all_tasks if t["status"] == "done")
        pending = total - done
        completion_rate = int(round((done / total) * 100)) if total > 0 else 0

        urgent_count = 0
        for t in all_tasks:
            if t["status"] == "done":
                continue
            lt = evaluate_task_lead_time(t, now=now_dt)
            if t["priority"] == "high" or lt.get("is_in_advance_window"):
                urgent_count += 1

        try:
            filtered_noise = int(self.get_sync_meta("filtered_noise_count", "0") or 0)
        except ValueError:
            filtered_noise = 0

        return {
            "total": total,
            "pending": pending,
            "done": done,
            "completion_rate": completion_rate,
            "urgent_count": urgent_count,
            "filtered_noise_count": filtered_noise,
            "last_sync_at": self.get_sync_meta("last_sync_at", ""),
            "last_source_mode": self.get_sync_meta("last_source_mode", ""),
        }
