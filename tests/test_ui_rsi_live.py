"""Track C contracts, using only disposable stores and a loopback workbench."""

from __future__ import annotations

from copy import deepcopy
from http.client import HTTPConnection
from importlib.util import find_spec
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from rsi import ui_eval, ui_probe


HAS_PLAYWRIGHT = find_spec("playwright") is not None


def telemetry():
    view = dict(overflow_px=0, anonymous_controls=0, semantic_task_cards=5, semantic_action_buttons=12,
                h1_font_px=21, body_font_px=14, min_button_height_px=32, min_contrast=4.6,
                has_peiyang_blue=True, above_fold_ready=True, local_only_handoff_disabled=True, errors=[])
    states = ["human_review", "agent_running", "handoff_waiting", "human_delivery", "human"]
    return {
        "schema": "beiyang-ui-rsi-telemetry-v2",
        "agent_snapshot": {
            "schema": "beiyang-agent-snapshot-v1", "local": True, "surface": "http_local", "version_seq": "4",
            "total_active": 5, "ownership_summary": dict.fromkeys(states, 1),
            "items": [dict(ref=f"@T{i}", revision=2, ownership=owner, allowed_actions=["edit"],
                           local_only=owner == "human") for i, owner in enumerate(states, 7)],
        },
        "snapshot_text_lines": 77,
        "desktop": view, "narrow": deepcopy(view),
        "interaction": dict(filter_changed_count=4, drawer_opened=True, version_seq_bumped=True,
                            review_count_decremented=True, rsi_signals_before=1, rsi_signals_after=2,
                            ai_inspector_ok=True),
    }


