"""Reproduce silent data loss, privacy and lifecycle regressions using local fixtures."""

from dataclasses import asdict
from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import Mock, patch

from bridge import course, delivery, extraction, ingestion, lead_time, personal, providers
from bridge.actions import ActionService
from bridge.agents import DeliveryResult
from bridge.campus import model, platforms, tju_courses
from bridge.hourly_todo_runner import pull_new_messages_for_review
from bridge.storage import InboxStore
from bridge.task_api import TaskAPI
from bridge.task_service import today_group, uid
from bridge.task_workspace import TaskContextBuilder


class Fixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = InboxStore(self.root / "inbox.db")
        self.s = self.store.service
        self.api = TaskAPI(self.store, local=True)

    def stage(self, msg, talker="A"):
        with self.s.transaction() as db:
            if not providers.rule(db, "wechat", "acct")["revision"]:
                providers.configure(db, "wechat", dict(account_key="acct", mode="all"), 0)
            sid = ingestion.register(db, "wechat", "acct", talker, talker)
            return sid, ingestion.stage(db, sid, [msg], storage=self.root / "db_storage")

    def chat_task(self, seq=1, talker="A", **fields):
        msg = dict(serverId=str(seq), time="2026-01-01 12:00", text="请提交实验报告", **fields)
        sid, _ = self.stage(msg, talker)
        with self.s.transaction() as db:
            task, _ = self.s.create(db=db, title="实验报告", source_platform="wechat",
                                    source=("wechat", "acct", talker, "message", str(seq)),
                                    requires_delivery=True)
            eid = db.execute("SELECT event_id FROM source_events WHERE source_id=? AND external_id=?",
                             (sid, "server:" + str(seq))).fetchone()[0]
            extraction.bind(db, task, [(eid, msg["text"])], sid)
            db.execute("UPDATE source_events SET state='done' WHERE event_id=?", (eid,))
        return task, msg

    def assignment(self, **fields):
        ref = dict(provider="zhs", accountKey="acct", courseId="chem", homeworkId="1", kind="homework")
        row = dict(title="实验报告", sourceRef=ref, **fields)
        course.sync_export(dict(version=1, tasks=[row]), self.s)
        return self.store.list_tasks(source_platform="course")[0]

    def decide(self, task, action, **body):
        with self.s.transaction() as db:
            return delivery.decide(self.s, db, task, dict(action=action, **body))


