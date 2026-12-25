"""Unit & integration tests for multi-platform InboxStore migration & hybrid WeChat+QQ worker."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

if str(PROJECT_ROOT := Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from bridge.hybrid_worker import (
    HybridAutoTodoWorker,
    ingest_wecom_text,
    load_or_create_hybrid_config,
    run_hybrid_cycle,
    save_hybrid_config,
)
from bridge.storage import InboxStore
from qq_todo.qq_protobuf import encode_simple_pb40800
from qq_todo.storage import TodoStore as QQTodoStore
from wecom_todo.config import WeComConfig
from wecom_todo.wecom_source import WeComMessageSource


def _build_plain_qq_db(path: Path, now_ts: int) -> None:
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
    conn.execute("INSERT INTO group_info VALUES(?, ?)", ("700100200", "软工2301班通知群"))
    conn.execute("INSERT INTO profile_info VALUES(?, ?)", ("10001", "辅导员李老师"))
    conn.execute("INSERT INTO profile_info VALUES(?, ?)", ("10002", "同学甲"))
    rows = [
        (
            1,
            700100200,
            10001,
            now_ts - 300,
            None,
            encode_simple_pb40800("@全体成员 本周五 18:00 前提交软件工程实验报告"),
        ),
        (
            2,
            700100200,
            10002,
            now_ts - 240,
            None,
            encode_simple_pb40800("收到"),
        ),
        (
            3,
            700100200,
            10002,
            now_ts - 180,
            None,
            encode_simple_pb40800("+1"),
        ),
    ]
    for r in rows:
        conn.execute(
            "INSERT INTO group_msg_table([40001],[40030],[40033],[40050],[40600],[40800]) VALUES(?,?,?,?,?,?)",
            r,
        )
    conn.commit()
    conn.close()


class StorageMultiPlatformTests(unittest.TestCase):
    def test_legacy_schema_migration_and_backfill(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy_inbox.db"
            # Build old `tasks` table WITHOUT `source_platform`
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT '',
                    owner TEXT NOT NULL DEFAULT '',
                    deadline TEXT NOT NULL DEFAULT '',
                    priority TEXT NOT NULL DEFAULT 'normal',
                    status TEXT NOT NULL DEFAULT 'todo',
                    source_bundle_id TEXT NOT NULL DEFAULT '',
                    source_title TEXT NOT NULL DEFAULT '',
                    fingerprint TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    completed_at TEXT NOT NULL DEFAULT ''
                );
                INSERT INTO tasks (title, source_bundle_id, source_title, fingerprint, created_at)
                VALUES
                    ('微信课程群作业', 'wx:bundle1', '高数课程群', 'fp1', '2026-12-01 09:00:00'),
                    ('QQ实验报告提交', 'qq:700100', '软工群', 'fp2', '2026-12-01 09:05:00'),
                    ('QQ班群签到通知', '', 'QQ · 2301班', 'fp3', '2026-12-01 09:10:00'),
                    ('手动待办A', 'manual', '我的计划', 'fp4', '2026-12-01 09:15:00'),
                    ('手动待办B', '', '', 'fp5', '2026-12-01 09:20:00'),
                    ('手动待办C', '', '手动新建', 'fp6', '2026-12-01 09:25:00');
                """
            )
            conn.commit()
            conn.close()

            store = InboxStore(db_path=db_path)
            tasks = {t.title: t for t in store.list_tasks(include_done=True)}
            self.assertEqual(tasks["微信课程群作业"].source_platform, "wechat")
            self.assertEqual(tasks["QQ实验报告提交"].source_platform, "qq")
            self.assertEqual(tasks["QQ班群签到通知"].source_platform, "qq")
            self.assertEqual(tasks["手动待办A"].source_platform, "manual")
            self.assertEqual(tasks["手动待办B"].source_platform, "manual")
            self.assertEqual(tasks["手动待办C"].source_platform, "manual")

            counts = store.count_tasks_by_platform(status="todo")
            self.assertEqual(counts, {"all": 6, "wechat": 1, "qq": 2, "manual": 3})

            # Filtering by platform and status
            qq_only = store.list_tasks(status="todo", source_platform="qq")
            self.assertEqual(len(qq_only), 2)
            all_tasks = store.list_tasks(status="todo", source_platform="all")
            self.assertEqual(len(all_tasks), 6)

    def test_add_task_platform_inference_and_import_from_qq_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = InboxStore(db_path=root / "inbox.db")

            t_wx, c1 = store.add_task(title="提交微信群周报", source_title="研发群")
            t_qq, c2 = store.add_task(
                title="QQ群填表问卷",
                source_bundle_id="qq:998877",
                source_title="QQ · 通知群",
            )
            t_man, c3 = store.add_task(title="个人复盘总结", source_title="手动新建")
            self.assertTrue(c1 and c2 and c3)
            self.assertEqual(t_wx.source_platform, "wechat")
            self.assertEqual(t_qq.source_platform, "qq")
            self.assertEqual(t_man.source_platform, "manual")

            # Build standalone qq_todo DB with 1 same-title independent source, 1 new pending, 1 new done
            qq_db = root / "qq_inbox.db"
            qq_store = QQTodoStore(db_path=qq_db)
            qq_store.upsert_ai_task(
                title="QQ群填表问卷",
                detail="已存在应去重",
                priority="high",
                source_type="qq_local_db",
                source_chat="通知群",
            )
            qq_store.upsert_ai_task(
                title="周五前提交算法实验报告",
                detail="发至学习委员邮箱",
                priority="high",
                due_text="2026-12-08 18:00",
                source_type="qq_local_db",
                source_chat="软工2301班",
            )
            done_item, _ = qq_store.upsert_ai_task(
                title="已完成校园跑打卡",
                priority="low",
                source_type="qq_onebot",
                source_chat="体育课群",
            )
            qq_store.set_task_status(done_item["id"], "done")

            imported1 = store.import_from_qq_store(qq_db)
            self.assertEqual(imported1, 3)
            # Second import must deduplicate cleanly
            imported2 = store.import_from_qq_store(qq_db)
            self.assertEqual(imported2, 0)

            all_qq = {t.title: t for t in store.list_tasks(include_done=True, source_platform="qq")}
            self.assertIn("周五前提交算法实验报告", all_qq)
            self.assertEqual(all_qq["周五前提交算法实验报告"].source_title, "QQ · 软工2301班")
            self.assertEqual(all_qq["周五前提交算法实验报告"].deadline, "2026-12-08 18:00")
            self.assertEqual(all_qq["已完成校园跑打卡"].status, "done")


