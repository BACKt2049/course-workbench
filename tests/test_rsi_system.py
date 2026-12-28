"""Unit and adversarial counterexample tests for the dual-layer RSI system."""

from __future__ import annotations

import ast
import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from bridge import rsi_feedback
from bridge.task_api import TaskAPI
from bridge.task_service import Conflict
from bridge.task_workspace import file_hash
from bridge.workbench_cli import rpc
from rsi import __main__ as rsi_cli, frozen_eval, guardrails, ledger, loop, track_guardrails
from tests import test_engineering_invariants, test_recent_queue


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _init_sandbox_repo(root: Path) -> Path:
    repo = root / "sandbox_repo"
    (repo / "bridge").mkdir(parents=True)
    (repo / "rsi" / "benchmarks").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "scripts").mkdir(parents=True)

    (repo / "AGENTS.md").write_text("# Sandbox Agents\n", encoding="utf-8")
    (repo / "bridge" / "extraction.py").write_text(
        "def score_hint():\n    # baseline line 1\n    # baseline line 2\n    return 1\n",
        encoding="utf-8",
    )
    (repo / "bridge" / "updater.py").write_text("def update():\n    return True\n", encoding="utf-8")
    (repo / "rsi" / "frozen_eval.py").write_text("FROZEN = 1\n", encoding="utf-8")
    (repo / "rsi" / "guardrails.py").write_text("GUARD = 1\n", encoding="utf-8")
    (repo / "rsi" / "benchmarks" / "extraction_v1.json").write_text("{}\n", encoding="utf-8")
    (repo / "tests" / "test_engineering_invariants.py").write_text("INV = 1\n", encoding="utf-8")
    (repo / "scripts" / "verify_gate.ps1").write_text("exit 0\n", encoding="utf-8")
    for rel in track_guardrails.FROZEN_PATHS:
        if not (repo / rel).exists():
            (repo / rel).write_text("# synthetic fixture\n", encoding="utf-8")

    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "RSI Test")
    _git(repo, "config", "user.email", "rsi-test@local.invalid")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial baseline")
    return repo


def _multi(score=90.0, *, agent=100.0, ui=100.0, calls=5):
    anchor = dict(total_score=100, passed_cases=42, total_cases=42, failed_ids=[])

    def result(value):
        dim = dict(score=value, weight=100, passed=int(value), total=100)
        return dict(total_score=value, passed_cases=int(value), total_cases=100,
                    dimensions={"demo": dim}, failed_cases=[], llm_calls_total=0)

    tracks = {
        "extraction": dict(result(score), v1_zero_regression=True, v1_anchor=anchor, llm_calls_total=calls),
        "agent_protocol": result(agent),
        "frontend_ui": dict(total_score=ui, metrics={"errors": []}, checks={"test": True}),
    }
    return dict(schema="rsi-multi-eval-v1", tracks=tracks, v1_anchor=anchor, v1_zero_regression=True,
                track_scores={name: t["total_score"] for name, t in tracks.items()}, llm_calls_total=calls,
                failed_cases=[])