class Workspace(Fixture):
    def setUp(self):
        super().setUp()
        self.builder = TaskContextBuilder(self.s)
        task, _ = self.s.create(title="第一版")
        source = self.root / "template.txt"
        source.write_bytes(b"original")
        self.task = self.builder.attach(task.id, source, task.revision)
        self.folder, _ = self.builder.export(task.id, self.task.revision)
        self.requirements = self.folder / "requirements.md"
        self.attachment = next((self.folder / "attachments").iterdir())

    def project(self, opening):
        with patch("os.startfile", create=True), patch("subprocess.Popen"):
            return self.api.request("POST", f"/api/v1/tasks/{self.task.id}/workspace",
                                    dict(expected_revision=self.task.revision, open=opening), uid())

    def test_open_preserves_requirements_and_task_json_and_repairs_missing_files(self):
        data = self.folder / "task.json"
        self.requirements.write_bytes(b"user notes")
        data.write_bytes(b"user metadata")
        (self.folder / "context/evidence.json").unlink()
        (self.folder / "work").rmdir()
        self.project(True)
        self.assertEqual(self.requirements.read_bytes(), b"user notes")
        self.assertEqual(data.read_bytes(), b"user metadata")
        self.assertTrue((self.folder / "context/evidence.json").exists())
        self.assertTrue((self.folder / "work").is_dir())
        self.assertFalse(list(self.folder.rglob("*.incoming-*")))

    def test_open_preserves_attachment_copy(self):
        self.attachment.write_bytes(b"filled out")
        self.project(True)
        self.assertEqual(self.attachment.read_bytes(), b"filled out")
        self.assertEqual(list(self.attachment.parent.iterdir()), [self.attachment])

    def test_refresh_conflicts_do_not_become_the_next_base(self):
        self.requirements.write_bytes(b"user")
        self.attachment.write_bytes(b"local")
        self.task = self.s.change(self.task.id, "edit", {"title": "第二版"})
        incoming = self.folder / f"requirements.incoming-r{self.task.revision}.md"
        for _ in range(2):
            result = self.project(False)
            self.assertIn(incoming.name, result["conflicts"])
            self.assertEqual(len(result["conflicts"]), 2)
            self.assertEqual(self.requirements.read_bytes(), b"user")
            self.assertIn("第二版", incoming.read_text(encoding="utf-8"))
            self.assertEqual(self.attachment.read_bytes(), b"local")
            self.assertEqual({p.read_bytes() for p in self.attachment.parent.iterdir()}, {b"local", b"original"})
        incoming.write_bytes(b"annotated incoming")
        self.project(False)
        self.assertEqual(incoming.read_bytes(), b"annotated incoming")
        self.assertTrue(any("第二版" in p.read_text(encoding="utf-8")
                            for p in self.folder.glob("requirements.incoming-*.md")))

    def test_open_keeps_clean_base_until_explicit_refresh(self):
        before = self.requirements.read_bytes()
        self.task = self.s.change(self.task.id, "edit", {"notes": "已更新"})
        self.project(True)
        self.assertEqual(self.requirements.read_bytes(), before)
        self.project(False)
        self.assertIn("已更新", self.requirements.read_text(encoding="utf-8"))
        self.assertFalse(list(self.folder.glob("*.incoming-*")))

    def test_missing_or_corrupt_manifest_does_not_authorize_overwrite(self):
        manifest = self.folder / "manifest.json"
        for bad in (None, b"{", b"[]"):
            with self.subTest(bad=bad):
                self.requirements.write_bytes(b"untracked")
                if bad is None:
                    manifest.unlink()
                else:
                    manifest.write_bytes(bad)
                self.project(False)
                self.assertEqual(self.requirements.read_bytes(), b"untracked")

    def test_random_edits_never_lose_user_bytes(self):
        rng = random.Random(171)
        files = [self.requirements, self.folder / "task.json", self.attachment,
                 self.folder / "work/draft", self.folder / "outputs/final"]
        expected = {}
        for step in range(40):
            path = rng.choice(files)
            expected[path] = rng.randbytes(40)
            path.write_bytes(expected[path])
            if rng.randrange(2):
                self.task = self.s.change(self.task.id, "edit", {"notes": str(step)})
            self.project(rng.choice([True, False]))
            self.assertEqual({p: p.read_bytes() for p in expected}, expected, step)


