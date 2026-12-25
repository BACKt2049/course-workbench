"""Only synthetic snapshots. Check both the returned data and the source footprint."""
from contextlib import closing, redirect_stdout
from datetime import date, datetime, timedelta
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4
import zstandard

from bridge import auto_todo_worker as worker, patrol, wechat_db_client as cli, wechat_sqlite_reader as native
from bridge.hourly_todo_runner import pull_new_messages_for_review
from bridge.storage import InboxStore
from bridge.task_api import TaskAPI

GROUP = "lesson@chatroom"
USER = "wxid_canary_owner"
OTHER = "private"
NUMBER = 9111222333444555666
ROUTE = "/api/v1/providers/wechat/conversations"
SETUP = "/api/v1/setup/"
STAMP = int((datetime.now() - timedelta(days=2)).timestamp())


def table(talker):
    return "Msg_" + hashlib.md5(talker.encode(), usedforsecurity=False).hexdigest()


def sessions(root, *, legacy=False):
    folder = root if legacy else root / "session"
    folder.mkdir(exist_ok=True)
    with closing(sqlite3.connect(folder / "session.db")) as db, db:
        if legacy:
            db.execute("CREATE TABLE Session(strUsrName,nTime,strContent)")
            db.execute("INSERT INTO Session VALUES(?,1,'secret-preview')", (GROUP,))
        else:
            db.execute("CREATE TABLE SessionTable(username,sort_timestamp,last_timestamp,is_hidden,summary)")
            db.executemany("INSERT INTO SessionTable VALUES(?,?,1,0,'secret-preview')", [(GROUP, 3), (OTHER, 2)])
    folder = root if legacy else root / "contact"
    folder.mkdir(exist_ok=True)
    with closing(sqlite3.connect(folder / "contact.db")) as db, db:
        db.execute("CREATE TABLE Contact(UserName,NickName,Remark,Alias)" if legacy else
                   "CREATE TABLE contact(username,nick_name,remark,alias,is_self DEFAULT 0)")
        db.executemany("INSERT INTO contact VALUES(?,?,?,?)" if legacy else
                       "INSERT INTO contact(username,nick_name,remark,alias) VALUES(?,?,?,?)",
                       [(GROUP, "合成班级", "", "course"), ("wxid_teacher", "老师", "张老师", "teacher")])


def messages(root, rows, name="message_0.db"):
    folder = root / "message"
    folder.mkdir(exist_ok=True)
    with closing(sqlite3.connect(folder / name)) as db, db:
        db.execute("CREATE TABLE Name2Id(user_name)")
        db.executemany("INSERT INTO Name2Id VALUES(?)", [("wxid_teacher",), (USER,), (GROUP,)])
        db.execute(f"CREATE TABLE {table(OTHER)}(message_content)")
        db.execute(f"INSERT INTO {table(OTHER)} VALUES('must-never-be-read')")
        db.execute(f"""CREATE TABLE {table(GROUP)}(sort_seq,create_time,local_type,message_content,
                   compress_content,status,source,packed_info_data,server_id INTEGER,real_sender_id)""")
        for seq, kind, body, *extra in rows:
            db.execute(f"INSERT INTO {table(GROUP)} VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (seq, STAMP+seq, kind, body, extra[1] if len(extra)>1 else None, 2 if seq==20 else 0,
                        "", extra[0] if extra else None, NUMBER + seq, 2 if seq==21 else 1))


def hashes(folder):
    return {p.relative_to(folder): hashlib.sha256(p.read_bytes()).digest()
            for p in folder.rglob("*") if p.is_file()}


def app(kind, title, extra=""):
    return f"<msg><appmsg><title><![CDATA[{title}]]></title><type>{kind}</type>{extra}</appmsg></msg>"


def pb(field, value):
    return bytes([field*8+2, len(value)]) + value


class NativeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = self.root / "canary-source #1"
        self.data.mkdir()
        self.cfg = self.root / "auto_worker.json"
        self.enterContext(patch.object(worker, "WORKER_CONFIG_PATH", self.cfg))
        self.store = InboxStore(self.root / "inbox.db")
        self.api = TaskAPI(self.store, local=True)
        self.body = dict(reader_mode="native", wechat_data_dir=str(self.data), wechat_self_wxid=USER)

    def post(self, body, route="wechat-source"):
        return self.api.request("POST", SETUP + route, body)

    def reader(self):
        return native.NativeWeChatReader(self.data, self_wxid=USER)

    def test_v3_v4_readonly_directory_and_pagination(self):
        for legacy in (True, False):
            root = self.data / str(legacy)
            root.mkdir()
            sessions(root, legacy=legacy)
            messages(root, [(1, 1, "wxid_teacher:\n请提交实验报告")])
            before = hashes(root)
            for name in before:
                self.addCleanup((root/name).chmod, 0o600)
                (root/name).chmod(0o400)
            reader = native.NativeWeChatReader(root, self_wxid=USER)
            self.assertTrue(reader.is_alive())
            self.assertEqual(reader.refresh()["dbCount"], 3)
            rows = reader.list_sessions(limit=1)
            self.assertEqual(rows[0]["nickname"], "合成班级")
            self.assertNotIn("lastMessage", rows[0])
            self.assertNotIn("secret-preview", str(rows))
            self.assertEqual(reader.list_sessions(keyword="course"), rows)
            self.assertEqual(len(reader.list_sessions(offset=1)), int(not legacy))
            self.assertEqual(reader.get_messages(GROUP)[0]["sender"], "张老师")
            self.assertEqual(hashes(root), before)

    def test_wal_latest_committed_without_touching_sidecars(self):
        sessions(self.data)
        path = self.root / "writer.db"
        snapshot = self.data / "session/session.db"
        path.write_bytes(snapshot.read_bytes())
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("INSERT INTO SessionTable VALUES('new',9,1,0,'private')")
            db.commit()
            db.execute("INSERT INTO SessionTable VALUES('uncommitted',10,1,0,'private')")
            snapshot.write_bytes(path.read_bytes())
            snapshot.with_suffix(".db-wal").write_bytes(path.with_suffix(".db-wal").read_bytes())
        for with_shm in (False, True):
            if with_shm:
                snapshot.with_suffix(".db-shm").write_bytes(b"do not touch")
            before = hashes(self.data)
            self.assertEqual(self.reader().list_sessions()[0]["username"], "new")
            self.assertEqual(hashes(self.data), before)

    def test_encrypted_and_corrupt_config(self):
        (self.data / "message.db").write_bytes(b"ciphertext" * 100)
        before = hashes(self.data)
        self.assertFalse(self.reader().is_alive())
        with self.assertRaisesRegex(native.SnapshotError, "db_not_decrypted"):
            self.reader().refresh()
        self.assertEqual(cli.diagnose_wechat_connection(data_dir=self.data)["code"], "db_not_decrypted")
        self.assertEqual(self.post(self.body, "test-wechat")["wechat_diagnosis"]["code"], "db_not_decrypted")
        with self.assertRaises(cli.WeChatConnectionError):
            self.post(self.body)
        self.assertFalse(self.cfg.exists())
        self.assertEqual(hashes(self.data), before)
        self.cfg.write_bytes(b"{bad")
        with self.assertRaises(ValueError):
            self.post(self.body)
        self.assertEqual(self.cfg.read_bytes(), b"{bad")

    def test_paths_and_mobile(self):
        sessions(self.data)
        for route in ("test-wechat", "wechat-source"):
            with self.assertRaises(PermissionError):
                TaskAPI(self.store).request("POST", SETUP + route, self.body)
        for path in ("", r"\\server\share", "//server/share", str(native.DATA_DIR), str(self.root/"absent")):
            with self.assertRaises(ValueError):
                native.NativeWeChatReader(path)
            with self.assertRaises(ValueError):
                self.post(dict(self.body, wechat_data_dir=path))
        with self.assertRaises(ValueError):
            self.post(dict(self.body, wechat_media_dir=str(native.DATA_DIR)))
        for url in ("http://127.0.0.1@remote", "http://localhost:0", "http://remote", "http://[::1]:99999"):
            with self.assertRaises(ValueError):
                self.post(dict(reader_mode="http", wechat_db_url=url))
        self.assertFalse(self.cfg.exists())

    def test_linked_parent_denied(self):
        sessions(self.data)
        alias = self.root / "linked"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(self.data), str(alias))
        else:
            alias.symlink_to(self.data, target_is_directory=True)
        for path in (alias, alias / "session"):
            with self.assertRaises(ValueError):
                native.NativeWeChatReader(path)
            with self.assertRaises(ValueError):
                self.post(dict(self.body, wechat_data_dir=str(path)))
        self.assertFalse(self.cfg.exists())

    def test_account_conflict_media_never_identity(self):
        sessions(self.data)
        report = cli.diagnose_wechat_connection(data_dir=self.data, media_dir=self.data)
        self.assertEqual(report["code"], "account_unknown")
        with patch.object(native, "_rows") as rows:
            result = pull_new_messages_for_review(store=self.store, worker_cfg=dict(wechat_data_dir=str(self.data)),
                                                  watermarks_path=self.root/"wm", pending_path=self.root/"pending")
            self.assertFalse(result["ok"])
            self.assertNotIn("canary", str(result))
            rows.assert_not_called()
        with closing(sqlite3.connect(self.data/"contact/contact.db")) as db, db:
            db.execute("INSERT INTO contact(username,is_self) VALUES(?,1)", (USER,))
        self.assertEqual(native.NativeWeChatReader(self.data).get_status()["selfWxid"], USER)
        self.assertEqual(cli.diagnose_wechat_connection(data_dir=self.data, self_wxid="another")["code"], "account_unknown")
        with closing(sqlite3.connect(self.data/"contact/contact.db")) as db, db:
            db.execute("INSERT INTO contact(username,is_self) VALUES('another',1)")
        self.assertEqual(self.reader().get_status()["selfWxid"], "")

    def test_rich_media_and_zstd(self):
        sessions(self.data)
        compress = zstandard.ZstdCompressor().compress
        digest = "a" * 32
        note = "请提交作业"
        tree = ('<recorditem><![CDATA[<datalist><dataitem datatype="17"><sourcename>甲</sourcename>'
                '<recordxml><datalist><dataitem datatype="8"><sourcename>乙</sourcename>'
                '<datatitle>通知.txt</datatitle></dataitem></datalist></recordxml></dataitem></datalist>]]></recorditem>')
        messages(self.data, [
            (1, 1, compress(("wxid_teacher:\n"+note).encode())),
            (2, 49, app(5, "测试", "<url>https://example.org/a?a=1&amp;b=2</url>")),
            (3, 49, app(6, "通知.txt", f"<appattach><totallen>7</totallen><md5>{digest}</md5></appattach>")),
            (4, 49, app(19, "记录", tree)),
            (5, 49, app(57, "收到", f"<refermsg><svrid>{NUMBER}</svrid><content>不可混入</content></refermsg>")),
            (6, 34, '<voicemsg voicelength="2600"/>', pb(5, pb(2, note.encode()))),
            (7, 3, "", pb(2, pb(1, digest.encode()))),
            (8, 43, "", pb(2, digest.encode()) + pb(3, b"b"*32)),
            (9, 47, "emoji"), (10, 48, '<msg><location poiname="教室"/></msg>'),
            (11, 10000, "<sysmsg><content>系统</content></sysmsg>"),
            (12, 10002, "<sysmsg><replacemsg><![CDATA[已撤回]]></replacemsg></sysmsg>"),
            (13, 49, "", None, compress(app(5, "压缩", "<url>https://example.org</url>").encode())),
            (20, 1, "发送"), (21, 1, "来自自己")])
        results = {m["seq"]: m for m in self.reader().get_messages(GROUP)}
        self.assertEqual(results[1]["content"], note)
        self.assertEqual(results[1]["sender"], "张老师")
        self.assertEqual(results[1]["serverId"], str(NUMBER+1))
        self.assertEqual(results[2]["links"][0]["url"], "https://example.org/a?a=1&b=2")
        self.assertEqual(results[3]["file"], dict(name="通知.txt", size=7, md5=digest))
        self.assertEqual(results[4]["forwardTree"][0]["children"][0]["fileName"], "通知.txt")
        self.assertEqual(results[5]["replyId"], str(NUMBER))
        self.assertEqual(results[5]["content"], "收到")
        self.assertNotIn("不可混入", str(results[5]))
        self.assertEqual(results[6]["voice"], dict(duration=3, transcript=note, transcriptSource="wechat"))
        self.assertTrue(results[7]["media"]["mediaPath"].endswith("Img/"+digest))
        self.assertTrue(results[8]["media"]["mediaPath"].endswith("/"+"b"*32))
        self.assertEqual([results[i]["content"] for i in range(9,14)], ["[表情]", "教室", "系统", "已撤回", "压缩"])
        self.assertTrue(results[20]["isSelf"] and results[21]["isSelf"])
        for known in (True, False):
            bomb = zstandard.ZstdCompressor(write_content_size=known).compress(b"b" * (native.MAX_BYTES+1))
            self.assertEqual(len(native._binary(bomb)), 0)
        with patch.object(native, "zstandard", None):
            self.assertEqual(native._text(compress(b"test")), "")

    def test_legacy_app_fragments_match_workbench_v2(self):
        articles = "<appinfo><title>账号</title></appinfo>" + "".join(
            f"<appmsg><title>文章</title><type>5</type><url>{url}</url></appmsg>"
            for url in ("https://one.test", "http://two.test", "file:///invalid"))
        forward = ('<title>记录</title><type>19</type><datalist><dataitem datatype="1">'
                   '<sourcename>同学</sourcename><datadesc>消息</datadesc></dataitem></datalist>')
        messages(self.data, [(1, 49, articles), (2, 49, forward)])
        links, record = self.reader().get_messages(GROUP)
        self.assertEqual([link["url"] for link in links["links"]], ["https://one.test", "http://two.test"])
        self.assertEqual(links["links"][0]["author"], "账号")
        self.assertEqual(record["forwardTree"][0]["content"], "消息")

    def test_shard_merge_and_refresh(self):
        messages(self.data, [(i, 1, str(i)) for i in (1,3,5)])
        reader = self.reader()
        old = reader.refresh()
        messages(self.data, [(i, 1, str(i)) for i in (2,4,6)], "biz_message_11.db")
        self.assertEqual(reader.refresh()["dbCount"], old["dbCount"]+1)
        for reverse in (True, False):
            for offset in range(7):
                for limit in range(1,6):
                    rows = reader.get_messages(GROUP, start_time=STAMP+2, end_time=STAMP+5,
                                               reverse=reverse, offset=offset, limit=limit)
                    expected = sorted(range(2,6), reverse=reverse)[offset:offset+limit]
                    self.assertEqual([r["seq"] for r in rows], sorted(expected))
        self.assertEqual(reader.get_messages(GROUP, keyword="4")[0]["seq"], 4)

    def test_zstd_bytes_stored_as_sqlite_text(self):
        payload = zstandard.ZstdCompressor().compress("请提交作业".encode())
        messages(self.data, [(1, 1, payload), (2, 1, "", None, payload)])
        with closing(sqlite3.connect(self.data / "message/message_0.db")) as db, db:
            db.execute(f"""UPDATE {table(GROUP)} SET message_content=CAST(message_content AS TEXT),
                           compress_content=CAST(compress_content AS TEXT)""")
        self.assertEqual([m["content"] for m in self.reader().get_messages(GROUP)], ["请提交作业"] * 2)

    def test_native_snapshot_freshness_and_shard_arrival_during_final_page(self):
        messages(self.data, [(2, 1, "later")])
        cfg = dict(wechat_data_dir=str(self.data), wechat_self_wxid=USER)
        shard = self.data / "message/message_0.db"
        with patch.object(cli, "WeChatDBClient") as http, patch.object(cli, "ensure_wechat_cli_service") as spawn:
            for age in (300, -300, 0):
                stamp = datetime.now().timestamp() - age
                os.utime(shard, (stamp, stamp))
                self.assertEqual(worker.ensure_wechat_cli_running(config=cfg), (True, age == 0))
            http.assert_not_called()
            spawn.assert_not_called()
        read = native._rows

        def add_shard(*args):
            messages(self.data, [(1, 1, "earlier")], "message_1.db")
            return read(*args)

        reader = self.reader()
        with patch.object(native, "_rows", add_shard), self.assertRaisesRegex(native.SnapshotError, "snapshot_changed"):
            reader.get_messages(GROUP)
        self.assertEqual([m["seq"] for m in reader.get_messages(GROUP)], [1, 2])

    def test_changed_second_page_freezes_cursor_and_retries_without_duplicates(self):
        sessions(self.data)
        messages(self.data, [(i, 1, str(i)) for i in range(1, 122)])
        self.post(self.body)
        account = self.api.request("GET", ROUTE)["account_key"]
        today = date.today().isoformat()
        with patch("bridge.providers.time") as clock:
            clock.time.return_value = STAMP
            self.api.request("PATCH", ROUTE, dict(expected_revision=0, account_key=account,
                conversations=[dict(talker=GROUP, selected=True,
                    history=[(date.today()-timedelta(days=6)).isoformat(), today])]), str(uuid4()))

        def pull():
            return pull_new_messages_for_review(store=self.store, watermarks_path=self.root/"wm",
                                                pending_path=self.root/"pending", internal_queue=True)

        original = native.NativeWeChatReader.get_messages

        def change_on_second_page(reader, talker, **kw):
            if kw["offset"]:
                messages(self.data, [(0, 1, "new shard")], "message_1.db")
            return original(reader, talker, **kw)

        with patch.object(native.NativeWeChatReader, "get_messages", change_on_second_page):
            first = pull()
        self.assertEqual((first["saved"], len(first["failed_fetch"])), (120, 1))
        with self.store._connect() as db:
            ts, seq, policy = db.execute("SELECT fetch_ts,fetch_seq,policy FROM sources WHERE talker=?", (GROUP,)).fetchone()
            self.assertEqual((ts, seq), (0, 0))
            self.assertTrue(json.loads(policy)["history"])
        retry = pull()
        self.assertEqual((retry["saved"], retry["failed_fetch"]), (2, []))
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM source_events").fetchone()[0], 122)
            ts, seq, policy = db.execute("SELECT fetch_ts,fetch_seq,policy FROM sources WHERE talker=?", (GROUP,)).fetchone()
            self.assertEqual((ts, seq), (STAMP+121, 121))
            self.assertFalse(json.loads(policy).get("history"))

    def test_redacted_setup_and_detect(self):
        import run
        sessions(self.data)
        self.cfg.write_text('{"backend":"rules","other":42}', encoding="utf8")
        before = self.cfg.read_bytes()
        draft = self.post(self.body, "test-wechat")
        self.assertEqual(before, self.cfg.read_bytes())
        saved = self.post(self.body)
        status = self.api.request("GET", SETUP+"status")
        self.assertEqual(status["wechat_source"], saved["wechat_source"])
        self.assertEqual(status["wechat_diagnosis"]["code"], "ready")
        self.assertTrue(status["wechat_source"]["snapshot_updated_at"])
        self.assertEqual(json.loads(self.cfg.read_bytes())["other"], 42)
        output = io.StringIO()
        with (redirect_stdout(output), patch("bridge.wechat_db_client.detect_wechat_db_paths") as detect,
              patch("bridge.hybrid_worker.default_hybrid_config", return_value=dict(
                  wechat_enabled=True, qq_enabled=False, wecom_enabled=False)),
              patch("bridge.wechat_db_client.get_mcp_clients_status", return_value={}),
              patch("bridge.win_integration.get_share_target_status", return_value=dict(installed=False)),
              patch("bridge.win_integration.is_sendto_installed", return_value=False),
              patch("bridge.agents.detector.detect_local_targets", return_value=[])):
            run._detect()
            detect.assert_not_called()
        self.assertIn("内置微信只读引擎", output.getvalue())
        for report in (draft, saved, status, cli.diagnose_wechat_connection(worker_cfg=worker.read_worker_config()),
                       output.getvalue()):
            self.assertNotIn("canary", str(report))
            self.assertNotIn(str(self.root), str(report))

    def test_legacy_http_and_freshness(self):
        token = uuid4().hex
        cfg = dict(wechat_db_url="http://localhost:5600", auth_token=token)
        client = cli.open_wechat_reader(cfg)
        self.assertIsInstance(client, cli.WeChatDBClient)
        self.assertEqual(client._headers()["Authorization"], "Bearer "+token)
        self.assertIsInstance(cli.open_wechat_reader(dict(cfg, wechat_data_dir=str(self.data))), native.NativeWeChatReader)
        self.assertIsInstance(cli.open_wechat_reader(dict(cfg, wechat_reader_mode="http", wechat_data_dir="x")), cli.WeChatDBClient)
        with patch.object(cli.WeChatDBClient, "is_alive", return_value=True), patch.object(worker, "local_opener") as opener:
            for age in (0, 300, -300):
                stamp = (datetime.now().astimezone()-timedelta(seconds=age)).isoformat()
                opener.return_value.open.return_value.__enter__.return_value.read.return_value = json.dumps(
                    {"lastRefresh": stamp}).encode()
                self.assertEqual(worker._is_wechat_cli_fresh(client.base_url, cfg), (True, age==0))
                req = opener.return_value.open.call_args.args[0]
                self.assertEqual(req.get_header("Authorization"), "Bearer "+token)

    def test_legacy_worker_endpoint_matches_discovery_and_does_not_inherit_other_service_token(self):
        token = uuid4().hex
        url = "http://localhost:5656"
        self.cfg.write_text(json.dumps(dict(wechat_url=url, auth_token=token)), encoding="utf8")
        bridge = dict(wechat_db_url=cli.DEFAULT_WECHAT_URL, wechat_db_auth_token=uuid4().hex)
        with (patch("bridge.config.BridgeConfig") as config, patch.object(cli, "WeChatDBClient") as client,
              patch.object(cli, "resolve_wechat_cli_dir", return_value=None)):
            config.return_value.data = bridge
            client.return_value.get_status.return_value = dict(hasData=True, dbCount=1, selfWxid=USER, workbenchVersion=5)
            client.return_value.list_sessions.return_value = []
            self.api.request("GET", ROUTE)
            self.assertEqual(client.call_count, 2)
            for call in client.call_args_list:
                self.assertEqual(call.kwargs, dict(base_url=url, auth_token=token))
            cli.open_wechat_reader(dict(wechat_url=url), bridge)
            client.assert_called_with(base_url=url, auth_token="")
            cli.open_wechat_reader(worker.read_worker_config(), bridge, base_url=cli.DEFAULT_WECHAT_URL)
            client.assert_called_with(base_url=cli.DEFAULT_WECHAT_URL, auth_token="")

    def test_native_scope_rules_and_account_switch(self):
        sessions(self.data)
        media = self.root / "media"
        folder = media / "msg/file" / datetime.fromtimestamp(STAMP+1).strftime("%Y-%m")
        folder.mkdir(parents=True)
        (folder / "模板.txt").write_bytes(b"fixture")
        digest = hashlib.md5(b"fixture", usedforsecurity=False).hexdigest()
        messages(self.data, [
            (1, 49, app(6, "模板.txt", f"<appattach><totallen>7</totallen><md5>{digest}</md5></appattach>")),
            (2, 49, app(57, "请明天提交实验报告", f"<refermsg><svrid>{NUMBER+1}</svrid></refermsg>"))])
        self.post(dict(self.body, wechat_media_dir=str(media)))
        wm, pending = self.root/"wm", self.root/"pending"

        def pull():
            return pull_new_messages_for_review(store=self.store, watermarks_path=wm,
                                                pending_path=pending, internal_queue=True)

        from bridge import desktop_todo_app as desktop
        client = self.enterContext(patch.object(cli, "WeChatDBClient"))
        spawn = self.enterContext(patch.object(cli, "ensure_wechat_cli_service"))
        model = self.enterContext(patch.object(worker, "ensure_ollama_running"))
        network = self.enterContext(patch("socket.socket.connect"))
        with patch.object(desktop, "load_or_create_worker_config", return_value=worker.read_worker_config()):
            desktop.ensure_background_wechat_service()
        with patch.object(native, "_rows", wraps=native._rows) as reads:
            self.assertEqual(pull()["sessions_checked"], 0)
            result = self.api.request("GET", ROUTE)
            self.assertEqual(result["diagnosis"]["code"], "ready_empty_selection")
            reads.assert_not_called()
            today = date.today()
            self.api.request("PATCH", ROUTE, dict(expected_revision=0, account_key=result["account_key"],
                conversations=[dict(talker=GROUP, name="合成班级", chat_type="group", selected=True,
                    history=[(today-timedelta(days=6)).isoformat(), today.isoformat()])]), str(uuid4()))
            pulled = pull()
            self.assertEqual((pulled["saved"], pulled["failed_fetch"]), (2, []))
            cfg = dict(worker.read_worker_config(), backend="ollama", model="fixture")
            result = patrol.run(
                cfg, self.store, pulled,
                lambda _p, _e: [dict(title="明天提交实验报告", detail="", deadline="", priority="normal")],
                None, wm, pending,
            )
            task, = result["added_tasks"]
            self.assertEqual(task["decision"], "accepted")
            self.assertEqual(self.store.service.related(task["id"], "evidence")[0]["server_id"], str(NUMBER+2))
            self.assertEqual(self.store.service.related(task["id"], "attachments")[0]["name"], "模板.txt")
            self.assertEqual(pull()["saved"], 0)
            self.assertEqual({call.args[1] for call in reads.call_args_list}, {GROUP})
            reads.reset_mock()
            self.post(dict(self.body, wechat_self_wxid="wxid_next"))
            self.assertEqual(pull()["sessions_checked"], 0)
            worker.run_single_cycle(worker.read_worker_config(), store=self.store, watermarks_path=wm,
                                    pending_path=pending, ignore_quiet_hours=True)
            reads.assert_not_called()
        for target in (client, spawn, model, network):
            target.assert_not_called()

    def test_account_switch_and_shard_change_between_pages_abort_before_query(self):
        sessions(self.data)
        messages(self.data, [(1, 1, "first"), (2, 1, "second")])
        with closing(sqlite3.connect(self.data/"contact/contact.db")) as db, db:
            db.execute("INSERT INTO contact(username,is_self) VALUES(?,1)", (USER,))
        reader = native.NativeWeChatReader(self.data)
        self.assertEqual(reader.get_status()["selfWxid"], USER)
        reader.get_messages(GROUP, limit=1)
        messages(self.data, [(3, 1, "third")], "message_1.db")
        with patch.object(native, "_rows") as rows:
            with self.assertRaisesRegex(native.SnapshotError, "snapshot_changed"):
                reader.get_messages(GROUP, limit=1, offset=1)
            with closing(sqlite3.connect(self.data/"contact/contact.db")) as db, db:
                db.execute("UPDATE contact SET username='other' WHERE is_self=1")
            with self.assertRaisesRegex(native.SnapshotError, "account_unknown"):
                reader.get_messages(GROUP)
            rows.assert_not_called()

    def test_mobile_http_rejects_setup_before_probe(self):
        from bridge.mobile_todo_server import create_mobile_server
        import threading
        import http.client

        token = uuid4().hex
        with create_mobile_server(host="127.0.0.1", port=0, store=self.store, token=token, local=False) as server:
            thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
            thread.start()
            try:
                with patch.object(cli, "diagnose_wechat_connection") as probe:
                    for route in ("wechat-source", "test-wechat"):
                        with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)) as conn:
                            conn.request("POST", SETUP+route, json.dumps(self.body),
                                         {"Authorization": "Bearer "+token, "Content-Type": "application/json"})
                            with conn.getresponse() as response:
                                self.assertEqual(response.status, 403)
                                self.assertNotIn(b"canary", response.read())
                    probe.assert_not_called()
            finally:
                server.shutdown()
                thread.join()

    def test_neon_phase2_counterexamples(self):
        from bridge import engine_setup, sync_engine
        from bridge.config import BridgeConfig

        # 1. Underscore wxid folder + 4-hex suffix resolves cleanly & catches conflicts; generic *_2026 does not guess.
        wx_dir = self.root / "wxid_canary_owner_52c6" / "db_storage"
        wx_dir.mkdir(parents=True)
        sessions(wx_dir)
        self.assertEqual(native.NativeWeChatReader(wx_dir).get_status()["selfWxid"], USER)
        self.assertEqual(cli.diagnose_wechat_connection(data_dir=wx_dir, self_wxid="wxid_other")["code"], "account_unknown")
        generic_dir = self.root / "backup_2026"
        generic_dir.mkdir()
        sessions(generic_dir)
        self.assertEqual(native.NativeWeChatReader(generic_dir).get_status()["selfWxid"], "")

        # 2. NULL sort_seq / create_time / is_hidden / username rows must not crash list_sessions or get_messages.
        sessions(self.data)
        with closing(sqlite3.connect(self.data / "session/session.db")) as db, db:
            db.execute("INSERT INTO SessionTable VALUES(NULL, NULL, NULL, NULL, 'skip')")
            db.execute("INSERT INTO SessionTable VALUES('nullable_chat', 5, NULL, NULL, 'ok')")
        messages(self.data, [(1, 1, "正常消息")])
        with closing(sqlite3.connect(self.data / "message/message_0.db")) as db, db:
            db.execute(f"INSERT INTO {table(GROUP)} VALUES(NULL, NULL, 1, '无时间戳消息', NULL, 0, '', NULL, NULL, 1)")
        reader = self.reader()
        self.assertIn("nullable_chat", [s["username"] for s in reader.list_sessions()])
        msgs = reader.get_messages(GROUP)
        self.assertEqual(len(msgs), 2)

        # 3. configure_wechat does not hold _lock during diagnose probe, and whitespace-padded same path keeps media/wxid.
        media = self.root / "media"
        media.mkdir()
        self.post(dict(self.body, wechat_media_dir=str(media)))
        lock_free = []
        real_diag = cli.diagnose_wechat_connection

        def spy_diag(*args, **kwargs):
            acquired = engine_setup._lock.acquire(blocking=False)
            lock_free.append(acquired)
            if acquired:
                engine_setup._lock.release()
            return real_diag(*args, **kwargs)

        with patch.object(cli, "diagnose_wechat_connection", side_effect=spy_diag):
            self.post(dict(reader_mode="native", wechat_data_dir=f"  {self.data}  "))
        self.assertEqual(lock_free, [True])
        saved_cfg = worker.read_worker_config()
        self.assertEqual(saved_cfg["wechat_self_wxid"], USER)
        self.assertEqual(saved_cfg["wechat_media_dir"], str(media))

        # 4. Vanished native data_dir degrades cleanly in hourly_todo_runner & sync_engine without crashing.
        missing_cfg = dict(reader_mode="native", wechat_reader_mode="native",
                           wechat_data_dir=str(self.root / "deleted_snapshot"), wechat_self_wxid=USER)
        pulled = pull_new_messages_for_review(worker_cfg=missing_cfg, store=self.store,
                                              watermarks_path=self.root / "wm", pending_path=self.root / "pd")
        self.assertFalse(pulled["ok"])
        self.cfg.write_text(json.dumps(missing_cfg), encoding="utf-8")
        res = sync_engine.run_progress_sync(config=BridgeConfig(self.root / "bridge.json"), store=self.store,
                                            bundles_root=self.root / "bundles",
                                            seen_path=self.root / "seen.json",
                                            watermarks_path=self.root / "wm2.json")
        self.assertEqual(res.status, "noop")