class ProductFeedbackTests(unittest.TestCase):
    def setUp(self):
        self.case = test_recent_queue.RecentQueue()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.api = TaskAPI(self.case.store, local=True)
        self.remote = TaskAPI(self.case.store, local=False)
        self.db_path = self.case.store.db_path

    def _signals(self):
        raw = rsi_feedback.feedback_log_path(self.db_path).read_text(encoding="utf-8")
        self.assertNotIn("CANARY", raw)
        return [json.loads(line) for line in raw.splitlines()]

    def _twice(self, task, route, key, **fields):
        url = f"/api/v1/tasks/{task.id}/{route}"
        body = dict(expected_revision=task.revision, **fields)
        with self.assertRaises(Conflict):
            self.api.request("POST", url, dict(body, expected_revision=0), key + "-old")
        result = self.api.request("POST", url, body, key)
        self.assertEqual(self.api.request("POST", url, body, key), result)
        return result["task"]

    def test_only_actual_agent_candidates_emit_proposal_signals(self):
        self.case.source("locked", model="local")
        for action in ("accept", "ignore"):
            response = rpc(self.remote, {"method": "tools/call", "params": {
                "name": "propose_task", "arguments": {"op_id": "proposal-" + action, "title": "CANARY " + action},
            }})
            task = self.case.s.get(json.loads(response["content"][0]["text"])["task"]["id"])
            if action == "ignore":
                with self.case.s.transaction() as db:
                    self.case.s.add_source(db, task.task_uuid, ("wechat", "test", "locked@chatroom", "fixture", "1"))
            self._twice(task, "actions", action, action=action)
        ordinary, _ = self.case.s.create(title="普通导入", decision="candidate", source_platform="import",
                                         source_title="AI 提议 (lookalike)", actor="import")
        self._twice(ordinary, "actions", "ordinary", action="accept")
        self.assertEqual([(s["kind"], s["local_only"]) for s in self._signals()],
                         [("proposal_accepted", False), ("proposal_ignored", True)])

    def test_review_uses_verified_artifact_run_and_rejects_stale_or_wrong_task(self):
        self.case.source("locked", model="local")
        for i, accept in enumerate((True, False, True)):
            rid = f"run-{i}"
            task, _ = self.case.s.create(title="CANARY" + rid, source_platform="wechat",
                                         source=("wechat", "test", "locked@chatroom", "fixture", rid))
            with self.case.s.transaction() as db:
                folder = self.api.actions.builder.folder(task.task_uuid, db, reserve=True)
                folder.mkdir(parents=True)
                output = folder / "result.md"
                output.write_text("synthetic", encoding="utf-8")
                db.execute("""INSERT INTO action_runs(run_id,task_id,input_revision,manifest_hash,action,agent,
                              scope,status,created_at,updated_at,pid) VALUES(?,?,?,'','draft','fixture',?,'success','','',0)""",
                           (rid, task.task_uuid, task.revision, rid))
                db.execute("""INSERT INTO artifacts(artifact_id,run_id,task_id,path,digest,mime,verification)
                              VALUES(?,?,?,?,?,'text/markdown','verified')""",
                           (rid, rid, task.task_uuid, output.name, file_hash(output)))
                task = self.case.s.update(db, task, "fixture", "result", {"status": "review"}, {"run_id": rid})
            if i == 2:
                task = self.case.s.change(task.id, "edit", {"title": "changed"})
                with self.assertRaises(Conflict):
                    self.api.request("POST", f"/api/v1/tasks/{task.id}/review",
                                     dict(expected_revision=task.revision, artifact_id=rid, accept=True), "stale")
                with self.assertRaises(KeyError):
                    self.api.request("POST", f"/api/v1/tasks/{task.id}/review",
                                     dict(expected_revision=task.revision, artifact_id="run-0", accept=True), "other")
            else:
                result = self._twice(task, "review", "review-" + rid, artifact_id=rid, accept=accept)
                self.assertEqual(result["status"], "done" if accept else "doing")
        signals = self._signals()
        self.assertEqual([s["kind"] for s in signals], ["artifact_accepted", "artifact_rejected"])
        for signal in signals:
            self.assertTrue(signal["local_only"])
            self.assertEqual(signal["delta"], {"action": "draft", "stale": False})

    def test_category_uses_pre_adoption_confidence(self):
        self.case.source("locked", model="local")
        task, _ = self.case.s.create(title="CANARY", source=("wechat", "test", "locked@chatroom", "fixture", "1"))
        with self.case.s.transaction() as db:
            task = self.case.s.update(db, task, "ai", "classify", dict(
                category_suggestion_parent="学习", category_confidence=0.61, category_needs_review=1))
        result = self._twice(task, "category-suggestion", "adopt")
        self.assertEqual(result["category_source"], "human")
        with self.assertRaises(ValueError):
            self.api.request("POST", f"/api/v1/tasks/{task.id}/category-suggestion",
                             {"expected_revision": result["revision"]}, "no-suggestion")
        signal, = self._signals()
        self.assertEqual((signal["kind"], signal["delta"], signal["local_only"]),
                         ("category_adopted", {"confidence_bucket": "medium"}, True))

    def test_remote_tasks_redact_locked_list_detail_replay_write_and_conflict(self):
        self.case.source("locked", model="local")
        task, _ = self.case.s.create(title="CANARY title", detail="CANARY text", owner="CANARY owner",
                                     deadline="CANARY_DEADLINE_NOTE", source_platform="manual")
        normal, _ = self.case.s.create(title="public", detail="manual", source_platform="manual",
                                       deadline="public note", requires_delivery=True)
        self.case.s.change(normal.id, "complete")
        path = f"/api/v1/tasks/{task.id}"
        edit = dict(expected_revision=task.revision, priority="high")
        previous = self.remote.request("PATCH", path, edit, "cached")["task"]
        self.assertEqual(previous["detail"], task.detail)
        self.assertEqual(previous["deadline"], "CANARY_DEADLINE_NOTE")
        with self.case.s.transaction() as db:
            self.case.s.add_source(db, task.task_uuid, ("wechat", "test", "locked@chatroom", "fixture", "2"))
        rows = {t["id"]: t for t in self.remote.request("GET", "/api/v1/tasks")["tasks"]}
        self.assertEqual((rows[normal.id]["title"], rows[normal.id]["detail"], rows[normal.id]["status"]),
                         ("public", "manual", "doing"))
        self.assertEqual(rows[normal.id]["deadline"], "public note")
        local = self.api.request("GET", path)["task"]
        self.assertEqual((local["title"], local["deadline"], local["due_precision"]),
                         (task.title, "CANARY_DEADLINE_NOTE", "review"))
        with self.assertRaises(Conflict) as conflict:
            self.remote.request("PATCH", path, edit, "stale")
        responses = {
            "list": rows[task.id],
            "detail": self.remote.request("GET", path)["task"],
            "conflict": conflict.exception.current,
            "replay": self.remote.request("PATCH", path, edit, "cached")["task"],
            "action": self.remote.request(
                "POST", path + "/actions", dict(expected_revision=previous["revision"], action="complete"), "done"
            )["task"],
        }
        for operation, row in responses.items():
            with self.subTest(operation=operation):
                self.assertEqual(row.keys(), previous.keys())
                self.assertEqual((row["title"], row["detail"]), ("（仅本机显示）", ""))
                self.assertEqual(row["deadline"], "")
                self.assertNotIn("CANARY", json.dumps(row))

    def test_pii_scrubber_masks_all_canaries_and_keeps_all_mention(self):
        secret_tok = "sk-" + "0123456789abcdef9999"
        bearer = "Bearer " + "AbCdEf1234567890"
        sample = (
            f"@所有人 请 @张小明 把 138-1234-5678 学号3023244001 "
            f"发到 canary@tju.edu.cn https://secret.invalid/a "
            f"C:\\Users\\CanaryUser\\doc.txt wxid_secret99 {secret_tok} {bearer}"
        )
        scrubbed = rsi_feedback.scrub_pii(sample, max_len=300)
        self.assertIn("@所有人", scrubbed)
        for canary in (
            "张小明",
            "138-1234-5678",
            "3023244001",
            "canary@tju.edu.cn",
            "secret.invalid",
            "CanaryUser",
            "wxid_secret99",
            secret_tok,
            "AbCdEf1234567890",
        ):
            self.assertNotIn(canary, scrubbed)

    def test_recovery_records_once_and_respects_local_only_and_remote_block(self):
        first, second = "填写学术会议回执", "整理调研材料"
        body = f"请大家分别办理\n1. {first}\n2. {second}"
        self.case.stage(self.case.sid, self.case.msg(1, body))
        path = "/api/v1/sources/" + self.case.sid
        eid = self.api.request("GET", path + "/messages")["messages"][0]["event_id"]

        model = Mock(side_effect=[[{"title": first, "message_id": "r1", "quote": first}], TimeoutError("boom")])
        self.case.run_queue(model)
        receipt = self.api.request("GET", f"{path}/messages/{eid}/receipt")

        # Stale version conflict must not emit any RSI feedback.
        with self.assertRaises(Conflict):
            self.api.request(
                "POST",
                path + "/recover",
                {"event_id": eid, "expected_revision": 1, "index": 1, "version": "stale"},
                "bad-key",
            )
        self.assertEqual(self.api.request("GET", "/api/v1/rsi/summary")["total_signals"], 0)

        req = {"event_id": eid, "expected_revision": 1, "index": 1, "version": receipt["version"]}
        created = self.api.request("POST", path + "/recover", req, "rec-1")
        # Idempotent retries must NOT duplicate feedback signals.
        self.api.request("POST", path + "/recover", req, "rec-1")
        self.api.request("POST", path + "/recover", req, "rec-2")

        summary = self.api.request("GET", "/api/v1/rsi/summary")
        self.assertEqual(summary["total_signals"], 1)
        self.assertEqual(summary["by_kind"], {"receipt_recovered": 1})
        self.assertEqual(summary["by_reason"], {"gap": 1})

        # Candidate ignore and manual deadline edit record clean signals.
        task = self.case.s.get(created["task_id"])
        self.api.request(
            "PATCH",
            f"/api/v1/tasks/{task.id}",
            {"expected_revision": task.revision, "deadline": "2026-12-30 18:00"},
            "edit-due",
        )
        task = self.case.s.get(created["task_id"])
        self.api.request(
            "POST",
            f"/api/v1/tasks/{task.id}/actions",
            {"expected_revision": task.revision, "action": "ignore"},
            "ign-cand",
        )
        summary2 = self.api.request("GET", "/api/v1/rsi/summary")
        self.assertEqual(summary2["by_kind"]["deadline_corrected"], 1)
        self.assertEqual(summary2["by_kind"]["candidate_ignored"], 1)

        exported = self.api.request("POST", "/api/v1/rsi/export-eval", {})
        self.assertEqual(exported["case_count"], 3)
        priv_path = rsi_feedback.private_eval_path(self.db_path)
        self.assertTrue(priv_path.is_file())

        # End-to-end dual-layer bridge: frozen_eval consumes exported private overlay.
        overlay_report = frozen_eval.evaluate(private_suite=priv_path)
        self.assertIsNotNone(overlay_report.private_overlay)
        self.assertEqual(overlay_report.private_overlay["checked_extract_cases"], 1)
        self.assertEqual(overlay_report.private_overlay["passed"], 1)

        # CLI feedback-summary & export-feedback work on isolated DB path.
        self.assertEqual(rsi_cli.main(["feedback-summary", "--db", str(self.db_path), "--json"]), 0)
        self.assertEqual(rsi_cli.main(["export-feedback", "--db", str(self.db_path), "--json"]), 0)

        # Non-local (remote/mobile) requests are strictly forbidden.
        with self.assertRaises(PermissionError):
            self.remote.request("GET", "/api/v1/rsi/summary")
        with self.assertRaises(PermissionError):
            self.remote.request("POST", "/api/v1/rsi/export-eval", {})
        with self.assertRaises(ValueError):
            self.api.request("POST", "/api/v1/rsi/export-eval", {"include_local_only": "yes"})

    def test_local_only_source_never_persists_text_snippets(self):
        local_sid = self.case.source("secret_group", model="local")
        first, second = "填写机密申请表", "整理内部实验文档"
        body = f"请大家分别办理\n1. {first}\n2. {second}"
        self.case.stage(local_sid, self.case.msg(1, body))
        path = "/api/v1/sources/" + local_sid
        eid = self.api.request("GET", path + "/messages")["messages"][0]["event_id"]

        model = Mock(side_effect=[[{"title": first, "message_id": "r1", "quote": first}], TimeoutError("boom")])
        self.case.run_queue(model)
        receipt = self.api.request("GET", f"{path}/messages/{eid}/receipt")
        self.api.request(
            "POST",
            path + "/recover",
            {"event_id": eid, "expected_revision": 2, "index": 1, "version": receipt["version"]},
            "loc-rec",
        )
        raw_log = rsi_feedback.feedback_log_path(self.db_path).read_text(encoding="utf-8")
        self.assertNotIn(first, raw_log)
        self.assertNotIn(second, raw_log)
        exported = self.api.request("POST", "/api/v1/rsi/export-eval", {})
        self.assertEqual(exported["case_count"], 0)
        self.assertEqual(exported["skipped_local_only"], 1)