class Lifecycle(Fixture):
    def reply(self, reply_to="1", seq=2):
        sid, _ = self.stage(dict(serverId=str(seq), time="2026-01-01 12:10", isSelf=True,
                                 replyId=reply_to, text="已提交"))
        with self.s.transaction() as db:
            eid = db.execute("SELECT event_id FROM message_info WHERE server_id=?", (str(seq),)).fetchone()[0]
            delivery.observe(self.s, db, sid, [eid])

    def test_exact_reply_after_course_chat_merge(self):
        chat, _ = self.chat_task()
        primary = self.assignment()
        self.s.change(primary.id, "merge", dict(other=chat.id, other_revision=chat.revision))
        self.reply()
        self.assertEqual(self.s.get(primary.id).delivery_status, "delivered")
        self.assertFalse(self.s.related(chat.id, "deliveries"))

    def test_split_requires_confirmation_until_child_cancelled(self):
        task, _ = self.chat_task()
        self.s.change(task.id, "split", {"title": "附录"})
        child = next(t for t in self.store.list_tasks() if t.id != task.id)
        self.reply()
        self.assertEqual(self.s.related(task.id, "deliveries")[0]["state"], "candidate")
        self.s.change(child.id, "cancel")
        self.reply(seq=3)
        self.assertEqual(self.s.get(task.id).delivery_status, "delivered")

    def toggle(self, task):
        with self.s.transaction() as db:
            return personal.change(self.s, db, task, "delivery", dict(required=task.delivery_status == "none"))

    def test_cancel_pending_and_undo(self):
        t, _ = self.s.create(title="作业", requires_delivery=True, deadline="2027-05-01 10:00")
        self.s.change(t.id, "complete")
        cancelled = self.s.change(t.id, "cancel")
        self.assertEqual((cancelled.status, cancelled.delivery_status), ("cancelled", "required"))
        self.assertFalse(self.s.related(t.id, "reminders"))
        restored = self.s.change(t.id, "undo")
        self.assertEqual((restored.status, restored.delivery_status), ("done", "pending"))
        self.assertEqual(len(self.s.related(t.id, "reminders")), 1)

    def test_toggle_delivery_cannot_revive_legacy_cancelled_pending(self):
        t, _ = self.s.create(title="旧任务")
        with self.s.transaction() as db:
            db.execute("UPDATE tasks SET status='cancelled',delivery_status='pending',revision=revision+1 WHERE id=?", (t.id,))
        t = self.toggle(self.s.get(t.id))
        self.assertEqual((t.status, t.delivery_status), ("cancelled", "none"))
        self.assertEqual(self.toggle(t).status, "cancelled")

    def test_submitted_candidate_needs_confirmation_even_after_clear_done(self):
        course.sync_export(dict(version=1, tasks=[dict(title="缺少编号", submissionStatus="submitted")]), self.s)
        t = self.store.list_tasks()[0]
        self.assertEqual((t.decision, t.status), ("candidate", "done"))
        self.assertEqual(today_group(t), "待确认")
        self.assertEqual(self.s.clear_done(), 0)
        with self.assertRaises(ValueError):
            self.api.request("POST", "/api/v1/tasks/clear-done",
                             dict(expected_revision=0, tasks=[asdict(t)]), uid())
        self.assertEqual(self.s.get(t.id).decision, "candidate")

    def produce(self, task, during=None):
        class Writer:
            def deliver(self, bundle, *args, **kwargs):
                for name in ("a.md", "b.md"):
                    (Path(bundle.bundle_dir) / "outputs" / name).write_text(name)
                if during:
                    during()
                return DeliveryResult(True, "cli_exec", "success")

        runner = ActionService(self.s, Writer)
        rid = runner.start(task.id, task.revision, "draft", uid(), wait=True)["run_id"]
        self.assertEqual(runner.get(rid)["status"], "success")
        return rid, [a["artifact_id"] for a in self.s.related(task.id, "artifacts") if a["run_id"] == rid]

    def test_reject_then_accept_returns_run_and_task_to_rework(self):
        t, _ = self.s.create(title="报告")
        rid, (a, b) = self.produce(t)
        runner = self.api.actions
        t = runner.review(t.id, self.s.get(t.id).revision, a, False)
        t = runner.review(t.id, t.revision, b, True)
        self.assertEqual((t.status, runner.get(rid)["status"]), ("doing", "doing"))

    def test_desktop_rework_accepts_replacements_and_missing_files_cannot_lock_review(self):
        from bridge.handoffs import Monitor

        t, _ = self.s.create(title="报告")
        handoff = self.api.request("POST", f"/api/v1/tasks/{t.id}/handoffs", dict(expected_revision=1), uid())
        out = Path(handoff["path"]) / "outputs"
        monitor = Monitor(self.api.actions)
        def scan(at):
            with patch("bridge.handoffs.time.monotonic", return_value=at):
                monitor.scan()
            with patch("bridge.handoffs.time.monotonic", return_value=at + 3):
                monitor.scan()
        for name in ("a", "b"):
            (out / name).write_bytes(b"draft")
        scan(1)
        files = {Path(a["path"]).name: a["artifact_id"] for a in self.s.related(t.id, "artifacts")}
        for name in ("a", "b"):
            t = self.api.actions.review(t.id, self.s.get(t.id).revision, files[name], name == "b")
        self.assertEqual(t.status, "doing")
        (out / "a").write_bytes(b"replacement")
        scan(6)
        self.assertEqual(self.s.get(t.id).status, "review")
        (out / "a").unlink()
        scan(11)
        self.assertEqual(self.s.get(t.id).status, "doing")

    def test_snooze_before_and_during_review_does_not_stale_outputs(self):
        t, _ = self.s.create(title="报告")
        rid, files = self.produce(t)
        for aid in files:
            t = self.s.change(t.id, "snooze")
            self.assertFalse(self.api.actions.get(rid)["stale"])
            t = self.api.actions.review(t.id, t.revision, aid, True)
        self.assertEqual(t.status, "done")

    def test_snooze_during_execution_preserves_acceptance(self):
        t, _ = self.s.create(title="报告")
        rid, _ = self.produce(t, lambda: self.s.change(t.id, "snooze"))
        self.assertFalse(self.api.actions.get(rid)["stale"])
        self.assertEqual(self.s.get(t.id).status, "review")
        self.assertTrue(all(a["verification"] == "verified" for a in self.s.related(t.id, "artifacts")))

    def test_snooze_while_queued_does_not_fail_the_run(self):
        t, _ = self.s.create(title="报告")
        adapter = Mock()
        adapter.deliver.return_value = DeliveryResult(True, "cli_exec", "success")
        runner = ActionService(self.s, lambda: adapter)
        with patch("bridge.actions.threading.Thread"):
            rid = runner.start(t.id, t.revision, "draft", uid())["run_id"]
        self.s.change(t.id, "snooze")
        runner.execute(rid)
        self.assertEqual(runner.get(rid)["status"], "success")

    def test_random_legal_transitions(self):
        rng = random.Random(401)
        t, _ = self.s.create(title="交付物", requires_delivery=True)
        runner = self.api.actions
        visited = set()
        for step in range(240):
            choices = {
                "todo": ["complete", "cancel", "toggle", "start", "produce"],
                "doing": ["cancel", "toggle", "complete", "produce"],
                "done": ["cancel", "restore", "toggle"],
                "cancelled": ["toggle", "restore"],
                "review": ["accept", "reject", "snooze", "edit", "cancel"],
            }
            op = rng.choice(choices[t.status])
            visited.add(op)
            if op == "toggle":
                before = t.status
                t = self.toggle(t)
                if before == "cancelled":
                    self.assertEqual(t.status, "cancelled", step)
            elif op == "produce":
                _, files = self.produce(t)
                t = self.s.get(t.id)
            elif op in ("accept", "reject"):
                t = runner.review(t.id, t.revision, files.pop(), op == "accept")
            else:
                t = self.s.change(t.id, op, {"notes": str(step)} if op == "edit" else {})
            self.assertNotEqual((t.status, t.delivery_status), ("cancelled", "pending"), step)
            if t.status == "review":
                pending = [a for a in self.s.related(t.id, "artifacts")
                           if a["decision"] == "pending" and a["verification"] == "verified"
                           and not runner.get(a["run_id"])["stale"]]
                self.assertTrue(pending, (step, op))
        self.assertTrue({"accept", "reject", "snooze", "toggle", "edit", "cancel"} <= visited)


