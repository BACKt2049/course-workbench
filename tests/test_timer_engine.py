"""Synthetic command, lifecycle, and offscreen tests for local focus timers."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from bridge import timer_engine as timer
from bridge.storage import InboxStore
from bridge.task_api import TaskAPI
from bridge.task_service import Conflict


class TimerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = InboxStore(Path(tmp.name) / "test.db")
        self.api = TaskAPI(self.store, local=True)
        self.service = self.store.service

    def get(self, route):
        return self.api.request("GET", "/api/v1/" + route)

    def quick(self, text="报告 /25m 草稿 /校对"):
        return self.api.request("POST", "/api/v1/tasks/quick", dict(text=text, expected_revision=0), str(uuid4()))

    def change(self, task, action, sid=None, key=None, **body):
        return self.api.request("POST", f"/api/v1/tasks/{task['task_uuid']}/subtasks",
                                dict(action=action, expected_revision=task["revision"], subtask_id=sid, **body),
                                key or str(uuid4()))

    def version(self):
        return int(self.get("version")["seq"])

    def test_quick_parser(self):
        now = datetime(2026, 12, 14, 9, tzinfo=timer.BEIJING)
        first = timer.parse_quick_task("周五20:00 物理实验三 /25m 看模板 /45m 写报告", now)
        self.assertEqual((first["title"], first["deadline"]), ("物理实验三", "2026-12-18 20:00"))
        self.assertEqual(first["subtasks"], [dict(title="看模板", duration_seconds=1500),
                                              dict(title="写报告", duration_seconds=2700)])
        second = timer.parse_quick_task("明晚8点 交作业 /1h 校对 /检查格式", now)
        self.assertEqual((second["title"], second["deadline"]), ("交作业", "2026-12-15 20:00"))
        self.assertEqual([s["duration_seconds"] for s in second["subtasks"]], [3600, 1500])
        mixed = timer.parse_quick_task("明天 复习 /2分 甲 /3分钟 乙 /1小时 丙 /2时 丁 /9s 戊 /10秒 己", now)
        self.assertEqual([s["duration_seconds"] for s in mixed["subtasks"]], [120, 180, 3600, 7200, 9, 10])
        self.assertEqual(mixed["scheduled_date"], "2026-12-15")
        self.assertEqual(timer.parse_quick_task("明天上午9点 开会", now)["starts_at"], "2026-12-15 09:00")
        plain = timer.parse_quick_task("物理  实验三", now)
        self.assertEqual((plain["title"], plain["subtasks"]), ("物理  实验三", []))
        linked = timer.parse_quick_task("20:00 阅读 https://example.invalid/notes/1 /10m 整理", now)
        self.assertEqual(linked["title"], "阅读 https://example.invalid/notes/1")
        self.assertEqual(linked["deadline"], "2026-12-14 20:00")
        self.assertEqual(len(linked["subtasks"]), 1)
        slashed = timer.parse_quick_task("周五20:00 写 C/C++ 与 TCP/IP 实验报告 /25m 调试", now)
        self.assertEqual(slashed["title"], "写 C/C++ 与 TCP/IP 实验报告")
        self.assertEqual(slashed["subtasks"], [dict(title="调试", duration_seconds=1500)])
        for invalid in ("", "   ", "/校对", "报告 /0m 测试", "报告 /1h"):
            with self.assertRaises(ValueError):
                timer.parse_quick_task(invalid, now)

    def test_focus_math(self):
        task = dict(created_at="2026-12-14 19:50", deadline="2026-12-14 20:00")
        at = timer.parse_timestamp("2026-12-14 19:55")
        sub = dict(started_at="2026-12-14 19:54", elapsed_seconds=20, duration_seconds=100)
        state = timer.evaluate_focus_state(task, [dict(done=True), {}, sub], at)
        self.assertEqual((state["done"], state["total"], state["time_progress"]), (1, 3, 50))
        self.assertTrue(state["near_deadline"])
        self.assertIs(state["active_subtask"], sub)
        self.assertEqual(timer.subtask_remaining(sub, at), 20)
        self.assertTrue(timer.evaluate_focus_state(task, [], at + 300)["overdue"])
        self.assertEqual(timer.format_duration(360001), "4天 04:00:01")
        mid = timer.parse_quick_task("物理实验三 周五20:00 交报告", datetime(2026, 12, 14, 9, tzinfo=timer.BEIJING))
        self.assertEqual(mid["title"], "物理实验三 交报告")

    def test_focus_rank_and_gap(self):
        now = timer.parse_timestamp("2026-12-14 19:55")
        ranked = [
            dict(status="done", delivery_status="confirmed", submission_status="returned"),
            dict(deadline="2026-12-13"), dict(deadline="2026-12-14 20:00"),
            dict(status="doing"), dict(pinned=True), dict(scheduled_date="2026-12-14"),
            dict(deadline="2026-12-17"), dict(deadline="2026-12-18"),
        ]
        tasks = [dict(t, task_uuid=str(i)) for i, t in enumerate(ranked)]
        for i in range(len(tasks)):
            self.assertEqual(timer.pick_focus_task(tasks[i:][::-1], {}, now_ts=now)["task_id"], str(i))
        groups = {"7": [dict(started_at="2026-12-14 19:50")]}
        self.assertEqual(timer.pick_focus_task(tasks, groups, now_ts=now)["task_id"], "7")
        groups = {"0": [dict(title="检查格式", duration_seconds=300)]}
        choice = timer.pick_focus_task(tasks, groups, now_ts=now, next_class_minutes=5)
        self.assertIn("检查格式", choice["reason"])

    def test_command_replay_conflict_rollback_and_heartbeat(self):
        before = self.version()
        first = self.quick()
        task = first["task"]
        self.assertGreater(self.version(), before)
        result = self.change(task, "add", key="add", title="复核")
        seq = self.version()
        self.assertEqual(result, self.change(task, "add", key="add", title="复核"))
        with self.assertRaises(Conflict):
            self.change(task, "add", key="add", title="篡改")
        with self.assertRaises(Conflict):
            self.change(task, "add", title="过期")
        with patch.object(timer, "_add", side_effect=ValueError("synthetic")), self.assertRaises(ValueError):
            self.quick("回滚 /检查")
        self.assertEqual(len(self.get("timer/state")["tasks"]), 1)
        self.assertEqual(seq, self.version())
        self.assertEqual(len(self.get("tasks/" + task["task_uuid"])["subtasks"]), 3)
        self.service.change(task["id"], "snooze")
        self.assertGreater(self.version(), seq)
        seq = self.version()
        with self.store._connect() as db:
            db.execute("UPDATE reminders SET ack_at='2026-12-14 12:00'")
        self.assertGreater(self.version(), seq)
        with self.store._connect() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)

    def test_quick_replay_and_invalid_actions_do_not_mutate(self):
        body = dict(text="明晚8点 交作业 /1h 校对 /检查格式", expected_revision=0)
        result = self.api.request("POST", "/api/v1/tasks/quick", body, "quick")
        self.assertEqual(result, self.api.request("POST", "/api/v1/tasks/quick", body, "quick"))
        with self.assertRaises(Conflict):
            self.api.request("POST", "/api/v1/tasks/quick", dict(body, text="另一任务"), "quick")
        self.assertEqual(len(self.store.list_tasks()), 1)
        task = result["task"]
        self.assertTrue(task["deadline"].endswith("20:00"))
        seq = self.version()
        for action, fields in (("submit", {}), ("edit", {}), ("edit", {"title": " "}),
                               ("add", dict(title="时长", duration_seconds=True)),
                               ("add", dict(title="超限", duration_seconds=31_536_001)),
                               ("edit", {"duration_seconds": -1})):
            with self.assertRaises(ValueError):
                self.change(task, action, result["subtasks"][0]["subtask_id"], **fields)
        self.assertEqual(self.version(), seq)

    def test_candidate_and_review_guards(self):
        cand, _ = self.service.create(title="候选任务", decision="candidate", source_platform="wechat")
        added = self.change(vars(cand), "add", title="核对")
        sid = added["subtasks"][0]["subtask_id"]
        for action in ("start", "complete"):
            with self.assertRaisesRegex(ValueError, "接纳"):
                self.change(added["task"], action, sid)
        rev_task, _ = self.service.create(title="待验收任务", source_platform="manual")
        added = self.change(vars(rev_task), "add", title="补充步骤")
        with self.service.transaction() as db:
            rev_task = self.service.update(
                db, self.service.get(rev_task.id, db), "agent", "artifact",
                {"status": "review"}, {"run_id": "synthetic"},
            )
        done = self.change(vars(rev_task), "complete", added["subtasks"][0]["subtask_id"])
        self.assertNotEqual(done["task"]["status"], "done")
        self.assertEqual(done["task"]["status"], "doing")

    def test_mobile_exclusion(self):
        task = self.quick()["task"]
        ref = "tasks/" + task["task_uuid"]
        mobile = TaskAPI(self.store, local=False)
        for method, route in (("GET", "version"), ("GET", "timer/state"), ("POST", ref + "/subtasks"),
                              ("POST", "tasks/quick")):
            with self.assertRaises(PermissionError):
                mobile.request(method, "/api/v1/" + route)
        self.assertNotIn("subtasks", mobile.request("GET", "/api/v1/" + ref))
        for body, key in (({}, "test"), ({"expected_revision": 0}, ""), ({"expected_revision": 1}, "rev")):
            with self.assertRaises(ValueError):
                self.api.request("POST", "/api/v1/tasks/quick", dict(body, text="复核"), key)

    def test_existing_v3_additive_schema(self):
        task, _ = self.service.create(title="保留原任务", source_platform="manual")
        with self.store._connect() as db:
            # Model a previous v3 file with no timer tables or heartbeat.
            for table in ("tasks", "task_subtasks", "reminders"):
                for op in ("INSERT", "UPDATE", "DELETE"):
                    db.execute(f"DROP TRIGGER version_{table}_{op}")
            db.execute("DROP TABLE task_subtasks")
            db.execute("DROP TABLE local_version")
        reopened = InboxStore(self.store.db_path)
        self.assertEqual(reopened.service.get(task.id), task)
        with reopened._connect() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)
            indexes = {row["name"] for row in db.execute("PRAGMA index_list(task_subtasks)")}
            self.assertTrue({"idx_subtasks_task_pos", "idx_subtasks_running"} <= indexes)
            self.assertEqual(db.execute("PRAGMA foreign_key_list(task_subtasks)").fetchone()["on_delete"], "CASCADE")
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    def test_pause_resume_restart_and_rollback_clock(self):
        first = self.quick()
        sid = first["subtasks"][0]["subtask_id"]
        at = datetime(2026, 12, 14, 20, tzinfo=timer.BEIJING)
        with patch.object(timer, "now_beijing", return_value=at) as clock:
            started = self.change(first["task"], "start", sid)
            self.assertEqual(started["subtasks"][0]["started_at"], at.isoformat())
            self.api = TaskAPI(InboxStore(self.store.db_path), local=True)
            self.assertEqual(self.get("timer/state")["running"]["subtask_id"], sid)
            clock.return_value = at + timedelta(seconds=10.5)
            edit = self.change(started["task"], "edit", sid, duration_seconds=3, title="修改")
            self.assertEqual(edit["subtasks"][0]["started_at"], at.isoformat())
            paused = self.change(edit["task"], "pause", sid)
            self.assertEqual(paused["subtasks"][0]["elapsed_seconds"], 10.5)
            for delta, expected in ((5, 15.5), (-60, 15.5)):
                started = self.change(paused["task"], "start", sid)
                clock.return_value += timedelta(seconds=delta)
                paused = self.change(started["task"], "pause", sid)
                self.assertEqual(paused["subtasks"][0]["elapsed_seconds"], expected)

    def test_switch_is_atomic_and_invalidates_previous_parent(self):
        a, b = self.quick(), self.quick()
        first = self.change(a["task"], "start", a["subtasks"][0]["subtask_id"])
        sid = b["subtasks"][0]["subtask_id"]
        with patch.object(self.service, "update", side_effect=ValueError("synthetic")), self.assertRaises(ValueError):
            self.change(b["task"], "start", sid)
        self.assertEqual(self.get("timer/state")["running"]["task_id"], a["task"]["task_uuid"])
        self.change(b["task"], "start", sid)
        self.assertEqual(self.get("timer/state")["running"]["subtask_id"], sid)
        with self.assertRaises(Conflict):
            self.change(first["task"], "add", title="修改")

    def test_concurrent_starts_serialize(self):
        rows = [self.quick() for _ in range(3)]
        with ThreadPoolExecutor(3) as pool:
            futures = [pool.submit(self.change, row["task"], "start", row["subtasks"][0]["subtask_id"])
                       for row in rows]
            for future in futures:
                future.result()
        self.assertEqual(sum(bool(s["started_at"]) for t in self.get("timer/state")["tasks"]
                             for s in t["subtasks"]), 1)

    def test_four_states_and_reminders(self):
        for platform, required in (("course", False), ("manual", True), ("manual", False)):
            task, _ = self.service.create(title="作业", source_platform=platform, requires_delivery=required,
                                          submission_status="not_submitted", deadline="2035-01-01 12:00")
            row = self.change(vars(task), "add", title="复核")
            result = self.change(row["task"], "complete", row["subtasks"][0]["subtask_id"])
            after = self.service.get(task.id)
            pending = platform == "course" or required
            self.assertEqual(after.status, "done")
            self.assertIn("status", after.manual_fields.split(","))
            self.assertEqual(after.finished, not pending)
            self.assertEqual(after.delivery_status, "pending" if pending else "none")
            self.assertEqual(after.submission_status, "not_submitted")
            self.assertTrue(after.completed_at)
            self.assertTrue(result["subtasks"][0]["completed_at"])
            with self.store._connect() as db:
                kinds = {r[0] for r in db.execute(
                    "SELECT kind FROM reminders WHERE task_id=? AND resolved_at=''", (task.task_uuid,))}
            self.assertEqual(kinds, {"delivery"} if pending else set())

    def test_reorder_and_start_rejections(self):
        a, b = self.quick(), self.quick()
        x, y = [s["subtask_id"] for s in a["subtasks"]]
        z = b["subtasks"][0]["subtask_id"]
        for order in ([x, x], [y], [z, y], [x, None], "invalid"):
            with self.assertRaises(ValueError):
                self.change(a["task"], "reorder", order=order)
        done = self.change(a["task"], "complete", x)
        with self.assertRaises(ValueError):
            self.change(done["task"], "start", x)
        for action in ("complete", "cancel", "ignore"):
            parent = self.quick()
            sid = parent["subtasks"][0]["subtask_id"]
            running = self.change(parent["task"], "start", sid)
            closed = self.service.change(running["task"]["id"], action)
            with self.assertRaises(ValueError):
                self.change(vars(closed), "start", sid)
            sub = self.get(f"tasks/{closed.id}")["subtasks"][0]
            self.assertFalse(sub["started_at"])
            self.assertGreaterEqual(sub["elapsed_seconds"], 0)

    def test_randomized_state_machine(self):
        rng = random.Random(4729)
        ids = [self.quick()["task"]["task_uuid"] for _ in range(4)]
        seen = set()
        for _ in range(240):
            tid = rng.choice(ids)
            row = self.get("tasks/" + tid)
            task, subs = row["task"], row["subtasks"]
            if task["status"] in ("done", "cancelled"):
                self.service.change(tid, "restore")
            else:
                pending = [s for s in subs if not s["done"]]
                done = [s for s in subs if s["done"]]
                actions = ["add", "add", "parent_complete", "parent_cancel"]
                if subs:
                    actions.extend(["edit", "delete", "reorder"])
                if pending:
                    actions.extend(["start", "start", "pause", "complete"])
                if done:
                    actions.append("restore")
                action = rng.choice(actions)
                seen.add(action)
                if action.startswith("parent_"):
                    self.service.change(tid, action[7:])
                elif action == "add":
                    self.change(task, action, title="新增")
                elif action == "reorder":
                    order = [s["subtask_id"] for s in subs]
                    rng.shuffle(order)
                    result = self.change(task, action, order=order)
                    self.assertEqual([s["subtask_id"] for s in result["subtasks"]], order)
                else:
                    pool = done if action == "restore" else subs if action in ("delete", "edit") else pending
                    sid = rng.choice(pool)["subtask_id"]
                    self.change(task, action, sid, **({"title": "修改"} if action == "edit" else {}))
            with self.store._connect() as db:
                running = 0
                for parent in db.execute("SELECT task_uuid,status,decision FROM tasks"):
                    items = timer.list_subtasks(db, parent[0])
                    self.assertEqual([s["position"] for s in items], list(range(len(items))))
                    for s in items:
                        self.assertGreaterEqual(s["elapsed_seconds"], 0)
                        if s["started_at"]:
                            running += 1
                            self.assertFalse(s["done"])
                            self.assertNotIn(parent[1], ("done", "cancelled"))
                            self.assertNotEqual(parent[2], "ignored")
                self.assertLessEqual(running, 1)
        self.assertEqual(len(seen), 10)

    def test_offscreen_focus_and_list(self):
        from PySide6.QtCore import QRect
        from PySide6.QtWidgets import QApplication, QPushButton
        from bridge.desktop_todo_app import FloatingMiniWidget

        app = QApplication.instance() or QApplication([])
        self.assertEqual(app.platformName(), "offscreen")
        window = FloatingMiniWidget(self.store)
        self.addCleanup(window.close)
        window.show()
        app.processEvents()
        self.assertTrue(window.focus_mode)
        window._mode_btn.click()
        window._add_input.setText("明晚8点 交作业 /5m 校对")
        window._add_input.returnPressed.emit()
        app.processEvents()
        self.assertFalse(window.focus_mode)
        reopened = FloatingMiniWidget(self.store)
        self.addCleanup(reopened.close)
        self.assertFalse(reopened.focus_mode)
        card = window._list_lay.itemAt(0).widget()
        next(b for b in card.findChildren(QPushButton) if b.text() == "⏱").click()
        panel = window.focus_panel
        self.assertTrue(window.focus_mode)
        self.assertEqual(panel.task["title"], "交作业")
        panel.expand.click()
        panel.budgets[45].click()
        panel.input.setText("排版")
        panel.add_btn.click()
        self.assertEqual(panel.task["subtasks"][1]["duration_seconds"], 2700)
        panel.down.click()
        self.assertEqual(panel.current["title"], "排版")
        panel.up.click()
        panel.start_btn.click()
        seq = self.version()
        window.toggle_focus()
        window.hide()
        with patch.object(self.store, "_connect", side_effect=AssertionError("计时刷新不应连接数据库")) as connect:
            panel.timer.timeout.emit()
            connect.assert_not_called()
        self.assertTrue(self.get("timer/state")["running"])
        self.assertEqual(seq, self.version())
        window.toggle_focus()
        panel.start_btn.click()
        self.assertIsNone(self.get("timer/state")["running"])
        panel.complete_btn.click()
        self.assertEqual(panel.current["title"], "排版")
        panel.choices.setCurrentIndex(0)
        panel.delete.click()
        self.assertEqual(len(panel.task["subtasks"]), 1)
        with patch("bridge.agent_bridge.open_path") as launch:
            panel.workspace_btn.click()
            launch.assert_called_once()
        window.ensure_inside_screen(QRect(-1920, 0, 1920, 1080))
        self.assertLess(window.x(), 0)
        with patch.object(QApplication, "beep") as beep:
            panel.check_crossings({"old": -3, "new": 1})
            panel.check_crossings({"old": -4, "new": 0})
            beep.assert_not_called()
            with patch.object(QApplication, "platformName", return_value="mock"):
                panel.check_crossings({"past": -1, "future": 1})
                beep.assert_not_called()
                for value in (0, -1, 2, -1):
                    panel.check_crossings({"past": -2, "future": value})
                beep.assert_called_once_with()
