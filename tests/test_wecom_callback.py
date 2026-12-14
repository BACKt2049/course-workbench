"""Live localhost HTTP tests for WeComCallbackServer & SQLite WeComInboxStore."""

from __future__ import annotations

import base64
import json
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

if str(PROJECT_ROOT := Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from wecom_todo.config import WeComConfig
from wecom_todo.wecom_callback import (
    WeComCallbackServer,
    parse_wecom_webhook_json,
    parse_wecom_xml_message,
)
from wecom_todo.wecom_crypto import compute_signature, encrypt_message

TEST_AES_KEY = base64.b64encode(bytes(range(32, 64))).decode("ascii").rstrip("=")
TEST_TOKEN = "DemoCallbackToken2026"
TEST_CORP_ID = "ww_enterprise_demo"
TEST_SECRET = "wh_secret_demo_9988"


def _local_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_request(
    url: str,
    *,
    method: str = "GET",
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, str]:
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    opener = _local_opener()
    try:
        with opener.open(req, timeout=5) as resp:
            return int(resp.status), resp.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        return int(err.code), err.read().decode("utf-8", errors="replace")


class WeComCallbackServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wecom_cb_test_")
        self.tmp_dir = Path(self._tmp.name)
        self.inbox_path = self.tmp_dir / "wecom_inbox.db"
        self.cfg = WeComConfig(
            source_mode="callback",
            callback_host="127.0.0.1",
            callback_port=0,  # ephemeral port
            corp_id=TEST_CORP_ID,
            token=TEST_TOKEN,
            encoding_aes_key=TEST_AES_KEY,
            webhook_secret=TEST_SECRET,
            inbox_db_path=str(self.inbox_path),
            drop_dir=str(self.tmp_dir / "drop"),
        )
        self.server = WeComCallbackServer(self.cfg, quiet=True)
        self.base_url = self.server.start()

    def tearDown(self) -> None:
        self.server.stop()
        self._tmp.cleanup()

    def test_health_endpoint(self) -> None:
        status, body = _http_request(f"{self.base_url}/health")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertTrue(data["ok"])
        self.assertTrue(data["crypto_configured"])
        self.assertEqual(data["inbox_count"], 0)

    def test_get_echostr_verification_and_tamper_rejection(self) -> None:
        echostr_plain = "wecom_verify_challenge_2026"
        echostr_enc = encrypt_message(TEST_AES_KEY, echostr_plain, corp_id=TEST_CORP_ID)
        ts, nonce = "1733485000", "nonce_777"
        sig = compute_signature(TEST_TOKEN, ts, nonce, echostr_enc)

        qs = urllib.parse.urlencode(
            {"msg_signature": sig, "timestamp": ts, "nonce": nonce, "echostr": echostr_enc}
        )
        status, body = _http_request(f"{self.base_url}/wecom/callback?{qs}")
        self.assertEqual(status, 200)
        self.assertEqual(body, echostr_plain)

        # Tampered signature -> 403
        bad_qs = urllib.parse.urlencode(
            {"msg_signature": "f" * 40, "timestamp": ts, "nonce": nonce, "echostr": echostr_enc}
        )
        bad_status, _ = _http_request(f"{self.base_url}/wecom/callback?{bad_qs}")
        self.assertEqual(bad_status, 403)

        # Missing echostr -> 400
        miss_status, _ = _http_request(f"{self.base_url}/wecom/callback?timestamp={ts}")
        self.assertEqual(miss_status, 400)

    def test_post_encrypted_xml_and_dedup(self) -> None:
        now_ts = int(time.time())
        inner_xml = (
            "<xml>"
            f"<ToUserName><![CDATA[{TEST_CORP_ID}]]></ToUserName>"
            "<FromUserName><![CDATA[li_architect]]></FromUserName>"
            "<SenderName><![CDATA[李架构师]]></SenderName>"
            "<ChatId><![CDATA[wr_proj_review_01]]></ChatId>"
            "<ChatName><![CDATA[项目评审群]]></ChatName>"
            f"<CreateTime>{now_ts}</CreateTime>"
            "<MsgType><![CDATA[text]]></MsgType>"
            "<Content><![CDATA[@所有人 请在周五 18:00 前提交接口文档与联调清单]]></Content>"
            "<MsgId>90001001</MsgId>"
            "<AgentID>1000012</AgentID>"
            "</xml>"
        )
        enc_b64 = encrypt_message(TEST_AES_KEY, inner_xml, corp_id=TEST_CORP_ID)
        outer_xml = f"<xml><ToUserName><![CDATA[{TEST_CORP_ID}]]></ToUserName><Encrypt><![CDATA[{enc_b64}]]></Encrypt></xml>"
        ts, nonce = str(now_ts), "post_nonce_1"
        sig = compute_signature(TEST_TOKEN, ts, nonce, enc_b64)
        qs = urllib.parse.urlencode({"msg_signature": sig, "timestamp": ts, "nonce": nonce})

        # Valid POST
        status, body = _http_request(
            f"{self.base_url}/wecom/callback?{qs}",
            method="POST",
            data=outer_xml.encode("utf-8"),
            headers={"Content-Type": "application/xml"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(body, "success")

        # Duplicate POST with identical MsgId -> still 200, inbox count stays 1!
        status2, _ = _http_request(
            f"{self.base_url}/wecom/callback?{qs}",
            method="POST",
            data=outer_xml.encode("utf-8"),
            headers={"Content-Type": "application/xml"},
        )
        self.assertEqual(status2, 200)
        self.assertEqual(self.server.store.count(), 1)

        msgs = self.server.store.fetch_messages(since_ts=now_ts - 60)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["msg_id"], "90001001")
        self.assertEqual(msgs[0]["platform"], "wecom")
        self.assertEqual(msgs[0]["chat_name"], "项目评审群")
        self.assertIn("提交接口文档", msgs[0]["text"])

        # Tampered signature on POST -> 403
        bad_qs = urllib.parse.urlencode({"msg_signature": "a" * 40, "timestamp": ts, "nonce": nonce})
        bad_status, _ = _http_request(
            f"{self.base_url}/wecom/callback?{bad_qs}",
            method="POST",
            data=outer_xml.encode("utf-8"),
        )
        self.assertEqual(bad_status, 403)

    def test_post_json_webhook_auth_and_dedup(self) -> None:
        now_ts = int(time.time())
        payload = {
            "messages": [
                {
                    "msg_id": "wh_msg_001",
                    "chat_id": "room_dev_01",
                    "chat_name": "产品研发组",
                    "sender_id": "wang_pm",
                    "sender_name": "王经理",
                    "timestamp": now_ts,
                    "msgtype": "text",
                    "text": {"content": "明天上午 10:00 召开迭代需求评审会，请提前准备原型"},
                },
                {
                    "msg_id": "wh_msg_002",
                    "chat_id": "room_dev_01",
                    "chat_name": "产品研发组",
                    "sender_id": "chen_qa",
                    "sender_name": "陈测试",
                    "timestamp": now_ts + 5,
                    "content": "周五前完成回归测试报告并上传归档",
                },
            ]
        }
        raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        # Missing secret -> 401
        unauth_status, _ = _http_request(
            f"{self.base_url}/wecom/webhook",
            method="POST",
            data=raw_body,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(unauth_status, 401)

        # Valid secret -> 200 & inserted=2
        status, body = _http_request(
            f"{self.base_url}/wecom/webhook",
            method="POST",
            data=raw_body,
            headers={"Content-Type": "application/json", "X-WeCom-Secret": TEST_SECRET},
        )
        self.assertEqual(status, 200)
        res = json.loads(body)
        self.assertTrue(res["ok"])
        self.assertEqual(res["inserted"], 2)
        self.assertEqual(res["duplicates"], 0)

        # Re-posting same batch -> inserted=0, duplicates=2
        status2, body2 = _http_request(
            f"{self.base_url}/wecom/webhook",
            method="POST",
            data=raw_body,
            headers={"Content-Type": "application/json", "X-WeCom-Secret": TEST_SECRET},
        )
        self.assertEqual(status2, 200)
        res2 = json.loads(body2)
        self.assertEqual(res2["inserted"], 0)
        self.assertEqual(res2["duplicates"], 2)
        self.assertEqual(self.server.store.count(), 2)

        sessions = self.server.store.list_sessions()
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["chat_name"], "产品研发组")
        self.assertEqual(sessions[0]["message_count"], 2)

    def test_webhook_on_message_fires_only_for_new_records_not_duplicates(self) -> None:
        received: list[str] = []
        self.server.on_message = lambda rec: received.append(str(rec.get("msg_id") or ""))
        self.server._httpd.on_message = self.server.on_message
        now_ts = int(time.time())

        batch1 = {
            "messages": [
                {"msg_id": "dup_1", "chat_name": "研发群", "sender_name": "甲", "timestamp": now_ts, "content": "周五交文档"},
                {"msg_id": "dup_2", "chat_name": "研发群", "sender_name": "乙", "timestamp": now_ts + 1, "content": "周六评审"},
            ]
        }
        s1, b1 = _http_request(
            f"{self.base_url}/wecom/webhook",
            method="POST",
            data=json.dumps(batch1, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-WeCom-Secret": TEST_SECRET},
        )
        self.assertEqual(s1, 200)
        self.assertEqual(json.loads(b1)["inserted"], 2)
        self.assertEqual(received, ["dup_1", "dup_2"])

        # Re-send dup_1 alongside new dup_3 -> on_message must fire ONLY for dup_3
        batch2 = {
            "messages": [
                {"msg_id": "dup_1", "chat_name": "研发群", "sender_name": "甲", "timestamp": now_ts, "content": "周五交文档"},
                {"msg_id": "dup_3", "chat_name": "研发群", "sender_name": "丙", "timestamp": now_ts + 2, "content": "周日上线"},
            ]
        }
        s2, b2 = _http_request(
            f"{self.base_url}/wecom/webhook",
            method="POST",
            data=json.dumps(batch2, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-WeCom-Secret": TEST_SECRET},
        )
        self.assertEqual(s2, 200)
        res2 = json.loads(b2)
        self.assertEqual(res2["inserted"], 1)
        self.assertEqual(res2["duplicates"], 1)
        self.assertEqual(received, ["dup_1", "dup_2", "dup_3"])

    def test_callback_system_event_skipped_and_oversized_body_413(self) -> None:
        now_ts = int(time.time())
        event_xml = (
            "<xml>"
            f"<ToUserName><![CDATA[{TEST_CORP_ID}]]></ToUserName>"
            "<FromUserName><![CDATA[user_01]]></FromUserName>"
            f"<CreateTime>{now_ts}</CreateTime>"
            "<MsgType><![CDATA[event]]></MsgType>"
            "<Event><![CDATA[enter_agent]]></Event>"
            "<AgentID>1000012</AgentID>"
            "</xml>"
        )
        enc_b64 = encrypt_message(TEST_AES_KEY, event_xml, corp_id=TEST_CORP_ID)
        outer_xml = f"<xml><ToUserName><![CDATA[{TEST_CORP_ID}]]></ToUserName><Encrypt><![CDATA[{enc_b64}]]></Encrypt></xml>"
        ts, nonce = str(now_ts), "evt_nonce"
        sig = compute_signature(TEST_TOKEN, ts, nonce, enc_b64)
        qs = urllib.parse.urlencode({"msg_signature": sig, "timestamp": ts, "nonce": nonce})

        status, body = _http_request(
            f"{self.base_url}/wecom/callback?{qs}",
            method="POST",
            data=outer_xml.encode("utf-8"),
            headers={"Content-Type": "application/xml"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(body, "success")
        # System event must NOT pollute inbox
        self.assertEqual(self.server.store.count(), 0)

        # Oversized webhook payload (> 2MB) -> 413 Request Entity Too Large
        oversized = b"{" + (b" " * (2 * 1024 * 1024 + 32)) + b"}"
        s_413, b_413 = _http_request(
            f"{self.base_url}/wecom/webhook",
            method="POST",
            data=oversized,
            headers={"Content-Type": "application/json", "X-WeCom-Secret": TEST_SECRET},
        )
        self.assertEqual(s_413, 413, b_413)


class WeComParserHelperTests(unittest.TestCase):
    def test_parse_xml_file_and_link_types(self) -> None:
        file_xml = (
            "<xml><FromUserName>dev_01</FromUserName><CreateTime>1733486000</CreateTime>"
            "<MsgType>file</MsgType><FileName>接口规范v2.pdf</FileName><AgentID>1001</AgentID></xml>"
        )
        rec = parse_wecom_xml_message(file_xml)
        self.assertEqual(rec["chat_type"], "app")
        self.assertIn("接口规范v2.pdf", rec["text"])

    def test_parse_webhook_markdown(self) -> None:
        recs = parse_wecom_webhook_json(
            {
                "chat_name": "项目评审群",
                "from": {"userid": "u_01", "name": "张工"},
                "msgtype": "markdown",
                "markdown": {"content": "周三 16:00 前确认上线检查单"},
            }
        )
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["sender_name"], "张工")
        self.assertEqual(recs[0]["msg_type"], "markdown")
        self.assertIn("上线检查单", recs[0]["text"])


if __name__ == "__main__":
    unittest.main()
