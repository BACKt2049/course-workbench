"""Adversarial tests for Track A using only synthetic data and temporary stores."""

from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from bridge import action_units, auto_todo_worker, ingestion, rsi_feedback as feedback, task_time
from bridge.storage import InboxStore
from bridge.task_api import TaskAPI
from rsi import eval_v2
from tests.test_engineering_invariants import sensitive_lines

CANARY = "SYNTHETIC_CANARY"
PII = f"提交报告给{CANARY}@example.invalid @测试甲 138-1234-5678 https://private.invalid"


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="rsi-feedback-")
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "fixture.db"
        self.log = feedback.feedback_log_path(self.db)
        self.export = feedback.private_eval_path(self.db)

    def assert_clean(self, value):
        for marker in (CANARY, "测试甲", "138-1234-5678", "private.invalid"):
            self.assertNotIn(marker, value)

    def test_five_signals_keep_only_structural_fields_and_track_counts(self):
        batch = []
        for local in (False, True):
            args = dict(title=PII, local_only=local)
            for accepted in (True, False):
                batch.extend([
                    feedback.build_proposal_signal(accepted=accepted, **args),
                    feedback.build_artifact_signal(accepted=accepted, action="draft", stale=not accepted, **args),
                ])
            batch.append(feedback.build_category_signal(confidence=0.8349, **args))
        self.assert_clean(json.dumps(batch, ensure_ascii=False))
        self.assertTrue(all(r["redacted_title"] == r["redacted_fragment"] == "" for r in batch))
        self.assertEqual(batch[3]["delta"], {"action": "draft", "stale": True})
        self.assertEqual(batch[4]["delta"], {"confidence_bucket": "high"})
        self.assertIn("submit", batch[4]["features"]["action_classes"])
        self.assertEqual(feedback.record_signals(self.db, batch + [batch[0]]), 11)
        self.assert_clean(self.log.read_text(encoding="utf-8"))
        summary = feedback.summarize(self.db)
        self.assertEqual(summary["total_signals"], 11)
        self.assertEqual(summary["local_only_count"], 5)
        self.assertEqual(summary["deduped_signal_count"], 10)
        self.assertEqual(summary["by_track"], {"agent_protocol": 9, "frontend_ui": 2, "extraction": 0})
        self.assertEqual(summary["by_kind"], {
            "proposal_accepted": 3, "proposal_ignored": 2, "artifact_accepted": 2,
            "artifact_rejected": 2, "category_adopted": 2,
        })
        result = feedback.export_private_eval_cases(self.db)
        self.assertEqual((result["skipped_local_only"], result["case_count"]), (5, 5))
        cases = json.loads(self.export.read_text(encoding="utf-8"))["cases"]
        self.assertTrue(all(not r["local_only"] for r in cases))
        self.assertEqual(next(r["delta"] for r in cases if r["kind"] == "artifact_rejected"), batch[3]["delta"])
        self.assert_clean(self.export.read_text(encoding="utf-8"))
        for score, bucket in [(0.49, "low"), (0.5, "medium"), (0.8, "high"), (float("nan"), "unknown")]:
            row = feedback.build_category_signal(confidence=score, local_only=True)
            self.assertEqual(row["delta"], {"confidence_bucket": bucket})
        with self.assertRaises(ValueError):
            feedback.build_signal(kind=CANARY)

    def test_per_record_sanitization_resists_mutation_and_legacy_imports(self):
        marker = "sk-" + "synthetic-example-only"
        self.assertNotIn(marker, feedback.scrub_pii(f"请勿转发{marker}给其他人"))
        public = feedback.build_signal(kind="receipt_recovered", title=PII, fragment=PII)
        private = dict(public, local_only=True, redacted_title=CANARY, redacted_fragment=PII, body=CANARY,
                       source_platform=CANARY, reason_code=CANARY, source_kind=CANARY, signal_id=CANARY,
                       recorded_at=CANARY, features={"length_bucket": CANARY, "object_classes": [CANARY]},
                       delta={"body": CANARY})
        forged = feedback.build_signal(kind="artifact_rejected", local_only=True, title=PII,
                                       delta={"action": CANARY, "extra": CANARY, "stale": CANARY})
        unmarked = dict(private)
        del unmarked["local_only"]
        self.assertEqual(feedback.record_signals(self.db, [
            public, private, forged, unmarked, dict(private, kind=CANARY),
        ]), 4)
        raw = self.log.read_text(encoding="utf-8")
        self.assert_clean(raw)
        rows = [json.loads(line) for line in raw.splitlines()]
        self.assertTrue(rows[0]["redacted_title"])
        for row in rows[1:]:
            self.assertTrue(row["local_only"])
            self.assertEqual(row["redacted_title"], "")
            self.assertEqual(row["redacted_fragment"], "")
        # Simulate a pre-upgrade ledger bypassing the builder and write guard.
        with self.log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(private) + "\n")
        self.assert_clean(json.dumps(feedback.summarize(self.db), ensure_ascii=False))
        self.assertEqual(feedback.export_private_eval_cases(self.db)["skipped_local_only"], 4)
        feedback.export_private_eval_cases(self.db, include_local_only=True)
        data = self.export.read_text(encoding="utf-8")
        self.assert_clean(data)
        local = [c for c in json.loads(data)["cases"] if c["local_only"]]
        self.assertTrue(local)
        for case in local:
            self.assertFalse(case.keys() & {"text", "expected_title", "redacted_title", "redacted_fragment"})

    def test_retained_source_binding_and_malformed_policy_protect_candidate(self):
        store = InboxStore(self.db)
        with store.service.transaction() as db:
            sid = ingestion.register(db, "wechat", "fixture", "group", "demo")
            task, _ = store.service.create(db=db, title=CANARY, decision="candidate", source_platform="wechat",
                                           source=("wechat", "fixture", "group", "message", "one"))
            self.assertFalse(feedback.task_source_is_local_only(db, task.task_uuid))
            ingestion.configure(db, sid, {"model": "local"}, 1)
            self.assertTrue(feedback.task_source_is_local_only(db, task.task_uuid))
        api = TaskAPI(store, local=True)
        request = {"expected_revision": task.revision, "action": "ignore"}
        for _ in range(2):
            api.request("POST", f"/api/v1/tasks/{task.id}/actions", request, "same-command")
        self.assert_clean(self.log.read_text(encoding="utf-8"))
        self.assertEqual(feedback.summarize(self.db)["local_only_count"], 1)
        with store.service.transaction() as db:
            for policy in ("null", "[]", '{"model":"unsupported"}', "{"):
                db.execute("UPDATE sources SET policy=? WHERE source_id=?", (policy, sid))
                self.assertTrue(feedback.task_source_is_local_only(db, task.task_uuid))

    def test_rotation_keeps_latest_across_batches_and_preserves_original_on_error(self):
        first = feedback.build_signal(kind="candidate_accepted")
        last = feedback.build_signal(kind="candidate_ignored", title="核对报名表")
        feedback.record_signals(self.db, [first] * (feedback.MAX_LOG_LINES + 2))
        feedback.record_signals(self.db, [last])
        before = self.log.read_bytes()
        lines = before.splitlines()
        self.assertEqual(len(lines), 5000)
        self.assertEqual(json.loads(lines[-2]), first)
        self.assertEqual(json.loads(lines[-1]), last)
        with patch.object(Path, "replace", side_effect=OSError(CANARY)), self.assertLogs(feedback.LOGGER) as logs:
            self.assertEqual(feedback.record_signals(self.db, [first]), 0)
        self.assert_clean(str(logs.output))
        self.assertEqual(self.log.read_bytes(), before)
        self.assertFalse(list(self.log.parent.glob("*.tmp")))

    def test_concurrent_writers_do_not_lose_entries(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            rows = [feedback.build_signal(kind="title_corrected", delta={"len_delta": i}) for i in range(20)]
            self.assertEqual(list(pool.map(lambda row: feedback.record_signals(self.db, [row]), rows)), [1] * 20)
        self.assertCountEqual(feedback.load_signals(self.db), rows)

    def test_export_is_consumed_offline_without_copying_private_data(self):
        feedback.record_signals(self.db, [
            feedback.build_signal(kind="receipt_recovered", title="上传实习报告", fragment="请明天前上传实习报告"),
            feedback.build_signal(kind="candidate_ignored", title="收到"),
            feedback.build_signal(kind="deadline_corrected", title="明天交作业", delta={"deadline_change": "added"}),
            feedback.build_signal(kind="title_corrected", title="上传报告", delta={"len_delta": 6}),
            feedback.build_artifact_signal(accepted=False, action="check", stale=False, local_only=False),
            feedback.build_signal(kind="candidate_ignored", title=CANARY, local_only=True),
        ])
        self.assertEqual(feedback.export_private_eval_cases(self.db)["case_count"], 5)
        overlay = eval_v2._eval_private_overlay(self.export)
        self.assertEqual((overlay["passed"], overlay["recognized_noise_cases"]), (1, 1))
        self.assertEqual({row["kind"] for row in overlay["drift_hotspots"]},
                         {"deadline_corrected", "title_corrected", "artifact_rejected"})
        self.assertEqual({row["change"] for row in overlay["drift_hotspots"]}, {"added", "longer", "check"})
        self.assert_clean(json.dumps(overlay, ensure_ascii=False))


def _private_suite(path):
    cases = [
        dict(kind="expect_extract", text="明天前提交实验报告", expected_title="提交实验报告"),
        dict(kind="expect_extract", text="已取消，免交报告", expected_title="提交实验报告"),
        dict(kind="expect_extract", text="准备", expected_title="收到"),
        dict(kind="expect_extract", text=CANARY, expected_title=CANARY, local_only=True),
        dict(kind="expect_noise_review", redacted_title="收到"),
        dict(kind="expect_noise_review", redacted_title="请大家明天前提交实验报告"),
        dict(kind="deadline_corrected", features={"length_bucket": CANARY, "action_classes": [CANARY]}),
        dict(kind="deadline_corrected", features={"length_bucket": CANARY, "object_classes": [CANARY]}),
        dict(kind="title_corrected", features={"length_bucket": "long", "has_time_anchor": True}),
        dict(kind=CANARY),
    ]
    path.write_text(json.dumps({"cases": [dict(c, id=CANARY, reason_code=CANARY) for c in cases]}), encoding="utf-8")


class EvaluationTests(unittest.TestCase):
    def test_actual_private_checks_are_aggregate_only_and_errors_are_counted(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "suite.json"
            _private_suite(path)
            with (patch.object(action_units, "missing_units", wraps=action_units.missing_units) as gaps,
                  patch.object(task_time, "infer_times", wraps=task_time.infer_times) as times):
                result = eval_v2._eval_private_overlay(path)
            self.assertTrue(gaps.called and times.called)
            self.assertNotIn(CANARY, str(gaps.call_args_list) + str(times.call_args_list))
            self.assertEqual((result["checked_extract_cases"], result["passed"]), (3, 1))
            self.assertEqual((result["checked_noise_cases"], result["noise_coverage"]), (2, 0.5))
            self.assertEqual(result["drift_hotspots"][0]["count"], 2)
            self.assertEqual(result["rule_errors"], 0)
            self.assertNotIn(CANARY, json.dumps(result))
            with patch.object(task_time, "infer_times", side_effect=ValueError(CANARY)):
                broken = eval_v2._eval_private_overlay(path)
            self.assertGreater(broken["rule_errors"], 0)
            self.assertEqual(broken["passed"], 0)
            self.assertNotIn(CANARY, json.dumps(broken))

    def test_deterministic_score_independent_of_private_suite_and_detects_dedup_regression(self):
        baseline = eval_v2.evaluate()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "suite.json"
            _private_suite(path)
            second = eval_v2.evaluate(eval_v2.REPO_ROOT, path)
        self.assertEqual(baseline.to_dict(), second.to_dict())
        self.assertEqual(second.private_overlay["passed"], 1)
        self.assertNotIn("private_overlay", second.to_dict())
        self.assertNotIn(CANARY, str(second))
        self.assertTrue(baseline.v1_zero_regression)
        self.assertEqual((baseline.v1_anchor["passed_cases"], baseline.v1_anchor["total_score"]), (42, 100))
        self.assertTrue(25 <= baseline.total_cases <= 35)
        self.assertEqual(baseline.passed_cases + len(baseline.failed_cases), baseline.total_cases)
        self.assertEqual({k: v["weight"] for k, v in baseline.dimensions.items()}, {
            "time_and_amendment": 25, "prompt_injection_and_noise": 20, "cross_platform_dedup": 20,
            "numbered_and_supplement_repair": 20, "cost_efficiency": 15,
        })
        self.assertGreater(baseline.llm_calls_total, 0)
        self.assertEqual(baseline.total_score, round(sum(d["score"] for d in baseline.dimensions.values()), 2))
        with patch.object(auto_todo_worker, "is_fuzzy_duplicate", return_value=False):
            broken = eval_v2.evaluate()
        self.assertFalse(broken.v1_zero_regression)
        self.assertLess(broken.total_score, baseline.total_score)
        self.assertLess(broken.dimensions["cross_platform_dedup"]["score"],
                        baseline.dimensions["cross_platform_dedup"]["score"])
        self.assertIn("dedup-bilingual-format", broken.dimensions["cross_platform_dedup"]["failed_ids"])

    def test_privacy_and_no_silent_broad_handlers(self):
        for path in (Path(feedback.__file__), Path(eval_v2.__file__), eval_v2.DEFAULT_BENCHMARK_PATH):
            source = path.read_text(encoding="utf-8-sig")
            self.assertEqual(list(sensitive_lines(source, path.suffix == ".py")), [], path.name)
            if path.suffix != ".py":
                continue
            for handler in (n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.ExceptHandler)):
                self.assertIsNotNone(handler.type)
                types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
                if any(ast.unparse(t).split(".")[-1] in {"Exception", "BaseException"} for t in types):
                    self.assertTrue(any(isinstance(n, (ast.Raise, ast.AugAssign, ast.Call)) for n in ast.walk(handler)))


if __name__ == "__main__":
    unittest.main()