class Campus(Fixture):
    def test_empty_or_missing_due_preserves_deadline(self):
        task = self.assignment(due="2027-01-02 17:00")
        for fields in ({}, {"due": ""}, {"due": None}, {"due": "  "}):
            with self.subTest(fields=fields):
                after = self.assignment(requirements=str(fields), **fields)
                self.assertEqual(after.deadline, task.deadline)
                self.assertEqual(after.detail, str(fields))
                self.assertEqual(len(self.s.related(task.id, "reminders")), 1)

    def test_platform_conflict_stays_visible_until_resolved(self):
        task = self.assignment()
        task = self.decide(self.s.change(task.id, "complete"), "confirm")
        for state in ("not_submitted", "returned", "withdrawn"):
            task = self.assignment(submissionStatus=state)
            self.assertEqual((task.status, task.delivery_status), ("done", "confirmed"))
            self.assertEqual(today_group(task), "交付冲突")
            self.assertEqual(self.s.clear_done(), 0)
        self.assertEqual(today_group(self.assignment(submissionStatus="graded")), "")
        self.assertEqual(self.s.clear_done(), 1)

    @staticmethod
    def table(extra):
        return ('<table id="manualArrangeCourseTable"><tbody><tr><td>08:30-09:15</td>'
                '<td id="TD0_0" title="高数 (甲);(1-8 周,A201)">高数</td>'
                + extra + '</tr></tbody></table>')

    def test_structurally_incomplete_nonempty_cells_are_reported(self):
        self.assertFalse(tju_courses.parse(self.table("<td>&nbsp;</td>"))["unparsed"])
        for cell in ('<td>漏课</td>', '<td class="infoTitle" id="TD12_0">漏课</td>',
                     '<td title="物理 (乙);(1-8 周,B201)">物理</td>',
                     '<td id="TD12_0" title="X">X</td>', '<td id="TD12_0" title="">漏课</td>',
                     '<td id="TD12_0" title="物理" rowspan="4">物理</td>'):
            with self.subTest(cell=cell):
                result = tju_courses.parse(self.table(cell))
                self.assertTrue(result["items"])
                self.assertTrue(result["unparsed"])

    def test_partial_school_pull_keeps_previously_scheduled_lessons(self):
        page = Mock(url="https://classes.tju.edu.cn/eams/")
        def pull(cell):
            page.content.return_value = self.table(cell)
            with patch.object(platforms.tju_exams, "parse", return_value=dict(items=[], unparsed=[])):
                _, data = platforms.pull_school(page)
            with self.s.transaction() as db:
                model.apply_snapshot(self.s, db, data, "tju", "acct")
            return data
        self.assertTrue(pull('<td id="TD12_0" title="物理 (乙);(1-8 周,B201)">物理</td>')["complete"])
        partial = pull('<td id="broken" title="物理 (乙);(1-8 周,B201)">物理</td>')
        with self.store._connect() as db:
            self.assertEqual({s["name"] for s in model.get_slots(db)}, {"高数", "物理"})
        self.assertFalse(partial["complete"])
        self.assertTrue(partial["warnings"])


