"""Explicit one-shot approvals, atomic daily quota and desktop review. No real model."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from importlib.util import find_spec
import json
from pathlib import Path
import subprocess
import sys
from threading import Barrier
import unittest
from unittest.mock import Mock, patch

from bridge import agent_work, ingestion, unattended as auto
from bridge.storage import InboxStore
from bridge.task_api import TaskAPI
from bridge.task_service import uid
from tests import test_recent_queue


class UnattendedTests(unittest.TestCase):
    def setUp(self):
        self.f = test_recent_queue.RecentQueue()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.store = self.f.store
        self.s = self.store.service
        self.api = TaskAPI(self.store, local=True)
        self.model = Mock(return_value="# 合成初稿\n正文")

    def mark(self, task, key=None):
        version = task.revision + 1
        notes = (auto.notes_without_mark(task.notes) + f"\n【交给 AI · v{version}】").strip()
        self.api.request("PATCH", "/api/v1/tasks/" + task.task_uuid,
                         {"expected_revision": task.revision, "notes": notes},
                         key or auto.KEY + task.task_uuid + ":" + str(version))
        return self.s.get(task.id)

    def tick(self):
        return auto.tick(self.store, None, runner=self.model)

    def test_explicit_button_only_and_fail_closed(self):
        self.s.create(title="交给 AI", notes="【交给 AI · v1】")
        manual = self.mark(self.s.create(title="普通备注")[0], key="ordinary")
        stale = self.mark(self.s.create(title="上个版本")[0])
        self.s.change(stale.id, "edit", {"title": "变更"})
        self.mark(self.s.create(title="草案", decision="candidate")[0])
        self.mark(self.s.create(title="已提交", submission_status="submitted")[0])
        self.mark(self.s.create(title="已批改", submission_status="graded")[0])
        for action in ("complete", "cancel", "ignore", "defer", "start"):
            self.mark(self.s.change(self.s.create(title=action)[0].id, action))
        self.assertEqual(self.tick(), "idle")
        with self.assertRaises(PermissionError):
            agent_work.execute(self.s, "claim_task", dict(task_id=manual.id, expected_revision=manual.revision,
                               op_id=uid(), work_key=uid()), background=True)
        self.model.assert_not_called()

    def test_approval_to_real_artifact_then_manual_review(self):
        t = self.mark(self.s.create(title="请写初稿", notes="分为三段", requires_delivery=True)[0])
        self.assertEqual(self.tick(), "ready")
        self.assertEqual(self.tick(), "idle")
        self.assertEqual(self.model.call_count, 1)
        prompt = self.model.call_args.args[1]
        self.assertIn("分为三段", prompt)
        self.assertNotIn("【交给 AI", prompt)
        updated = self.s.get(t.id)
        self.assertEqual((updated.status, updated.notes, updated.delivery_status), ("review", "分为三段", "required"))
        run = self.s.related(t.id, "runs")[0]
        self.assertEqual((run["agent"], run["status"]), (auto.AGENT, "success"))
        self.assertIn("文字初稿", run["progress"])
        artifact = self.s.related(t.id, "artifacts")[0]
        with self.store._connect() as db:
            _, path = self.api.actions.artifact(t.id, artifact["artifact_id"], db)
            self.assertIn("合成初稿", path.read_text(encoding="utf-8"))
        accepted = self.api.actions.review(t.id, updated.revision, artifact["artifact_id"], True)
        self.assertEqual((accepted.status, accepted.delivery_status), ("done", "pending"))
        self.assertEqual(accepted.submission_status, "unknown")

    def test_daily_limit_counts_failure_once_and_survives_restart(self):
        for i in range(4):
            self.mark(self.s.create(title="合成任务" + str(i))[0])
        self.model.side_effect = [TimeoutError(), None, "草稿一", "草稿二"]
        self.assertEqual([self.tick() for _ in range(3)], ["blocked", "blocked", "ready"])
        self.store = InboxStore(self.store.db_path, existing_only=True)
        self.assertEqual(self.tick(), "limit")
        self.assertEqual(self.model.call_count, 3)
        tomorrow = auto.now_beijing() + timedelta(days=1)
        with patch.object(auto, "now_beijing", return_value=tomorrow):
            self.assertEqual(self.tick(), "ready")
            self.assertEqual(self.tick(), "idle")
        self.assertEqual(self.model.call_count, 4)

    def test_concurrent_ticks_cannot_share_last_slot(self):
        for i in range(4):
            self.mark(self.s.create(title="任务" + str(i))[0])
        self.assertEqual([self.tick(), self.tick()], ["ready", "ready"])
        barrier = Barrier(2)

        def work(_):
            barrier.wait(timeout=10)
            return self.tick()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(work, range(2)))
        self.assertEqual(results.count("ready"), 1)
        self.assertEqual(self.tick(), "limit")
        self.assertEqual(self.model.call_count, 3)

    def test_preemption_and_no_post_cancel_output(self):
        for mode in ("edit", "cancel", "pause"):
            task = self.mark(self.s.create(title=mode)[0])

            def interrupt(_, prompt, check):
                if mode == "edit":
                    self.s.change(task.id, "edit", {"notes": "改回手动"})
                elif mode == "cancel":
                    self.api.actions.cancel(self.s.related(task.id, "runs")[0]["run_id"])
                else:
                    control = self.store.db_path.parent / auto.CONTROL
                    control.mkdir()
                    (control / "paused").touch()
                # Even a worker that forgot the callback is fenced at publication.
                return "不应保留"

            self.model.side_effect = interrupt
            self.assertEqual(self.tick(), "stopped")
            self.assertEqual(self.s.related(task.id, "artifacts"), [])
            self.assertEqual(self.s.get(task.id).status, "todo")
        self.assertEqual(self.tick(), "paused")
        self.assertEqual(self.model.call_count, 3)

    def test_restricted_source_and_midrun_revocation(self):
        self.f.source("private", model="local")
        self.mark(self.s.create(title="受限", source=("wechat", "test", "private@chatroom", "f", "1"))[0])
        self.assertEqual(self.tick(), "idle")
        self.model.assert_not_called()
        task = self.mark(self.s.create(title="安排合成任务", source=("wechat", "test", "demo@chatroom", "f", "2"),
                                       source_platform="wechat", detail="CANARY_CHAT")[0])

        def revoke(_, prompt, check):
            self.assertNotIn("CANARY_CHAT", prompt)
            with self.s.transaction() as db:
                ingestion.configure(db, self.f.sid, {"model": "local"}, 1)
            check()
            return "已撤销"

        self.model.side_effect = revoke
        self.assertEqual(self.tick(), "stopped")
        self.assertFalse(self.s.related(task.id, "artifacts"))
        self.assertEqual(self.s.related(task.id, "runs")[0]["status"], "cancelled")

    def test_legacy_desktop_withdrawal_closes_run_immediately(self):
        t = self.mark(self.s.create(title="旧桌面撤回")[0])

        def withdraw(*_):
            with self.s.transaction() as db:
                db.execute("UPDATE tasks SET notes='',revision=revision+1 WHERE task_uuid=?", (t.task_uuid,))
            return "不应发布"

        self.model.side_effect = withdraw
        self.assertEqual(self.tick(), "stopped")
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT status FROM action_runs WHERE agent=?", (auto.AGENT,)).fetchone()[0],
                             "cancelled")
        self.assertEqual(self.s.related(t.id, "artifacts"), [])

    def test_interrupted_worker_is_not_retried(self):
        t = self.mark(self.s.create(title="中断任务")[0])
        agent_work.execute(self.s, "claim_task", dict(task_id=t.id, expected_revision=t.revision,
                           op_id=uid(), work_key=uid()), background=True)
        self.assertEqual(self.tick(), "busy")
        with self.s.transaction() as db:
            db.execute("UPDATE action_runs SET updated_at=datetime(updated_at,'-31 minutes')")
        self.assertEqual(self.tick(), "idle")
        self.assertEqual(self.s.related(t.id, "runs")[0]["status"], "cancelled")
        self.model.assert_not_called()

    def test_subprocess_contract_and_private_status(self):
        root = self.f.root
        store = InboxStore(root / "inbox.db")
        t = store.service.create(title="CANARY_PRIVATE")[0]
        script = Path(__file__).resolve().parents[1] / "scripts/beiyang_background.py"

        def run(mode):
            proc = subprocess.run([sys.executable, "-I", "-B", str(script), mode, "--data-dir", str(root),
                                   "--codex", sys.executable], cwd=root, capture_output=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn(t.title.encode(), proc.stdout + proc.stderr)
            return json.loads(proc.stdout)

        self.assertTrue(run("pause")["paused"])
        self.assertEqual(run("once")["last"]["state"], "paused")
        self.assertFalse(run("resume")["paused"])
        self.assertEqual(run("once")["last"]["state"], "idle")
        self.assertEqual(run("status")["used"], 0)

    def test_real_subprocess_with_disposable_model(self):
        code = ("import json,sys,pathlib;data=sys.stdin.buffer.read().decode('utf8');"
                "assert '材料' in data;pathlib.Path('answer.json').write_text("
                "json.dumps(dict(status='ready',markdown='合成草稿')),encoding='utf8')")
        cmd = auto.command(sys.executable)
        for option in ("--ephemeral", "--ignore-user-config", "read-only", "shell_tool", "apps", "view_image", "goals"):
            self.assertIn(option, cmd)
        with patch.object(auto, "command", return_value=[sys.executable, "-I", "-c", code]):
            self.assertEqual(auto.generate(sys.executable, "材料", lambda: None), "合成草稿")

    @unittest.skipUnless(find_spec("playwright"), "Playwright not installed")
    def test_click_revoke_and_reassign(self):
        from rsi import ui_probe

        t = self.s.create(title="背景任务", notes="保留这行")[0]
        errors = []
        with ui_probe._serve(self.store) as server, ui_probe._browser() as browser:
            page = ui_probe._page(browser, *server, errors)
            page.locator(f"#list .body[data-task='{t.task_uuid}']").click()
            page.locator("#aiDelegate").click()
            page.locator("#aiRevoke").wait_for()
            self.assertEqual(auto.select(self.store)[0], "queued")
            page.locator("#aiRevoke").click()
            page.locator("#aiDelegate").wait_for()
            self.assertEqual(self.tick(), "idle")
            self.assertEqual(self.s.get(t.id).notes, "保留这行")
            page.locator("#f-detail").fill("写成正式提纲")
            page.locator("#aiDelegate").click()
            page.locator("#aiRevoke").wait_for()
            self.assertEqual(self.tick(), "ready")
            self.assertIn("写成正式提纲", self.model.call_args.args[1])
            # The open drawer deliberately requires a reload for a new revision.
            page.locator("#progress [data-result]").click(timeout=15000)
            page.locator("#progress [data-review][data-accept=yes]").wait_for()
            self.assertEqual(self.s.get(t.id).status, "review")
            self.assertEqual(page.locator("#aiDelegate").count(), 0)
            self.assertFalse(errors)
