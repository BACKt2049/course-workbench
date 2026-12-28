"""Tests for isolated mobile to-do sync server (auth lock, isolation, CRUD)."""

from __future__ import annotations

import http.cookiejar
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from bridge import ingestion
from bridge.mobile_todo_server import create_mobile_server, load_or_create_mobile_state
from bridge.storage import InboxStore
from bridge.task_api import TaskAPI


class MobileTodoServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp_dir = Path(self._tmp.name)
        self.db_path = tmp_dir / "inbox.db"
        self.store = InboxStore(db_path=self.db_path)
        self.token = "secret-mobile-token-12345"
        self.server = create_mobile_server(
            host="127.0.0.1",
            port=0,
            token=self.token,
            store=self.store,
        )
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self._thread.start()

        self.no_proxy = urllib.request.ProxyHandler({})

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def _opener(self, jar: http.cookiejar.CookieJar | None = None):
        handlers = [self.no_proxy]
        if jar is not None:
            handlers.append(urllib.request.HTTPCookieProcessor(jar))
        return urllib.request.build_opener(*handlers)

    def _mobile_json(self, path, body=None, *, method=None, key=None):
        req = urllib.request.Request(
            self.base + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
            method=method,
        )
        if key:
            req.add_header("Idempotency-Key", key)
        with self._opener().open(req, timeout=5) as resp:
            return json.load(resp)

    def _local_only_source(self):
        with self.store.service.transaction() as db:
            sid = ingestion.register(db, "wechat", "test", "locked@chatroom", "合成来源")
            ingestion.configure(db, sid, {"model": "local"}, 1)
        return ("wechat", "test", "locked@chatroom", "fixture", "1")

    def test_legacy_list_matches_remote_tasks_and_preserves_local_edits(self) -> None:
        locked, _ = self.store.add_task(
            title="CANARY title", detail="CANARY detail", owner="CANARY owner", priority="high",
            deadline="CANARY_DEADLINE_NOTE", source_platform="manual", source=self._local_only_source(),
        )
        created = self._mobile_json("/api/tasks", {"title": "手机任务", "detail": "普通说明", "deadline": "待通知"})
        self.assertTrue(created["created"])
        normal = created["task"]
        self.assertEqual((normal["title"], normal["detail"]), ("手机任务", "普通说明"))
        self.assertEqual(normal["deadline"], "待通知")
        done, _ = self.store.add_task(title="已完成")
        self.store.service.change(done.id, "complete")
        ignored, _ = self.store.add_task(title="CANARY ignored")
        self.store.service.change(ignored.id, "ignore")
        log = self.store.record_sync_log(
            trigger_type="manual", agent_name="fixture", bundles_scanned=1, new_tasks_count=1,
            summary="CANARY summary", status="success",
        )

        local = TaskAPI(self.store, local=True)
        path = f"/api/v1/tasks/{locked.id}"
        local.request("PATCH", path, {"expected_revision": locked.revision, "detail": "CANARY edit"}, "edit")
        legacy = self._mobile_json("/api/tasks")
        rows = legacy["tasks"]
        self.assertEqual(rows, self._mobile_json("/api/v1/tasks")["tasks"])
        self.assertEqual([row["id"] for row in rows], [locked.id, normal["id"], done.id])
        self.assertEqual(rows[1], normal)
        self.assertEqual((rows[0]["title"], rows[0]["detail"], rows[0]["owner"]), ("（仅本机显示）", "", ""))
        self.assertEqual(rows[0]["deadline"], "")
        self.assertNotIn("CANARY", json.dumps(legacy))
        self.assertEqual(legacy["counts"], {"todo": 2, "done": 1, "high": 1, "total": 3})
        self.assertEqual(legacy["sync_logs"], [{"synced_at": log.synced_at, "status": log.status}])
        original = local.request("GET", path)["task"]
        self.assertEqual((original["title"], original["detail"], original["owner"]),
                         (locked.title, "CANARY edit", locked.owner))
        self.assertEqual(original["deadline"], "CANARY_DEADLINE_NOTE")

    def test_legacy_create_redacts_source_bound_before_response(self) -> None:
        source = self._local_only_source()
        add_task = self.store.add_task

        def create_and_bind(**fields):
            task, created = add_task(**fields)
            with self.store.service.transaction() as db:
                self.store.service.add_source(db, task.task_uuid, source)
            return task, created

        with patch.object(self.store, "add_task", side_effect=create_and_bind):
            created = self._mobile_json("/api/tasks", {
                "title": "CANARY title", "detail": "CANARY detail", "deadline": "CANARY_DEADLINE_NOTE",
            })
        self.assertTrue(created["created"])
        self.assertEqual(created["task"]["deadline"], "")
        self.assertNotIn("CANARY", json.dumps(created))
        self.assertEqual(created["task"], self._mobile_json("/api/v1/tasks")["tasks"][0])
        self.assertEqual(self.store.service.get(created["task"]["id"]).deadline, "CANARY_DEADLINE_NOTE")

    def test_remote_patch_redacts_deadline_in_response_and_409_current(self) -> None:
        task, _ = self.store.add_task(
            title="合成任务", deadline="2030-01-15 16:00", source=self._local_only_source(),
        )
        path = f"/api/v1/tasks/{task.id}"
        self.assertTrue(task.deadline)
        self.assertEqual(self._mobile_json(path)["task"]["deadline"], "")
        edit = {"expected_revision": task.revision, "deadline": "CANARY_DEADLINE_EDIT"}
        updated = self._mobile_json(path, edit, method="PATCH", key="edit")
        with self.assertRaises(urllib.error.HTTPError) as stale:
            self._mobile_json(path, edit, method="PATCH", key="stale")
        with stale.exception as response:
            self.assertEqual(response.code, 409)
            conflict = json.load(response)
        self.assertEqual(self.store.service.get(task.id).deadline, edit["deadline"])
        for field, payload in (("task", updated), ("current", conflict)):
            with self.subTest(field=field):
                self.assertEqual(payload[field]["deadline"], "")
                self.assertNotIn("CANARY", json.dumps(payload))

    def test_health_public_and_tasks_require_auth(self) -> None:
        opener = self._opener()
        with opener.open(f"{self.base}/api/health", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            body = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(body["ok"])
            self.assertNotIn("tasks", body)

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            opener.open(f"{self.base}/api/tasks", timeout=5)
        self.assertEqual(ctx.exception.code, 401)

        # Ensure WeChat chat routes are completely absent (air-gapped)
        for forbidden in ("/api/messages", "/api/sessions", "/api/contacts", "/api/stats"):
            with self.assertRaises(urllib.error.HTTPError) as ctx2:
                opener.open(f"{self.base}{forbidden}", timeout=5)
            self.assertEqual(ctx2.exception.code, 404)

    def test_campus_assets_available_before_login(self) -> None:
        opener = self._opener()
        with opener.open(f"{self.base}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            self.assertIn("/tju/theme.css", html)
            self.assertIn("/tju/mobile.css", html)
            self.assertIn("/tju/wordmark.png", html)
        for name in ("theme.css", "mobile.css", "workbench.css", "wordmark.png", "campus.png"):
            with self.subTest(name=name), opener.open(f"{self.base}/tju/{name}", timeout=5) as resp:
                image = name.endswith(".png")
                self.assertEqual(resp.headers.get_content_type(), "image/png" if image else "text/css")
                data = resp.read()
                self.assertTrue(data.startswith(b"\x89PNG") if image else b"{" in data)
        with opener.open(f"{self.base}/manifest.webmanifest", timeout=5) as resp:
            self.assertEqual(json.load(resp)["theme_color"], "#014c83")
        for path in ("/tju/README.md", "/tju/../mobile_todo_server.py"):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                opener.open(self.base + path, timeout=5)
            self.assertEqual(ctx.exception.code, 404)

    def test_magic_link_auth_and_full_crud_sync(self) -> None:
        jar = http.cookiejar.CookieJar()
        opener = self._opener(jar)

        # Open magic link -> sets HttpOnly cookie and redirects cleanly to /
        with opener.open(f"{self.base}/?k={self.token}", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.geturl(), f"{self.base}/")
            html = resp.read().decode("utf-8")
            self.assertIn("const INITIAL_AUTH = true;", html)

        # Create a task via mobile API
        req = urllib.request.Request(
            f"{self.base}/api/tasks",
            data=json.dumps({"title": "手机新增测试待办", "priority": "high", "deadline": "今晚"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(req, timeout=5) as resp:
            created = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(created["ok"])
            task_id = created["task"]["id"]

        # Verify shared SQLite InboxStore immediately sees it (PC sync)
        store_tasks = self.store.list_tasks(include_done=True)
        self.assertEqual(len(store_tasks), 1)
        self.assertEqual(store_tasks[0].title, "手机新增测试待办")

        # Toggle done via mobile API
        req_toggle = urllib.request.Request(
            f"{self.base}/api/tasks/{task_id}/toggle",
            data=json.dumps({"done": True}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(req_toggle, timeout=5) as resp:
            self.assertTrue(json.loads(resp.read().decode("utf-8"))["ok"])

        with opener.open(f"{self.base}/api/tasks", timeout=5) as resp:
            listed = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(listed["counts"]["done"], 1)
            self.assertEqual(listed["counts"]["todo"], 0)

        # Clear completed tasks
        req_clear = urllib.request.Request(f"{self.base}/api/tasks/clear-done", data=b"{}", method="POST")
        with opener.open(req_clear, timeout=5) as resp:
            cleared = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(cleared["removed"], 1)

    def test_state_persistence_and_rotation(self) -> None:
        state_file = Path(self._tmp.name) / "mobile_sync.json"
        s1 = load_or_create_mobile_state(state_file)
        s2 = load_or_create_mobile_state(state_file)
        self.assertEqual(s1["token"], s2["token"])
        s3 = load_or_create_mobile_state(state_file, rotate_token=True)
        self.assertNotEqual(s1["token"], s3["token"])


if __name__ == "__main__":
    unittest.main()