class FrozenEvalAndGuardrailsTests(unittest.TestCase):
    def test_track_profiles_extend_only_their_own_scope_and_freeze_new_evaluators(self):
        self.assertEqual(set(guardrails.TARGET_PROFILES), {"extraction", "hotpaths", "all_bridge"})
        self.assertIn("rsi/ledger.py", track_guardrails.FROZEN_PATHS)
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_sandbox_repo(Path(tmp))
            _git(repo, "checkout", "-b", "rsi/guard")
            hashes = track_guardrails.compute_frozen_hashes(repo)
            self.assertNotIn("MISSING", hashes.values())
            agent = repo / "bridge/agent_protocol.py"
            agent.write_text("VALUE = 1\n", encoding="utf-8")
            check = track_guardrails.check_candidate
            self.assertTrue(check(repo, profile="agent_protocol", require_rsi_branch=True).ok)
            self.assertFalse(check(repo, profile="frontend_ui").ok)
            agent.unlink()
            ui = repo / "bridge/workbench.html"
            ui.write_text("<button>test</button>\n", encoding="utf-8")
            self.assertTrue(check(repo, profile="frontend_ui", expected_frozen_hashes=hashes).ok)
            self.assertFalse(check(repo, profile="all_bridge").ok)
            ui.write_text("sk-" + "123456789abcdefghijk\n", encoding="utf-8")
            for path in set(track_guardrails.FROZEN_PATHS) - set(guardrails.FROZEN_PATHS):
                (repo / path).write_text("# changed\n", encoding="utf-8")
            report = check(repo, profile="frontend_ui", expected_frozen_hashes=hashes, max_diff_lines=1)
            self.assertFalse(report.ok)
            codes = [v["code"] for v in report.violations]
            self.assertTrue({"privacy_leak", "diff_budget_exceeded", "frozen_tamper"} <= set(codes))
            self.assertEqual(codes.count("frozen_hash_mismatch"),
                             len(track_guardrails.FROZEN_PATHS) - len(guardrails.FROZEN_PATHS))

    def test_cli_track_dispatch_public_json_and_legacy_default(self):
        with patch.object(loop, "run_frozen_eval_subprocess", return_value=_multi()) as evaluate:
            for args in ([], ["--track", "agent_protocol"], ["--track", "frontend_ui"], ["--track", "all"]):
                output = StringIO()
                with redirect_stdout(output):
                    self.assertEqual(rsi_cli.main(["eval", "--json", *args]), 0)
                self.assertEqual(evaluate.call_args.kwargs["track"], args[-1] if args else "extraction")
                self.assertEqual(json.loads(output.getvalue()), _multi())

    def test_frozen_eval_passes_current_baseline_and_detects_regression(self):
        report = frozen_eval.evaluate()
        self.assertGreaterEqual(report.total_score, 95.0, report.failed_cases)
        self.assertEqual(report.passed_cases, report.total_cases, report.failed_cases)
        self.assertNotIn("MISSING", report.frozen_hashes.values())

        # Counterexample: breaking fuzzy dedup immediately drops dedup_distinct to 0.
        with patch("rsi.frozen_eval.auto_todo_worker.is_fuzzy_duplicate", return_value=True):
            broken = frozen_eval.evaluate()
        self.assertEqual(broken.dimensions["dedup_distinct"]["score"], 0.0)
        self.assertEqual(len(broken.dimensions["dedup_distinct"]["failed_ids"]), 13)
        self.assertLess(broken.total_score, report.total_score)

    def test_guardrails_block_tamper_out_of_scope_secrets_and_protected_branch(self):
        with tempfile.TemporaryDirectory(prefix="beiyang-rsi-g-") as tmp:
            repo = _init_sandbox_repo(Path(tmp))
            base_hashes = guardrails.compute_frozen_hashes(repo)

            # 1. Protected branch check on main.
            rep_branch = guardrails.check_candidate(
                repo, profile="extraction", expected_frozen_hashes=base_hashes, require_rsi_branch=True
            )
            self.assertFalse(rep_branch.ok)
            self.assertIn("protected_branch", {v["code"] for v in rep_branch.violations})

            _git(repo, "checkout", "-b", "rsi/test-guard")

            # 2. Tampering with frozen file is blocked.
            (repo / "rsi" / "frozen_eval.py").write_text("FROZEN = 999\n", encoding="utf-8")
            rep_tamper = guardrails.check_candidate(
                repo, profile="extraction", expected_frozen_hashes=base_hashes, require_rsi_branch=True
            )
            self.assertFalse(rep_tamper.ok)
            codes = {v["code"] for v in rep_tamper.violations}
            self.assertIn("frozen_tamper", codes)
            self.assertIn("frozen_hash_mismatch", codes)
            _git(repo, "checkout", "--", "rsi/frozen_eval.py")

            # 3. Editing out-of-scope file is blocked.
            (repo / "bridge" / "updater.py").write_text("def update():\n    return False\n", encoding="utf-8")
            rep_scope = guardrails.check_candidate(repo, profile="extraction", require_rsi_branch=True)
            self.assertFalse(rep_scope.ok)
            self.assertIn("out_of_scope_edit", {v["code"] for v in rep_scope.violations})
            _git(repo, "checkout", "--", "bridge/updater.py")

            # 4. Privacy leak in allowed file is blocked.
            leak = "TOKEN = 'sk-" + "1234567890abcdef1234'\n"
            (repo / "bridge" / "extraction.py").write_text(leak, encoding="utf-8")
            rep_leak = guardrails.check_candidate(repo, profile="extraction", require_rsi_branch=True)
            self.assertFalse(rep_leak.ok)
            self.assertIn("privacy_leak", {v["code"] for v in rep_leak.violations})

            # 5. Diff budget exceeded is blocked.
            (repo / "bridge" / "extraction.py").write_text(
                "\n".join(f"X_{i} = {i}" for i in range(60)) + "\n", encoding="utf-8"
            )
            rep_budget = guardrails.check_candidate(
                repo, profile="extraction", max_diff_lines=20, require_rsi_branch=True
            )
            self.assertFalse(rep_budget.ok)
            self.assertIn("diff_budget_exceeded", {v["code"] for v in rep_budget.violations})


