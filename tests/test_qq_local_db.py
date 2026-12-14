"""QQNT local DB: real SQLCipher4 synthetic nt_msg.db roundtrip, protobuf decode, recall filter."""

from __future__ import annotations

import atexit
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

if str(PROJECT_ROOT := Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
if not os.environ.get("QQ_TODO_HOME"):
    _QQ_TEST_HOME = Path(tempfile.mkdtemp(prefix="qq_localdb_home_"))
    os.environ["QQ_TODO_HOME"] = str(_QQ_TEST_HOME)
    atexit.register(lambda p=_QQ_TEST_HOME: shutil.rmtree(p, ignore_errors=True))

from qq_todo.config import SQLITE_HEADER, detect_qq_nt_dbs
from qq_todo.qq_local_db import (
    QQLocalDBReader,
    create_encrypted_test_nt_msg_db,
    decrypt_sqlcipher_db_pure_python,
)
from qq_todo.qq_protobuf import (
    encode_simple_pb40800,
    extract_text_from_pb40800,
    is_recalled_pb40600,
)

DB_KEY = "Qq!TestKey_1234567"
GROUP_ID = "700100200"
NOW = int(time.time())


def _build_plain_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE group_msg_table(
            [40001] INTEGER PRIMARY KEY, [40011] INTEGER, [40013] INTEGER,
            [40030] INTEGER, [40033] INTEGER, [40050] INTEGER,
            [40600] BLOB, [40800] BLOB);
        CREATE TABLE group_info([group_id] TEXT, [group_name] TEXT);
        CREATE TABLE profile_info([uin] TEXT, [nick] TEXT);
        """
    )
    conn.execute("INSERT INTO group_info VALUES(?,?)", (GROUP_ID, "软工2301班通知群"))
    conn.execute("INSERT INTO profile_info VALUES(?,?)", ("10001", "辅导员李老师"))
    rows = [
        (40001, int(GROUP_ID), 10001, NOW - 600, None,
         encode_simple_pb40800("本周五 18:00 前提交软件工程实验报告，发到学习委员邮箱")),
        (40002, int(GROUP_ID), 10001, NOW - 500, None,
         encode_simple_pb40800("请大家查看", at_targets=["@全体成员"])),
        (40003, int(GROUP_ID), 10001, NOW - 400, None,
         encode_simple_pb40800("", file_name="期末复习提纲.pdf")),
        (40600, int(GROUP_ID), 10001, NOW - 300, b"\x08\x01",
         encode_simple_pb40800("这条消息已被撤回-不应出现")),
        (40700, int(GROUP_ID), 10001, NOW - 90 * 86400, None,
         encode_simple_pb40800("三个月前的旧通知")),
        (40800, int(GROUP_ID), 10001, NOW - 100, None,
         encode_simple_pb40800("下周三 14:00 实验楼 B201 做课程答辩")),
    ]
    for r in rows:
        conn.execute(
            "INSERT INTO group_msg_table([40001],[40030],[40033],[40050],[40600],[40800]) "
            "VALUES(?,?,?,?,?,?)",
            (r[0], r[1], r[2], r[3], r[4], r[5]),
        )
    conn.commit()
    conn.close()


class ProtobufTests(unittest.TestCase):
    def test_roundtrip_text_at_file(self):
        self.assertIn("提交软件工程实验报告", extract_text_from_pb40800(encode_simple_pb40800("提交软件工程实验报告")))
        at = extract_text_from_pb40800(encode_simple_pb40800("请查看", at_targets=["@全体成员"]))
        self.assertIn("@全体成员", at)
        self.assertIn("请查看", at)
        f = extract_text_from_pb40800(encode_simple_pb40800("", file_name="复习提纲.pdf"))
        self.assertIn("复习提纲.pdf", f)

    def test_recall_flag(self):
        self.assertTrue(is_recalled_pb40600(b"\x08\x01"))
        self.assertFalse(is_recalled_pb40600(None))
        self.assertFalse(is_recalled_pb40600(b"\x00\x00"))
        self.assertFalse(is_recalled_pb40600(0))


class EncryptedDBTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="qq_localdb_")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.plain = self.tmp / "plain_src.db"
        _build_plain_db(self.plain)

    def _make_enc(self, name, hmac_alg):
        return create_encrypted_test_nt_msg_db(
            self.plain, self.tmp / name, DB_KEY, hmac_alg=hmac_alg
        )

    def _cfg(self, db_path, key=DB_KEY, hmac_alg="HMAC_SHA1"):
        return {"db_path": str(db_path), "db_key": key, "hmac_alg": hmac_alg}

    def test_header_is_not_plain_and_has_1024_skip(self):
        enc = self._make_enc("nt_msg.db", "HMAC_SHA1")
        raw = enc.read_bytes()
        self.assertFalse(raw.startswith(SQLITE_HEADER))
        self.assertTrue(raw.startswith(b"QQNT_TEST_HEADER_V1"))
        self.assertEqual((len(raw) - 1024) % 4096, 0)

    def _roundtrip(self, hmac_alg):
        enc = self._make_enc(f"nt_msg_{hmac_alg}.db", hmac_alg)
        out = self.tmp / f"dec_{hmac_alg}.db"
        meta = decrypt_sqlcipher_db_pure_python(enc, out, DB_KEY, hmac_alg=hmac_alg)
        self.assertEqual(meta["mode"], "pure_python_sqlcipher")
        self.assertEqual(meta["bad_pages"], 0)
        self.assertEqual(meta["hmac_alg"], hmac_alg)
        self.assertTrue(out.read_bytes().startswith(SQLITE_HEADER))
        conn = sqlite3.connect(str(out))
        try:
            n = conn.execute("SELECT COUNT(*) FROM group_msg_table").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(n, 6)

        reader = QQLocalDBReader(self._cfg(enc, hmac_alg=hmac_alg))
        probe = reader.test_connection()
        self.assertTrue(probe["ok"], probe)
        self.assertEqual(probe["message_count"], 6)
        self.assertEqual(probe["group_count"], 1)
        self.assertEqual(probe["decrypt_mode"], "pure_python_sqlcipher")

        msgs = reader.fetch_recent_messages(since_ts=NOW - 86400)
        texts = [m.text for m in msgs]
        joined = "\n".join(texts)
        self.assertIn("软件工程实验报告", joined)
        self.assertIn("@全体成员", joined)
        self.assertIn("期末复习提纲.pdf", joined)
        self.assertIn("课程答辩", joined)
        self.assertNotIn("已被撤回", joined)  # [40600] recalled filtered
        self.assertNotIn("三个月前", joined)  # old timestamp excluded by since_ts
        self.assertEqual(len(msgs), 4)
        self.assertTrue(all(m.group_name == "软工2301班通知群" for m in msgs))
        self.assertTrue(all(m.sender_name == "辅导员李老师" for m in msgs))
        self.assertEqual([m.timestamp for m in msgs], sorted(m.timestamp for m in msgs))
        # wider window picks up the old one but still not the recalled one
        wide = "\n".join(m.text for m in reader.fetch_recent_messages(since_ts=0))
        self.assertIn("三个月前", wide)
        self.assertNotIn("已被撤回", wide)

    def test_roundtrip_hmac_sha1(self):
        self._roundtrip("HMAC_SHA1")

    def test_roundtrip_hmac_sha512(self):
        self._roundtrip("HMAC_SHA512")

    def test_wrong_key_diagnostic(self):
        enc = self._make_enc("nt_msg.db", "HMAC_SHA1")
        with self.assertRaises(ValueError) as ctx:
            decrypt_sqlcipher_db_pure_python(enc, self.tmp / "x.db", "WRONG-KEY")
        self.assertIn("DB Key", str(ctx.exception))
        probe = QQLocalDBReader(self._cfg(enc, key="WRONG-KEY")).test_connection()
        self.assertFalse(probe["ok"])
        self.assertIn("DB Key", probe["message"])
        empty = QQLocalDBReader(self._cfg(enc, key="")).test_connection()
        self.assertFalse(empty["ok"])
        self.assertIn("DB Key", empty["message"])

    def test_plaintext_shadow_copy_is_read_only_on_source(self):
        plain_dir = self.tmp / "Tencent Files" / "123456" / "nt_qq" / "nt_db"
        plain_dir.mkdir(parents=True)
        shadow_src = plain_dir / "nt_msg_plain.db"
        shadow_src.write_bytes(self.plain.read_bytes())
        before = shadow_src.read_bytes()
        mtime = shadow_src.stat().st_mtime_ns

        detected = detect_qq_nt_dbs([self.tmp / "Tencent Files"])
        self.assertEqual(len(detected), 1)
        self.assertTrue(detected[0]["is_plaintext"])
        self.assertEqual(detected[0]["uin"], "123456")

        reader = QQLocalDBReader({"db_path": str(shadow_src)})
        probe = reader.test_connection()
        self.assertTrue(probe["ok"], probe)
        self.assertEqual(probe["decrypt_mode"], "plaintext")
        msgs = reader.fetch_recent_messages(since_ts=NOW - 86400)
        self.assertEqual(len(msgs), 4)
        # source file untouched (shadow copy only)
        self.assertEqual(shadow_src.read_bytes(), before)
        self.assertEqual(shadow_src.stat().st_mtime_ns, mtime)
        self.assertFalse((plain_dir / "decrypted_nt_msg.db").exists())

    def test_missing_db_is_clean_error(self):
        probe = QQLocalDBReader({"db_path": str(self.tmp / "nope.db")}).test_connection()
        self.assertFalse(probe["ok"])


if __name__ == "__main__":
    unittest.main()
