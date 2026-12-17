"""Large conversation selections remain atomic through the local HTTP API."""

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import date, timedelta
from pathlib import Path

from bridge.mobile_todo_server import create_mobile_server
from bridge.storage import InboxStore


class BulkScopeRequest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = InboxStore(Path(self.tmp.name) / "inbox.db")
        self.server = create_mobile_server(
            host="127.0.0.1", port=0, token="synthetic-only", store=self.store, local=True
        )
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(self, invalid=False):
        today = date.today()
        history = [(today - timedelta(days=2)).isoformat(), (today - timedelta(days=1)).isoformat()]
        rows = [
            {
                "talker": f"synthetic{i}@chatroom",
                "name": "合成课程小组示例" * 2,
                "chat_type": "group",
                "revision": 0,
                "selected": True,
                "preserve_selection": False,
                "policy": {"collection": "on", "priority": "normal"},
                "history": history,
            }
            for i in range(1800)
        ]
        if invalid:
            rows[-1]["revision"] = 99
        raw = json.dumps(
            {
                "expected_revision": 0,
                "account_key": "synthetic",
                "mode": "selected",
                "strict": False,
                "conversations": rows,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        self.assertGreater(len(raw), 65536)
        url = f"http://127.0.0.1:{self.server.server_port}/api/v1/providers/wechat/conversations"
        request = urllib.request.Request(
            url,
            data=raw,
            method="PATCH",
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer synthetic-only",
                "Idempotency-Key": "fixture",
            },
        )
        return self.opener.open(request, timeout=60)

    def selected_count(self):
        with self.store._connect() as db:
            return db.execute("SELECT count(*) FROM selection").fetchone()[0]

    def test_save_1800_conversations_and_history(self):
        with self.request() as response:
            self.assertEqual(response.status, 200)
            self.assertTrue(json.load(response)["ok"])
        self.assertEqual(self.selected_count(), 1800)
        with self.store._connect() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM sources WHERE json_array_length(policy,'$.history')=2"
                ).fetchone()[0],
                1800,
            )

    def test_invalid_last_item_rolls_back_all_changes(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.request(invalid=True)
        self.assertEqual(caught.exception.code, 409)
        self.assertEqual(self.selected_count(), 0)
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM provider_rules").fetchone()[0], 0)
