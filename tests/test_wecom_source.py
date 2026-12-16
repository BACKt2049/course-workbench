"""Unit tests for WeComConfig, clipboard/UIA reader, unified WeComMessageSource & worker."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

if str(PROJECT_ROOT := Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from bridge.storage import InboxStore
from wecom_todo.auto_todo_worker import WeComAutoTodoWorker, is_wecom_noise_message
from wecom_todo.config import WeComConfig, load_wecom_config, save_wecom_config
from wecom_todo.wecom_callback import WeComInboxStore
from wecom_todo.wecom_source import WeComMessageSource
from wecom_todo.wecom_uia_reader import capture_wecom_uia_snapshot, parse_wecom_clipboard_text

NOW = int(time.time())


class WeComConfigTests(unittest.TestCase):
    def test_save_load_and_env_override(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wecom_cfg_") as tmp:
            cfg_path = Path(tmp) / "wecom_config.json"
            original = WeComConfig(
                source_mode="callback",
                callback_port=18799,
                corp_id="ww_demo_cfg",
                token="tok_demo",
                drop_dir=str(Path(tmp) / "drop"),
                inbox_db_path=str(Path(tmp) / "inbox.db"),
            )
            save_wecom_config(original, path=cfg_path)

            loaded = load_wecom_config(path=cfg_path, apply_env=False)
            self.assertEqual(loaded.source_mode, "callback")
            self.assertEqual(loaded.callback_port, 18799)
            self.assertEqual(loaded.corp_id, "ww_demo_cfg")

            with patch.object(os, "environ",
                {**os.environ,
                    "WECOM_SOURCE_MODE": "auto",
                    "WECOM_CALLBACK_PORT": "18888",
                    "WECOM_UIA_ENABLED": "true",
                },
            ):
                overridden = load_wecom_config(path=cfg_path, apply_env=True)
                self.assertEqual(overridden.source_mode, "auto")
                self.assertEqual(overridden.callback_port, 18888)
                self.assertTrue(overridden.uia_enabled)


class WeComClipboardAndUIATests(unittest.TestCase):
    def test_parse_standard_wecom_clipboard_block(self) -> None:
        raw = (
            "# 项目评审群\n"
            "王经理 2026-12-06 10:30:00\n"
            "@所有人 请大家在周五 18:00 前提交接口文档\n"
            "并同步更新数据库字段说明\n\n"
            "李工程师 2026-12-06 10:32:15\n"
            "收到，今天下班前发出初稿\n"
        )
        recs = parse_wecom_clipboard_text(raw)
        self.assertEqual(len(recs), 2)
        self.assertEqual(recs[0]["chat_name"], "项目评审群")
        self.assertEqual(recs[0]["sender_name"], "王经理")
        self.assertEqual(recs[0]["platform"], "wecom")
        self.assertIn("提交接口文档", recs[0]["text"])
        self.assertIn("数据库字段说明", recs[0]["text"])
        self.assertEqual(recs[1]["sender_name"], "李工程师")

    def test_parse_bracketed_and_plain_clipboard_text(self) -> None:
        bracketed = "[2026-12-06 14:00:00] 赵主管: 明天上午 10:00 参加季度复盘会"
        recs = parse_wecom_clipboard_text(bracketed, default_chat="产品研发组")
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["sender_name"], "赵主管")
        self.assertEqual(recs[0]["chat_name"], "产品研发组")

        plain = "通知：请于本周五 17:00 前完成差旅报销单提交"
        recs2 = parse_wecom_clipboard_text(plain, default_chat="行政通知")
        self.assertEqual(len(recs2), 1)
        self.assertIn("差旅报销单提交", recs2[0]["text"])

    def test_uia_snapshot_graceful_fallback_when_wxwork_not_open(self) -> None:
        with (
            patch("wecom_todo.wecom_uia_reader._capture_via_uiautomation_pkg", return_value=None),
            patch("wecom_todo.wecom_uia_reader._capture_via_powershell_uia", return_value=None),
        ):
            msgs, meta = capture_wecom_uia_snapshot()
            self.assertEqual(msgs, [])
            self.assertFalse(meta["available"])
            self.assertTrue(len(meta["hint"]) > 10)


class WeComMessageSourceAutoMergeTests(unittest.TestCase):
    def test_auto_mode_merges_callback_drop_and_local_db_with_dedup(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wecom_src_") as tmp:
            tmp_dir = Path(tmp)
            inbox_path = tmp_dir / "wecom_inbox.db"
            drop_dir = tmp_dir / "wecom_drop"
            data_dir = tmp_dir / "wxwork_data"
            drop_dir.mkdir()
            data_dir.mkdir()

            # Pathway 1: Callback / Webhook SQLite Inbox
            inbox = WeComInboxStore(inbox_path)
            inbox.insert_message(
                {
                    "msg_id": "cb_1",
                    "source_mode": "wecom_callback",
                    "chat_type": "group",
                    "chat_id": "g_review",
                    "chat_name": "项目评审群",
                    "sender_id": "wang_pm",
                    "sender_name": "王经理",
                    "timestamp": NOW - 400,
                    "text": "周五前提交接口文档",
                }
            )

            # Pathway 2: Drop folder (.json + duplicate of cb_1 content + new message)
            (drop_dir / "export.json").write_text(
                json.dumps(
                    {
                        "messages": [
                            {
                                "msg_id": "cb_1",  # duplicate ID should be deduplicated
                                "chat_id": "g_review",
                                "chat_name": "项目评审群",
                                "sender_name": "王经理",
                                "timestamp": NOW - 400,
                                "text": "周五前提交接口文档",
                            },
                            {
                                "msg_id": "drop_2",
                                "chat_id": "g_dev",
                                "chat_name": "产品研发组",
                                "sender_name": "李工程师",
                                "timestamp": NOW - 300,
                                "text": "明天 15:00 进行联调环境验收",
                            },
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            # Pathway 3: Plaintext local SQLite DB
            db_file = data_dir / "message.db"
            conn = sqlite3.connect(str(db_file))
            conn.execute(
                "CREATE TABLE messages (msg_id INTEGER PRIMARY KEY, conv_id TEXT, chat_name TEXT, sender_name TEXT, create_time INTEGER, content TEXT)"
            )
            conn.execute(
                "INSERT INTO messages VALUES (10, 'g_qa', '质量保障组', '陈测试', ?, '周四前补齐压力测试报告')",
                (NOW - 200,),
            )
            conn.commit()
            conn.close()

            cfg = WeComConfig(
                source_mode="auto",
                inbox_db_path=str(inbox_path),
                drop_dir=str(drop_dir),
                wxwork_data_dir=str(data_dir),
                uia_enabled=False,
            )
            src = WeComMessageSource(cfg)
            self.assertTrue(src.is_available())
            desc = src.describe()
            self.assertTrue(desc["ok"])
            self.assertEqual(desc["platform"], "wecom")
            self.assertEqual(desc["inbox_count"], 1)
            self.assertEqual(desc["drop_file_count"], 1)

            msgs, meta = src.fetch_recent_messages(since_ts=NOW - 3600, limit=100)
            self.assertTrue(meta["ok"])
            self.assertEqual(meta["platform"], "wecom")
            self.assertEqual(len(msgs), 3)
            self.assertTrue(all(m.platform == "wecom" for m in msgs))
            self.assertEqual(set(meta["sources_used"]), {"wecom_callback", "wecom_drop", "wecom_local_db"})

            # Sessions list across merged pathways
            sessions = src.list_sessions()
            chat_names = {s["chat_name"] for s in sessions}
            self.assertTrue({"项目评审群", "产品研发组", "质量保障组"}.issubset(chat_names))

            # Whitelist filtering
            cfg_wl = WeComConfig(
                source_mode="auto",
                inbox_db_path=str(inbox_path),
                drop_dir=str(drop_dir),
                wxwork_data_dir=str(data_dir),
                group_whitelist=["项目评审群"],
            )
            wl_msgs, _ = WeComMessageSource(cfg_wl).fetch_recent_messages(since_ts=NOW - 3600)
            self.assertEqual(len(wl_msgs), 1)
            self.assertEqual(wl_msgs[0].group_name, "项目评审群")

            # Clipboard ingest persists to inbox and becomes queryable
            ingested = src.ingest_clipboard_text(
                "赵主管 2026-12-06 16:00:00\n下周一 10:00 提交年度规划 PPT",
                chat_name="规划例会群",
                save_to_inbox=True,
            )
            self.assertEqual(len(ingested), 1)
            self.assertEqual(ingested[0].platform, "wecom")
            self.assertEqual(inbox.count(), 2)

    def test_wecom_auto_todo_worker_extracts_and_filters_noise(self) -> None:
        self.assertTrue(is_wecom_noise_message("收到"))
        self.assertTrue(is_wecom_noise_message("+1"))
        self.assertTrue(is_wecom_noise_message("辛苦了！"))
        self.assertFalse(is_wecom_noise_message("周五前提交接口文档"))

        with tempfile.TemporaryDirectory(prefix="wecom_worker_") as tmp:
            tmp_dir = Path(tmp)
            wecom_inbox = WeComInboxStore(tmp_dir / "wecom_inbox.db")
            wecom_inbox.insert_messages(
                [
                    {
                        "msg_id": "w_1",
                        "chat_id": "g_review",
                        "chat_name": "项目评审群",
                        "sender_name": "王经理",
                        "timestamp": NOW - 120,
                        "text": "@所有人 请在周五 18:00 前提交接口文档",
                    },
                    {
                        "msg_id": "w_2",
                        "chat_id": "g_review",
                        "chat_name": "项目评审群",
                        "sender_name": "李工程师",
                        "timestamp": NOW - 100,
                        "text": "收到",
                    },
                ]
            )
            src = WeComMessageSource(
                WeComConfig(
                    source_mode="callback",
                    inbox_db_path=str(tmp_dir / "wecom_inbox.db"),
                    drop_dir=str(tmp_dir / "drop"),
                )
            )
            bridge_store = InboxStore(db_path=tmp_dir / "bridge_inbox.db")

            def _fake_llm(*_args, **_kwargs):
                return {
                    "tasks": [
                        {
                            "title": "周五前提交接口文档",
                            "detail": "项目评审群王经理通知：周五 18:00 前提交接口文档",
                            "due_text": "周五 18:00",
                            "priority": "high",
                            "category": "研发交付",
                        }
                    ]
                }

            worker = WeComAutoTodoWorker(
                source=src,
                store=bridge_store,
                worker_cfg={"llm_backend": "ollama", "ollama_model": "qwen2.5:7b"},
                llm_fn=_fake_llm,
            )
            from bridge import providers
            from unittest.mock import patch
            account=providers.adapter_account("wecom",src,{})
            self.assertEqual(worker.run_once(lookback_hours=24)["fetched_count"],0)
            with bridge_store.service.transaction() as db, patch("bridge.providers.time.time",return_value=1):
                providers.configure(db,"wecom",dict(account_key=account,mode="all"),0)
            res = worker.run_once(lookback_hours=24)
            self.assertTrue(res["ok"])
            self.assertEqual(res["fetched_count"], 2)
            self.assertEqual(res["filtered_noise_count"], 1)
            self.assertEqual(res["added_count"], 1)

            tasks = bridge_store.list_tasks(include_done=True)
            self.assertEqual(len(tasks), 1)
            self.assertEqual(tasks[0].source_platform, "wecom")
            self.assertIn("接口文档", tasks[0].title)

    def test_list_sessions_reports_exact_message_counts_for_drop_and_local_db(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wecom_sess_cnt_") as tmp:
            tmp_dir = Path(tmp)
            drop_dir = tmp_dir / "drop"
            data_dir = tmp_dir / "data"
            drop_dir.mkdir()
            data_dir.mkdir()

            (drop_dir / "multi.json").write_text(
                json.dumps(
                    {
                        "messages": [
                            {"msg_id": "d1", "chat_id": "g_multi", "chat_name": "多人项目群", "sender_name": "A", "timestamp": NOW - 300, "text": "消息1"},
                            {"msg_id": "d2", "chat_id": "g_multi", "chat_name": "多人项目群", "sender_name": "B", "timestamp": NOW - 200, "text": "消息2"},
                            {"msg_id": "d3", "chat_id": "g_multi", "chat_name": "多人项目群", "sender_name": "C", "timestamp": NOW - 100, "text": "消息3"},
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            db_file = data_dir / "message.db"
            conn = sqlite3.connect(str(db_file))
            conn.execute(
                "CREATE TABLE messages (msg_id INTEGER PRIMARY KEY, conv_id TEXT, chat_name TEXT, sender_name TEXT, create_time INTEGER, content TEXT)"
            )
            conn.execute("INSERT INTO messages VALUES (1, 'g_db', '本地库群', '甲', ?, '第一条')", (NOW - 150,))
            conn.execute("INSERT INTO messages VALUES (2, 'g_db', '本地库群', '乙', ?, '第二条')", (NOW - 50,))
            conn.commit()
            conn.close()

            src = WeComMessageSource(
                WeComConfig(
                    source_mode="auto",
                    inbox_db_path=str(tmp_dir / "nonexistent_inbox.db"),
                    drop_dir=str(drop_dir),
                    wxwork_data_dir=str(data_dir),
                )
            )
            sessions = {s["chat_id"]: s for s in src.list_sessions()}
            self.assertEqual(sessions["g_multi"]["message_count"], 3)
            self.assertEqual(sessions["g_db"]["message_count"], 2)

    def test_powershell_uia_enforces_utf8_output_encoding(self) -> None:
        from types import SimpleNamespace
        from wecom_todo import wecom_uia_reader

        captured_cmds: list[list[str]] = []

        def _fake_run(cmd, **kwargs):
            captured_cmds.append(list(cmd))
            self.assertEqual(kwargs.get("encoding"), "utf-8")
            return SimpleNamespace(returncode=0, stdout="__TITLE__:企微测试群\n周五前提交接口文档\n")

        with (
            patch.object(wecom_uia_reader.sys, "platform", "win32"),
            patch.object(wecom_uia_reader.subprocess, "run", side_effect=_fake_run),
        ):
            res = wecom_uia_reader._capture_via_powershell_uia()
            self.assertIsNotNone(res)
            title, lines = res
            self.assertEqual(title, "企微测试群")
            self.assertEqual(lines, ["周五前提交接口文档"])
            self.assertTrue(captured_cmds)
            self.assertIn("[Console]::OutputEncoding = [System.Text.Encoding]::UTF8", captured_cmds[0][-1])


if __name__ == "__main__":
    unittest.main()
