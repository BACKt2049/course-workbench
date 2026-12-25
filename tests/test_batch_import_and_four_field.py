"""Phase 2 contract tests: 4-field LLM anchoring, no silent rules fallback, batch import, and lookback aggregation."""

from __future__ import annotations

import base64
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4
from zipfile import ZipFile

from bridge import extraction, ingestion, paste_extract, providers, task_prompt, wechat_import
from bridge.storage import InboxStore
from bridge.task_api import TaskAPI
from bridge.task_workspace import TaskContextBuilder


class Phase2BatchImportAndFourFieldTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = InboxStore(self.root / "inbox.db")
        self.s = self.store.service
        self.api = TaskAPI(self.store, local=True)
        with self.s.transaction() as db:
            providers.configure(db, "wechat", dict(account_key="acct-p2", mode="all"), 0)

    def _stage_chat(self, talker: str, name: str, messages: list[dict], *, policy: dict | None = None) -> str:
        with self.s.transaction() as db:
            sid = ingestion.register(db, "wechat", "acct-p2", talker, name)
            if policy:
                ingestion.configure(db, sid, policy, 1)
            ingestion.stage(db, sid, messages)
        return sid

    def _run_queue_llm(self, invoke):
        return extraction.run_queue(
            self.store,
            {"account_key": "acct-p2"},
            dict(backend="ollama", model="fixture", base_url="http://127.0.0.1:11434"),
            invoke,
            None,
        )

    # ------------------------------------------------------------------
    # 1. 4-field LLM contract & deterministic local evidence anchoring
    # ------------------------------------------------------------------

    def test_four_field_llm_contract_anchors_deterministically_in_patrol_and_paste(self) -> None:
        self.assertEqual(
            task_prompt.TODO_JSON_SCHEMA["properties"]["tasks"]["items"]["required"],
            ["title", "detail", "deadline", "priority"],
        )
        msgs = [
            dict(seq=1, time="2026-12-10 10:00:00", sender="王老师", is_self=False,
                 text="请大家明天 18:00 前提交 C/C++ 实验报告"),
            dict(seq=2, time="2026-12-10 10:05:00", sender="张助教", is_self=False,
                 text="请在 12/18 前上传 TCP/IP 练习到课程平台"),
            dict(seq=3, time="2026-12-10 10:10:00", sender="社团通知", is_self=False,
                 text="周二17:00在图书馆报告厅举办秋季读书分享会，欢迎扫码报名"),
        ]
        sid = self._stage_chat("course_4f@chatroom", "软工课程群", msgs)
        with self.store._connect() as db:
            eids = [
                r[0]
                for r in db.execute(
                    "SELECT event_id FROM source_events WHERE source_id=? ORDER BY sent_at, rowid", (sid,)
                ).fetchall()
            ]

        # Return pure 4-field objects in reverse order (no message_id, no quote)
        def pure_four_field(_prompt: str):
            return [
                dict(title="[活动通知/可选] 秋季读书分享会报名", detail="图书馆报告厅", deadline="", priority="high"),
                dict(title="上传 TCP/IP 练习", detail="课程平台", deadline="2026-12-18", priority="normal"),
                dict(title="提交 C/C++ 实验报告", detail="明晚截止", deadline="2026-12-11 18:00", priority="high"),
            ]

        res = self._run_queue_llm(pure_four_field)
        self.assertEqual(res["llm_errors"], [])
        self.assertEqual(res["added_count"], 3)
        by_title = {t["title"]: t for t in res["added_tasks"]}

        ev_cpp = self.s.related(by_title["提交 C/C++ 实验报告"]["id"], "evidence")
        ev_tcp = self.s.related(by_title["上传 TCP/IP 练习"]["id"], "evidence")
        ev_lec = self.s.related(by_title["[活动通知/可选] 秋季读书分享会报名"]["id"], "evidence")
        self.assertEqual(ev_cpp[0]["event_id"], eids[0])
        self.assertIn("C/C++ 实验报告", ev_cpp[0]["fragment"])
        self.assertEqual(ev_tcp[0]["event_id"], eids[1])
        self.assertIn("TCP/IP 练习", ev_tcp[0]["fragment"])
        self.assertEqual(ev_lec[0]["event_id"], eids[2])
        self.assertIn("秋季读书分享会", ev_lec[0]["fragment"])
        # Optional activity priority is still clamped to low
        self.assertEqual(by_title["[活动通知/可选] 秋季读书分享会报名"]["priority"], "low")

        # Same pure 4-field contract through paste_extract preview + commit
        raw = (
            "王老师 2026-12-10 10:00:00\n请在明天 18:00 前提交操作系统论文\n"
            "张助教 2026-12-10 10:05:00\n请在 12/18 前上传编译原理代码"
        )
        with self.store._connect() as db:
            preview = paste_extract.preview_paste(
                db,
                dict(raw_text=raw, chat_name="系统课群", source_platform="wechat", engine="llm"),
                worker_cfg=dict(backend="ollama", model="fixture", base_url="http://127.0.0.1:11434"),
                llm_fn=lambda *a, **kw: {
                    "tasks": [
                        dict(title="上传编译原理代码", detail="助教通知", deadline="2026-12-18", priority="normal"),
                        dict(title="提交操作系统论文", detail="王老师通知", deadline="2026-12-11 18:00", priority="high"),
                    ]
                },
            )
        self.assertEqual(preview["engine_used"], "llm")
        self.assertEqual(len(preview["items"]), 2)
        item_map = {it["title"]: it for it in preview["items"]}
        self.assertEqual(item_map["提交操作系统论文"]["message_id"], "0")
        self.assertIn("操作系统论文", item_map["提交操作系统论文"]["quote"])
        self.assertEqual(item_map["上传编译原理代码"]["message_id"], "1")
        self.assertIn("编译原理代码", item_map["上传编译原理代码"]["quote"])

        with self.s.transaction() as db:
            committed = paste_extract.commit_chat_extraction(
                self.store, db, dict(raw_text=raw, chat_name="系统课群", source_platform="wechat", **preview)
            )
        self.assertEqual(committed["added_count"], 2)
        for task in committed["added_tasks"]:
            ev = self.s.related(task["id"], "evidence")
            self.assertEqual(len(ev), 1)
            self.assertTrue(ev[0]["fragment"])

    def test_backward_compat_strict_validation_and_supplement_anchoring(self) -> None:
        m1 = dict(event_id="e1", t="2026-12-10 09:00", sender="老师", is_self=False, text="请提交实验三报告")
        m2 = dict(event_id="e2", t="2026-12-10 11:00", sender="老师", is_self=False, text="补充说明：实验三报告需附误差分析并延到周日")

        # 1. Explicit bad message_id or fabricated quote MUST still be rejected (never silently re-anchored)
        reasons: list[str] = []
        valid_legacy = dict(title="提交实验三报告", message_id="e1", quote="请提交实验三报告", priority="normal")
        bad_id = dict(title="提交实验三报告", message_id="nonexistent", quote="请提交实验三报告", priority="normal")
        bad_quote = dict(title="提交实验三报告", message_id="e1", quote="完全捏造的不存在原文", priority="normal")
        bad_quote_only = dict(title="提交实验三报告", quote="另一段捏造原文", priority="normal")
        out = extraction.normalize([valid_legacy, bad_id, bad_quote, bad_quote_only], [m1, m2], reasons)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["evidence"], [["e1", "请提交实验三报告"]])
        self.assertEqual(len(reasons), 3)

        # 2. supplement_id without message_id anchors ONLY to a message matching SUPPLEMENT
        sup_reasons: list[str] = []
        sup_item = dict(title="提交实验三报告", supplement_id=42, detail="需附误差分析", deadline="", priority="normal")
        anchored = extraction.normalize([sup_item], [m1, m2], sup_reasons, targets={42: "提交实验三报告"})
        self.assertEqual(sup_reasons, [])
        self.assertEqual(len(anchored), 1)
        self.assertEqual(anchored[0]["evidence"][0][0], "e2")
        self.assertEqual(anchored[0]["supplement_id"], 42)

        # 3. supplement_id without message_id when NO message matches SUPPLEMENT must be quarantined
        no_sup_reasons: list[str] = []
        rejected = extraction.normalize([sup_item], [m1], no_sup_reasons, targets={42: "提交实验三报告"})
        self.assertEqual(rejected, [])
        self.assertEqual(len(no_sup_reasons), 1)
        self.assertIn("隔离", no_sup_reasons[0])

    # ------------------------------------------------------------------
    # 2. No silent rules fallback
    # ------------------------------------------------------------------

    def test_rules_patrol_skips_ordinary_chat_but_extracts_explicit_self_checklists(self) -> None:
        self._stage_chat(
            "ordinary_group@chatroom",
            "普通课程群",
            [dict(seq=1, time="2026-12-10 10:00:00", sender="老师", is_self=False, text="请明天18:00前提交实验报告")],
        )
        self._stage_chat(
            "wxid_private_peer",
            "导师私聊",
            [dict(seq=1, time="2026-12-10 10:05:00", sender="导师", is_self=False, text="周五下午三点来我办公室讨论开题")],
        )
        self._stage_chat(
            "filehelper",
            "文件传输助手",
            [
                dict(seq=1, time="2026-12-10 10:10:00", sender="我", is_self=True, text="今日任务：\n1. 提交高数作业\n2. 打印准考证"),
                dict(seq=2, time="2026-12-10 10:15:00", sender="我", is_self=True, text="[ ] 核对实验数据"),
            ],
        )
        res = extraction.run_queue(
            self.store,
            {"account_key": "acct-p2"},
            dict(backend="rules", model="local-rules"),
            None,
            None,
        )
        self.assertEqual(res["llm_errors"], [])
        self.assertEqual(res["pending"], 0)
        titles = [t["title"] for t in res["added_tasks"]]
        self.assertCountEqual(titles, ["提交高数作业", "打印准考证", "核对实验数据"])
        for task in res["added_tasks"]:
            self.assertEqual(len(self.s.related(task["id"], "evidence")), 1)

    def test_paste_and_import_never_silently_fallback_to_rules_on_llm_failure(self) -> None:
        raw = "老师 2026-12-10 10:00:00\n请在明天 18:00 前提交实验报告"
        secret_msg = "sk-secret-canary-" + uuid4().hex

        def failing_llm(*_a, **_kw):
            raise TimeoutError(secret_msg)

        # 1. paste_extract with engine="auto" + AI configured -> llm_failed, redacted reason, 0 items
        for engine in ("auto", "llm"):
            with self.subTest(target="paste", engine=engine), self.store._connect() as db:
                res = paste_extract.preview_paste(
                    db,
                    dict(raw_text=raw, chat_name="课程群", source_platform="wechat", engine=engine),
                    worker_cfg=dict(backend="deepseek", deepseek_api_key="synthetic-key"),
                    llm_fn=failing_llm,
                )
                self.assertEqual(res["engine_used"], "llm_failed")
                self.assertEqual(res["fallback_reason"], "TimeoutError")
                self.assertEqual(res["items"], [])
                self.assertNotIn(secret_msg, str(res))

        # 2. engine="llm" when AI is unconfigured (backend="rules") -> llm_failed / llm_not_configured
        with self.store._connect() as db:
            unconfigured = paste_extract.preview_paste(
                db,
                dict(raw_text=raw, chat_name="课程群", source_platform="wechat", engine="llm"),
                worker_cfg=dict(backend="rules"),
            )
        self.assertEqual(unconfigured["engine_used"], "llm_failed")
        self.assertEqual(unconfigured["fallback_reason"], "llm_not_configured")
        self.assertEqual(unconfigured["items"], [])

        # 3. wechat_import extract_preview with AI failure -> llm_failed, never rules_fallback
        txt_path = self.root / "班级群.txt"
        txt_path.write_text(raw, encoding="utf-8")
        with self.store._connect() as db:
            imp = wechat_import.import_request(
                self.store,
                db,
                dict(mode="extract_preview", path=str(txt_path), engine="auto"),
                worker_cfg=dict(backend="openai_compatible", api_base_url="https://example.invalid/v1", api_key="k", api_model="m"),
                llm_fn=failing_llm,
            )
        self.assertEqual(imp["engine_used"], "llm_failed")
        self.assertEqual(imp["fallback_reason"], "TimeoutError")
        self.assertEqual(imp["items"], [])
        self.assertNotIn(secret_msg, str(imp))

    # ------------------------------------------------------------------
    # 3. Batch import Chain A (paste_extract.py & wechat_import.py)
    # ------------------------------------------------------------------

    def test_long_export_auto_chunks_respects_cap_and_dedups_across_chunks(self) -> None:
        # Build > 15,000-char multi-day export across 4 days
        lines: list[str] = []
        base = datetime(2026, 12, 1, 9, 0, 0)
        day_specs = [
            (0, "请大家提交第1周实验报告，详情见课堂说明。"),
            (1, "提醒：请大家上交第1周实验报告，并准备第2周实验预习报告。"),
            (2, "请大家周五前提交第3周实验报告，以及核对期中考试座位表。"),
            (3, "请大家下周一前提交第4周实验报告，以及上传小组展示PPT。"),
        ]
        filler = "补充背景材料与参考章节说明，请结合课程大纲认真阅读相关知识点并做好笔记。" * 15
        for day_offset, notice in day_specs:
            t0 = base + timedelta(days=day_offset)
            for k in range(8):
                ts = (t0 + timedelta(minutes=k * 5)).strftime("%Y-%m-%d %H:%M:%S")
                body = f"{notice} {filler}" if k == 0 else f"第{day_offset + 1}天课程资料{k}：{filler}"
                lines.append(f"老师 {ts}\n{body}")
        raw_text = "\n".join(lines)
        self.assertGreater(len(raw_text), 15_000)

        seen_prompts: list[str] = []
        scripted_responses = [
            # Chunk 1 -> 1 task
            [dict(title="提交第1周实验报告", detail="第1天通知", deadline="2026-12-03", priority="high")],
            # Chunk 2 -> duplicate of task 1 + 1 new task (total 2)
            [
                dict(title="上交第1周实验报告", detail="重复提醒", deadline="2026-12-03", priority="high"),
                dict(title="准备第2周实验预习报告", detail="第2天通知", deadline="2026-12-04", priority="normal"),
            ],
            # Chunk 3 -> 2 new tasks, but per-chat cap=3 allows only 1 more (total 3, stops before chunk 4)
            [
                dict(title="提交第3周实验报告", detail="第3天通知", deadline="2026-12-05", priority="normal"),
                dict(title="核对期中考试座位表", detail="第3天通知", deadline="2026-12-05", priority="normal"),
            ],
            # Chunk 4 -> should NOT even be called once cap=3 is reached
            [dict(title="提交第4周实验报告", detail="第4天通知", deadline="2026-12-07", priority="normal")],
        ]

        def chunked_llm(_settings, _system, prompt, **_kwargs):
            idx = len(seen_prompts)
            seen_prompts.append(prompt)
            return {"tasks": scripted_responses[idx] if idx < len(scripted_responses) else []}

        with self.store._connect() as db:
            preview = paste_extract.preview_paste(
                db,
                dict(raw_text=raw_text, chat_name="长记录课程群", source_platform="wechat", engine="llm"),
                worker_cfg=dict(backend="ollama", model="fixture", base_url="http://127.0.0.1:11434"),
                llm_fn=chunked_llm,
            )

        self.assertEqual(preview["engine_used"], "llm")
        self.assertEqual(len(seen_prompts), 3)
        # Chunk 2 prompt receives Chunk 1's title for LLM-side dedup
        self.assertIn("提交第1周实验报告", seen_prompts[1])
        # Cross-chunk dedup dropped duplicate "上交第1周实验报告", and per-chat cap=3 stopped at 3 items
        self.assertEqual(
            [it["title"] for it in preview["items"]],
            ["提交第1周实验报告", "准备第2周实验预习报告", "提交第3周实验报告"],
        )

    def test_folder_batch_extract_dedup_tamper_guards_and_selective_commit(self) -> None:
        export_dir = self.root / "wechat_exports"
        export_dir.mkdir()

        # Seed existing open and done tasks in DB to verify DB dedup
        open_task, _ = self.s.create(title="提交已有未完成周报", deadline="2026-12-15")
        done_task, _ = self.s.create(title="提交已完成旧作业", deadline="2026-12-12")
        self.s.change(done_task.id, "complete")

        # File 1: .txt with 1 new task + 1 already-open DB task + 1 already-done DB task
        f1 = export_dir / "01_软工群.txt"
        f1.write_text(
            "老师 2026-12-10 09:00:00\n请12月15日前提交已有未完成周报\n"
            "老师 2026-12-10 09:05:00\n请12月12日前提交已完成旧作业\n"
            "老师 2026-12-10 09:10:00\n请12月18日前提交软件需求说明书",
            encoding="utf-8",
        )
        # File 2: .md with duplicate of File 1's task + 1 distinct task
        f2 = export_dir / "02_班委群.md"
        f2.write_text(
            "班长 2026-12-10 10:00:00\n提醒大家12月18日前上交软件需求说明书\n"
            "班长 2026-12-10 10:10:00\n请周五17:00前填写奖学金评定表",
            encoding="utf-8",
        )
        # File 3: .zip (with paired .md that MUST be skipped) containing chat + referenced doc
        f3_zip = export_dir / "03_实验课.zip"
        with ZipFile(f3_zip, "w") as zf:
            zf.writestr("聊天记录.txt", "助教 2026-12-10 11:00:00\n请按实验指南.pdf完成网络抓包实验")
            zf.writestr("实验指南.pdf", b"%PDF-fixture")
        (export_dir / "03_实验课.md").write_text("助教 2026-12-10 11:00:00\n重复的md镜像", encoding="utf-8")

        def folder_llm(_settings, _system, prompt, **_kwargs):
            body = prompt.split("最新消息", 1)[-1]
            tasks = []
            if "提交已有未完成周报" in body:
                tasks.append(dict(title="提交已有未完成周报", detail="已有", deadline="2026-12-15", priority="normal"))
            if "提交已完成旧作业" in body:
                tasks.append(dict(title="提交已完成旧作业", detail="已完成", deadline="2026-12-12", priority="normal"))
            if "软件需求说明书" in body:
                tasks.append(dict(title="提交软件需求说明书", detail="需求文档", deadline="2026-12-18", priority="high"))
            if "奖学金评定表" in body:
                tasks.append(dict(title="填写奖学金评定表", detail="班委通知", deadline="2026-12-11 17:00", priority="normal"))
            if "网络抓包实验" in body:
                tasks.append(dict(title="完成网络抓包实验", detail="参考实验指南.pdf", deadline="", priority="normal"))
            return {"tasks": tasks}

        cfg = dict(backend="ollama", model="fixture", base_url="http://127.0.0.1:11434")
        with self.store._connect() as db:
            preview = wechat_import.import_request(
                self.store,
                db,
                dict(mode="extract_preview", folder_path=str(export_dir), engine="llm"),
                worker_cfg=cfg,
                llm_fn=folder_llm,
            )

        self.assertEqual(preview["engine_used"], "llm")
        # 3 files scanned (.md paired with .zip is deduplicated)
        self.assertEqual(preview["files_scanned"], 3)
        titles = [it["title"] for it in preview["items"]]
        self.assertEqual(titles, ["提交软件需求说明书", "填写奖学金评定表", "完成网络抓包实验"])
        by_title = {it["title"]: it for it in preview["items"]}
        self.assertEqual(by_title["提交软件需求说明书"]["source_file"], "01_软工群.txt")
        self.assertEqual(by_title["填写奖学金评定表"]["source_file"], "02_班委群.md")
        self.assertEqual(by_title["完成网络抓包实验"]["source_file"], "03_实验课.zip")
        self.assertEqual(by_title["完成网络抓包实验"]["matched_attachments"], ["实验指南.pdf"])

        # Tamper guard 1: tampered folder_hash rejected
        with self.assertRaisesRegex(ValueError, "目录文件已变化"):
            with self.s.transaction() as db:
                wechat_import.import_request(
                    self.store,
                    db,
                    dict(mode="extract_commit", folder_path=str(export_dir), **{**preview, "folder_hash": "bad", "file_hash": "bad"}),
                )

        # Tamper guard 2: tampered item file_hash rejected
        tampered_items = [dict(preview["items"][0], file_hash="tampered-hash")] + preview["items"][1:]
        with self.assertRaisesRegex(ValueError, "目录文件已变化"):
            with self.s.transaction() as db:
                wechat_import.import_request(
                    self.store,
                    db,
                    dict(mode="extract_commit", folder_path=str(export_dir), **{**preview, "items": tampered_items}),
                )

        # Tamper guard 3: disk file changed after preview rejected
        orig_f2 = f2.read_text(encoding="utf-8")
        f2.write_text(orig_f2 + "\n新增一行", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "目录文件已变化"):
            with self.s.transaction() as db:
                wechat_import.import_request(
                    self.store,
                    db,
                    dict(mode="extract_commit", folder_path=str(export_dir), **preview),
                )
        f2.write_text(orig_f2, encoding="utf-8")

        # Selective commit: deselect item #2, commit items #1 and #3
        selected_items = [dict(it) for it in preview["items"]]
        selected_items[1]["selected"] = False
        with self.s.transaction() as db:
            committed = wechat_import.import_request(
                self.store,
                db,
                dict(mode="extract_commit", folder_path=str(export_dir), **{**preview, "items": selected_items}),
            )
        self.assertEqual(committed["added_count"], 2)
        self.assertEqual(committed["files_committed"], ["01_软工群.txt", "03_实验课.zip"])
        added_by_title = {t["title"]: t for t in committed["added_tasks"]}
        self.assertIn("01_软工群", added_by_title["提交软件需求说明书"]["source_title"])
        self.assertIn("03_实验课", added_by_title["完成网络抓包实验"]["source_title"])
        # ZIP attachment was materialized on task #3
        folder3 = TaskContextBuilder(self.s).folder(added_by_title["完成网络抓包实验"]["task_uuid"])
        self.assertEqual((folder3 / "attachments" / "实验指南.pdf").read_bytes(), b"%PDF-fixture")
        # DB untouched for preexisting open/done tasks
        self.assertEqual(self.s.get(open_task.id).status, "todo")
        self.assertEqual(self.s.get(done_task.id).status, "done")

    def test_role_labeling_with_self_name_and_ack_attachment(self) -> None:
        raw = (
            "小明 2026-05-06 09:00:00\n周六下午三点半远程帮我装软件行吗？\n"
            "张三 2026-05-06 09:01:00\n可以\n"
            "小明 2026-05-06 09:02:00\n谢谢啦，到时候我提前把安装包发你"
        )
        prompts: list[str] = []

        def fake_llm(_settings, _system, prompt, **_kwargs):
            prompts.append(prompt)
            return {
                "tasks": [
                    dict(
                        title="周六15:30远程帮小明装软件",
                        detail="对方请求，我已答应",
                        deadline="",
                        priority="high",
                    )
                ]
            }

        with self.store._connect() as db:
            preview = paste_extract.preview_paste(
                db,
                dict(raw_text=raw, chat_name="小明", source_platform="wechat", engine="llm", self_name="张三"),
                worker_cfg=dict(backend="ollama", model="fixture", base_url="http://127.0.0.1:11434"),
                llm_fn=fake_llm,
            )
        self.assertEqual(preview["engine_used"], "llm")
        self.assertEqual(len(prompts), 1)
        self.assertIn("[对方: 小明]: 周六下午三点半远程帮我装软件行吗？", prompts[0])
        self.assertIn("[我]（仅供理解上一条）: 可以", prompts[0])
        self.assertNotIn("[对方: 张三]", prompts[0])
        self.assertEqual(len(preview["items"]), 1)
        self.assertEqual(preview["items"][0]["message_id"], "0")

    def test_zip_attachment_non_broadcast_and_explicit_matching(self) -> None:
        # 1. Multi-task ZIP: only explicitly mentioned doc/named-image attach to matching task;
        # unrelated generic images & unmentioned docs are NOT broadcast.
        zip_multi = self.root / "多任务导出.zip"
        chat_multi = (
            "王老师 2026-12-10 09:00:00\n请按实验报告模板.docx撰写报告，考场见考场分布图.png\n"
            "张助教 2026-12-10 09:30:00\n请在周五18:00前提交口语练习音频"
        )
        with ZipFile(zip_multi, "w") as zf:
            zf.writestr("聊天记录.txt", chat_multi)
            zf.writestr("实验报告模板.docx", b"docx-bytes")
            zf.writestr("考场分布图.png", b"png-map-bytes")
            zf.writestr("IMG_001.png", b"random-sticker")
            zf.writestr("mmexport123456.jpg", b"random-meme")
            zf.writestr("无关通知.pdf", b"unrelated-pdf")

        upload = dict(name=zip_multi.name, content=base64.b64encode(zip_multi.read_bytes()).decode())
        cfg = dict(backend="ollama", model="fixture", base_url="http://127.0.0.1:11434")

        def two_task_llm(*_a, **_kw):
            return {
                "tasks": [
                    dict(title="撰写实验报告", detail="按模板撰写", deadline="", priority="normal"),
                    dict(title="提交口语练习音频", detail="周五截止", deadline="2026-12-11 18:00", priority="normal"),
                ]
            }

        with self.store._connect() as db:
            preview = wechat_import.import_request(
                self.store, db, dict(mode="extract_preview", engine="llm", **upload),
                worker_cfg=cfg, llm_fn=two_task_llm,
            )
        p_by_title = {it["title"]: it for it in preview["items"]}
        self.assertCountEqual(p_by_title["撰写实验报告"]["matched_attachments"], ["实验报告模板.docx", "考场分布图.png"])
        self.assertEqual(p_by_title["提交口语练习音频"]["matched_attachments"], [])

        with self.s.transaction() as db:
            res = wechat_import.import_request(
                self.store, db, dict(mode="extract_commit", **upload, **preview),
            )
        self.assertEqual(res["added_count"], 2)
        t_by_title = {t["title"]: t for t in res["added_tasks"]}
        att_report = {a["name"] for a in self.s.related(t_by_title["撰写实验报告"]["id"], "attachments")}
        att_audio = {a["name"] for a in self.s.related(t_by_title["提交口语练习音频"]["id"], "attachments")}
        self.assertEqual(att_report, {"实验报告模板.docx", "考场分布图.png"})
        self.assertEqual(att_audio, set())

        # 2. Single-task + single-document ZIP attaches that single doc even without filename mention,
        # while still ignoring generic sticker image.
        zip_single = self.root / "单任务单文档.zip"
        with ZipFile(zip_single, "w") as zf:
            zf.writestr("聊天记录.txt", "老师 2026-12-10 10:00:00\n请明晚前填写附件表格并提交")
            zf.writestr("登记表.pdf", b"single-doc")
            zf.writestr("IMG_999.png", b"sticker")
        upload_s = dict(name=zip_single.name, content=base64.b64encode(zip_single.read_bytes()).decode())
        with self.store._connect() as db:
            prev_s = wechat_import.import_request(
                self.store,
                db,
                dict(mode="extract_preview", engine="llm", **upload_s),
                worker_cfg=cfg,
                llm_fn=lambda *a, **kw: {"tasks": [dict(title="填写附件登记表", detail="明晚前", deadline="", priority="normal")]},
            )
        self.assertEqual(prev_s["items"][0]["matched_attachments"], ["登记表.pdf"])

    def test_privacy_local_only_titles_never_leak_into_cloud_llm_dedup_prompt(self) -> None:
        secret_title = "机密本地课题申报书"
        public_title = "提交普通公共选修课作业"

        # Seed a local-only source + task bound via evidence
        local_sid = self._stage_chat(
            "secret_local@chatroom",
            "本地绝密群",
            [dict(seq=1, time="2026-12-10 09:00:00", sender="导师", is_self=False, text="请提交机密本地课题申报书")],
            policy={"model": "local"},
        )
        with self.s.transaction() as db:
            local_eid = db.execute("SELECT event_id FROM source_events WHERE source_id=?", (local_sid,)).fetchone()[0]
            local_task, _ = self.s.create(db=db, title=secret_title, decision="accepted")
            extraction.bind(db, local_task, [(local_eid, "请提交机密本地课题申报书")], local_sid)
            self.s.create(db=db, title=public_title, decision="accepted")

        # Cloud backend prompt MUST exclude local-only task title while keeping public title
        cloud_prompts: list[str] = []
        raw = "老师 2026-12-10 14:00:00\n请大家周五前提交课程实验报告"
        with self.store._connect() as db:
            paste_extract.preview_paste(
                db,
                dict(raw_text=raw, chat_name="公共课群", source_platform="wechat", engine="llm"),
                worker_cfg=dict(backend="deepseek", deepseek_api_key="synthetic-key"),
                llm_fn=lambda _s, _sys, p, **_kw: cloud_prompts.append(p) or {"tasks": []},
            )
        self.assertEqual(len(cloud_prompts), 1)
        self.assertNotIn(secret_title, cloud_prompts[0])
        self.assertIn(public_title, cloud_prompts[0])

        # Local Ollama backend IS permitted to see local-only task title for dedup
        local_prompts: list[str] = []
        with self.store._connect() as db:
            paste_extract.preview_paste(
                db,
                dict(raw_text=raw, chat_name="公共课群", source_platform="wechat", engine="llm"),
                worker_cfg=dict(backend="ollama", model="fixture", base_url="http://127.0.0.1:11434"),
                llm_fn=lambda _s, _sys, p, **_kw: local_prompts.append(p) or {"tasks": []},
            )
        self.assertEqual(len(local_prompts), 1)
        self.assertIn(secret_title, local_prompts[0])
        self.assertIn(public_title, local_prompts[0])

    # ------------------------------------------------------------------
    # 4. Batch history lookback Chain B (extraction.py & ingestion.py)
    # ------------------------------------------------------------------

    def test_four_hour_cluster_aggregation_and_midnight_split(self) -> None:
        self.assertEqual(extraction.SILENCE_GAP_SECONDS, 14400)
        self.assertEqual(ingestion.DEFAULTS["batch_size"], 40)

        # 1. Messages 20 minutes apart stay in ONE batch (follow-up "已取消"/"我已交" stays with request)
        self._stage_chat(
            "cluster_20m@chatroom",
            "项目讨论群",
            [
                dict(seq=1, time="2026-12-10 10:00:00", sender="老师", is_self=False, text="请提交实验报告"),
                dict(seq=2, time="2026-12-10 10:20:00", sender="老师", is_self=False, text="刚才的实验报告已取消，不用交了"),
            ],
        )
        prompts: list[str] = []
        self._run_queue_llm(lambda p: prompts.append(p) or [])
        self.assertEqual(len(prompts), 1)
        self.assertIn("请提交实验报告", prompts[0])
        self.assertIn("已取消", prompts[0])

        # 2. Exact boundary: 14399s stays together; 14400s splits cleanly
        base = datetime(2026, 12, 10, 8, 0, 0)
        for gap, expected_groups in ((14399, [2]), (14400, [1, 1])):
            rows = [
                dict(t=base.isoformat(), text="A"),
                dict(t=(base + timedelta(seconds=gap)).isoformat(), text="B"),
            ]
            groups = list(extraction._bounded(rows, 40, lambda m: m["text"]))
            self.assertEqual([len(g) for g in groups], expected_groups, gap)

        # 3. Cross-midnight split even when only 20 minutes apart (23:50 -> 00:10 next day)
        midnight_rows = [
            dict(t="2026-12-10 23:50:00", text="昨夜消息"),
            dict(t="2026-12-11 00:10:00", text="今晨消息"),
        ]
        groups = list(extraction._bounded(midnight_rows, 40, lambda m: m["text"]))
        self.assertEqual([len(g) for g in groups], [1, 1])

    def test_per_conversation_cycle_cap_across_multiday_lookback_without_starving_checklist_or_supplement(self) -> None:
        self.assertEqual(extraction.MAX_LLM_TASKS_PER_CONVERSATION, 3)

        # Seed 1 pre-existing open task in this conversation for supplement_id verification
        sid = self._stage_chat(
            "lookback_7d@chatroom",
            "7天回看课程群",
            [dict(seq=1, time="2026-12-01 09:00:00", sender="老师", is_self=False, text="请提交原有期中论文")],
        )
        seed_res = self._run_queue_llm(
            lambda _: [dict(title="提交原有期中论文", detail="初版要求", deadline="2026-12-20", priority="normal")]
        )
        orig_id = seed_res["added_tasks"][0]["id"]

        # Stage 3 separate days (3 distinct batches) in the same conversation:
        # Day 1 -> 2 LLM tasks
        # Day 2 -> 2 LLM tasks (cap of 3 reached after 1st!)
        # Day 3 -> 2 LLM tasks (must be capped to 0) + 1 supplement_id update (must still apply!)
        #          + 1 explicit self-checklist with 2 items (must NOT be starved!)
        with self.s.transaction() as db:
            ingestion.stage(
                db,
                sid,
                [
                    dict(seq=10, time="2026-12-03 10:00:00", sender="老师", is_self=False,
                         text="请提交实验一报告和实验二报告"),
                    dict(seq=20, time="2026-12-05 10:00:00", sender="老师", is_self=False,
                         text="请提交实验三报告和实验四报告"),
                    dict(seq=30, time="2026-12-07 10:00:00", sender="老师", is_self=False,
                         text="补充说明：原有期中论文需附参考文献；另请提交实验五报告和实验六报告"),
                    dict(seq=31, time="2026-12-07 10:05:00", sender="我", is_self=True,
                         text="今日任务：\n1. 买打印纸\n2. 整理书桌"),
                ],
            )

        def multiday_llm(prompt: str):
            body = prompt.split("最新消息", 1)[-1]
            if "实验一报告" in body:
                return [
                    dict(title="提交实验一报告", detail="D1", deadline="", priority="normal"),
                    dict(title="提交实验二报告", detail="D1", deadline="", priority="normal"),
                ]
            if "实验三报告" in body:
                return [
                    dict(title="提交实验三报告", detail="D2", deadline="", priority="normal"),
                    dict(title="提交实验四报告", detail="D2", deadline="", priority="normal"),
                ]
            if "实验五报告" in body:
                return [
                    dict(title="提交实验五报告", detail="D3", deadline="", priority="normal"),
                    dict(title="提交实验六报告", detail="D3", deadline="", priority="normal"),
                    dict(
                        title="提交原有期中论文",
                        supplement_id=orig_id,
                        detail="需附参考文献",
                        deadline="",
                        priority="normal",
                    ),
                ]
            return []

        res = self._run_queue_llm(multiday_llm)
        self.assertEqual(res["llm_errors"], [])
        self.assertEqual(res["pending"], 0)
        added_titles = [t["title"] for t in res["added_tasks"]]

        # Exactly 3 non-checklist LLM tasks across all 3 days + 2 explicit self-checklist items = 5 total
        llm_titles = [t for t in added_titles if t.startswith("提交实验")]
        checklist_titles = [t for t in added_titles if t in ("买打印纸", "整理书桌")]
        self.assertEqual(llm_titles, ["提交实验一报告", "提交实验二报告", "提交实验三报告"])
        self.assertCountEqual(checklist_titles, ["买打印纸", "整理书桌"])

        # Supplement update on Day 3 still applied despite LLM new-task cap being exhausted!
        updated_orig = self.s.get(orig_id)
        self.assertIn("需附参考文献", updated_orig.detail)
        self.assertEqual(len(self.s.related(orig_id, "evidence")), 2)

    def test_adversarial_seam_counterexamples(self) -> None:
        # 1. Zero-overlap hallucination in 4-field mode is quarantined (single-msg AND multi-msg)
        m_phys = dict(event_id="p1", t="2026-12-10 09:00", sender="王老师", is_self=False, text="请周五18:00前提交物理实验报告")
        m_meet = dict(event_id="p2", t="2026-12-10 09:05", sender="导师", is_self=False, text="明天下午两点在实验楼开组会")
        hallucinated = dict(title="给妈妈买生日蛋糕", detail="蛋糕店自提", deadline="", priority="normal")
        for batch in ([m_phys], [m_phys, m_meet]):
            reasons: list[str] = []
            out = extraction.normalize([hallucinated], batch, reasons)
            self.assertEqual(out, [])
            self.assertEqual(len(reasons), 1)
            self.assertIn("无法匹配对应原消息", reasons[0])

        # 2. Multi-message export containing a `计划：` or `[ ]` line is NOT hijacked into rules when AI is configured
        multi_with_plan = (
            "同学甲 2026-12-10 09:00:00\n计划：先看教材第一章\n"
            "王老师 2026-12-10 09:05:00\n请大家周五18:00前提交操作系统实验报告"
        )
        llm_calls: list[str] = []
        cfg = dict(backend="ollama", model="fixture", base_url="http://127.0.0.1:11434")
        for engine in ("auto", "llm"):
            llm_calls.clear()
            with self.store._connect() as db:
                prev = paste_extract.preview_paste(
                    db,
                    dict(raw_text=multi_with_plan, chat_name="系统群", source_platform="wechat", engine=engine),
                    worker_cfg=cfg,
                    llm_fn=lambda _s, _sys, p, **_kw: llm_calls.append(p)
                    or {"tasks": [dict(title="提交操作系统实验报告", detail="王老师", deadline="2026-12-11 18:00", priority="high")]},
                )
            self.assertEqual(prev["engine_used"], "llm")
            self.assertEqual(len(llm_calls), 1)
            self.assertEqual([it["title"] for it in prev["items"]], ["提交操作系统实验报告"])

        # Explicit backend="rules" MUST NOT invoke an injected llm_fn
        with self.store._connect() as db:
            rules_prev = paste_extract.preview_paste(
                db,
                dict(raw_text=multi_with_plan, chat_name="系统群", source_platform="wechat", engine="auto"),
                worker_cfg=dict(backend="rules"),
                llm_fn=lambda *_a, **_kw: self.fail("backend=rules must not call llm_fn"),
            )
        self.assertEqual(rules_prev["engine_used"], "rules")

        # 3. Multi-task ZIP with 1 unmentioned doc: unchecking 1 of 2 items must NOT attach single_doc on commit
        zip_path = self.root / "双任务去勾.zip"
        with ZipFile(zip_path, "w") as zf:
            zf.writestr(
                "聊天记录.txt",
                "老师 2026-12-10 09:00:00\n请明天前提交高数习题\n助教 2026-12-10 09:10:00\n请周五前上传英语音频",
            )
            zf.writestr("未提及表格.pdf", b"pdf-bytes")
        upload = dict(name=zip_path.name, content=base64.b64encode(zip_path.read_bytes()).decode())
        with self.store._connect() as db:
            z_prev = wechat_import.import_request(
                self.store,
                db,
                dict(mode="extract_preview", engine="llm", **upload),
                worker_cfg=cfg,
                llm_fn=lambda *_a, **_kw: {
                    "tasks": [
                        dict(title="提交高数习题", detail="明天", deadline="2026-12-11", priority="normal"),
                        dict(title="上传英语音频", detail="周五", deadline="2026-12-11", priority="normal"),
                    ]
                },
            )
        self.assertEqual(z_prev["preview_count"], 2)
        self.assertEqual(z_prev["items"][0]["matched_attachments"], [])
        self.assertEqual(z_prev["items"][1]["matched_attachments"], [])
        selected_one = [dict(z_prev["items"][0], selected=True), dict(z_prev["items"][1], selected=False)]
        with self.s.transaction() as db:
            z_commit = wechat_import.import_request(
                self.store,
                db,
                dict(mode="extract_commit", **upload, **{**z_prev, "items": selected_one}),
            )
        self.assertEqual(z_commit["added_count"], 1)
        self.assertEqual(self.s.related(z_commit["added_tasks"][0]["id"], "attachments"), [])

        # 4. Folder preview surfaces partial llm_failed_count & fallback_reason when 1 file fails and 1 succeeds
        partial_dir = self.root / "partial_folder"
        partial_dir.mkdir()
        (partial_dir / "01_正常群.txt").write_text("老师 2026-12-10 09:00:00\n请周五前提交编译实验", encoding="utf-8")
        (partial_dir / "02_失败群.txt").write_text("老师 2026-12-10 10:00:00\n请周五前提交网络实验", encoding="utf-8")

        def partial_llm(_s, _sys, prompt, **_kw):
            if "网络实验" in prompt:
                raise TimeoutError("synthetic-partial-timeout")
            return {"tasks": [dict(title="提交编译实验", detail="周五", deadline="2026-12-11", priority="normal")]}

        with self.store._connect() as db:
            p_prev = wechat_import.import_request(
                self.store,
                db,
                dict(mode="extract_preview", folder_path=str(partial_dir), engine="llm"),
                worker_cfg=cfg,
                llm_fn=partial_llm,
            )
        self.assertEqual(p_prev["engine_used"], "llm")
        self.assertEqual(p_prev["llm_failed_count"], 1)
        self.assertEqual(p_prev["fallback_reason"], "TimeoutError")
        self.assertEqual([it["title"] for it in p_prev["items"]], ["提交编译实验"])

        # 5. Local-only source privacy persists via task_sources even after evidence rows expire
        expired_secret = "过期证据后的绝密课题任务"
        with self.s.transaction() as db:
            sid = ingestion.register(db, "wechat", "acct-p2", "expired_local@chatroom", "绝密本地群")
            ingestion.configure(db, sid, {"model": "local"}, 1)
            self.s.create(
                db=db,
                title=expired_secret,
                decision="accepted",
                source_platform="wechat",
                source=("wechat", "acct-p2", "expired_local@chatroom", "message", "expired-ev-key"),
            )
        cloud_prompts: list[str] = []
        with self.store._connect() as db:
            paste_extract.preview_paste(
                db,
                dict(raw_text="老师 2026-12-10 14:00:00\n请周五前提交公开作业", chat_name="公开群", engine="llm"),
                worker_cfg=dict(backend="deepseek", deepseek_api_key="synthetic-key"),
                llm_fn=lambda _s, _sys, p, **_kw: cloud_prompts.append(p) or {"tasks": []},
            )
        self.assertEqual(len(cloud_prompts), 1)
        self.assertNotIn(expired_secret, cloud_prompts[0])


if __name__ == "__main__":
    unittest.main()
