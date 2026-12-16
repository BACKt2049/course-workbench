"""Synthetic fixtures only. All filesystem and handoff effects stay in a temporary root."""

import base64
import hashlib
import json
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
import zipfile

from bridge import agent_bridge, ingestion, providers
from bridge.parser import _extract_wechat_zip, parse_wechat_chat_text
from bridge.storage import InboxStore
from bridge.task_api import TaskAPI
from bridge.task_service import Conflict
from bridge.task_workspace import TaskContextBuilder
from bridge.wechat_db_client import WeChatDBClient


CHAT = "·张老师\n2026年12月10日 10:02\n请完成作业\n\n小王\n2026-12-10 10:03:01\n收到"
PNG = b"\x89PNG\r\n\x1a\nfixture"


class WeChatArchiveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = self.root / "drop"
        self.folder.mkdir()
        self.path = self.folder / "作业.zip"
        self.dest = self.root / "extract"

    def archive(self, path=None, chat=CHAT):
        with zipfile.ZipFile(path or self.path, "w") as z:
            z.writestr("聊天记录.txt", chat)
            z.writestr("文档/模板.docx", b"doc")
            z.writestr("图片/通知截图.png", PNG)

    def test_double_headers_do_not_consume_dates_in_body(self):
        body = "第一行\n\n截止时间如下：\n2026-12-11 12:00\n不要迟交。\n安排在 2026-12-11 12:00 前"
        for name in ("·张老师", "张老师"):
            for stamp in ("2026年12月10日 10:02", "2026-12-10 10:02:00"):
                for header in (name + "\n" + stamp, stamp + "\n" + name):
                    with self.subTest(header=header):
                        msgs = parse_wechat_chat_text(header + "\n" + body + "\n李四 2026-12-10 10:04\n收到")
                        self.assertEqual([(m.sender, m.content) for m in msgs], [("张老师", body), ("李四", "收到")])
                        self.assertTrue(msgs[0].timestamp)
        self.assertEqual([m.sender for m in parse_wechat_chat_text(CHAT)], ["张老师", "小王"])

    def test_timestamp_between_body_lines_and_mixed_order(self):
        content = "第一行\n第二行\n2026-12-12 15:00\n第三行"
        raw = "·张老师\n2026年12月10日 10:02\n" + content + "\n\n2026-12-10 11:00\n·王老师\n收到"
        self.assertEqual([(m.sender, m.content) for m in parse_wechat_chat_text(raw)],
                         [("张老师", content), ("王老师", "收到")])

    def test_preflight_writes_nothing_on_late_bad_entry(self):
        link = zipfile.ZipInfo("link")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        for names in (("../evil.txt",), ("/evil",), ("C:/evil",), (r"\\server\share",),
                      ("foo:stream",), ("a/CON.txt",), ("lpT9.txt",), ("A.txt", "a.txt"),
                      ("é.txt", "e\u0301.txt"), ("x/y", "x"), (link,)):
            with self.subTest(names=names):
                with zipfile.ZipFile(self.path, "w") as z:
                    z.writestr("ok.txt", "first")
                    for name in names:
                        z.writestr(name, "bad")
                with self.assertRaises(ValueError):
                    _extract_wechat_zip(self.path, self.dest)
                self.assertFalse((self.dest / "ok.txt").exists())

    def test_bomb_and_entry_budget(self):
        with zipfile.ZipFile(self.path, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("bomb", b"0" * (11 << 20))
        with self.assertRaises(ValueError):
            _extract_wechat_zip(self.path, self.dest)
        with zipfile.ZipFile(self.path, "w") as z:
            for i in range(2001):
                z.writestr(str(i), "")
        with self.assertRaises(ValueError):
            _extract_wechat_zip(self.path, self.dest)

    def test_only_one_chat_file_and_streamed_attachments(self):
        for main in ("聊天记录.txt", "导出.txt"):
            with zipfile.ZipFile(self.path, "w") as z:
                for ext in ("txt", "md", "csv", "json"):
                    z.writestr("作业." + ext, "secret")
                z.writestr(main, CHAT)
            with patch.object(zipfile.ZipFile, "read", side_effect=AssertionError("unbounded read")):
                texts, files, _ = _extract_wechat_zip(self.path, self.dest / main)
            self.assertEqual(texts, [CHAT])
            self.assertEqual(len(files), 4)
            self.assertTrue(all(Path(f.path).read_bytes() == b"secret" for f in files))

    def test_size_limits_and_actual_stream_length(self):
        with zipfile.ZipFile(self.path, "w") as z:
            z.writestr("a", "12")
            z.writestr("b", "12")
        for setting, limit in (("MAX_ENTRY_BYTES", 1), ("MAX_TOTAL_BYTES", 3)):
            with patch("bridge.parser." + setting, limit), self.assertRaises(ValueError):
                _extract_wechat_zip(self.path, self.dest)
            self.assertFalse(self.dest.exists())
        with patch.object(zipfile.ZipExtFile, "read", return_value=b"123"), self.assertRaises(ValueError):
            _extract_wechat_zip(self.path, self.dest)

    def test_directory_and_single_material_without_chats(self):
        from bridge.wechat_import import import_wechat_archive

        store = InboxStore(self.root / "inbox.db")
        (self.folder / "记录.txt").write_text(CHAT, encoding="utf-8")
        (self.folder / "作业.txt").write_text("题目：\n文件内容\n答案：\n省略", encoding="utf-8")
        (self.folder / "图片.png").write_bytes(PNG)
        first = import_wechat_archive(store, self.folder)
        self.assertEqual(len(store.service.related(first["task_id"], "evidence")), 2)
        self.assertEqual(len(store.service.related(first["task_id"], "attachments")), 2)
        movie = self.root / "说明.mp4"
        movie.write_bytes(b"video")
        result = import_wechat_archive(store, movie)
        self.assertEqual((Path(result["workspace"]) / "attachments/说明.mp4").read_bytes(), b"video")
        self.assertFalse(store.service.related(result["task_id"], "evidence"))

    def test_folder_pair_and_renamed_zip_are_one_receipt(self):
        from bridge.wechat_import import scan_wechatbridge_folder

        store = InboxStore(self.root / "inbox.db")
        self.archive()
        for name in ("作业.md", "a.tmp", "b.part", "c.crdownload", "~$other.zip"):
            (self.folder / name).write_text("sidecar")
        before = {p: p.read_bytes() for p in self.folder.iterdir()}
        self.assertEqual(len(scan_wechatbridge_folder(store, self.folder)), 1)
        self.assertEqual(before, {p: p.read_bytes() for p in self.folder.iterdir()})
        sha = hashlib.sha256(self.path.read_bytes()).hexdigest()
        self.path.rename(self.folder / "新名称.zip")
        self.assertFalse(scan_wechatbridge_folder(store, self.folder))
        self.assertEqual(len(store.list_tasks()), 1)
        self.assertEqual(list(json.loads((self.root / "import_receipts.json").read_text(encoding="utf-8"))), [sha])

    def test_scan_does_not_repeat_handoff_or_lose_receipts_on_corruption(self):
        store = InboxStore(self.root / "inbox.db")
        self.archive()
        api = TaskAPI(store, local=True)
        body = dict(folder_path=str(self.folder), expected_revision=0, target_agent="antigravity")
        route = "/api/v1/imports/wechat"
        first, = api.request("POST", route, body, "first")["imports"]
        receipt = self.root / "import_receipts.json"
        receipt.unlink()
        self.assertFalse(api.request("POST", route, body, "second")["imports"])
        self.assertEqual(len(store.service.related(first["task_id"], "runs")), 1)
        receipt.write_bytes(b"{bad")
        with self.assertRaises(ValueError):
            api.request("POST", route, body, "third")
        self.assertEqual(receipt.read_bytes(), b"{bad")

    def test_append_respects_local_only_and_does_not_create_orphan_snapshot(self):
        from bridge.wechat_import import import_wechat_archive

        store = InboxStore(self.root / "inbox.db")
        self.archive()
        with store.service.transaction() as db:
            providers.configure(db, "wechat", dict(account_key="test", mode="all"), 0)
            sid = ingestion.register(db, "wechat", "test", "group", "群")
            ingestion.configure(db, sid, {"model": "local"}, 1)
            task, _ = store.service.create(db=db, title="本地", source=("wechat", "test", "group", "message", "1"))
        with self.assertRaises(PermissionError):
            import_wechat_archive(store, self.path, task_ref=task.id, target_agent="codex_cli")
        self.assertFalse((self.root / "workspaces").exists())
        self.assertEqual(store.service.get(task.id).revision, task.revision)

    def test_create_append_and_two_private_snapshots(self):
        from bridge.wechat_import import import_wechat_archive

        store = InboxStore(self.root / "inbox.db")
        self.archive()
        with patch.object(agent_bridge, "_spawn") as spawn:
            one = import_wechat_archive(store, self.path, role="student", target_agent="codex_cli")
            spawn.assert_not_called()
        tid = one["task_id"]
        workspace = Path(one["workspace"])
        self.assertEqual(workspace.parent.name, "本科生")
        self.assertNotRegex(workspace.name, r"[a-f0-9]{12}")
        self.assertEqual([r["sender"] for r in store.service.related(tid, "evidence")], ["张老师", "小王"])
        snapshot = Path(one["handoff"]["path"])
        self.assertEqual((snapshot / "attachments/通知截图.png").read_bytes(), PNG)
        self.assertEqual((snapshot / "attachments/模板.docx").read_bytes(), b"doc")
        api = TaskAPI(store, local=True)
        with patch.object(agent_bridge, "_command", return_value=["codex"]), patch.object(agent_bridge, "_spawn") as spawn:
            api.request("POST", f"/api/v1/tasks/{tid}/handoffs/{one['handoff']['run_id']}/open",
                        {"expected_revision": one["revision"]}, "launch")
            args = spawn.call_args.args[0]
            self.assertEqual(args[args.index("-i") + 1], "attachments/通知截图.png")
        (workspace / "requirements.md").write_bytes(b"manual")
        extra = self.folder / "补充.zip"
        with zipfile.ZipFile(extra, "w") as z:
            z.writestr("聊天记录.txt", "老师\n2026-12-12 11:00\n补充要求")
            z.writestr("模板.docx", b"doc2")
        two = import_wechat_archive(store, extra, task_ref=tid, target_agent="antigravity")
        self.assertEqual(Path(two["workspace"]), workspace)
        self.assertEqual((workspace / "requirements.md").read_bytes(), b"manual")
        self.assertEqual((workspace / "attachments/模板 (2).docx").read_bytes(), b"doc2")
        self.assertEqual(len(store.service.related(tid, "evidence")), 3)
        self.assertNotEqual(Path(two["handoff"]["path"]), snapshot)
        self.assertFalse((snapshot / "attachments/模板 (2).docx").exists())
        self.assertEqual(two["handoff"]["target"], "antigravity")
        second = Path(two["handoff"]["path"])
        self.assertFalse((second / "attachments/通知截图.png").exists())
        self.assertEqual((second / "attachments/模板 (2).docx").read_bytes(), b"doc2")
        self.assertEqual(len(json.loads((second / "context/evidence.json").read_text(encoding="utf-8"))), 1)
        self.assertEqual(import_wechat_archive(store, extra)["revision"], two["revision"])
        self.assertEqual(len(store.list_tasks()), 1)

    def test_upload_receipts_and_strict_boundaries(self):
        self.archive()
        store = InboxStore(self.root / "inbox.db")
        route = "/api/v1/imports/wechat"
        api = TaskAPI(store, True)
        for name, raw in (("作业.zip", self.path.read_bytes()), ("记录.txt", CHAT.encode()),
                          ("讲义.md", (CHAT + "。").encode())):
            body = dict(expected_revision=0, name=name, content=base64.b64encode(raw).decode(), role="mentor")
            with self.assertRaises(PermissionError):
                TaskAPI(store).request("POST", route, body, name)
            first = api.request("POST", route, body, name)
            task = store.service.get(first["task_id"])
            self.assertEqual(task.title, Path(name).stem)
            self.assertTrue(Path(first["workspace"]).is_dir())
            self.assertTrue(api.request("POST", route, body, "repeat-" + name)["duplicate"])
            self.assertIn("mentor", api.request("GET", "/api/v1/tasks/" + task.task_uuid)["task"]["roles"])
        self.assertEqual(len(json.loads((self.root / "import_receipts.json").read_text(encoding="utf8"))), 3)
        for name in ("x.exe", "../x.txt", "..\\x.md", "/x.txt", "x:stream.txt", "x\0.txt"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                api.request("POST", route, dict(body, name=name), "bad")
        for content in ("", "%%%", "a" * (4 * (((16 << 20) + 2) // 3) + 1)):
            with self.assertRaises(ValueError):
                api.request("POST", route, dict(body, content=content), "bad")
        with patch("bridge.parser.MAX_ENTRY_BYTES", 2), self.assertRaises(ValueError):
            api.request("POST", route, dict(body, content="YWJj"), "bad")
        self.assertEqual(len(store.list_tasks()), 3)

    def test_local_api_revision_and_replay(self):
        store = InboxStore(self.root / "inbox.db")
        self.archive()
        route = "/api/v1/imports/wechat"
        body = {"path": str(self.path), "expected_revision": 0}
        with self.assertRaises((PermissionError, KeyError)):
            TaskAPI(store).request("POST", route, body, "remote")
        api = TaskAPI(store, local=True)
        first = api.request("POST", route, body, "create")
        self.assertEqual(first, api.request("POST", route, body, "create"))
        with self.assertRaises(Conflict):
            api.request("POST", route, dict(body, task_ref=first["task_id"]), "append")
        self.assertEqual(len(store.list_tasks()), 1)

    def test_mobile_upload_returns_forbidden(self):
        from bridge.mobile_todo_server import create_mobile_server

        store = InboxStore(self.root / "inbox.db")
        token = "synthetic-mobile"
        server = create_mobile_server(store=store, host="127.0.0.1", port=0, token=token, local=False)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/api/v1/imports/wechat"
        body = dict(expected_revision=0, name="test.txt", content=base64.b64encode(CHAT.encode()).decode())
        request = urllib.request.Request(url, json.dumps(body).encode(), {
            "Authorization": "Bearer " + token, "Content-Type": "application/json", "Idempotency-Key": "phone"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with self.assertRaises(urllib.error.HTTPError) as error:
            opener.open(request, timeout=5)
        self.assertEqual(error.exception.code, 403)
        error.exception.close()
        self.assertFalse(store.list_tasks())

    def test_loopback_route_requires_local_authorization(self):
        from bridge.mobile_todo_server import create_mobile_server

        store = InboxStore(self.root / "inbox.db")
        self.archive()
        server = create_mobile_server(store=store, host="127.0.0.1", port=0,
                                      token="synthetic-test-import", local=True)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/api/v1/imports/wechat"
        body = json.dumps(dict(expected_revision=0, path=str(self.path))).encode()
        request = urllib.request.Request(url, body, {"Content-Type": "application/json", "Idempotency-Key": "local"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with self.assertRaises(urllib.error.HTTPError) as error:
            opener.open(request, timeout=5)
        self.assertEqual(error.exception.code, 401)
        error.exception.close()
        self.assertFalse(store.list_tasks())
        request.add_header("Authorization", "Bearer synthetic-test-import")
        with opener.open(request, timeout=5) as response:
            self.assertEqual(json.load(response)["task_id"], store.list_tasks()[0].task_uuid)


class MediaTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = InboxStore(self.root / "inbox.db")
        self.s = self.store.service
        with self.s.transaction() as db:
            providers.configure(db, "wechat", dict(account_key="test", mode="all"), 0)
            self.sid = ingestion.register(db, "wechat", "test", "group", "群")

    def test_capabilities_rechecked_on_downgrade(self):
        client = WeChatDBClient()
        for version, rich in ((4, True), (5, True), (6, True), (5, False), (4, False)):
            status = dict(workbenchVersion=version, workbenchCapabilities={"richMedia": rich})
            with patch.object(client, "_request_json", side_effect=[status, []]) as request:
                client.get_status()
                client.get_messages("group")
                params = request.call_args.kwargs["params"]
                self.assertEqual(params["workbench"], 1)
                self.assertEqual(params.get("payload_version"), 2 if version >= 5 and rich else None)

    def test_media_are_evidence_without_entering_extraction(self):
        msgs = [
            dict(type=3, content="[图片]", media=dict(kind="image", mediaPath="../../private")),
            dict(type=43, media=dict(kind="video", mediaPath="msg/video/2026-12/" + "a"*32)),
            dict(type=47, content="[表情]"), dict(content="[动画表情]"), dict(type=10000, content="通知"),
            dict(type=10002, content="撤回"),
        ]
        with self.s.transaction() as db:
            ingestion.stage(db, self.sid, [dict(m, seq=i+1) for i, m in enumerate(msgs)])
            rows = db.execute("SELECT body,payload FROM source_events JOIN message_info USING(event_id) ORDER BY body").fetchall()
        self.assertEqual([r[0] for r in rows], ["[图片]", "[视频]"])
        self.assertFalse(ingestion.queued(self.store))
        self.assertNotIn("private", rows[0][1])
        self.assertEqual(json.loads(rows[0][1])["media"]["status"], "invalid_meta")
        self.assertEqual(json.loads(rows[1][1])["media"]["status"], "not_local")

    def test_rich_evidence_scoped_to_selection(self):
        links = [dict(title="文章", url=u) for u in ("https://one.test", "http://two.test", "file:///secret")]
        messages = [
            dict(type=49, appType=5, links=links),
            dict(type=34, voice=dict(duration=4, transcript="语音转写", transcriptSource="wechat")),
            dict(type=49, appType=19, isSelf=True, forwardTree=[dict(sender="老师", kind="text", content="子项", isSelf=True)]),
            dict(type=49, appType=57, replyId="7", content="收到\n▎回复 secret", links=links),
        ]
        with self.s.transaction() as db:
            ingestion.stage(db, self.sid, [dict(m, seq=i+1) for i, m in enumerate(messages)])
            task, _ = self.s.create(db=db, title="合成任务")
            db.execute("INSERT INTO evidence SELECT ?,event_id,body FROM source_events WHERE body!=''", (task.task_uuid,))
        rows = self.s.related(task.id, "evidence")
        self.assertEqual(len(rows), 4)
        payloads = {json.loads(r["payload"])["seq"]: json.loads(r["payload"]) for r in rows}
        self.assertTrue(all(p["schema_version"] == 2 for p in payloads.values()))
        self.assertEqual(len(payloads["1"]["links"]), 2)
        self.assertFalse(payloads["4"]["links"])
        self.assertNotIn("isSelf", payloads["3"]["forwardTree"][0])
        self.assertNotIn("secret", json.dumps(rows))
        builder = TaskContextBuilder(self.s)
        workspace, _ = builder.export(task.id, task.revision)
        text = (workspace / "context/links.json").read_text(encoding="utf-8")
        for value in ("one.test", "two.test", "语音转写", "wechat", "子项"):
            self.assertIn(value, text)
        root, _ = builder.export(task.id, task.revision, run_id="test", selected_evidence=[])
        self.assertFalse((root / "context/links.json").exists())

    def test_availability_has_reasons_and_verified_identity(self):
        folder = self.root / "msg/file/2026-01"
        folder.mkdir(parents=True)
        for name in ("a.txt", "b.txt", "b (1).txt"):
            (folder / name).write_bytes(b"doc")
        files = [dict(name=n+".txt", size=3, md5=hashlib.md5(b"doc").hexdigest()) for n in "abcde"]
        files[3]["size"] = 1 << 30
        files[4]["md5"] = ""
        with self.s.transaction() as db:
            ingestion.stage(db, self.sid, [dict(seq=1, time="2026-01-10", attachments=files)],
                            storage=self.root / "db_storage")
            saved = json.loads(db.execute("SELECT payload FROM message_info").fetchone()[0])["files"]
        self.assertEqual([f["status"] for f in saved], ["ready", "ambiguous", "not_local", "too_large", "invalid_meta"])
        self.assertTrue(all(f["reason"] for f in saved[1:]))

    def test_only_verified_plain_media_in_current_conversation_and_month_can_be_materials(self):
        from bridge.message_info import link_files

        group = hashlib.md5(b"group").hexdigest()
        def media_key(owner, month, data):
            return f"msg/attach/{owner}/{month}/Img/{hashlib.md5(data).hexdigest()}"

        keys = [media_key(group, "2026-12", PNG), media_key("b"*32, "2026-12", PNG),
                media_key(group, "2026-11", PNG), media_key(group, "2026-12", b"ciphertext")]
        for key in keys:
            path = self.root / (key + ".dat")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"ciphertext" if key == keys[-1] else PNG)
        with self.s.transaction() as db:
            ingestion.stage(db, self.sid, [dict(seq=i+1, type=3, time="2026-12-12 10:05",
                            media=dict(kind="image", mediaPath=key)) for i, key in enumerate(keys)],
                            storage=self.root / "db_storage")
            task, _ = self.s.create(db=db, title="模板")
            db.execute("INSERT INTO evidence SELECT ?,event_id,body FROM source_events", (task.task_uuid,))
            self.assertEqual(link_files(db, task.task_uuid), 1)
            media = [json.loads(r[0])["media"] for r in db.execute("SELECT payload FROM message_info ORDER BY rowid")]
        self.assertEqual(media[0]["status"], "ready")
        self.assertTrue(all("digest" not in item for item in media[1:]))
        workspace, _ = TaskContextBuilder(self.s).export(task.id, task.revision)
        image, = (workspace / "attachments").iterdir()
        self.assertEqual(image.suffix, ".png")
        self.assertEqual(image.read_bytes(), PNG)
        self.assertNotRegex(image.name, r"[a-f0-9]{12}")

    def test_legacy_voice_and_rich_reply_boundaries(self):
        with self.s.transaction() as db:
            ingestion.stage(db, self.sid, [
                dict(type=34, seq=1, content="语音正文"),
                dict(seq=2, appType=57, content="回复\n▎回复 secret", forwardTree=[dict(content="secret")]),
            ])
            rows = db.execute("SELECT body,payload FROM source_events JOIN message_info USING(event_id) ORDER BY source_events.rowid").fetchall()
        self.assertEqual(json.loads(rows[0][1])["voice"]["transcript"], "语音正文")
        self.assertNotIn("secret", "".join(rows[1]))

    def test_late_video_reply_links_without_an_extraction_run(self):
        with self.s.transaction() as db:
            task, _ = self.s.create(db=db, title="任务")
            ingestion.stage(db, self.sid, [dict(seq=1, serverId="11", senderId="teacher", content="任务")])
            db.execute("INSERT INTO evidence SELECT ?,event_id,body FROM source_events", (task.task_uuid,))
            data = b"\0\0\0\x18ftypisom"
            key = "msg/video/2026-12/" + hashlib.md5(data).hexdigest()
            path = self.root / (key + ".mp4")
            path.parent.mkdir(parents=True)
            path.write_bytes(data)
            ingestion.stage(db, self.sid, [dict(seq=2, serverId="12", replyId="11", senderId="teacher",
                            time="2026-12-13", type=43, content="[视频]", media=dict(kind="video", mediaPath=key))],
                            storage=self.root / "db_storage")
        material, = self.s.related(task.id, "attachments")
        self.assertEqual(material["digest"], hashlib.sha256(data).hexdigest())
