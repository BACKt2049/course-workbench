"""Synthetic snapshots for the private wechat-cli service."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import zstandard

from bridge import auto_todo_worker, engine_setup, wechat_cli_reader, wechat_db_client
from bridge.wechat_sqlite_reader import SnapshotError
from tests.test_wechat_native_reader import GROUP, NUMBER, OTHER, USER, app, hashes, messages, sessions, table


class BundledTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = self.root / "合成快照 #1"
        self.folder.mkdir()
        sessions(self.folder)
        self.cfg = dict(wechat_reader_mode="bundled", wechat_data_dir=str(self.folder), wechat_self_wxid=USER)
        self.reader = wechat_db_client.open_wechat_reader(self.cfg)

    def test_no_external_fallback_or_config_write_on_missing_assets(self):
        path = self.root / "worker.json"
        path.write_text(json.dumps({"wechat_reader_mode": "http", "backend": "rules"}))
        before = path.read_bytes()
        with (patch.object(auto_todo_worker, "WORKER_CONFIG_PATH", path),
              patch.object(wechat_cli_reader, "components", return_value=None),
              patch.object(wechat_db_client, "WeChatDBClient") as http,
              patch.object(wechat_db_client, "ensure_wechat_cli_service") as service):
            with self.assertRaises(wechat_db_client.WeChatConnectionError) as exc:
                engine_setup.configure_wechat(dict(reader_mode="bundled", wechat_data_dir=str(self.folder)))
            self.assertEqual(exc.exception.diagnosis["code"], "bundled_unavailable")
            self.assertEqual(auto_todo_worker.ensure_wechat_cli_running(config=self.cfg), (False, False))
            http.assert_not_called()
            service.assert_not_called()
        self.assertEqual(before, path.read_bytes())

    def test_attachment_directory_never_substitutes_for_snapshot_identity(self):
        for mode in ("native", "bundled"):
            status = dict(readerMode=mode, selfWxid="", wechatDbSrcPath=str(self.root),
                          dbSrcPath=str(self.folder), hasData=True, dbCount=2)
            self.assertEqual(wechat_db_client.status_code(status), "account_unknown")

    @unittest.skipUnless(wechat_cli_reader.components(), "requires the wechat-cli build and Playwright")
    def test_real_service_projection_pagination_and_scope(self):
        body = zstandard.ZstdCompressor().compress("wxid_teacher:\n请交作业".encode())
        compressed = zstandard.ZstdCompressor().compress(b"C/C++")
        messages(self.folder, [(1, 1, body), (3, 1, "", None, compressed)])
        messages(self.folder, [(2, 49, app(57, "确认", "<refermsg><content>private quote</content>"
                                         "<svrid>1000</svrid></refermsg>"))], "message_1.db")
        with closing(sqlite3.connect(self.folder / "message/message_0.db")) as db, db:
            db.execute(f"""UPDATE {table(GROUP)} SET message_content=CAST(message_content AS TEXT),
                           compress_content=CAST(compress_content AS TEXT)""")
        before = hashes(self.folder)
        with patch.dict(os.environ, NODE_OPTIONS="--invalid-option", PATH=""):
            self.assertEqual(self.reader.get_status()["readerMode"], "bundled")
            directory = self.reader.list_sessions()
            self.assertEqual(directory[0]["nickname"], "合成班级")
            self.assertNotIn("secret-preview", str(directory))
            page = self.reader.get_messages(GROUP, limit=3, reverse=False)
        self.assertEqual([m["seq"] for m in page], [1, 2, 3])
        self.assertEqual(page[0]["serverId"], str(NUMBER+1))
        self.assertEqual((page[0]["sender"], page[0]["content"]), ("张老师", "请交作业"))
        self.assertEqual(page[1]["replyId"], "1000")
        self.assertEqual(page[2]["content"], "C/C++")
        self.assertNotIn("private quote", str(page))
        self.assertNotIn("must-never-be-read", str(page))
        self.assertEqual(self.reader.get_messages(GROUP, offset=2, limit=2), page[:1])
        self.assertEqual(self.reader.get_messages(GROUP, offset=3, limit=2), [])
        with self.assertRaisesRegex(SnapshotError, "bundled_query_failed"):
            self.reader.get_messages(OTHER)
        self.assertEqual(before, hashes(self.folder))
        messages(self.folder, [(4, 1, "changed")], "message_2.db")
        with self.assertRaisesRegex(SnapshotError, "snapshot_changed"):
            self.reader.get_messages(GROUP, offset=2)

    @unittest.skipUnless(wechat_cli_reader.components(), "requires the wechat-cli build and Playwright")
    def test_private_wal_copy_and_account_change(self):
        path = self.root / "writer.db"
        dest = self.folder / "session/session.db"
        path.write_bytes(dest.read_bytes())
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("INSERT INTO SessionTable VALUES('latest',9,1,0,'private')")
            db.commit()
            dest.write_bytes(path.read_bytes())
            dest.with_suffix(".db-wal").write_bytes(path.with_suffix(".db-wal").read_bytes())
        dest.with_suffix(".db-shm").write_bytes(b"unchanged")
        before = hashes(self.folder)
        self.assertTrue(self.reader.is_alive())
        self.assertEqual(self.reader.list_sessions()[0]["username"], "latest")
        self.assertEqual(hashes(self.folder), before)
        with closing(sqlite3.connect(self.folder / "contact/contact.db")) as db, db:
            db.execute("UPDATE contact SET is_self=1 WHERE username='wxid_teacher'")
        with patch.object(wechat_cli_reader, "_request") as request, self.assertRaisesRegex(SnapshotError, "account_unknown"):
            self.reader.get_messages(GROUP)
        request.assert_not_called()
