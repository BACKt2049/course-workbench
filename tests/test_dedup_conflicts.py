"""Keep independently actionable campus tasks separate in normal chat extraction."""

import unittest
from unittest.mock import Mock

from bridge import ingestion
from bridge.auto_todo_worker import is_fuzzy_duplicate, task_target_conflict
from tests import test_recent_queue


class DedupConflicts(unittest.TestCase):
    def test_distinct_actions_objects_and_courses_veto_even_strong_text_matches(self):
        for left, right in (
            ("完成分布式作业", "完成分布式实验"),
            ("提交分布式实验报告", "提交分布式实验代码"),
            ("完成分布式实验", "完成分布式实验报告"),
            ("报名学术交流讲座", "参加学术交流讲座"),
            ("[活动通知/可选] 学术交流讲座报名", "学术交流讲座签到"),
            ("填写暑期实践申请表", "提交暑期实践申请表"),
            ("复习《高等数学》期末重点", "复习《离散数学》期末重点"),
            ("高数期末大作业", "线代期末大作业"),
            ("提交高数第3周实验报告", "提交线代第3周实验报告"),
            ("提交C/C++实验报告", "提交C实验报告"),
            ("提交实验一报告", "提交实验二报告"),
            ("12/18提交实验报告", "12/19提交实验报告"),
            ("不用提交实验报告", "提交实验报告"),
        ):
            for a, b in ((left, right), (right, left)):
                with self.subTest(a=a, b=b):
                    self.assertFalse(is_fuzzy_duplicate(a, [b], threshold=0))

    def test_reworded_reminders_still_match(self):
        for left, right in (
            ("完成分布式作业", "完成分布式作业"),
            ("提交数据库实验报告", "上交数据库课程实验报告"),
            ("提交高数作业", "交高数作业"),
            ("完成分布式作业", "做分布式作业"),
            ("12/18提交数据库实验报告", "提交12/18数据库实验报告"),
            ("提交第3周实验报告", "上交第三周实验报告"),
            ("报名参加学术交流讲座", "[活动通知/可选] 报名学术交流讲座"),
            ("填写讲座报名表", "请大家填写讲座报名表"),
            ("提交《TCP/IP》实验报告", "提交 TCP/IP 实验报告"),
        ):
            with self.subTest(left=left, right=right):
                self.assertTrue(is_fuzzy_duplicate(left, [right]))
        # An unrelated first comparison must not shield a genuine duplicate later.
        self.assertTrue(is_fuzzy_duplicate("完成分布式实验", ["完成分布式作业", "请完成分布式实验"]))

    def test_completion_checks_object_and_round_but_allows_missing_context(self):
        self.assertTrue(task_target_conflict("提交实验报告", "高数作业已经提交了"))
        self.assertTrue(task_target_conflict("提交高数作业", "线代作业已经提交了"))
        self.assertTrue(task_target_conflict("提交实验一报告", "实验二报告已提交"))
        self.assertTrue(task_target_conflict("参加学术交流讲座", "已报名学术交流讲座"))
        self.assertFalse(task_target_conflict("提交高数作业", "我把高数作业交了"))
        self.assertFalse(task_target_conflict("提交高数作业", "已提交了高数作业"))
        self.assertFalse(task_target_conflict("提交实验报告", "已经提交了"))
        self.assertFalse(task_target_conflict("提交实验报告", ""))
        self.assertTrue(task_target_conflict("提交实验一报告", "实验" + "1" * 5000 + "报告已提交"))

    def test_receive_two_then_replay_across_sources(self):
        case = test_recent_queue.RecentQueue()
        case.setUp()
        self.addCleanup(case.doCleanups)
        with case.s.transaction() as db:
            private = ingestion.register(db, "wechat", "test", "wxid_demo", "private")
        pair = ("完成分布式作业", "完成分布式实验")
        body = "我今天要分别办理，" + "，".join(pair)
        model = Mock(return_value=[dict(title=t, quote=t, message_id="r1") for t in pair])
        case.stage(private, case.msg(1, body, own=True))
        first = case.run_queue(model)
        self.assertEqual([t["title"] for t in first["added_tasks"]], list(pair))
        case.stage(case.sid, case.msg(2, "请大家分别办理，" + "，".join(pair)))
        replay = case.run_queue(model)
        self.assertEqual(model.call_count, 2)
        self.assertEqual(replay["added_tasks"], [])
        self.assertEqual(replay["pending"], 0)