class ScoringTests(unittest.TestCase):
    def test_score_and_counterexamples(self):
        score = ui_eval.score_workbench_telemetry("synthetic", telemetry())
        self.assertEqual((score.ai_affordance, score.layout_hygiene, score.interaction_e2e, score.visual_craft),
                         (35, 25, 25, 15))
        self.assertEqual(score.total_score, 100)
        self.assertEqual(ui_eval.score_workbench_telemetry("empty", {}).total_score, 0)
        for section, key, value, check in [
            ("desktop", "semantic_task_cards", 4, "dom_semantic_hooks"),
            ("narrow", "semantic_action_buttons", 0, "dom_semantic_hooks"),
            ("desktop", "anonymous_controls", 1, "zero_anonymous_controls"),
            ("narrow", "overflow_px", 2, "narrow_no_overflow"),
            ("desktop", "errors", ["pageerror"], "desktop_zero_errors"),
            ("narrow", "min_contrast", 4.49, "typography_hierarchy"),
            ("narrow", "local_only_handoff_disabled", False, "local_only_visual_guard"),
            ("interaction", "filter_changed_count", 0, "filter_ownership_works"),
            ("interaction", "version_seq_bumped", False, "version_seq_bumped"),
            ("interaction", "review_count_decremented", False, "review_count_decremented"),
            ("interaction", "rsi_signals_after", 1, "rsi_feedback_growth"),
            ("interaction", "ai_inspector_ok", False, "ai_inspector_toggle"),
        ]:
            with self.subTest(section=section, key=key):
                data = telemetry()
                data[section][key] = value
                result = ui_eval.score_workbench_telemetry("regression", data)
                self.assertFalse(result.checks[check])
                self.assertLess(result.total_score, 100)
                self.assertTrue(result.findings)

    def test_snapshot_handle_and_permission_validation(self):
        for bad in ("", "@T", "@T-2", "@T7", "@T1abc", "@T0"):
            data = telemetry()
            data["agent_snapshot"]["items"][-1]["ref"] = bad
            self.assertFalse(ui_eval.score_workbench_telemetry(bad, data).checks["snapshot_schema_valid"])
        data = telemetry()
        data["agent_snapshot"]["items"][-1]["allowed_actions"].append("handoff")
        self.assertFalse(ui_eval.score_workbench_telemetry("local", data).checks["local_only_visual_guard"])

    def test_score_file_routes_v2_and_keeps_demo(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "probe.json"
            for data, schema in ((telemetry(), "beiyang-ui-rsi-score-v2"), ({}, "beiyang-ui-rsi-score-v1")):
                path.write_text(json.dumps(data), encoding="utf-8")
                self.assertEqual(ui_eval.score_file("fixture", path).schema, schema)


class WorkbenchTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory(prefix="by-live-"))
        self.enterContext(patch.dict(os.environ, ui_probe._isolated_env(directory)))
        # Config paths can already be cached in the test runner. Use only this explicit store.
        from bridge.storage import InboxStore

        self.root = Path(os.environ["WECHAT_BRIDGE_DATA_DIR"])
        with patch("bridge.storage.ensure_data_dirs"):
            self.store = InboxStore(self.root / "inbox.db")

    def start(self, local=True):
        return self.enterContext(ui_probe._serve(self.store, local=local))

    @staticmethod
    def request(server, path, headers=None, *, method="GET"):
        origin, key = server
        conn = HTTPConnection("127.0.0.1", urlsplit(origin).port, timeout=5)
        try:
            conn.request(method, path, "{}" if method == "POST" else None, headers={
                "Authorization": "Bearer " + key, "Content-Type": "application/json", **(headers or {}),
            })
            response = conn.getresponse()
            return response.status, response.read()
        finally:
            conn.close()

    def test_local_asset_and_rsi_origin_boundary(self):
        local, remote = self.start(), self.start(False)
        path = "/tju/agent_surface.js"
        status, script = self.request(local, path)
        self.assertEqual(status, 200)
        self.assertIn(b"__BEIYANG_SNAPSHOT__", script)
        self.assertEqual(self.request(remote, path)[0], 404)
        summary = "/api/v1/rsi/summary"
        self.assertEqual(self.request(local, summary, {"Origin": local[0]})[0], 200)
        self.assertEqual(self.request(remote, summary)[0], 403)
        for headers in ({"Host": "example.invalid"}, {"Origin": "https://example.invalid"},
                        {"Origin": "null"}, {"X-Forwarded-For": "127.0.0.1"}, {"Forwarded": "for=localhost"},
                        {"CF-Connecting-IP": "127.0.0.1"}, {"X-Real-IP": "127.0.0.1"}):
            for method, path in (("GET", summary), ("POST", "/api/v1/rsi/export-eval"),
                                 ("GET", "/api/v1/agent/snapshot?surface=http_local")):
                with self.subTest(headers=headers, path=path):
                    self.assertEqual(self.request(local, path, headers, method=method)[0], 403)
        self.assertFalse((self.root / "rsi/private_eval_cases.json").exists())

    def test_large_list_extra_permissions_stay_local_and_versioned(self):
        from bridge.mobile_todo_server import _workbench_overflow

        self.seed_large()
        local, remote = self.start(), self.start(False)
        path = "/api/v1/agent/snapshot"
        query = "?surface=http_local&limit=100&include_done=1&workbench=1"
        snapshot = json.loads(self.request(local, path + query)[1])
        self.assertEqual(snapshot["returned"], 100)
        self.assertEqual(len(snapshot["workbench_rows"]), 20)
        self.assertNotIn(ui_probe.CANARY, json.dumps(snapshot["workbench_rows"]))
        self.assertEqual(sum(i["local_only"] for i in snapshot["workbench_rows"]), 1)
        self.assertEqual(self.request(remote, path + query)[0], 403)
        for server in (local, remote):
            normal = json.loads(self.request(server, path)[1])
            self.assertEqual(normal["returned"], 30)
            self.assertNotIn("workbench_rows", normal)
        self.store.service.create(title="并发变更")
        self.assertEqual(_workbench_overflow(self.store, snapshot), [])

    def seed_large(self):
        ui_probe._seed(self.store)
        with self.store.service.transaction() as db:
            for i in range(110):
                self.store.service.create(db=db, title=f"分页样例 {i}", source_platform="manual",
                                          decision="candidate" if i < 45 else "accepted")

    @unittest.skipUnless(HAS_PLAYWRIGHT, "Playwright not installed")
    def test_pagination_filter_privacy_and_snapshot_failure_recovery(self):
        self.seed_large()
        server = self.start()
        browser = self.enterContext(ui_probe._browser())
        errors = []
        page = ui_probe._page(browser, *server, errors)
        self.assertEqual(page.locator("#list .row").count(), 40)
        # An external run can end without touching the task or incrementing local_version.
        running = page.locator('[data-by-owner="agent_running"]')
        self.assertEqual(running.locator("b").inner_text(), "1")
        version = page.evaluate("window.__BEIYANG_SNAPSHOT__().version_seq")
        with self.store.service.transaction() as db:
            db.execute("UPDATE action_runs SET status='cancelled' WHERE status='running'")
        page.evaluate("()=>relay.refresh(true)")
        self.assertEqual(running.locator("b").inner_text(), "0")
        self.assertEqual(page.evaluate("window.__BEIYANG_SNAPSHOT__().version_seq"), version)
        chip = page.locator('[data-by-owner="human_review"]')
        self.assertEqual(chip.locator("b").inner_text(), "47")
        chip.click()
        page.locator('#list [data-index="1"]').first.click()
        self.assertEqual(page.locator('#list [data-by-ownership="human_review"]').count(), 7)
        page.locator("#search").fill("核对报名表")
        self.assertEqual(chip.locator("b").inner_text(), "1")
        self.assertEqual(page.locator("#list .row").count(), 1)
        self.assertEqual(page.locator("#list [data-by-action=accept]").count(), 1)
        chip.click()
        page.locator("#search").fill("仅供自己阅读")
        local = page.locator('#list .row[data-by-local-only="true"]')
        self.assertTrue(local.locator("[data-handoff]").is_disabled())
        local.locator(".body").click()
        page.locator("#newThread").wait_for()
        self.assertTrue(page.locator("#run").is_disabled())
        self.assertLessEqual(set(page.locator("#f-target option").evaluate_all("xs=>xs.map(x=>x.value)")),
                             {"folder", "clipboard"})
        page.locator("#close").click()
        page.locator("#drawer").wait_for(state="hidden")
        page.locator("#search").fill("整理实验笔记")
        self.assertTrue(page.locator("#list [data-handoff]").is_enabled())

        page.evaluate("""() => {
          const read = window.fetch;
          window.fetch = async (url,opts) => {
            if (!url.includes("agent/snapshot")) return read(url,opts);
            if (window.failure === "offline") throw new TypeError("fixture");
            const data = await (await read(url,opts)).json();
            if (window.failure === "truncated") delete data.workbench_rows;
            if (window.failure === "stale") data.version_seq = "0";
            if (window.failure === "invalid") data.items[0] = null;
            return new Response(JSON.stringify(data));
          };
        }""")
        for failure in ("truncated", "stale", "invalid", "offline"):
            with self.subTest(failure=failure):
                page.evaluate("mode=>{window.failure=mode;return load()}", failure)
                self.assertTrue(page.locator("#list [data-handoff]").is_disabled())
                self.assertEqual(page.locator("#list .row").get_attribute("data-by-local-only"), "unknown")
                self.assertEqual(page.locator("#list .by-local").count(), 0)
        self.assertIsNone(page.evaluate("window.__BEIYANG_SNAPSHOT__()"))
        page.evaluate("window.failure=null")
        page.locator("#byRelayRetry").click()
        page.locator("#list [data-handoff]:enabled").wait_for()
        page.locator("#search").fill("")
        page.locator("#nav [data-view=today]").click()
        page.locator("#byTabs").wait_for()
        page.locator('[data-by-owner="handoff_waiting"]').click()
        self.assertEqual(page.locator("#list [data-by-ownership=handoff_waiting]").count(), 1)
        page.locator("#byRelayToggle").click()
        self.assertTrue(page.locator("#byOwners").is_hidden())
        page.locator("#nav [data-view=tasks]").click()
        page.locator("#subnav [data-view=archive]").click()
        page.locator("#list [data-by-action=restore]").first.wait_for()
        self.assertEqual(page.locator("#list [data-by-ownership=done]").count(), 3)
        self.assertEqual(page.locator("#list [data-by-action=restore]").count(), 3)
        self.assertTrue(page.locator("#byRelay").is_hidden())
        self.assertEqual(errors, [])

    @unittest.skipUnless(HAS_PLAYWRIGHT, "Playwright not installed")
    def test_run_probe_isolated_production_ui(self):
        original = self.store.list_tasks(include_archived=True)
        score = ui_probe.run_probe()
        self.assertGreaterEqual(score.total_score, 95, score.findings)
        self.assertEqual(score.metrics["errors"], [])
        self.assertEqual(score.metrics["anonymous_controls"], 0)
        self.assertTrue(score.checks["version_seq_bumped"])
        self.assertTrue(score.checks["review_count_decremented"])
        self.assertTrue(score.checks["ai_inspector_toggle"])
        self.assertEqual((score.metrics["rsi_signals_before"], score.metrics["rsi_signals_after"]), (0, 1))
        for name in ("desktop", "narrow"):
            self.assertLessEqual(score.metrics[f"{name}_overflow_px"], 1)
        self.assertEqual(self.store.list_tasks(include_archived=True), original)
        self.assertFalse((self.root / "rsi/feedback.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
