"""OneBot 11 client against a REAL local ThreadingHTTPServer mock (read-only invariant enforced)."""

from __future__ import annotations

import atexit
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

if str(PROJECT_ROOT := Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
if not os.environ.get("QQ_TODO_HOME"):
    _QQ_TEST_HOME = Path(tempfile.mkdtemp(prefix="qq_onebot_home_"))
    os.environ["QQ_TODO_HOME"] = str(_QQ_TEST_HOME)
    atexit.register(lambda p=_QQ_TEST_HOME: shutil.rmtree(p, ignore_errors=True))

from qq_todo.qq_onebot_client import QQOneBotClient, parse_onebot_message_text
from qq_todo.qq_source import QQSourceManager

TOKEN = "ob-secret-token"
NOW = int(time.time())
SEEN_PATHS: list[str] = []
SEEN_AUTH: list[str] = []


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # silence
        pass

    def _send(self, code, obj):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        SEEN_PATHS.append(self.path)
        SEEN_AUTH.append(self.headers.get("Authorization", ""))
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            self._send(401, {"status": "failed", "retcode": 1403, "message": "unauthorized"})
            return
        if self.path == "/get_login_info":
            self._send(200, {"status": "ok", "retcode": 0, "data": {"user_id": 20260001, "nickname": "测试小号"}})
        elif self.path == "/get_group_list":
            self._send(200, {"status": "ok", "retcode": 0, "data": [
                {"group_id": 500100, "group_name": "软工2301班通知群", "member_count": 58},
                {"group_id": 500200, "group_name": "数学建模社", "member_count": 120},
            ]})
        elif self.path == "/get_group_msg_history":
            gid = body.get("group_id")
            if gid == 500100:
                msgs = [
                    {"message_id": 1, "time": NOW - 300, "user_id": 111,
                     "sender": {"nickname": "李老师", "card": "辅导员李老师", "user_id": 111},
                     "message": [
                         {"type": "at", "data": {"qq": "all"}},
                         {"type": "text", "data": {"text": " 周五前提交实验报告"}},
                     ], "raw_message": ""},
                    {"message_id": 2, "time": NOW - 200, "user_id": 222,
                     "sender": {"nickname": "学委"},
                     "message": "[CQ:at,qq=20260001,name=测试小号] 请看[CQ:file,name=复习提纲.pdf,file=abc]"
                                "[CQ:face,id=14]&amp;下周三答辩",
                     "raw_message": ""},
                    {"message_id": 3, "time": NOW - 90 * 86400, "user_id": 333,
                     "sender": {"nickname": "旧人"}, "message": "老消息", "raw_message": ""},
                    {"message_id": 4, "time": NOW - 100, "user_id": 20260001,
                     "sender": {"nickname": "测试小号"},
                     "message": [{"type": "text", "data": {"text": "我自己发的"}}], "raw_message": ""},
                ]
            else:
                msgs = [{"message_id": 9, "time": NOW - 50, "user_id": 444,
                         "sender": {"nickname": "社长"},
                         "message": [{"type": "text", "data": {"text": "社团例会 20:00"}}],
                         "raw_message": ""}]
            self._send(200, {"status": "ok", "retcode": 0, "data": {"messages": msgs}})
        else:
            self._send(404, {"status": "failed", "retcode": 1404, "message": "no such api"})


class OneBotClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def client(self, token=TOKEN, **extra):
        cfg = {"base_url": self.base, "access_token": token, "timeout_sec": 5}
        cfg.update(extra)
        return QQOneBotClient(cfg)

    def test_array_segment_parsing(self):
        txt = parse_onebot_message_text([
            {"type": "at", "data": {"qq": "all"}},
            {"type": "text", "data": {"text": " 明天交作业 "}},
            {"type": "image", "data": {}},
            {"type": "file", "data": {"name": "a.docx"}},
        ])
        self.assertEqual(txt, "@全体成员 明天交作业 [图片][文件: a.docx]")

    def test_cq_code_parsing(self):
        txt = parse_onebot_message_text(
            "[CQ:at,qq=123,name=张三] 看[CQ:image,file=x.png][CQ:file,name=b.pdf]&amp;完"
        )
        self.assertEqual(txt, "@张三 看[图片][文件: b.pdf]&完")
        self.assertEqual(parse_onebot_message_text("", "[CQ:at,qq=all]集合"), "@全体成员集合")

    def test_connection_ok_and_auth_header(self):
        res = self.client().test_connection()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["group_count"], 2)
        self.assertEqual(res["nickname"], "测试小号")
        self.assertIn(f"Bearer {TOKEN}", SEEN_AUTH)

    def test_connection_bad_token(self):
        res = self.client(token="wrong").test_connection()
        self.assertFalse(res["ok"])
        self.assertIn("401", res["message"])

    def test_connection_refused(self):
        res = QQOneBotClient({"base_url": "http://127.0.0.1:1", "timeout_sec": 2}).test_connection()
        self.assertFalse(res["ok"])

    def test_fetch_recent_messages(self):
        msgs = self.client().fetch_recent_messages(since_ts=NOW - 3600)
        by_text = {m.text: m for m in msgs}
        self.assertIn("@全体成员 周五前提交实验报告", by_text)
        self.assertTrue(any("复习提纲.pdf" in t and "@测试小号" in t for t in by_text))
        self.assertTrue(any("&下周三答辩" in t for t in by_text))  # entity unescape
        self.assertNotIn("老消息", by_text)  # old filtered
        self.assertIn("社团例会 20:00", by_text)
        first = by_text["@全体成员 周五前提交实验报告"]
        self.assertEqual(first.sender_name, "辅导员李老师")  # card wins over nickname
        self.assertEqual(first.group_name, "软工2301班通知群")
        self.assertEqual(first.source_mode, "qq_onebot")
        self.assertEqual(first.chat_type, "group")
        self.assertTrue(by_text["我自己发的"].is_self)
        self.assertEqual([m.timestamp for m in msgs], sorted(m.timestamp for m in msgs))

    def test_source_manager_whitelist(self):
        cfg = {
            "qq_source_mode": "onebot",
            "onebot": {"base_url": self.base, "access_token": TOKEN, "timeout_sec": 5},
            "sync": {"group_whitelist": ["数学建模社"], "group_blacklist": []},
        }
        mgr = QQSourceManager(cfg)
        self.assertTrue(mgr.test_source()["ok"])
        msgs, meta = mgr.fetch_recent_messages(NOW - 3600)
        self.assertEqual({m.group_name for m in msgs}, {"数学建模社"})
        self.assertEqual(meta["source_mode"], "qq_onebot")

    def test_strictly_read_only(self):
        forbidden = ("send", "post", "write", "delete", "recall", "set_", "ban", "kick", "upload", "reply")
        public = [n for n in dir(QQOneBotClient) if not n.startswith("__")]
        for name in public:
            low = name.lower()
            self.assertFalse(low.startswith("send"), name)
            self.assertFalse(any(low.startswith(f) for f in forbidden), name)
        self.assertFalse([n for n in public if "send" in n.lower()])
        self.assertTrue(all(ep.startswith("/get_") for ep in QQOneBotClient._READ_ONLY_ENDPOINTS))
        with self.assertRaises(PermissionError):
            self.client()._call_readonly("/send_group_msg", {"group_id": 1, "message": "x"})
        with self.assertRaises(PermissionError):
            self.client()._call_readonly("/delete_msg", {"message_id": 1})
        SEEN_PATHS.clear()
        self.client().fetch_recent_messages(since_ts=NOW - 3600)
        self.assertTrue(SEEN_PATHS)
        self.assertTrue(all(p.startswith("/get_") for p in SEEN_PATHS), SEEN_PATHS)


if __name__ == "__main__":
    unittest.main()
