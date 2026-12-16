"""Property, state-machine, reminder, and security tests for Routines & Adaptive Workspaces."""

from datetime import date, datetime
import json
from pathlib import Path
import random
import tempfile
import unittest

from bridge import ingestion, providers, reminders, routines, timer_engine
from bridge.storage import InboxStore
from bridge.task_api import TaskAPI
from bridge.task_service import Conflict, uid


class RoutineEngineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = InboxStore(self.root / "inbox.db")
        self.api = TaskAPI(self.store, local=True)
        self.mobile_api = TaskAPI(self.store, local=False)

    def test_natural_language_parser_and_invalid_inputs(self):
        water = routines.parse_routine_text("每天必须喝两杯水")
        self.assertEqual(water["cadence"], "daily")
        self.assertEqual(water["target_count"], 2)
        self.assertEqual(water["unit"], "杯")
        self.assertEqual(water["title"], "喝两杯水")
        self.assertEqual(water["time_of_day"], "")

        meeting = routines.parse_routine_text("每周三 14:30 开组会")
        self.assertEqual(meeting["cadence"], "weekly")
        self.assertEqual(meeting["weekdays"], [3])
        self.assertEqual(meeting["time_of_day"], "14:30")
        self.assertEqual(meeting["remind_minutes"], 15)
        self.assertEqual(meeting["title"], "开组会")

        pm_meeting = routines.parse_routine_text("周三下午2点半开组会")
        self.assertEqual(pm_meeting["weekdays"], [3])
        self.assertEqual(pm_meeting["time_of_day"], "14:30")

        run = routines.parse_routine_text("每周一三五跑步")
        self.assertEqual(run["cadence"], "weekly")
        self.assertEqual(run["weekdays"], [1, 3, 5])
        self.assertEqual(run["title"], "跑步")

        workday = routines.parse_routine_text("工作日 22:00 复盘")
        self.assertEqual(workday["cadence"], "weekdays")
        self.assertEqual(workday["weekdays"], [1, 2, 3, 4, 5])
        self.assertEqual(workday["time_of_day"], "22:00")

        words = routines.parse_routine_text("每天背30个单词")
        self.assertEqual(words["target_count"], 1)

        for bad in ("", "   ", "每天"):
            with self.assertRaises(ValueError):
                routines.parse_routine_text(bad)

        for bad_body in (
            {"title": "", "cadence": "daily"},
            {"title": "测试", "cadence": "weekly", "weekdays": []},
            {"title": "测试", "cadence": "daily", "time_of_day": "25:99"},
            {"title": "测试", "cadence": "daily", "target_count": 0},
            {"title": "测试", "cadence": "daily", "target_count": True},
            {"title": "测试", "cadence": "daily", "remind_minutes": 999},
            {"title": "测试", "cadence": "daily", "remind_minutes": True},
        ):
            with self.assertRaises(ValueError):
                routines.validate_routine_fields(bad_body)

    def test_cross_day_checkin_streak_clamping_and_never_creates_overdue_tasks(self):
        created = self.api.request("POST", "/api/v1/routines", {"expected_revision": 0, "text": "每天喝2杯水"}, uid())
        rid = created["routine"]["routine_id"]

        d1, d2, d3, d4 = "2026-12-10", "2026-12-11", "2026-12-12", "2026-12-13"
        # Day 1: repeated +1 clamps strictly at target_count=2
        for _ in range(5):
            r = self.api.request("POST", f"/api/v1/routines/{rid}/checkin", {"expected_revision": 0, "date": d1, "delta": 1}, uid())
        self.assertEqual(r["routine"]["today_count"], 2)
        self.assertEqual(r["routine"]["today_status"], "done")
        # -1 drops back to pending, -10 clamps at 0
        r = self.api.request("POST", f"/api/v1/routines/{rid}/checkin", {"expected_revision": 0, "date": d1, "delta": -1}, uid())
        self.assertEqual((r["routine"]["today_count"], r["routine"]["today_status"]), (1, "pending"))
        r = self.api.request("POST", f"/api/v1/routines/{rid}/checkin", {"expected_revision": 0, "date": d1, "delta": -10}, uid())
        self.assertEqual((r["routine"]["today_count"], r["routine"]["today_status"]), (0, "pending"))
        # Finish day 1, skip day 2, finish day 3, check day 4 starts clean at 0/2 with streak=2
        self.api.request("POST", f"/api/v1/routines/{rid}/checkin", {"expected_revision": 0, "date": d1, "status": "done"}, uid())
        self.api.request("POST", f"/api/v1/routines/{rid}/checkin", {"expected_revision": 0, "date": d2, "status": "skipped"}, uid())
        self.api.request("POST", f"/api/v1/routines/{rid}/checkin", {"expected_revision": 0, "date": d3, "status": "done"}, uid())
        with self.store._connect() as db:
            day4 = routines.list_routines(db, today=date.fromisoformat(d4))
            item = day4["today_routines"][0]
            self.assertEqual((item["today_count"], item["today_status"]), (0, "pending"))
            self.assertEqual(item["streak"], 2)
            self.assertEqual(len(item["recent_7"]), 7)
            # Routines must NEVER pollute tasks table with overdue rows
            self.assertEqual(db.execute("SELECT count(*) FROM tasks").fetchone()[0], 0)

    def test_weekly_routine_reminders_fire_across_weeks_and_resolve_on_checkin_or_pause(self):
        res = self.api.request(
            "POST",
            "/api/v1/routines",
            {"expected_revision": 0, "text": "每周三 14:30 开组会"},
            uid(),
        )
        rid = res["routine"]["routine_id"]
        rev = res["routine"]["revision"]
        engine = reminders.ReminderEngine(self.store.service, quiet_hours=None)

        # Tuesday (weekday 2): must NOT fire
        tue = engine.center(datetime(2026, 12, 15, 14, 30, 0))
        self.assertEqual(tue["counts"]["routine"], 0)

        # Wednesday 14:15: lead reminder fires
        wed_lead = engine.center(datetime(2026, 12, 16, 14, 15, 0))
        self.assertEqual(wed_lead["counts"]["routine"], 1)
        self.assertEqual(wed_lead["reminders"][0]["title"], "开组会")
        self.assertEqual(wed_lead["reminders"][0]["phase"], "routine_lead")
        engine.ack(wed_lead["reminders"][0]["id"], datetime(2026, 12, 16, 14, 16, 0))

        # Wednesday 14:30: due reminder still fires (not masked by lead ack!)
        wed_due = engine.center(datetime(2026, 12, 16, 14, 30, 0))
        self.assertEqual(wed_due["counts"]["routine"], 1)
        self.assertEqual(wed_due["reminders"][0]["phase"], "routine_due")

        # Checking in resolves today's reminder immediately
        self.api.request(
            "POST", f"/api/v1/routines/{rid}/checkin",
            {"expected_revision": 0, "date": "2026-12-16", "status": "done"}, uid(),
        )
        self.assertEqual(engine.center(datetime(2026, 12, 16, 14, 31, 0))["counts"]["routine"], 0)

        # Next Wednesday 2026-12-23 14:15: fresh date basis MUST fire again!
        next_wed = engine.center(datetime(2026, 12, 23, 14, 15, 0))
        self.assertEqual(next_wed["counts"]["routine"], 1)

        # Pausing immediately resolves next Wednesday's active reminder
        with self.assertRaises(Conflict):
            self.api.request("PATCH", f"/api/v1/routines/{rid}", {"expected_revision": rev + 9, "paused": True}, uid())
        self.api.request("PATCH", f"/api/v1/routines/{rid}", {"expected_revision": rev, "paused": True}, uid())
        self.assertEqual(engine.center(datetime(2026, 12, 23, 14, 20, 0))["counts"]["routine"], 0)

        # Deleting cascades logs cleanly
        self.api.request("POST", f"/api/v1/routines/{rid}/delete", {"expected_revision": rev + 1}, uid())
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM routine_logs WHERE routine_id=?", (rid,)).fetchone()[0], 0)

    def test_mobile_can_checkin_routines_and_randomized_state_machine(self):
        created = self.mobile_api.request(
            "POST", "/api/v1/routines", {"expected_revision": 0, "text": "每天喝3杯水"}, uid()
        )
        rid = created["routine"]["routine_id"]
        listing = self.mobile_api.request("GET", "/api/v1/routines")
        self.assertEqual(len(listing["today_routines"]), 1)

        rng = random.Random(20261213)
        for _ in range(80):
            op = rng.choice(("inc", "dec", "done", "skip", "reset"))
            body = {"expected_revision": 0, "delta": 1 if op == "inc" else -1} if op in ("inc", "dec") else {
                "expected_revision": 0, "status": "skipped" if op == "skip" else op
            }
            res = self.mobile_api.request("POST", f"/api/v1/routines/{rid}/checkin", body, uid())["routine"]
            self.assertGreaterEqual(res["today_count"], 0)
            self.assertLessEqual(res["today_count"], 3)
            if res["today_status"] == "done":
                self.assertEqual(res["today_count"], 3)

        # Upcoming timed routine surfaces in timer_state
        with self.store._connect() as db:
            state = timer_engine.timer_state(db, self.store.service)
            self.assertIn("upcoming_routine", state)
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 5)


class AdaptiveWorkspaceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = InboxStore(self.root / "inbox.db")
        self.s = self.store.service
        self.api = TaskAPI(self.store, local=True)
        self.mobile_api = TaskAPI(self.store, local=False)
        self.builder = self.api.actions.builder

    def test_adaptive_contact_fallback_spaces_explicit_organize_and_mobile_isolation(self):
        with self.s.transaction() as db:
            providers.configure(db, "wechat", dict(account_key="acc", mode="all"), 0)
            ingestion.register(db, "wechat", "acc", "teacher_zhang", "张老师")
            t_contact = self.s.create(
                db=db, title="修改开题报告", deadline="2026-12-20",
                source_platform="wechat", source_title="张老师",
                source=("wechat", "acc", "teacher_zhang", "message", "m1"),
            )[0]
            t_manual = self.s.create(
                db=db, title="随手买电池", source_platform="manual", source_title="手动新建"
            )[0]
            t_course = self.s.create(
                db=db, title="信号实验", deadline="2026-12-21",
                source_platform="course", source_title="信号与系统",
            )[0]

        # Lightweight tasks must NOT materialize disk directories until requested
        self.assertFalse((self.root / "workspaces").exists())
        ov0 = self.api.request("GET", "/api/v1/workspaces/overview")
        self.assertEqual(ov0["grouping_mode"], "adaptive")
        self.assertEqual(ov0["summary"]["materialized_count"], 0)

        # Adaptive default: uncategorized WeChat contact task groups under 来源/<contact> (easy message-source check)
        contact_dir = self.builder.export(t_contact.id, t_contact.revision)[0]
        self.assertEqual(contact_dir, self.root / "workspaces/来源/张老师/2026-12-20_修改开题报告")
        # Course still groups under 课程/<course>, manual still groups under 个人
        course_dir = self.builder.export(t_course.id, t_course.revision)[0]
        self.assertEqual(course_dir, self.root / "workspaces/课程/信号与系统/2026-12-21_信号实验")
        manual_dir = self.builder.export(t_manual.id, t_manual.revision)[0]
        self.assertEqual(manual_dir.parent, self.root / "workspaces/个人")

        # Switching grouping mode NEVER auto-moves existing directories on disk!
        (contact_dir / "work/手写草稿.md").write_bytes(b"keep-my-draft")
        self.api.request("PATCH", "/api/v1/workspaces/prefs", {"expected_revision": 0, "grouping_mode": "month"}, uid())
        self.assertTrue(contact_dir.is_dir())
        ov1 = self.api.request("GET", "/api/v1/workspaces/overview")
        row_c = next(it for it in ov1["items"] if it["task_uuid"] == t_contact.task_uuid)
        self.assertTrue(row_c["can_organize"])
        self.assertTrue(row_c["suggested_rel_path"].startswith("月份/2026-12/"))

        # Create a custom project space, assign task, and explicitly organize (move=True)
        sp = self.api.request(
            "POST", "/api/v1/workspaces/spaces",
            {"expected_revision": 0, "name": "毕业论文", "folder": "科研_毕业论文"}, uid(),
        )["space"]
        moved = self.api.request(
            "POST", f"/api/v1/tasks/{t_contact.task_uuid}/workspace/organize",
            {"expected_revision": t_contact.revision, "space_id": sp["space_id"], "move": True}, uid(),
        )
        new_path = Path(moved["moved_path"])
        self.assertEqual(new_path, self.root / "workspaces/科研_毕业论文/2026-12-20_修改开题报告")
        self.assertFalse(contact_dir.exists())
        self.assertEqual((new_path / "work/手写草稿.md").read_bytes(), b"keep-my-draft")

        # Deleting a space removes only the tag, never user files on disk
        self.api.request("POST", f"/api/v1/workspaces/spaces/{sp['space_id']}/delete", {"expected_revision": 0}, uid())
        self.assertTrue((new_path / "work/手写草稿.md").is_file())

        # Mobile API MUST NEVER access workspace management endpoints
        with self.assertRaises(KeyError):
            self.mobile_api.request("GET", "/api/v1/workspaces/overview")
        with self.assertRaises(KeyError):
            self.mobile_api.request("PATCH", "/api/v1/workspaces/prefs", {"expected_revision": 0, "grouping_mode": "contact"}, uid())
        with self.assertRaises(KeyError):
            self.mobile_api.request("POST", "/api/v1/workspaces/spaces", {"expected_revision": 0, "name": "x"}, uid())

        # Keep sqlite version pinned at 5 and no raw chat leak
        with self.store._connect() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 5)
            self.assertEqual(json.loads((new_path / "manifest.json").read_text(encoding="utf-8"))["task_id"], t_contact.task_uuid)