class ModelBoundary(Fixture):
    def test_absent_action_cannot_cancel_a_task_even_with_a_legacy_extractor(self):
        t, _ = self.s.create(title="报告", source_platform="wechat", source=("wechat", "acct", "A", "message", "1"))
        self.stage(dict(serverId="2", text="我的报告算了吧", isSelf=True, time="2026-01-01 15:00"))
        checker = Mock(return_value=[dict(id=t.id, reason="算了")])
        result = extraction.run_queue(self.store, {"account_key": "acct"},
                                      dict(backend="ollama", model="fixture", legacy_extractor=True),
                                      lambda prompt: [], checker)
        checker.assert_called_once()
        self.assertFalse(result["llm_errors"])
        self.assertEqual(self.s.get(t.id).status, "todo")

    def test_unknown_completion_actions_are_ignored(self):
        for action in ("archive", "approve", "DELETE", None, "", []):
            with self.subTest(action=action), self.s.transaction() as db:
                task, _ = self.s.create(title="报告", db=db)
                item = dict(id=task.id, reason="已完成", action=action)
                self.assertIsNone(extraction.resolve_status(self.s, db, item))
                self.assertEqual(self.s.get(task.id, db).status, "todo")

    def existing(self):
        def source(talker, key):
            return self.s.create(title=key, detail=key, source_platform="wechat",
                                 source=("wechat", "acct", talker, "message", key))[0]
        clean = source("A", "公开")
        edited = source("A", "编辑")
        self.s.change(edited.id, "edit", {"detail": "私密备注"})
        for other in (source("B", "外群"), self.assignment()):
            task = source("A", "合并" + str(other.id))
            self.s.change(task.id, "merge", dict(other=other.id, other_revision=other.revision))
        linked, _ = self.chat_task(12, "B")
        self.s.change(source("A", "关联").id, "link", dict(other=linked.id, other_revision=linked.revision))
        self.stage(dict(serverId="50", text="我的报告已经完成了", isSelf=True, time="2026-01-01 15:00"))
        return clean

    def test_completion_checker_gets_only_unedited_single_source_tasks(self):
        clean = self.existing()
        seen = []
        def check(prompt, tasks):
            seen.extend(tasks)
            return [dict(id=clean.id, action="archive", reason="已完成")]
        result = extraction.run_queue(self.store, {"account_key": "acct"},
                                      dict(backend="ollama", model="fixture", base_url="http://localhost"),
                                      lambda prompt: [], check)
        self.assertFalse(result["llm_errors"])
        self.assertEqual([x["id"] for x in seen], [clean.id])
        self.assertEqual(self.s.get(clean.id).status, "todo")

    def test_external_hourly_review_obeys_same_source_boundary(self):
        clean = self.existing()
        with patch("bridge.hourly_todo_runner.WeChatDBClient"), \
             patch("bridge.providers.wechat_account", return_value="acct"), \
             patch("bridge.ingestion.fetch", return_value=({"account_key": "acct"}, {})):
            data = pull_new_messages_for_review(store=self.store, config=Mock(), do_refresh=False,
                                                watermarks_path=self.root / "wm", pending_path=self.root / "pending")
        self.assertEqual([t["id"] for t in data["existing_tasks"]], [clean.id])

    def late_file(self):
        contents = b"late material"
        file = dict(name="附件.txt", size=len(contents), md5=hashlib.md5(contents).hexdigest())
        task, msg = self.chat_task(file=file)
        path = self.root / "msg/file/2026-01" / file["name"]
        path.parent.mkdir(parents=True)
        path.write_bytes(contents)
        return task, msg, hashlib.sha256(contents).hexdigest()

    def test_duplicate_event_retries_missing_file_once_and_links_task(self):
        task, msg, checksum = self.late_file()
        self.assertFalse(self.s.related(task.id, "attachments"))
        for _ in range(2):
            self.assertEqual(self.stage(msg)[1], 0)
            evidence = self.s.related(task.id, "evidence")
            self.assertEqual(len(evidence), 1)
            self.assertEqual(json.loads(evidence[0]["payload"])["files"][0].get("digest"), checksum)
            self.assertEqual([r["digest"] for r in self.s.related(task.id, "attachments")], [checksum])
            self.assertEqual(self.s.get(task.id).revision, task.revision + 1)
        self.assertEqual(len(self.store.list_tasks()), 1)
        self.assertFalse(ingestion.queued(self.store))
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM source_events").fetchone()[0], 1)

    def test_duplicate_event_cannot_recover_expired_or_revoked_files(self):
        task, msg, checksum = self.late_file()
        with self.s.transaction() as db:
            providers.configure(db, "wechat", dict(account_key="acct", mode="selected"), 1)
        self.stage(msg)
        self.assertFalse((self.root / "materials" / checksum).exists())
        with self.s.transaction() as db:
            providers.configure(db, "wechat", dict(account_key="acct", mode="all"), 2)
            db.execute("UPDATE source_events SET saved_at='2001-01-01 00:00:00'")
        self.stage(msg)
        self.assertFalse((self.root / "materials" / checksum).exists())
        self.assertFalse(self.s.related(task.id, "attachments"))

    def test_delayed_file_in_original_authors_reply_is_also_reconciled(self):
        task, _ = self.chat_task(senderId="teacher")
        msg = dict(serverId="2", replyId="1", senderId="teacher", time="2026-01-02 10:00",
                   file=dict(name="template.txt", size=4, md5=hashlib.md5(b"late").hexdigest()))
        self.stage(msg)
        with self.s.transaction() as db:
            db.execute("UPDATE source_events SET state='done'")
        path = self.root / "msg/file/2026-01/template.txt"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"late")
        self.assertEqual(self.stage(msg)[1], 0)
        self.assertEqual([a["name"] for a in self.s.related(task.id, "attachments")], [path.name])

    def test_duplicate_event_cannot_bypass_disabled_attachments(self):
        task, msg, checksum = self.late_file()
        with self.s.transaction() as db:
            sid = db.execute("SELECT source_id FROM sources").fetchone()[0]
            ingestion.configure(db, sid, {"attachments": False}, 1)
        self.stage(msg)
        self.assertFalse((self.root / "materials" / checksum).exists())
        self.assertFalse(self.s.related(task.id, "attachments"))

    def test_unselected_held_message_cannot_be_requeued_with_new_local_file(self):
        msg = dict(serverId="6", time="2026-01-02 10:00",
                   file=dict(name="template.txt", size=4, md5=hashlib.md5(b"late").hexdigest()))
        self.stage(msg)
        with self.s.transaction() as db:
            providers.configure(db, "wechat", dict(account_key="acct", mode="selected"), 1)
        path = self.root / "msg/file/2026-01/template.txt"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"late")
        self.assertEqual(self.stage(msg)[1], 0)
        self.assertFalse((self.root / "materials").exists())
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT state FROM source_events").fetchone()[0], "held")


