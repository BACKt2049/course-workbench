import json
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from bridge import ingestion, extraction
from bridge.storage import InboxStore
from bridge.auto_todo_worker import run_single_cycle, compact_conversation_for_llm
from bridge.task_service import Conflict
from bridge.lead_time import evaluate_task_lead_time


class Workbench(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = InboxStore(self.root / "inbox.db")
        self.s = self.store.service

    def seed(self, text, own=True, seq=1, talker="demo", policy=None):
        with self.s.transaction() as db:
            from bridge import providers
            if not providers.rule(db,"wechat","user")["revision"]:
                providers.configure(db,"wechat",dict(account_key="user",mode="all"),0)
            sid = ingestion.register(db, "wechat", "user", talker, "高数")
            if policy:
                ingestion.configure(db, sid, policy, 1)
            ingestion.stage(db, sid, [dict(text=text, time="2026-12-11 12:30", is_self=own, seq=seq)])
            return sid

    def process(self, fn=None):
        return extraction.run_queue(
            self.store,
            {},
            {"model": "fixture", "backend": "ollama", "base_url": "http://localhost"},
            fn or (lambda p: []),
            None,
        )

    def test_self_checklists(self):
        for n in (5, 10):
            text = "12.11任务\n" + "\n".join(f"{i}. 整理盒子{i}" for i in range(1, n + 1))
            self.seed(text, seq=n)
            keep, prompt = compact_conversation_for_llm({"messages": [dict(text=text, isSelf=True)]})
            self.assertTrue(keep)
            self.assertIn(text, prompt)
            res = self.process()
            self.assertEqual(res["added_count"], n)
            for t in res["added_tasks"]:
                self.assertEqual(t["scheduled_date"], "2026-12-11")
                self.assertFalse(evaluate_task_lead_time(t)["has_deadline"])
                self.assertEqual(self.s.related(t["id"], "evidence")[0]["body"], text)
            self.s.change(res["added_tasks"][0]["id"], "ignore")
            self.seed(text, seq=n)
            self.assertEqual(self.process()["added_count"], 0)
        for i, prefix in enumerate(["转发", "今日已完成", "愿望", ""]):
            self.seed(prefix + "今日任务\n1. 提交报告\n2. 开会", own=bool(prefix), seq=i + 11)
        self.assertEqual(self.process(lambda p: self.fail("filtered"))["processed_batches"], 1)

    def test_temporal(self):
        self.seed("12.11任务\n1. 实验总结\n2. 明天下午3点开会\n3. 12月13日中午12点前提交\n4. 明天八点半见面")
        res = self.process()["added_tasks"]
        self.assertEqual(len(res), 4)
        self.assertEqual(res[1]["starts_at"], "2026-12-12 15:00")
        self.assertEqual(res[2]["deadline"], "2026-12-13 12:00")
        self.assertEqual(res[3]["decision"], "candidate")
        self.assertFalse(evaluate_task_lead_time(dict(title="12月11日计划：整理书架"))["has_deadline"])
        t = self.s.change(res[2]["id"], "snooze")
        self.assertEqual(t.deadline, res[2]["deadline"])
        self.assertEqual(len(self.s.claim_reminders("2030-01-01")), 2)
        self.assertEqual(self.s.claim_reminders("2030-01-01"), [])

    def test_pages_partial_same_second_and_offline_retry(self):
        ts = datetime.now().replace(microsecond=0)
        from bridge import providers
        with self.s.transaction() as db, patch("bridge.providers.time.time", return_value=1):
            providers.configure(db,"wechat",dict(account_key=providers.digest("pages"),mode="all"),0)
        messages = {
            "A": [
                dict(seq=i + 1, isSelf=True, time=ts.isoformat(), content=f"今日任务：整理盒子{i}")
                for i in range(245)
            ],
            "B": [dict(seq=1, time=ts.isoformat(), content="请提交报告")],
        }

        class Source:
            def __init__(self, **kw):
                pass

            def get_status(self):
                return {"selfWxid":"pages"}

            def list_sessions(self, limit):
                return [dict(username=k, lastTime=(ts + timedelta(days=1)).isoformat()) for k in messages]

            def get_messages(self, talker, limit, offset, start_time, **kw):
                assert start_time <= ts.timestamp()
                return messages[talker][offset : offset + limit]

            def is_alive(self, **kw):
                return True

        def cycle(fn, online=True):
            with (
                patch("bridge.auto_todo_worker._is_wechat_cli_fresh", return_value=(online, True)),
                patch("bridge.auto_todo_worker.ensure_wechat_cli_running", return_value=(online, True)),
                patch("bridge.hourly_todo_runner.WeChatDBClient", Source),
                patch("bridge.hourly_todo_runner.BridgeConfig") as cfg,
            ):
                cfg.return_value.data = {}
                return run_single_cycle(
                    {"backend": "ollama"},
                    store=self.store,
                    extractor_fn=fn,
                    ignore_quiet_hours=True,
                    watermarks_path=self.root / "wm",
                    pending_path=self.root / "pending",
                )

        def fail(*a):
            raise RuntimeError("fixture")

        out = cycle(fail)
        self.assertTrue(out["partial"])
        self.assertEqual((out["saved"], out["added_count"], out["pending"]), (246, 245, 1))
        messages["B"].clear()
        out = cycle(lambda *a: [{"title": "提交报告"}], False)
        self.assertEqual((out["added_count"], out["pending"]), (1, 0))
        messages["A"].append(dict(seq=246, isSelf=True, time=ts.isoformat(), content="今日任务：整理盒子0"))
        out = cycle(fail)
        self.assertEqual((out["saved"], out["added_count"]), (1, 1))
        self.assertEqual(cycle(fail)["added_count"], 0)

    def test_failed_commit_reuses_output(self):
        self.seed("请提交作业", False)
        with patch.object(self.s, "create", side_effect=RuntimeError):
            self.assertEqual(self.process(lambda p: [{"title": "提交作业"}])["pending"], 1)
        self.assertEqual(self.process(lambda p: self.fail("rerun"))["added_count"], 1)

    def test_evidence_and_route(self):
        self.seed("请提交小组报告", False, policy={"model": "local", "priority": "focus"})
        self.assertEqual(self.process(lambda p: [{"title": "报告", "message_id": "fake"}])["pending"], 1)
        with self.assertRaises(PermissionError):
            extraction.model_allowed(
                {"model": "local"}, {"backend": "local_openai", "base_url": "https://example.com"}
            )
        self.assertEqual(
            self.process(lambda p: [{"title": "报告", "quote": "提交小组报告"}])["added_count"], 1
        )

    def test_revision_rollback_identity_and_replay(self):
        a, _ = self.s.create(title="提交实验报告", source_title="A")
        b, _ = self.s.create(title="提交实验报告", source_title="B")
        self.assertNotEqual(a.task_uuid, b.task_uuid)
        def execute(db):
            return self.s.change(a.id, "complete", expected=1, db=db).revision
        self.assertEqual(self.s.command("key", "x", execute), 2)
        self.assertEqual(self.s.command("key", "x", execute), 2)
        with self.assertRaises(Conflict):
            self.s.command("key", "y", execute)
        with self.assertRaises(Conflict):
            self.s.change(a.id, "edit", {"title": "old"}, expected=1)
        with self.assertRaises(Conflict):
            self.s.change(a.id, "merge", {"other": b.id, "other_revision": 0})
        self.assertEqual(self.s.get(b.id).revision, 1)
        with self.assertRaises(sqlite3.IntegrityError):
            with self.store._connect() as db:
                db.execute("UPDATE tasks SET status='todo'")

    def test_course_identity_updates_preserve_local_fields(self):
        from bridge.course import sync_export

        ref = dict(provider="campus", accountKey="alice", courseId="course1", kind="homework", homeworkId=12)
        row = dict(
            sourceRef=ref,
            title="实验总结",
            requirements="交报告",
            due="2026-12-19",
            submissionStatus=10,
            attachments=[dict(name="数据表", url="https://example.invalid/file")],
        )
        snapshot = dict(version=1, accountKey="alice", tasks=[row])
        self.assertEqual(sync_export(snapshot, self.s)["added"], 1)
        task = self.store.list_tasks()[0]
        self.assertEqual(task.submission_status, "unknown")
        self.s.change(task.id, "edit", dict(notes="我的笔记", scheduled_date="2026-12-10", priority="high"))
        self.s.change(task.id, "complete")
        row.update(title="新标题", due="2026-12-22", requirements="报告与附件", submissionStatus="submitted")
        self.assertEqual(sync_export(snapshot, self.s)["updated"], 1)
        current = self.s.get(task.id)
        self.assertEqual(
            (
                current.revision,
                current.status,
                current.notes,
                current.title,
                current.deadline,
                current.priority,
                current.scheduled_date,
                current.submission_status,
            ),
            (4, "done", "我的笔记", "新标题", "2026-12-22", "high", "2026-12-10", "submitted"),
        )
        self.assertEqual(sync_export(snapshot, self.s)["unchanged"], 1)
        self.assertEqual(self.s.get(task.id).revision, 4)
        snapshot["tasks"] = [
            dict(row, sourceRef=dict(ref, courseId="course2")),
            dict(row, sourceRef=dict(ref, kind="exam")),
            dict(row, sourceRef={}),
        ]
        self.assertEqual(sync_export(snapshot, self.s)["review"], 1)
        self.assertEqual(len(self.store.list_tasks()), 4)
        self.assertEqual(self.s.get(task.id), current)
        with self.assertRaises(ValueError):
            sync_export(snapshot, self.s, "bob")

    def test_export_run_real_subprocess_review_and_restore(self):
        from bridge import recovery
        from bridge.actions import ActionService
        from bridge.agents.cli_agents import CodexCLIAdapter
        from bridge.config import TargetConfig
        import sys

        self.seed("12.11任务\n1. 实验总结\n2. 开会\n3. 改良助手")
        t = self.process()["added_tasks"][0]
        task = self.s.change(t["id"], "edit", {"notes": "输出实验小结"})
        material = self.root / "input.txt"
        material.write_text("sample", encoding="utf-8")
        # A deterministic local program emulates the CLI contract, including stdin and the actual cwd.
        fixture = self.root / "runner.py"
        fixture.write_text(
            """import sys,pathlib,json
prompt=sys.stdin.buffer.read().decode()
assert 'outputs/' in prompt
p=pathlib.Path('.')
assert any(x.read_text()=='sample' for x in (p/'attachments').iterdir())
assert len(json.loads((p/'context/evidence.json').read_text(encoding='utf-8')))==1
(p/'outputs'/'draft.md').write_text('Test draft')
print('done')
""",
            encoding="utf-8",
        )
        adapter = CodexCLIAdapter(TargetConfig("fixture", "test", "codex_cli", executable=sys.executable))
        runner = ActionService(self.s, lambda: adapter)
        task = runner.builder.attach(task.id, material, task.revision)
        base, _ = runner.builder.export(task.id, task.revision)
        (base / "work/notes").write_text("preserve")
        (base / "outputs/user").write_text("keep")
        with patch(
            "bridge.agents.cli_agents._build_windows_command", return_value=[sys.executable, str(fixture)]
        ):
            result = runner.start(task.id, task.revision, "draft", "first", wait=True)
            self.assertEqual(result, runner.start(task.id, task.revision, "draft", "first", wait=True))
        self.assertEqual(runner.get(result["run_id"])["status"], "success")
        self.assertEqual(len(self.s.related(task.id, "runs")), 1)
        current = self.s.get(task.id)
        self.assertEqual(current.status, "review")
        self.assertEqual(current.submission_status, "unknown")
        artifact = self.s.related(task.id, "artifacts")[0]
        self.assertEqual((base / artifact["path"]).read_text(), "Test draft")
        current = runner.review(task.id, current.revision, artifact["artifact_id"], True)
        self.assertEqual(current.status, "done")
        current = self.s.change(task.id, "edit", {"title": "实验总结改名"})
        self.assertEqual(runner.builder.export(task.id, current.revision)[0], base)
        self.assertEqual((base / "work/notes").read_text(), "preserve")
        self.assertEqual((base / "outputs/user").read_text(), "keep")
        self.seed("12.11任务\n1. 实验总结\n2. 开会\n3. 改良助手")
        self.assertEqual(self.process()["added_count"], 0)
        archive = self.root / "snapshot"
        recovery.backup(self.store.db_path, archive)
        target = self.root / "restored"
        self.assertTrue(recovery.restore(archive, target)["verified"])
        restored = InboxStore(target / "inbox.db")
        self.assertEqual(restored.service.get(task.task_uuid), current)
        self.assertEqual(restored.service.related(task.id, "artifacts")[0]["decision"], "accepted")
        self.assertEqual(restored.service.related(task.id, "evidence")[0]["fragment"], "实验总结")
        (archive / "inbox.db").write_bytes(b"corrupt")
        with self.assertRaises(ValueError):
            recovery.restore(archive, self.root / "damaged")

    def test_process_success_is_not_acceptance_stale_and_tamper(self):
        from bridge.actions import ActionService
        from bridge.agents import DeliveryResult
        from bridge.task_workspace import inside

        service = self.s
        t, _ = service.create(title="检查报告")

        class Adapter:
            def deliver(self, bundle, *args, **kwargs):
                root = Path(bundle.bundle_dir)
                if self.mode != "empty":
                    (root / "outputs/test.md").write_text("result")
                if self.mode == "stale":
                    service.change(t.id, "edit", {"title": "已变更"})
                if self.mode == "tamper":
                    (root / "requirements.md").write_text("tamper")
                return DeliveryResult(True, "cli_exec", "success")

        agent = Adapter()
        runner = ActionService(service, lambda: agent)
        with self.assertRaises(ValueError):
            inside(self.root, "../other-task")
        for mode in ["empty", "tamper", "stale", "current"]:
            agent.mode = mode
            res = runner.start(t.id, self.s.get(t.id).revision, "check", mode, wait=True)
            run = runner.get(res["run_id"])
            if mode == "tamper":
                self.assertEqual(run["status"], "failed")
            elif mode == "empty":
                self.assertEqual(run["status"], "success")
                self.assertEqual(self.s.related(t.id, "artifacts"), [])
            elif mode == "stale":
                self.assertTrue(run["stale"])
                self.assertEqual(self.s.get(t.id).status, "todo")
                self.assertEqual(self.s.related(t.id, "artifacts")[0]["verification"], "stale")
            else:
                current = self.s.get(t.id)
                self.assertEqual(current.status, "review")
                art = self.s.related(t.id, "artifacts")[0]
                (runner.builder.folder(t.task_uuid) / art["path"]).write_text("changed")
                with self.assertRaises(ValueError):
                    runner.review(t.id, current.revision, art["artifact_id"], True)
                self.assertEqual(self.s.get(t.id).status, "review")

    def test_cancel_only_one(self):
        import threading
        from bridge.actions import ActionService
        from bridge.agents import DeliveryResult

        started, finished = threading.Event(), threading.Event()

        class Slow:
            def deliver(self, bundle, action, on_chunk, cancel_event):
                on_chunk("working")
                started.set()
                if cancel_event.wait(4):
                    finished.set()
                return DeliveryResult(False, "cli_exec", "cancelled")

        runner = ActionService(self.s, Slow)
        t, _ = self.s.create(title="运行")
        rid = runner.start(t.id, 1, "explain", "run-1")["run_id"]
        self.assertTrue(started.wait(3))
        self.assertIn("working", runner.get(rid)["progress"])
        runner.cancel(rid)
        self.assertTrue(finished.wait(3))
        import time
        from bridge.actions import _cancel

        for i in range(50):
            if rid not in _cancel:
                break
            time.sleep(0.02)
        self.assertEqual(runner.get(rid)["status"], "cancelled")
        self.assertEqual(self.s.get(t.id).status, "todo")

    def test_api_privacy_and_mcp_scope(self):
        from bridge.task_api import TaskAPI
        from bridge.workbench_cli import rpc

        local, remote = TaskAPI(self.store, True), TaskAPI(self.store)
        sid = self.seed("今日任务：整理资料", policy={"priority": "focus", "mode": "list", "model": "local"})
        event = local.request("GET", f"/api/v1/sources/{sid}/messages")["messages"][0]
        preview = local.request(
            "POST",
            f"/api/v1/sources/{sid}/preview",
            dict(event_id=event["event_id"], expected_revision=2),
            "dry",
        )
        self.assertEqual(preview["tasks"][0]["title"], "整理资料")
        self.assertFalse(self.store.list_tasks())
        self.process()
        t = self.store.list_tasks()[0]
        base = "/api/v1/tasks/" + t.task_uuid
        with self.assertRaises(KeyError):
            remote.request("GET", base + "/evidence")
        with self.assertRaises(KeyError):
            remote.request("POST", base + "/runs", dict(action="draft", expected_revision=1), "dispatch")
        out = remote.request("PATCH", base, dict(detail=r"C:\Samples\private", expected_revision=1), "1")
        self.assertNotIn("private", str(out))
        self.assertNotIn("source_bundle_id", out["task"])
        self.assertNotIn("time_raw", out["task"])
        self.assertEqual(
            local.request("GET", base + "/evidence")["evidence"][0]["body"], "今日任务：整理资料"
        )
        self.assertEqual(remote.request("GET", "/api/v1/changes?cursor=1")["cursor"], 2)
        with self.assertRaises(Conflict):
            remote.request("PATCH", base, dict(detail="old", expected_revision=1), "2")
        with self.assertRaises(KeyError):
            rpc(remote, dict(method="tools/call", params=dict(name="run")))
        result = rpc(
            remote,
            dict(
                method="tools/call",
                params=dict(
                    name="snooze", arguments=dict(task_id=t.task_uuid, expected_revision=2, op_id="mcp1")
                ),
            ),
        )
        self.assertEqual(json.loads(result["content"][0]["text"])["task"]["revision"], 3)
        self.assertEqual(len(self.s.related(t.id, "reminders")), 1)

    def test_migration_failure_rolls_back(self):
        import bridge.migration as migration

        old = self.root / "legacy.db"
        with sqlite3.connect(old) as db:
            db.execute("""CREATE TABLE tasks(id INTEGER PRIMARY KEY, title TEXT, detail TEXT, owner TEXT, deadline TEXT,
                          priority TEXT,status TEXT,source_bundle_id TEXT,source_title TEXT,fingerprint TEXT,created_at TEXT,
                          completed_at TEXT)""")
            db.execute(
                "INSERT INTO tasks VALUES(6,'报告','','','下周','normal','done','','群名','','2026-12-11','2026-12-11')"
            )
        db.close()
        with patch.object(migration, "verify", side_effect=[None, ValueError("fail")]):
            with self.assertRaises(ValueError):
                InboxStore(old)
        with sqlite3.connect(old) as db:
            self.assertEqual(db.execute("pragma user_version").fetchone()[0], 0)
            self.assertEqual(len(db.execute("pragma table_info(tasks)").fetchall()), 12)
        db.close()
        a = InboxStore(old).service.get(6)
        self.assertEqual(a.status, "done")
        self.assertEqual(a.due_precision, "review")
        self.assertEqual(InboxStore(old).service.get(6), a)
        self.assertGreater(len(list((self.root / "backups").glob("*.db"))), 0)

    def test_source_focus_pause_preview_time_and_retry_budget(self):
        from bridge.config import BridgeConfig
        from bridge.task_service import digest

        account = digest("test")
        with self.s.transaction() as db:
            for k, policy in (
                (
                    "out",
                    {
                        "priority": "focus",
                        "mode": "list",
                        "model": "local",
                        "batch_size": 1,
                        "timezone": "Asia/Shanghai",
                    },
                ),
                ("muted", {"collection": "paused"}),
            ):
                sid = ingestion.register(db, "wechat", account, k, k)
                ingestion.configure(db, sid, policy, 1)
        calls = []

        class Upstream:
            def get_status(self):
                return {"selfWxid": "test"}

            def list_sessions(self, limit):
                return [{"username": "muted"}]

            def get_messages(self, talker, **kw):
                calls.append(talker)
                return [
                    dict(content="今日任务：整理资料", isSelf=True, seq=i, time="2026-12-11T17:45:00Z")
                    for i in (1, 2)
                ]

        from bridge import providers
        with self.s.transaction() as db, patch("bridge.providers.time.time", return_value=1):
            providers.configure(db, "wechat", dict(account_key=account,conversations=[
                dict(talker=k,revision=2) for k in ("out","muted")]),0)
        report, _ = ingestion.fetch(
            self.store, Upstream(), BridgeConfig(self.root / "bridge.json"), {}, 24, 1, 0
        )
        self.assertEqual((report["saved"], report["excluded"], calls), (2, 1, ["out"]))
        res = extraction.run_queue(
            self.store,
            report,
            dict(backend="deepseek", model="cloud", base_url="https://example.invalid"),
            lambda prompt: self.fail("sent"),
            None,
            budget=1,
        )
        self.assertEqual((res["added_count"], res["pending"]), (1, 1))
        self.assertEqual(res["added_tasks"][0]["scheduled_date"], "2026-12-12")
        self.assertEqual(self.process()["added_count"], 1)

    def test_link_split_undo_and_status(self):
        self.seed("今日任务：整理实验数据")
        t = self.process()["added_tasks"][0]
        b, _ = self.s.create(title="实验报告", source=("system", "account", "course", "homework", "1"))
        linked = self.s.change(t["id"], "link", {"other": b.id, "other_revision": 1})
        self.assertEqual(len(self.s.related(linked.id, "sources")), 2)
        self.assertEqual(self.s.related(b.id, "evidence")[0]["fragment"], "整理实验数据")
        split = self.s.change(t["id"], "split", {"title": "检验数据"}, expected=linked.revision)
        self.assertEqual(len(self.store.list_tasks()), 3)
        archived = self.s.change(split.id, "ignore")
        self.assertEqual(self.s.change(split.id, "undo", expected=archived.revision).decision, "accepted")
        self.s.change(split.id, "cancel")
        self.assertEqual(len(self.store.list_tasks(status="done")), 0)
        self.s.change(split.id, "restore")
        with self.s.transaction() as db:
            self.assertIsNone(extraction.resolve_status(self.s, db, dict(id=split.id, reason="完成了")))
        self.assertEqual(self.s.get(split.id).status, "todo")

    def test_mobile_http_permissions_device_and_idempotency(self):
        from bridge.mobile_todo_server import create_mobile_server
        from bridge import devices
        from urllib.request import build_opener, ProxyHandler, Request
        from urllib.error import HTTPError
        import threading

        with self.s.transaction() as db:
            code = devices.issue(db, "pair")
        server = create_mobile_server(port=0, token="test-root", store=self.store)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        opener = build_opener(ProxyHandler({}))

        def req(method, path, data=None, key="test", cookie=""):
            request = Request(
                f"http://127.0.0.1:{server.server_port}/api/" + path,
                data=json.dumps(data).encode() if data is not None else None,
                method=method,
                headers={"Content-Type": "application/json", "Idempotency-Key": key, "Cookie": cookie},
            )
            try:
                with opener.open(request, timeout=3) as r:
                    return r.status, json.load(r), r.headers.get("Set-Cookie", "").split(";")[0]
            except HTTPError as e:
                with e:
                    return e.code, json.load(e), ""

        status, _, cookie = req("POST", "auth", {"token": code})
        self.assertEqual(status, 200)
        self.assertEqual(req("POST", "auth", {"token": code})[0], 401)
        body = dict(expected_revision=0, title="Test")
        _, data, _ = req("POST", "v1/tasks", body, cookie=cookie)
        self.assertEqual(req("POST", "v1/tasks", body, cookie=cookie)[1], data)
        self.assertEqual(req("POST", "v1/tasks", dict(body, title="B"), cookie=cookie)[0], 409)
        base = "v1/tasks/" + data["task"]["task_uuid"]
        self.assertEqual(req("GET", base + "/evidence", cookie=cookie)[0], 404)
        self.assertEqual(
            req("POST", base + "/runs", dict(action="draft", expected_revision=1), "2", cookie)[0], 404
        )
        self.assertEqual(req("PATCH", base, dict(title="updated", expected_revision=1), "3", cookie)[0], 200)
        stale = req("POST", base + "/actions", dict(action="complete", expected_revision=1), "4", cookie)
        self.assertEqual(stale[0], 409)
        self.assertEqual(stale[1]["current"]["title"], "updated")
        self.assertNotIn("time_raw", stale[1]["current"])
        self.assertEqual(req("GET", "tasks", cookie=cookie)[1]["tasks"][0]["title"], "updated")
        with self.s.transaction() as db:
            db.execute("DELETE FROM devices")
        self.assertEqual(req("GET", "v1/tasks", cookie=cookie)[0], 401)

    def test_release_rollback_and_checksum_required(self):
        from bridge import updater
        import zipfile

        root = self.root / "release"
        root.mkdir()
        (root / "old.py").write_text("old=1")
        archive = self.root / "test.zip"
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("pkg/old.py", "old=2")
            z.writestr("pkg/new.py", "new=1")
            z.writestr("pkg/workspaces/test/work/private", "test")
        info = {"zip_url": "https://example.invalid/release"}
        self.assertFalse(updater.apply_update(root, info, force_zip=True)["ok"])
        info["zip_sha256"] = "1" * 64
        atomic = updater._atomic_write_bytes

        def fail(path, data):
            if path.name == "new.py":
                raise OSError("simulated")
            return atomic(path, data)

        with (
            patch.object(updater, "_download_zip_to_temp", return_value=(archive, "1" * 64)),
            patch.object(updater, "_atomic_write_bytes", side_effect=fail),
        ):
            self.assertFalse(updater.apply_update(root, info, force_zip=True)["ok"])
        self.assertEqual((root / "old.py").read_text(), "old=1")
        self.assertFalse((root / "new.py").exists())
        self.assertFalse((root / "workspaces").exists())

    def test_checklist_item_checkpoints_persist_across_restarts(self):
        text = "今日任务\n" + "\n".join(f"{i}. 归档第{i}组实验数据" for i in range(1, 11))
        sid = self.seed(text, policy={"batch_size": 3})

        def once():
            return extraction.run_queue(
                InboxStore(self.store.db_path),
                {},
                dict(backend="rules", model="fixture"),
                None,
                None,
                budget=1,
            )

        first = once()
        self.assertEqual((first["added_count"], first["remaining_items"], first["pending"]), (3, 7, 1))
        self.s.change(first["added_tasks"][1]["id"], "complete")
        with self.s.transaction() as db:
            db.execute("UPDATE extraction_runs SET settings=json_set(settings,'$.prompt_version','prior')")
        with patch.object(extraction, "extract", side_effect=AssertionError("应复用已校验的结果")):
            self.assertEqual(once()["remaining_items"], 4)
            self.assertEqual(once()["remaining_items"], 1)
            last = once()
        self.assertEqual((last["added_count"], last["pending"], last["remaining_items"]), (1, 0, 0))
        self.assertEqual(len(self.store.list_tasks(include_done=True)), 10)
        self.assertEqual(self.s.get(first["added_tasks"][1]["id"]).status, "done")
        with self.s.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM evidence").fetchone()[0], 10)
            ingestion.configure(db, sid, {"retain_days": 0}, 2)
            self.assertEqual(db.execute("SELECT count(*) FROM evidence").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(output) FROM extraction_runs").fetchone()[0], 0)

    def test_preview_temporary_pause_and_mobile_restricted_fields(self):
        from bridge.task_api import TaskAPI

        sid = self.seed("今日任务：整理清单")
        api = TaskAPI(self.store, local=True)
        url = "/api/v1/sources/" + sid
        mid = api.request("GET", url + "/messages")["messages"][0]["event_id"]
        result = api.request(
            "POST",
            url + "/preview",
            dict(event_id=mid, policy={"collection": "paused"}, expected_revision=1),
            "preview",
        )
        self.assertFalse(result["tasks"])
        self.assertFalse(self.store.list_tasks())
        self.assertEqual(api.request("GET", url)["pending"], 1)
        with self.assertRaises(PermissionError):
            TaskAPI(self.store).request(
                "POST", "/api/v1/tasks", dict(expected_revision=0, title="test", notes="no"), "mobile"
            )

    def test_malformed_pages_are_not_empty_success(self):
        from bridge.wechat_db_client import WeChatDBClient

        client = WeChatDBClient()
        with patch.object(client, "_request_json", return_value={"error": "offline"}):
            with self.assertRaises(ValueError):
                client.list_sessions()
            with self.assertRaises(ValueError):
                client.get_messages("x")

    def test_paste_policy_atomic_apply_and_replay(self):
        from bridge.hybrid_worker import ingest_wecom_text

        with self.s.transaction() as db:
            sid = ingestion.register(db, "wecom", "paste", "讨论组", "讨论组")
            ingestion.configure(db, sid, {"model": "local"}, 1)

        def paste(*, use_llm=True):
            return ingest_wecom_text(
                "明天下午 2 点之前请提交实验数据",
                store=self.store,
                chat_name="讨论组",
                worker_cfg={"backend": "deepseek", "llm_backend": "deepseek"},
                llm_fn=lambda *a, **kw: self.fail("remote send"),
                use_llm=use_llm,
            )

        blocked = paste(use_llm=True)
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["engine_used"], "llm_failed")
        self.assertEqual(blocked["extractor"], "none")
        self.assertEqual(blocked["llm_fallback_reason"], "PermissionError")
        self.assertEqual(blocked["added_count"], 0)
        with self.s.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM source_events").fetchone()[0], 0)

        with patch.object(self.s, "create", side_effect=ValueError):
            with self.assertRaises(ValueError):
                paste(use_llm=False)
        with self.s.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM source_events").fetchone()[0], 0)
        result = paste(use_llm=False)
        self.assertEqual(result["extractor"], "rules")
        self.assertGreater(result["added_count"], 0)
        self.assertEqual(paste(use_llm=False)["added_count"], 0)
        self.assertTrue(self.s.related(result["added_tasks"][0]["id"], "evidence"))

    def test_offsetless_adapter_reopens_saturated_window(self):
        from bridge.hybrid_worker import _fetch_recent_window

        sizes = []

        class Source:
            def fetch_recent_messages(self, *, since_ts, limit):
                sizes.append(limit)
                return list(range(1700))[-limit:], {}

        messages, meta, truncated = _fetch_recent_window(Source(), 1)
        self.assertEqual(len(messages), 1700)
        self.assertEqual(sizes, [600, 2400])
        self.assertFalse(truncated)

    def test_structured_markdown_only_accepts_explicit_current_run(self):
        from bridge.actions import ActionService
        from bridge.agents import DeliveryResult

        class Agent:
            mode = "normal"

            def deliver(self, bundle, *args, **kwargs):
                payload = {
                    "type": "task_markdown",
                    "run_id": bundle.bundle_id,
                    "markdown": "# 实验报告\n\n最终数据待复核。",
                }
                if self.mode == "stale":
                    payload["run_id"] = "other"
                if self.mode == "path":
                    payload["path"] = "../other"
                reply = "执行结束" if self.mode == "empty" else json.dumps(payload)
                return DeliveryResult(True, "cli_exec", "success", output_text=reply)

        t, _ = self.s.create(title="实验总结")
        agent = Agent()
        service = ActionService(self.s, lambda: agent)
        for mode in ("empty", "path", "stale", "normal"):
            agent.mode = mode
            service.start(t.id, 1, "draft", mode, wait=True)
            if mode != "normal":
                self.assertFalse(self.s.related(t.id, "artifacts"))
                self.assertEqual(self.s.get(t.id).status, "todo")
        self.assertEqual(self.s.get(t.id).status, "review")
        (item,) = self.s.related(t.id, "artifacts")
        self.assertIn(
            "待复核", (service.builder.folder(t.task_uuid) / item["path"]).read_text(encoding="utf-8")
        )

    def test_shared_today_groups_edit_relative_deadline(self):
        from bridge.task_api import TaskAPI
        from bridge.task_service import today_group

        t, _ = self.s.create(title="整理书架", scheduled_date=datetime.now().date().isoformat())
        self.assertEqual(today_group(t), "今天计划")
        t = self.s.change(t.id, "edit", {"deadline": "明天下午3点"})
        tomorrow = (datetime.now() + timedelta(days=1)).date().isoformat()
        self.assertEqual(t.deadline, tomorrow + " 15:00")
        self.assertEqual(self.s.related(t.id, "reminders")[0]["trigger_at"], tomorrow + " 15:00:00")
        self.assertEqual(today_group(t), "临近截止")
        self.assertEqual(
            TaskAPI(self.store, local=True).request("GET", "/api/v1/tasks")["tasks"][0]["today_group"],
            today_group(t),
        )
        self.assertEqual(today_group(self.s.change(t.id, "defer")), "")
        self.assertEqual(today_group(self.s.change(t.id, "complete")), "")

    def test_file_import_links_only_selected_materials_and_does_not_leak_raw_chat(self):
        from bridge.workbench_cli import ingest
        from bridge.task_api import TaskAPI
        from run import build_parser

        material = self.root / "实验记录.txt"
        material.write_text("原始材料", encoding="utf-8")
        args = build_parser().parse_args(
            ["--ingest", str(material), "--text", "仅本机查看的原始聊天内容", "--event-id", "one"]
        )
        with patch("bridge.workbench_cli.BUNDLES_DIR", self.root / "bundles"):
            task = ingest(args, self.store)["task_ids"][0]
            self.assertFalse(ingest(args, self.store)["task_ids"])
            self.assertEqual(len(list((self.root / "bundles").iterdir())), 1)
            material.write_text("different")
            with self.assertRaises(ValueError):
                ingest(args, self.store)
        self.assertEqual(self.s.related(task, "attachments")[0]["name"], material.name)
        self.assertEqual(self.s.related(task, "evidence")[0]["body"], args.text)
        self.assertNotIn(args.text, str(TaskAPI(self.store).request("GET", "/api/v1/tasks")))
        self.assertEqual(self.s.get(task).decision, "candidate")

    def test_expire_inactive_sources_on_restart_without_losing_queue(self):
        sid = self.seed("今日任务：了解新需求")
        task = self.process()["added_tasks"][0]
        self.seed("请提交实验记录", own=False, seq=2)
        with self.s.transaction() as db:
            ingestion.configure(db, sid, {"collection": "paused", "retain_days": 1}, 1)
            db.execute("UPDATE source_events SET saved_at='2020-01-01 00:00:00'")
        reopened = InboxStore(self.store.db_path)
        self.assertFalse(reopened.service.related(task["id"], "evidence"))
        with reopened._connect() as db:
            self.assertEqual(
                db.execute("SELECT body FROM source_events WHERE state='queued'").fetchone()[0],
                "请提交实验记录",
            )
