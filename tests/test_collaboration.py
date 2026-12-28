"""Synthetic tasks only. No provider collection, model call, or external webhook."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from importlib.util import find_spec
import hmac
import io
import json
import os
from queue import SimpleQueue
import sys
import time
import unittest
from unittest.mock import Mock, patch

from bridge import agent_work, collaboration, ingestion, local_feedback, reminders, t3_feedback as t3, unattended as auto
from bridge.task_api import TaskAPI
from bridge.task_service import uid
from bridge.workbench_cli import rpc
from tests import test_unattended


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        self.fixture = f = test_unattended.UnattendedTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.store, self.s = f.store, f.s
        self.s.reminders.quiet_hours = None
        self.env = patch.dict(os.environ, {t3.URL_ENV: "https://example.invalid/webhook/private",
                                           t3.SECRET_ENV: "fixture-" + "a" * 32})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.transport = patch.object(t3.Target, "post", return_value="sent")
        self.post = self.transport.start()
        self.addCleanup(self.transport.stop)

    def task(self, **kwargs):
        return self.fixture.mark(self.s.create(title="PRIVATE_TASK_C++ 12/18", **kwargs)[0])

    def feed(self):
        return collaboration.center(self.store)

    def outcome(self, ready=True, **fields):
        t = self.task(**fields)
        self.fixture.model.return_value = "PRIVATE_DRAFT" if ready else None
        self.assertEqual(self.fixture.tick(), "ready" if ready else "blocked")
        return t

    def resolve(self, event_id, collaboration=True):
        request = {"method": "tools/call", "params": {"name": "resolve_event", "arguments": {"event_id": event_id}}}
        result = rpc(TaskAPI(self.store), request, collaboration=collaboration)
        return json.loads(result["content"][0]["text"])

    def test_feed_read_only_deadline_delivery_and_message_window(self):
        f = self.fixture.f
        stamp = reminders.local(f.now)
        f.stage(f.sid, f.msg(1, "PRIVATE_CHAT", 5, own=True), f.msg(2, "OLD", 10801), f.msg(3, "OTHER", 60))
        with self.s.transaction() as db:
            private = ingestion.register(db, "wechat", "test", "private", "PRIVATE_NAME")
        f.stage(private, f.msg(4, "PRIVATE_BODY", 200))
        with self.s.transaction() as db:
            db.execute("UPDATE source_events SET state='failed',error='HTTP 429'")
        due = (stamp + timedelta(minutes=40)).isoformat(sep=" ", timespec="minutes")
        task = self.s.create(title="DUE", deadline=due)[0]
        delivery = self.s.change(self.s.create(title="DONE", requires_delivery=True)[0].id, "complete")
        for action in ("cancel", "ignore", "complete", "defer"):
            self.s.change(self.s.create(title=action, deadline=due)[0].id, action)
        self.s.create(title="候选", deadline=due, decision="candidate")
        self.s.create(title="静音", deadline=due, source=("wechat","test","quiet@chatroom","f","1"))
        f.source("quiet", reminder="mute")
        with self.store._connect() as db:
            before = list(db.execute("SELECT * FROM reminders"))
        feed = self.fixture.api.request("GET", "/api/v1/collaboration")
        self.assertEqual(feed["errors"], dict(n=3, direct=2, limited=3, stopped=0))
        self.assertNotIn("PRIVATE", str(feed))
        self.assertEqual({e["task_id"]:e["kind"] for e in feed["items"]},
                         {task.task_uuid:"due", delivery.task_uuid:"delivery"})
        with self.assertRaises(PermissionError):
            TaskAPI(self.store).request("GET", "/api/v1/collaboration")
        with self.store._connect() as db:
            self.assertEqual(before, list(db.execute("SELECT * FROM reminders")))
            self.assertEqual(db.execute("SELECT count(*) FROM source_events WHERE state='failed'").fetchone()[0], 4)
        self.assertEqual(collaboration.center(self.store, stamp + timedelta(hours=1))["counts"]["overdue"], 1)
        self.assertEqual(collaboration.center(self.store, stamp + timedelta(hours=4))["errors"]["n"], 0)

    def test_live_progress_and_expiry_without_task_edit(self):
        task = self.task()
        first = self.feed()
        self.assertEqual(first["counts"], {"queued":1})
        receipt = agent_work.execute(self.s, "claim_task", dict(task_id=task.id, expected_revision=task.revision,
                                     op_id=uid(), work_key=uid()), background=True)
        self.assertEqual(self.feed()["counts"], {"running":1})
        self.assertNotEqual(self.feed()["version_seq"], first["version_seq"])
        with self.s.transaction() as db:
            db.execute("UPDATE action_runs SET updated_at=datetime(updated_at,'-31 minutes') WHERE run_id=?",
                       (receipt["run_id"],))
        self.assertEqual(self.feed()["counts"], {"expired":1})
        self.s.change(task.id, "cancel")
        self.assertEqual(self.feed()["items"], [])

    def test_local_summary_baseline_quiet_retry_dedup_and_stale_snapshot(self):
        send = Mock(return_value=True)

        def notify(feed):
            return local_feedback.notify(self.store, feed, "idle", send=send)

        self.outcome()
        old = self.feed()
        self.assertEqual(notify(old), "baseline")
        self.outcome(False)
        self.assertEqual(notify(old), "stale")
        feed = self.feed()
        self.assertEqual(notify(dict(feed, quiet=True)), "quiet")
        self.assertEqual(notify(dict(feed, paused=True)), "paused")
        send.assert_not_called()
        send.side_effect = [False, True, True]
        self.assertEqual(notify(feed), "unavailable")
        self.assertEqual(notify(feed), "cooldown")
        now = time.time()
        with patch.object(local_feedback.time, "time", return_value=now + 400):
            self.assertEqual(notify(feed), "requested")
            self.assertEqual(notify(feed), "idle")
        self.assertIn("执行受阻 1 项", send.call_args.args[0])
        self.assertNotIn("待验收", send.call_args.args[0])
        self.assertNotIn("PRIVATE", str(send.call_args))
        with patch.object(local_feedback.time, "time", return_value=now + 900):
            errors = dict(feed, errors=dict(n=4, direct=2))
            self.assertEqual(notify(errors), "requested")
            self.assertEqual(notify(dict(feed, errors=dict(n=6, direct=3))), "idle")
            self.assertIn("4 条", send.call_args.args[0])
        self.post.assert_not_called()

    def test_off_by_default_and_no_backfill_or_implicit_approval(self):
        self.outcome()
        self.assertEqual(t3.dispatch(self.store), "off")
        t3.configure(self.store, True)
        self.s.create(title="看似授权", notes="【交给 AI · v1】")
        self.assertEqual(self.fixture.tick(), "idle")
        self.assertEqual(t3.dispatch(self.store), "idle")
        self.post.assert_not_called()
        self.assertEqual(self.feed()["counts"], {"ready":1})

    def test_local_notice_respects_desktop_snooze_and_does_not_consume_it(self):
        self.outcome()
        feed = self.feed()
        self.assertEqual(feed["items"][0]["owner"], "Codex")
        self.assertFalse(feed["items"][0]["handled"])
        event = next(r for r in self.s.reminders.center()["reminders"] if r["kind"] == "artifact_review")
        self.s.reminders.snooze(event["id"])
        feed = self.feed()
        self.assertTrue(feed["items"][0]["handled"])
        send = Mock()
        self.assertEqual(local_feedback.notify(self.store, feed, "ready", send=send), "idle")
        send.assert_not_called()
        later = reminders.local() + timedelta(minutes=31)
        self.assertFalse(collaboration.center(self.store, later)["items"][0]["handled"])
        self.assertIn(event["id"], [r["id"] for r in self.s.reminders.center(later)["reminders"]])

    def test_disabled_target_mute_and_source_revoke_before_send(self):
        t3.configure(self.store, True)
        self.fixture.f.source("quiet", reminder="mute")
        self.outcome(False, source=("wechat","test","quiet@chatroom","f","1"))
        self.assertEqual(self.feed()["items"], [])
        self.assertEqual(t3.dispatch(self.store), "idle")
        self.outcome(True, source=("wechat","test","demo@chatroom","f","2"))
        with patch.dict(os.environ, {t3.URL_ENV:"https://other.invalid/path"}):
            self.assertEqual(t3.dispatch(self.store), "configuration")
        with self.s.transaction() as db:
            ingestion.configure(db, self.fixture.f.sid, {"model":"local"}, 1)
        self.assertEqual(t3.dispatch(self.store), "idle")
        self.post.assert_not_called()

    def test_previous_day_wakeups_cannot_exceed_today_budget(self):
        t3.configure(self.store, True)
        yesterday = auto.now_beijing() - timedelta(days=1)
        with patch.object(auto, "now_beijing", return_value=yesterday):
            self.outcome()
        for i in range(3):
            self.outcome()
            self.assertEqual(t3.dispatch(self.store), "sent")
        self.assertEqual(t3.dispatch(self.store), "idle")
        self.assertEqual(self.feed()["used"], 3)
        self.assertEqual(self.post.call_count, 3)

    def test_only_fresh_notice_no_task_payload_no_ack_of_work(self):
        t3.configure(self.store, True)
        task = self.outcome(requires_delivery=True)
        self.assertEqual(t3.dispatch(self.store), "sent")
        self.assertEqual(t3.dispatch(self.store), "idle")
        self.post.assert_called_once()
        event_id, = self.post.call_args.args
        self.assertRegex(event_id, "^[a-f0-9]{32}$")
        resolved = self.resolve(event_id)
        self.assertEqual(resolved, dict(ref=f"@T{task.id}", revision=task.revision+1, status="ready", allowed_actions=[]))
        with self.assertRaises(PermissionError):
            self.resolve(event_id, collaboration=False)
        for bad in ("", "BODY", "../etc", True, [], "a" * 33):
            with self.assertRaises(ValueError):
                self.resolve(bad)
        self.assertEqual(self.resolve("a"*32)["status"], "unavailable")
        self.assertEqual(self.s.get(task.id).status, "review")
        self.assertEqual(self.s.get(task.id).delivery_status, "required")
        self.assertEqual(self.feed()["used"], 1)
        self.s.change(task.id, "edit", {"title":"改动"})
        self.assertEqual(self.resolve(event_id)["status"], "unavailable")

    def test_quiet_pause_retry_replay_and_revocation(self):
        t3.configure(self.store, True)
        self.outcome(False, source=("wechat", "test", "demo@chatroom", "f", "1"))
        self.assertEqual(self.feed()["counts"], {"blocked":1})
        with patch.object(self.s.reminders, "quiet", return_value=True):
            self.assertEqual(t3.dispatch(self.store), "quiet")
        with patch.object(auto, "paused", return_value=True):
            self.assertEqual(t3.dispatch(self.store), "paused")
        self.post.assert_not_called()
        self.post.side_effect = [TimeoutError(), "sent"]
        self.assertEqual(t3.dispatch(self.store), "retry")
        self.assertEqual(t3.dispatch(self.store), "idle")
        with patch.object(t3.time, "time", return_value=time.time()+650):
            self.assertEqual(t3.dispatch(self.store), "sent")
        self.assertEqual(self.post.call_args_list[0], self.post.call_args_list[1])
        event_id = self.post.call_args.args[0]
        self.assertEqual(self.resolve(event_id)["status"], "blocked")
        with self.s.transaction() as db:
            ingestion.configure(db, self.fixture.f.sid, {"model":"local"}, 1)
        self.assertEqual(self.resolve(event_id)["status"], "unavailable")
        with self.s.transaction() as db:
            ingestion.configure(db, self.fixture.f.sid, {"model":"configured"}, 2)
        self.assertEqual(self.resolve(event_id)["status"], "unavailable")

    def test_no_delivery_after_expiry_reenable_edit_or_source_change(self):
        t3.configure(self.store, True)
        self.outcome(False)
        t3.configure(self.store, False)
        t3.configure(self.store, True)
        self.assertEqual(t3.dispatch(self.store), "idle")
        task = self.outcome(False)
        self.s.change(task.id, "edit", {"notes":"撤回"})
        self.assertEqual(t3.dispatch(self.store), "idle")
        self.outcome()
        with patch.object(t3.time, "time", return_value=time.time()+t3.TTL+1):
            self.assertEqual(t3.dispatch(self.store), "idle")
        self.post.assert_not_called()

    def test_claim_exclusive_and_retry_budget(self):
        t3.configure(self.store, True)
        self.outcome()
        self.post.side_effect = TimeoutError()
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(t3.dispatch, [self.store]*2), ["retry", "idle"])
        for delay, result in ((601,"retry"),(1802,"failed"),(5000,"idle")):
            with patch.object(t3.time, "time", return_value=time.time()+delay):
                self.assertEqual(t3.dispatch(self.store), result)
        self.assertEqual(self.post.call_count, 3)
        self.assertEqual(self.fixture.model.call_count, 1)

    def test_wire_body_signature_and_no_redirect(self):
        self.transport.stop()
        target = t3.Target.configured()
        with patch.object(t3.http.client, "HTTPSConnection") as connection:
            conn = connection.return_value
            conn.getresponse.return_value.status = 302
            self.assertEqual(target.post("c"*32), "rejected")
            conn.request.assert_called_once()
            method, path, body, headers = conn.request.call_args.args
            self.assertEqual((method, path), ("POST", "/webhook/private"))
            self.assertEqual(json.loads(body), dict(type="beiyang.feedback.v1", id="c"*32))
            self.assertEqual(headers["X-Beiyang-Signature"], "sha256="+hmac.digest(target.secret,body,"sha256").hex())
        for url in ("http://example.invalid/send", "https://abc:123@example.invalid/a", "https://example.invalid/a#b"):
            with patch.dict(os.environ, {t3.URL_ENV:url}):
                self.assertIsNone(t3.Target.configured())

    def test_jsonl_allowlist_and_real_pipe(self):
        q = SimpleQueue()
        auto._drain(io.BytesIO(b'null\n{"type":[]}\nbad\n'+ b"x"*100000 + b'{"type":"turn.started"}\n'
                    b'{"type":"item.completed","item":{"type":"reasoning","text":"PRIVATE"}}\n'),q)
        self.assertTrue(q.empty())
        self.assertIn("--json", auto.command(sys.executable))
        code = """import os, pathlib, json
