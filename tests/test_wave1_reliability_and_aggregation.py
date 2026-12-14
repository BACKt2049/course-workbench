"""Synthetic queue, attachment, legacy HTTP and routine regression cases."""

from datetime import datetime, timedelta
import hashlib
import http.client
import json
from pathlib import Path
import secrets
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from bridge import auto_todo_worker, extraction, hybrid_worker, ingestion, llm_client, patrol, providers, routines
from bridge.mobile_todo_server import create_mobile_server
from bridge.storage import InboxStore
from bridge.task_api import TaskAPI


class WaveOne(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = InboxStore(self.root / "test.db")
        self.s = self.store.service
        self.settings = dict(backend="ollama", model="fixture", base_url="http://localhost")
        with self.s.transaction() as db:
            providers.configure(db, "wechat", dict(account_key="test", mode="all"), 0)
            self.sid = ingestion.register(db, "wechat", "test", "class@chatroom", "模拟班群")

    def stage(self, *rows):
        with self.s.transaction() as db:
            return ingestion.stage(db, self.sid, rows, storage=self.root / "db_storage")

    def run_queue(self, invoke=lambda prompt: [], **kwargs):
        return extraction.run_queue(self.store, {"account_key": "test"}, self.settings, invoke, None, **kwargs)

    def msg(self, seq, text, seconds=0, sender="teacher", file="", own=False):
        stamp = datetime(2026, 1, 5, 9) + timedelta(seconds=seconds)
        row = dict(seq=seq, time=stamp.isoformat(), senderId=sender, sender="同名", isSelf=own, text=text)
        if file:
            path = self.root / "msg" / "file" / stamp.strftime("%Y-%m") / file
            path.parent.mkdir(parents=True, exist_ok=True)
            data = file.encode()
            path.write_bytes(data)
            row["file"] = dict(name=file, size=len(data), md5=hashlib.md5(data).hexdigest())
        return row

    def test_invalid_transport_answers_are_retryable(self):
        seq = 0
        for backend in ("ollama", "local_openai"):
            cfg = dict(self.settings, backend=backend)
            def invoke(prompt):
                return auto_todo_worker._extract_tasks_list(llm_client.chat_json_completion(cfg, "sys", prompt))

            def response(content):
                message = dict(content=content, reasoning_content="{}")
                return dict(message=message, choices=[dict(message=message)])

            for content in ('{"tasks":[{"title":"未完"}', '[{}', "", "无法判断", "{}", '{"tasks":[]}'):
                seq += 1
                self.stage(self.msg(seq, "实验报告截止时间"))
                with self.subTest(backend=backend, content=content), patch.object(
                    llm_client, "post_json", return_value=response(content)
                ) as post:
                    bad = content not in ("{}", '{"tasks":[]}')
                    if bad:
                        with self.assertRaises(ValueError):
                            invoke("test")
                    result = self.run_queue(invoke)
                    self.assertEqual(result["pending"], int(bad))
                    with self.store._connect() as db:
                        self.assertEqual(db.execute("SELECT state FROM source_events ORDER BY rowid DESC").fetchone()[0],
                                         "failed" if bad else "done")
                    if bad:
                        self.assertEqual(result["llm_errors"][0]["error"], "ValueError")
                        post.return_value = response("{}")
                        self.assertEqual(self.run_queue(invoke)["pending"], 0)

    def test_bounded_retry_recovers_or_reports_once_per_batch(self):
        for failures in range(1, 6):
            self.stage(self.msg(failures, "实验报告截止"), self.msg(failures + 10, "提交格式", 1))
            invoke = Mock(side_effect=[ValueError("fixture")] * failures + [[]])
            for i in range(failures):
                report = self.run_queue(invoke)
                self.assertEqual(report["pending"], 2 if i < 4 else 0)
            report = self.run_queue(invoke)
            self.assertEqual((report["pending"], report["dead_letter_count"]), (0, int(failures == 5)))
            self.assertEqual(invoke.call_count, min(5, failures + 1))
        self.assertFalse(ingestion.queued(self.store))
        with self.store._connect() as db:
            self.assertEqual(tuple(db.execute("SELECT state,attempts FROM extraction_runs ORDER BY rowid DESC").fetchone()),
                             ("dead_letter", 5))
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)
        self.stage(self.msg(99, "请提交新作业"))
        result = patrol.run(self.settings, self.store, dict(ok=True, account_key="test"), lambda *_: [],
                            None, self.root / "cursor", self.root / "pending")
        self.assertEqual((result["pending"], result["dead_letter_count"], result["processed_batches"]), (0, 1, 1))
        self.assertIn("死信 1 批", result["log"]["summary"])
        with self.store._connect() as db:
            self.assertEqual(json.loads(db.execute("SELECT report FROM patrols").fetchone()[0])["dead_letter_count"], 1)

    def test_pre_limit_failures_retire_but_partial_receipts_continue(self):
        self.stage(self.msg(1, "提交实验三"))
        self.run_queue(Mock(side_effect=ValueError()))
        with self.s.transaction() as db:
            db.execute("UPDATE extraction_runs SET attempts=17")
            ingestion.configure(db, self.sid, {"batch_size": 1}, 1)
        self.assertFalse(ingestion.queued(self.store))
        self.stage(self.msg(2, "今日任务\n" + "\n".join(f"{i}. 完成实验{i}" for i in range(1, 9)), own=True))
        invoke = Mock(side_effect=AssertionError("不应调用模型"))
        for left in reversed(range(8)):
            result = self.run_queue(invoke, budget=1)
            self.assertEqual((result["dead_letter_count"], result["remaining_items"], result["added_count"]),
                             (1, left, 1))
        invoke.assert_not_called()
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT attempts FROM extraction_runs WHERE state='done'").fetchone()[0], 1)

    def test_bulk_providers_cancel_timeout_and_batch_limit(self):
        for platform in ("qq", "wecom"):
            with self.s.transaction() as db:
                providers.configure(db, platform, dict(account_key="test", mode="all"), 0)
                settings = providers.rule(db, platform, "test")
            rows = [dict(timestamp=1800000000 + 1000 * i, msg_id=i+1, chat_id="class", text="提交实验报告")
                    for i in range(4)]
            meta = dict(account="test", settings=settings)
            with self.subTest(platform=platform), patch.object(
                hybrid_worker, "_selected_window", return_value=(rows, meta, False, {})
            ):
                for options, count, pending in ((dict(cancel_check=lambda: True), 0, 4),
                                                (dict(max_seconds=0), 1, 3), (dict(max_batches=2), 2, 1)):
                    progress = []
                    llm = Mock(return_value={"tasks": []})
                    result = hybrid_worker.run_hybrid_cycle(
                        self.store, sources=[platform], worker_cfg=self.settings,
                        hybrid_cfg={"qq_enabled": True, "wecom_enabled": True},
                        qq_manager=object(), wecom_source=object(), qq_watermarks_path=self.root / "qq",
                        wecom_watermarks_path=self.root / "wecom", on_progress=progress.append, llm_fn=llm, **options
                    )[platform]
                    self.assertTrue(result["ok"], result)
                    self.assertTrue(result["budget_stopped"])
                    self.assertEqual((result["pending"], result["groups_evaluated"], llm.call_count),
                                     (pending, count, count))
                    self.assertEqual(sum("AI 提炼" in step for step in progress), count)

    def test_silence_boundary_does_not_split_followup_or_change_caps(self):
        for gap in (899, 900, 901):
            rows = [self.msg(i, "说明", i) for i in range(19)]
            rows.extend(self.msg(20+i, "补充", 18+gap+i) for i in range(3))
            groups = list(extraction._bounded(rows, 20, lambda m: m["text"]))
            self.assertEqual(list(map(len, groups)), [20, 2] if gap < 900 else [19, 3])
            self.assertEqual(sum(groups, []), rows)
        rows = [{"t": t} for t in ("invalid", "2026-01-01T10:00", "2026-01-02T12:00Z")]
        for size, lengths in ((1, [3]), (1380, [2, 1]), (1381, [1, 1, 1])):
            self.assertEqual(list(map(len, extraction._bounded(rows, 20, lambda m: "x"*size))), lengths)

    def test_group_files_do_not_cross_senders_even_with_bad_model_refs(self):
        self.stage(self.msg(1, "交思想汇报", sender="班长"),
                   self.msg(2, "", 60, "学委", "实验三模板.docx"),
                   self.msg(3, "奖学金截止", 120, "辅导员"))
        result = self.run_queue(lambda _: [
            dict(title="交思想汇报", message_id="r1", message_ids=["r1", "r2"], quote="交思想汇报"),
            dict(title="奖学金", message_id="r3", message_ids=["r2", "r3"], quote="奖学金截止"),
        ])
        self.assertEqual(result["added_count"], 2)
        for task in result["added_tasks"]:
            self.assertEqual(len(self.s.related(task["id"], "evidence")), 1)
            self.assertFalse(self.s.related(task["id"], "attachments"))

    def test_file_windows_known_author_and_intervening_signal(self):
        for i, (delta, sender, own, interrupt, expected) in enumerate((
            (-61, "a", False, False, False), (-60, "a", False, False, True),
            (180, "a", False, False, True), (181, "a", False, False, False),
            (5, "", False, False, False), (5, "", True, False, True), (5, "a", False, True, False),
        )):
            base = i * 3600
            self.stage(self.msg(3*i+1, "实验三提交", base, sender, own=own),
                       self.msg(3*i+2, "", base+delta, sender, f"{i}.docx", own))
            if interrupt:
                self.stage(self.msg(3*i+3, "请提交奖学金申请", base+2, "b"))
            task, = self.run_queue(lambda _: [dict(title="实验三", quote="实验三提交")])["added_tasks"]
            self.assertEqual(bool(self.s.related(task["id"], "attachments")), expected, i)

    def test_file_already_evidence_of_other_task_is_not_inferred(self):
        self.stage(self.msg(1, "实验三文件", file="独立文件.docx"))
        first, = self.run_queue(lambda _: [dict(title="实验三", message_id="r1")])["added_tasks"]
        self.stage(self.msg(2, "提交实验四", 5))
        second, = self.run_queue(lambda _: [dict(title="实验四", message_id="r1")])["added_tasks"]
        self.assertEqual(len(self.s.related(first["id"], "attachments")), 1)
        self.assertFalse(self.s.related(second["id"], "attachments"))

    def test_multi_message_and_supplement_protect_manual_edits(self):
        self.stage(self.msg(1, "请提交实验三"), self.msg(2, "周五截止", 2))
        task, = self.run_queue(lambda _: [dict(title="实验三", message_id="r1", message_ids=["r1", "r2"],
                                               quote="请提交实验三")])["added_tasks"]
        tid = task["id"]
        self.assertEqual(len(self.s.related(tid, "evidence")), 2)
        self.assertTrue(task["deadline"].startswith("2026-01-09"))
        self.stage(self.msg(3, "", 5, file="模板.docx"))
        self.run_queue()
        self.assertEqual([a["name"] for a in self.s.related(tid, "attachments")], ["模板.docx"])
        self.s.change(tid, "edit", dict(deadline="2026-02-23", detail="用户备注"))
        self.stage(self.msg(4, "实验三截止延到周日，补充模板文件", 60*3600),
                   self.msg(5, "", 60*3600+5, file="模板新版.docx"))
        def supplement(prompt):
            self.assertIn(f"supplement_id={tid}", prompt)
            self.assertNotIn("用户备注", prompt)
            self.assertNotIn("2026-02-23", prompt)
            return [dict(title="实验三", supplement_id=tid, message_id="r1", detail="增加分析")]
        report = self.run_queue(supplement)
        self.assertFalse(report["llm_errors"])
        self.assertEqual(report["added_count"], 0)
        current = self.s.get(tid)
        self.assertEqual((current.deadline, current.detail), ("2026-02-23", "用户备注"))
        self.assertEqual(len(self.s.related(tid, "evidence")), 3)
        self.assertEqual({a["name"] for a in self.s.related(tid, "attachments")}, {"模板.docx", "模板新版.docx"})
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM task_events WHERE operation='supplement'").fetchone()[0], 1)

    def test_supplement_updates_only_open_task_and_preserves_other_requests(self):
        self.stage(self.msg(1, "请提交实验三"))
        task, = self.run_queue(lambda _: [dict(title="实验三", message_id="r1", detail="原要求")])["added_tasks"]
        tid = task["id"]
        self.stage(self.msg(2, "实验三截止延到周日，补充要求：增加误差分析。另请报名讲座", 60*3600))
        def update(_):
            return [dict(title="实验三", supplement_id=tid, message_id="r1", detail="增加误差分析")]
        result = self.run_queue(lambda p: update(p) + [
            dict(title="实验三", message_id="r1"), dict(title="报名讲座", message_id="r1", quote="报名讲座"),
        ])
        self.assertEqual([t["title"] for t in result["added_tasks"]], ["报名讲座"])
        current = self.s.get(tid)
        self.assertEqual(current.detail, "原要求\n增加误差分析")
        self.assertTrue(current.deadline.startswith("2026-01-11"), current.deadline)
        self.stage(self.msg(3, "补充要求：附上其他资料", 61*3600))
        def raced(prompt):
            self.s.change(tid, "complete")
            return update(prompt)
        self.assertEqual(self.run_queue(raced)["added_count"], 0)
        self.assertEqual(len(self.s.related(tid, "evidence")), 2)
        self.assertEqual(self.s.get(tid).status, "done")

    def test_supplement_targets_exclude_other_sources_and_inactive_states(self):
        for state in ("candidate", "review", "done", "cancelled", "ignored", "other", "doing"):
            peer = "other" if state == "other" else "class@chatroom"
            task, _ = self.s.create(title=state, source_platform="wechat",
                                    source=("wechat", "test", peer, "message", state), requires_delivery=True)
            with self.s.transaction() as db:
                if state in ("ignored", "candidate"):
                    self.s.update(db, task, "fixture", "fixture", dict(decision=state))
                elif state != "other":
                    saved = self.s.update(db, task, "fixture", "fixture", dict(status=state), {"run_id": "fixture"})
                    self.assertEqual(saved.status, state)
        with self.store._connect() as db:
            self.assertEqual(extraction.model_tasks(db, self.sid, supplements=True), [dict(id=task.id, title="doing")])

    def test_legacy_http_delivery_guard_and_redacted_failure(self):
        value = secrets.token_hex(16)
        server = create_mobile_server(host="127.0.0.1", port=0, token=value, store=self.store)
        thread = threading.Thread(target=server.serve_forever, kwargs=dict(poll_interval=.01), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        def post(route, **fields):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                conn.request("POST", "/api/" + route, json.dumps(fields),
                             {"Content-Type": "application/json", "Authorization": "Bearer " + value})
                response = conn.getresponse()
                return response.status, json.loads(response.read())
            finally:
                conn.close()
        with self.assertLogs(level="WARNING") as logs, patch.object(TaskAPI, "request", side_effect=RuntimeError(value)):
            self.assertEqual(post(f"v1/tasks/{value}?key={value}", body=value)[0], 500)
        self.assertNotIn(value, str(logs.output))
        self.assertIn("POST /api/v1/tasks/* RuntimeError", logs.output[0])
        pending, _ = self.s.create(title="交付", requires_delivery=True)
        for done in (True, True, False):
            status, result = post(f"tasks/{pending.id}/toggle", done=done)
            self.assertEqual((status, result["done"], self.s.get(pending.id).delivery_status), (200, False, "pending"))
        conflict, _ = self.s.create(title="交付冲突", submission_status="returned")
        with self.s.transaction() as db:
            self.s.update(db, conflict, "fixture", "fixture", dict(delivery_status="confirmed", status="done"))
        self.assertEqual(post("tasks/clear-done")[1]["removed"], 0)
        self.assertEqual([self.s.get(t.id).decision for t in (pending, conflict)], ["accepted", "accepted"])

    def test_routine_preview_matches_python(self):
        cases = ["每天喝2杯水", "每周三 14:30 开组会", "工作日 22:00 复盘", "每周一三五跑步",
                 "周三下午2点半开组会", "每个工作日 早晨十二点 读书 ×3", "每天", "", "复盘 C/C++ 与 TCP/IP",
                 "周末 12/18 练习 2组", "每周六、周天 中午1点 看书", "每天喝二十杯水", "周末 24:10 散步"]
        cases.extend(f"每周三和周五 晚上{h}点半 练习 x{n}" for h in range(1, 13) for n in (1, 12, 99))
        source = Path(__file__).resolve().parents[1] / "bridge/tju/routines_ui.js"
        code = source.read_text(encoding="utf-8") + "\nconsole.log(JSON.stringify(" + json.dumps(cases) + ".map(routineUI.parseRoutine)))"
        result = subprocess.run(["node", "-"], input=code, capture_output=True, encoding="utf-8", check=True, timeout=10)
        parsed = json.loads(result.stdout)
        for raw, actual in zip(cases, parsed, strict=True):
            with self.subTest(raw=raw):
                try:
                    expected = routines.parse_routine_text(raw)
                except ValueError:
                    expected = None
                self.assertEqual(actual, expected)

    def test_neon_seam_burst_image_media_secondary_supplement_and_safe_silent_break(self):
        from types import SimpleNamespace

        # 1. _silent_break handles missing/None timestamps on non-dict objects safely
        self.assertFalse(extraction._silent_break(SimpleNamespace(timestamp=None), SimpleNamespace(timestamp=100)))
        self.assertTrue(extraction._silent_break(SimpleNamespace(timestamp=100), SimpleNamespace(timestamp=1000)))

        # 2. Same-sender burst screenshot ($.media.digest, no $.files) auto-links; different sender does NOT
        sid = self.sid
        img_same = "a" * 64
        img_other = "b" * 64
        with self.s.transaction() as db:
            ingestion.stage(db, sid, [
                dict(msg_id="m1", sender="老师", sender_id="wx_teacher", is_self=False,
                     time="2026-12-13 10:00:00", text="请按下面截图要求填写实验三表格"),
                dict(msg_id="m2", sender="老师", sender_id="wx_teacher", is_self=False,
                     time="2026-12-13 10:00:08", text="[图片]", type=3),
                dict(msg_id="m3", sender="同学", sender_id="wx_other", is_self=False,
                     time="2026-12-13 10:00:12", text="[图片]", type=3),
                dict(msg_id="m4", sender="老师", sender_id="wx_teacher", is_self=False,
                     time="2026-12-13 12:00:00", text="补充说明：表格需附误差分析"),
            ])
            e1, e2, e3, e4 = [
                r[0] for r in db.execute(
                    "SELECT event_id FROM source_events WHERE source_id=? ORDER BY sent_at,rowid", (sid,)
                ).fetchall()
            ]
            for eid, dig, name in ((e2, img_same, "截图同人.png"), (e3, img_other, "截图他人.png")):
                row = db.execute("SELECT payload FROM message_info WHERE event_id=?", (eid,)).fetchone()
                data = json.loads(row[0])
                data["media"] = {"kind": "image", "mediaPath": "msg/attach/" + "0" * 32 + "/2026-12/Img/" + "1" * 32,
                                 "name": name, "digest": dig, "status": "ready", "reason": ""}
                db.execute("UPDATE message_info SET payload=? WHERE event_id=?", (json.dumps(data, ensure_ascii=False), eid))
            task, _ = self.s.create(
                db=db, title="填写实验三表格", deadline="2026-12-18",
                source=("wechat", "test", "class@chatroom", "message", "seed-img"),
            )
            extraction.bind(db, task, [(e1, "请按下面截图要求填写实验三表格")], sid)
            from bridge.message_info import link_files

            self.assertEqual(link_files(db, task.task_uuid), 1)
            digests = {r[0] for r in db.execute("SELECT digest FROM attachments WHERE task_id=?", (task.task_uuid,))}
            self.assertEqual(digests, {img_same})

            # 3. _supplement binds secondary refs[1:] even when refs[0] was already bound
            extraction._supplement(
                self.s, db, sid,
                {"supplement_id": task.id, "deadline": "", "detail": "附误差分析"},
                [(e1, "请按下面截图要求填写实验三表格"), (e4, "补充说明：表格需附误差分析")],
            )
            ev_ids = {r[0] for r in db.execute("SELECT event_id FROM evidence WHERE task_id=?", (task.task_uuid,))}
            self.assertIn(e4, ev_ids)
