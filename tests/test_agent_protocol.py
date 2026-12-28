"""Tests for the AI-native agent protocol, expanded MCP tools, and UI-RSI scorer."""

from __future__ import annotations

import ast
import io
import json
from pathlib import Path
import unittest
from contextlib import redirect_stdout
from datetime import date, timedelta
from unittest.mock import patch
from uuid import UUID

import run
from bridge import agent_protocol, handoffs, ingestion, personal, providers
from bridge.task_api import TaskAPI
from bridge.task_service import Conflict
from bridge.workbench_cli import rpc
from rsi import agent_eval, ui_eval
from tests import test_engineering_invariants, test_recent_queue


class AgentProtocolAndMcpTests(unittest.TestCase):
    def setUp(self):
        self.case = test_recent_queue.RecentQueue()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.local = TaskAPI(self.case.store, local=True)
        self.remote = TaskAPI(self.case.store, local=False)

    def mcp(self, name, *, api=None, **args):
        result = rpc(api or self.remote, {"method": "tools/call", "params": {"name": name, "arguments": args}})
        return json.loads(result["content"][0]["text"])

    def snapshot(self, **params):
        query = "&".join(f"{k}={v}" for k, v in params.items())
        return self.local.request("GET", "/api/v1/agent/snapshot?" + query)

    def test_completed_tasks_excluded_from_total_active_and_counted_in_total_done(self):
        service = self.case.s
        self.assertEqual(self.snapshot()["total_active"], 0)
        with service.transaction() as db:
            for action in ("complete", "cancel", "ignore"):
                task, _ = service.create(db=db, title=action)
                service.change(task.id, action, expected=task.revision, db=db)
            pending, _ = service.create(db=db, title="尚需交付", requires_delivery=True)
            service.change(pending.id, "complete", expected=pending.revision, db=db)
            conflict, _ = service.create(db=db, title="平台已退回", submission_status="returned")
            service.update(db, conflict, "fixture", "delivery", {"status": "done", "delivery_status": "confirmed"})

        active = self.snapshot()
        self.assertEqual((active["total_active"], active["total_done"], active["returned"]), (2, 3, 2))
        self.assertEqual({t["id"] for t in active["items"]}, {pending.id, conflict.id})
        self.assertEqual(active["ownership_summary"]["human_delivery"], 2)
        self.assertEqual(active["ownership_summary"]["human"], 0)
        self.assertEqual(active["group_summary"], {"overdue": 1, "today": 1, "undated": 0, "upcoming": 0})
        self.assertEqual(self.snapshot(limit=1)["ownership_summary"], active["ownership_summary"])
        full = self.snapshot(include_done=1)
        self.assertEqual(full["returned"], 5)
        for key in ("total_active", "total_done", "group_summary", "ownership_summary"):
            self.assertEqual(active[key], full[key])
        for item in full["items"][2:]:
            self.assertEqual(item["ownership"], "done")
            self.assertEqual(item["allowed_actions"], ["restore"])
        self.assertEqual(self.mcp("snapshot", include_done=1)["total_done"], 3)

    def test_desktop_handoff_prepare_waiting_not_reported_as_agent_running(self):
        service = self.case.s
        with service.transaction() as db:
            task, _ = service.create(db=db, title="准备交接")
            prepared = handoffs.prepare(service, db, task.id, task.revision, {"target": "folder"})
            self.assertEqual(prepared["status"], "waiting")
        item = self.snapshot()["items"][0]
        self.assertEqual((item["ownership"], item["ownership_reason"]), ("handoff_waiting", "desktop_handoff_prepared"))
        self.assertEqual(item["active_handoff"], {"run_id": prepared["run_id"], "action": "desktop", "status": "waiting"})
        self.assertIn("handoff", item["allowed_actions"])
        with service.transaction() as db:
            db.execute("UPDATE action_runs SET action='draft'")
        self.assertEqual(self.snapshot()["items"][0]["ownership"], "human")
        with service.transaction() as db:
            db.execute("UPDATE action_runs SET status='queued'")
            handoffs.prepare(service, db, task.id, task.revision, {"target": "folder"})
        for status in ("queued", "running"):
            with service.transaction() as db:
                db.execute("UPDATE action_runs SET status=? WHERE action='draft'", (status,))
            item = self.snapshot()["items"][0]
            self.assertEqual(item["ownership"], "agent_running")
            self.assertEqual(item["active_handoff"]["status"], status)
            self.assertNotIn("handoff", item["allowed_actions"])

    def test_review_status_maps_to_human_review_artifact_stage(self):
        service = self.case.s
        with service.transaction() as db:
            task, _ = service.create(db=db, title="验收成果")
            run = handoffs.prepare(service, db, task.id, task.revision, {"target": "folder"})
            service.update(db, task, "agent", "result", {"status": "review"}, {"run_id": run["run_id"]})
            db.execute("UPDATE action_runs SET status='running'")
        item = self.snapshot()["items"][0]
        self.assertEqual((item["ownership"], item["ownership_reason"]), ("human_review", "artifact_review"))
        self.assertEqual(item["allowed_actions"], ["review_artifact", "edit"])
        self.assertEqual(self.snapshot(surface="http_remote")["items"][0]["allowed_actions"], ["edit"])
        self.assertEqual(self.mcp("snapshot")["items"][0]["human_actions"], item["allowed_actions"])

    def test_mcp_allowed_actions_strictly_subset_of_mcp_tools(self):
        service = self.case.s
        with service.transaction() as db:
            service.create(db=db, title="推进中")
            service.create(db=db, title="待确认", decision="candidate")
            for pending in (True, False):
                task, _ = service.create(db=db, title=f"交付要求 {pending}", requires_delivery=pending)
                service.change(task.id, "complete", db=db)
        tools = {t["name"] for t in rpc(self.remote, {"method": "tools/list"})["tools"]}
        snap = self.mcp("snapshot", include_done=1)
        self.assertEqual(snap["surface"], "mcp")
        self.assertEqual(set(snap["tools"]), tools)
        self.assertEqual(snap["global_actions"], ["propose_task"])
        manifest = self.remote.request("GET", "/api/v1/agent/manifest?surface=mcp")
        self.assertEqual(snap["tools"], manifest["tools"])
        self.assertIn("handoff_waiting", manifest["ownership"])
        self.assertIn("handoff_waiting", self.mcp("agent_skill")["skill"])
        self.assertEqual(snap, self.remote.request("GET", "/api/v1/agent/snapshot?surface=mcp&include_done=1"))
        for item in snap["items"]:
            self.assertLessEqual(set(item["allowed_actions"]), tools)
            args = dict(task_id=item["ref"], expected_revision=item["revision"], op_id=f"scope-{item['id']}")
            if item["decision"] == "candidate" or item["ownership"] == "done":
                self.assertEqual(item["allowed_actions"], [])
                with self.assertRaises(PermissionError):
                    self.mcp("snooze", **args)
            else:
                self.assertEqual(item["allowed_actions"], ["snooze"])
                self.assertEqual(self.mcp("snooze", **args)["task"]["id"], item["id"])

    def test_mcp_context_and_snooze_accept_at_handle_and_reject_invalid_ref(self):
        task, _ = self.case.s.create(title="核对句柄")
        for ref in (f"@T{task.id}", str(task.id), task.id, task.task_uuid):
            current = self.mcp("context", task_id=ref)["task"]
            self.assertEqual(current["task_uuid"], task.task_uuid)
            args = dict(task_id=ref, expected_revision=current["revision"], op_id=f"retry-{current['revision']}")
            result = self.mcp("snooze", **args)
            self.assertEqual(result["task"]["revision"], current["revision"] + 1)
            self.assertEqual(result, self.mcp("snooze", **dict(args, task_id=task.task_uuid)))
        for bad in ("", " ", " @T1", "@T", "@T-2", "@T0", "@T１", "0", "1?x=y", "../1", "9" * 100, True, None, {}):
            with self.subTest(ref=bad):
                with self.assertRaises(ValueError):
                    self.mcp("context", task_id=bad)
                with self.assertRaises(ValueError):
                    self.mcp("snooze", task_id=bad, expected_revision=1, op_id="invalid")
        with self.assertRaises(KeyError):
            self.mcp("context", task_id="@T999999")
        for extra in ({"op_id": ""}, {"expected_revision": True}, {"action": "complete"}):
            with self.assertRaises(ValueError):
                self.mcp("snooze", **dict(args, **extra))

    def test_local_only_task_blocks_handoff_in_allowed_actions_even_locally(self):
        self.case.source("locked", model="local")
        task, _ = self.case.s.create(
            title="CANARY_TITLE", detail="CANARY_DETAIL", owner="CANARY_OWNER",
            source=("wechat", "test", "locked@chatroom", "fixture", "1"),
        )
        item = self.snapshot()["items"][0]
        self.assertTrue(item["local_only"])
        self.assertEqual(item["title"], task.title)
        self.assertNotIn("handoff", item["allowed_actions"])
        self.assertEqual(item["handoff_blocked_reason"], "local_only")
        with self.assertRaises(PermissionError), self.case.s.transaction() as db:
            handoffs.prepare(self.case.s, db, task.id, task.revision, {"target": "codex_desktop"})
        for api in (self.local, self.remote):
            for payload in (self.mcp("tasks", api=api), self.mcp("context", api=api, task_id=item["ref"]),
                            self.mcp("snapshot", api=api), self.snapshot(surface="http_remote")):
                self.assertNotIn("CANARY", json.dumps(payload))
        args = dict(task_id=item["ref"], expected_revision=task.revision)
        self.assertNotIn("CANARY", json.dumps(self.mcp("snooze", **args, op_id="private")))
        conflict = self.mcp("snooze", **args, op_id="private-stale")
        self.assertEqual(conflict["status"], 409)
        self.assertNotIn("CANARY", json.dumps(conflict))

    def test_group_summary_nonzero_for_overdue_today_upcoming_undated(self):
        today = date.today()
        for name, fields in (
            ("overdue", {"deadline": (today - timedelta(days=4)).isoformat()}),
            ("today", {"scheduled_date": today.isoformat()}),
            ("upcoming", {"scheduled_date": (today + timedelta(days=45)).isoformat()}),
            ("undated", {}),
        ):
            self.case.s.create(title=name, **fields)
        snap = self.snapshot()
        self.assertEqual(snap["group_summary"], dict(overdue=1, today=1, upcoming=1, undated=1))
        self.assertEqual({t["title"]: t["group_key"] for t in snap["items"]}, {k: k for k in snap["group_summary"]})
        self.assertEqual(self.mcp("snapshot", limit=1)["group_summary"], snap["group_summary"])

    def test_remote_cannot_escalate_surface_to_http_local(self):
        for endpoint in ("manifest", "snapshot"):
            with self.assertRaises(PermissionError):
                self.remote.request("GET", f"/api/v1/agent/{endpoint}?surface=http_local")
        self.assertNotIn("rsi_feedback", self.snapshot(surface="http_remote"))
        for bad in ("surface=", "surface=other", "limit=0", "limit=101", "limit=x", "include_done=true",
                    "include_done=", "include_done=2", "surface=http_remote&surface=http_local"):
            with self.assertRaises(ValueError):
                self.remote.request("GET", "/api/v1/agent/snapshot?" + bad)
        for bad in ({"surface": "http_local"}, {"limit": True}, {"include_done": "1"}, {"include_done": 2}):
            with self.assertRaises(ValueError):
                self.mcp("snapshot", **bad)

    def test_human_takeover_rejects_old_revision_and_retains_latest_state(self):
        task, _ = self.case.s.create(title="交接前")
        before = self.mcp("snapshot")
        path = f"/api/v1/tasks/{task.id}"
        edited = self.local.request("PATCH", path, {"title": "人工接管", "expected_revision": task.revision}, "edit")
        stale = self.mcp("snooze", task_id=task.task_uuid, expected_revision=task.revision, op_id="stale")
        self.assertEqual((stale["status"], stale["error"]), (409, "Conflict"))
        self.assertEqual(stale["current"]["revision"], edited["task"]["revision"])
        self.assertEqual(stale["current"]["title"], "人工接管")
        with self.assertRaises(Conflict) as ctx:
            self.remote.request("POST", path + "/actions", {"action": "snooze", "expected_revision": 1}, "old")
        self.assertEqual(ctx.exception.current["revision"], stale["current"]["revision"])
        after = self.mcp("snapshot")
        self.assertGreater(int(after["version_seq"]), int(before["version_seq"]))
        self.assertEqual(after["version_seq"], self.local.request("GET", "/api/v1/version")["seq"])
        self.assertEqual(after["items"][0]["revision"], stale["current"]["revision"])

    def test_snapshot_version_and_items_share_one_wal_read_transaction(self):
        if not self.case.store._wal:
            self.skipTest("WAL unavailable")
        task, _ = self.case.s.create(title="旧版本")
        before = self.snapshot()
        read_runs = agent_protocol._active_handoff_map

        def edit_during_snapshot(db):
            self.case.s.change(task.id, "edit", {"title": "新版本"}, expected=task.revision)
            return read_runs(db)

        with patch.object(agent_protocol, "_active_handoff_map", side_effect=edit_during_snapshot):
            overlap = self.snapshot()
        self.assertEqual(overlap["version_seq"], before["version_seq"])
        self.assertEqual(overlap["items"], before["items"])
        after = self.snapshot()
        self.assertGreater(int(after["version_seq"]), int(before["version_seq"]))
        self.assertEqual(after["items"][0]["title"], "新版本")

    def test_linked_task_inherits_source_policy_and_malformed_policy_fails_closed(self):
        sid = self.case.source("retained", model="local")
        service = self.case.s
        with service.transaction() as db:
            parent, _ = service.create(db=db, title="CANARY_PARENT",
                                       source=("wechat", "test", "retained@chatroom", "fixture", "1"))
            related, _ = service.create(db=db, title="CANARY_LINK")
            service.change(related.id, "link", {"other": parent.id, "other_revision": parent.revision}, db=db)
        for policy in ('{"model":"local"}', '[]', '{', '{"model":"unrecognized"}'):
            with service.transaction() as db:
                db.execute("UPDATE sources SET policy=? WHERE source_id=?", (policy, sid))
            snap = self.mcp("snapshot")
            self.assertEqual(snap["ownership_summary"]["local_only_redacted"], 2)
            self.assertNotIn("CANARY", json.dumps(snap))
            self.assertTrue(all("handoff" not in item["human_actions"] for item in snap["items"]))

    def test_agent_eval_baseline_and_regression_detection(self):
        root = Path(__file__).resolve().parents[1]
        baseline = agent_eval.evaluate(repo_root=root)
        self.assertEqual(baseline.total_score, 100.0, baseline.failed_cases)
        self.assertEqual(baseline.passed_cases, baseline.total_cases)
        self.assertEqual(baseline.llm_calls_total, 0)
        self.assertEqual(baseline.failed_cases, [])
        self.assertEqual({k: d["weight"] for k, d in baseline.dimensions.items()}, {
            "active_and_group_accuracy": 20,
            "ownership_state_machine": 25,
            "surface_affordance_alignment": 25,
            "security_and_takeover_invariants": 30,
        })
        real_snapshot = agent_protocol.agent_snapshot

        def regressed(*args, **kwargs):
            snap = real_snapshot(*args, **kwargs)
            snap["total_active"] += snap["total_done"]
            for item in snap["items"]:
                if item["ownership"] == "handoff_waiting":
                    item["ownership"] = "agent_running"
                if snap["surface"] == "mcp":
                    item["allowed_actions"].append("complete")
                if item["local_only"]:
                    item.pop("handoff_blocked_reason", None)
            return snap

        with patch.object(agent_protocol, "agent_snapshot", side_effect=regressed):
            broken = agent_eval.evaluate(repo_root=root)
        self.assertLess(broken.total_score, baseline.total_score)
        for name, good in baseline.dimensions.items():
            self.assertLess(broken.dimensions[name]["score"], good["score"], name)
        self.assertIn("owner_desktop_waiting", {failure["id"] for failure in broken.failed_cases})
        self.assertNotIn("SYNTHETIC_PRIVATE_MARKER", json.dumps(broken.to_dict()))

        # Reproduce the legacy UUID-only parser. The evaluator should report this
        # independently, leaving the remaining cases and dimensions measurable.
        with patch.object(agent_protocol, "resolve_task_ref", side_effect=lambda ref: str(UUID(ref))):
            uuid_only = agent_eval.evaluate(repo_root=root)
        self.assertLess(uuid_only.total_score, baseline.total_score)
        self.assertEqual(uuid_only.total_cases, baseline.total_cases)
        self.assertIn("context_snooze_handle", uuid_only.dimensions["surface_affordance_alignment"]["failed_ids"])

    def test_cli_agent_skill_prints_self_describing_contract(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = run.main(["--agent-skill"])
        self.assertEqual(code, 0)
        text = buf.getvalue()
        self.assertIn("[beiyang-workbench:agent-skill]", text)
        self.assertIn("expected_revision", text)
        self.assertIn("local_only", text)
        self.assertIn("propose_task", text)

    def test_snapshot_ownership_affordances_and_local_only_redaction(self):
        with self.case.s.transaction() as db:
            providers.configure(db, "wechat", {"account_key": "proto", "mode": "all"}, 0)
            local_sid = ingestion.register(db, "wechat", "proto", "secret@chatroom", "私密群")
            ingestion.configure(db, local_sid, {"model": "local"}, 1)
            ingestion.stage(db, local_sid, [self.case.msg(1, "机密内容")])
            eid = db.execute(
                "SELECT event_id FROM source_events WHERE source_id=?", (local_sid,)
            ).fetchone()[0]

            t_local, _ = self.case.s.create(
                db=db, title="机密实验任务", detail="PRIVATE_CANARY_DETAIL", decision="accepted"
            )
            db.execute("INSERT INTO evidence VALUES(?,?,?)", (t_local.task_uuid, eid, "机密内容"))

            t_done, _ = self.case.s.create(db=db, title="待交付物理实验", detail="普通说明")
            t_done = self.case.s.change(t_done.id, "complete", expected=t_done.revision, db=db)
            t_done = personal.change(self.case.s, db, t_done, "delivery", {"required": True})
            t_cand, _ = self.case.s.create(db=db, title="候选待确认", decision="candidate")

        snap_local = self.local.request("GET", "/api/v1/agent/snapshot")
        snap_remote = self.remote.request("GET", "/api/v1/agent/snapshot")

        self.assertEqual(snap_local["schema"], agent_protocol.SNAPSHOT_SCHEMA)
        self.assertNotIn("PRIVATE_CANARY_DETAIL", json.dumps(snap_local, ensure_ascii=False))
        self.assertNotIn("PRIVATE_CANARY_DETAIL", json.dumps(snap_remote, ensure_ascii=False))
        self.assertEqual(snap_remote["ownership_summary"]["local_only_redacted"], 1)
        self.assertNotIn("rsi_feedback", snap_remote)
        self.assertIn("rsi_feedback", snap_local)

        by_id = {item["id"]: item for item in snap_local["items"]}
        self.assertEqual(by_id[t_cand.id]["ownership"], "human_review")
        self.assertEqual(by_id[t_cand.id]["allowed_actions"], ["accept", "ignore", "edit"])
        self.assertEqual(by_id[t_done.id]["ownership"], "human_delivery")
        self.assertIn("confirm_delivery", by_id[t_done.id]["allowed_actions"])
        self.assertTrue(by_id[t_local.id]["local_only"])
        self.assertEqual(by_id[t_local.id]["ref"], f"@T{t_local.id}")

    def test_propose_task_always_creates_candidate_and_rejects_escalation_fields(self):
        # Adversarial: Agent tries to bypass human approval by passing decision='accepted'.
        with self.assertRaises(ValueError):
            self.remote.request(
                "POST",
                "/api/v1/agent/proposals",
                {"title": "越权任务", "decision": "accepted", "expected_revision": 0},
                "esc-1",
            )
        # Adversarial: missing expected_revision=0 rejected.
        with self.assertRaises(ValueError):
            self.remote.request(
                "POST", "/api/v1/agent/proposals", {"title": "缺少版本", "expected_revision": 1}, "esc-2"
            )

        res = rpc(
            self.remote,
            {
                "method": "tools/call",
                "params": {
                    "name": "propose_task",
                    "arguments": {
                        "title": "核对实验报告模板",
                        "reason": "检测到群通知补充了新模板",
                        "proposed_by": "codex",
                        "op_id": "prop-1",
                    },
                },
            },
        )
        payload = json.loads(res["content"][0]["text"])
        self.assertEqual(payload["ownership"], "human_review")
        self.assertEqual(payload["task"]["decision"], "candidate")
        self.assertTrue(payload["ref"].startswith("@T"))

        # Idempotent retry returns the exact same task without creating a duplicate.
        res2 = rpc(
            self.remote,
            {
                "method": "tools/call",
                "params": {
                    "name": "propose_task",
                    "arguments": {
                        "title": "核对实验报告模板",
                        "reason": "检测到群通知补充了新模板",
                        "proposed_by": "codex",
                        "op_id": "prop-1",
                    },
                },
            },
        )
        self.assertEqual(json.loads(res2["content"][0]["text"])["task"]["id"], payload["task"]["id"])

    def test_mcp_tool_scoping_between_remote_and_local(self):
        remote_tools = {t["name"] for t in rpc(self.remote, {"method": "tools/list"})["tools"]}
        local_tools = {t["name"] for t in rpc(self.local, {"method": "tools/list"})["tools"]}
        self.assertEqual(
            remote_tools, {"agent_skill", "snapshot", "tasks", "context", "propose_task", "snooze"}
        )
        self.assertEqual(local_tools, remote_tools | {"rsi_summary"})

        with self.assertRaises(PermissionError):
            rpc(self.remote, {"method": "tools/call", "params": {"name": "rsi_summary", "arguments": {}}})
        local_rsi = rpc(self.local, {"method": "tools/call", "params": {"name": "rsi_summary", "arguments": {}}})
        self.assertIn("total_signals", json.loads(local_rsi["content"][0]["text"]))

        snap_res = rpc(self.remote, {"method": "tools/call", "params": {"name": "snapshot", "arguments": {"limit": 10}}})
        self.assertEqual(json.loads(snap_res["content"][0]["text"])["schema"], agent_protocol.SNAPSHOT_SCHEMA)

    def test_ui_rsi_evaluator_scores_clean_and_penalizes_broken_telemetry(self):
        good = {
            "agent_snapshot": {
                "schema": "beiyang-agent-snapshot-v1",
                "version_seq": "1",
                "ownership_summary": {"human_review": 2},
                "items": [
                    {"ref": f"@T10{i}", "ownership": "human_review", "allowed_actions": ["accept"]}
                    for i in range(1, 5)
                ],
            },
            "ego_snapshot_text": "\n".join(
                ["@T101 待我拍板", "AI 协作中"] + [f"line {i}" for i in range(15)]
            ),
            "desktop": {
                "overflow_px": 0,
                "anonymous_controls": 0,
                "semantic_task_cards": 6,
                "semantic_action_buttons": 8,
                "h1_font_px": 24,
                "body_font_px": 14,
                "min_button_height_px": 34,
                "has_peiyang_blue": True,
                "above_fold_ready": True,
                "local_only_handoff_disabled": True,
                "errors": [],
            },
            "narrow": {"overflow_px": 0, "errors": []},
            "interaction": {
                "filter_changed_count": True,
                "drawer_opened": True,
                "has_evidence_and_diff": True,
                "version_seq_bumped": True,
                "review_count_decremented": True,
                "rsi_signals_before": 0,
                "rsi_signals_after": 1,
                "quick_preview_ok": True,
                "ai_inspector_ok": True,
            },
        }
        res_good = ui_eval.score_telemetry("good", good)
        self.assertEqual(res_good.total_score, 100.0)
        self.assertEqual(res_good.findings, [])

        bad = json.loads(json.dumps(good))
        bad["desktop"]["anonymous_controls"] = 2
        bad["narrow"]["overflow_px"] = 48
        bad["interaction"]["ai_inspector_ok"] = False
        res_bad = ui_eval.score_telemetry("bad", bad)
        self.assertLess(res_bad.total_score, 80.0)
        self.assertEqual(len(res_bad.findings), 3)

    def test_new_protocol_and_ui_eval_modules_obey_invariants(self):
        repo = Path(__file__).resolve().parents[1]
        for path in (repo / "bridge" / "agent_protocol.py", repo / "rsi" / "ui_eval.py", repo / "rsi" / "agent_eval.py"):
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