class Reminders(Fixture):
    def test_date_deadline_does_not_mask_precise_start(self):
        t, _ = self.s.create(title="会议", deadline="2027-04-30", starts_at="2027-04-29 10:05")
        self.assertEqual([r["trigger_at"] for r in self.s.related(t.id, "reminders")], ["2027-04-29 10:05:00"])

    def test_snooze_does_not_advance_or_duplicate_future_trigger(self):
        future = datetime.now() + timedelta(days=2)
        t, _ = self.s.create(title="会议", starts_at=future.isoformat(sep=" "))
        old = self.s.related(t.id, "reminders")
        self.assertEqual(self.s.change(t.id, "snooze"), t)
        self.assertEqual(self.s.related(t.id, "reminders"), old)
        self.assertFalse(self.s.claim_reminders((future - timedelta(hours=1)).isoformat(sep=" ")))

    def test_snooze_postpones_due_and_nearby_triggers(self):
        now = datetime.now()
        for delta in (-1, 15):
            t, _ = self.s.create(title="会议", starts_at=(now + timedelta(minutes=delta)).isoformat(sep=" "))
            self.s.change(t.id, "snooze")
        self.assertFalse(self.s.claim_reminders((now + timedelta(minutes=20)).isoformat(sep=" ")))
        self.assertEqual(len(self.s.claim_reminders((now + timedelta(minutes=31)).isoformat(sep=" "))), 2)

    def test_undo_delivery_restores_only_current_trigger(self):
        t, _ = self.s.create(title="作业", deadline="2027-04-30 10:05", requires_delivery=True)
        self.s.change(t.id, "complete")
        self.assertEqual(len(self.s.claim_reminders("2030-01-01")), 1)
        for due in ("2027-04-21 12:00", "2027-04-21 12:00", "2027-04-21"):
            t = self.decide(self.s.get(t.id), "confirm")
            event = self.s.related(t.id, "deliveries")[0]
            t = self.s.change(t.id, "edit", {"deadline": due})
            self.decide(t, "undo", id=event["id"])
            active = [r["trigger_at"] for r in self.s.related(t.id, "reminders") if not r["delivered_at"]]
            self.assertEqual(active, [due + ":00"] if " " in due else [])
            self.s.claim_reminders("2030-01-01")

    def test_pending_delivery_remains_urgent_in_all_lead_time_views(self):
        now = datetime(2027, 4, 30, 9)
        t, _ = self.s.create(title="作业", deadline="2027-04-30 10:05", requires_delivery=True)
        pending = self.s.change(t.id, "complete")
        confirmed = self.decide(pending, "confirm")
        for item in (pending, confirmed):
            for value in (item, asdict(item)):
                lt = lead_time.evaluate_task_lead_time(value, now=now)
                self.assertEqual(lt["is_in_advance_window"], not item.finished)
                self.assertEqual(lead_time.task_lead_sort_key(value, now=now)[0], 5 if item.finished else 0)
                enriched = dict(asdict(item), lead_time=lt)
                self.assertEqual(bool(lead_time.build_advance_alerts([enriched])), not item.finished)
