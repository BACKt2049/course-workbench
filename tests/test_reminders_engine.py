"""Lifecycle counterexamples. All inputs, notifications and clocks are synthetic."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import random
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

from bridge import delivery, ingestion, providers, workbench_cli
from bridge.actions import ActionService
from bridge.agents import DeliveryResult
from bridge.campus.connections import Connections
from bridge.desktop_todo_app import DesktopTodoController
from bridge.reminders import ReminderEngine
from bridge.storage import InboxStore
from bridge.task_api import TaskAPI
from bridge.task_service import uid


class Reminders(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "inbox.db"
        self.store = InboxStore(self.path)
        self.s = self.store.service
        self.engine = ReminderEngine(self.s)
        self.at = datetime(2031, 5, 10, 12)
        clock = patch("bridge.task_service.now", side_effect=lambda: str(self.at))
        clock.start()
        self.addCleanup(clock.stop)

    def create(self, title="材料", **fields):
        return self.s.create(title=title, **fields)[0]

    def events(self, at=None):
        return self.engine.center(at or self.at)["reminders"]

    def planned(self, task):
        with self.store._connect() as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM reminders WHERE task_id=? AND resolved_at='' ORDER BY trigger_at",
                (task.task_uuid,))]

    def test_date_is_nine_in_task_zone_and_respects_lead_policy(self):
        for title, days in (("提交论文", [7, 3, 1, 0]), ("考试", [3, 1, 0]), ("整理材料", [1, 0])):
            task = self.create(title, timezone="Asia/Shanghai", deadline="2031-05-19")
            expected = datetime(2031, 5, 19, 9, tzinfo=ZoneInfo("Asia/Shanghai"))
            rows = self.planned(task)
            self.assertEqual([r["trigger_at"] for r in rows],
                             [(expected - timedelta(days=d)).astimezone().strftime("%Y-%m-%d %H:%M:%S")
                              for d in days])
            self.assertEqual({r["kind"] for r in rows}, {"deadline"})
            self.assertEqual(task.deadline, "2031-05-19")
        self.assertFalse(self.events(expected - timedelta(days=7, seconds=1)))
        self.assertEqual(len(self.events(expected - timedelta(days=7))), 1)

    def test_schedule_and_deadline_survive_same_instant(self):
        t = self.create(deadline="2031-05-10 12:00", starts_at="2031-05-10 12:00", scheduled_date="2031-05-09")
        rows = self.planned(t)
        self.assertEqual({r["kind"] for r in rows if r["trigger_at"] == str(self.at)}, {"schedule", "deadline"})
        self.assertIn("2031-05-09 09:00:00", [r["trigger_at"] for r in rows if r["kind"] == "schedule"])
        self.assertEqual([r["trigger_at"] for r in rows if r["kind"] == "deadline"],
                         ["2031-05-09 09:00:00", "2031-05-10 09:00:00", "2031-05-10 11:00:00", str(self.at)])
        self.assertEqual({r["kind"] for r in self.events()}, {"deadline", "schedule"})

    def test_non_iso_course_date_and_independent_plan_revisions(self):
        t = self.create(time_origin="course", deadline="2031年5月12日", scheduled_date="2031-05-10")
        plan, = self.events()
        self.assertEqual(plan["phase"], "plan")
        self.assertIn("2031-05-12 09:00:00", [r["trigger_at"] for r in self.planned(t)])
        self.engine.ack(plan["id"], now=self.at)
        self.s.change(t.id, "edit", {"title": "论文"})
        self.assertFalse(any(r["id"] == plan["id"] for r in self.events()))
        self.s.change(t.id, "edit", {"scheduled_date": "2031-05-09"})
        self.assertTrue(any(r["phase"] == "plan" and r["id"] != plan["id"] for r in self.events()))

    def test_mute_deadline_only_defer_and_cancel_during_lease(self):
        with self.s.transaction() as db:
            sid = ingestion.register(db, "wechat", "a", "b", "测试")
            ingestion.configure(db, sid, {"reminder": "mute"}, 1)
        t = self.create(source=("wechat", "a", "b", "message", "1"),
                        deadline="2031-05-10 12:00", starts_at=str(self.at))
        self.assertFalse(self.engine.claim_due(self.at))
        with self.s.transaction() as db:
            ingestion.configure(db, sid, {"reminder": "deadline"}, 2)
        self.s.change(t.id, "defer", {"until": "2031-05-10 13:00"})
        self.assertFalse(self.events())
        self.at += timedelta(hours=1)
        item, = self.engine.claim_due(self.at)
        self.assertEqual(item["kind"], "deadline")
        self.s.change(t.id, "cancel")
        self.assertFalse(self.engine.mark_delivered([item["id"]], item["lease"], now=self.at))
        self.assertFalse(self.events())

    def test_r04_delivered_deadline_does_not_consume_delivery(self):
        t = self.create(deadline="2031-05-10 12:00", requires_delivery=True)
        first, = self.engine.claim_due(self.at)
        self.assertEqual(first["kind"], "deadline")
        self.engine.mark_delivered([first["id"]], first["lease"], now=self.at)
        self.s.change(t.id, "complete")
        second, = self.engine.claim_due(self.at)
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual((second["kind"], second["task_id"]), ("delivery", t.task_uuid))
        other = self.create(requires_delivery=True)
        self.s.change(other.id, "complete")
        self.assertEqual({r["task_id"] for r in self.events()}, {other.task_uuid, t.task_uuid})

    def test_platform_conflicts_resolve_without_changing_submission(self):
        t = self.s.change(self.create(requires_delivery=True).id, "complete")
        with self.s.transaction() as db:
            t = delivery.decide(self.s, db, t, {"action": "confirm"})
        self.assertFalse(self.events())
        for status in ("not_submitted", "returned", "withdrawn", "submitted"):
            with self.s.transaction() as db:
                t = self.s.update(db, t, "course", "sync", {"submission_status": status})
            if status == "submitted":
                self.assertFalse(self.events())
                break
            item, = self.events()
            self.assertEqual((item["kind"], item["phase"]), ("delivery", "conflict"))
            self.assertEqual(self.s.get(t.id).submission_status, status)
            self.engine.ack(item["id"], now=self.at)

    def test_attention_and_replanning(self):
        t = self.create(decision="candidate")
        other = self.create(deadline="待商议")
        self.assertEqual([r["kind"] for r in self.events()], ["attention", "attention"])
        self.s.change(t.id, "accept")
        self.s.change(other.id, "edit", {"deadline": "2031-06-30"})
        self.assertFalse(self.events())

    def test_real_review_flow_resolves_and_stale_results_are_excluded(self):
        class Writer:
            def deliver(self, bundle, *args, **kwargs):
                (Path(bundle.bundle_dir) / "outputs" / "result.md").write_text("example")
                return DeliveryResult(True, "cli_exec", "success")

        runner = ActionService(self.s, Writer)
        for edit in (True, False):
            task = self.create()
            runner.start(task.id, task.revision, "draft", uid(), wait=True)
            event, = self.events()
            self.assertEqual(event["kind"], "artifact_review")
            if edit:
                self.s.change(task.id, "edit", {"title": "新要求"})
            else:
                artifact, = self.s.related(task.id, "artifacts")
                runner.review(task.id, self.s.get(task.id).revision, artifact["artifact_id"], True)
            self.assertFalse(self.events())

    def patrol(self, **report):
        with self.s.transaction() as db:
            db.execute("INSERT INTO patrols VALUES(?,?,?)", (uid(), str(self.at), json.dumps(report)))

    def test_source_health_handles_recovery_and_filters_disabled_sources(self):
        for state in ("partial", "failed", "truncated"):
            self.patrol(**{state: True}, error="private detail")
            item, = self.events()
            self.assertEqual((item["kind"], item["phase"]), ("source_health", state))
            self.assertNotIn("private detail", str(item))
            self.patrol(ok=True, excluded=20)
            self.assertFalse(self.events())
        with self.s.transaction() as db:
            providers.configure(db, "wechat", {"account_key": "a", "mode": "all"}, 0)
            sid = ingestion.register(db, "wechat", "a", "chat", "private chat")
        self.patrol(ok=False, partial=True, failed_fetch=[sid])
        self.assertTrue(self.events())
        for revision, collection in enumerate(("paused", "excluded"), 1):
            with self.s.transaction() as db:
                ingestion.configure(db, sid, {"collection": collection}, revision)
            self.assertFalse(self.events())
        for state in ("expired", "partial", "error", "success"):
            with self.s.transaction() as db:
                Connections.record(db, "tju", state, "private detail")
            events = self.events()
            self.assertNotIn("private detail", str(events))
            self.assertEqual([x["source_id"] for x in events], [] if state == "success" else ["tju"])

    def test_hybrid_preserves_typed_reason_and_rearms_after_recovery(self):
        def record(status, health=""):
            self.store.record_sync_log(trigger_type="hybrid_qq", status=status, health=health,
                                       agent_name="fixture", bundles_scanned=1, new_tasks_count=0,
                                       summary="private detail")

        record("error", "truncated")
        event, = self.events()
        self.assertEqual((event["source_id"], event["phase"]), ("qq", "truncated"))
        self.assertNotIn("private detail", str(event))
        self.engine.ack(event["id"], now=self.at)
        record("error", "truncated")
        self.assertFalse(self.events())
        record("success")
        record("error", "truncated")
        self.assertNotEqual(self.events()[0]["id"], event["id"])
        record("error", "partial")
        self.assertEqual(self.events()[0]["phase"], "partial")
        record("success")
        self.assertFalse(self.events())

    def test_r06_two_claimers_crash_reopen_and_fencing(self):
        t = self.create(starts_at=str(self.at))
        with ThreadPoolExecutor(max_workers=2) as pool:
            groups = list(pool.map(lambda _: self.engine.claim_due(self.at, 1), range(2)))
        first, = groups[0] + groups[1]
        self.assertFalse(self.planned(t)[0]["delivered_at"])
        again = ReminderEngine(InboxStore(self.path).service)
        self.assertFalse(again.claim_due(self.at + timedelta(seconds=89)))
        self.at += timedelta(seconds=90)
        retry, = again.claim_due(self.at)
        self.assertEqual((retry["id"], retry["attempts"]), (first["id"], 2))
        self.assertNotEqual(first["lease"], retry["lease"])
        self.assertEqual(again.mark_delivered([first["id"]], first["lease"], now=self.at), 0)
        self.assertEqual(again.mark_delivered([retry["id"]], retry["lease"], now=self.at), 1)
        self.assertTrue(self.events()[0]["delivered_at"])
        self.assertFalse(again.claim_due(self.at + timedelta(days=1)))

    def test_quiet_across_midnight_and_configurable_daytime(self):
        self.create(starts_at="2031-05-10 23:30")
        for at in ("2031-05-10 23:30", "2031-05-11 06:59"):
            self.assertFalse(self.engine.claim_due(at))
            self.assertEqual(len(self.events(at)), 1)
        morning = "2031-05-11 07:05"
        self.assertFalse(ReminderEngine(self.s, quiet_hours=("07:00", "08:00")).claim_due(morning))
        self.assertEqual(len(self.engine.claim_due(morning)), 1)

    def test_ack_and_snooze_cannot_resurrect_prior_stages(self):
        self.create("报告", deadline="2031-05-10 14:00")
        item, = self.engine.claim_due(self.at)
        self.engine.snooze(item["id"], minutes=30, now=self.at)
        self.assertFalse(self.engine.mark_delivered([item["id"]], item["lease"], now=self.at))
        self.assertFalse(self.events())
        self.at += timedelta(minutes=30)
        due, = self.engine.claim_due(self.at)
        self.engine.mark_delivered([due["id"]], due["lease"], now=self.at)
        self.engine.snooze(due["id"], minutes=5, now=self.at)
        self.at += timedelta(minutes=5)
        self.assertEqual(self.engine.claim_due(self.at)[0]["id"], item["id"])
        self.engine.ack(item["id"], now=self.at)
        self.assertFalse(self.events())
        self.assertFalse(self.engine.claim_due(self.at))
        later, = self.engine.claim_due("2031-05-10 13:00")
        self.assertNotEqual(later["id"], item["id"])

    def controller(self):
        ctrl = object.__new__(DesktopTodoController)
        ctrl.store = self.store
        ctrl._retention_checked = date.today()
        ctrl.show_main = ctrl.refresh_all = Mock()
        ctrl.main_window = Mock()
        ctrl.tray = Mock()
        ctrl.tray.showMessage.return_value = None
        ctrl._reminder_target = None
        self.s.reminders = self.engine
        return ctrl

    def test_r08_restart_week_summary_and_single_route(self):
        for n in range(25):
            self.create(f"论文{n}", deadline="2031-05-03 12:00")
        ctrl = self.controller()
        with patch("bridge.reminders.datetime", wraps=datetime) as clock, patch("bridge.desktop_todo_app.show_details") as show:
            clock.now.return_value = self.at
            ctrl.clock_tick()
            ctrl.clock_tick()
            ctrl.tray.showMessage.assert_called_once()
            self.assertIn("25", str(ctrl.tray.showMessage.call_args))
            self.assertEqual(len(self.events()), 25)
            ctrl.open_reminder()
            ctrl.main_window.show_campus.assert_called_once_with("reminders")
            show.assert_not_called()
            one = self.create(starts_at=str(self.at))
            ctrl.clock_tick()
            ctrl.open_reminder()
            show.assert_called_once_with(ctrl.main_window, one.task_uuid)

    def test_unavailable_and_failed_tray_never_confirm(self):
        t = self.create(starts_at=str(self.at))
        ctrl = self.controller()
        with patch("bridge.reminders.datetime", wraps=datetime) as clock:
            clock.now.return_value = self.at
            ctrl.tray.isVisible.return_value = False
            ctrl.clock_tick()
            ctrl.tray.showMessage.assert_not_called()
            self.assertEqual(self.planned(t)[0]["attempts"], 0)
            ctrl.tray.isVisible.return_value = True
            ctrl.tray.showMessage.side_effect = RuntimeError("private detail")
            ctrl.clock_tick()
            event, = self.events()
            self.assertFalse(event["delivered_at"])
            self.assertTrue(event["last_error"])
            self.assertNotIn("private detail", str(event))
            self.assertTrue(self.engine.claim_due(self.at + timedelta(seconds=91)))

    def test_two_unopened_batches_do_not_route_old_click_to_new_task(self):
        ctrl = self.controller()
        with patch("bridge.reminders.datetime", wraps=datetime) as clock, patch("bridge.desktop_todo_app.show_details") as show:
            clock.now.return_value = self.at
            for title in ("第一项", "第二项"):
                self.create(title, starts_at=str(self.at))
                ctrl.clock_tick()
            self.assertEqual(ctrl.tray.showMessage.call_count, 2)
            ctrl.open_reminder()
            ctrl.main_window.show_campus.assert_called_once_with("reminders")
            show.assert_not_called()

    def old_store(self):
        timed = self.create(deadline="2031-05-10 12:00")
        plain = self.create(deadline="2031-05-11")
        with self.s.transaction() as db:
            db.execute("DROP TABLE reminders")
            db.execute("""CREATE TABLE reminders(reminder_id TEXT PRIMARY KEY,
                       task_id TEXT NOT NULL REFERENCES tasks(task_uuid),trigger_at TEXT NOT NULL,
                       snoozed_until TEXT NOT NULL DEFAULT '',delivered_at TEXT NOT NULL DEFAULT '',
                       channel TEXT NOT NULL DEFAULT 'desktop',UNIQUE(task_id,trigger_at))""")
            db.execute("INSERT INTO reminders VALUES('old',?,?,'',?,'desktop')",
                       (timed.task_uuid, str(self.at), str(self.at)))
        return timed, plain

    def test_v3_rebuild_rolls_back_on_interrupted_backfill(self):
        self.old_store()
        with patch("bridge.reminders.schedule", side_effect=sqlite3.OperationalError("interrupted")):
            with self.assertRaises(sqlite3.OperationalError):
                InboxStore(self.path)
        with self.store._connect() as db:
            self.assertEqual(len(db.execute("PRAGMA table_info(reminders)").fetchall()), 6)
            self.assertEqual(db.execute("SELECT reminder_id FROM reminders").fetchone()[0], "old")
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
        self.assertEqual(len(list((self.path.parent / "backups").glob("*.db"))), 1)

    def test_v3_legacy_data_preserved_backfilled_once(self):
        timed, plain = self.old_store()
        for _ in range(2):
            s = InboxStore(self.path).service
            with s.store._connect() as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)
                self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
                self.assertEqual(db.execute("SELECT delivered_at FROM reminders WHERE reminder_id='old'").fetchone()[0],
                                 str(self.at))
            self.assertEqual(len(self.planned(plain)), 2)
            self.assertEqual([x["task_id"] for x in ReminderEngine(s).center(self.at)["reminders"]].count(timed.task_uuid), 1)
            self.assertFalse(any(x["task_id"] == timed.task_uuid for x in ReminderEngine(s).claim_due(self.at)))
        self.assertEqual(len(list((self.path.parent / "backups").glob("*.db"))), 1)

    def test_web_auth_live_center_event_commands_and_mobile_boundary(self):
        url = workbench_cli.open_web(self.store, embed=True)
        server, credential = workbench_cli._servers[self.path]
        self.addCleanup(workbench_cli._servers.pop, self.path)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = url.split("?")[0] + "api/v1/reminders"
        client = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def request(suffix="", body=None, key="", auth=True):
            headers = {"Content-Type": "application/json", "Idempotency-Key": key}
            if auth:
                headers["Authorization"] = "Bearer " + credential
            req = urllib.request.Request(url + suffix, None if body is None else json.dumps(body).encode(), headers)
            with client.open(req, timeout=5) as response:
                return json.load(response)

        with self.assertRaises(urllib.error.HTTPError) as error:
            request(auth=False)
        self.assertEqual(error.exception.code, 401)
        error.exception.close()
        self.assertFalse(request()["reminders"])
        self.create(starts_at="2020-05-10 12:00", detail="private detail")
        listing = request()
        item, = listing["reminders"]
        self.assertEqual(listing["counts"]["schedule"], 1)
        self.assertTrue(item["suggestion"] and item["severity"])
        self.assertNotIn("private detail", str(listing))
        suffix = "/" + item["id"]
        with self.assertRaises(urllib.error.HTTPError) as error:
            request(suffix + "/ack", {}, uid(), auth=False)
        self.assertEqual(error.exception.code, 401)
        error.exception.close()
        self.assertEqual(request()["reminders"], [item])
        key = uid()
        reply = request(suffix + "/snooze", {}, key)
        self.assertEqual(request(suffix + "/snooze", {}, key), reply)
        self.assertFalse(request()["reminders"])
        request(suffix + "/ack", {}, uid())
        self.assertFalse(self.events())
        remote = TaskAPI(self.store)
        for method, op in (("GET", ""), ("POST", suffix + "/ack"), ("POST", suffix + "/snooze")):
            with self.assertRaises((PermissionError, KeyError)):
                remote.request(method, "/api/v1/reminders" + op, {"expected_revision": 0}, uid())

    def test_seeded_transitions_do_not_revive_cancelled_or_advance_future(self):
        rng = random.Random(40306)
        engine = ReminderEngine(self.s, quiet_hours=None)
        tasks = [self.create(starts_at=str(self.at), deadline="2031-06-30 13:00", requires_delivery=True)
                 for _ in range(4)]
        recovered = postponed = cancelled = 0
        for step in range(160):
            self.at += timedelta(minutes=rng.randrange(1, 120))
            t = rng.choice(tasks)
            self.s.change(t.id, rng.choice(("restore", "cancel", "complete", "start")))
            active = engine.center(self.at)["reminders"]
            for task in tasks:
                if self.s.get(task.id).status == "cancelled":
                    cancelled += 1
                    self.assertFalse(self.planned(task), step)
                    self.assertNotIn(task.task_uuid, [x["task_id"] for x in active])
            if active and rng.choice([True, False]):
                item = rng.choice(active)
                task = self.s.get(item["task_id"])
                future = [r for r in self.planned(task) if r["trigger_at"] > str(self.at)]
                engine.snooze(item["id"], minutes=rng.randint(1, 180), now=self.at)
                self.assertEqual([r for r in self.planned(task) if r["trigger_at"] > str(self.at)], future)
                postponed += bool(future)
            claimed = engine.claim_due(self.at, 1, lease_seconds=5)
            if claimed:
                self.at += timedelta(seconds=6)
                again = engine.claim_due(self.at)
                self.assertIn(claimed[0]["id"], [x["id"] for x in again], step)
                recovered += 1
        self.assertTrue(min(cancelled, recovered, postponed) > 10)
