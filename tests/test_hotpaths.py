"""Wave 3 regressions. Timing and old/new signatures live in bench_hotpaths.py."""

from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from bridge import auto_todo_worker, ingestion, lead_time, llm_client, parser, providers
from bridge.config import BridgeConfig
from bridge.hybrid_worker import save_hybrid_config
from bridge.storage import InboxStore
from bridge.task_workspace import TaskContextBuilder, file_hash, inside
from qq_todo import config as qq_config
from wecom_todo.config import save_wecom_config


class HotPaths(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_deadline_fast_path_matches_text_parser(self):
        now = datetime(2026, 12, 10, 12)
        for text in ("2026-12-09", "2026-12-20T23:59", "2026-12-10 00:00", "2028-02-29 01:05",
                     "2026-02-29", "2026-12-10 24:00", "今天下午三点", "2026-12-10 10:00-11:30"):
            with self.subTest(text=text):
                # Padding forces the text path, which strips before matching.
                self.assertEqual(lead_time.parse_deadline_datetime(text, now=now),
                                 lead_time.parse_deadline_datetime(" " + text, now=now))
        self.assertEqual(lead_time.parse_deadline_datetime("2026-12-20", "下午三点交", now=now)[3], "15:00")

    def test_one_connection_per_reopen_and_new_database_at_same_path(self):
        path = self.root / "inbox.db"
        store = InboxStore(path)
        task, _ = store.add_task(title="合成任务", deadline="2026-12-10")
        with patch("bridge.storage.sqlite3.connect", wraps=sqlite3.connect) as connect:
            reopened = InboxStore(path)
            self.assertEqual(connect.call_count, 1)
        self.assertEqual(reopened.list_tasks(), [task])
        path.rename(self.root / "original.db")
        self.assertEqual(InboxStore(path).list_tasks(), [])
        with store._connect() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 5)
            db.execute("PRAGMA user_version=6")
        with self.assertRaises(RuntimeError):
            InboxStore(path)

    def test_batched_evidence_grants_do_not_survive_policy_changes(self):
        service = InboxStore(self.root / "bench.db").service
        with service.transaction() as db:
            task, _ = service.create(db=db, title="合成任务")
            for provider in ("wechat", "qq"):
                providers.configure(db, provider, dict(account_key="fixture", mode="all"), 0)
                for n in range(6):
                    sid = ingestion.register(db, provider, "fixture", str(n), "群")
                    ingestion.stage(db, sid, [dict(seq=i, text="材料") for i in range(1, 11)])
            db.execute("INSERT INTO evidence SELECT ?,event_id,body FROM source_events", (task.task_uuid,))
            calls = []
            db.set_trace_callback(lambda sql: calls.append(sql))
            evidence = service.related(task.id, "evidence", db)
            self.assertEqual(len(calls), 3)
            self.assertEqual(len(evidence), 120)
            self.assertTrue(all(r["enabled"] for r in evidence))
            db.execute("UPDATE provider_rules SET strict=1 WHERE provider='qq'")
            db.execute("UPDATE provider_rules SET mode='selected' WHERE provider='wechat'")
            self.assertFalse(any(r["enabled"] for r in service.related(task.id, "evidence", db)))
        with self.assertRaises(PermissionError):
            TaskContextBuilder(service).export(task.id, task.revision)

    def test_refresh_skips_unchanged_bytes_and_detects_same_stat_edit(self):
        service = InboxStore(self.root / "bench.db").service
        builder = TaskContextBuilder(service)
        task, _ = service.create(title="合成任务")
        material = self.root / "模板.txt"
        material.write_bytes(b"original")
        task = builder.attach(task.id, material, task.revision)
        args = task.id, task.revision
        folder, checksum = builder.export(*args)
        with patch("bridge.task_workspace.write", side_effect=AssertionError("unexpected rewrite")):
            for opening in (False, True):
                self.assertEqual(builder.export(*args, open_only=opening), (folder, checksum))
        copied = folder / "attachments" / material.name
        before = copied.stat()
        copied.write_bytes(b"modified")
        os.utime(copied, ns=(before.st_atime_ns, before.st_mtime_ns))
        _, new_checksum = builder.export(*args)
        self.assertNotEqual(checksum, new_checksum)
        manifest = folder / "manifest.json"
        self.assertEqual(file_hash(manifest), new_checksum)
        conflict, = json.loads(manifest.read_bytes())["conflicts"]
        self.assertEqual((folder / conflict).read_bytes(), b"original")
        self.assertEqual(copied.read_bytes(), b"modified")
        (folder / "alias").hardlink_to(copied)
        with self.assertRaises(ValueError):
            inside(folder, "attachments/模板.txt")

    def test_mixed_headers_and_batch_replay(self):
        lines = ["· 李老师", "2026-12-01 09:00", "请交材料", "截止时间", "2026-12-01 18:00",
                 "学生 2026-12-01 10:00", "收到"]
        self.assertEqual(parser.parse_wechat_chat_text("\r\n".join(lines)), [
            parser.ChatMessage("李老师", "2026-12-01 09:00", "\n".join(lines[2:5])),
            parser.ChatMessage("学生", "2026-12-01 10:00", "收到"),
        ])
        with InboxStore(self.root / "bench.db").service.transaction() as db:
            sid = ingestion.register(db, "wechat", "fixture", "1", "群")
            batch = [dict(serverId=str(i), text="材料", voice={"duration": duration})
                     for i, duration in enumerate((1, 1.0), 1)]
            batch.extend([dict(serverId="3", text="普通"), dict(serverId="4", text="普通"),
                          dict(serverId="3", text="重放"), dict(serverId="5", text="[表情]")])
            self.assertEqual(ingestion.stage(db, sid, batch), 5)
            self.assertEqual(ingestion.stage(db, sid, batch), 0)
            rows = db.execute("SELECT payload FROM message_info ORDER BY rowid").fetchall()
            self.assertEqual(len(rows), 4)
            self.assertIn('"duration":1,', rows[0][0])
            self.assertIn('"duration":1.0,', rows[1][0])
            self.assertEqual(rows[2], rows[3])

    def test_strict_worker_and_tolerant_client(self):
        for text, expected in (("{}", {}), ('prefix {"tasks":[]} suffix', {"tasks": []}),
                               ('<think>ignore</think>' + "```json\n{}\n```", {})):
            self.assertEqual(auto_todo_worker._extract_json_object(text), expected)
            self.assertEqual(llm_client.extract_json_object(text), expected)
        self.assertEqual(llm_client.extract_json_object("[]"), {"tasks": []})
        with self.assertRaises(llm_client.LLMOutputError):
            auto_todo_worker._extract_json_object("[]")
        for text in ("", "{", "42", "null"):
            with self.assertRaises(ValueError):
                auto_todo_worker._extract_json_object(text)
            self.assertEqual(llm_client.extract_json_object(text), {})

    def test_damaged_settings_survive_direct_saves(self):
        path = self.root / "config.json"
        cfg = BridgeConfig(path)
        for data in (b"{", b"[]", b"\xff"):
            path.write_bytes(data)
            for fn in (cfg.save, lambda: qq_config.load_config(path), lambda: qq_config.save_config({}, path),
                       lambda: save_wecom_config({}, path), lambda: save_hybrid_config({}, path)):
                with self.assertRaises(ValueError):
                    fn()
                self.assertEqual(path.read_bytes(), data)

    def test_local_http_defers_tls_and_https_uses_default_handler(self):
        from urllib import request
        from bridge.http_client import local_opener

        with patch.object(request.HTTPSHandler, "__init__", side_effect=AssertionError("eager TLS")):
            opener = local_opener()
        handler, = [h for h in opener.handlers if isinstance(h, request.HTTPSHandler)]
        req = request.Request("https://localhost/")
        with patch.object(request, "HTTPSHandler") as verified:
            handler.https_open(req)
            verified.assert_called_once_with()
            verified.return_value.https_open.assert_called_once_with(req)

    def test_mixed_order_and_task_projection(self):
        store = InboxStore(self.root / "bench.db")
        for title, due in (("已过期", "2026-12-01"), ("报名", "2026-12-11"),
                           ("以后", "2026-12-31"), ("今天", "2026-12-10 13:00"), ("未定", "")):
            store.add_task(title=title, deadline=due)
        with store._connect() as db:
            db.execute("ALTER TABLE tasks ADD COLUMN future_field TEXT DEFAULT 'ignored'")
            expected = [store._row_to_task(row) for row in db.execute("SELECT * FROM tasks ORDER BY id DESC")]
        self.assertEqual(store.list_tasks(), expected)
        now = datetime(2026, 12, 10, 12)
        ranked = lead_time.sort_tasks_with_lead_time(expected, now=now)
        self.assertEqual([t.title for t in ranked], ["今天", "报名", "以后", "未定", "已过期"])

    def test_shared_widgets_keep_platform_defaults_and_independent_state(self):
        from PySide6.QtWidgets import QApplication
        from bridge import desktop_todo_app as studio
        from qq_todo import desktop_todo_app as qq
        from qq_todo.storage import TodoStore

        self.app = QApplication.instance() or QApplication([])
        store = TodoStore(self.root / "qq.db")
        store.add_manual_task("合成任务")
        path = self.root / "qq-state.json"
        qq.save_ui_state({"other": 1}, path)
        widget = qq.FloatingMiniWidget(store, state_path=path)
        self.addCleanup(widget.deleteLater)
        widget.refresh_view()
        widget.set_zoom(1.2)
        self.assertEqual(qq.load_ui_state(path)["other"], 1)
        self.assertEqual(qq.load_ui_state(path)["theme"], "qq_midnight")
        self.assertEqual(studio.load_widget_ui_state(self.root / "studio.json"), {})
        for pill, width in ((qq.FloatingPillWidget(), 166), (studio.FloatingPillWidget(), 224),
                            (studio.FloatingPillWidget(app_mode="wecom"), 184)):
            self.addCleanup(pill.deleteLater)
            pill.set_todo_count(4)
            self.assertEqual(pill.width(), width)
            self.assertIn("4", pill._label.text())
        self.assertIsNot(qq.THEMES["qq_midnight"], studio._THEME_PALETTES["qq_midnight"])