class HybridWorkerTests(unittest.TestCase):
    def authorize(self, store, provider, path):
        from bridge import providers
        with store.service.transaction() as db, patch("bridge.providers.time.time", return_value=1):
            providers.configure(db, provider, dict(account_key=providers.digest(str(path)),mode="all"),0)

    def test_onebot_partial_group_retry_preserves_shared_and_group_watermarks(self):
        from qq_todo.qq_onebot_client import QQOneBotClient
        from qq_todo.qq_source import QQSourceManager

        now = int(time.time())
        peer_times = {101: now - 500, 202: now - 500}
        offline = set()
        canary = "sensitive-credential-and-path"

        def onebot(endpoint, payload):
            if endpoint == "/get_login_info":
                return {"user_id": "fixture"}
            if endpoint == "/get_group_list":
                return [dict(group_id=k, group_name=canary) for k in peer_times]
            self.assertEqual(endpoint, "/get_group_msg_history")
            peer = payload["group_id"]
            if peer in offline:
                raise TimeoutError(canary)
            stamp = peer_times[peer]
            return {"messages": [dict(time=stamp, message_id=f"{peer}-{stamp}",
                                      user_id=7, message="请在周五前提交实验报告")]}

        with tempfile.TemporaryDirectory() as tmp, patch.object(QQOneBotClient, "_call_readonly", side_effect=onebot):
            root = Path(tmp)
            wm = root / "watermarks.json"
            store = InboxStore(root / "inbox.db")
            self.authorize(store, "qq", "fixture")
            manager = QQSourceManager(dict(qq_source_mode="onebot"))

            def cycle():
                return run_hybrid_cycle(store, sources=["qq"], hybrid_cfg={}, worker_cfg={},
                                        qq_manager=manager, qq_watermarks_path=wm,
                                        llm_fn=lambda *a, **k: {"tasks": []})

            self.assertTrue(cycle()["ok"])
            before = wm.read_bytes()
            self.assertEqual(json.loads(before)["groups"]["202"], now - 500)
            peer_times.update({101: now, 202: now - 300})
            offline.add(202)
            partial = cycle()
            self.assertFalse(partial["ok"])
            self.assertTrue(partial["partial_failure"])
            self.assertEqual((partial["status"], partial["failed_count"]), ("partial", 1))
            self.assertEqual(partial["qq"]["fetched_count"], 1)
            self.assertEqual(partial["qq"]["failures"], ["group_history[2]: TimeoutError"])
            self.assertNotIn(canary, partial["summary"])
            log = store.list_sync_logs()[0]
            self.assertEqual(log.status, "error")
            self.assertIn("TimeoutError", log.summary)
            self.assertNotIn(canary, log.summary)
            self.assertEqual(wm.read_bytes(), before)
            with store._connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM source_events").fetchone()[0], 3)

            offline.add(101)
            failed = cycle()
            self.assertEqual((failed["status"], failed["failed_count"]), ("failed", 2))
            self.assertFalse(failed["partial_failure"])
            self.assertEqual(wm.read_bytes(), before)

            # The delayed peer is older than the normal 60s overlap. A shared advance would lose it.
            offline.clear()
            recovered = cycle()
            self.assertTrue(recovered["ok"], recovered)
            self.assertEqual(json.loads(wm.read_bytes())["groups"], {"101": now, "202": now - 300})
            with store._connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM source_events").fetchone()[0], 4)

    def test_onebot_failed_probe_reports_code_without_url_or_credentials(self):
        from urllib.error import HTTPError
        from qq_todo.qq_onebot_client import QQOneBotClient
        from qq_todo.qq_source import QQSourceManager

        error = HTTPError("http://localhost/?key=canary", 401, "canary", {}, None)
        with tempfile.TemporaryDirectory() as tmp, patch.object(QQOneBotClient, "_call_readonly", side_effect=error):
            root = Path(tmp)
            wm = root / "cursor.json"
            store = InboxStore(root / "inbox.db")
            result = run_hybrid_cycle(store, sources=["qq"], hybrid_cfg={}, worker_cfg={},
                                      qq_manager=QQSourceManager(dict(qq_source_mode="onebot")),
                                      qq_watermarks_path=wm)
            self.assertEqual(result["status"], "failed")
            self.assertIn("qq_probe: HTTP 401", result["summary"])
            self.assertNotIn("canary", str(result))
            self.assertFalse(wm.exists())

    def test_onebot_private_failure_and_standalone_cursor(self):
        from bridge.providers import digest
        from qq_todo.auto_todo_worker import QQAutoTodoWorker
        from qq_todo.qq_onebot_client import QQOneBotClient
        from qq_todo.qq_source import QQSourceManager

        now = int(time.time())
        manager = QQSourceManager(dict(qq_source_mode="onebot", onebot=dict(include_private_chats=True)))
        replies = {"/get_login_info": {"user_id": "fixture"}, "/get_group_list": [{"group_id": 1}],
                   "/get_group_msg_history": {"messages": [dict(time=now, message_id=9, message="收到")]},
                   "/get_friend_list": [{"user_id": 11}], "/get_friend_msg_history": None}

        def onebot(endpoint, payload):
            return replies[endpoint]

        with tempfile.TemporaryDirectory() as tmp, patch.object(QQOneBotClient, "_call_readonly", side_effect=onebot):
            root = Path(tmp)
            store = InboxStore(root / "inbox.db")
            self.authorize(store, "qq", "fixture")
            local = QQTodoStore(root / "qq.db")
            cursor = "last_message_ts:" + digest("fixture") + "-1"
            local.set_sync_meta(cursor, now - 600)
            worker = QQAutoTodoWorker({}, local, source_manager=manager)
            with patch("bridge.storage.InboxStore", return_value=store):
                result = worker.run_once()
                self.assertFalse(result["ok"])
                self.assertEqual(result["failures"], ["private_history[1]: ValueError"])
                self.assertEqual(int(local.get_sync_meta(cursor)), now - 600)
                del replies["/get_friend_list"]
                self.assertEqual(worker.run_once()["failures"], ["private_list: KeyError"])
                replies["/get_friend_list"] = []
                self.assertTrue(worker.run_once()["ok"])
                self.assertEqual(int(local.get_sync_meta(cursor)), now)

    def test_wecom_partial_drop_and_db_preserve_history_request(self):
        from bridge import providers
        from datetime import date

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wm = root / "wecom.json"
            store = InboxStore(root / "inbox.db")
            drop = root / "drop"
            drop.mkdir()
            bad = drop / "canary-secret.json"
            bad.write_text("{", encoding="utf-8")
            (drop / "valid.json").write_text(json.dumps(dict(messages=[
                dict(chat_id="team", msg_id="m1", content="请在周五前提交实验报告", timestamp=int(time.time()))
            ])), encoding="utf-8")
            src = WeComMessageSource(WeComConfig(source_mode="auto", drop_dir=str(drop),
                wxwork_data_dir=str(root / "missing-canary-secret"), inbox_db_path=str(root / "callback.db")))
            account = providers.adapter_account("wecom", src, {})
            today = date.today().isoformat()
            with store.service.transaction() as db:
                providers.configure(db, "wecom", dict(account_key=account, conversations=[
                    dict(talker="team", history=[today, today])]), 0)

            def cycle():
                return run_hybrid_cycle(store, sources=["wecom"], hybrid_cfg={}, worker_cfg={},
                                        wecom_source=src, wecom_watermarks_path=wm,
                                        llm_fn=lambda *a, **k: {"tasks": []})

            result = cycle()
            self.assertEqual((result["status"], result["failed_count"]), ("partial", 2), result)
            self.assertEqual(result["wecom"]["fetched_count"], 1)
            self.assertIn("JSONDecodeError", result["summary"])
            self.assertIn("FileNotFoundError", result["summary"])
            self.assertNotIn("canary-secret", result["summary"])
            self.assertFalse(wm.exists())
            with store._connect() as db:
                self.assertTrue(providers.scope(db, "wecom", account)[1]["team"]["policy"]["history"])
            bad.write_text("[]", encoding="utf-8")
            data = Path(src.config.wxwork_data_dir)
            data.mkdir()
            db = sqlite3.connect(data / "message.db")
            try:
                db.execute("CREATE TABLE messages(msg_id, conv_id, sender_id, create_time, content)")
            finally:
                db.close()
            self.assertTrue(cycle()["ok"])
            self.assertTrue(wm.exists())
            with store._connect() as db:
                self.assertFalse(providers.scope(db, "wecom", account)[1]["team"]["policy"]["history"])
                self.assertEqual(db.execute("SELECT count(*) FROM source_events").fetchone()[0], 1)

    def test_hybrid_config_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "hybrid_sources.json"
            cfg = load_or_create_hybrid_config(cfg_path)
            self.assertTrue(cfg["wechat_enabled"])
            self.assertTrue(cfg["qq_enabled"])
            self.assertEqual(cfg["qq_source_mode"], "auto")
            self.assertEqual(cfg["qq_onebot_url"], "http://127.0.0.1:3000")
            self.assertEqual(cfg["qq_max_groups"], 8)
            self.assertEqual(cfg["qq_lookback_hours"], 24)
            self.assertTrue(cfg["auto_check_updates"])

            cfg["qq_watch_groups"] = ["700100200", "软工2301班通知群"]
            cfg["qq_max_groups"] = 12
            save_hybrid_config(cfg, cfg_path)
            reloaded = load_or_create_hybrid_config(cfg_path)
            self.assertEqual(reloaded["qq_watch_groups"], ["700100200", "软工2301班通知群"])
            self.assertEqual(reloaded["qq_max_groups"], 12)

    def test_run_hybrid_cycle_with_local_qq_db_and_mocked_llm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now_ts = int(time.time())
            qq_db = root / "nt_msg_plain.db"
            _build_plain_qq_db(qq_db, now_ts)

            store = InboxStore(db_path=root / "inbox.db")
            self.authorize(store,"qq",qq_db)
            wm_path = root / "qq_hybrid_watermarks.json"
            hybrid_cfg = {
                "wechat_enabled": True,
                "qq_enabled": True,
                "qq_source_mode": "local_db",
                "qq_db_path": str(qq_db),
                "qq_db_key": "",
                "qq_watch_groups": [],
                "qq_max_groups": 8,
                "qq_lookback_hours": 24,
            }
            worker_cfg = {
                "enabled": True,
                "backend": "openai_compatible",
                "api_base_url": "http://127.0.0.1:19999/v1",
                "api_model": "mock-model",
                "api_key": "test-key",
            }

            def fake_wechat_runner(cfg, *, store, **kwargs):
                store.add_task(
                    title="周四下午2点参加产品评审会",
                    detail="来自微信核心产品群",
                    deadline="周四 14:00",
                    priority="high",
                    source_bundle_id="wx:123",
                    source_title="核心产品群",
                    source_platform="wechat",
                )
                return {"ok": True, "added_count": 1, "completed_count": 0}

            llm_calls: list[str] = []

            def fake_chat_json(settings, sys_prompt, user_prompt, **kwargs):
                llm_calls.append(user_prompt)
                return {
                    "tasks": [
                        {
                            "title": "本周五18:00前提交软件工程实验报告",
                            "detail": "辅导员李老师要求本周五18:00前提交",
                            "due_text": "本周五 18:00",
                            "priority": "high",
                            "category": "课程作业",
                        }
                    ]
                }

            with patch("bridge.llm_client.chat_json_completion", side_effect=fake_chat_json):
                res = run_hybrid_cycle(
                    store=store,
                    sources=("wechat", "qq"),
                    force=True,
                    worker_cfg=worker_cfg,
                    hybrid_cfg=hybrid_cfg,
                    qq_watermarks_path=wm_path,
                    wechat_runner=fake_wechat_runner,
                )

            self.assertTrue(res["ok"], res)
            self.assertFalse(res["partial_failure"])
            self.assertEqual(res["added_count"], 2)
            self.assertEqual(res["wechat_added"], 1)
            self.assertEqual(res["qq_added"], 1)
            self.assertEqual(len(llm_calls), 1)
            self.assertTrue(wm_path.is_file())
            self.assertGreaterEqual(res["qq"]["filtered_noise_count"], 2)

            qq_tasks = store.list_tasks(status="todo", source_platform="qq")
            self.assertEqual(len(qq_tasks), 1)
            self.assertEqual(qq_tasks[0].source_platform, "qq")
            self.assertEqual(qq_tasks[0].source_bundle_id, "qq:700100200")
            self.assertEqual(qq_tasks[0].source_title, "QQ · 软工2301班通知群")

            wx_tasks = store.list_tasks(status="todo", source_platform="wechat")
            self.assertEqual(len(wx_tasks), 1)

            # Second cycle with watermark advanced should fetch no new QQ msgs -> 0 new tasks
            with patch("bridge.llm_client.chat_json_completion", side_effect=fake_chat_json):
                res2 = run_hybrid_cycle(
                    store=store,
                    sources=("qq",),
                    force=True,
                    worker_cfg=worker_cfg,
                    hybrid_cfg=hybrid_cfg,
                    qq_watermarks_path=wm_path,
                )
            self.assertTrue(res2["ok"])
            self.assertEqual(res2["qq_added"], 0)
            self.assertEqual(len(llm_calls), 1)

            # Mark QQ task done & force lookback rescan -> must NEVER reopen completed task!
            store.toggle_task(qq_tasks[0].id, True)
            with patch("bridge.llm_client.chat_json_completion", side_effect=fake_chat_json):
                res3 = run_hybrid_cycle(
                    store=store,
                    sources=("qq",),
                    force=True,
                    worker_cfg=worker_cfg,
                    hybrid_cfg=hybrid_cfg,
                    qq_watermarks_path=wm_path,
                    lookback_hours=24,
                )
            self.assertTrue(res3["ok"])
            self.assertEqual(res3["qq_added"], 0)
            self.assertEqual(len(store.list_tasks(status="todo", source_platform="qq")), 0)
            self.assertEqual(len(store.list_tasks(status="done", source_platform="qq")), 1)

    def test_partial_failure_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now_ts = int(time.time())
            qq_db = root / "nt_msg_plain.db"
            _build_plain_qq_db(qq_db, now_ts)
            store = InboxStore(db_path=root / "inbox.db")

            worker_cfg = {
                "enabled": True,
                "backend": "openai_compatible",
                "api_base_url": "http://127.0.0.1:19999/v1",
                "api_model": "mock-model",
                "api_key": "test-key",
            }
            hybrid_cfg = {
                "wechat_enabled": True,
                "qq_enabled": True,
                "qq_source_mode": "local_db",
                "qq_db_path": str(qq_db),
            }

            self.authorize(store,"qq",qq_db)
            # Case 1: WeChat offline, QQ healthy -> QQ still succeeds!
            def offline_wechat(cfg, *, store, **kwargs):
                return {"ok": False, "error": "wechat-cli 5200 离线"}

            with patch(
                "bridge.llm_client.chat_json_completion",
                return_value={
                    "tasks": [
                        {
                            "title": "提交软工实验报告",
                            "detail": "周五截止",
                            "due_text": "周五 18:00",
                            "priority": "high",
                        }
                    ]
                },
            ):
                res1 = run_hybrid_cycle(
                    store=store,
                    sources=("wechat", "qq"),
                    worker_cfg=worker_cfg,
                    hybrid_cfg=hybrid_cfg,
                    qq_watermarks_path=root / "wm1.json",
                    wechat_runner=offline_wechat,
                )
            self.assertTrue(res1["ok"], res1)
            self.assertTrue(res1["partial_failure"])
            self.assertFalse(res1["wechat"]["ok"])
            self.assertTrue(res1["qq"]["ok"])
            self.assertEqual(res1["qq_added"], 1)

            # Case 2: QQ broken, WeChat healthy -> WeChat still succeeds!
            class BrokenQQManager:
                mode = "local_db"

                def fetch_recent_messages(self, since_ts: int, limit: int = 500):
                    raise RuntimeError("nt_msg.db 被锁定或密钥无效")

            def healthy_wechat(cfg, *, store, **kwargs):
                store.add_task(
                    title="回复导师邮件",
                    source_title="实验室群",
                    source_platform="wechat",
                )
                return {"ok": True, "added_count": 1, "completed_count": 0}

            res2 = run_hybrid_cycle(
                store=store,
                sources=("wechat", "qq"),
                worker_cfg=worker_cfg,
                hybrid_cfg=hybrid_cfg,
                qq_manager=BrokenQQManager(),
                qq_watermarks_path=root / "wm2.json",
                wechat_runner=healthy_wechat,
            )
            self.assertTrue(res2["ok"], res2)
            self.assertTrue(res2["partial_failure"])
            self.assertTrue(res2["wechat"]["ok"])
            self.assertFalse(res2["qq"]["ok"])
            self.assertEqual(res2["wechat_added"], 1)

            # Case 3: Both offline -> overall ok=False
            res3 = run_hybrid_cycle(
                store=store,
                sources=("wechat", "qq"),
                worker_cfg=worker_cfg,
                hybrid_cfg=hybrid_cfg,
                qq_manager=BrokenQQManager(),
                qq_watermarks_path=root / "wm3.json",
                wechat_runner=offline_wechat,
            )
            self.assertFalse(res3["ok"])
            self.assertEqual(len(res3["errors"]), 2)

    def test_three_way_wechat_qq_wecom_hybrid_merge_and_subsets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now_ts = int(time.time())
            qq_db = root / "nt_msg_plain.db"
            _build_plain_qq_db(qq_db, now_ts)

            # Build real WeCom drop folder with workplace chat export + noise
            drop_dir = root / "wecom_drop"
            drop_dir.mkdir()
            ts_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now_ts - 120))
            (drop_dir / "项目评审群.txt").write_text(
                f"王经理 {ts_str}\n"
                "@所有人 请各位本周五 18:00 前提交支付接口文档并完成联调自测\n\n"
                f"李同事 {ts_str}\n"
                "收到\n\n"
                f"张同事 {ts_str}\n"
                "+1\n",
                encoding="utf-8",
            )
            wecom_cfg = WeComConfig(
                source_mode="drop",
                drop_dir=str(drop_dir),
                inbox_db_path=str(root / "wecom_inbox.db"),
            )
            wecom_src = WeComMessageSource(wecom_cfg)

            store = InboxStore(db_path=root / "inbox.db")
            hybrid_cfg = {
                "wechat_enabled": True,
                "qq_enabled": True,
                "wecom_enabled": True,
                "qq_source_mode": "local_db",
                "qq_db_path": str(qq_db),
                "wecom_source_mode": "drop",
                "wecom_drop_dir": str(drop_dir),
            }
            worker_cfg = {
                "enabled": True,
                "backend": "openai_compatible",
                "api_base_url": "http://127.0.0.1:19999/v1",
                "api_model": "mock-model",
                "api_key": "test-key",
            }

            def fake_wechat_runner(cfg, *, store, **kwargs):
                store.add_task(
                    title="周四下午2点参加产品评审会",
                    detail="来自微信核心产品群",
                    deadline="周四 14:00",
                    priority="high",
                    source_bundle_id="wx:123",
                    source_title="核心产品群",
                    source_platform="wechat",
                )
                return {"ok": True, "added_count": 1, "completed_count": 0}

            def fake_llm(settings, sys_prompt, user_prompt, **kwargs):
                if "项目评审群" in user_prompt or "企微" in user_prompt:
                    return {
                        "tasks": [
                            {
                                "title": "本周五18:00前提交支付接口文档并完成联调自测",
                                "detail": "王经理在企微项目评审群通知",
                                "due_text": "本周五 18:00",
                                "priority": "high",
                            }
                        ]
                    }
                return {
                    "tasks": [
                        {
                            "title": "本周五18:00前提交软件工程实验报告",
                            "detail": "QQ群通知",
                            "due_text": "本周五 18:00",
                            "priority": "high",
                        }
                    ]
                }

            self.authorize(store,"qq",qq_db)
            self.authorize(store,"wecom",drop_dir)
            worker = HybridAutoTodoWorker(
                store=store,
                worker_cfg=worker_cfg,
                hybrid_cfg=hybrid_cfg,
                wecom_source=wecom_src,
                wechat_runner=fake_wechat_runner,
                llm_fn=fake_llm,
            )
            res = worker.run_once(
                qq_watermarks_path=root / "qq_wm.json",
                wecom_watermarks_path=root / "wecom_wm.json",
            )
            self.assertTrue(res["ok"], res)
            self.assertFalse(res["partial_failure"])
            self.assertEqual(res["added_count"], 3)
            self.assertEqual(res["wechat_added"], 1)
            self.assertEqual(res["qq_added"], 1)
            self.assertEqual(res["wecom_added"], 1)
            self.assertEqual(res["wecom"]["added_tasks"][0]["source_app"], "wecom")

            wc_tasks = store.list_tasks(status="todo", source_platform="wecom")
            self.assertEqual(len(wc_tasks), 1)
            self.assertEqual(wc_tasks[0].source_platform, "wecom")
            self.assertEqual(wc_tasks[0].source_app, "wecom")
            self.assertTrue(wc_tasks[0].source_title.startswith("企微 · "))

            # Mark WeCom task done and force rescan -> must NEVER reopen!
            store.toggle_task(wc_tasks[0].id, True)
            res_rescan = worker.run_once(
                sources=("wecom",),
                lookback_hours=24,
                wecom_watermarks_path=root / "wecom_wm.json",
            )
            self.assertTrue(res_rescan["ok"])
            self.assertEqual(res_rescan["wecom_added"], 0)
            self.assertEqual(len(store.list_tasks(status="done", source_platform="wecom")), 1)

            # Partial failure: WeCom broken while WeChat succeeds
            class BrokenWeComSource:
                mode = "callback"

                def fetch_recent_messages(self, since_ts: int = 0, limit: int = 500):
                    raise RuntimeError("企微收件箱读取失败")

            res_partial = run_hybrid_cycle(
                store=store,
                sources=("wechat", "wecom"),
                worker_cfg=worker_cfg,
                hybrid_cfg=hybrid_cfg,
                wecom_source=BrokenWeComSource(),
                wecom_watermarks_path=root / "wecom_wm2.json",
                wechat_runner=lambda cfg, *, store, **kw: {"ok": True, "added_count": 0, "completed_count": 0},
            )
            self.assertTrue(res_partial["ok"])
            self.assertTrue(res_partial["partial_failure"])
            self.assertFalse(res_partial["wecom"]["ok"])

    def test_ingest_wecom_text_llm_and_offline_rule_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = InboxStore(db_path=Path(tmp) / "inbox.db")
            sample = (
                "陈总监 2026-12-06 10:15:00\n"
                "紧急：明天下午 16:00 前提交 Q4 产品架构评审 PPT，发至项目评审群。"
            )
            # 1. Offline local rules fallback (no LLM required!)
            r_rules = ingest_wecom_text(sample, store=store, chat_name="产品研发组", use_llm=False)
            self.assertTrue(r_rules["ok"], r_rules)
            self.assertEqual(r_rules["extractor"], "rules")
            self.assertGreaterEqual(r_rules["added_count"], 1)
            self.assertEqual(r_rules["added_tasks"][0]["source_app"], "wecom")

            # 2. LLM mode with mocked completion
            def mock_llm(settings, sys_prompt, user_prompt, **kwargs):
                return {
                    "tasks": [
                        {
                            "title": "下周一上午完成新版权限审批联调",
                            "detail": "来自企微粘贴",
                            "due_text": "下周一 10:00",
                            "priority": "high",
                        }
                    ]
                }

            r_llm = ingest_wecom_text(
                "刘工 2026-12-06 11:00:00\n下周一上午 10:00 前完成新版权限审批联调",
                store=store,
                chat_name="研发联调群",
                llm_fn=mock_llm,
                use_llm=True,
            )
            self.assertTrue(r_llm["ok"], r_llm)
            self.assertEqual(r_llm["extractor"], "llm")
            self.assertEqual(r_llm["added_count"], 1)
            self.assertEqual(r_llm["added_tasks"][0]["source_platform"], "wecom")

    def test_cli_run_py_wecom_and_hybrid_argument_parsing(self) -> None:
        import subprocess
        import run as run_cli

        parser = run_cli.build_parser()
        a_wecom = parser.parse_args(["--app", "wecom", "--wecom-mode", "drop", "--wecom-port", "18888"])
        self.assertEqual(a_wecom.app, "wecom")
        self.assertEqual(a_wecom.wecom_mode, "drop")
        self.assertEqual(a_wecom.wecom_port, 18888)

        a_cb = parser.parse_args(run_cli._preprocess_argv(["wecom-gateway", "--wecom-port", "18796"]))
        self.assertTrue(a_cb.wecom_callback)
        self.assertEqual(a_cb.wecom_port, 18796)

        a_cb_flag = parser.parse_args(["--wecom-callback", "--wecom-mode", "callback"])
        self.assertTrue(a_cb_flag.wecom_callback)
        self.assertEqual(a_cb_flag.wecom_mode, "callback")
        self.assertEqual(a_cb_flag.wecom_host, "")
        self.assertIsNone(a_cb_flag.wecom_port)

        # Verify `python run.py --help` exits 0 and documents wecom options
        proc = subprocess.run(
            [sys.executable, str(PROJECT_ROOT / "run.py"), "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("wecom", proc.stdout)
        self.assertIn("--wecom-callback", proc.stdout)
        self.assertIn("--wecom-mode", proc.stdout)
        self.assertIn("--wecom-port", proc.stdout)

    def test_build_wecom_source_config_preserves_custom_wecom_config_json(self) -> None:
        import os
        from bridge.hybrid_worker import build_wecom_source_config, default_hybrid_config
        from wecom_todo.config import save_wecom_config

        with tempfile.TemporaryDirectory(prefix="hybrid_wecom_preserve_") as tmp:
            with patch.object(os, "environ",
                {**os.environ,
                    "WECOM_TODO_HOME": tmp,
                    "WECOM_SOURCE_MODE": "",
                    "WECOM_CALLBACK_HOST": "",
                    "WECOM_CALLBACK_PORT": "",
                    "WECOM_UIA_ENABLED": "",
                },
            ):
                custom = WeComConfig(
                    source_mode="callback",
                    callback_host="0.0.0.0",
                    callback_port=19876,
                    uia_enabled=True,
                    inbox_db_path=str(Path(tmp) / "wecom_inbox.db"),
                    drop_dir=str(Path(tmp) / "wecom_drop"),
                )
                save_wecom_config(custom)

                # Untouched default hybrid_sources.json must NOT clobber custom wecom_config.json!
                merged = build_wecom_source_config(default_hybrid_config())
                self.assertEqual(merged.source_mode, "callback")
                self.assertEqual(merged.callback_host, "0.0.0.0")
                self.assertEqual(merged.callback_port, 19876)
                self.assertTrue(merged.uia_enabled)

                # Explicit non-default hybrid override still works
                override = default_hybrid_config()
                override["wecom_source_mode"] = "drop"
                override["wecom_callback_port"] = 19999
                merged2 = build_wecom_source_config(override)
                self.assertEqual(merged2.source_mode, "drop")
                self.assertEqual(merged2.callback_port, 19999)


if __name__ == "__main__":
    unittest.main(verbosity=2)
