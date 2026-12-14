"""Local workbench assets and timer commands through the real HTTP adapter."""

from http.client import HTTPConnection
import json
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
import threading
import unittest
from uuid import uuid4

from bridge.mobile_todo_server import create_mobile_server
from bridge.storage import InboxStore

ASSETS = ("timer_ui.js", "quick_bar.js")
BRIDGE = Path(__file__).resolve().parents[1] / "bridge"


class WebTimerTests(unittest.TestCase):
    def server(self, local):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        token = secrets.token_urlsafe(32)
        server = create_mobile_server(
            port=0, token=token, local=local, store=InboxStore(Path(temp.name) / "fixture.db"),
            ui_html_path=BRIDGE / ("workbench.html" if local else "mobile_ui.html"),
        )
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)

        def request(path, body=None, status=200, auth=True):
            headers = {"Authorization": "Bearer " + token} if auth else {}
            if body is not None:
                headers.update({"Content-Type": "application/json", "Idempotency-Key": str(uuid4())})
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                conn.request("GET" if body is None else "POST", path,
                             None if body is None else json.dumps(body), headers)
                result = conn.getresponse()
                self.assertEqual(result.status, status, path)
                raw = result.read().decode()
                if path.startswith("/api/"):
                    return json.loads(raw)
                if status == 200 and path.endswith(".js"):
                    self.assertEqual(result.headers.get_content_type(), "text/javascript")
                return raw
            finally:
                conn.close()

        return request

    @unittest.skipUnless(shutil.which("node"), "Node unavailable")
    def test_script_syntax(self):
        for name in ASSETS:
            subprocess.run(["node", "--check", str(BRIDGE / "tju" / name)], check=True, timeout=15)

    def test_local_only(self):
        local, mobile = self.server(True), self.server(False)
        for name in ASSETS:
            path = "/tju/" + name
            self.assertIn(path, local("/"))
            self.assertTrue(local(path))
            self.assertNotIn(path, mobile("/"))
            mobile(path, status=404)
        for path in ("version", "timer/state"):
            mobile("/api/v1/" + path, status=403)
            local("/api/v1/" + path, status=401, auth=False)
        for path in ("tasks/quick", f"tasks/{uuid4()}/subtasks"):
            mobile("/api/v1/" + path, {"expected_revision": 0}, status=403)

    def test_revision_and_polling(self):
        request = self.server(True)
        seq = request("/api/v1/version")["seq"]
        created = request("/api/v1/tasks/quick", {
            "text": "周五20:00 报告 /25m 看模板 /45m 写报告",
            "expected_revision": 0, "source_title": "工作台快录",
        })
        task = created["task"]
        self.assertEqual(task["source_title"], "工作台快录")
        self.assertNotEqual(seq, request("/api/v1/version")["seq"])
        path = f"/api/v1/tasks/{task['task_uuid']}/subtasks"
        sid = created["subtasks"][0]["subtask_id"]
        body = dict(action="start", subtask_id=sid, expected_revision=task["revision"])
        started = request(path, body)
        seq = request("/api/v1/version")["seq"]
        request(path, dict(body, action="complete"), status=409)
        self.assertEqual(request("/api/v1/timer/state")["running"]["subtask_id"], sid)
        self.assertEqual(request("/api/v1/version")["seq"], seq)
        request(path, dict(body, action="pause", expected_revision=started["task"]["revision"]))
        self.assertIsNone(request("/api/v1/timer/state")["running"])
        self.assertNotEqual(request("/api/v1/version")["seq"], seq)
