"""Queue receipts belong to one retained message and only a local user may replay them."""
import json
import unittest
from urllib.error import HTTPError
from unittest.mock import Mock, patch

from bridge import extraction, ingestion
from bridge.task_api import TaskAPI
from bridge.task_service import Conflict
from tests import test_recent_queue


FIRST = "填写学术会议回执"
SECOND = "整理调研材料"
BODY = f"请大家分别办理\n1. {FIRST}\n2. {SECOND}"


def answer(title, ref="r1"):
    return dict(title=title, message_id=ref, quote=title)


class MessageReceipts(unittest.TestCase):
    def setUp(self):
        self.case = case = test_recent_queue.RecentQueue()
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.db = case.s.transaction
        self.sid = case.sid
        self.api = TaskAPI(case.store, local=True)
        self.path = "/api/v1/sources/" + self.sid

    def stage(self, text=BODY, seq=1, own=False):
        self.case.stage(self.sid, self.case.msg(seq, text, own=own))
        messages = self.api.request("GET", self.path + "/messages")["messages"]
        self.eid = messages[0]["event_id"]
        self.url = f"{self.path}/messages/{self.eid}/receipt"
        return self.url

    def inspect(self):
        with patch("bridge.patrol.model_calls", side_effect=AssertionError("read invoked model")):
            return self.api.request("GET", self.url)

    def request(self, result, index=1):
        return dict(event_id=self.eid, expected_revision=1, index=index, version=result["version"])

    def recover(self, body, key="manual"):
        return self.api.request("POST", self.path + "/recover", body, key)

    def test_partial_retry_only_sends_missing_unit_then_creates_candidate(self):
        self.stage()
        model = Mock(side_effect=[[answer(FIRST)], [answer(SECOND, "u1")]])
        report = self.case.run_queue(model)
        self.assertEqual(report["llm_errors"], [])
        self.assertEqual(model.call_count, 2)
        retry = model.call_args.args[0]
        self.assertNotIn(FIRST, retry)
        self.assertIn(SECOND, retry)
        self.assertIn("老师", retry)
        self.assertEqual(report["candidates_sent_to_llm"], 2)
        self.assertEqual([(t["title"], t["decision"]) for t in report["added_tasks"]],
                         [(FIRST, "accepted"), (SECOND, "candidate")])
        self.assertEqual([i["status"] for i in self.inspect()["items"]], ["已建任务", "已建待确认任务"])
        self.assertEqual(self.case.run_queue(self.fail)["added_count"], 0)

    def test_failed_repair_keeps_first_and_manual_recovery_is_idempotent(self):
        self.stage()
        model = Mock(side_effect=[[answer(FIRST)], TimeoutError("DO NOT EXPOSE")])
        report = self.case.run_queue(model)
        self.assertEqual((report["pending"], report["added_count"]), (0, 1))
        result = self.inspect()
        self.assertEqual(report["review_count"], 1)
        self.assertEqual(result["review_count"], 1)
        self.assertEqual(self.api.request("GET", self.path + "/messages")["messages"][0]["review_count"], 1)
        self.assertEqual([i["recoverable"] for i in result["items"]], [False, True])
        self.assertNotIn("DO NOT EXPOSE", str(result))
        with self.db() as db:
            self.assertNotIn("DO NOT EXPOSE", db.execute("SELECT output FROM extraction_runs").fetchone()[0])
        for index in (-1, True, 0, 2, "1"):
            with self.assertRaises(ValueError):
                self.recover(self.request(result, index))
        body = self.request(result)
        with self.assertRaises(Conflict):
            self.recover(dict(body, version="stale"))
        before = self.api.request("GET", "/api/v1/version")
        created = self.recover(body)
        after = self.api.request("GET", "/api/v1/version")
        self.assertNotEqual(before["seq"], after["seq"])
        self.assertEqual(self.recover(body), created)
        self.assertEqual(self.recover(body, "retry"), created)
        self.assertEqual(len(self.case.store.list_tasks()), 2)
        task = self.case.s.get(created["task_id"])
        self.assertEqual((task.title, task.decision), (SECOND, "candidate"))
        self.assertEqual(self.case.s.related(task.id, "evidence")[0]["fragment"], SECOND)
        self.assertEqual(self.api.request("GET", self.path + "/messages")["messages"][0]["review_count"], 0)
        item = self.inspect()["items"][1]
        self.assertEqual((item["status"], item["recoverable"], item["task_id"]), ("已恢复", False, task.id))
        self.case.s.change(task.id, "ignore")
        self.recover(body, "again")
        self.assertEqual(self.case.s.get(task.id).decision, "ignored")

    def test_invalid_refs_never_leak_or_cross_messages(self):
        first_url = self.stage()
        self.stage("请提交另一门课的报告", 2)
        model = Mock(side_effect=[[answer(FIRST), answer("不应展示的候选", "r404")],
                                  [answer("补查不能塞进其他内容", "u1")]])
        self.assertEqual(self.case.run_queue(model)["added_count"], 1)
        result = self.inspect()
        self.assertEqual(result["items"], [])
        self.assertNotIn(FIRST, str(result))
        self.assertNotIn(SECOND, str(result))
        original = self.api.request("GET", first_url)
        self.assertNotIn("不应展示", str(original))
        self.assertNotIn("塞进", str(original))
        self.assertTrue(original["items"][1]["recoverable"])
        with self.assertRaises(Conflict):
            self.recover(self.request(original))

    def test_revoked_scope_expiry_and_nonlocal_access(self):
        self.stage()
        self.case.run_queue(Mock(side_effect=[[answer(FIRST)], []]))
        body = self.request(self.inspect())
        remote = TaskAPI(self.case.store)
        with self.assertRaises(KeyError):
            remote.request("GET", self.url)
        with self.assertRaises(KeyError):
            remote.request("POST", self.path + "/recover", body, "mobile")
        with self.db() as db:
            ingestion.configure(db, self.sid, {"collection": "paused"}, 1)
        self.assertFalse(self.api.request("GET", self.path + "/messages")["messages"])
        with self.assertRaises(PermissionError):
            self.inspect()
        with self.assertRaises(Conflict):
            self.recover(body)
        with self.db() as db:
            db.execute("UPDATE sources SET policy='{}',revision=3")
            db.execute("UPDATE source_events SET saved_at='2000-01-01 00:00:00'")
        for fn in (self.inspect, lambda: self.recover(dict(body, expected_revision=3))):
            with self.assertRaises(KeyError):
                fn()
        self.assertFalse(self.api.request("GET", self.path + "/messages")["messages"])
        self.assertEqual(len(self.case.store.list_tasks()), 1)

    def test_cancel_during_first_request_retains_results_without_repair(self):
        self.stage()
        model = Mock(return_value=[answer(FIRST)])
        report = self.case.run_queue(model, cancel_check=lambda: model.called)
        self.assertEqual((report["added_count"], report["review_count"]), (1, 1))
        model.assert_called_once()

    def test_repair_rate_limit_stops_next_batch_but_commits_initial_answer(self):
        self.stage()
        other = self.case.source("later")
        self.case.stage(other, self.case.msg(2, "请提交高等数学作业", age=5 * 3600))
        model = Mock(side_effect=[[answer(FIRST)], HTTPError("private", 429, "private", {}, None)])
        report = self.case.run_queue(model)
        self.assertTrue(report["model_blocked"])
        self.assertEqual((report["added_count"], report["pending"]), (1, 1))
        self.assertEqual(report["llm_errors"], [dict(source_id=self.sid, error="HTTP 429")])
        self.assertEqual(model.call_count, 2)
        self.assertEqual(self.inspect()["review_count"], 1)

    def test_revocation_during_first_request_prevents_repair(self):
        self.stage()

        def revoke(prompt):
            with self.db() as db:
                ingestion.configure(db, self.sid, {"collection": "excluded"}, 1)
            return [answer(FIRST)]

        model = Mock(side_effect=revoke)
        self.case.run_queue(model)
        model.assert_called_once()
        self.assertEqual(self.case.store.list_tasks(), [])

    def test_self_checklist_and_ordinary_text_never_trigger_extra_calls(self):
        self.stage("今日计划\n1. 完成分布式作业\n2. 完成分布式实验", own=True)
        self.assertEqual(self.case.run_queue(self.fail)["added_count"], 2)
        self.assertEqual(len(self.inspect()["items"]), 2)
        self.stage(f"请大家{FIRST}，{SECOND}", 2)
        model = Mock(return_value=[answer(FIRST), answer(SECOND, "r404")])
        self.case.run_queue(model)
        model.assert_called_once()
        self.assertEqual([i["status"] for i in self.inspect()["items"]], ["已建任务", "已隔离"])
        self.assertFalse(self.inspect()["items"][1]["recoverable"])

    def test_exact_duplicate_cannot_be_recovered_but_fuzzy_match_can(self):
        self.stage("请大家提交期末读书笔记，提交期末读书笔记附件")
        self.case.run_queue(lambda _: [answer("提交期末读书笔记"), answer("提交期末读书笔记"),
                                       answer("提交期末读书笔记附件")])
        result = self.inspect()
        self.assertEqual([i["recoverable"] for i in result["items"]], [False, False, True])
        task = self.case.s.get(self.recover(self.request(result, 2))["task_id"])
        self.assertEqual((task.title, task.decision), ("提交期末读书笔记附件", "candidate"))

    def test_commit_time_dedup_and_legacy_receipts(self):
        self.stage("请提交期末读书笔记附件")
        self.case.s.create(title="提交期末读书笔记", source_platform="manual")
        self.case.run_queue(lambda _: [answer("提交期末读书笔记附件")])
        result = self.inspect()
        self.assertTrue(result["items"][0]["recoverable"])
        with self.db() as db:
            old = json.loads(db.execute("SELECT output FROM extraction_runs").fetchone()[0])
            del old["outcomes"]
            db.execute("UPDATE extraction_runs SET output=?", (json.dumps(old),))
        self.assertIn("旧版", self.inspect()["summary"])
        self.assertFalse(self.inspect()["items"][0]["recoverable"])
        with self.assertRaises(Conflict):
            self.recover(self.request(result, 0))

    def test_followup_budget_and_four_field_response(self):
        titles = [FIRST, SECOND, "编写科普文章", "上传个人简历", "复习电路期末重点"]
        self.stage("请大家依次完成\n" + "\n".join(f"{n}. {t}" for n, t in enumerate(titles, 1)))
        retry = [dict(title=t, priority="normal", detail="", deadline="") for t in titles[1:4]]
        model = Mock(side_effect=[[answer(FIRST)], retry])
        first = self.case.run_queue(model)
        self.assertEqual((first["added_count"], first["pending"], first["review_count"]), (3, 1, 0))
        self.assertEqual(model.call_count, 2)
        self.assertNotIn(titles[-1], model.call_args.args[0])
        self.assertFalse(any(i["recoverable"] for i in self.inspect()["items"]))
        last = self.case.run_queue(self.fail)
        self.assertEqual((last["added_count"], last["pending"], last["review_count"]), (1, 0, 1))
        self.assertEqual([i["title"] for i in self.inspect()["items"]], titles)
        self.assertTrue(self.inspect()["items"][-1]["recoverable"])

    def test_preview_only_uses_one_call(self):
        self.stage()
        model = Mock(return_value=[answer(FIRST)])
        with patch("bridge.patrol.model_calls", return_value=(self.case.settings, model)):
            self.api.request("POST", self.path + "/preview", dict(expected_revision=1, event_id=self.eid), "p")
        model.assert_called_once()
        self.assertEqual(self.case.store.list_tasks(), [])
        self.assertEqual(self.inspect()["state"], "queued")

    def test_hidden_text_is_not_evidence(self):
        text = "请大家提交报告" + "甲" * 600 + SECOND
        self.stage(text)
        report = self.case.run_queue(lambda _: [answer("提交报告"), answer(SECOND)])
        self.assertEqual(report["added_count"], 1)
        self.assertEqual(self.inspect()["items"][-1]["status"], "已隔离")

    def test_completion_checks_the_specific_object(self):
        self.stage("今日任务\n1. 提交实验报告", own=True)
        tid = self.case.run_queue(self.fail)["added_tasks"][0]["id"]
        for seq, text in enumerate(("高数作业已经提交了", "实验报告已经提交了吗？", "实验报告已经提交了"), 2):
            self.stage(text, seq, own=True)
            extraction.run_queue(self.case.store, {"account_key": "test"}, self.case.settings,
                                 lambda p: [], lambda p, tasks: [dict(id=tid, action="complete", reason="已提交")])
            self.assertEqual(self.case.s.get(tid).status, "done" if seq == 4 else "todo")
