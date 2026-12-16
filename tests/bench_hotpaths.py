"""Offline wave 3 benchmark. Run twice with --record FILE then --compare FILE.

Run from an isolated PowerShell session as in AGENTS.md. No timing thresholds.
Use --source DIR to benchmark another copy of the three application packages.
"""
import argparse
from datetime import datetime
from hashlib import sha256
from itertools import count
import json
import os
from pathlib import Path
from statistics import median
import sys
import tempfile
from time import perf_counter_ns
from unittest.mock import patch
from uuid import UUID

AT = datetime(2026, 12, 10, 12)


class FixedTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return AT.replace(tzinfo=tz)


def benchmark(root, repeats):
    from bridge import ingestion, lead_time, parser, providers, reminders, task_service
    from bridge.storage import InboxStore
    from bridge.task_workspace import TaskContextBuilder, file_hash

    signatures = {}

    def check(name, value):
        signatures[name] = task_service.digest(value)

    def measure(label, call):
        times = []
        for _ in range(repeats + 1):
            start = perf_counter_ns()
            result = call()
            times.append((perf_counter_ns() - start) / 1e6)
        print(f"{label:20s} {median(times[1:]):9.3f} ms")
        return result

    path = root / "bench.db"
    store = InboxStore(path)
    service = store.service
    builder = TaskContextBuilder(service)
    messages = [dict(sender="学生", serverId=str(i + 1), text=f"整理材料 {i}", time=str(AT))
                for i in range(1000)]
    ids = count(1)
    with (patch.object(task_service, "uuid4", lambda: UUID(int=next(ids))),
          patch.object(reminders, "uuid4", lambda: UUID(int=next(ids))),
          service.transaction() as db):
        providers.configure(db, "wechat", dict(account_key="fixture", mode="all"), 0)
        sid = ingestion.register(db, "wechat", "fixture", "group", "合成群")
        ingestion.stage(db, sid, messages[:500])
        db.execute("UPDATE source_events SET state='done'")
        target, _ = service.create(db=db, title="材料整理", deadline="2026-12-10 10:00")
        db.execute("INSERT INTO evidence SELECT ?,event_id,body FROM source_events", (target.task_uuid,))
        for i in range(1, 500):
            service.create(db=db, title=("报告", "报名", "签到")[i % 3] + str(i),
                           deadline=f"2026-12-{i % 10 + 1:02} 09:{i % 60:02}",
                           priority=("normal", "high", "low")[i % 3])
        for i in range(12):
            material = root / f"模板{i}.txt"
            material.write_bytes(bytes([i]) * 65536)
            target = builder.attach(target.id, material, target.revision, db=db)

    def dashboard():
        tasks = store.list_tasks()
        groups = [task_service.today_group(t) for t in tasks]
        events = service.reminders.center(AT)
        lead = [lead_time.evaluate_task_lead_time(t, now=AT) for t in tasks]
        ordered = lead_time.sort_tasks_with_lead_time(tasks, now=AT)
        return tasks, groups, events, lead, ordered

    tasks, groups, events, lead, ordered = measure("dashboard", dashboard)
    assert len(tasks) == events["total"] == 500
    check("tasks", [vars(t) for t in tasks])
    check("groups", groups)
    check("reminders", events)
    check("lead", lead)
    check("order", [t.id for t in ordered])
    reopened = measure("reopen", lambda: InboxStore(path))
    assert reopened.list_tasks() == tasks and reopened.service.reminders.center(AT) == events

    text = "\n".join(f"· 李老师\n2026-12-01 09:00\n第 {i} 份材料\n学生 2026-12-01 10:00\n收到 {i}"
                     for i in range(2000))
    parsed = measure("parse", lambda: parser.parse_wechat_chat_text(text))
    assert len(text.splitlines()) == 10000 and len(parsed) == 4000
    check("messages", [vars(m) for m in parsed])
    with service.transaction() as db:
        batch = ingestion.register(db, "wechat", "fixture", "batch", "合成批次")
        db.execute("SAVEPOINT batch")

        def stage():
            db.execute("ROLLBACK TO batch")
            return ingestion.stage(db, batch, messages)

        assert measure("stage", stage) == 1000
        assert ingestion.stage(db, batch, messages) == 0
        db.execute("RELEASE batch")
        rows = db.execute("""SELECT e.*,i.* FROM source_events e JOIN message_info i USING(event_id)
                             WHERE source_id=? ORDER BY e.rowid""", (batch,)).fetchall()
        assert len(rows) == 1000
        check("staged", [tuple(r) for r in rows])
    check("evidence", service.related(target.id, "evidence"))

    def files(folder):
        return {p.relative_to(folder).as_posix(): file_hash(p) for p in folder.rglob("*") if p.is_file()}

    first = builder.export(target.id, target.revision)
    snapshot = files(first[0])
    check("workspace", snapshot)
    for opening in (False, True):
        result = measure("open" if opening else "refresh",
                         lambda: builder.export(target.id, target.revision, open_only=opening))
        assert result == first and files(result[0]) == snapshot
    return signatures


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1])
    cli.add_argument("--repeats", type=int, default=15)
    group = cli.add_mutually_exclusive_group()
    group.add_argument("--record", type=Path)
    group.add_argument("--compare", type=Path)
    args = cli.parse_args()
    if not __debug__ or args.repeats < 1:
        cli.error("Run with assertions enabled and --repeats >= 1")
    sys.path.insert(0, str(args.source.resolve()))
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        os.environ.update(WECHAT_BRIDGE_DATA_DIR=str(root), QQ_TODO_HOME=str(root / "qq"),
                          WECOM_TODO_HOME=str(root / "wecom"), USERPROFILE=tmp, HOME=tmp,
                          APPDATA=str(root / "Roaming"), LOCALAPPDATA=str(root / "Local"))
        with patch("bridge.task_service.datetime", FixedTime), patch("bridge.lead_time.datetime", FixedTime):
            result = benchmark(root, args.repeats)
    payload = json.dumps(result, sort_keys=True).encode()
    if args.record:
        args.record.write_bytes(payload)
    if args.compare:
        expected = json.loads(args.compare.read_bytes())
        if result != expected:
            raise AssertionError([k for k in result.keys() | expected.keys() if result.get(k) != expected.get(k)])
    print("SHA256", sha256(payload).hexdigest(), len(result), "checks")


if __name__ == "__main__":
    main()
