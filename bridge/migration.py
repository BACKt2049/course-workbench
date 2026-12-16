"""Atomic additive upgrade. No network calls or model access during startup."""

from contextlib import closing
from datetime import datetime
from pathlib import Path
import sqlite3
from uuid import uuid4

VERSION = 5
COLUMNS = {
    "task_uuid": "",
    "revision": 1,
    "updated_at": "",
    "kind": "task",
    "decision": "accepted",
    "scheduled_date": "",
    "starts_at": "",
    "due_precision": "",
    "time_raw": "",
    "time_origin": "",
    "timezone": "local",
    "notes": "",
    "submission_status": "unknown",
    "deferred_until": "",
    "defer_reason": "",
    "manual_fields": "",
    "pinned": 0,
}


def verify(db):
    if (
        db.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
        or db.execute("PRAGMA foreign_key_check").fetchone()
    ):
        raise ValueError("数据库完整性校验失败")


def backup_db(path: Path, target: Path):
    target.parent.mkdir(exist_ok=True, parents=True)
    with (
        closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as src,
        closing(sqlite3.connect(target)) as dst,
    ):
        src.backup(dst)
        verify(dst)


def migrate(db, path, base_sql):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version > VERSION:
        raise RuntimeError("请使用支持此数据库版本的客户端")
    if version == VERSION:
        return
    db.execute("BEGIN IMMEDIATE")
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version == VERSION:
        return
    if version > VERSION:
        raise RuntimeError("请使用支持此数据库版本的客户端")
    old = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tasks'").fetchone()
    if old:
        backup_db(path, path.parent / "backups" / f"{path.stem}-v{version}-{uuid4().hex}.db")

    # executescript would implicitly commit a pending migration.
    def execute_script(sql):
        statement = ""
        for line in sql.splitlines(True):
            statement += line
            if sqlite3.complete_statement(statement):
                db.execute(statement)
                statement = ""
        if statement.strip():
            raise ValueError("Incomplete migration")

    if version == 0:
        _upgrade_v1(db, execute_script, base_sql)
    if version < 2:
        execute_script(Path(__file__).with_name("campus").joinpath("schema.sql").read_text(encoding="utf-8"))
        db.execute("INSERT OR IGNORE INTO migrations SELECT 2,?,count(*) FROM tasks", (datetime.now().isoformat(),))
    columns = {r["name"] for r in db.execute("PRAGMA table_info(tasks)")}
    for name, default in (("initiator", ""), ("delivery_status", "none")):
        if name not in columns:
            db.execute(f"ALTER TABLE tasks ADD COLUMN {name} TEXT NOT NULL DEFAULT '{default}'")
    for name, kind, default in (
        ("category_id", "TEXT", "''"),
        ("category_source", "TEXT", "''"),
        ("category_confidence", "REAL", "0"),
        ("category_suggestion_id", "TEXT", "''"),
        ("category_needs_review", "INTEGER", "0"),
        ("category_suggestion_parent", "TEXT", "''"),
        ("category_suggestion_child", "TEXT", "''"),
    ):
        if name not in columns:
            db.execute(f"ALTER TABLE tasks ADD COLUMN {name} {kind} NOT NULL DEFAULT {default}")
    execute_script(Path(__file__).with_name("personal.sql").read_text(encoding="utf-8"))
    db.execute(
        "INSERT OR IGNORE INTO migrations SELECT ?,?,count(*) FROM tasks",
        (VERSION, datetime.now().isoformat(timespec="seconds")),
    )
    verify(db)
    db.execute(f"PRAGMA user_version={VERSION}")


def _upgrade_v1(db, execute_script, base_sql):
    execute_script(base_sql)
    columns = {r["name"] for r in db.execute("PRAGMA table_info(tasks)")}
    if "source_platform" not in columns:
        db.execute("ALTER TABLE tasks ADD COLUMN source_platform TEXT NOT NULL DEFAULT 'wechat'")
        from .storage import normalize_source_platform

        for row in db.execute("SELECT id,source_bundle_id,source_title FROM tasks").fetchall():
            tag = normalize_source_platform(source_bundle_id=row[1], source_title=row[2])
            db.execute("UPDATE tasks SET source_platform=? WHERE id=?", (tag, row[0]))
    db.execute("CREATE INDEX IF NOT EXISTS idx_tasks_platform ON tasks(source_platform,status,id DESC)")
    for name, default in COLUMNS.items():
        if name not in columns:
            kind = "INTEGER" if isinstance(default, int) else "TEXT"
            db.execute(f"ALTER TABLE tasks ADD COLUMN {name} {kind} NOT NULL DEFAULT {default!r}")
    rows = db.execute("SELECT id,deadline,created_at FROM tasks WHERE task_uuid=''").fetchall()
    from .task_time import precision

    for tid, due, stamp in rows:
        db.execute(
            """UPDATE tasks SET task_uuid=?,updated_at=?,time_raw=?,time_origin='legacy',
                      due_precision=? WHERE id=?""",
            (str(uuid4()), stamp or "", due or "", precision(due, stamp, legacy=True), tid),
        )
    execute_script(Path(__file__).with_name("workbench_schema.sql").read_text(encoding="utf-8"))
    stamp = datetime.now().isoformat(timespec="seconds")
    db.execute(
        """INSERT INTO task_events(task_id,revision,actor,operation,changes,created_at)
                  SELECT task_uuid,revision,'system','migration','{}',? FROM tasks""",
        (stamp,),
    )
    # Only future, exact legacy timestamps qualify for a new notification.
    for task_id, deadline in db.execute("""SELECT task_uuid,deadline FROM tasks
                    WHERE due_precision='minute' AND status='todo'""").fetchall():
        due = datetime.fromisoformat(deadline)
        if due > datetime.now():
            db.execute(
                "INSERT INTO reminders(reminder_id,task_id,trigger_at) VALUES (?,?,?)",
                (str(uuid4()), task_id, due.isoformat(sep=" ", timespec="seconds")),
            )
    db.execute("INSERT INTO migrations VALUES(?,?,?)", (1, stamp, len(rows)))
