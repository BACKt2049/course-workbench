"""Recent WeChat scheduling. No live messages, network or desktop profile."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from bridge import auto_todo_worker, extraction, ingestion, patrol, providers
from bridge.storage import InboxStore


class RecentQueue(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = InboxStore(self.root / "queue.db")
        self.s = self.store.service
        self.now = datetime.now().astimezone().replace(microsecond=0)
        self.settings = dict(backend="ollama", model="fixture", base_url="http://localhost")
        with self.s.transaction() as db:
            providers.configure(db, "wechat", dict(account_key="test", mode="all"), 0)
        self.sid = self.source("demo")

    def source(self, name, **policy):
        with self.s.transaction() as db:
            sid = ingestion.register(db, "wechat", "test", name + "@chatroom", name)
            if policy:
                ingestion.configure(db, sid, policy, 1)
            return sid

    def msg(self, i, text, age=0, own=False, **extra):
        return dict(seq=i, time=(self.now - timedelta(seconds=age)).isoformat(), text=text,
                    sender="本人" if own else "老师", isSelf=own, **extra)

    def stage(self, sid, *messages):
        with self.s.transaction() as db:
            ingestion.stage(db, sid, messages)

    def run_queue(self, invoke=lambda p: [], **kwargs):
        return extraction.run_queue(self.store, {"account_key": "test"}, self.settings, invoke, None, **kwargs)

    def test_self_then_private_then_busy_focus_group(self):
        with self.s.transaction() as db:
            private = ingestion.register(db, "wechat", "test", "wxid_demo", "private")
        busy = self.source("busy", priority="focus", batch_size=1)
        self.stage(busy, *(self.msg(i, "请提交群聊作业", i) for i in range(1, 30)))
        self.stage(private, self.msg(31, "请提交私聊报告", 1200))
        self.stage(self.sid, self.msg(32, "请准备讨论材料", 3601),
                   self.msg(33, "我明天提交自己的材料", 3600, own=True))
        model = Mock(return_value=[])
        self.run_queue(model, budget=3)
        calls = [call.args[0] for call in model.call_args_list]
        self.assertEqual(len(calls), 3)
        self.assertIn("自己的材料", calls[0])
        self.assertIn("讨论材料", calls[0])
        self.assertIn("私聊报告", calls[1])
        self.assertIn("群聊作业", calls[2])

    def test_day_private_beats_day_group_but_not_fresh_group(self):
        with self.s.transaction() as db:
            private = ingestion.register(db, "wechat", "test", "wxid_demo", "private")
        self.stage(self.source("busy", priority="focus"), self.msg(1, "请提交旧群报告", 14400))
        self.stage(private, self.msg(2, "请提交旧私聊报告", 18000))
        self.stage(self.sid, self.msg(3, "请提交新群报告", 10))
        model = Mock(return_value=[])
        self.run_queue(model, budget=2)
        self.assertIn("新群报告", model.call_args_list[0].args[0])
        self.assertIn("旧私聊报告", model.call_args_list[1].args[0])

    def test_three_hour_priority_beats_older_focus_and_counts_nested_windows(self):
        focus = self.source("priority", priority="focus", batch_size=1)
        self.stage(focus, self.msg(1, "请提交过窗报告", 10801))
        self.stage(self.sid, self.msg(2, "请提交窗口边界报告", 10800))
        model = Mock(return_value=[])
        with patch("bridge.extraction.time.time", return_value=self.now.timestamp()):
            before = self.run_queue(model, budget=0)
            first = self.run_queue(model, budget=1)
        self.assertEqual((before["priority_pending"], before["recent_pending"]), (1, 2))
        self.assertEqual((first["priority_pending"], first["recent_pending"]), (0, 1))
        model.assert_called_once()
        self.assertIn("窗口边界报告", model.call_args.args[0])

    def test_auto_and_manual_rescan_pick_up_late_messages_once_inside_consent(self):
        now = int(self.now.timestamp())
        status = {"selfWxid": "synthetic"}
        account = providers.wechat_account(status)
        talker = "late@chatroom"
        with patch("bridge.providers.time.time", return_value=now - 9 * 3600), self.s.transaction() as db:
            providers.configure(db, "wechat", dict(account_key=account, mode="selected",
                                conversations=[dict(talker=talker)]), 0)
            db.execute("UPDATE sources SET fetch_ts=? WHERE talker=?", (now - 30, talker))
        client = Mock()
        client.get_status.return_value = status
        client.get_messages.return_value = [
            self.msg(1, "今日任务\n1.完成素描练习", 2 * 3600, own=True),
            self.msg(2, "今日任务\n1.整理音乐资料", 5 * 3600, own=True),
            self.msg(3, "今日任务\n1.打印旧笔记", 10 * 3600, own=True),
        ]
        config = dict(backend="rules", model="fixture", runtime_dir=str(self.root))
        with patch("bridge.wechat_live.auto_configure_installed", return_value=False), \
                patch("bridge.auto_todo_worker._is_wechat_cli_fresh", return_value=(True, True)), \
                patch("bridge.hourly_todo_runner.open_wechat_reader", return_value=client), \
                patch("bridge.hourly_todo_runner.ensure_data_dirs"), \
                patch("bridge.auto_todo_worker._write_runtime_patrol_record"), \
                patch("bridge.category_ai.classify_pending_quiet", return_value=None), \
                patch("bridge.ingestion.time.time", return_value=now):
            for requested, expected_start, saved in ((0, 3, 1), (3, 3, 0), (1, 3, 0), (12, 9, 1)):
                report = auto_todo_worker.run_single_cycle(
                    config, store=self.store, force_refresh=requested == 3, lookback_hours=requested,
                    ignore_quiet_hours=True, watermarks_path=self.root / "wm", pending_path=self.root / "pend",
                )
                self.assertTrue(report["fetch_ok"], report)
                self.assertEqual(client.get_messages.call_args.kwargs["start_time"], now - expected_start * 3600)
                self.assertEqual((report["saved"], report["added_count"]), (saved, saved))
                self.assertIn("近 3 小时待处理 0 条", report["summary"])
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM source_events").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT fetch_ts FROM sources WHERE talker=?", (talker,)).fetchone()[0], now - 30)

    def test_backlog_same_chat_and_focus_elsewhere(self):
        noisy = self.source("big", priority="focus")
        self.stage(noisy, *(self.msg(i, "请提交旧练习", 3 * 86400 + i) for i in range(1, 1001)))
        self.stage(self.sid, self.msg(1, "请提交同群旧作业", 2 * 86400), self.msg(2, "请提交最新设计报告"))
        model = Mock(return_value=[])
        report = self.run_queue(model, budget=1)
        model.assert_called_once()
        self.assertIn("最新设计报告", model.call_args.args[0])
        self.assertEqual((report["recent_pending"], report["pending"]), (0, 1001))
        self.assertTrue(report["budget_stopped"])

    def test_same_hour_failure_does_not_block_next_message(self):
        self.stage(self.sid, self.msg(1, "请提交较早的旧报告", 200))
        result = self.run_queue(Mock(side_effect=TimeoutError))
        self.assertEqual((result["recent_failed"], result["recent_pending"]), (1, 1))
        self.stage(self.sid, self.msg(2, "请提交新课程记录"))
        model = Mock(return_value=[])
        second = self.run_queue(model, budget=1)
        self.assertIn("新课程记录", model.call_args.args[0])
        self.assertEqual((second["recent_failed"], second["recent_pending"]), (1, 1))
        self.assertEqual(self.run_queue()["pending"], 0)

    def test_blocked_model_leaves_other_messages_and_recent_attempts_intact(self):
        self.stage(self.sid, self.msg(1, "请提交新报告"))
        self.stage(self.source("peer"), self.msg(1, "请提交另一份作业"))
        for code in (401, 402, 403, 429, 429, 429):
            blocked = Mock(side_effect=HTTPError("https://example.invalid/?key=canary", code, "canary", {}, None))
            report = self.run_queue(blocked)
            blocked.assert_called_once()
            self.assertTrue(report["model_blocked"])
            self.assertEqual(report["llm_errors"][0]["error"], f"HTTP {code}")
            self.assertNotIn("canary", str(report))
            self.assertEqual((report["recent_pending"], report["dead_letter_count"]), (2, 0))
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT sum(attempts) FROM extraction_runs").fetchone()[0], 0)
        self.assertEqual(self.run_queue()["recent_pending"], 0)

    def test_mixed_plan_survives_outage_and_preserves_manual_schedule(self):
        sid = self.source("plan", priority="focus")
        tomorrow = (self.now + timedelta(days=1)).date().isoformat()
        manual, _ = self.s.create(title="完成数学作业", source_platform="manual", deadline=tomorrow)
        plan = self.now.strftime("%m.%d") + "\n1.完成数学作业\n2.整理生物笔记\n3.准备课程展示\n4.复习英语单词"
        self.stage(sid, self.msg(1, "请提交本周考核表"), self.msg(2, plan, own=True))
        broken = Mock(side_effect=TimeoutError)
        result = self.run_queue(broken)
        self.assertEqual([t["title"] for t in result["added_tasks"]], ["整理生物笔记", "准备课程展示", "复习英语单词"])
        self.assertEqual((result["recent_pending"], result["recent_failed"]), (1, 1))
        self.assertEqual(self.s.get(manual.id).deadline, tomorrow)
        self.assertNotIn("完成数学作业", broken.call_args.args[0])
        with self.store._connect() as db:
            receipt = db.execute("SELECT output FROM extraction_runs WHERE state='done'").fetchone()
            self.assertEqual(json.loads(receipt[0])["manual_matches"], {"0": manual.id})
        self.assertEqual(self.run_queue()["added_count"], 0)

    def test_single_failed_list_reuses_receipt_offline(self):
        sid = self.source("retry", priority="focus")
        plan = self.now.strftime("%m.%d") + "\n1.完成数学作业\n2.复习生物单词"
        self.stage(sid, self.msg(1, plan, own=True))
        # Emulate a single-message failure from the previous parser.
        with patch("bridge.extraction.extract", side_effect=TimeoutError):
            self.assertEqual(self.run_queue()["recent_failed"], 1)
        self.stage(self.sid, self.msg(2, "请提交旅游报告"))
        report = self.run_queue(self.fail, budget=1)
        self.assertEqual((report["added_count"], report["recent_pending"], report["recent_failed"]), (2, 1, 0))
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM extraction_runs").fetchone()[0], 1)

    def test_recent_result_resumes_without_repeating_model_call(self):
        titles = ["完成语文作文", "复习地理教材", "整理化学笔记", "准备体育测验"]
        self.stage(self.sid, self.msg(1, "请大家完成以下任务，" + "，".join(titles)))
        model = Mock(return_value=[dict(title=t, message_id="r1", quote=t) for t in titles])
        first = self.run_queue(model)
        self.assertEqual((first["added_count"], first["remaining_items"], first["recent_pending"]), (3, 1, 1))
        self.assertTrue(first["budget_stopped"])
        second = self.run_queue(model)
        self.assertEqual([t["title"] for t in second["added_tasks"]], titles[3:])
        self.assertEqual((second["remaining_items"], second["pending"]), (0, 0))
        model.assert_called_once()

    def test_recent_cap_does_not_consume_next_block(self):
        sid = self.source("limit", batch_size=1)
        titles = ["背诵英语课文", "整理物理笔记", "复习数学作业", "准备化学测验"]
        self.stage(sid, *(self.msg(i, "请" + title + "，本周截止") for i, title in enumerate(titles, 1)))
        def invoke(prompt):
            return [dict(title=next(t for t in titles if "请" + t in prompt), message_id="r1")]
        first = self.run_queue(invoke)
        self.assertEqual((first["added_count"], first["recent_pending"]), (3, 1))
        self.assertEqual(self.run_queue(invoke)["added_tasks"][0]["title"], titles[-1])

    def test_ready_result_remains_protected_after_rolling_window(self):
        titles = ["背诵英语课文", "整理物理笔记", "复习数学作业", "准备化学测验",
                  "核对出席名单", "填写选课申请", "编写运动计划"]
        self.stage(self.sid, self.msg(1, "请完成以下任务，本周截止，" + "，".join(titles)))
        model = Mock(return_value=[dict(title=t, message_id="r1", quote=t) for t in titles])
        first = self.run_queue(model)
        with patch("bridge.extraction.time.time", return_value=self.now.timestamp() + 90000):
            second = self.run_queue(model)
            last = self.run_queue(model)
        self.assertEqual([r["remaining_items"] for r in (first, second, last)], [4, 1, 0])
        self.assertEqual([t["title"] for r in (first, second, last) for t in r["added_tasks"]], titles)
        model.assert_called_once()

    def test_cancellation_without_reply_id_keeps_prior_request(self):
        self.stage(self.sid, self.msg(1, "请你准备课程报告，明天截止", 6 * 3600),
                   self.msg(2, "课程报告取消了，不用准备了", 120))
        def model(prompt):
            return [dict(title="课程报告", message_id="r1")] if "请你准备" in prompt else []
        def check(prompt, tasks):
            self.assertIn("取消了", prompt)
            return [dict(id=tasks[0]["id"], action="cancel", reason="课程报告取消了")]
        result = extraction.run_queue(self.store, {"account_key": "test"}, self.settings, model, check)
        self.assertFalse(result["llm_errors"])
        self.assertEqual(self.s.get(result["added_tasks"][0]["id"]).status, "cancelled")

    def test_clock_offsets_focus_and_history_share(self):
        sid = self.source("strong", priority="focus", batch_size=1)
        self.stage(sid, self.msg(1, "请整理上周材料", 2 * 86400),
                   self.msg(2, "请报告早间结果", 5 * 3600),
                   *(self.msg(i, f"请提交重点报告{i}") for i in range(3, 10)))
        self.stage(self.sid, dict(self.msg(1, "请参加讨论并提交总结"),
                                  time=self.now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")))
        model = Mock(return_value=[])
        result = self.run_queue(model, budget=5)
        prompts = [call.args[0] for call in model.call_args_list]
        for expected, prompt in zip(("重点报告3", "参加讨论", "重点报告4", "早间结果", "上周材料"), prompts, strict=True):
            self.assertIn(expected, prompt)
        self.assertEqual(result["recent_pending"], 5)

    def test_backfill_cannot_supplement_or_complete_a_newer_task(self):
        self.stage(self.sid, self.msg(1, "请准备文献笔记，本周截止"))
        task, = self.run_queue(lambda _: [dict(title="准备文献笔记", message_id="r1", detail="新要求")])["added_tasks"]
        self.stage(self.sid, self.msg(2, "补充文献笔记要求，截止延到周三", 3 * 86400))
        old = self.run_queue(lambda _: [dict(title=task["title"], supplement_id=task["id"], message_id="r1",
                                             detail="过时的要求")])
        self.assertFalse(old["llm_errors"])
        self.assertEqual(self.s.get(task["id"]).detail, "新要求")
        with self.s.transaction() as db:
            eid, body = db.execute("SELECT event_id,body FROM source_events WHERE external_id='2'").fetchone()
            answer = dict(id=task["id"], action="complete", reason="任务已完成", evidence=[eid, body])
            self.assertIsNone(extraction.resolve_status(self.s, db, answer, self.sid))
        self.assertEqual(self.s.get(task["id"]).status, "todo")
        self.assertEqual(len(self.s.related(task["id"], "evidence")), 1)

    def test_patrol_reports_only_recent_active_account_without_text(self):
        with self.s.transaction() as db:
            providers.configure(db, "wechat", dict(account_key="other", mode="all"), 0)
            other = ingestion.register(db, "wechat", "other", "other", "other")
        self.stage(other, self.msg(1, "请提交其他账号作业"))
        self.stage(self.sid, self.msg(2, "请提交非公开班级作业"))
        report = patrol.run(dict(llm_provider="ollama"), self.store, dict(ok=True, account_key="test"),
                            Mock(side_effect=TimeoutError), None, self.root / "wm", self.root / "pend")
        self.assertEqual((report["recent_pending"], report["recent_failed"]), (1, 1))
        self.assertEqual(report["pending"], 1)
        self.assertIn("近 24 小时待处理 1 条", report["summary"])
        self.assertNotIn("作业", report["summary"])
