"""Explicit local WeChat snapshot preparation: only synthetic fixtures."""

from contextlib import closing
import hashlib
import hmac
import json
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from bridge import engine_setup, wechat_cli_reader, wechat_db_client, wechat_live, wechat_sqlite_reader
from bridge import auto_todo_worker as worker
from bridge.wechat_sqlite_reader import SnapshotError, local_directory

GROUP = "lesson@chatroom"
USER = "wxid_owner"


def seed_snapshot(root: Path):
    (root / "session").mkdir(parents=True)
    with closing(sqlite3.connect(root / "session" / "session.db")) as db, db:
        db.execute("CREATE TABLE SessionTable(username,sort_timestamp,last_timestamp,is_hidden,summary)")
        db.execute("INSERT INTO SessionTable VALUES(?,3,1,0,'secret-preview')", (GROUP,))
    (root / "contact").mkdir()
    with closing(sqlite3.connect(root / "contact" / "contact.db")) as db, db:
        db.execute("CREATE TABLE contact(username,nick_name,remark,alias,is_self DEFAULT 0)")
        db.executemany("INSERT INTO contact(username,nick_name,remark,alias) VALUES(?,?,?,?)",
                       [(GROUP, "合成班级", "", "course"), ("wxid_teacher", "老师", "张老师", "teacher")])
    (root / "message").mkdir()
    table = "Msg_" + hashlib.md5(GROUP.encode(), usedforsecurity=False).hexdigest()
    with closing(sqlite3.connect(root / "message" / "message_0.db")) as db, db:
        db.execute("CREATE TABLE Name2Id(user_name)")
        db.execute("INSERT INTO Name2Id VALUES(?)", ("wxid_teacher",))
        db.execute(f"""CREATE TABLE {table}(sort_seq,create_time,local_type,message_content,
                   compress_content,status,source,packed_info_data,server_id INTEGER,real_sender_id)""")
        db.execute(f"INSERT INTO {table} VALUES(1,1700000000,1,'wxid_teacher:\n请提交实验报告',NULL,0,'',NULL,77,1)")
    return table


def hashes(folder: Path):
    return {p.relative_to(folder): hashlib.sha256(p.read_bytes()).digest()
            for p in folder.rglob("*") if p.is_file()}


def encrypt_pages(plaintext: bytes, key_hex: str) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    key = bytes.fromhex(key_hex)
    data = bytearray(plaintext)
    if len(data) % 4096:
        data.extend(b"\0" * (4096 - len(data) % 4096))
    salt = os.urandom(16)
    mac_key = hashlib.pbkdf2_hmac("sha512", key, bytes(b ^ 0x3A for b in salt), 2, dklen=32)
    out = bytearray()
    for index in range(0, len(data), 4096):
        page = index // 4096 + 1
        block = bytes(data[index:index + 4096])
        iv = os.urandom(16)
        body = block[16:4016] if page == 1 else block[:4016]
        cipher = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
        ciphertext = cipher.update(body) + cipher.finalize()
        mac = hmac.new(mac_key, ciphertext + iv, hashlib.sha512)
        mac.update(struct.pack("<I", page))
        out.extend((salt if page == 1 else b"") + ciphertext + iv + mac.digest())
    return bytes(out)


def decrypted_expected(plaintext: bytes) -> bytes:
    data = bytearray(plaintext)
    if len(data) % 4096:
        data.extend(b"\0" * (4096 - len(data) % 4096))
    out = bytearray()
    for index in range(0, len(data), 4096):
        block = bytes(data[index:index + 4096])
        if index == 0:
            out.extend(b"SQLite format 3\0" + block[16:4016])
        else:
            out.extend(block[:4016])
        out.extend(b"\0" * 80)
    return bytes(out)


class LiveSnapshotTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = self.root / "bridge-data"
        self.source = self.root / "wxid_owner_ab12" / "db_storage"
        self.table = seed_snapshot(self.source)
        self.enterContext(patch.object(wechat_live, "DATA_DIR", self.data))
        self.enterContext(patch.object(wechat_live, "CACHE_ROOT", self.data / "wechat-live"))
        self.enterContext(patch.object(wechat_sqlite_reader, "DATA_DIR", self.data))
        self.enterContext(patch.object(worker, "WORKER_CONFIG_PATH", self.root / "auto_worker.json"))
        self.calls = []
        self.real_components = wechat_cli_reader.prepare_components
        self.enterContext(patch.object(wechat_cli_reader, "prepare_components",
                                       return_value=(str(self.root / "node.exe"), self.root / "prepare.mjs")))
        self.real_request = wechat_live._request
        self.request_mock = patch.object(wechat_live, "_request", side_effect=self.fake_request)
        self.request_mock.start()
        self.addCleanup(self.request_mock.stop)

    def fake_request(self, source, cache, keys):
        self.calls.append((str(source), dict(keys or {})))
        if cache.exists():
            shutil.rmtree(cache)
        shutil.copytree(source, cache)
        return {"ok": True, "dbCount": 3, "decrypted": 3, "failed": 0,
                "keys": {"session/session.db": {"enc_key": "a" * 64}}}

    def test_reads_private_cache_and_only_redecrypts_on_change(self):
        before = hashes(self.source)
        reader = wechat_live.LiveWeChatReader(self.source)
        status = reader.get_status()
        self.assertEqual(status["readerMode"], "live")
        self.assertEqual(status["selfWxid"], USER)
        self.assertEqual(reader.list_sessions()[0]["nickname"], "合成班级")
        self.assertEqual(reader.get_messages(GROUP)[0]["content"], "请提交实验报告")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(hashes(self.source), before)
        cache = wechat_live.CACHE_ROOT / wechat_live.source_id(self.source)
        self.assertTrue((cache / "session" / "session.db").is_file())
        key_cache = wechat_live.CACHE_ROOT / (wechat_live.source_id(self.source) + ".keys.json")
        self.assertNotIn("a" * 64, key_cache.read_text(encoding="utf-8"))
        with closing(sqlite3.connect(self.source / "message" / "message_0.db")) as db, db:
            db.execute(f"INSERT INTO {self.table} VALUES(2,1700000001,1,'新消息',NULL,0,'',NULL,78,1)")
        after_mutation = hashes(self.source)
        reader.refresh()
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(reader.get_messages(GROUP)[-1]["content"], "新消息")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(hashes(self.source), after_mutation)

    def test_cache_path_is_denied_without_explicit_allowance(self):
        cache = wechat_live.CACHE_ROOT / "x"
        cache.mkdir(parents=True)
        with self.assertRaises(SnapshotError):
            local_directory(cache)
        self.assertEqual(local_directory(cache, allow_cache=True), cache.resolve())

    def test_failed_key_extraction_is_reported_without_paths(self):
        self.enterContext(patch.object(wechat_live, "_request",
                                       side_effect=SnapshotError("wechat_not_running")))
        report = wechat_db_client.diagnose_wechat_connection(
            worker_cfg=dict(wechat_reader_mode="live", wechat_data_dir=str(self.source),
                            wechat_self_wxid=USER))
        self.assertEqual(report["code"], "wechat_not_running")
        self.assertEqual(report["title"], "无法取得微信数据库密钥")
        self.assertNotIn(str(self.source), json.dumps(report, ensure_ascii=False))

    def test_setup_auto_detects_source_and_saves_identity(self):
        self.enterContext(patch.object(wechat_db_client, "detect_wechat_db_paths",
                                       return_value=SimpleNamespace(db_storage_dir=str(self.source),
                                                                    self_wxid=USER)))
        self.enterContext(patch.object(wechat_live, "available", return_value=True))
        result = engine_setup.configure_wechat({"reader_mode": "live"})
        self.assertTrue(result["saved"])
        self.assertEqual(result["wechat_diagnosis"]["code"], "ready")
        self.assertEqual(result["wechat_source"]["mode"], "live")
        saved = json.loads((self.root / "auto_worker.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["wechat_reader_mode"], "live")
        self.assertEqual(saved["wechat_data_dir"], str(self.source.resolve()))
        self.assertEqual(saved["wechat_self_wxid"], USER)

    def test_installed_first_run_auto_configures_once_without_selecting_chats(self):
        self.enterContext(patch.object(wechat_live, "available", return_value=True))
        self.enterContext(patch.object(wechat_db_client, "detect_wechat_db_paths",
                                       return_value=SimpleNamespace(db_storage_dir=str(self.source), self_wxid=USER)))
        with patch.object(sys, "frozen", True, create=True):
            self.assertTrue(wechat_live.auto_configure_installed())
        saved = json.loads((self.root / "auto_worker.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["wechat_reader_mode"], "live")
        self.assertEqual(saved["wechat_data_dir"], str(self.source.resolve()))
        self.assertEqual(saved["wechat_self_wxid"], USER)
        self.assertEqual(saved["backend"], "rules")
        self.assertNotIn("onboarding_completed", saved)
        with patch.object(sys, "frozen", True, create=True):
            self.assertFalse(wechat_live.auto_configure_installed())
        self.assertEqual(self.calls, [])

    def test_auto_configuration_never_overrides_explicit_source(self):
        explicit = json.dumps({"backend": "rules", "wechat_reader_mode": "native",
                               "wechat_data_dir": "X:/", "wechat_self_wxid": USER})
        (self.root / "auto_worker.json").write_text(explicit, encoding="utf-8")
        self.enterContext(patch.object(wechat_live, "available", return_value=True))
        self.enterContext(patch.object(wechat_db_client, "detect_wechat_db_paths",
                                       return_value=SimpleNamespace(db_storage_dir=str(self.source), self_wxid=USER)))
        with patch.object(sys, "frozen", True, create=True):
            self.assertFalse(wechat_live.auto_configure_installed())
        self.assertEqual((self.root / "auto_worker.json").read_text(encoding="utf-8"), explicit)

    def test_missing_helper_fails_closed(self):
        self.request_mock.stop()
        try:
            with patch.object(wechat_cli_reader, "prepare_components", return_value=None):
                with self.assertRaises(SnapshotError) as exc:
                    wechat_live.prepare_snapshot(self.source)
            self.assertEqual(exc.exception.code, "bundled_unavailable")
        finally:
            self.request_mock.start()

    def test_real_helper_env_keeps_only_windows_paths_for_weixin_detection(self):
        from types import SimpleNamespace

        self.request_mock.stop()
        try:
            payload = json.dumps({"ok": True, "dbCount": 1, "decrypted": 1, "failed": 0,
                                  "keys": {}}).encode("utf-8")
            with (
                patch.object(wechat_cli_reader, "prepare_components",
                             return_value=(str(self.root / "node.exe"), self.root / "prepare.mjs")),
                patch.object(wechat_live.subprocess, "run",
                             return_value=SimpleNamespace(returncode=0, stdout=payload, stderr=b"")) as run,
                patch.dict(os.environ, {"SystemRoot": r"C:\Windows", "WINDIR": r"C:\Windows",
                                        "COMSPEC": r"C:\Windows\System32\cmd.exe",
                                        "PATH": r"C:\untrusted-tools;C:\Windows\System32",
                                        "OPENAI_API_KEY": "must-not-leak"}),
            ):
                result = self.real_request(self.source, self.root / "out", {})
            env = run.call_args.kwargs["env"]
            self.assertTrue(result["ok"])
            self.assertEqual(env["COMSPEC"], r"C:\Windows\System32\cmd.exe")
            self.assertEqual(env["SYSTEMROOT"], r"C:\Windows")
            self.assertIn(r"C:\Windows\System32", env["PATH"].split(os.pathsep))
            self.assertNotIn("untrusted-tools", env["PATH"])
            self.assertNotIn("OPENAI_API_KEY", env)
            self.assertNotIn("NODE_OPTIONS", env)
        finally:
            self.request_mock.start()

    @unittest.skipUnless(os.name == "nt" and wechat_cli_reader.prepare_components(),
                         "requires Windows and the built prepare helper")
    def test_real_helper_decrypts_without_scanning_memory_when_key_supplied(self):
        source = self.root / "encrypted"
        cache = self.root / "decrypted"
        key = "b" * 64
        files = {"session/session.db": b"\x10" * 4096 + b"session",
                 "contact/contact.db": b"\x20" * 4096 + b"contact",
                 "message/message_0.db": b"\x30" * 4096 + b"message"}
        for rel, plain in files.items():
            dest = source / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(encrypt_pages(plain, key))
        with patch.object(wechat_cli_reader, "prepare_components", self.real_components):
            result = self.real_request(source, cache, {rel: {"enc_key": key} for rel in files})
        self.assertTrue(result["ok"])
        self.assertFalse(result["keyExtracted"])
        for rel, plain in files.items():
            self.assertEqual((cache / rel).read_bytes(), decrypted_expected(plain))


if __name__ == "__main__":
    unittest.main()
