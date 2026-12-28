"""End-to-end collaboration in disposable workbench stores."""

from concurrent.futures import ThreadPoolExecutor
from importlib.util import find_spec
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Barrier
import unittest
from uuid import uuid4

from bridge import agent_protocol, agent_work, handoffs, ingestion, providers
from bridge.storage import InboxStore
from bridge.task_api import TaskAPI
from bridge.workbench_cli import rpc
from tests import test_recent_queue


def request(name, **args):
    return {"method": "tools/call", "params": {"name": name, "arguments": args}}


class AgentWorkTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_recent_queue.RecentQueue()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.store = self.fixture.store
        self.s = self.store.service
        self.api = TaskAPI(self.store)
        self.desktop = TaskAPI(self.store, local=True)
        self.task = self.s.create(title="草稿", requires_delivery=True)[0]
        self.args = self.claim_args(self.task)

    @staticmethod
    def claim_args(task):
        return dict(task_id=f"@T{task.id}", expected_revision=task.revision,
                    work_key=str(uuid4()), op_id=str(uuid4()))

    def tool(self, name, **args):
        r = rpc(self.api, request(name, **args), collaboration=True)
        return json.loads(r["content"][0]["text"])

    def progress(self, receipt, **extra):
        return {**self.args, "op_id": str(uuid4()), "run_id": receipt["run_id"],
                "expected_step": receipt["step"], "summary": "核对了初稿", **extra}

    def test_opt_in_only(self):
        for enabled in (False, True):
            tools = rpc(self.api, {"method": "tools/list"}, collaboration=enabled)["tools"]
            self.assertEqual(len(tools), 10 if enabled else 6)
            self.assertEqual("resolve_event" in {t["name"] for t in tools}, enabled)
            for item in tools:
                if item["name"] == "snapshot":
                    self.assertEqual("claimable_only" in item["inputSchema"]["properties"], enabled)
                if item["name"] in agent_work.TOOLS:
                    self.assertFalse(item["annotations"]["readOnlyHint"])
                    self.assertTrue(item["annotations"]["idempotentHint"])
                    self.assertFalse(item["inputSchema"]["additionalProperties"])
        guide = self.tool("agent_skill")["skill"]
        self.assertIn("scripts/beiyang_mcp.py", guide)
        self.assertIn(", ".join(t["name"] for t in tools), guide)
        with self.assertRaises(PermissionError):
            rpc(self.api, request("claim_task", **self.args))
        with self.assertRaises(ValueError):
            rpc(self.api, request("snapshot", claimable_only=1))
        with self.assertRaises(ValueError):
            self.api.request("GET", "/api/v1/agent/snapshot?surface=mcp&claimable_only=1")
        with self.assertRaises(PermissionError):
            agent_protocol.agent_snapshot(self.store, surface="http_remote", collaboration=True)
        for invalid in (True, 2, "1"):
            with self.assertRaises(ValueError):
                self.tool("snapshot", claimable_only=invalid)

    def test_queue_only_offers_eligible_and_does_not_skip_past_limit(self):
        self.s.create(title="草案", decision="candidate")
        self.s.create(title="已提交", submission_status="submitted")
        for action in ("start", "complete", "cancel", "defer"):
            self.s.change(self.s.create(title=action)[0].id, action)
        with self.s.transaction() as db:
            self.s.update(db, self.s.create(title="验收", db=db)[0], "user", "edit", {"status": "review"})
            waiting = self.s.create(title="已交接", db=db)[0]
            handoffs.prepare(self.s, db, waiting.id, waiting.revision, {"target": "folder"})
        with self.assertRaises(PermissionError):
            self.tool("claim_task", **self.claim_args(self.s.create(title="人工核对", decision="candidate")[0]))
        self.assertEqual(self.tool("claim_task", **self.claim_args(waiting))["error_code"], "task_busy")
        page = self.tool("snapshot", view="compact", limit=1, claimable_only=1)
        self.assertEqual(page["matched"], 1)
        self.assertEqual(page["items"][0]["ref"], self.args["task_id"])
        self.assertIn("claim_task", page["items"][0]["allowed_actions"])

    def test_two_agents_and_desktop_are_mutually_exclusive(self):
        barrier = Barrier(2)

        def claim(_):
            barrier.wait(timeout=10)
            return self.tool("claim_task", **self.claim_args(self.task))

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(claim, range(2)))
        self.assertCountEqual([r.get("error_code", r["status"]) for r in results], ["running", "task_busy"])
        self.assertEqual(self.tool("snapshot", claimable_only=1)["matched"], 0)
        ctx = self.tool("context", task_id=self.task.id)["task"]
        self.assertEqual(ctx["ownership"], "agent_running")
        self.assertEqual(ctx["allowed_actions"], [])
        self.assertEqual(ctx["active_handoff"]["step"], 0)
        with self.assertRaises(agent_work.WorkConflict):
            self.desktop.actions.start(self.task.id, self.task.revision, "explain", "desktop")
        with self.assertRaises(agent_work.WorkConflict), self.s.transaction() as db:
            handoffs.prepare(self.s, db, self.task.id, self.task.revision, {"target": "folder"})
        self.assertEqual(self.tool("snooze", task_id=self.task.id, expected_revision=1,
                                   op_id="snooze")["error_code"], "task_busy")

    def test_progress_receipts_and_human_verification(self):
        first = self.tool("claim_task", **self.args)
        self.assertEqual(first, self.tool("claim_task", **self.args))
        update = self.progress(first, summary="已校对 abc@example.org https://example.org/a")
        for bad in (dict(summary=self.args["work_key"]), dict(summary=" "), dict(expected_step=True),
                    dict(summary="a" * 241), dict(status="success"), dict(summary=r"材料在 D:\drafts\one"),
                    dict(summary=r"位置 \\server\folder"), dict(summary="secret=TEST_CANARY")):
            with self.assertRaises(ValueError):
                self.tool("report_progress", **{**update, **bad})
        with self.assertRaises(PermissionError):
            self.tool("report_progress", **dict(update, work_key=str(uuid4())))
        second = self.tool("report_progress", **update)
        self.assertEqual(second, self.tool("report_progress", **update))
        self.assertEqual(second["step"], 1)
        ctx = self.tool("context", task_id=self.task.id)["task"]
        self.assertIn("已校对", ctx["last_report"]["message"])
        self.assertNotIn("example.org", str(ctx))
        self.assertNotIn(self.args["work_key"], str(ctx))
        legacy = rpc(self.api, request("context", task_id=self.task.id))
        self.assertNotIn("last_report", str(legacy))
        self.assertEqual(self.tool("report_progress", **dict(update, summary="内容变化"))["error_code"],
                         "idempotency_conflict")
        self.assertEqual(self.tool("report_progress", **self.progress(first))["error_code"], "stale_progress")
        self.assertEqual(self.tool("claim_task", **self.args)["error_code"], "stale_progress")
        end = self.progress(second, outcome="ready")
        receipt = self.tool("finish_claim", **end)
        self.assertEqual(receipt, self.tool("finish_claim", **end))
        self.assertEqual(receipt["next_calls"], [])
        run = self.desktop.request("GET", "/api/v1/runs/" + first["run_id"])
        self.assertEqual(run["progress"].count("已校对"), 1)
        self.assertIn("请人工核对", run["progress"])
        with self.store._connect() as db:
            saved = str([tuple(r) for r in db.execute("SELECT * FROM commands")]) + str(run)
        for private in ("example.org", self.args["work_key"]):
            self.assertNotIn(private, saved + str(first) + str(second))
        self.assertEqual(self.s.get(self.task.id), self.task)
        self.assertEqual(self.tool("snapshot", claimable_only=1)["matched"], 0)
        self.assertEqual(self.tool("context", task_id=self.task.id)["task"]["next_step"]["actor"], "human")

    def test_takeover_cannot_be_undone_by_old_receipt(self):
        first = self.tool("claim_task", **self.args)
        self.desktop.request("POST", f"/api/v1/runs/{first['run_id']}/cancel",
                             {"expected_revision": self.task.revision}, "stop")
        self.assertEqual(self.tool("report_progress", **self.progress(first))["error_code"], "claim_ended")
        self.assertEqual(self.tool("claim_task", **self.args)["error_code"], "claim_ended")
        self.assertEqual(self.tool("snapshot", claimable_only=1)["matched"], 0)
        changed = self.s.change(self.task.id, "edit", {"title": "新版本"})
        second = self.tool("claim_task", **self.claim_args(changed))
        self.s.change(changed.id, "complete")
        self.assertEqual(self.desktop.actions.get(second["run_id"])["status"], "cancelled")
        result = self.tool("finish_claim", **self.progress(second, outcome="ready", expected_revision=changed.revision))
        self.assertEqual(result["error_code"], "revision_conflict")

    @unittest.skipUnless(find_spec("playwright"), "Playwright not installed")
    def test_workbench_displays_live_report_and_cancels_claim(self):
        from rsi import ui_probe

        first = self.tool("claim_task", **self.args)
        errors = []
        with ui_probe._serve(self.store) as server, ui_probe._browser() as browser:
            page = ui_probe._page(browser, *server, errors)
            page.locator(f"#list .body[data-task='{self.task.task_uuid}']").click()
            stop = page.locator(f"#progress [data-cancel='{first['run_id']}']")
            stop.wait_for()
            second = self.tool("report_progress", **self.progress(first, summary="已完成合成样例校对"))
            page.locator("#progress").filter(has_text="已完成合成样例校对").wait_for(timeout=15000)
            stop.click()
            stop.wait_for(state="detached")
            self.assertEqual(self.tool("report_progress", **self.progress(second))["error_code"], "claim_ended")
            self.assertEqual(self.s.get(self.task.id), self.task)
            self.assertFalse(errors)

    def test_recovery_renewal_expiry_and_reclaim(self):
        first = self.tool("claim_task", **self.args)
        with self.s.transaction() as db:
            db.execute("UPDATE action_runs SET pid=0,updated_at=datetime(updated_at,'-20 minutes')")
            self.assertEqual(agent_work.busy_count(db), 1)
        self.desktop.actions.recover()
        prior = self.tool("context", task_id=self.task.id)["task"]["active_handoff"]
        second = self.tool("report_progress", **self.progress(first))
        self.assertGreater(second["expires_at"], prior["expires_at"])
        with self.s.transaction() as db:
            db.execute("UPDATE action_runs SET updated_at=datetime(updated_at,'-31 minutes')")
        self.assertEqual(self.tool("snapshot", claimable_only=1)["matched"], 1)
        self.assertEqual(self.desktop.actions.get(first["run_id"])["status"], "cancelled")
        reports = self.desktop.request("GET", f"/api/v1/tasks/{self.task.id}/runs")
        self.assertEqual(reports["runs"][0]["status"], "cancelled")
        with self.store._connect() as db:
            self.assertEqual(agent_work.busy_count(db), 0)
            self.assertEqual(db.execute("SELECT status FROM action_runs").fetchone()[0], "running")
        self.assertEqual(self.tool("report_progress", **self.progress(second))["error_code"], "claim_ended")
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT status FROM action_runs").fetchone()[0], "cancelled")
        self.desktop.actions.recover()
        self.args = self.claim_args(self.task)
        new = self.tool("claim_task", **self.args)
        self.assertNotEqual(first["run_id"], new["run_id"])
        self.assertEqual(self.desktop.actions.get(first["run_id"])["status"], "cancelled")
        self.assertEqual(self.tool("finish_claim", **self.progress(new, outcome="blocked"))["status"], "cancelled")
        self.assertEqual(self.tool("snapshot", claimable_only=1)["matched"], 0)

    def test_source_revocation_is_permanent_for_current_run(self):
        t = self.s.create(title="CANARY", source=("wechat", "test", "demo@chatroom", "f", "1"))[0]
        self.args = self.claim_args(t)
        first = self.tool("claim_task", **self.args)
        self.tool("report_progress", **self.progress(first, summary="CANARY_NOTE"))
        with self.s.transaction() as db:
            db.execute("UPDATE sources SET policy=?", ('{"collection":"paused"}',))
        for result in (self.tool("snapshot"), self.tool("tasks"), self.tool("context", task_id=t.id)):
            self.assertNotIn("CANARY", str(result))
        with self.assertRaises(PermissionError):
            self.tool("report_progress", **self.progress(first))
        self.assertEqual(self.desktop.actions.get(first["run_id"])["status"], "cancelled")
        with self.s.transaction() as db:
            db.execute("UPDATE sources SET policy='{}'")
        self.assertEqual(self.tool("report_progress", **self.progress(first))["error_code"], "claim_ended")
        self.fixture.source("secret", model="local")
        a = self.s.create(title="CANARY_PARENT", source=("wechat", "test", "secret@chatroom", "f", "2"))[0]
        self.s.change(a.id, "link", dict(other=t.id, other_revision=t.revision))
        self.assertNotIn("CANARY", str(self.tool("snapshot")))
        with self.assertRaises(PermissionError):
            self.tool("claim_task", **self.claim_args(self.s.get(t.id)))

    def test_older_desktop_handoff_preempts_a_worker(self):
        first = self.tool("claim_task", **self.args)
        # An installed pre-collaboration client can still prepare an independent folder.
        with self.s.transaction() as db:
            db.execute("""INSERT INTO action_runs(run_id,task_id,input_revision,manifest_hash,action,agent,
                          scope,status,created_at,updated_at,pid)
                          SELECT ?,task_id,input_revision,'','desktop','codex_desktop','legacy','waiting',
                                 created_at,updated_at,pid FROM action_runs WHERE run_id=?""",
                       (str(uuid4()), first["run_id"]))
        self.assertEqual(self.tool("context", task_id=self.task.id)["task"]["ownership"], "handoff_waiting")
        self.assertEqual(self.desktop.actions.get(first["run_id"])["status"], "cancelled")
        with self.s.transaction() as db:
            db.execute("UPDATE action_runs SET status='cancelled' WHERE action='desktop'")
        self.assertNotIn("claim_task", self.tool("context", task_id=self.task.id)["task"]["allowed_actions"])
        self.assertEqual(self.tool("finish_claim", **self.progress(first, outcome="ready"))["error_code"], "claim_ended")
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT status FROM action_runs WHERE action='agent_claim'").fetchone()[0],
                             "cancelled")

    def test_reopening_source_or_provider_never_reactivates_a_claim(self):
        for index, path in enumerate(("source", "provider", "older_desktop")):
            t = self.s.create(title=path, source=("wechat", "test", "demo@chatroom", "f", str(index)))[0]
            self.args = self.claim_args(t)
            first = self.tool("claim_task", **self.args)
            with self.s.transaction() as db:
                if path == "source":
                    ingestion.configure(db, self.fixture.sid, {"model": "local"}, 1)
                    ingestion.configure(db, self.fixture.sid, {"model": "configured"}, 2)
                elif path == "provider":
                    rev = providers.rule(db, "wechat", "test")["revision"]
                    providers.configure(db, "wechat", dict(account_key="test", mode="selected"), rev)
                    providers.configure(db, "wechat", dict(account_key="test", mode="all"), rev + 1)
                else:
                    # A pre-collaboration installation only increments the source revision.
                    db.execute("UPDATE sources SET revision=revision+2 WHERE source_id=?", (self.fixture.sid,))
                if path != "older_desktop":
                    state = db.execute("SELECT status FROM action_runs WHERE run_id=?", (first["run_id"],))
                    self.assertEqual(state.fetchone()[0], "cancelled")
            self.assertEqual(self.tool("report_progress", **self.progress(first))["error_code"], "claim_ended")

    def test_expiry_precedes_cancel_on_both_desktop_routes(self):
        for path in ("desktop", "web"):
            claim = self.tool("claim_task", **self.claim_args(self.task))
            rid = claim["run_id"]
            with self.s.transaction() as db:
                db.execute("UPDATE action_runs SET updated_at=datetime(updated_at,'-31 minutes') WHERE run_id=?", (rid,))
            if path == "desktop":
                self.desktop.actions.cancel(rid)
            else:
                self.desktop.request("POST", f"/api/v1/runs/{rid}/cancel", {"expected_revision": 1}, "stop")
            row = self.desktop.actions.get(rid)
            self.assertEqual((row["status"], json.loads(row["scope"])["outcome"]), ("cancelled", "expired"))
            self.assertEqual(self.tool("snapshot", claimable_only=1)["matched"], 1)

    def test_entrypoint_refuses_partial_schema_without_migrating(self):
        with self.s.transaction() as db:
            db.execute("ALTER TABLE reminders RENAME COLUMN lease_until TO old_lease")
        with self.assertRaises(RuntimeError):
            InboxStore(self.store.db_path, existing_only=True)
        with self.store._connect() as db:
            self.assertNotIn("lease_until", {r["name"] for r in db.execute("PRAGMA table_info(reminders)")})

    def test_real_entrypoint_reconnect_and_missing_database(self):
        root = self.fixture.root
        target = root / "inbox.db"
        with self.assertRaises(sqlite3.OperationalError):
            InboxStore(target, existing_only=True)
        self.assertFalse(target.exists())
        store = InboxStore(target)
        task = store.service.create(title="合成数据")[0]
        self.args = self.claim_args(task)
        script = Path(__file__).resolve().parents[1] / "scripts/beiyang_mcp.py"

        def send(*requests):
            wire = "".join(json.dumps(dict(r, id=i, jsonrpc="2.0")) + "\n" for i, r in enumerate(requests))
            proc = subprocess.run([sys.executable, "-I", "-B", str(script)], input=wire,
                                  env=dict(os.environ, WECHAT_BRIDGE_DATA_DIR=str(root)), cwd=root,
                                  text=True, encoding="utf-8", capture_output=True, timeout=25)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return [json.loads(line) for line in proc.stdout.splitlines()]

        init, tools, claim = send({"method": "initialize"}, {"method": "tools/list"}, request("claim_task", **self.args))
        self.assertIn("claim_task", init["result"]["instructions"])
        self.assertEqual(len(tools["result"]["tools"]), 10)
        receipt = json.loads(claim["result"]["content"][0]["text"])
        denied, ok = send(request("report_progress", **self.progress(receipt, work_key=str(uuid4()))),
                          request("finish_claim", **self.progress(receipt, outcome="returned")))
        self.assertEqual(denied["error"]["code"], -32003)
        self.assertEqual(json.loads(ok["result"]["content"][0]["text"])["status"], "cancelled")
        self.assertEqual(store.service.get(task.id), task)
