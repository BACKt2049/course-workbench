"""Local parsing and source isolation for short, dated WeChat plans."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from bridge import extraction, ingestion, providers
from bridge.storage import InboxStore
from bridge.task_api import TaskAPI


ITEMS = ["完成数学作业", "挂上测试程序跑模拟", "完成英语复习", "完成课程分享"]
PLAN = "6.10\n" + "\n".join(f"{i}.{title}" for i, title in enumerate(ITEMS, 1))


def sample(text=PLAN, *, stamp="2026-06-10 12:05:00", **policy):
    message = dict(event_id="fixture", t=stamp, is_self=True, explicit_self=True, sender="我", text=text)
    return dict(
        provider="wechat", talker="study@chatroom", name="测试计划群", is_group=True,
        messages=[message], policy=ingestion.validate_policy({"priority": "focus", **policy}),
    )


class RecentSelfLists(unittest.TestCase):
    def test_daily_actions_without_model_or_deadline(self):
        for header in ("6.10", "06/10", "6月10日", "６．１０："):
            with self.subTest(header=header):
                conv = sample(PLAN.replace("6.10", header))
                msg = conv["messages"][0]
                self.assertTrue(extraction.is_local_self_checklist(conv, msg))
                result = extraction.extract(conv, dict(backend="deepseek"), self.fail, self.fail, [])
                self.assertEqual([item["title"] for item in result["tasks"]], ITEMS)
                self.assertEqual(result["self_checklist_count"], 4)
                self.assertFalse(result["model_used"])
                for item in result["tasks"]:
                    self.assertIs(item["date_list"], True)
                    self.assertEqual(item["scheduled_date"], "2026-06-10")
                    self.assertFalse(item["deadline"])
                    self.assertEqual(item["evidence"], [["fixture", item["title"]]])
                    self.assertNotIn("decision", item)

    def test_explicit_headers_and_checkboxes_keep_existing_semantics(self):
        for text in ("6.10 计划\n1.提交报告\n2.整理笔记", "[ ] 打印材料\n[ ] 整理笔记"):
            items = extraction.classify(sample(text))[0]
            self.assertEqual(len(items), 2)
            self.assertFalse(any("date_list" in item for item in items))

    def test_mixed_completed_items_cross_year_and_policy(self):
        conv = sample("1月1日\n１．已完成作业\n2、打印材料\n3）完成了测试\n4) 整理笔记\n5.提交报告✅",
                      stamp="2026-12-31 21:45:00", auto_list=False)
        items, ordinary, prompt, _ = extraction.classify(conv)
        self.assertFalse(ordinary or prompt)
        self.assertEqual([t["title"] for t in items], ["打印材料", "整理笔记"])
        for item in items:
            self.assertEqual(item["scheduled_date"], "2027-01-01")
            self.assertEqual(item["decision"], "candidate")

    def test_source_clock_and_explicit_deadline(self):
        conv = sample("6.10\n1.明天17:00前提交实验报告\n2.整理笔记", timezone="UTC",
                      stamp="2026-06-11T01:00:00+08:00")
        self.assertTrue(extraction.is_local_self_checklist(conv, conv["messages"][0]))
        result = extraction.extract(conv, dict(backend="ollama"), self.fail, self.fail, [])
        self.assertEqual(result["tasks"][0]["scheduled_date"], "2026-06-10")
        self.assertEqual(result["tasks"][0]["deadline"], "2026-06-11 17:00")
        self.assertFalse(result["tasks"][1]["deadline"])

    def test_clock_only_uses_plan_day_and_action_semantics(self):
        conv = sample("6.11\n1.17:00前提交实验报告\n2.18:00复习英语\n3.19:00参加会议")
        due, study, meeting = extraction.classify(conv)[0]
        self.assertEqual(due["deadline"], "2026-06-11 17:00")
        self.assertEqual(study["scheduled_date"], "2026-06-11")
        self.assertFalse(study["deadline"])
        self.assertEqual(meeting["starts_at"], "2026-06-11 19:00")
        self.assertFalse(meeting["deadline"])

    def test_do_not_promote_unverified_messages(self):
        for conv in (
            sample(priority="normal"), sample(mode="quiet"), sample(collection="paused"),
            sample(collection="excluded"), dict(sample(), provider="qq"),
            dict(sample(), provider="wecom"), sample(stamp="missing"),
            sample(stamp="2026-06-11 00:00:00"), sample(stamp="2026-06-08 23:45:00"),
        ):
            self.assertFalse(extraction.is_local_self_checklist(conv, conv["messages"][0]))
            self.assertFalse(extraction.classify(conv)[0])
        for flags in (
            dict(is_self=False), dict(explicit_self=False), dict(is_self=False, explicit_self=False),
            dict(forwardTree=[{"content": "示例"}]), dict(reply_id="2"), dict(appType=19), dict(truncated=True),
        ):
            conv = sample()
            conv["messages"][0].update(flags)
            self.assertFalse(extraction.is_local_self_checklist(conv, conv["messages"][0]))
            self.assertFalse(any(extraction.classify(conv)[:3]))

    def test_no_false_positives(self):
        for text in (
            "6.10\n1.观点甲\n2.观点乙", "6.10\n1.完成任务吗？\n2.写报告",
            "6.10\n1.做法甲\n2.做法乙", "6.10\n1.完成率 60%\n2.完成率 70%",
            "6.10\n1.0版本发布\n2.0版本讨论", "6.10\n1.茶叶 20 元\n2.文具 45 元",
            "6.10\n1.已提交作业\n2.完成了讲稿", "6.10\n1.不用写报告\n2.考试取消",
            "6.10\n1.打印材料", "6.10\n1.整理笔记\n3.写报告", "6.10\n1.准备答辩\n1.复习高数",
            "1.整理笔记\n2.复习数学", "转发：\n" + PLAN, "复盘\n" + PLAN, "6.31" + PLAN[4:],
        ):
            with self.subTest(text=text):
                conv = sample(text)
                self.assertFalse(extraction.is_local_self_checklist(conv, conv["messages"][0]))
                self.assertFalse(extraction.classify(conv)[0])

    def test_dated_instruction_for_everyone_still_reaches_model(self):
        conv = sample("6.10\n1.提交实验报告 @所有人\n2.打印材料")
        conv["messages"][0].update(is_self=False, explicit_self=False, sender="老师")
        items, ordinary, prompt, _ = extraction.classify(conv)
        self.assertFalse(items)
        self.assertEqual(len(ordinary), 1)
        self.assertIn("@所有人", prompt)

    def test_preview_uses_retained_metadata_and_never_persists_tasks(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = InboxStore(Path(tmp) / "test.db")
            api = TaskAPI(store)
            own = dict(time="2026-06-10T10:00:00", text=PLAN, sender="同学", isSelf=True)
            with store.service.transaction() as db:
                providers.configure(db, "wechat", dict(account_key="sample", mode="all"), 0)
                sid = ingestion.register(db, "wechat", "sample", "test@chatroom", "测试计划群")
                ingestion.configure(db, sid, dict(priority="focus"), 1)
                ingestion.stage(db, sid, [
                    dict(own, seq=1), dict(own, seq=2, appType=19), dict(own, seq=3, replyId="42"),
                    dict(own, seq=4, truncated=True), dict(own, seq=5, isSelf=False),
                    dict(seq=6, time=own["time"], text=PLAN, sender="我"),
                ])
                rev = api.source(db, sid)["revision"]
                events = dict(db.execute("SELECT external_id,event_id FROM source_events"))
            invoke = Mock(side_effect=TimeoutError)
            with patch("bridge.auto_todo_worker.read_worker_config", return_value={}), patch(
                "bridge.patrol.model_calls", return_value=(dict(backend="deepseek", model="fixture"), invoke)
            ):
                for seq, eid in events.items():
                    result = api.preview(sid, dict(event_id=eid), rev)
                    self.assertEqual([task["title"] for task in result["tasks"]], ITEMS if seq == "1" else [])
                invoke.assert_not_called()
            with store._connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM tasks").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM source_events WHERE state='queued'").fetchone()[0], 6)

    def test_real_metadata_roundtrip_and_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = InboxStore(Path(tmp) / "test.db")
            msg = dict(seq=1, time="2026-06-10T10:00:00", text=PLAN, sender="同学", isSelf=True)
            with store.service.transaction() as db:
                providers.configure(db, "wechat", dict(account_key="sample", mode="all"), 0)
                sid = ingestion.register(db, "wechat", "sample", "test@chatroom", "测试计划群")
                ingestion.configure(db, sid, dict(priority="focus"), 1)
                ingestion.stage(db, sid, [msg])
            invoke = Mock(side_effect=TimeoutError)
            for count in (4, 0):
                with store.service.transaction() as db:
                    ingestion.stage(db, sid, [msg])
                result = extraction.run_queue(store, {"account_key": "sample"},
                                              dict(backend="deepseek", model="fixture"), invoke, None)
                self.assertEqual(result["added_count"], count)
                self.assertEqual(result["pending"], 0)
                invoke.assert_not_called()
            with store._connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM reminders WHERE kind='deadline'").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM evidence").fetchone()[0], 4)
