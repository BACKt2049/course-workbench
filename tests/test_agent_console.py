"""Unit and HTTP API tests for the local Visual Agent Console and dual-mode dispatcher."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

from bridge.agent_console import T3_DISPATCH_FILE, create_server
from bridge.storage import InboxStore
from bridge.unattended import CONTROL


def _http_json(url: str, method: str = "GET", body: dict | None = None, headers: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class AgentConsoleTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="beiyang-console-test-")
        tmp_path = Path(self._tmp.name)
        self.store = InboxStore(tmp_path / "inbox.db")
        with self.store.service.transaction() as db:
            self.task, _ = self.store.service.create(
                db=db,
                actor="user",
                source_platform="manual",
                source_title="测试来源",
                title="撰写本周实验汇报",
                detail="汇总三个实验指标并列待确认问题",
                priority="high",
                deadline="2026-12-31 18:00",
            )
            self.store.service.create(
                db=db,
                actor="user",
                source_platform="manual",
                source_title="测试来源",
                title="补交历史逾期实验记录",
                detail="验证 collaboration.center 非空条目的兼容映射",
                priority="normal",
                deadline="2026-12-20 12:00",
            )
        fake_codex = tmp_path / "codex.exe"
        fake_codex.write_bytes(b"MZ")

        self.t3_calls: list[tuple[dict, dict]] = []

        def fake_t3_poster(cfg, payload):
            self.t3_calls.append((cfg, payload))
            return True, 200, '{"ok":true}'

        def fake_codex_runner(exe, prompt, check):
            check()
            assert "撰写本周实验汇报" in prompt
            return "# 实验汇报初稿\n\n- 指标 A 已完成\n- 待确认：样本量"

        control = tmp_path / CONTROL
        control.mkdir(parents=True, exist_ok=True)
        (control / T3_DISPATCH_FILE).write_text(
            json.dumps(
                {
                    "url": "https://relay.t3.codes/v1/hooks/demo/task/secret_token_xyz",
                    "secret": "a" * 64,
                    "scheduled_task_id": "scheduled-task:demo",
                }
            ),
            encoding="utf-8",
        )

        self.server, self.service = create_server(
            self.store,
            host="127.0.0.1",
            port=0,
            codex_exe=fake_codex,
            codex_runner=fake_codex_runner,
            t3_poster=fake_t3_poster,
        )
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def test_serves_html_and_state_without_leaking_secrets(self) -> None:
        with urllib.request.urlopen(self.base + "/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
            self.assertIn("北洋工作台 · Agent 调度台", html)

        status, state = _http_json(self.base + "/api/console/state")
        self.assertEqual(status, 200)
        self.assertTrue(state["capabilities"]["t3_webhook_configured"])
        self.assertTrue(state["capabilities"]["codex_available"])
        dumped = json.dumps(state)
        self.assertNotIn("aaaa", dumped)
        self.assertNotIn("secret_token_xyz", dumped)
        self.assertEqual(state["summary"]["total_active"], 2)
        refs = {item["ref"] for item in state["tasks"]}
        self.assertIn(f"@T{self.task.id}", refs)

        # Verify URL-encoded @T ref (%40T...) works just like browser encodeURIComponent()
        d_status, detail = _http_json(self.base + f"/api/console/tasks/%40T{self.task.id}")
        self.assertEqual(d_status, 200)
        self.assertEqual(detail["ref"], f"@T{self.task.id}")

    def test_dispatch_t3_webhook(self) -> None:
        status, res = _http_json(
            self.base + "/api/console/dispatch",
            method="POST",
            body={
                "task_ref": f"@T{self.task.id}",
                "mode": "t3",
                "target": "codex",
                "action": "draft",
                "instruction": "重点突出三点结论",
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(res["ok"])
        self.assertEqual(res["mode"], "t3")
        self.assertEqual(res["status"], "dispatched")
        self.assertEqual(len(self.t3_calls), 1)
        _cfg, payload = self.t3_calls[0]
        self.assertEqual(payload["type"], "beiyang.dispatch.v1")
        self.assertEqual(payload["task_ref"], f"@T{self.task.id}")
        self.assertEqual(payload["agent_target"], "codex")
        self.assertEqual(payload["instruction"], "重点突出三点结论")

        _, state = _http_json(self.base + "/api/console/state")
        matched = [it for it in state["tasks"] if it["ref"] == f"@T{self.task.id}"][0]
        self.assertIsNotNone(matched["pending_t3_dispatch"])

    def test_dispatch_local_codex_produces_review_artifact(self) -> None:
        status, res = _http_json(
            self.base + "/api/console/dispatch",
            method="POST",
            body={
                "task_ref": f"@T{self.task.id}",
                "mode": "codex",
                "action": "draft",
                "instruction": "保持简洁",
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(res["ok"])
        self.assertEqual(res["mode"], "codex")
        self.assertTrue(res["run_id"])

        deadline = time.monotonic() + 5
        detail = None
        while time.monotonic() < deadline:
            _, detail = _http_json(self.base + f"/api/console/tasks/@T{self.task.id}")
            if detail["task"]["status"] == "review" and detail["artifacts"]:
                break
            time.sleep(0.05)

        self.assertIsNotNone(detail)
        self.assertEqual(detail["task"]["status"], "review")
        self.assertEqual(len(detail["artifacts"]), 1)
        self.assertIn("实验汇报初稿", detail["artifacts"][0]["preview"])

    def test_blocks_cross_origin_and_supports_quick_create(self) -> None:
        code, err = _http_json(
            self.base + "/api/console/tasks",
            method="POST",
            body={"title": "evil"},
            headers={"Origin": "https://evil.example"},
        )
        self.assertEqual(code, 403)
        self.assertIn("跨域", err["error"])

        code, created = _http_json(
            self.base + "/api/console/tasks",
            method="POST",
            body={"title": "整理课程文献", "priority": "normal"},
            headers={"Origin": "http://127.0.0.1:18765"},
        )
        self.assertEqual(code, 200)
        self.assertTrue(created["ok"])


if __name__ == "__main__":
    unittest.main()
