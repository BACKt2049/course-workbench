"""Unit tests for read-only WXWork local SQLite DB, SQLCipher 4 decryptor & `wecom_drop/` reader."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

if str(PROJECT_ROOT := Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from wecom_todo.config import WeComConfig, discover_wxwork_accounts
from wecom_todo.wecom_local_db import (
    WeComDropReader,
    WeComLocalDBReader,
    create_encrypted_test_wecom_db,
    read_plaintext_wecom_sqlite,
)

NOW = int(time.time())


def _create_sample_wxwork_data_dir(data_dir: Path) -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)

    # Sibling session.db
    s_conn = sqlite3.connect(str(data_dir / "session.db"))
    s_conn.execute("CREATE TABLE session_info (conv_id TEXT PRIMARY KEY, name TEXT)")
    s_conn.execute("INSERT INTO session_info VALUES (?, ?)", ("conv_100", "项目评审群"))
    s_conn.execute("INSERT INTO session_info VALUES (?, ?)", ("conv_200", "产品研发组"))
    s_conn.commit()
    s_conn.close()

    # Sibling user.db
    u_conn = sqlite3.connect(str(data_dir / "user.db"))
    u_conn.execute("CREATE TABLE user_info (user_id TEXT PRIMARY KEY, name TEXT)")
    u_conn.execute("INSERT INTO user_info VALUES (?, ?)", ("u_pm", "王经理"))
    u_conn.execute("INSERT INTO user_info VALUES (?, ?)", ("u_dev", "李工程师"))
    u_conn.commit()
    u_conn.close()

    # Main message.db
    msg_db = data_dir / "message.db"
    m_conn = sqlite3.connect(str(msg_db))
    m_conn.execute(
        """
        CREATE TABLE messages (
            msg_id INTEGER PRIMARY KEY,
            conv_id TEXT,
            sender_id TEXT,
            create_time INTEGER,
            content TEXT,
            is_self INTEGER DEFAULT 0,
            is_recalled INTEGER DEFAULT 0
        )
        """
    )
    rows = [
        (1, "conv_100", "u_pm", NOW - 300, "周五前提交接口文档到共享目录", 0, 0),
        (2, "conv_200", "u_dev", NOW - 180, "明天 14:30 组织联调进度对齐会", 0, 0),
        (3, "conv_100", "u_dev", NOW - 120, "这条消息已撤回-不应返回", 0, 1),
        (4, "conv_100", "u_pm", NOW - 86400 * 30, "一个月前的历史归档消息", 0, 0),
    ]
    m_conn.executemany("INSERT INTO messages VALUES (?,?,?,?,?,?,?)", rows)
    m_conn.commit()
    m_conn.close()
    return msg_db


class WeComLocalDBTests(unittest.TestCase):
    def test_discover_wxwork_accounts_readonly(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wxwork_root_") as tmp:
            root = Path(tmp) / "WXWork"
            (root / "Global").mkdir(parents=True)
            (root / "Cache").mkdir(parents=True)

            acct1_data = root / "16888500001" / "Data"
            _create_sample_wxwork_data_dir(acct1_data)

            acct2_data = root / "16888500002" / "Data"
            acct2_data.mkdir(parents=True)
            (acct2_data / "message.db").write_bytes(b"ENCRYPTED_HEADER_BYTES" * 200)

            accounts = discover_wxwork_accounts(search_roots=[root])
            self.assertEqual(len(accounts), 2)
            # Plaintext account sorted first
            self.assertEqual(accounts[0]["uid"], "16888500001")
            self.assertTrue(accounts[0]["has_plaintext_db"])
            self.assertEqual(accounts[1]["uid"], "16888500002")
            self.assertTrue(accounts[1]["has_encrypted_db"])

    def test_plaintext_sqlite_shadow_read_resolves_names_and_filters_recalls(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wxwork_plain_") as tmp:
            data_dir = Path(tmp) / "Data"
            msg_db = _create_sample_wxwork_data_dir(data_dir)
            before_bytes = msg_db.read_bytes()

            cfg = WeComConfig(source_mode="local_db", wxwork_data_dir=str(data_dir))
            reader = WeComLocalDBReader(cfg)
            probe = reader.test_connection()
            self.assertTrue(probe["ok"])
            self.assertEqual(probe["decrypt_mode"], "plaintext")

            msgs = reader.fetch_recent_messages(since_ts=NOW - 3600, limit=50)
            self.assertEqual(len(msgs), 2)
            texts = [m["text"] for m in msgs]
            self.assertTrue(any("周五前提交接口文档" in t for t in texts))
            self.assertTrue(any("联调进度对齐会" in t for t in texts))
            self.assertFalse(any("已撤回" in t for t in texts))

            by_text = {m["text"]: m for m in msgs}
            m1 = by_text["周五前提交接口文档到共享目录"]
            self.assertEqual(m1["chat_name"], "项目评审群")
            self.assertEqual(m1["sender_name"], "王经理")
            self.assertEqual(m1["platform"], "wecom")

            # Live DB file must remain byte-for-byte untouched
            self.assertEqual(msg_db.read_bytes(), before_bytes)

    def test_encrypted_sqlcipher4_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wxwork_enc_") as tmp:
            tmp_dir = Path(tmp)
            plain_dir = tmp_dir / "plain"
            plain_db = _create_sample_wxwork_data_dir(plain_dir)

            enc_dir = tmp_dir / "enc_data"
            enc_db = enc_dir / "message.db"
            db_key = "WeComTestCipherKey!2026"
            create_encrypted_test_wecom_db(
                plain_db,
                enc_db,
                key=db_key,
                kdf_iter=4000,
                hmac_alg="HMAC_SHA512",
                kdf_alg="PBKDF2_HMAC_SHA512",
            )

            # Wrong key must fail cleanly
            bad_reader = WeComLocalDBReader(
                WeComConfig(wxwork_data_dir=str(enc_dir), db_key="WrongKey", kdf_iter=4000)
            )
            self.assertFalse(bad_reader.test_connection()["ok"])

            # Correct key decrypts read-only and returns messages
            good_reader = WeComLocalDBReader(
                WeComConfig(wxwork_data_dir=str(enc_dir), db_key=db_key, kdf_iter=4000)
            )
            probe = good_reader.test_connection()
            self.assertTrue(probe["ok"])
            self.assertEqual(probe["decrypt_mode"], "pure_python_sqlcipher")
            msgs = good_reader.fetch_recent_messages(since_ts=NOW - 3600)
            self.assertEqual(len(msgs), 2)
            self.assertTrue(any("周五前提交接口文档" in m["text"] for m in msgs))


class WeComDropReaderTests(unittest.TestCase):
    def test_drop_folder_reads_txt_json_jsonl_csv_and_sqlite(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wecom_drop_") as tmp:
            drop_dir = Path(tmp) / "wecom_drop"
            drop_dir.mkdir(parents=True)

            # 1) Standard WeCom .txt export
            (drop_dir / "产品研发组.txt").write_text(
                "王经理 2026-12-06 10:30:00\n"
                "请大家周五前提交接口文档\n"
                "附带联调示例参数\n\n"
                "李工程师 2026-12-06 10:35:00\n"
                "收到\n",
                encoding="utf-8",
            )

            # 2) .json export
            (drop_dir / "review_export.json").write_text(
                json.dumps(
                    {
                        "messages": [
                            {
                                "msg_id": "drop_j_1",
                                "chat_name": "项目评审群",
                                "sender_name": "赵主管",
                                "timestamp": NOW - 200,
                                "text": "周四 15:00 评审 Q4 技术架构方案",
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            # 3) .jsonl export
            (drop_dir / "stream.jsonl").write_text(
                json.dumps(
                    {
                        "msg_id": "drop_jl_1",
                        "chat_name": "版本发布群",
                        "sender_name": "周运维",
                        "timestamp": NOW - 150,
                        "content": "今晚 20:00 前确认灰度发布回滚预案",
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )

            # 4) .csv export
            (drop_dir / "weekly.csv").write_text(
                "chat_name,sender_name,timestamp,content\n"
                f"研发周报群,孙助理,{NOW - 100},请各位今天 18:00 前填报本周研发周报\n",
                encoding="utf-8",
            )

            # 5) Plaintext .db snapshot dropped in wecom_drop
            snap_db = drop_dir / "snapshot.db"
            conn = sqlite3.connect(str(snap_db))
            conn.execute(
                "CREATE TABLE chat_msg (id INTEGER PRIMARY KEY, chat_name TEXT, sender_name TEXT, create_time INTEGER, content TEXT)"
            )
            conn.execute(
                "INSERT INTO chat_msg VALUES (1, '测试专项群', '陈测试', ?, '周三前补齐核心接口自动化用例')",
                (NOW - 50,),
            )
            conn.commit()
            conn.close()

            reader = WeComDropReader(drop_dir)
            status = reader.test_connection()
            self.assertTrue(status["ok"])
            self.assertEqual(status["file_count"], 5)

            msgs = reader.fetch_recent_messages(since_ts=0, limit=100)
            self.assertGreaterEqual(len(msgs), 6)
            joined = "\n".join(m["text"] for m in msgs)
            self.assertIn("周五前提交接口文档", joined)
            self.assertIn("附带联调示例参数", joined)
            self.assertIn("Q4 技术架构方案", joined)
            self.assertIn("灰度发布回滚预案", joined)
            self.assertIn("本周研发周报", joined)
            self.assertIn("核心接口自动化用例", joined)
            self.assertTrue(all(m["platform"] == "wecom" for m in msgs))

            # Direct helper sanity check
            snap_msgs, _ = read_plaintext_wecom_sqlite(snap_db, since_ts=0)
            self.assertEqual(len(snap_msgs), 1)


if __name__ == "__main__":
    unittest.main()
