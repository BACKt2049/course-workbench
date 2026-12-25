"""Tests for offline auto-todo worker (pre-filter, dedup, JSON parsing, cycle commit)."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from bridge.auto_todo_worker import (
    DEFAULT_OLLAMA_MODEL,
    DEFAULT_OLLAMA_MODELS_DIR,
    DEFAULT_RUNTIME_DIR,
    PatrolFileLock,
    _extract_json_object,
    compact_conversation_for_llm,
    ensure_ollama_running,
    find_related_open_tasks_for_conversation,
    format_conversation_for_completion_check,
    format_message_role_label,
    is_ad_or_ignored_conversation,
    is_fuzzy_duplicate,
    is_in_quiet_hours,
    load_or_create_worker_config,
    run_single_cycle,
)
from bridge.storage import InboxStore


class AutoTodoWorkerTests(unittest.TestCase):
    def test_prefilter_skips_ads_and_banter_but_keeps_real_notices(self) -> None:
        ad_conv = {
            "talker": "promo_shop_01@openim",
            "name": "饮品优惠福利官群",
            "is_group": True,
            "messages": [{"t": "10:05", "sender": "店员", "text": "新品优惠券9折喝"}],
        }
        self.assertTrue(is_ad_or_ignored_conversation(ad_conv))
        keep, _ = compact_conversation_for_llm(ad_conv)
        self.assertFalse(keep)

        banter_conv = {
            "talker": "12345@chatroom",
            "name": "闲聊群",
            "is_group": True,
            "messages": [
                {"t": "14:01", "sender": "A", "text": "哈哈哈哈"},
                {"t": "14:02", "sender": "B", "text": "[Facepalm]"},
                {"t": "14:03", "sender": "C", "text": "ok"},
            ],
        }
        keep_banter, _ = compact_conversation_for_llm(banter_conv)
        self.assertFalse(keep_banter)

        course_conv = {
            "talker": "demo_course_01@chatroom",
            "name": "计算机导论课程通知群",
            "is_group": True,
            "messages": [
                {"t": "16:12", "sender": "班长", "text": "@所有人 今晚专业导论课在一号礼堂上课，请提前5分钟签到。"}
            ],
        }
        keep_course, digest = compact_conversation_for_llm(course_conv)
        self.assertTrue(keep_course)
        self.assertIn("一号礼堂", digest)

    def test_prefilter_compresses_homework_essay_flood(self) -> None:
        hw_conv = {
            "talker": "demo_writing_02@chatroom",
            "name": "写作与沟通课程群",
            "is_group": True,
            "messages": [
                {"t": "21:01", "sender": "同学A", "text": "作业：" + "很长的感想" * 60},
                {"t": "21:02", "sender": "同学B", "text": "作业: " + "另一篇感想" * 60},
                {"t": "21:03", "sender": "同学C", "text": "作业：" + "第三篇感想" * 60},
            ],
        }
        keep, digest = compact_conversation_for_llm(hw_conv)
        self.assertTrue(keep)
        self.assertIn("本人(我)在此批消息中是否已提交: 否", digest)
        self.assertLess(len(digest), 400)

    def test_fuzzy_dedup_and_json_parser(self) -> None:
        self.assertTrue(
            is_fuzzy_duplicate(
                "完成《安全通识教育》线上视频学习与章节测试",
                ["完成1学分必修课《安全通识教育》视频学习与章节测试并备考期末"],
            )
        )
        self.assertFalse(
            is_fuzzy_duplicate(
                "明天上午10点提交实验报告",
                ["今晚去一号礼堂上专业导论课"],
            )
        )
        parsed = _extract_json_object('```json\n{"tasks":[{"title":"测试待办","detail":"说明","deadline":"明天","priority":"high"}]}\n```')
        self.assertEqual(len(parsed["tasks"]), 1)
        self.assertEqual(parsed["tasks"][0]["title"], "测试待办")

    def test_run_single_cycle_commits_and_deduplicates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            store = InboxStore(db_path=tmp_dir / "inbox.db")
            wm = tmp_dir / "wm.json"
            pending = tmp_dir / "pending.json"
            pending.write_text(json.dumps({"demo_course_01@chatroom": 1000}), encoding="utf-8")

            fake_pull = {
                "ok": True,
                "sessions_checked": 10,
                "sessions_with_new": 2,
                "total_new_messages": 4,
                "existing_tasks": [],
                "new_conversations": [
                    {
                        "talker": "111@openim",
                        "name": "饮品优惠福利官广告",
                        "is_group": True,
                        "messages": [{"t": "10:00", "sender": "店员", "text": "9折优惠券"}],
                    },
                    {
                        "talker": "demo_course_01@chatroom",
                        "name": "计算机导论课程通知群",
                        "is_group": True,
                        "messages": [{"t": "16:12", "sender": "班长", "text": "@所有人 明晚7点提交实验报告"}],
                    },
                ],
            }

            calls: list[str] = []

            def fake_extractor(digest: str, existing: list[str]) -> list[dict]:
                calls.append(digest)
                return [
                    {"title": "明晚7点提交实验报告", "detail": "课程通知群通知", "deadline": "明晚19:00", "priority": "high"},
                    {"title": "明晚7点提交实验报告", "detail": "重复项应被去重", "deadline": "明晚19:00", "priority": "high"},
                ]

            cfg = {"backend": "ollama", "model": "qwen2.5vl:3b", "wechat_url": "http://127.0.0.1:5200"}
            with patch("bridge.auto_todo_worker._is_wechat_cli_fresh", return_value=(True, True)), patch(
                "bridge.auto_todo_worker.pull_new_messages_for_review", return_value=fake_pull, autospec=True
            ):
                res = run_single_cycle(
                    cfg,
                    store=store,
                    watermarks_path=wm,
                    pending_path=pending,
                    extractor_fn=fake_extractor,
                )

            self.assertTrue(res["ok"])
            self.assertEqual(len(calls), 1)  # ad conversation filtered out before LLM
            self.assertEqual(res["added_count"], 1)  # duplicate inside LLM output filtered out
            self.assertTrue(wm.is_file())  # pending watermark committed
            tasks = store.list_tasks(include_done=True)
            self.assertEqual(len(tasks), 1)
            self.assertEqual(tasks[0].title, "明晚7点提交实验报告")

    def test_completion_matching_and_auto_check_cycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            store = InboxStore(db_path=tmp_dir / "inbox.db")
            t_peer, _ = store.add_task(
                title="找小陈拿回落在实验室的充电头",
                detail="小陈昨晚说充电头落在实验室，今天带回来",
                deadline="11月27日",
                priority="normal",
                source_title="小陈",
            )
            t_other, _ = store.add_task(
                title="整理课程项目进度报告",
                detail="下周提交阶段汇总",
                deadline="12月9日",
                priority="normal",
                source_title="课程项目群",
            )

            existing = [
                {
                    "id": t_peer.id,
                    "title": t_peer.title,
                    "detail": t_peer.detail,
                    "owner": t_peer.owner,
                    "status": "todo",
                    "priority": "normal",
                    "deadline": t_peer.deadline,
                    "source_bundle_id": "",
                    "source_title": "小陈",
                },
                {
                    "id": t_other.id,
                    "title": t_other.title,
                    "detail": t_other.detail,
                    "owner": "我",
                    "status": "todo",
                    "priority": "normal",
                    "deadline": t_other.deadline,
                    "source_bundle_id": "",
                    "source_title": "课程项目群",
                },
            ]

            unrelated_conv = {
                "talker": "wxid_demo_other",
                "name": "无关好友",
                "is_group": False,
                "messages": [
                    {"t": "13:12", "sender": "无关好友", "is_self": False, "text": "今天天气真好"},
                ],
            }
            self.assertEqual(find_related_open_tasks_for_conversation(unrelated_conv, existing), [])

            # Peer chat with resolution signal MUST match t_peer
            peer_conv = {
                "talker": "wxid_demo_chen",
                "name": "小陈",
                "is_group": False,
                "messages": [
                    {"t": "14:03", "sender": "小陈", "text": "我找了找没找到充电插头，我赔付给你"},
                    {"t": "14:05", "sender": "我", "text": "那算了吧，真没事，反正也是个旧的"},
                ],
            }
            related = find_related_open_tasks_for_conversation(peer_conv, existing)
            self.assertEqual([r["id"] for r in related], [t_peer.id])

            fake_pull = {
                "ok": True,
                "sessions_checked": 5,
                "sessions_with_new": 2,
                "total_new_messages": 3,
                "existing_tasks": existing,
                "new_conversations": [unrelated_conv, peer_conv],
            }

            def fake_completion_checker(digest: str, rel: list[dict]) -> list[dict]:
                return [
                    {"id": t_peer.id, "action": "cancel", "reason": "对方未找到充电头且已回复算了不用赔付"},
                    {"id": 999999, "reason": "幻觉ID应被忽略"},
                ]

            cfg = {"backend": "ollama", "model": "qwen2.5:7b", "wechat_url": "http://127.0.0.1:5200"}
            with patch("bridge.auto_todo_worker._is_wechat_cli_fresh", return_value=(True, True)), patch(
                "bridge.auto_todo_worker.pull_new_messages_for_review", return_value=fake_pull, autospec=True
            ):
                res = run_single_cycle(
                    cfg,
                    store=store,
                    watermarks_path=tmp_dir / "wm.json",
                    pending_path=tmp_dir / "pending.json",
                    extractor_fn=lambda d, e: [],
                    completion_checker_fn=fake_completion_checker,
                )

            self.assertTrue(res["ok"])
            self.assertEqual(res["completed_count"], 0)
            self.assertEqual(res["status_changes"][0]["id"], t_peer.id)
            by_id = {t.id: t for t in store.list_tasks(include_done=True, include_archived=True)}
            self.assertEqual(by_id[t_peer.id].status, "cancelled")
            self.assertEqual(by_id[t_peer.id].detail, t_peer.detail)
            self.assertEqual(by_id[t_other.id].status, "todo")

    def test_hourly_ollama_defaults_and_custom_env_propagation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg_path = tmp_dir / "auto_worker.json"
            cfg = load_or_create_worker_config(cfg_path)
            self.assertTrue(cfg["enabled"])
            self.assertEqual(cfg["backend"], "rules")
            self.assertEqual(cfg["model"], DEFAULT_OLLAMA_MODEL)
            self.assertEqual(cfg["interval_minutes"], 60)
            self.assertEqual(cfg["quiet_hours_start"], 23)
            self.assertEqual(cfg["quiet_hours_end"], 6)
            self.assertFalse(cfg["draft_reply_enabled"])
            self.assertEqual(cfg["ollama_models_dir"], DEFAULT_OLLAMA_MODELS_DIR)
            self.assertEqual(cfg["runtime_dir"], DEFAULT_RUNTIME_DIR)

            # Verify ensure_ollama_running passes custom OLLAMA_MODELS & TMP/TEMP to subprocess.Popen
            captured_env: dict[str, str] = {}

            class _FakeResp:
                status = 200

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

            calls = {"n": 0}

            class _FakeOpener:
                def open(self, url, timeout=2):
                    calls["n"] += 1
                    if calls["n"] == 1:
                        raise OSError("not running yet")
                    return _FakeResp()

            def _fake_popen(cmd, **kwargs):
                captured_env.update(kwargs.get("env") or {})
                return object()

            custom_models_dir = str(tmp_dir / "ollama_models")
            rt_dir = tmp_dir / "patrol_rt"
            with patch("bridge.auto_todo_worker._no_proxy_opener", return_value=_FakeOpener()), patch(
                "bridge.auto_todo_worker.shutil.which", return_value=str(tmp_dir / "ollama.exe")
            ), patch("bridge.auto_todo_worker.subprocess.Popen", side_effect=_fake_popen), patch(
                "bridge.auto_todo_worker.time.sleep", return_value=None
            ):
                ok = ensure_ollama_running(
                    "http://127.0.0.1:11434",
                    wait_sec=2.0,
                    ollama_models_dir=custom_models_dir,
                    runtime_dir=str(rt_dir),
                )
            self.assertTrue(ok)
            self.assertEqual(captured_env.get("OLLAMA_MODELS"), custom_models_dir)
            self.assertEqual(captured_env.get("TMP"), str(rt_dir / "tmp"))
            self.assertEqual(captured_env.get("TEMP"), str(rt_dir / "tmp"))

    def test_quiet_hours_23_to_06_skips_patrol_and_daytime_runs(self) -> None:
        cfg = {
            "enabled": True,
            "backend": "ollama",
            "model": "qwen2.5:7b",
            "interval_minutes": 60,
            "quiet_hours_start": 23,
            "quiet_hours_end": 6,
            "draft_reply_enabled": False,
        }
        for dt in (
            datetime(2026, 11, 29, 23, 0, 0),
            datetime(2026, 11, 30, 2, 30, 0),
            datetime(2026, 11, 30, 5, 59, 0),
        ):
            in_q, reason = is_in_quiet_hours(cfg, now=dt)
            self.assertTrue(in_q, f"Expected quiet at {dt}")
            self.assertIn("23:00", reason)

            with patch("bridge.auto_todo_worker.ensure_ollama_running") as mock_ollama, patch(
                "bridge.auto_todo_worker.pull_new_messages_for_review"
            ) as mock_pull:
                res = run_single_cycle(cfg, now=dt)
            self.assertTrue(res["ok"])
            self.assertTrue(res["skipped"])
            self.assertEqual(res["skip_code"], "quiet_hours")
            self.assertFalse(res["draft_reply_enabled"])
            self.assertEqual(res["drafts_created"], 0)
            mock_ollama.assert_not_called()
            mock_pull.assert_not_called()

        for dt in (
            datetime(2026, 11, 30, 6, 0, 0),
            datetime(2026, 11, 30, 14, 15, 0),
            datetime(2026, 11, 30, 22, 59, 0),
        ):
            in_q, _ = is_in_quiet_hours(cfg, now=dt)
            self.assertFalse(in_q, f"Expected active at {dt}")

    def test_is_self_formatting_separates_self_and_other_roles(self) -> None:
        self.assertEqual(format_message_role_label({"isSelf": True, "sender": "对方昵称"}), (True, "[我]"))
        self.assertEqual(format_message_role_label({"is_self": True, "sender": "我"}), (True, "[我]"))
        self.assertEqual(format_message_role_label({"isSelf": False, "sender": "班长"}), (False, "[对方: 班长]"))

        conv = {
            "talker": "demo_course_01@chatroom",
            "name": "测试群",
            "is_group": True,
            "messages": [
                {"t": "11-29 20:01", "sender": "班长", "is_self": False, "text": "@所有人 明晚7点提交实验报告"},
                {"t": "11-29 20:05", "sender": "我", "is_self": True, "text": "收到，我明天下午先交"},
            ],
        }
        keep, digest = compact_conversation_for_llm(conv)
        self.assertTrue(keep)
        self.assertIn("[11-29 20:01] [对方: 班长]: @所有人 明晚7点提交实验报告", digest)
        self.assertIn("[11-29 20:05] [我]: 收到，我明天下午先交", digest)

        comp_digest = format_conversation_for_completion_check(conv)
        self.assertIn("[11-29 20:01] [对方: 班长]: @所有人 明晚7点提交实验报告", comp_digest)
        self.assertIn("[11-29 20:05] [我]: 收到，我明天下午先交", comp_digest)

    def test_draft_reply_disabled_done_not_reopened_and_lock_prevents_double_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            store = InboxStore(db_path=tmp_dir / "inbox.db")
            done_task, _ = store.add_task(
                title="找小张取回竞赛小车",
                detail="已完成",
                priority="high",
                source_title="小张",
            )
            store.toggle_task(done_task.id, True)

            rt_dir = tmp_dir / "patrol_rt"
            fake_pull = {
                "ok": True,
                "sessions_checked": 4,
                "sessions_with_new": 1,
                "total_new_messages": 2,
                "existing_tasks": [
                    {
                        "id": done_task.id,
                        "title": done_task.title,
                        "detail": done_task.detail,
                        "owner": done_task.owner,
                        "status": "done",
                        "priority": "high",
                        "deadline": "",
                        "source_bundle_id": "",
                        "source_title": "小张",
                    }
                ],
                "new_conversations": [
                    {
                        "talker": "123@chatroom",
                        "name": "读书社团通知群",
                        "is_group": True,
                        "messages": [
                            {
                                "t": "11-29 19:00",
                                "sender": "社团",
                                "is_self": False,
                                "text": "找小张取回竞赛小车。周二17:00举办秋季读书分享会，欢迎报名参加",
                            }
                        ],
                    }
                ],
            }

            def fake_extractor(digest: str, existing: list[str]) -> list[dict]:
                return [
                    {"title": "找小张取回竞赛小车", "detail": "另一个群的新一期任务", "deadline": "", "priority": "high"},
                    {
                        "title": "[活动通知/可选] 秋季读书分享会报名",
                        "detail": "校园活动通知",
                        "deadline": "周二 17:00",
                        "priority": "high",  # should be clamped to low
                    },
                ]

            cfg = {
                "enabled": True,
                "backend": "ollama",
                "model": "qwen2.5:7b",
                "interval_minutes": 60,
                "quiet_hours_start": 23,
                "quiet_hours_end": 6,
                "draft_reply_enabled": False,
                "runtime_dir": str(rt_dir),
                "wechat_url": "http://127.0.0.1:5200",
            }
            daytime = datetime(2026, 11, 29, 15, 0, 0)
            with patch("bridge.auto_todo_worker._is_wechat_cli_fresh", return_value=(True, True)), patch(
                "bridge.auto_todo_worker.pull_new_messages_for_review", return_value=fake_pull, autospec=True
            ):
                res = run_single_cycle(
                    cfg,
                    store=store,
                    watermarks_path=tmp_dir / "wm.json",
                    pending_path=tmp_dir / "pending.json",
                    extractor_fn=fake_extractor,
                    now=daytime,
                )

            self.assertTrue(res["ok"])
            self.assertFalse(res["draft_reply_enabled"])
            self.assertEqual(res["drafts_created"], 0)
            # Completed task "找小张取回竞赛小车" must NOT be reopened/duplicated across groups
            self.assertEqual(res["added_count"], 1)
            self.assertEqual(store.service.get(done_task.id).status, "done")
            self.assertEqual([t for t in store.list_tasks(False) if t.title == done_task.title], [])
            by_title = {t.title: t for t in store.list_tasks(include_done=True)}
            self.assertEqual(by_title["找小张取回竞赛小车"].status, "done")
            self.assertEqual(by_title["[活动通知/可选] 秋季读书分享会报名"].priority, "low")
            self.assertTrue((rt_dir / "logs" / "last_cycle_status.json").is_file())
            self.assertTrue((rt_dir / "logs" / "patrol_cycles.log").is_file())

            # Verify PatrolFileLock prevents concurrent double-run
            lock_path = rt_dir / "patrol.lock"
            with PatrolFileLock(lock_path) as holder:
                self.assertTrue(holder.acquired)
                locked_res = run_single_cycle(cfg, now=daytime, lock_path=lock_path)
                self.assertTrue(locked_res["ok"])
                self.assertTrue(locked_res["skipped"])
                self.assertEqual(locked_res["skip_code"], "locked")


if __name__ == "__main__":
    unittest.main()
