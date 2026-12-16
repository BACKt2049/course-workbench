"""Offline fixtures for the campus adapters, state machine and paired-device boundary."""

import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import Mock, patch

from bridge import ingestion, extraction
from bridge.campus import model, legacy, connections, platforms, tju_courses, tju_exams, zhs_progress
from bridge.campus.submission import submission
from bridge.storage import InboxStore
from bridge.task_api import TaskAPI
from bridge.task_service import Conflict, today_group, uid
from bridge.task_workspace import TaskContextBuilder
from bridge.task_time import reminder_time

SLOT = dict(
    name="高等数学",
    teacher="教师甲",
    weekday=1,
    room="A202",
    start="08:30",
    end="10:05",
    weeks="1-8,10-16",
    parity="单周",
    id="lesson-a",
    src="tju",
)
REF = dict(provider="zhs", accountKey="a", courseId="a01", homeworkId="123", kind="homework")
WORK = dict(
    title="整理实验数据", courseName="高等数学", due="2027-03-03 15:00", sourceRef=REF, src="zhs", id="test1"
)
EXAM = dict(
    courseName="代数", courseId="201", time="2027-03-01 15:00", type="期中考试", place="B203", seat="18A"
)
BASE = "/api/v1/campus/"


class Campus(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = InboxStore(self.root / "test.db")
        self.s = self.store.service
        self.api = TaskAPI(self.store, local=True)
        self.phone = TaskAPI(self.store)

    def pull(self, **data):
        with self.s.transaction() as db:
            return model.apply_snapshot(
                self.s, db, data, "tju" if data.get("courses") or data.get("exams") else "zhs", "a"
            )

    def post(self, key, **data):
        return self.api.request("POST", BASE + key, data, uid())

    def get(self):
        return self.api.request("GET", BASE + "overview?from=2027-03-01&to=2027-03-07")

    def test_v1_migration_and_reopen(self):
        task, _ = self.s.create(title="旧任务")
        with self.s.transaction() as db:
            for table in (
                "campus_settings",
                "course_slots",
                "course_progress",
                "course_sync",
                "course_materials",
                "course_reviews",
            ):
                db.execute("DROP TABLE " + table)
            db.execute("DELETE FROM migrations WHERE version>=2")
            db.execute("PRAGMA user_version=1")
        for _ in range(2):
            upgraded = InboxStore(self.store.db_path)
            self.assertEqual(upgraded.service.get(task.id), task)
            with upgraded._connect() as db:
                self.assertEqual(db.execute("pragma user_version").fetchone()[0], 5)
                self.assertFalse(db.execute("pragma foreign_key_check").fetchall())
        files = list((self.root / "backups").glob("*-v1-*.db"))
        self.assertEqual(len(files), 1)
        backup = sqlite3.connect(files[0])
        try:
            self.assertEqual(backup.execute("pragma user_version").fetchone()[0], 1)
        finally:
            backup.close()

    def test_teaching_weeks_conflict_and_rollover(self):
        second = dict(SLOT, name="另一节", start="09:30", end="10:15", id="b", parity="每周")
        even = dict(SLOT, id="c", weekday=3, parity="双周")
        self.pull(termStart="2027-03-03", courses=[SLOT, second, even])
        result = self.get()
        self.assertEqual(result["termStart"], "2027-03-01")
        self.assertEqual(len(result["events"]), 2)
        self.assertTrue(all(e["conflict"] for e in result["events"]))
        self.assertFalse(self.store.list_tasks())
        with self.store._connect() as db:
            current = model.summary(db, instant=datetime(2027, 3, 1, 9))
        self.assertEqual(current["current"]["name"], SLOT["name"])
        self.assertEqual(current["next"]["name"], "另一节")
        self.assertEqual(current["week"], 1)
        values = model.occur(result["slots"], result["termStart"], date(2027, 3, 8), date(2027, 3, 14))
        self.assertEqual([e["weekday"] for e in values], [1, 3])
        self.assertFalse(model.occur(result["slots"], "2027-03-01", date(2027, 4, 26), date(2027, 5, 2)))
        with self.assertRaises(ValueError):
            model.weeks("2-1")
        with self.assertRaises(ValueError):
            self.api.request("GET", BASE + "overview?from=2026-10-01&to=2027-03-01")

    def test_overrides_and_provider_failure(self):
        self.pull(courses=[SLOT])
        old = self.get()
        edited = dict(old["slots"][0], room="本地教室")
        self.post("slot", expected_revision=old["revision"], **edited)
        with self.assertRaises(Conflict):
            self.post("slot", expected_revision=old["revision"], **edited)
        self.pull(courses=[dict(SLOT, teacher="新教师", room="新教室")], complete=True)
        self.pull(courses=[], complete=True)
        row = self.get()["slots"][0]
        self.assertEqual((row["room"], row["teacher"]), ("本地教室", "新教师"))
        with self.assertRaises(ValueError):
            self.pull(courses=[dict(SLOT, end="07:10")], complete=True)
        self.assertEqual(self.get()["slots"], [row])
        self.post("slot", expected_revision=self.get()["revision"], slot_id=row["slot_id"], remove=True)
        self.pull(courses=[SLOT])
        self.assertFalse(self.get()["slots"])

    def test_status_observation_respects_manual_edits(self):
        self.pull(ddl=[WORK])
        t = self.store.list_tasks()[0]
        self.s.change(t.id, "edit", dict(title="手动改名"))
        done = dict(WORK, due="2027-03-06 13:00", submissionStatus="graded")
        self.pull(ddl=[done])
        self.assertEqual(self.s.get(t.id).status, "done")
        self.pull(ddl=[dict(done, submissionStatus="unknown")])
        self.assertEqual(self.s.get(t.id).submission_status, "graded")
        self.pull(ddl=[dict(WORK, submissionStatus="returned")])
        self.assertEqual(self.s.get(t.id).status, "todo")
        self.s.change(t.id, "complete")
        self.pull(ddl=[done])
        self.pull(ddl=[dict(done, submissionStatus="withdrawn")])
        after = self.s.get(t.id)
        self.assertEqual((after.title, after.status, after.deadline), ("手动改名", "done", done["due"]))
        self.pull(ddl=[dict(done, submissionStatus="withdrawn")])
        self.assertEqual(self.s.get(t.id).revision, after.revision)

    def test_work_delivery_and_platform_observation_are_independent(self):
        self.pull(ddl=[WORK])
        task = self.s.change(self.store.list_tasks()[0].id, "complete")
        self.assertEqual(self.get()["courseTasks"][0]["delivery_status"], "pending")
        route = f"/api/v1/tasks/{task.id}/deliveries"
        self.api.request("POST", route, dict(expected_revision=task.revision, action="confirm"), uid())
        event = self.api.request("GET", route)["deliveries"][0]
        self.pull(ddl=[dict(WORK, submissionStatus="returned")])
        task = self.s.get(task.id)
        self.assertEqual((task.status, task.delivery_status, task.submission_status),
                         ("done", "confirmed", "returned"))
        self.api.request("POST", route, dict(expected_revision=task.revision, action="undo", id=event["id"]), uid())
        self.pull(ddl=[dict(WORK, submissionStatus="graded")])
        task = self.s.get(task.id)
        self.assertEqual((task.status, task.delivery_status, task.submission_status),
                         ("done", "pending", "graded"))

    def test_quiz_and_unverified_refs(self):
        ref = platforms.course_identity("a", dict(courseId="a01", id="123", typeName="测验"))
        self.assertEqual(ref["kind"], "quiz")
        stats = self.pull(
            ddl=[
                WORK,
                dict(WORK, sourceRef=ref),
                dict(WORK, sourceRef=dict(REF, accountKey="b")),
                dict(WORK, sourceRef={}),
            ]
        )
        self.assertEqual((stats["added"], stats["review"]), (4, 1))
        review = next(t for t in self.get()["courseTasks"] if t["review"])
        self.assertEqual(review["decision"], "candidate")
        self.post("review", task=review["task_uuid"], expected_revision=self.get()["revision"])
        self.assertFalse(any(t["review"] for t in self.get()["courseTasks"]))

    def test_exam_reschedule_and_timezone(self):
        self.assertEqual(model.normalize_time("2027-02-28T21:00:00Z"), "2027-03-01 05:00")
        self.pull(exams=[EXAM])
        t = self.store.list_tasks()[0]
        self.assertEqual(t.kind, "exam")
        self.assertEqual(
            reminder_time(t),
            datetime(2027, 3, 1, 15, tzinfo=model.ZONE).astimezone().strftime("%Y-%m-%d %H:%M:%S"),
        )
        with patch("bridge.campus.model.clock", return_value=datetime(2027, 3, 1, 9)):
            self.assertEqual(today_group(t), "今天开始")
            self.assertEqual(self.get()["exam"]["task_uuid"], t.task_uuid)
            self.pull(exams=[dict(EXAM, time="2027-03-04 13:00", place="另一教室")])
            self.assertEqual(self.get()["exam"]["at"], "2027-03-04 13:00")
        self.assertEqual(len(self.s.related(t.id, "reminders")), 1)
        self.assertEqual(len(self.store.list_tasks()), 1)

    def test_three_sittings_same_course_sync_reorder_and_reschedule(self):
        exams = [dict(EXAM, time=f"2027-03-0{i} 15:00", batch="同一批") for i in (1, 2, 3)]
        # A single pre-upgrade row must keep its UUID after re-sync.
        self.pull(exams=[exams[2]])
        old = self.get()["courseTasks"][0]["task_uuid"]
        self.assertEqual(self.pull(exams=exams + [exams[0]])["exams"], 3)
        index = {t["starts_at"]: t["task_uuid"] for t in self.get()["courseTasks"]}
        self.assertEqual(len(index), 3)
        self.assertEqual(index[exams[2]["time"]], old)
        self.assertEqual(self.pull(exams=exams[::-1])["unchanged"], 3)
        self.pull(exams=[exams[1]])
        self.assertEqual(len(self.get()["courseTasks"]), 3)
        exams[1] = dict(exams[1], time="2027-03-05 10:00", place="B211")
        self.pull(exams=exams)
        after = self.get()["courseTasks"]
        self.assertEqual(len(after), 3)
        self.assertEqual(after[-1]["task_uuid"], index["2027-03-02 15:00"])
        self.assertEqual(after[-1]["place"], "B211")

    def test_manual_exam_survives_sync_edit_and_mobile_redaction(self):
        school = [dict(EXAM, courseId=str(i), courseName=f"课程{i}") for i in (1, 2, 3)]
        self.pull(exams=school)
        body = dict(title="课程1 · 期中考试", course="课程1", date="2027-03-01", time="15:00",
                    place="B203", seat="座位样例", notes="仅个人可见", expected_revision=0)
        key = uid()
        result = self.api.request("POST", BASE+"exam", body, key)
        self.assertEqual(self.api.request("POST", BASE+"exam", body, key), result)
        ref = result["task_uuid"]
        task = self.s.get(ref)
        self.assertEqual((task.kind, task.timezone, task.deadline), ("exam", "Asia/Shanghai", ""))
        self.assertEqual(len(self.s.related(ref, "reminders")), 1)
        self.assertEqual(self.api.request("GET", "/api/v1/tasks/"+ref)["task"]["roles"], ["student"])
        self.pull(exams=school)
        self.assertEqual(len(self.get()["courseTasks"]), 4)
        with self.assertRaises(PermissionError):
            self.phone.request("POST", BASE+"exam", body, uid())
        for endpoint in [BASE+"overview", "/api/v1/tasks"]:
            summary = str(self.phone.request("GET", endpoint))
            self.assertNotIn("座位样例", summary)
            self.assertNotIn("仅个人可见", summary)
        edit = dict(body, task_uuid=ref, expected_revision=task.revision, place="新考场", time="")
        self.post("exam", **edit)
        with self.assertRaises(Conflict):
            self.post("exam", **edit)
        self.assertFalse(self.s.related(ref, "reminders"))
        self.pull(exams=school)
        item = next(t for t in self.get()["courseTasks"] if t["task_uuid"] == ref)
        self.assertEqual((item["place"], item["starts_at"], item["seat"]), ("新考场", "2027-03-01", "座位样例"))
        self.assertIn("starts_at", self.s.get(ref).manual_fields)
        other = next(t for t in self.get()["courseTasks"] if t["provider"] == "tju")
        with self.assertRaises(ValueError):
            self.post("exam", **dict(edit, task_uuid=other["task_uuid"], expected_revision=other["revision"]))
        self.s.change(ref, "cancel", expected=item["revision"])
        self.assertEqual(len(self.get()["courseTasks"]), 3)
        self.assertEqual(self.get()["archivedExams"], 1)
        self.s.change(ref, "restore", expected=self.s.get(ref).revision)
        self.assertEqual(len(self.get()["courseTasks"]), 4)
        self.assertEqual(self.get()["archivedExams"], 0)

    def test_manual_exam_inputs_and_date_only(self):
        body = dict(title="期末考试", date="2027-03-01", expected_revision=0)
        for invalid in ({"date": ""}, {"date": "2027-02-29"}, {"time": "25:61"}, {"time": "1"},
                        {"title": " "}, {"seat": 99}, {"provider": "tju"}, {"place": "a"*181}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.post("exam", **dict(body, **invalid))
        self.assertEqual(self.get()["courseTasks"], [])
        ref = self.post("exam", **body)["task_uuid"]
        with patch("bridge.campus.model.clock", return_value=datetime(2027, 3, 1, 18)):
            self.assertEqual(self.get()["exam"]["task_uuid"], ref)
            self.assertEqual(today_group(self.s.get(ref)), "今天开始")
        self.assertEqual(self.s.related(ref, "reminders"), [])

    def test_wechat_suggestions_require_explicit_merge(self):
        with self.s.transaction() as db:
            sid = ingestion.register(db, "wechat", "test", "chat", "高等数学")
            ingestion.stage(
                db, sid, [dict(text="今日任务：整理实验数据", is_self=True, seq=1, time="2026-12-11 09:00")]
            )
        extraction.run_queue(self.store, {}, dict(model="offline", backend="rules"), None, None)
        self.pull(ddl=[WORK])
        self.assertEqual(len(self.store.list_tasks()), 2)
        pair = self.get()["matches"][0]
        chat = pair["chat"]
        course = self.s.get(pair["course"])
        args = dict(
            task=course.task_uuid,
            expected_revision=course.revision,
            other=chat["task_uuid"],
            other_revision=chat["revision"],
        )
        with self.assertRaises(Conflict):
            self.post("merge", **dict(args, other_revision=999))
        self.post("merge", **args)
        self.assertEqual(self.s.get(chat["task_uuid"]).decision, "ignored")
        self.assertEqual(len(self.s.related(course.id, "sources")), 2)
        self.assertIn("整理实验数据", self.s.related(course.id, "evidence")[0]["fragment"])
        self.assertFalse(self.get()["matches"])
        self.pull(ddl=[dict(WORK, due="2027-03-08")])
        self.assertEqual(self.s.get(course.id).deadline, "2027-03-08")

    def test_paired_phone_limited_projection(self):
        self.pull(termStart="2027-03-01", courses=[dict(SLOT, note="私有备注")], exams=[EXAM])
        data = self.phone.request("GET", BASE + "overview?from=2027-03-01")
        self.assertTrue(data["events"])
        self.assertNotIn("私有备注", str(data))
        self.assertNotIn("18A", str(data))
        self.assertNotIn("18A", str(self.phone.request("GET", "/api/v1/tasks")))
        for field in ("matches", "attachments", "account", "seat", "chat"):
            self.assertNotIn(field, str(data))
        for endpoint in ("preview", "status"):
            with self.assertRaises(KeyError):
                self.phone.request("GET", BASE + endpoint)
        for endpoint in ("zhs/login", "tju/sync", "import", "slot", "merge", "term"):
            with self.assertRaises(PermissionError):
                self.phone.request("POST", BASE + endpoint, {"expected_revision": 1}, "abc")

    def test_migration_confirmation_replay_and_materials(self):
        data = self.root / "source" / "data"
        (data / "att").mkdir(parents=True)
        original = data / "att" / "file.test"
        original.write_bytes(b"file")
        row = dict(WORK, done=True, attachments=[dict(name="test.pdf", local="att/file.test")])
        src = data / "workspace.json"
        src.write_text(
            json.dumps(
                dict(
                    ddl=[row],
                    settings=dict(termStart="2027-03-01"),
                    courses=[SLOT],
                    progress=[dict(courseName="高等数学", percent=75)],
                )
            )
        )
        with patch.object(legacy, "selected_root", return_value=data.parent):
            preview = self.api.request("GET", BASE + "preview")["preview"]
            self.assertFalse(self.store.list_tasks())
            original.write_bytes(b"new version")
            with self.assertRaises(Conflict):
                self.post("import", expected_revision=1, signature=preview["signature"])
            preview = legacy.preview()
            self.post("import", expected_revision=1, signature=preview["signature"])
            self.assertTrue(
                self.post("import", expected_revision=self.get()["revision"], signature=preview["signature"])[
                    "already"
                ]
            )
            self.assertEqual(len(list((self.root / "backups").glob("before-course-*.db"))), 1)
        result = self.get()
        self.assertEqual(len(result["courseTasks"]), 1)
        task = result["courseTasks"][0]
        self.assertEqual((task["status"], task["attachments"]), ("done", ["test.pdf"]))
        folder, _ = TaskContextBuilder(self.s).export(task["task_uuid"], task["revision"])
        self.assertEqual(next((folder / "attachments").glob("*.pdf")).read_bytes(), b"new version")
        self.assertEqual(original.read_bytes(), b"new version")
        self.assertEqual(result["progress"][0]["percent"], 75)
        row["attachments"][0]["local"] = "att/../../escape"
        src.write_text(json.dumps(dict(ddl=[row])))
        with self.assertRaises((PermissionError, ValueError)):
            legacy.read(data.parent)

    def test_campus_parsers(self):
        html = """<table id="manualArrangeCourseTable"><tbody><tr><td>08:30-09:15</td>
        <td id="TD12_0" rowspan="2" class="infoTitle" title="线性代数 (教师甲);(单1-9 周,B301);大学物理 (教师乙);(双2-10 周,B302)">两门课</td></tr>
        <tr><td>09:20-10:05</td></tr></tbody></table>"""
        rows = tju_courses.parse(html)["items"]
        self.assertEqual(
            [(x["weekday"], x["end"], x["parity"]) for x in rows],
            [(2, "10:05", "单周"), (2, "10:05", "双周")],
        )
        table = """<table><thead><tr><th>课程序号</th><th>课程名称</th><th>考试日期</th><th>考试地点</th><th>考场座位号</th></tr></thead><tbody>
        <tr><td>302</td><td>高等数学</td><td>时间未安排</td><td></td><td></td></tr>
        <tr><td>303</td><td>线性代数</td><td>2027年3月1日 9:30</td><td>A401</td><td>8</td></tr></tbody></table>"""
        exams = tju_exams.parse(table)["items"]
        self.assertEqual(
            [(x["courseId"], x["time"], x["seat"]) for x in exams], [("303", "2027-03-01 09:30", "8")]
        )
        self.assertEqual(
            zhs_progress.parse("<p>共享课 大学物理 教师甲 进度：46%</p>")["items"][0]["percent"], 46
        )
        self.assertEqual(submission({"status": 3})["submissionStatus"], "unknown")
        self.assertEqual(
            submission({"statusName": "已退回", "submitTime": "yesterday"})["submissionStatus"], "returned"
        )

    def test_file_origin_validation(self):
        ctx = Mock()
        for url in (
            "http://file.zhihuishu.com/1",
            "https://file.zhihuishu.com.example.com/1",
            "https://127.0.0.1/",
            "file:///local",
        ):
            with self.assertRaises(platforms.CampusError):
                platforms.download(ctx, url)
        ctx.request.get.assert_not_called()
        reply = ctx.request.get.return_value
        reply.status = 302
        with self.assertRaises(platforms.CampusError):
            platforms.download(ctx, "https://file.zhihuishu.com/demo")
        self.assertEqual(ctx.request.get.call_args.kwargs["max_redirects"], 0)
        reply.dispose.assert_called_once()

    def test_fixture_sync_download_and_repeat(self):
        page = Mock(url=platforms.URL["zhs"])
        page.content.return_value = "<p>共享课 高等数学 教师甲 进度：50%</p>"
        raw = [
            dict(courseId="a01", homeworkId="123", title="作业", courseName="高等数学", deadline="2027-03-04")
        ]
        detail = dict(title="第三次作业", statusName="未提交", content="<p>初始要求</p>")
        full = dict(
            content="<p>请提交计算过程</p>",
            fileList=[
                dict(fileTitle="材料", fileType="pdf", fileId="x", fileUrl="https://file.zhihuishu.com/demo")
            ],
        )
        with (
            patch.object(platforms, "student_id", return_value="student"),
            patch.object(platforms, "zhs_get", side_effect=[raw, detail, full, raw, detail, full]),
            patch.object(platforms, "download", return_value=b"doc") as dl,
        ):
            for _ in range(2):
                account, data = platforms.pull_zhs(page, Mock(), self.s, Mock(), threading.Event())
                with self.s.transaction() as db:
                    model.apply_snapshot(self.s, db, data, "zhs", account)
            dl.assert_called_once()
        item = self.get()["courseTasks"][0]
        self.assertEqual(
            (item["title"], item["deadline"], item["attachments"]), ("第三次作业", "2027-03-04", ["材料.pdf"])
        )
        self.assertEqual(item["submission_status"], "not_submitted")
        self.assertEqual(self.s.get(item["task_uuid"]).detail, "请提交计算过程")

    def wait_idle(self, manager):
        stop = time.monotonic() + 6
        while time.monotonic() < stop:
            if not any(x["busy"] for x in manager.status().values()):
                return
            time.sleep(0.03)
        self.fail("worker did not exit")

    def test_login_sync_expiry_isolated(self):
        manager = connections.sessions(self.s)
        ready, release = threading.Event(), threading.Event()
        state = {"cookies": [{"name": "fixture", "value": "secret-fixture-only"}]}

        def fetch(site, s, existing, notify, cancel):
            self.assertIsNone(existing)
            if site == "tju":
                notify("scan", "请扫码", "fixture")
                ready.set()
                release.wait(timeout=3)
                return "school", dict(courses=[SLOT]), state
            return "a", dict(ddl=[WORK]), state

        with patch.object(platforms, "fetch", side_effect=fetch) as loader:
            manager.startup()
            loader.assert_not_called()
            self.post("tju/login", expected_revision=1)
            self.assertTrue(ready.wait(timeout=3))
            self.assertEqual(manager.status()["tju"]["qr"], "fixture")
            self.assertFalse(self.post("tju/login", expected_revision=1)["started"])
            self.post("zhs/login", expected_revision=1)
            release.set()
            self.wait_idle(manager)
        self.assertEqual(len(self.get()["courseTasks"]), 1)
        self.assertEqual(len(self.get()["slots"]), 1)
        self.assertNotIn("qr", manager.status()["tju"])
        path = connections.session_path(self.s, "zhs")
        self.assertEqual(connections.read_session(path), state)
        if sys.platform == "win32":
            self.assertNotIn(b"secret-fixture-only", path.read_bytes())

        def fail(site, *_):
            if site == "tju":
                raise platforms.LoginRequired()
            raise RuntimeError("never echo secret-fixture-only")

        with patch.object(platforms, "fetch", side_effect=fail) as sync:
            manager.startup()
            self.wait_idle(manager)
            self.assertEqual(sync.call_count, 2)
        result = manager.status()
        self.assertNotIn("secret-fixture-only", str(result))
        self.assertEqual(result["tju"]["state"], "expired")
        self.assertFalse(result["tju"]["connected"])
        self.assertTrue(result["zhs"]["connected"])
        self.assertTrue(result["zhs"]["last_success"])
        self.post("zhs/logout", expected_revision=1)
        self.assertFalse(path.exists())
        self.assertEqual(len(self.get()["courseTasks"]), 1)
        self.assertEqual(len(self.get()["slots"]), 1)

    def test_group_only_when_unambiguous(self):
        self.pull(
            courses=[SLOT],
            ddl=[dict(WORK, courseName="高等数学（A教学班）")],
            progress=[dict(courseName="高等数学-12345", percent=84)],
        )
        self.assertEqual(self.get()["courseTasks"][0]["courseGroup"], "高等数学")
        self.assertEqual(self.get()["progress"][0]["courseGroup"], "高等数学")
        self.pull(courses=[dict(SLOT, id="b", name="高等数学（英语）")])
        self.assertEqual(self.get()["courseTasks"][0]["courseGroup"], "高等数学（A教学班）")
        self.assertEqual(self.store.list_tasks()[0].source_title, "高等数学（A教学班）")

    def test_cancel_pending_login(self):
        manager = connections.sessions(self.s)
        ready = threading.Event()

        def fetch(site, s, existing, notify, cancel):
            notify("scan", "waiting", "volatile")
            ready.set()
            cancel.wait(timeout=3)
            return "school", dict(courses=[SLOT]), {}

        with patch.object(platforms, "fetch", side_effect=fetch):
            self.post("tju/login", expected_revision=1)
            self.assertTrue(ready.wait(timeout=3))
            self.post("tju/cancel", expected_revision=1)
            self.wait_idle(manager)
        self.assertEqual(manager.status()["tju"]["message"], "已取消")
        self.assertFalse(manager.status()["tju"]["connected"])
        self.assertFalse(self.get()["slots"])

    def test_current_term_and_slot_revision_replay(self):
        command = {"expected_revision": 1, "date": "2027-03-03"}
        first = self.api.request("POST", BASE + "term", command, "term")
        self.assertEqual(first, self.api.request("POST", BASE + "term", command, "term"))
        with self.assertRaises(Conflict):
            self.api.request("POST", BASE + "term", dict(command, date="2027-03-04"), "term")
        self.post("slot", expected_revision=first["revision"], **SLOT)
        self.assertEqual(self.get()["events"][0]["provider"], "manual")
        with self.assertRaises(KeyError):
            self.phone.request("GET", "/api/v1/results")
        self.assertEqual(self.api.request("GET", "/api/v1/results")["results"], [])