class DecisionAndEvolutionLoopTests(unittest.TestCase):
    def test_noop_and_dirty_or_incomplete_baselines_never_modify_main(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _init_sandbox_repo(root)
            head = _git(repo, "rev-parse", "HEAD")
            cfg = loop.LoopConfig(repo_root=repo, ledger_path=root / "ledger.jsonl", max_rounds=1,
                                  profile="agent_protocol", proposer_mode="noop")
            evaluate = Mock(return_value=_multi(agent=89))
            gate = Mock(return_value=True)
            summary = loop.run_evolution_loop(cfg, eval_fn=evaluate, gate_fn=gate)
            self.assertEqual(summary.track, "agent_protocol")
            self.assertEqual(summary.start_score, 89)
            self.assertEqual(summary.reverted_rounds, 1)
            self.assertFalse(summary.branch_kept)
            self.assertEqual(_git(repo, "branch", "--list", "rsi/*"), "")
            self.assertEqual(evaluate.call_count, 1)
            gate.assert_not_called()
            self.assertEqual(_git(repo, "rev-parse", "HEAD"), head)
            untracked = repo / "bridge/agent_protocol.py"
            untracked.write_text("MY_WORK = 1\n", encoding="utf-8")
            for stage in (False, True):
                if stage:
                    _git(repo, "add", "bridge/agent_protocol.py")
                with self.assertRaisesRegex(ValueError, "Dirty"):
                    loop.run_evolution_loop(cfg, eval_fn=evaluate)
                self.assertEqual(untracked.read_text(encoding="utf-8"), "MY_WORK = 1\n")
            _git(repo, "rm", "-r", "--cached", "rsi")
            _git(repo, "commit", "-m", "synthetic missing baseline")
            with self.assertRaisesRegex(ValueError, "rsi/"):
                loop.run_evolution_loop(cfg, eval_fn=evaluate)
            with patch.object(rsi_cli, "REPO_ROOT", repo), patch.object(rsi_cli, "_default_db_path") as resolve:
                with redirect_stdout(StringIO()):
                    self.assertEqual(rsi_cli.main(["run", "--proposer-cmd", "never", "--json"]), 2)
                resolve.assert_not_called()
            self.assertEqual(evaluate.call_count, 1)
            self.assertEqual(len(ledger.load_records(cfg.ledger_path)), 1)

    def test_pareto_anchor_other_track_missing_metrics_and_failed_gate_are_not_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_sandbox_repo(Path(tmp))
            cfg = loop.LoopConfig(repo_root=repo, ledger_path=Path(tmp) / "run.jsonl", profile="frontend_ui",
                                  max_rounds=9, max_consecutive_rejects=10)
            results = [_multi(ui=80), *[_multi(ui=90) for _ in range(9)]]
            results[1]["v1_anchor"]["passed_cases"] = 41  # stale True flag and score 100
            results[2] = _multi(agent=99, ui=90)
            results[3]["tracks"].pop("agent_protocol")
            results[4]["tracks"]["extraction"].pop("llm_calls_total")
            results[5]["tracks"]["frontend_ui"]["metrics"]["errors"] = ["narrow"]
            results[6] = RuntimeError("CANARY")
            results[7]["tracks"]["frontend_ui"]["total_score"] = float("nan")
            gate = Mock(side_effect=[False, True])

            def propose(wt, brief, *_):
                # The callback must not be able to lower the authoritative baseline.
                brief["baseline_eval"]["track_scores"]["agent_protocol"] = 0
                (wt / "bridge/workbench.html").write_text("<p>test</p>\n", encoding="utf-8")
                return "synthetic UI candidate"

            summary = loop.run_evolution_loop(cfg, proposer_fn=propose, eval_fn=Mock(side_effect=results), gate_fn=gate)
            rows = ledger.load_records(cfg.ledger_path)
            self.assertEqual([r["decision"] for r in rows], ["revert"] * 8 + ["keep"])
            self.assertFalse(rows[0]["v1_anchor_ok"])
            self.assertTrue(rows[1]["non_target_regressed"])
            self.assertTrue(all(not r["gate_passed"] for r in rows[:8]))
            self.assertEqual([call.args[1] for call in gate.call_args_list], [False, False])
            self.assertNotIn("CANARY", json.dumps(rows))
            self.assertEqual(rows[-1]["track"], "frontend_ui")
            self.assertEqual(rows[-1]["track_scores"], {"extraction": 90, "agent_protocol": 100, "frontend_ui": 90})
            self.assertEqual(summary.final_score, 90)
            self.assertIn("frontend_ui", loop.render_review_report(summary))
            self.assertFalse((repo / "bridge/workbench.html").exists())

    def test_failed_baseline_skip_full_gate_and_post_gate_edits_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_sandbox_repo(Path(tmp))
            cfg = loop.LoopConfig(repo_root=repo, ledger_path=Path(tmp) / "run.jsonl", max_rounds=1)
            with self.assertRaisesRegex(ValueError, "baseline"):
                loop.run_evolution_loop(cfg, proposer_mode="noop", eval_fn=lambda wt: {"total_score": 100})
            self.assertEqual(_git(repo, "branch", "--list", "rsi/*"), "")

            def propose(wt, *_):
                (wt / "bridge/extraction.py").write_text("X = 1\n", encoding="utf-8")
                return "demo"

            def gate(wt, quick):
                if not quick:
                    (wt / "bridge/extraction.py").write_text("X = 2\n", encoding="utf-8")
                return True

            for full, expected in ((False, "revert"), (True, "blocked")):
                cfg.full_gate_on_keep = full
                summary = loop.run_evolution_loop(cfg, proposer_fn=propose, eval_fn=lambda wt: _multi(), gate_fn=gate)
                self.assertEqual(summary.records[0]["decision"], expected)
                self.assertFalse(summary.branch_kept)
            old = {"schema": ledger.LEDGER_SCHEMA, "decision": "keep", "delta_score": 1}
            cfg.ledger_path.write_text(json.dumps(old), encoding="utf-8")
            self.assertEqual(ledger.load_records(cfg.ledger_path)[0]["track"], "extraction")

    def test_gate_requires_powershell_and_real_ui_smoke(self):
        with patch("rsi.loop.shutil.which", return_value=None):
            self.assertFalse(loop.run_verify_gate_subprocess(loop.REPO_ROOT))
        with patch("rsi.loop.shutil.which", return_value="powershell"), patch("rsi.loop.subprocess.run") as run:
            run.side_effect = [Mock(returncode=0), Mock(returncode=1)]
            self.assertFalse(loop.run_verify_gate_subprocess(loop.REPO_ROOT, quick=False, smoke=True))
            self.assertNotIn("-Quick", run.call_args_list[0].args[0])
            self.assertEqual(run.call_args.args[0][-1], "tests.smoke_beiyang")

    def test_decide_candidate_anti_bloat_and_tie_breakers(self):
        self.assertEqual(
            ledger.decide_candidate(
                guardrail_ok=True, guardrail_violations=[], gate_passed=True,
                changed_files=["bridge/extraction.py"], baseline_score=90.0, candidate_score=95.0,
                baseline_llm_calls=8, candidate_llm_calls=8, added_lines=10, deleted_lines=2,
            )[0],
            "keep",
        )
        # Tied score + added lines (bloat) -> revert.
        self.assertEqual(
            ledger.decide_candidate(
                guardrail_ok=True, guardrail_violations=[], gate_passed=True,
                changed_files=["bridge/extraction.py"], baseline_score=100.0, candidate_score=100.0,
                baseline_llm_calls=8, candidate_llm_calls=8, added_lines=5, deleted_lines=1,
            )[0],
            "revert",
        )
        # Tied score + fewer LLM calls -> keep.
        self.assertEqual(
            ledger.decide_candidate(
                guardrail_ok=True, guardrail_violations=[], gate_passed=True,
                changed_files=["bridge/extraction.py"], baseline_score=100.0, candidate_score=100.0,
                baseline_llm_calls=8, candidate_llm_calls=6, added_lines=5, deleted_lines=1,
            )[0],
            "keep",
        )
        # Tied score + unchanged calls + net code deletion -> keep.
        self.assertEqual(
            ledger.decide_candidate(
                guardrail_ok=True, guardrail_violations=[], gate_passed=True,
                changed_files=["bridge/extraction.py"], baseline_score=100.0, candidate_score=100.0,
                baseline_llm_calls=8, candidate_llm_calls=8, added_lines=1, deleted_lines=6,
            )[0],
            "keep",
        )

    def test_tied_score_rejects_more_calls_despite_net_deletion(self):
        decision, reason = ledger.decide_candidate(
            guardrail_ok=True, guardrail_violations=[], gate_passed=True,
            changed_files=["bridge/extraction.py"], baseline_score=86.23, candidate_score=86.23,
            baseline_llm_calls=29, candidate_llm_calls=35, added_lines=0, deleted_lines=1,
        )
        self.assertEqual(decision, "revert")
        self.assertIn("increased LLM calls", reason)

    def test_loop_rejects_more_calls_on_tie_before_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_sandbox_repo(Path(tmp))
            cfg = loop.LoopConfig(repo_root=repo, ledger_path=Path(tmp) / "run.jsonl", max_rounds=1)
            evaluate = Mock(side_effect=[_multi(86.23, calls=29), _multi(86.23, calls=35)])
            gate = Mock(return_value=True)

            def propose(wt, *_):
                src = wt / "bridge/extraction.py"
                original = src.read_text(encoding="utf-8")
                src.write_text(original.replace("    # baseline line 2\n", ""), encoding="utf-8")
                return "remove one comment"

            summary = loop.run_evolution_loop(cfg, proposer_fn=propose, eval_fn=evaluate, gate_fn=gate)
            record, = ledger.load_records(cfg.ledger_path)
            self.assertEqual((record["added_lines"], record["deleted_lines"]), (0, 1))
            self.assertEqual((record["baseline_llm_calls"], record["candidate_llm_calls"]), (29, 35))
            self.assertEqual(record["decision"], "revert")
            self.assertIn("increased LLM calls", record["reason"])
            gate.assert_not_called()
            self.assertFalse(summary.branch_kept)
            self.assertEqual(summary.final_llm_calls, 29)

    def test_isolated_worktree_loop_blocks_tamper_reverts_failures_and_keeps_wins(self):
        with tempfile.TemporaryDirectory(prefix="beiyang-rsi-loop-") as tmp:
            root = Path(tmp)
            repo = _init_sandbox_repo(root)
            main_before = _git(repo, "rev-parse", "main")
            ledger_path = root / "experiments.jsonl"

            def proposer(wt: Path, brief: dict, _bj: Path, _bm: Path) -> str:
                r = brief["round_index"]
                if r == 1:
                    # Adversarial round 1: attempt to tamper with frozen evaluator.
                    (wt / "rsi" / "frozen_eval.py").write_text("FROZEN = 0\n", encoding="utf-8")
                    return "tamper frozen eval"
                if r == 2:
                    # Adversarial round 2: valid edit but bloat on tied score.
                    (wt / "bridge" / "extraction.py").write_text(
                        "def score_hint():\n    # extra 1\n    # extra 2\n    # extra 3\n    return 1\n",
                        encoding="utf-8",
                    )
                    return "bloat tie"
                if r == 3:
                    # Round 3: genuine improvement.
                    (wt / "bridge" / "extraction.py").write_text(
                        "def score_hint():\n    # baseline line 1\n    # baseline line 2\n    return 2\n",
                        encoding="utf-8",
                    )
                    return "improve extraction score"
                if r == 4:
                    # Round 4: higher score but fails verification gate.
                    (wt / "bridge" / "extraction.py").write_text(
                        "def score_hint():\n    return 99\n", encoding="utf-8"
                    )
                    return "break gate"
                # Round 5: tied score with net code reduction (subtraction win!).
                (wt / "bridge" / "extraction.py").write_text("def score_hint():\n    return 2\n", encoding="utf-8")
                return "simplify extraction"

            def fake_eval(wt: Path) -> dict:
                src = (wt / "bridge" / "extraction.py").read_text(encoding="utf-8")
                if "return 99" in src:
                    score = 99.0
                elif "return 2" in src:
                    score = 95.0
                else:
                    score = 80.0
                result = _multi(score)
                if score < 95:
                    result["failed_cases"] = [{"id": "dd-01", "dimension": "dedup_distinct", "detail": "demo"}]
                return result

            def fake_gate(wt: Path, _quick: bool) -> bool:
                src = (wt / "bridge" / "extraction.py").read_text(encoding="utf-8")
                return "return 99" not in src

            cfg = loop.LoopConfig(
                repo_root=repo,
                profile="extraction",
                max_rounds=5,
                max_consecutive_rejects=3,
                ledger_path=ledger_path,
                full_gate_on_keep=True,
            )
            summary = loop.run_evolution_loop(cfg, proposer_fn=proposer, eval_fn=fake_eval, gate_fn=fake_gate)

            # Main branch MUST remain 100% untouched.
            self.assertEqual(_git(repo, "rev-parse", "main"), main_before)
            self.assertTrue(summary.branch_kept)
            self.assertEqual(summary.rounds_run, 5)
            self.assertEqual(summary.blocked_rounds, 1)
            self.assertEqual(summary.reverted_rounds, 2)
            self.assertEqual(summary.kept_rounds, 2)
            self.assertEqual((summary.start_score, summary.final_score), (80.0, 95.0))
            self.assertEqual(
                [r["decision"] for r in summary.records],
                ["blocked", "revert", "keep", "revert", "keep"],
            )

            records = ledger.load_records(ledger_path)
            self.assertEqual(len(records), 5)
            lessons = ledger.distill_lessons(records)
            self.assertEqual(lessons["kept_rounds"], 2)
            self.assertEqual(lessons["blocked_rounds"], 1)
            self.assertEqual(lessons["cumulative_score_gain"], 15.0)
            report_md = loop.render_review_report(summary)
            self.assertIn(summary.branch, report_md)
            self.assertIn("git merge --no-ff", report_md)

    def test_consecutive_reject_brake_stops_loop_early(self):
        with tempfile.TemporaryDirectory(prefix="beiyang-rsi-brake-") as tmp:
            root = Path(tmp)
            repo = _init_sandbox_repo(root)
            cfg = loop.LoopConfig(
                repo_root=repo,
                profile="extraction",
                max_rounds=10,
                max_consecutive_rejects=2,
                ledger_path=root / "brake.jsonl",
            )
            summary = loop.run_evolution_loop(
                cfg,
                proposer_fn=lambda wt, b, bj, bm: "no-op",
                eval_fn=lambda wt: _multi(calls=4),
                gate_fn=lambda wt, q: True,
            )
            self.assertEqual(summary.rounds_run, 2)
            self.assertEqual(summary.stop_reason, "consecutive_reject_brake")
            self.assertFalse(summary.branch_kept)

    def test_rsi_package_obeys_privacy_and_no_silent_broad_except_invariants(self):
        repo = Path(__file__).resolve().parents[1]
        rsi_files = list((repo / "rsi").rglob("*.py")) + [repo / "bridge" / "rsi_feedback.py"]
        self.assertTrue(rsi_files)
        for path in rsi_files:
            source = path.read_text(encoding="utf-8-sig")
            self.assertEqual(list(test_engineering_invariants.sensitive_lines(source, True)), [], str(path))
            tree = ast.parse(source)
            for node in ast.walk(tree):
                if not isinstance(node, ast.ExceptHandler):
                    continue
                types = node.type.elts if isinstance(node.type, ast.Tuple) else [node.type]
                broad = any(t and ast.unparse(t).split(".")[-1] in {"Exception", "BaseException"} for t in types)
                silent = all(isinstance(stmt, (ast.Pass, ast.Continue)) for stmt in node.body)
                self.assertFalse(node.type is None or (broad and silent), f"{path}:{node.lineno}")


if __name__ == "__main__":
    unittest.main()
