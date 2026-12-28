"""SQLite persistence for WeChat Inbox items and Agent delivery history."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterator

from .config import INBOX_DB_PATH, ensure_data_dirs
from .parser import AttachmentInfo, ChatMessage, ParsedBundle


@dataclass
class TaskItem:
    id: int
    title: str
    detail: str
    owner: str
    deadline: str
    priority: str  # high | normal | low
    status: str  # todo | done
    source_bundle_id: str
    source_title: str
    fingerprint: str
    created_at: str
    completed_at: str
    source_platform: str = "wechat"  # wechat | qq | wecom | manual

    task_uuid: str = ''
    revision: int = 1
    updated_at: str = ''
    kind: str = 'task'
    decision: str = 'accepted'
    scheduled_date: str = ''
    starts_at: str = ''
    due_precision: str = ''
    time_raw: str = ''
    time_origin: str = ''
    timezone: str = 'local'
    notes: str = ''
    submission_status: str = 'unknown'
    deferred_until: str = ''
    defer_reason: str = ''
    manual_fields: str = ''
    pinned: int = 0
    initiator: str = ''
    delivery_status: str = 'none'
    # Local organization: at most one two-level category, plus the source of
    # the assignment so an AI rerun never overwrites a human decision.
    category_id: str = ''
    category_source: str = ''
    category_confidence: float = 0.0
    category_suggestion_id: str = ''
    category_needs_review: int = 0
    category_suggestion_parent: str = ''
    category_suggestion_child: str = ''

    @property
    def finished(self):
        return self.status=="done" and self.delivery_status!="pending"

    @property
    def task_id(self) -> str:
        return self.task_uuid

    @property
    def source_app(self) -> str:
        return self.source_platform


_MANUAL_SOURCE_TITLES = frozenset(
    {"", "手动新建", "手动添加", "桌面软件添加", "桌面小浮窗", "桌面工作台"}
)


def normalize_source_platform(
    source_platform: str | None = None,
    *,
    source_bundle_id: str = "",
    source_title: str = "",
) -> str:
    """Normalize the platform and preserve explicit names such as course and import."""
    raw = str(source_platform or "").strip().lower()
    if raw:
        if raw in ("qq", "qq_local_db", "qq_onebot", "qq_group"):
            return "qq"
        if raw in (
            "wecom",
            "wxwork",
            "wecom_callback",
            "wecom_webhook",
            "wecom_local_db",
            "wecom_uia",
            "wecom_drop",
            "wecom_clipboard",
            "enterprise_wechat",
            "qiwei",
        ):
            return "wecom"
        if raw in ("manual", "local", "user"):
            return "manual"
        if raw in ("wechat", "wx", "weixin"):
            return "wechat"
        return raw

    bid = str(source_bundle_id or "").strip().lower()
    stitle = str(source_title or "").strip()
    stitle_low = stitle.lower()
    if bid.startswith("qq:") or stitle_low.startswith("qq"):
        return "qq"
    if (
        bid.startswith("wecom:")
        or bid.startswith("wxwork:")
        or stitle_low.startswith(("wecom", "wxwork", "企微", "企业微信"))
    ):
        return "wecom"
    if bid == "manual" or stitle in _MANUAL_SOURCE_TITLES:
        return "manual"
    return "wechat"


@dataclass
class SyncLogRecord:
    id: int
    synced_at: str
    trigger_type: str  # hourly | manual | bundle_extract
    agent_name: str
    bundles_scanned: int
    new_tasks_count: int
    summary: str
    status: str  # success | noop | error


def task_fingerprint(title: str) -> str:
    norm = "".join(ch.lower() for ch in title.strip() if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")
    return hashlib.sha1(norm.encode("utf-8", errors="ignore")).hexdigest()[:16]


@dataclass
class DeliveryRecord:
    id: int
    bundle_id: str
    target_id: str
    target_name: str
    template_name: str
    status: str  # running | success | error
    mode: str
    summary: str
    output_text: str
    output_path: str
    created_at: str


class InboxStore:
    """Thread-safe lightweight SQLite repository for captured bundles and delivery runs."""

    def __init__(self, db_path: Path | None = None, *, existing_only: bool = False) -> None:
        self.db_path = db_path or INBOX_DB_PATH
        self._existing_only = existing_only
        if existing_only:
            # A client attaching to a running workbench must not migrate, purge
            # retained evidence or silently create a second database on startup.
            from .migration import VERSION

            with self._connect() as db:
                required = {"tasks", "action_runs", "commands", "task_events", "task_sources",
                            "sources", "source_events", "evidence", "local_version", "exam_reviews",
                            "selection", "provider_rules", "reminders"}
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                columns = {r["name"] for r in db.execute("PRAGMA table_info(reminders)")}
                if (db.execute("PRAGMA user_version").fetchone()[0] != VERSION or not required <= tables
                        or not {"lease_until", "resolved_at", "ack_at", "kind", "phase", "basis"} <= columns):
                    raise RuntimeError("工作台数据结构不兼容，请先用工作台核对版本")
        else:
            ensure_data_dirs()
            self._init_schema()
        from .task_service import TaskService
        self.service = TaskService(self)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        if self._existing_only:
            conn = sqlite3.connect(self.db_path.absolute().as_uri() + "?mode=rw", uri=True, timeout=15)
        else:
            conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=15000")
            conn.execute("PRAGMA foreign_keys=ON")
            if getattr(self, "_wal", False):
                conn.execute("PRAGMA synchronous=NORMAL")
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            from .migration import migrate
            migrate(conn, self.db_path,
                """
                CREATE TABLE IF NOT EXISTS bundles (
                    bundle_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    source TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    bundle_dir TEXT NOT NULL,
                    markdown_path TEXT NOT NULL,
                    plain_text TEXT NOT NULL,
                    markdown_text TEXT NOT NULL,
                    messages_json TEXT NOT NULL,
                    participants_json TEXT NOT NULL,
                    attachments_json TEXT NOT NULL,
                    urls_json TEXT NOT NULL,
                    original_archives_json TEXT NOT NULL,
                    batch_count INTEGER NOT NULL DEFAULT 1,
                    queued_for_merge INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS deliveries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    bundle_id TEXT NOT NULL,
                    target_id TEXT NOT NULL,
                    target_name TEXT NOT NULL,
                    template_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    summary TEXT NOT NULL DEFAULT '',
                    output_text TEXT NOT NULL DEFAULT '',
                    output_path TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(bundle_id) REFERENCES bundles(bundle_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_bundles_created ON bundles(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_deliveries_bundle ON deliveries(bundle_id, id DESC);

                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT '',
                    owner TEXT NOT NULL DEFAULT '',
                    deadline TEXT NOT NULL DEFAULT '',
                    priority TEXT NOT NULL DEFAULT 'normal',
                    status TEXT NOT NULL DEFAULT 'todo',
                    source_bundle_id TEXT NOT NULL DEFAULT '',
                    source_title TEXT NOT NULL DEFAULT '',
                    source_platform TEXT NOT NULL DEFAULT 'wechat',
                    fingerprint TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    completed_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS sync_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    synced_at TEXT NOT NULL,
                    trigger_type TEXT NOT NULL,
                    agent_name TEXT NOT NULL,
                    bundles_scanned INTEGER NOT NULL DEFAULT 0,
                    new_tasks_count INTEGER NOT NULL DEFAULT 0,
                    summary TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status, id DESC);
                CREATE INDEX IF NOT EXISTS idx_tasks_fp ON tasks(fingerprint);
                CREATE INDEX IF NOT EXISTS idx_sync_logs_time ON sync_logs(id DESC);
                """
            )
            # Also initialize on existing v3 databases, where migrate() is a no-op.
            from .reminders import ensure_schema
            ensure_schema(conn, self.db_path)
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='workspace_dirs'").fetchone():
                conn.execute("""CREATE TABLE IF NOT EXISTS workspace_dirs(
                    task_id TEXT PRIMARY KEY REFERENCES tasks(task_uuid),
                    rel_path TEXT NOT NULL COLLATE NOCASE UNIQUE)""")
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            from . import routines

            routines.ensure_schema(conn)
            conn.execute("""CREATE TABLE IF NOT EXISTS workspace_prefs(
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS workspace_spaces(
                space_id TEXT PRIMARY KEY,
                name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                folder TEXT NOT NULL COLLATE NOCASE UNIQUE,
                external_path TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS task_spaces(
                task_id TEXT PRIMARY KEY REFERENCES tasks(task_uuid) ON DELETE CASCADE,
                space_id TEXT NOT NULL REFERENCES workspace_spaces(space_id) ON DELETE CASCADE)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS task_subtasks(
                subtask_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(task_uuid) ON DELETE CASCADE,
                title TEXT NOT NULL, position INTEGER NOT NULL,
                duration_seconds INTEGER NOT NULL DEFAULT 1500,
                elapsed_seconds REAL NOT NULL DEFAULT 0,
                started_at TEXT NOT NULL DEFAULT '', done INTEGER NOT NULL DEFAULT 0,
                completed_at TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
            conn.execute("""CREATE INDEX IF NOT EXISTS idx_subtasks_task_pos
                            ON task_subtasks(task_id,position,created_at)""")
            conn.execute("""CREATE INDEX IF NOT EXISTS idx_subtasks_running
                            ON task_subtasks(started_at) WHERE started_at != ''""")
            # Materialize the heartbeat in the writer's transaction. Same-second
            # edits, deletions and reminder acknowledgements must all be visible.
            conn.execute("CREATE TABLE IF NOT EXISTS local_version(id INTEGER PRIMARY KEY, seq INTEGER NOT NULL)")
            conn.execute("INSERT OR IGNORE INTO local_version VALUES(1,0)")
            for table in (
                "tasks",
                "sync_logs",
                "task_subtasks",
                "reminders",
                "routines",
                "routine_logs",
                "workspace_prefs",
                "workspace_spaces",
                "task_spaces",
                "task_categories",
            ):
                for op in ("INSERT", "UPDATE", "DELETE"):
                    conn.execute(f"""CREATE TRIGGER IF NOT EXISTS version_{table}_{op}
                        AFTER {op} ON {table} BEGIN UPDATE local_version SET seq=seq+1 WHERE id=1; END""")
            # Reuse the schema connection. Retention must run on every open, even for paused sources.
            from .ingestion import purge_expired
            purge_expired(conn)
            # Only switch the journal after migration checks and backups have succeeded.
            conn.commit()
            try:
                self._wal = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
                if self._wal:
                    conn.execute("PRAGMA synchronous=NORMAL")
            except sqlite3.OperationalError as exc:
                self._wal = False
                logging.warning("数据库沿用默认日志设置 %s", type(exc).__name__)

    def save_bundle(self, bundle: ParsedBundle, queued_for_merge: bool = False, *, db=None) -> None:
        with self.service.transaction(db) as conn:
            conn.execute(
                """
                INSERT INTO bundles (
                    bundle_id, title, source, created_at, bundle_dir, markdown_path,
                    plain_text, markdown_text, messages_json, participants_json,
                    attachments_json, urls_json, original_archives_json, batch_count, queued_for_merge
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(bundle_id) DO UPDATE SET queued_for_merge=excluded.queued_for_merge,
                title=excluded.title,plain_text=excluded.plain_text,markdown_text=excluded.markdown_text,
                messages_json=excluded.messages_json,attachments_json=excluded.attachments_json
                """,
                (
                    bundle.bundle_id,
                    bundle.title,
                    bundle.source,
                    bundle.created_at,
                    bundle.bundle_dir,
                    bundle.markdown_path,
                    bundle.plain_text,
                    bundle.markdown_text,
                    json.dumps([m.__dict__ for m in bundle.messages], ensure_ascii=False),
                    json.dumps(bundle.participants, ensure_ascii=False),
                    json.dumps([a.__dict__ for a in bundle.attachments], ensure_ascii=False),
                    json.dumps(bundle.urls, ensure_ascii=False),
                    json.dumps(bundle.original_archives, ensure_ascii=False),
                    bundle.batch_count,
                    1 if queued_for_merge else 0,
                ),
            )

    def _row_to_bundle(self, row: sqlite3.Row) -> ParsedBundle:
        msgs = [ChatMessage(**m) for m in json.loads(row["messages_json"] or "[]")]
        atts = [AttachmentInfo(**a) for a in json.loads(row["attachments_json"] or "[]")]
        return ParsedBundle(
            bundle_id=row["bundle_id"],
            title=row["title"],
            source=row["source"],
            created_at=row["created_at"],
            bundle_dir=row["bundle_dir"],
            markdown_path=row["markdown_path"],
            plain_text=row["plain_text"],
            markdown_text=row["markdown_text"],
            messages=msgs,
            participants=json.loads(row["participants_json"] or "[]"),
            attachments=atts,
            urls=json.loads(row["urls_json"] or "[]"),
            original_archives=json.loads(row["original_archives_json"] or "[]"),
            batch_count=int(row["batch_count"] or 1),
        )

    def list_bundles(self, search: str = "", limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if search.strip():
                like = f"%{search.strip()}%"
                rows = conn.execute(
                    """
                    SELECT b.*,
                           (SELECT COUNT(*) FROM deliveries d WHERE d.bundle_id = b.bundle_id AND d.status = 'success') AS success_count
                    FROM bundles b
                    WHERE b.title LIKE ? OR b.plain_text LIKE ? OR b.participants_json LIKE ?
                    ORDER BY b.created_at DESC
                    LIMIT ?
                    """,
                    (like, like, like, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT b.*,
                           (SELECT COUNT(*) FROM deliveries d WHERE d.bundle_id = b.bundle_id AND d.status = 'success') AS success_count
                    FROM bundles b
                    ORDER BY b.created_at DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            result = []
            for r in rows:
                result.append(
                    {
                        "bundle": self._row_to_bundle(r),
                        "queued_for_merge": bool(r["queued_for_merge"]),
                        "success_count": int(r["success_count"] or 0),
                    }
                )
            return result

    def get_bundle(self, bundle_id: str) -> ParsedBundle | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM bundles WHERE bundle_id = ?", (bundle_id,)).fetchone()
            return self._row_to_bundle(row) if row else None

    def set_queued_for_merge(self, bundle_id: str, queued: bool) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE bundles SET queued_for_merge = ? WHERE bundle_id = ?",
                (1 if queued else 0, bundle_id),
            )

    def get_queued_bundles(self) -> list[ParsedBundle]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM bundles WHERE queued_for_merge = 1 ORDER BY created_at ASC"
            ).fetchall()
            return [self._row_to_bundle(r) for r in rows]

    def clear_merge_queue(self) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE bundles SET queued_for_merge = 0 WHERE queued_for_merge = 1")

    def delete_bundle(self, bundle_id: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM deliveries WHERE bundle_id = ?", (bundle_id,))
            conn.execute("DELETE FROM bundles WHERE bundle_id = ?", (bundle_id,))

    def record_delivery(
        self,
        *,
        bundle_id: str,
        target_id: str,
        target_name: str,
        template_name: str,
        status: str,
        mode: str,
        summary: str = "",
        output_text: str = "",
        output_path: str = "",
    ) -> int:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO deliveries (
                    bundle_id, target_id, target_name, template_name, status,
                    mode, summary, output_text, output_path, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    bundle_id,
                    target_id,
                    target_name,
                    template_name,
                    status,
                    mode,
                    summary,
                    output_text,
                    output_path,
                    now,
                ),
            )
            return int(cur.lastrowid)

    def update_delivery(
        self,
        delivery_id: int,
        *,
        status: str,
        summary: str,
        output_text: str,
        output_path: str = "",
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE deliveries
                SET status = ?, summary = ?, output_text = ?, output_path = ?
                WHERE id = ?
                """,
                (status, summary, output_text, output_path, delivery_id),
            )

    def list_deliveries(self, bundle_id: str) -> list[DeliveryRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM deliveries WHERE bundle_id = ? ORDER BY id DESC",
                (bundle_id,),
            ).fetchall()
            return [
                DeliveryRecord(
                    id=int(r["id"]),
                    bundle_id=r["bundle_id"],
                    target_id=r["target_id"],
                    target_name=r["target_name"],
                    template_name=r["template_name"],
                    status=r["status"],
                    mode=r["mode"],
                    summary=r["summary"],
                    output_text=r["output_text"],
                    output_path=r["output_path"],
                    created_at=r["created_at"],
                )
                for r in rows
            ]

    # ── Tasks & Hourly Sync Logs ────────────────────────────────────────────

    @staticmethod
    def _row_to_task(r: sqlite3.Row) -> TaskItem:
        return TaskItem(**{k: r[k] for k in TaskItem.__dataclass_fields__})

    def add_task(self, **fields) -> tuple[TaskItem, bool]:
        return self.service.create(**fields)

    def list_tasks(
        self,
        include_done: bool = True,
        include_archived: bool = False,
        status: str | None = None,
        source_platform: str | None = None,
    ) -> list[TaskItem]:
        clauses: list[str] = []
        params: list[Any] = []

        if not include_archived:
            clauses.append("decision != 'ignored'")
        if status is not None and str(status).strip() != "":
            st = str(status).strip().lower()
            if st != "all":
                clauses.append("status = ?")
                params.append(st)
        else:
            if include_done and include_archived:
                pass
            elif include_done:
                clauses.append("status IN ('todo', 'doing', 'review', 'done') AND decision != 'ignored'")
            else:
                clauses.append("(status IN ('todo','doing','review') OR status='done' AND delivery_status='pending') AND decision='accepted'")

        sp_raw = str(source_platform or "").strip().lower()
        if sp_raw and sp_raw != "all":
            sp = normalize_source_platform(sp_raw)
            clauses.append("source_platform = ?")
            params.append(sp)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT {','.join(TaskItem.__dataclass_fields__)} FROM tasks
            {where_sql}
            ORDER BY
                CASE status WHEN 'todo' THEN 0 WHEN 'done' THEN 1 ELSE 2 END ASC,
                CASE priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END ASC,
                id DESC
        """
        with self._connect() as conn:
            conn.row_factory = None
            return [TaskItem(*row) for row in conn.execute(sql, params)]

    def count_tasks_by_platform(self, status: str = "todo") -> dict[str, int]:
        """Return task counts broken down by platform (`all`, `wechat`, `qq`, `manual`)."""
        counts = {"all": 0, "wechat": 0, "qq": 0, "manual": 0}
        st = str(status or "").strip().lower()
        with self._connect() as conn:
            if st and st != "all":
                rows = conn.execute(
                    "SELECT source_platform, COUNT(*) AS cnt FROM tasks WHERE status = ? GROUP BY source_platform",
                    (st,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT source_platform, COUNT(*) AS cnt FROM tasks WHERE status IN ('todo', 'doing', 'review', 'done') AND decision != 'ignored' GROUP BY source_platform"
                ).fetchall()
        for r in rows:
            plat = normalize_source_platform(str(r["source_platform"] or "wechat"))
            cnt = int(r["cnt"] or 0)
            counts["all"] += cnt
            if plat in counts:
                counts[plat] += cnt
            else:
                counts[plat] = cnt
        return counts

    def import_from_qq_store(self, qq_db_path: Path) -> int:
        """Import using the source database and stable row ID."""
        src_path = Path(qq_db_path)
        if not src_path.is_file():
            return 0

        try:
            src_conn = sqlite3.connect(src_path.resolve().as_uri()+"?mode=ro", uri=True, timeout=10)
        except sqlite3.Error:
            return 0
        src_conn.row_factory = sqlite3.Row
        try:
            tbl = src_conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'tasks'"
            ).fetchone()
            if tbl is None:
                return 0
            rows = src_conn.execute("SELECT * FROM tasks ORDER BY id ASC").fetchall()
            plans = {}
            if src_conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_meta'").fetchone():
                plans = dict(src_conn.execute(
                    """SELECT key,value FROM sync_meta WHERE key GLOB 'scheduled_date:*'
                       OR key GLOB 'starts_at:*' OR key GLOB 'decision:*'"""
                ))
        finally:
            src_conn.close()

        imported = 0
        for row in rows:
            keys = set(row.keys())
            title = str(row["title"] or "").strip() if "title" in keys else ""
            if not title:
                continue
            detail = str(row["detail"] or "").strip() if "detail" in keys else ""
            raw_prio = str(row["priority"] or "normal").strip().lower() if "priority" in keys else "normal"
            prio = "high" if raw_prio in ("high", "urgent", "p0", "p1") else (
                "low" if raw_prio in ("low", "p3") else "normal"
            )
            deadline = ""
            if "due_text" in keys and row["due_text"]:
                deadline = str(row["due_text"]).strip()
            elif "deadline" in keys and row["deadline"]:
                deadline = str(row["deadline"]).strip()

            source_type = str(row["source_type"] or "qq_local_db").strip().lower() if "source_type" in keys else "qq_local_db"
            source_chat = str(row["source_chat"] or "").strip() if "source_chat" in keys else ""
            raw_status = str(row["status"] or "pending").strip().lower() if "status" in keys else "pending"
            row_id = row["id"] if "id" in keys else ""

            if source_type == "manual":
                platform = "manual"
                bundle_id = "manual"
                src_title = source_chat or "手动新建"
            else:
                platform = "qq"
                bundle_id = f"qq:import:{row_id}"
                if source_chat:
                    src_title = source_chat if source_chat.lower().startswith("qq") else f"QQ · {source_chat}"
                else:
                    src_title = "QQ 群通知"

            plan = plans.get(f"scheduled_date:{row_id}", "")
            if plan:
                try:
                    plan = date.fromisoformat(plan).isoformat()
                except (ValueError, TypeError):
                    plan = ""
            start = plans.get(f"starts_at:{row_id}", "")
            if start:
                try:
                    datetime.fromisoformat(start)
                except (ValueError, TypeError):
                    start = ""
            candidate = raw_status != "done" and plans.get(f"decision:{row_id}") == "candidate"
            task, created = self.add_task(
                title=title,
                scheduled_date=plan,
                starts_at=start,
                decision="candidate" if candidate else "accepted",
                detail=detail,
                owner="我",
                deadline=deadline,
                priority=prio,
                source_bundle_id=bundle_id,
                source=("qq",hashlib.sha256(str(src_path.resolve()).encode()).hexdigest(),"import","task",str(row_id)),
                source_title=src_title,
                source_platform=platform,
                deduplicate=True,
            )
            if created:
                if raw_status == "done":
                    self.toggle_task(task.id, True)
                imported += 1
        return imported

    def toggle_task(self, task_id: int, done: bool) -> None:
        self.service.change(task_id, "complete" if done else "restore")

    def update_task_deadline(self, task_id: int, deadline: str) -> None:
        self.service.change(task_id, "edit", {"deadline": deadline})

    def delete_task(self, task_id: int) -> None:
        self.service.change(task_id, "ignore")

    def clear_completed_tasks(self) -> int:
        return self.service.clear_done()

    def get_bundles_since(self, since_ts: str, limit: int = 20) -> list[ParsedBundle]:
        with self._connect() as conn:
            if since_ts:
                rows = conn.execute(
                    "SELECT * FROM bundles WHERE created_at > ? ORDER BY created_at DESC LIMIT ?",
                    (since_ts, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM bundles ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [self._row_to_bundle(r) for r in rows]

    def record_sync_log(
        self,
        *,
        trigger_type: str,
        agent_name: str,
        bundles_scanned: int,
        new_tasks_count: int,
        summary: str,
        status: str,
        health: str = "",
    ) -> SyncLogRecord:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO sync_logs (
                    synced_at, trigger_type, agent_name, bundles_scanned,
                    new_tasks_count, summary, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (now, trigger_type, agent_name, bundles_scanned, new_tasks_count, summary, status),
            )
            if trigger_type in ("hybrid_qq", "hybrid_wecom"):
                from .reminders import record_health
                record_health(conn, trigger_type.removeprefix("hybrid_"),
                              health or ("failed" if status == "error" else ""), now)
            return SyncLogRecord(
                id=int(cur.lastrowid),
                synced_at=now,
                trigger_type=trigger_type,
                agent_name=agent_name,
                bundles_scanned=bundles_scanned,
                new_tasks_count=new_tasks_count,
                summary=summary,
                status=status,
            )

    def list_sync_logs(self, limit: int = 30) -> list[SyncLogRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM sync_logs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [
                SyncLogRecord(
                    id=int(r["id"]),
                    synced_at=r["synced_at"],
                    trigger_type=r["trigger_type"],
                    agent_name=r["agent_name"],
                    bundles_scanned=int(r["bundles_scanned"]),
                    new_tasks_count=int(r["new_tasks_count"]),
                    summary=r["summary"],
                    status=r["status"],
                )
                for r in rows
            ]

    def get_last_sync_time(self) -> str:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT synced_at FROM sync_logs WHERE status IN ('success', 'noop') ORDER BY id DESC LIMIT 1"
            ).fetchone()
            return str(row["synced_at"]) if row else ""
