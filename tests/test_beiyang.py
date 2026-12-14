"""Offline end-to-end fixtures for the v3 schema and local workbench."""

import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from bridge import extraction, ingestion
from bridge.storage import InboxStore
from bridge.task_api import TaskAPI
from bridge.task_service import Conflict, digest, uid


class Client:
    def __init__(self):
        self.user = "first"
        self.calls = []
        self.messages = []

    def get_status(self):
        return {"selfWxid": self.user}

    def list_sessions(self, limit):
        return [{"username": "A@chatroom", "nickname": "导师群", "lastMessage": "私密"}, {"username": "B"}]

    def get_messages(self, key, **kwargs):
        self.calls.append(key)
        return self.messages


class Beiyang(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = InboxStore(self.root / "inbox.db")
        self.s = self.store.service
        self.api = TaskAPI(self.store, True)
        self.client = Client()
        self.account = digest("first")

    def request(self, route, rev=None, method="POST", **body):
        if rev is None:
            return self.api.request("GET", "/api/v1/" + route)
        return self.api.request(method, "/api/v1/" + route, dict(expected_revision=rev, **body), uid())

    def choose(self, rev=0, **item):
        return self.request(
            "providers/wechat/conversations",
            rev,
            "PATCH",
            account_key=self.account,
            conversations=[dict(talker="A@chatroom", name="导师群", chat_type="group", **item)],
        )

    def fetch(self):
        return ingestion.fetch(self.store, self.client, None, {}, 24, 25, 0)[0]

    def test_failed_pagination_preserves_cursor_and_retry_collects_every_message(self):
        from datetime import datetime, timedelta

        with patch("bridge.providers.time.time", return_value=1):
            self.choose()
        base = datetime(2026, 1, 1, 12)
        messages = [dict(seq=i + 1, time=(base + timedelta(seconds=i)).isoformat(), content=f"消息 {i}")
                    for i in range(121)]
        # A source can return newest messages first; a partial page is not a safe watermark.
        messages.reverse()
        failed = True

        def page(key, limit, offset, start_time, **kwargs):
            nonlocal failed
            eligible = [m for m in messages if datetime.fromisoformat(m["time"]).timestamp() >= start_time]
            if offset and failed:
                failed = False
                raise TimeoutError("synthetic failure")
            return eligible[offset:offset + limit]

        self.client.get_messages = page
        first = self.fetch()
        self.assertEqual(first["saved"], 120)
        self.assertEqual(len(first["failed_fetch"]), 1)
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT fetch_ts, fetch_seq FROM sources").fetchone()[:], (0, 0))
        self.assertEqual(self.fetch()["saved"], 1)
        self.assertEqual(self.fetch()["saved"], 0)
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM source_events").fetchone()[0], 121)

    def test_revocation_during_fetch_does_not_commit_cursor(self):
        with patch("bridge.providers.time.time", return_value=1):
            self.choose()

        def page(key, **kwargs):
            self.choose(1, revision=2, selected=False)
            return [dict(seq=1, time="2026-01-01 12:00:00", content="消息")]

        self.client.get_messages = page
        result = self.fetch()
        self.assertEqual(len(result["failed_fetch"]), 1)
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT fetch_ts, fetch_seq FROM sources").fetchone()[:], (0, 0))
            self.assertEqual(db.execute("SELECT count(*) FROM source_events").fetchone()[0], 0)

    def run_queue(self, invoke=None):
        return extraction.run_queue(
            self.store,
            {"account_key": self.account},
            {"backend": "ollama", "model": "fixture", "base_url": "http://localhost"},
            invoke or (lambda p: []),
            None,
        )

    def test_empty_selection_scope_history_and_account(self):
        with patch("bridge.wechat_db_client.WeChatDBClient", return_value=self.client):
            data = self.request("providers/wechat/conversations?type=group")
        self.assertNotIn("私密", str(data))
        self.assertEqual(len(data["conversations"]), 1)
        self.assertFalse(self.request("sources")["sources"])
        self.assertEqual(self.fetch()["sessions_checked"], 0)
        self.assertFalse(self.client.calls)
        self.client.messages = [
            dict(seq=i, time=f"2025-01-0{i} 13:00:00", content="消息") for i in range(1, 5)
        ]
        self.choose(policy={"priority": "focus"})
        self.assertEqual(self.fetch()["saved"], 0)
        self.choose(1, revision=2, history=["2025-01-02", "2025-01-03"])
        self.assertEqual(self.fetch()["saved"], 2)
        self.assertEqual(self.fetch()["saved"], 0)
        self.client.user = "second"
        self.assertEqual(self.fetch()["sessions_checked"], 0)
        self.client.user = "first"
        self.choose(2, revision=3, policy={"collection": "paused"})
        self.assertEqual(self.fetch()["sessions_checked"], 0)
        self.assertFalse(ingestion.queued(self.store, account=self.account))
        self.choose(3, revision=4, policy={"collection": "excluded"})
        self.assertEqual(self.fetch()["sessions_checked"], 0)
        with self.assertRaises(Conflict):
            self.choose(3, revision=4)

    def test_strict_bulk_and_default_exclusion(self):
        from bridge.hybrid_worker import _selected_window

        class Bulk:
            account_key = "first"

            def fetch_recent_messages(self, **kw):
                return [dict(chat_id=k, timestamp=200, text="数据") for k in ("A", "B")], {}

        with patch("bridge.providers.time.time", return_value=100):
            self.request(
                "providers/qq",
                0,
                "PATCH",
                account_key=self.account,
                mode="all",
                conversations=[dict(talker="B", selected=False)],
            )
        args = (self.store, Bulk(), "qq", {}, self.root / "wm")
        self.assertEqual([m["chat_id"] for m in _selected_window(*args)[0]], ["A"])
        self.request("providers/qq", 1, "PATCH", account_key=self.account, strict=True)
        with (
            patch.object(Bulk, "fetch_recent_messages", side_effect=AssertionError),
            self.assertRaises(ValueError),
        ):
            _selected_window(*args)

    def test_personal_roles_review_and_manual_import(self):
        role = self.request("roles", 0, name="实验室", color="#165A99", icon="研", folder="实验")["role"]
        with self.assertRaises(ValueError):
            self.request("roles/" + role["role_id"], 1, "PATCH", folder="../bad")
        task = self.request(
            "imports/zhihu",
            0,
            url="https://www.zhihu.com/question/1",
            title="笔记",
            excerpt="摘录",
            notes="补充",
        )["task"]
        route = "tasks/" + task["task_uuid"]
        updated = self.request(route + "/roles", 1, "PATCH", roles=["mentor", role["role_id"], "mentor"])[
            "task"
        ]
        self.assertEqual(len(updated["roles"]), 2)
        self.assertEqual(len(self.request("tasks?role=mentor&undated=1")["tasks"]), 1)
        self.assertEqual(self.request(route + "/roles", 2, roles=[])["task"]["roles"], [])
        exam, _ = self.s.create(title="考试", source_platform="course", kind="exam")
        child = self.request(f"tasks/{exam.id}/exam-review", 1)["task"]["exam_review"]["review"]
        self.s.change(child, "complete")
        self.assertEqual(self.s.get(exam.id).status, "todo")
        with self.assertRaises(KeyError):
            TaskAPI(self.store).request("GET", "/api/v1/roles")

    def seed(self):
        with patch("bridge.providers.time.time", return_value=1):
            self.choose(roles=["mentor", "student"])
        return self.request("sources")["sources"][0]["source_id"]

    def task_with_template(self):
        sid = self.seed()
        folder = self.root / "msg" / "file" / "2026-01"
        folder.mkdir(parents=True)
        template = folder / "模板.docx"
        template.write_bytes(b"fixture")
        with self.s.transaction() as db:
            ingestion.stage(
                db,
                sid,
                [
                    dict(
                        serverId="9007199254740993",
                        seq=7,
                        sender="王老师",
                        isSelf=False,
                        file=dict(name=template.name, md5=hashlib.md5(b"fixture").hexdigest(), size=7),
                        time="2026-01-03 12:00",
                        content="请于明天18点前提交活动总结",
                    )
                ],
                storage=self.root / "db_storage",
            )
        result = self.run_queue(lambda prompt: [dict(title="活动总结", quote="提交活动总结")])
        self.assertEqual(result["llm_errors"], [])
        task = result["added_tasks"][0]
        return sid, self.request(f"tasks/{task['id']}")["task"]

    def test_template_provenance_and_metadata(self):
        sid, t = self.task_with_template()
        self.assertEqual(t["roles"], ["mentor", "student"])
        self.assertEqual(t["initiator"], "王老师")
        self.assertTrue(t["deadline"].startswith("2026-01-04 18:00"), t["deadline"])
        evidence = self.s.related(t["id"], "evidence")[0]
        self.assertEqual(evidence["server_id"], "9007199254740993")
        self.assertEqual(json.loads(evidence["payload"])["seq"], "7")
        self.assertEqual(self.s.related(t["id"], "attachments")[0]["name"], "模板.docx")
        with self.s.transaction() as db:
            ingestion.configure(db, sid, dict(retain_days=0), 2)
            self.assertFalse(db.execute("SELECT * FROM message_info").fetchall())

    def test_desktop_snapshot_stability_recheck_and_delivery(self):
        from bridge.handoffs import Monitor

        sid, t = self.task_with_template()
        route = f"tasks/{t['id']}/"
        self.assertEqual(t["delivery_status"], "required")
        with self.assertRaises(ValueError):
            self.request(route + "handoffs", 1)
        h = self.request(route + "handoffs", 1, primary_role="mentor")
        self.assertNotIn("活动总结", h["url"])
        self.assertTrue(h["url"].startswith("codex://threads/new?path="))
        self.assertEqual(self.s.get(t["id"]).status, "todo")
        root = Path(h["path"])
        self.assertTrue(list((root / "attachments").glob("*.docx")))
        self.assertIn("学友导师", str(root))
        h2 = self.request(route + "handoffs", 1, evidence=[], files=[])
        self.assertNotEqual(h["path"], h2["path"])
        self.assertFalse(list((Path(h2["path"]) / "attachments").iterdir()))
        self.assertEqual(json.loads((Path(h2["path"]) / "context/evidence.json").read_text()), [])
        monitor = Monitor(self.api.actions)
        (root / "work" / "draft.md").write_text("draft")
        output = root / "outputs" / "summary.md"
        output.write_text("summary")
        with patch("bridge.handoffs.time.monotonic", return_value=1):
            monitor.scan()
            self.assertFalse(self.s.related(t["id"], "artifacts"))
        with patch("bridge.handoffs.time.monotonic", return_value=4):
            monitor.scan()
        t = self.request(route[:-1])["task"]
        self.assertEqual(t["status"], "review")
        a = self.s.related(t["id"], "artifacts")[0]
        t = self.request(route + "review", t["revision"], artifact_id=a["artifact_id"], accept=True)["task"]
        self.assertEqual((t["status"], t["delivery_status"]), ("done", "pending"))
        self.assertIn(t["id"], [x.id for x in self.store.list_tasks(include_done=False)])
        output.write_text("changed")
        with patch("bridge.handoffs.time.monotonic", return_value=5):
            monitor.scan()
        with patch("bridge.handoffs.time.monotonic", return_value=8):
            monitor.scan()
        t = self.request(route[:-1])["task"]
        self.assertEqual((t["status"], t["delivery_status"]), ("review", "required"))
        from bridge.task_service import today_group

        self.assertEqual(today_group(self.s.get(t["id"])), "待验收")
        a2 = self.s.related(t["id"], "artifacts")[0]
        self.assertNotEqual(a["artifact_id"], a2["artifact_id"])
        t = self.request(route + "review", t["revision"], artifact_id=a2["artifact_id"], accept=True)["task"]
        self.assertEqual(today_group(self.s.get(t["id"])), "待交付")
        for seq, (own, text) in enumerate(
            [(False, "已提交"), (True, "收到"), (True, "好的"), (True, "已提交？"), (True, "还没提交")]
        ):
            self.reply(sid, seq + 12, own, text)
        self.assertEqual(self.s.get(t["id"]).delivery_status, "pending")
        self.assertEqual([r.id for r in self.s.claim_reminders("2099-01-01")], [t["id"]])
        self.reply(sid, 30, True, "已提交")
        self.assertFalse(self.s.claim_reminders("2099-01-02"))
        t = self.request(route[:-1])["task"]
        self.assertEqual(t["delivery_status"], "delivered")
        self.assertEqual(t["submission_status"], "unknown")
        records = self.request(route + "deliveries")["deliveries"]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["body"], "已提交")
        self.request(route + "deliveries", t["revision"], action="undo", id=records[0]["id"])
        self.reply(sid, 30, True, "已提交")
        self.assertEqual(self.s.get(t["id"]).delivery_status, "pending")
        self.assertEqual(len(self.s.related(t["id"], "deliveries")), 1)
        self.assertEqual([r.id for r in self.s.claim_reminders("2099-01-03")], [t["id"]])
        self.assertFalse(self.s.claim_reminders("2099-01-04"))

    def reply(self, sid, seq, own, text, reply="9007199254740993"):
        with self.s.transaction() as db:
            ingestion.stage(
                db,
                sid,
                [
                    dict(
                        seq=seq,
                        serverId=str(seq + 100),
                        replyId=reply,
                        isSelf=own,
                        time="2026-01-03 16:00",
                        content=text,
                    )
                ],
            )
        self.assertFalse(self.run_queue()["llm_errors"])

    def test_no_guessing_delivery(self):
        sid, t = self.task_with_template()
        self.reply(sid, 11, True, "已提交", reply="")
        self.assertEqual(self.s.related(t["id"], "deliveries")[0]["state"], "candidate")
        self.s.change(t["id"], "split", {"title": "其他"})
        self.reply(sid, 12, True, "已提交")
        self.assertEqual(self.s.related(t["id"], "deliveries")[0]["state"], "candidate")
        self.assertEqual(self.s.get(t["id"]).delivery_status, "required")
        with self.s.transaction() as db:
            other = ingestion.register(db, "wechat", self.account, "B", "其他群")
        self.reply(other, 13, True, "已提交")
        self.assertEqual(len(self.s.related(t["id"], "deliveries")), 2)

    def test_v2_upgrade_failure_rollback_and_reusable_backup(self):
        from bridge.migration import verify, backup_db
        from contextlib import closing

        # Construct the previous schema in a temporary store, with real FK rows.
        task, _ = self.s.create(
            title="旧任务", source_platform="wechat", source=("wechat", "legacy", "A", "bundle", "history")
        )
        with self.s.transaction() as db:
            for name in (
                "exam_reviews",
                "delivery_events",
                "handoff_dirs",
                "message_info",
                "selection",
                "provider_rules",
                "task_roles",
                "source_roles",
                "roles",
            ):
                db.execute("DROP TABLE " + name)
            for field in ("initiator", "delivery_status"):
                db.execute("ALTER TABLE tasks DROP COLUMN " + field)
            db.execute("DELETE FROM migrations WHERE version=3")
            db.execute("PRAGMA user_version=2")
        path = self.store.db_path

        def snapshot(p):
            with closing(sqlite3.connect(p.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                verify(db)
                return (
                    db.execute("PRAGMA user_version").fetchone()[0],
                    db.execute("SELECT * FROM tasks").fetchall(),
                    db.execute("SELECT * FROM task_sources").fetchall(),
                    db.execute("SELECT * FROM migrations").fetchall(),
                )

        old = snapshot(path)
        with (
            patch("bridge.migration.verify", side_effect=[None, ValueError("rollback")]),
            self.assertRaisesRegex(ValueError, "rollback"),
        ):
            InboxStore(path)
        self.assertEqual(snapshot(path), old)
        for _ in range(2):
            upgraded = InboxStore(path)
            self.assertEqual(upgraded.service.get(task.task_uuid), task)
            result = snapshot(path)
            self.assertEqual(result[0], 3)
            self.assertEqual(result[1][0][:-2], old[1][0])
            self.assertEqual(result[2], old[2])
            self.assertEqual(result[3][:-1], old[3])
        backups = list((self.root / "backups").glob("inbox-v2-*.db"))
        self.assertEqual(len(backups), 2)
        for i, backup in enumerate(backups):
            restored = self.root / f"restore{i}.db"
            backup_db(backup, restored)
            self.assertEqual(snapshot(restored), old)

    def test_historical_tasks_need_explicit_authorized_link(self):
        sid = self.seed()
        with self.s.transaction() as db:
            ingestion.stage(
                db,
                sid,
                [
                    dict(
                        serverId="300",
                        content="个人信息不外发",
                        isSelf=False,
                        sender="王老师",
                        time="2026-01-03 12:00",
                    )
                ],
            )
        old, _ = self.s.create(
            title="旧任务", source_platform="wechat", source_title="导师群", source_bundle_id="old"
        )
        path = f"tasks/{old.id}/evidence"
        eid = self.request("sources/" + sid + "/messages")["messages"][0]["event_id"]
        self.assertEqual(self.request(path)["evidence"], [])
        with self.assertRaises(ValueError):
            self.request(path, 1, source_id=sid, event_id=eid)
        t = self.request(path, 1, source_id=sid, event_id=eid, confirm=True)["task"]
        self.assertEqual(t["initiator"], "王老师")
        self.assertEqual(len(self.request(path)["evidence"]), 1)
        h = self.request(f"tasks/{old.id}/handoffs", t["revision"])
        self.choose(1, revision=2, selected=False)
        self.assertEqual(self.request("sources/" + sid + "/preview", 3, event_id=eid)["tasks"], [])
        for suffix in ("", "/" + h["run_id"] + "/open"):
            with (
                patch("bridge.handoffs.launch", side_effect=AssertionError),
                self.assertRaises(PermissionError),
            ):
                self.request(f"tasks/{old.id}/handoffs" + suffix, t["revision"])
        with self.assertRaises(PermissionError):
            self.request(path, t["revision"], source_id=sid, event_id=eid, confirm=True)

    def test_optional_context_follows_current_consent(self):
        sid, t = self.task_with_template()
        with self.s.transaction() as db:
            ingestion.stage(db, sid, [dict(serverId="400", time="2026-01-03 13:00", content="补充上下文")])
        route = f"tasks/{t['id']}/"
        context = self.request(route + "context")["context"]
        self.assertEqual([m["body"] for m in context], ["补充上下文"])
        self.choose(1, revision=2, policy={"model": "local"})
        self.assertEqual(self.request(route + "context")["context"], [])
        with self.assertRaises(PermissionError):
            self.request(
                route + "handoffs", t["revision"], primary_role="mentor", context=[context[0]["event_id"]]
            )
        self.choose(2, revision=3, selected=False, policy={"model": "configured"})
        self.assertEqual(self.request(route + "context")["context"], [])

    def test_confirm_link_rejects_cross_account_and_respects_manual_fields(self):
        sid = self.seed()
        with self.s.transaction() as db:
            ingestion.stage(
                db,
                sid,
                [
                    dict(
                        serverId="310",
                        content="必须核对",
                        isSelf=False,
                        sender="教练",
                        time="2026-02-15 11:00",
                    )
                ],
            )
        eid = self.request("sources/" + sid + "/messages")["messages"][0]["event_id"]
        old, _ = self.s.create(
            title="旧任务",
            source_platform="wechat",
            source=("wechat", "somebody-else", "A", "message", "old"),
        )
        with self.assertRaises(ValueError):
            self.request(f"tasks/{old.id}/evidence", 1, source_id=sid, event_id=eid, confirm=True)
        manual, _ = self.s.create(title="自用", source_platform="manual")
        self.request(f"tasks/{manual.id}/evidence", 1, source_id=sid, event_id=eid, confirm=True)
        self.assertEqual(self.s.get(manual.id).initiator, "自己")
        self.assertNotIn("必须核对", str(TaskAPI(self.store).request("GET", "/api/v1/tasks")))

    def test_review_rechecks_inputs_and_new_outputs(self):
        from bridge.handoffs import Monitor

        t, _ = self.s.create(title="核对成果", source_platform="manual")
        path = f"tasks/{t.id}/"
        h = self.request(path + "handoffs", 1)
        root = Path(h["path"])
        out = root / "outputs"
        (out / "one.txt").write_text("first")
        monitor = Monitor(self.api.actions)
        for stamp in (1, 4):
            with patch("bridge.handoffs.time.monotonic", return_value=stamp):
                monitor.scan()
        key = self.s.related(t.id, "artifacts")[0]["artifact_id"]
        rev = self.s.get(t.id).revision
        (out / "two.txt").write_text("late")
        with self.assertRaisesRegex(ValueError, "成果目录"):
            self.request(path + "review", rev, artifact_id=key, accept=True)
        (out / "two.txt").unlink()
        (root / "requirements.md").write_text("changed")
        with self.assertRaisesRegex(ValueError, "输入"):
            self.request(path + "review", rev, artifact_id=key, accept=True)
        self.assertEqual(self.s.related(t.id, "artifacts")[0]["decision"], "pending")

    def test_delivery_without_available_model_and_revoke(self):
        sid, t = self.task_with_template()
        with self.s.transaction() as db:
            ingestion.stage(
                db,
                sid,
                [
                    dict(serverId="401", isSelf=False, time="2026-01-03 14:00", content="明天请提交其他资料"),
                    dict(
                        serverId="402",
                        replyId="9007199254740993",
                        isSelf=True,
                        time="2026-01-03 16:00",
                        file=dict(name="活动成果.docx", size=10),
                    ),
                ],
            )

        def offline(_):
            raise RuntimeError("offline")

        self.assertTrue(self.run_queue(offline)["llm_errors"])
        self.assertEqual(self.s.get(t["id"]).delivery_status, "delivered")
        self.run_queue()
        self.assertEqual(len(self.s.related(t["id"], "deliveries")), 1)
        self.assertFalse(self.s.claim_reminders("2099-01-02"))
        t = self.s.change(t["id"], "complete")
        record = self.s.related(t.id, "deliveries")[0]
        t = self.request(f"tasks/{t.id}/deliveries", t.revision, action="undo", id=record["id"])["task"]
        self.assertEqual(t["delivery_status"], "pending")
        self.reply(sid, 52, True, "已提交", reply="401")
        self.assertEqual(len(self.s.related(t["id"], "deliveries")), 1)
        self.assertEqual([r.id for r in self.s.claim_reminders("2099-01-03")], [t["id"]])
        self.assertFalse(self.s.claim_reminders("2099-01-04"))
        self.assertEqual(self.s.get(t["id"]).delivery_status, "pending")

    def test_missing_or_ambiguous_files_not_attached(self):
        sid = self.seed()
        folder = self.root / "msg" / "file" / "2026-01"
        folder.mkdir(parents=True)
        for name in ("a.docx", "a (1).docx", "wrong.docx"):
            (folder / name).write_bytes(b"fixture")
        files = [
            dict(name=n, size=7, md5=hashlib.md5(b"fixture" if n != "wrong.docx" else b"other").hexdigest())
            for n in ("a.docx", "missing.docx", "wrong.docx", "../secret")
        ]
        with self.s.transaction() as db:
            ingestion.stage(
                db,
                sid,
                [
                    dict(
                        seq=7,
                        serverId="19",
                        sender="老师",
                        isSelf=False,
                        attachments=files,
                        time="2026-01-03 12:00",
                        content="请提交总结",
                    )
                ],
                storage=self.root / "db_storage",
            )
        task = self.run_queue(lambda prompt: [dict(title="提交总结")])["added_tasks"][0]
        self.assertFalse(self.s.related(task["id"], "attachments"))
        evidence = self.s.related(task["id"], "evidence")[0]
        self.assertEqual(len(json.loads(evidence["payload"])["files"]), 3)
        self.assertFalse((self.root / "materials").exists())

    def test_standalone_qq_empty_deny_distinct_accounts_and_local_only(self):
        from qq_todo.auto_todo_worker import QQAutoTodoWorker
        from qq_todo.qq_source import QQMessage
        from qq_todo.storage import TodoStore
        from unittest.mock import Mock
        import time

        class Reader:
            mode = "local_db"
            account_key = "first"

            def __init__(self):
                self.calls = []

            def fetch_recent_messages(self, since_ts, limit):
                self.calls.append(since_ts)
                msgs = [
                    QQMessage(
                        "11",
                        "qq_local_db",
                        "group",
                        key,
                        "同名群",
                        "1",
                        "老师",
                        int(time.time()) - 10,
                        "请提交" + name,
                    )
                    for key, name in (("A", "报告"), ("B", "私密信息"))
                ]
                return msgs, {}

        mgr = Reader()
        local = TodoStore(self.root / "standalone.db")
        llm = Mock(settings=dict(provider="deepseek", base_url="https://example.invalid"))
        llm.chat_json.return_value = {"tasks": [{"title": "整理活动材料"}]}
        worker = QQAutoTodoWorker({}, local, source_manager=mgr, llm_client=llm)
        with patch("bridge.storage.InboxStore", return_value=self.store):
            self.assertEqual(worker.run_once()["fetched_count"], 0)
            self.assertFalse(mgr.calls)
            for name in ("first", "second"):
                mgr.account_key = name
                with patch("bridge.providers.time.time", return_value=1):
                    self.request(
                        "providers/qq",
                        0,
                        "PATCH",
                        account_key=digest(name),
                        conversations=[dict(talker="A", chat_type="group", name="同名群")],
                    )
                self.assertEqual(worker.run_once()["added_count"], 1)
                prompt = llm.chat_json.call_args.args[1]
                self.assertNotIn("私密信息", prompt)
                self.assertNotIn("整理活动材料", prompt)
            self.assertEqual(len(local.list_tasks()), 2)
            self.request(
                "providers/qq",
                1,
                "PATCH",
                account_key=digest("second"),
                conversations=[dict(talker="A", revision=2, policy={"model": "local"})],
            )
            self.assertFalse(worker.run_once()["ok"])
            self.assertEqual(llm.chat_json.call_count, 2)

    def test_qq_directory_reads_metadata_only(self):
        from qq_todo.qq_source import QQSourceManager
        from contextlib import closing

        path = self.root / "directory.db"
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE group_info(group_id INTEGER,group_name TEXT);
                CREATE TABLE group_msg_table([40030] INTEGER,[40050] INTEGER);
                CREATE TABLE c2c_msg_table([40030] INTEGER,[40050] INTEGER);
                INSERT INTO group_info VALUES(23,'导师群');
                INSERT INTO group_msg_table VALUES(23,300),(23,100);
                INSERT INTO c2c_msg_table VALUES(51,200);
            """)
        cfg = {
            "qq_source_mode": "local_db",
            "local_db": {"db_path": str(path), "include_private_chats": True},
        }
        raw = path.read_bytes()
        with patch("qq_todo.qq_local_db.QQLocalDBReader.fetch_recent_messages", side_effect=AssertionError):
            sessions = QQSourceManager(cfg).list_sessions()
        self.assertEqual([s["chat_type"] for s in sessions], ["group", "private"])
        self.assertEqual(sessions[0]["chat_name"], "导师群")
        self.assertEqual(path.read_bytes(), raw)

    def test_both_official_scan_expiry_cancel_and_retry(self):
        from bridge.campus import platforms
        from unittest.mock import MagicMock
        import threading

        for site, landing in (
            ("tju", "https://classes.tju.edu.cn/eams/home"),
            ("zhs", "https://onlineweb.zhihuishu.com/"),
        ):
            with self.subTest(site=site):
                page, qr = MagicMock(), MagicMock()
                page.url = platforms.LOGIN[site]
                page.locator.return_value.all.return_value = [qr]
                qr.evaluate.return_value = True
                qr.screenshot.return_value = b"fakepng"
                cancel = threading.Event()
                notify = MagicMock(side_effect=lambda *_: cancel.set())
                with self.assertRaisesRegex(platforms.CampusError, "已取消"):
                    platforms.authorize(page, site, notify, cancel)
                self.assertEqual(notify.call_args.args[0], "scan")
                cancel.clear()
                with (
                    patch("bridge.campus.platforms.time.monotonic", side_effect=[0, 181]),
                    self.assertRaises(platforms.LoginRequired),
                ):
                    platforms.authorize(page, site, MagicMock(), cancel)
                page.wait_for_timeout.side_effect = lambda n: setattr(page, "url", landing)
                platforms.authorize(page, site, MagicMock(), cancel)
                self.assertEqual(page.goto.call_count, 3)
                page.url = "https://example.invalid/"
                with self.assertRaisesRegex(platforms.CampusError, "入口发生变化"):
                    platforms.authorize(page, site, MagicMock(), cancel)

    def test_mobile_cannot_use_desktop_endpoints_or_read_source_content(self):
        _, task = self.task_with_template()
        api = TaskAPI(self.store)
        route = "/api/v1/tasks/" + str(task["id"])
        for url in [
            "/api/v1/providers",
            "/api/v1/roles",
            "/api/v1/sources",
            "/api/v1/campus/status",
            route + "/evidence",
            route + "/handoffs",
            route + "/deliveries",
            route + "/context",
            route + "/attachments",
        ]:
            with self.subTest(url=url), self.assertRaises((KeyError, PermissionError)):
                api.request("GET", url)
        for suffix in ["roles", "handoffs", "deliveries", "evidence", "attachments", "workspace"]:
            with self.subTest(write=suffix), self.assertRaises((KeyError, PermissionError)):
                api.request("POST", route + "/" + suffix, {"expected_revision": 1}, uid())
        response = api.request("GET", route)
        for sensitive in (
            "9007199254740993",
            "王老师",
            "模板.docx",
            "明天18点前提交活动总结",
            str(self.root),
        ):
            self.assertNotIn(sensitive, str(response))

    def test_later_file_needs_an_exact_reference_and_same_sender(self):
        sid = self.seed()
        with self.s.transaction() as db:
            ingestion.stage(
                db,
                sid,
                [
                    dict(
                        seq=1,
                        serverId="71",
                        time="2026-01-04 11:00",
                        senderId="teacher",
                        sender="王老师",
                        isSelf=False,
                        content="请在明天提交一份活动总结",
                    )
                ],
            )
        t = self.run_queue(lambda *_: [{"title": "活动总结", "quote": "活动总结"}])["added_tasks"][0]
        folder = self.root / "msg" / "file" / "2026-01"
        folder.mkdir(parents=True)
        for i, (author, reply) in enumerate([("other", "71"), ("teacher", ""), ("teacher", "71")], 2):
            name = f"文档{i}.docx"
            (folder / name).write_bytes(b"template")
            with self.s.transaction() as db:
                ingestion.stage(
                    db,
                    sid,
                    [
                        dict(
                            seq=i,
                            serverId=str(71 + i),
                            replyId=reply,
                            time="2026-01-05 11:00",
                            senderId=author,
                            sender="王老师",
                            isSelf=False,
                            file=dict(name=name, size=8, md5=hashlib.md5(b"template").hexdigest()),
                        )
                    ],
                    storage=self.root / "db_storage",
                )
            self.run_queue()
        self.assertEqual([f["name"] for f in self.s.related(t["id"], "attachments")], ["文档4.docx"])
        self.assertEqual(self.s.get(t["id"]).revision, 2)

    def test_late_change_after_delivery_and_backing_up_removed_artifact(self):
        from bridge.handoffs import Monitor
        from bridge import recovery

        t, _ = self.s.create(title="需提交", source_platform="manual", requires_delivery=True)
        base = f"tasks/{t.id}/"
        h = self.request(base + "handoffs", 1)
        output = Path(h["path"]) / "outputs" / "file.txt"
        monitor = Monitor(self.api.actions)

        def scan(now):
            with patch("bridge.handoffs.time.monotonic", return_value=now):
                monitor.scan()
            with patch("bridge.handoffs.time.monotonic", return_value=now + 3):
                monitor.scan()

        output.write_bytes(b"ready")
        scan(0)
        aid = self.s.related(t.id, "artifacts")[0]["artifact_id"]
        approved = self.request(base + "review", 2, artifact_id=aid, accept=True)["task"]
        self.request(base + "deliveries", approved["revision"], action="confirm")
        output.write_bytes(b"outcome changed")
        scan(5)
        task = self.s.get(t.id)
        self.assertEqual((task.status, task.delivery_status), ("review", "confirmed"))
        output.unlink()
        scan(10)
        self.assertEqual(self.s.related(t.id, "artifacts")[0]["verification"], "missing")
        self.assertEqual(self.s.get(t.id).status, "doing")
        folder = self.root / "safe-copy"
        recovery.backup(self.store.db_path, folder)
        self.assertTrue(recovery.restore(folder, self.root / "safe-restore")["verified"])

    def test_withdrawing_consent_requires_a_new_history_request(self):
        sid = self.seed()
        self.client.messages = [
            dict(seq=1, time="2025-01-01 12:00:00", sender="我", isSelf=True, content="今日任务：整理资料")
        ]
        self.assertEqual(self.fetch()["saved"], 1)
        self.choose(1, revision=2, selected=False)
        self.choose(2, revision=3)
        self.assertEqual(self.fetch()["saved"], 0)
        self.assertFalse(ingestion.queued(self.store, account=self.account))
        self.assertEqual(self.request("sources/" + sid + "/messages")["messages"], [])
        self.choose(3, revision=4, history=["2025-01-01", "2025-01-01"])
        self.assertEqual(self.fetch()["saved"], 1)
        self.assertEqual(self.run_queue()["added_count"], 1)
        self.assertEqual(self.fetch()["saved"], 0)

    def test_withdraw_during_extraction_discards_stale_response(self):
        sid = self.seed()
        with self.s.transaction() as db:
            ingestion.stage(
                db,
                sid,
                [
                    dict(
                        serverId="9999",
                        sender="老师",
                        time="2026-01-03 12:00",
                        content="请于明天18点前提交活动总结",
                    )
                ],
            )

        def revoke(prompt):
            self.choose(1, revision=2, selected=False)
            return [dict(title="活动总结", quote="提交活动总结")]

        self.assertTrue(self.run_queue(revoke)["llm_errors"])
        with self.store._connect() as db:
            self.assertEqual(
                tuple(db.execute("SELECT state,output FROM extraction_runs").fetchone()), ("held", None)
            )
            self.assertEqual(
                tuple(db.execute("SELECT state,batch_id FROM source_events").fetchone()), ("held", None)
            )
        self.assertFalse(self.store.list_tasks())

    def test_quote_preview_is_not_a_new_request(self):
        sid = self.seed()
        with self.s.transaction() as db:
            ingestion.stage(
                db,
                sid,
                [
                    dict(
                        serverId="99",
                        replyId="88",
                        sender="我",
                        type=49,
                        isSelf=True,
                        time="2026-01-03 12:00",
                        content="收到\n▎回复 老师: 请于明天18点前提交活动总结",
                    )
                ],
            )
        msg = ingestion.queued(self.store, account=self.account)[0]["messages"][0]
        self.assertEqual((msg["text"], msg["reply_id"]), ("收到", "88"))
        self.assertEqual(self.run_queue()["added_count"], 0)

    def test_empty_source_does_not_request_refresh_or_chat_pages(self):
        from bridge.hourly_todo_runner import pull_new_messages_for_review
        from bridge.wechat_db_client import pull_incremental_wechat_bundles
        from unittest.mock import Mock

        client = Mock()
        client.is_alive.return_value = True
        client.get_status.return_value = {"hasData": True, "dbCount": 2, "selfWxid": "first"}
        with patch("bridge.hourly_todo_runner.WeChatDBClient", return_value=client):
            self.assertTrue(
                pull_new_messages_for_review(
                    store=self.store,
                    config=object(),
                    pending_path=self.root / "pending",
                    watermarks_path=self.root / "latest",
                    do_refresh=True,
                )["ok"]
            )
            self.assertFalse(pull_incremental_wechat_bundles(client, self.store, do_refresh=True)[0])
        client.refresh.assert_not_called()
        client.get_messages.assert_not_called()
        client.list_sessions.assert_not_called()