assert 'BEIYANG_T3_WEBHOOK_URL' not in os.environ and 'BEIYANG_T3_SIGNING_SECRET' not in os.environ
print("x"*200000)
for key in ("turn.started","turn.started","item.completed","turn.completed"):
    print(json.dumps(dict(type=key,item=dict(type="agent_message",text="PRIVATE_CONTENT"))))
pathlib.Path("answer.json").write_text(json.dumps(dict(status="ready",markdown="ok")))
"""
        task = self.task()
        with patch.object(auto, "command", return_value=[sys.executable, "-I", "-c", code]):
            self.assertEqual(auto.tick(self.store, sys.executable), "ready")
        progress = self.s.related(task.id, "runs")[0]["progress"]
        for msg in auto._STAGES.values():
            self.assertEqual(progress.count(msg), 1)
        self.assertNotIn("PRIVATE", progress)
        self.post.assert_not_called()

    @unittest.skipUnless(find_spec("playwright"), "Playwright not installed")
    def test_today_link_center_and_open_blocked_task(self):
        from rsi import ui_probe

        errors = []
        task = self.outcome(False)
        with ui_probe._serve(self.store) as server, ui_probe._browser() as browser:
            page = ui_probe._page(browser, *server, errors)
            page.locator("#nav [data-view=today]").click()
            page.locator("#feedbackLink").click()
            page.locator("#collaboration .attention").wait_for()
            self.assertIn("需要补充", page.locator("#collaboration").inner_text())
            self.assertIn("1 / 3", page.locator(".feedback-summary").inner_text())
            page.locator(f"#collaboration [data-result='{task.task_uuid}']").click()
            page.locator("#runStatus[open]").wait_for()
            self.assertIn("可共享资料不足", page.locator("#progress").inner_text())
            page.locator("#close").click()
            page.locator("#nav [data-view=today]").click()
            page.locator("#feedbackLink").wait_for()
            self.s.reminders.quiet_hours = (reminders.time(0), reminders.time.max)
            page.locator("#refresh").click()
            page.locator("#feedbackLink").wait_for(state="hidden")
            page.locator("#nav [data-view=results]").click()
            page.locator("#subnav [data-view=collaboration]").click()
            page.locator("#collaboration .attention").wait_for()
            self.assertIn("免打扰", page.locator(".feedback-summary").inner_text())
            self.assertFalse(errors)