class FloatingRoutineDrawerTests(unittest.TestCase):
    def setUp(self):
        import os

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        self.app = QApplication.instance() or QApplication([])
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = InboxStore(self.root / "inbox.db")

    def test_focus_bar_routine_button_replaces_pin_and_checks_in(self):
        from PySide6.QtWidgets import QPushButton

        from bridge import desktop_todo_app as desktop

        widget = desktop.FloatingMiniWidget(self.store, state_path=self.root / "state.json")
        self.addCleanup(widget.close)
        panel = widget.focus_panel
        self.assertFalse(hasattr(panel, "pin_btn"))
        self.assertEqual(panel.routine_btn.text(), "常")
        self.assertEqual(widget.height(), widget.FOCUS_COLLAPSED_SIZE[1])

        # Open drawer -> open 常 -> height matches FOCUS_ROUTINE_HEIGHT
        panel.drawer_btn.click()
        self.assertEqual(widget.height(), widget.FOCUS_DRAWER_HEIGHT)
        panel.routine_btn.click()
        self.assertFalse(panel.routine_box.isHidden())
        self.assertTrue(panel.editor.isHidden())
        self.assertEqual(widget.height(), widget.FOCUS_ROUTINE_HEIGHT)

        # Invalid input preserves text and never crashes
        panel.routine_input.setText("每天")
        self.assertFalse(panel.add_routine())
        self.assertEqual(panel.routine_input.text(), "每天")

        # Valid quick-add + two +1 clicks complete the routine
        panel.routine_input.setText("每天喝2杯水")
        self.assertTrue(panel.add_routine())
        self.assertEqual(panel.routine_input.text(), "")
        self.assertEqual(len(panel.routines), 1)
        plus_btns = [b for b in panel.routine_list_host.findChildren(QPushButton) if b.text() == "+1"]
        self.assertEqual(len(plus_btns), 1)
        plus_btns[0].click()
        self.assertEqual(panel.routines[0]["today_count"], 1)
        plus_btns = [b for b in panel.routine_list_host.findChildren(QPushButton) if b.text() == "+1"]
        plus_btns[0].click()
        self.assertEqual(panel.routines[0]["today_status"], "done")

        # Switching to ＋子任务 automatically closes routine_box (mutually exclusive) once a task exists
        self.store.service.create(title="测试互斥任务")
        panel.refresh()
        panel.expand.click()
        self.assertTrue(panel.routine_box.isHidden())
        self.assertFalse(panel.routine_btn.isChecked())
        self.assertFalse(panel.editor.isHidden())
        self.assertEqual(widget.height(), widget.FOCUS_EDITOR_HEIGHT)

        # Closing drawer collapses cleanly back to 102px
        panel.drawer_btn.click()
        self.assertTrue(panel.drawer.isHidden())
        self.assertTrue(panel.editor.isHidden())
        self.assertTrue(panel.routine_box.isHidden())
        self.assertEqual(widget.height(), widget.FOCUS_COLLAPSED_SIZE[1])

        # Verify both light and dark themes render cleanly
        for theme_id in ("tju", "obsidian"):
            widget.set_theme(theme_id)
            panel.apply_palette(widget.palette_for(theme_id))


if __name__ == "__main__":
    unittest.main()
