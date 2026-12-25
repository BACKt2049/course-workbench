"""Synthetic Chinese campus WeChat precision-vs-noise benchmark for rules and LLM pipelines."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from bridge import auto_todo_worker as worker, extraction, ingestion, providers, task_prompt
from bridge.paste_extract import preview_chat_extraction
from bridge.storage import InboxStore


class PrecisionAndNoiseBenchmark(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = InboxStore(self.root / "inbox.db")
        self.s = self.store.service
        with self.s.transaction() as db:
            providers.configure(db, "wechat", dict(account_key="campus-acct", mode="all"), 0)

    def _register_and_stage(
        self,
        talker: str,
        name: str,
        messages: list[dict],
        *,
        policy: dict | None = None,
    ) -> str:
        with self.s.transaction() as db:
            sid = ingestion.register(db, "wechat", "campus-acct", talker, name)
            if policy:
                ingestion.configure(db, sid, policy, 1)
            ingestion.stage(db, sid, messages)
        return sid

    def _run_llm(self, invoke):
        return extraction.run_queue(
            self.store,
            {"account_key": "campus-acct"},
            dict(backend="ollama", model="fixture", base_url="http://localhost"),
            invoke,
            None,
        )

    def _run_rules(self):
        return extraction.run_queue(
            self.store,
            {"account_key": "campus-acct"},
            dict(backend="rules", model="local-rules"),
            None,
            None,
        )

    def test_prompt_and_strong_signal_precision(self) -> None:
        prompt = task_prompt.SYSTEM_PROMPT
        self.assertIn("宁缺毋滥", prompt)
        self.assertIn("【个人约定与承诺】", prompt)
        self.assertIn("【学习/课程/工作通知】", prompt)
        self.assertIn("【可选校园活动/讲座通知】", prompt)
        self.assertNotIn("喝两大杯水", prompt)
        self.assertNotIn("日常叮嘱与自我备忘", prompt)
        self.assertNotIn("即使没写报名方式", prompt)

        banter_samples = [
            "明天下午确认一下食堂鸡排",
            "需要讨论周末去哪玩",
            "麻烦看看这个链接",
            "今天上午同步一下心情哈哈",
            "下午顺路帮室友带杯奶茶",
            "今天要求你喝水两大杯",
            "明天提醒我早点睡",
            "本周天气挺好的",
        ]
        for sample in banter_samples:
            with self.subTest(banter=sample):
                self.assertIsNone(task_prompt.STRONG_SIGNAL_RE.search(sample))

        real_samples = [
            "请大家周五18:00前提交实验报告",
            "@所有人 概率论期中考试改在26教B203",
            "本周三高等数学调课至周五14:00",
            "周二17:00在图书馆报告厅举办秋季读书分享会",
            "周六下午三点半远程帮我装软件",
        ]
        for sample in real_samples:
            with self.subTest(real=sample):
                self.assertIsNotNone(task_prompt.STRONG_SIGNAL_RE.search(sample))

    def test_zero_false_positives_on_campus_noise_in_prefilter_rules_and_paste(self) -> None:
        noise_cases = [
            # Casual banter containing time / generic action words
            ("banter_canteen", "明天下午确认一下食堂鸡排"),
            ("banter_weekend", "需要讨论周末去哪玩"),
            ("banter_link", "麻烦看看这个链接"),
            ("banter_sync", "今天上午同步一下心情"),
            ("banter_milk_tea", "下午顺路带杯奶茶吧"),
            ("banter_water", "今天要求你喝水两大杯"),
            ("banter_sleep", "明天提醒我早点睡"),
            # Pure acks / water-chat
            ("ack_combo", "哈哈收到+1"),
            ("ack_plain", "收到"),
            ("ack_ok", "ok"),
            ("ack_emoji", "[Facepalm]"),
            ("ack_slang", "蹲一个"),
            ("ack_laugh", "笑死"),
            # Completed work & cancellations
            ("done_hw", "已提交作业"),
            ("done_report", "我刚交完实验报告了"),
            ("cancel_hw", "实验报告不用交了"),
            ("cancel_meeting", "本次例会取消"),
            # Campus maintenance & lost-and-found
            ("maint_bulb", "宿舍楼走廊灯泡维修通知，明天上午施工"),
            ("maint_water", "停水通知：明早8点至12点停水检修"),
            ("lost_card", "失物招领：三教201捡到校园卡一张"),
            # Forwarded essays / ads / links
            ("forward_essay", "转发：深度好文｜如何做好时间管理 https://example.invalid/post"),
            ("forward_chat", "[聊天记录] 行业周报摘要"),
            ("ad_coupon", "限时秒杀！饮品优惠券满30减15立即购买"),
            # Others submitting homework / questions
            ("other_hw_submit", "作业：关于写作与沟通课程的个人感想，我觉得本次讨论很有启发。"),
            ("question_ddl", "请问周五要交实验报告吗？"),
            ("rumor_class", "据说下周可能调课？"),
        ]

        # 1. Pre-filter / classify must keep banter/acks/ads/forwards/self-completed out of LLM
        llm_prefilter_checked = {
            "banter_canteen", "banter_weekend", "banter_link", "banter_sync", "banter_milk_tea",
            "banter_water", "banter_sleep", "ack_combo", "ack_plain", "ack_ok", "ack_emoji",
            "ack_slang", "ack_laugh", "forward_essay", "forward_chat", "ad_coupon",
        }
        # Self-sent "已提交作业" is filtered immediately by delivery_reply in classify()
        self_done_conv = dict(
            talker="self_done@chatroom",
            name="测试群",
            is_group=True,
            policy=ingestion.validate_policy({}),
            messages=[dict(event_id="sd1", t="2026-12-11 10:00", sender="我", is_self=True, text="已提交作业")],
        )
        self.assertEqual(extraction.classify(self_done_conv)[2], "")
        for tag, text in noise_cases:
            with self.subTest(stage="prefilter_and_rules", tag=tag):
                conv = dict(
                    talker=f"{tag}@chatroom",
                    name="测试群",
                    is_group=True,
                    policy=ingestion.validate_policy({}),
                    messages=[dict(event_id=tag, t="2026-12-11 10:00", sender="同学甲", is_self=False, text=text)],
                )
                lists, _, prompt, _ = extraction.classify(conv)
                self.assertEqual(lists, [], f"{tag} should not create checklist items")
                if tag in llm_prefilter_checked:
                    self.assertEqual(prompt, "", f"{tag} should not pass LLM pre-filter")

                # 2. Rules extractor & paste preview must produce ZERO false positives
                rule_out = list(extraction.rule_items([dict(event_id=tag, t="2026-12-11 10:00", text=text)]))
                self.assertEqual(rule_out, [], f"rules FP on {tag}: {rule_out}")
                paste_out = preview_chat_extraction(f"同学甲 2026-12-11 10:00:00\n{text}")
                self.assertEqual(paste_out["items"], [], f"paste preview FP on {tag}: {paste_out['items']}")

        # 3. End-to-end rules patrol queue across all noise cases -> 0 tasks
        self._register_and_stage(
            "noise_all@chatroom",
            "综合水群",
            [
                dict(seq=i, time=f"2026-12-11 10:{i:02d}", sender="同学", is_self=False, text=text)
                for i, (_, text) in enumerate(noise_cases, 1)
            ],
        )
        res = self._run_rules()
        self.assertEqual(res["added_count"], 0, res["added_tasks"])
        self.assertEqual(self.store.list_tasks(include_done=True), [])

    def test_unheaded_self_numbered_list_blocked_while_explicit_checklists_succeed(self) -> None:
        # Unheaded self-sent numbered discussion points must NOT auto-create tasks or bypass LLM
        unheaded = "1. 观点A：先做数据清洗\n2. 观点B：再对比模型精度"
        conv_unheaded = dict(
            talker="project@chatroom",
            name="课题讨论群",
            is_group=True,
            policy=ingestion.validate_policy({}),
            messages=[dict(event_id="u1", t="2026-12-11 11:00", sender="我", is_self=True, text=unheaded)],
        )
        lists, _, prompt, _ = extraction.classify(conv_unheaded)
        self.assertEqual(lists, [])
        self.assertEqual(prompt, "")
        self.assertEqual(preview_chat_extraction(unheaded)["items"], [])

        self._register_and_stage(
            "project@chatroom",
            "课题讨论群",
            [dict(seq=1, time="2026-12-11 11:00", sender="我", is_self=True, text=unheaded)],
        )
        self.assertEqual(self._run_rules()["added_count"], 0)
        self.assertEqual(self.store.list_tasks(include_done=True), [])

        # Explicit self-checklist with header, spaced `[ ]`, AND compact `[]` checkboxes all succeed
        headed = "今日任务：\n1. 交实验报告\n2. 买打印纸"
        checkbox = "[ ] 交实验报告\n[ ] 买打印纸"
        compact_cb = "[] 交实验报告\n[] 买打印纸"
        for tag, text in (("headed", headed), ("checkbox", checkbox), ("compact_checkbox", compact_cb)):
            with self.subTest(checklist=tag):
                conv = dict(
                    talker="filehelper",
                    name="文件传输助手",
                    is_group=False,
                    policy=ingestion.validate_policy({}),
                    messages=[dict(event_id=tag, t="2026-12-11 11:05", sender="我", is_self=True, text=text)],
                )
                items, ordinary, _, _ = extraction.classify(conv)
                self.assertEqual([x["title"] for x in items], ["交实验报告", "买打印纸"])
                self.assertEqual(ordinary, [])
                keep_compact, _ = worker.compact_conversation_for_llm(conv)
                self.assertTrue(keep_compact)

        # Explicit self-checklist with >5 items is NOT truncated by the LLM burst cap
        eight_items = "今日任务：\n" + "\n".join(f"{i}. 完成实验步骤{i}" for i in range(1, 9))
        self._register_and_stage(
            "filehelper",
            "文件传输助手",
            [dict(seq=2, time="2026-12-11 11:10", sender="我", is_self=True, text=eight_items)],
        )
        res = self._run_llm(lambda _: self.fail("explicit self-checklist should not call LLM"))
        self.assertEqual(res["added_count"], 8)

    def test_private_chat_gate_blocks_banter_and_captures_one_on_one_commitment(self) -> None:
        for casual in ("今天食堂鸡排真好吃", "周末天气不错", "刚刚去操场跑了两圈"):
            with self.subTest(private_banter=casual):
                keep, _ = worker.compact_conversation_for_llm(
                    dict(
                        talker="wxid_friend_a",
                        name="室友",
                        is_group=False,
                        policy=ingestion.validate_policy({}),
                        messages=[dict(event_id="p0", t="2026-05-06 09:00", sender="室友", is_self=False, text=casual)],
                    )
                )
                self.assertFalse(keep)

        # 1-on-1 commitment: request + self acceptance
        self._register_and_stage(
            "wxid_xiaoming",
            "小明",
            [
                dict(seq=1, time="2026-05-06 09:00", sender="小明", is_self=False, text="周六下午三点半远程帮我装软件行吗？"),
                dict(seq=2, time="2026-05-06 09:01", sender="我", is_self=True, text="可以"),
            ],
        )
        prompts: list[str] = []

        def fake_llm(prompt: str):
            prompts.append(prompt)
            return [
                dict(
                    title="周六15:30远程帮小明装软件",
                    message_id="r1",
                    quote="周六下午三点半远程帮我装软件",
                    detail="已答应周六下午三点半远程协助安装软件",
                    deadline="",
                    priority="high",
                )
            ]

        res = self._run_llm(fake_llm)
        self.assertEqual(len(prompts), 1)
        self.assertIn("[我]（仅供理解上一条）: 可以", prompts[0])
        self.assertEqual(res["added_count"], 1)
        task = res["added_tasks"][0]
        self.assertEqual(task["starts_at"], "2026-05-09 15:30")
        self.assertEqual(task["priority"], "high")
        self.assertEqual(len(self.s.related(task["id"], "evidence")), 1)

    def test_high_recall_real_campus_tasks_in_rules_and_llm_modes(self) -> None:
        real_cases = [
            (
                "hw_ddl",
                "软工课程群",
                "请大家周五18:00前提交实验报告",
                dict(title="周五18:00前提交实验报告", quote="周五18:00前提交实验报告", deadline="2026-12-11 18:00", priority="high"),
            ),
            (
                "dirty_cpp",
                "数据结构群",
                "请在明天 18:00 前提交 C/C++ 实验报告",
                dict(title="提交C/C++实验报告", quote="明天 18:00 前提交 C/C++ 实验报告", deadline="2026-12-12 18:00", priority="normal"),
            ),
            (
                "dirty_tcp",
                "计算机网络群",
                "请在 12/18 前上传 TCP/IP 练习",
                dict(title="上传TCP/IP练习", quote="12/18 前上传 TCP/IP 练习", deadline="2026-12-18", priority="normal"),
            ),
            (
                "exam_notice",
                "概率论通知群",
                "@所有人 通知：周四上午9:00概率论期中考试在26教B203，请带好学生证提前15分钟签到",
                dict(title="参加概率论期中考试并带学生证", quote="周四上午9:00概率论期中考试在26教B203", deadline="", priority="high"),
            ),
            (
                "class_change",
                "高数通知群",
                "通知：本周三高等数学调课至周五下午14:00，教室26教A102",
                dict(title="高等数学调课至周五14:00", quote="本周三高等数学调课至周五下午14:00", deadline="", priority="normal"),
            ),
            (
                "optional_lecture",
                "文学院社团群",
                "周二17:00在图书馆报告厅举办秋季读书分享会，欢迎参加",
                dict(
                    title="[活动通知/可选] 秋季读书分享会",
                    quote="周二17:00在图书馆报告厅举办秋季读书分享会",
                    deadline="",
                    priority="high",  # must be clamped to low!
                ),
            ),
        ]

        # 1. Rules mode: 100% recall with verbatim evidence & low priority on optional lecture
        for i, (tag, group_name, text, _) in enumerate(real_cases, 1):
            with self.subTest(mode="rules", tag=tag):
                extracted = list(extraction.rule_items([dict(event_id=f"e{i}", t="2026-12-10 09:00", text=text)]))
                self.assertEqual(len(extracted), 1, f"rules missed {tag}: {text}")
                self.assertIn(extracted[0]["evidence"][0][1], text)
                if tag == "optional_lecture":
                    self.assertEqual(extracted[0]["priority"], "low")

        # 2. LLM mode: 100% recall through classify -> compact -> extract -> apply
        for i, (tag, group_name, text, _) in enumerate(real_cases, 1):
            self._register_and_stage(
                f"{tag}@chatroom",
                group_name,
                [dict(seq=i, time="2026-12-10 09:00", sender="老师", is_self=False, text=text)],
            )

        def fake_llm(prompt: str):
            for _, _, text, payload in real_cases:
                if text in prompt:
                    return [dict(payload, message_id="r1", detail=text)]
            return []

        res = self._run_llm(fake_llm)
        self.assertEqual(res["llm_errors"], [])
        self.assertEqual(res["added_count"], len(real_cases))
        by_title = {t.title: t for t in self.store.list_tasks(include_done=True)}
        self.assertEqual(by_title["[活动通知/可选] 秋季读书分享会"].priority, "low")
        for _, _, _, payload in real_cases:
            task = by_title[payload["title"]]
            self.assertEqual(len(self.s.related(task.id, "evidence")), 1)

    def test_global_fuzzy_dedup_and_completed_ignored_anti_reopen(self) -> None:
        # Step 1: Group A creates a real task
        self._register_and_stage(
            "group_a@chatroom",
            "数据库课程群A",
            [dict(seq=1, time="2026-12-09 10:00", sender="老师", is_self=False, text="请大家周五18:00前提交数据库实验报告")],
        )
        res1 = self._run_llm(
            lambda _: [
                dict(
                    title="周五18:00前提交数据库实验报告",
                    message_id="r1",
                    quote="周五18:00前提交数据库实验报告",
                    deadline="2026-12-11 18:00",
                    priority="high",
                )
            ]
        )
        self.assertEqual(res1["added_count"], 1)
        task_id = res1["added_tasks"][0]["id"]

        # Step 2: Same group repeats with slight phrasing difference -> deduped (0 added)
        self._register_and_stage(
            "group_a@chatroom",
            "数据库课程群A",
            [dict(seq=2, time="2026-12-10 09:00", sender="助教", is_self=False, text="提醒：周五18:00前上交数据库实验报告")],
        )
        res2 = self._run_llm(
            lambda _: [
                dict(
                    title="周五18:00前上交数据库实验报告",
                    message_id="r1",
                    quote="周五18:00前上交数据库实验报告",
                    deadline="2026-12-11 18:00",
                    priority="high",
                )
            ]
        )
        self.assertEqual((res2["added_count"], res2["pending"]), (0, 0))

        # Step 3: Cross-group paraphrase in Group B -> deduped locally WITHOUT leaking Group A title into Group B's prompt!
        self._register_and_stage(
            "group_b@chatroom",
            "班级通知群B",
            [dict(seq=1, time="2026-12-10 11:00", sender="班长", is_self=False, text="周五18:00前请大家上交数据库课程实验报告")],
        )
        group_b_prompts: list[str] = []

        def fake_group_b(prompt: str):
            group_b_prompts.append(prompt)
            return [
                dict(
                    title="周五18:00前上交数据库课程实验报告",
                    message_id="r1",
                    quote="周五18:00前请大家上交数据库课程实验报告",
                    deadline="2026-12-11 18:00",
                    priority="high",
                )
            ]

        res3 = self._run_llm(fake_group_b)
        self.assertEqual((res3["added_count"], res3["pending"]), (0, 0))
        self.assertEqual(len(group_b_prompts), 1)
        self.assertNotIn("同一会话中已有未完成事项", group_b_prompts[0])

        # Step 4: Mark task DONE -> re-mention in Group B (LLM AND rules) must NEVER reopen or duplicate!
        self.s.change(task_id, "complete")
        self.assertEqual(self.s.get(task_id).status, "done")

        self._register_and_stage(
            "group_b@chatroom",
            "班级通知群B",
            [dict(seq=2, time="2026-12-10 15:00", sender="班长", is_self=False, text="再次提醒：周五18:00前提交数据库实验报告")],
        )
        res4 = self._run_llm(
            lambda _: [
                dict(
                    title="周五18:00前提交数据库实验报告",
                    message_id="r1",
                    quote="周五18:00前提交数据库实验报告",
                    deadline="2026-12-11 18:00",
                    priority="high",
                )
            ]
        )
        self.assertEqual((res4["added_count"], res4["pending"]), (0, 0))
        self.assertEqual(self.s.get(task_id).status, "done")

        # Rules mode also respects done anti-reopen
        self._register_and_stage(
            "group_b@chatroom",
            "班级通知群B",
            [dict(seq=3, time="2026-12-10 16:00", sender="班长", is_self=False, text="请大家周五18:00前提交数据库实验报告")],
        )
        res5 = self._run_rules()
        self.assertEqual(res5["added_count"], 0)
        self.assertEqual(len(self.store.list_tasks(include_done=True)), 1)

        # Step 5: Ignored task re-mentioned must NOT be resurrected
        ignored_task, _ = self.s.create(
            title="参加周末校友座谈会",
            source_platform="wechat",
            source=("wechat", "campus-acct", "group_a@chatroom", "message", "ignored-seed"),
        )
        self.s.change(ignored_task.id, "ignore")
        self._register_and_stage(
            "group_b@chatroom",
            "班级通知群B",
            [dict(seq=4, time="2026-12-10 17:00", sender="班长", is_self=False, text="周六下午举办周末校友座谈会，欢迎报名参加")],
        )
        res6 = self._run_llm(
            lambda _: [
                dict(
                    title="参加周末校友座谈会",
                    message_id="r1",
                    quote="举办周末校友座谈会，欢迎报名参加",
                    deadline="",
                    priority="low",
                )
            ]
        )
        self.assertEqual(res6["added_count"], 0)
        self.assertEqual(self.s.get(ignored_task.id).decision, "ignored")

    def test_distinct_rounds_dates_optional_events_and_supplement_not_falsely_deduped(self) -> None:
        # 1. Distinct ordinals (第3周 vs 第4周, 实验三 vs 实验四, generic vs numbered) must NOT collide
        self.assertFalse(worker.is_fuzzy_duplicate("提交第4周实验报告", ["提交第3周实验报告"]))
        self.assertFalse(worker.is_fuzzy_duplicate("提交实验四报告", ["提交实验三报告"]))
        self.assertTrue(worker.is_fuzzy_duplicate("提交第三周实验报告", ["提交第3周实验报告"]))
        self.assertFalse(
            worker.is_fuzzy_duplicate(
                "[活动通知/可选] 音乐学院秋季音乐会",
                ["[活动通知/可选] 人工智能前沿学术讲座"],
            )
        )

        # End-to-end: generic + numbered rounds + different-date rounds all survive
        self._register_and_stage(
            "labs@chatroom",
            "实验课程群",
            [
                dict(seq=1, time="2026-12-01 09:00", sender="老师", is_self=False, text="请提交实验报告"),
                dict(seq=2, time="2026-12-01 09:05", sender="老师", is_self=False, text="请提交第3周实验报告"),
                dict(seq=3, time="2026-12-01 09:10", sender="老师", is_self=False, text="请提交第4周实验报告"),
            ],
        )
        res = self._run_llm(
            lambda _: [
                dict(title="提交实验报告", message_id="r1", quote="请提交实验报告", deadline="", priority="normal"),
                dict(title="提交第3周实验报告", message_id="r2", quote="请提交第3周实验报告", deadline="", priority="normal"),
                dict(title="提交第4周实验报告", message_id="r3", quote="请提交第4周实验报告", deadline="", priority="normal"),
            ]
        )
        self.assertEqual(res["added_count"], 3)

        # Same title on two different deadlines -> both preserved
        self._register_and_stage(
            "weekly@chatroom",
            "科研进度群",
            [
                dict(seq=1, time="2026-12-01 09:00", sender="导师", is_self=False, text="请12月5日前提交科研周进度汇总"),
                dict(seq=2, time="2026-12-08 09:00", sender="导师", is_self=False, text="请12月12日前提交科研周进度汇总"),
            ],
        )
        res_dates = self._run_llm(
            lambda prompt: [
                dict(
                    title="提交科研周进度汇总",
                    message_id="r1",
                    quote="12月5日前提交科研周进度汇总" if "12月5日" in prompt else "12月12日前提交科研周进度汇总",
                    deadline="2026-12-05" if "12月5日" in prompt else "2026-12-12",
                    priority="normal",
                )
            ]
        )
        self.assertEqual(res_dates["added_count"], 2)

        # Supplement update to an existing open task must NOT be blocked by fuzzy dedup
        lab3_id = next(t["id"] for t in res["added_tasks"] if t["title"] == "提交第3周实验报告")
        self._register_and_stage(
            "labs@chatroom",
            "实验课程群",
            [dict(seq=4, time="2026-12-02 10:00", sender="老师", is_self=False, text="补充说明：第3周实验报告需附原始数据表格")],
        )
        res_sup = self._run_llm(
            lambda _: [
                dict(
                    title="提交第3周实验报告",
                    supplement_id=lab3_id,
                    message_id="r1",
                    quote="第3周实验报告需附原始数据表格",
                    detail="需附原始数据表格",
                    deadline="",
                    priority="normal",
                )
            ]
        )
        self.assertEqual(res_sup["added_count"], 0)
        self.assertIn("需附原始数据表格", self.s.get(lab3_id).detail)
        self.assertEqual(len(self.s.related(lab3_id, "evidence")), 2)

    def test_empty_llm_respected_burst_cap_fragment_filter_and_truncation(self) -> None:
        # 1. LLM explicitly returning [] must NEVER be overridden by regex fallback
        self._register_and_stage(
            "respect_empty@chatroom",
            "通知群",
            [dict(seq=1, time="2026-12-11 10:00", sender="班长", is_self=False, text="请大家明天17:00前提交实验报告")],
        )
        res_empty = self._run_llm(lambda _: [])
        self.assertEqual((res_empty["added_count"], res_empty["pending"], res_empty["llm_errors"]), (0, 0, []))

        # 2. Low-signal fragment filter drops junk titles while keeping real task without retry loop
        self._register_and_stage(
            "frag@chatroom",
            "教务群",
            [dict(seq=1, time="2026-12-11 10:05", sender="老师", is_self=False, text="请确认并提交课程论文初稿")],
        )
        res_frag = self._run_llm(
            lambda _: [
                dict(title="确认", message_id="r1", quote="确认", deadline="", priority="normal"),
                dict(title="好", message_id="r1", quote="确认", deadline="", priority="normal"),
                dict(title="abc", message_id="r1", quote="确认", deadline="", priority="normal"),
                dict(title="提交课程论文初稿", message_id="r1", quote="提交课程论文初稿", deadline="", priority="normal"),
            ]
        )
        self.assertEqual((res_frag["added_count"], res_frag["pending"]), (1, 0))
        self.assertEqual(res_frag["added_tasks"][0]["title"], "提交课程论文初稿")

        # 3. Per-batch burst cap: at most MAX_LLM_TASKS_PER_BATCH (5) non-checklist tasks per batch
        self._register_and_stage(
            "burst@chatroom",
            "综合事务群",
            [
                dict(
                    seq=1,
                    time="2026-12-11 10:10",
                    sender="班长",
                    is_self=False,
                    text=(
                        "@所有人 请完成以下事项：提交高数作业、上传英语音频、填写奖学金表格、"
                        "打印实验手册、核对期末考场、预约实验室机位、缴纳班费、领取教材"
                    ),
                )
            ],
        )
        burst_items = [
            ("提交高数作业", "提交高数作业"),
            ("上传英语音频", "上传英语音频"),
            ("填写奖学金表格", "填写奖学金表格"),
            ("打印实验手册", "打印实验手册"),
            ("核对期末考场", "核对期末考场"),
            ("预约实验室机位", "预约实验室机位"),
            ("缴纳班费", "缴纳班费"),
            ("领取教材", "领取教材"),
        ]
        res_burst = self._run_llm(
            lambda _: [
                dict(title=t, message_id="r1", quote=q, deadline="", priority="normal") for t, q in burst_items
            ]
        )
        self.assertEqual(res_burst["added_count"], extraction.MAX_LLM_TASKS_PER_BATCH)
        self.assertEqual(res_burst["pending"], 0)

        # 4. Long forwarded essay message is truncated cleanly (~500 chars) in compact_conversation_for_llm
        long_text = "请大家周五前提交实验报告。" + ("背景阅读材料与长篇论述内容" * 120)
        keep, digest_text = worker.compact_conversation_for_llm(
            dict(
                talker="long@chatroom",
                name="课程群",
                is_group=True,
                policy=ingestion.validate_policy({}),
                messages=[dict(event_id="m_long", t="2026-12-11 10:20", sender="老师", is_self=False, text=long_text)],
            )
        )
        self.assertTrue(keep)
        self.assertIn("…", digest_text)
        self.assertLess(len(digest_text), 700)

    def test_caveats_reschedules_supplement_after_cap_and_paste_ack_preserved(self) -> None:
        # 1. Real campus notices with caveats / reschedules / tail completed notices must survive rules mode
        caveat_notices = [
            "请大家周五18:00前提交实验报告，不要迟交！",
            "请同学们明晚10点前提交电子版实验报告，不用打印纸质版",
            "请大家填写奖学金申请表，无需盖章，周五前提交",
            "【调课通知】本周三高数课推迟到周五下午3-4节，请准时参加",
            "【重要通知】实验报告截止时间延后至本周日22:00，请未交同学尽快提交",
            "明天考试不要带计算器，请带好学生证和2B铅笔",
            "请未提交实验报告的同学周五前务必提交，如果遇到系统问题联系助教",
            "请大家周五18:00前提交实验报告，已完成提交的同学忽略本条消息",
        ]
        for text in caveat_notices:
            with self.subTest(caveat=text):
                items = list(extraction.rule_items([dict(event_id="c1", t="2026-12-10 09:00", text=text)]))
                self.assertEqual(len(items), 1, f"rules dropped valid notice: {text}")
                self.assertIn(items[0]["evidence"][0][1], text)

        # Explicit checklist item with parenthetical caveat must survive
        listed = list(
            extraction.rule_items(
                [dict(event_id="c2", t="2026-12-10 09:00", text="今日任务：\n1. 交实验报告（不用打印）")],
                allow_header=True,
            )
        )
        self.assertEqual([x["title"] for x in listed], ["交实验报告（不用打印）"])

        # 2. supplement_id appearing AFTER >=5 new tasks in extract() is NOT dropped by burst cap
        self._register_and_stage(
            "sup_cap@chatroom",
            "事务群",
            [dict(seq=1, time="2026-12-10 09:00", sender="老师", is_self=False, text="请提交原有实验三报告")],
        )
        first = self._run_llm(
            lambda _: [dict(title="提交原有实验三报告", message_id="r1", quote="请提交原有实验三报告", deadline="", priority="normal")]
        )
        orig_id = first["added_tasks"][0]["id"]
        self._register_and_stage(
            "sup_cap@chatroom",
            "事务群",
            [
                dict(
                    seq=2,
                    time="2026-12-10 12:00",
                    sender="老师",
                    is_self=False,
                    text=(
                        "补充说明：原有实验三报告需附源码；另请提交高数作业、上传英语音频、"
                        "填写奖学金表格、打印实验手册、核对期末考场、预约实验室机位"
                    ),
                )
            ],
        )
        res_sup_cap = self._run_llm(
            lambda _: [
                dict(title=t, message_id="r1", quote=t, deadline="", priority="normal")
                for t in ("提交高数作业", "上传英语音频", "填写奖学金表格", "打印实验手册", "核对期末考场", "预约实验室机位")
            ]
            + [
                dict(
                    title="提交原有实验三报告",
                    supplement_id=orig_id,
                    message_id="r1",
                    quote="原有实验三报告需附源码",
                    detail="需附源码",
                    deadline="",
                    priority="normal",
                )
            ]
        )
        self.assertEqual(res_sup_cap["added_count"], extraction.MAX_LLM_TASKS_PER_BATCH)
        self.assertIn("需附源码", self.s.get(orig_id).detail)

        # 3. standalone_candidates caps multi-message QQ/WeCom batches at 5 even when policy=None
        ordinary = [dict(event_id=f"m{i}", t="2026-12-10 09:00", text=f"请提交独立作业{i}") for i in range(1, 8)]
        capped = extraction.standalone_candidates(
            lambda *_a, **_kw: {
                "tasks": [
                    dict(title=f"提交独立作业{i}", message_id=f"m{i}", quote=f"请提交独立作业{i}", deadline="", priority="normal")
                    for i in range(1, 8)
                ]
            },
            "sys",
            {},
            "body",
            [],
            ordinary,
            "body",
            None,
        )
        self.assertEqual(len(capped), extraction.MAX_LLM_TASKS_PER_BATCH)

        # 4. paste_extract preserves ACK ("可以") when paired with a non-noise request, and skips all-noise without LLM
        from bridge import paste_extract

        seen_prompts: list[str] = []

        def fake_paste_llm(settings, sys_prompt, user_prompt, **kwargs):
            seen_prompts.append(user_prompt)
            return {
                "tasks": [
                    dict(
                        title="周六15:30远程帮小明装软件",
                        message_id="0",
                        quote="周六下午三点半远程帮我装软件",
                        detail="对方请求，我已回复可以",
                        deadline="",
                        priority="high",
                    )
                ]
            }

        dialog = "小明 2026-05-06 09:00:00\n周六下午三点半远程帮我装软件行吗？\n我 2026-05-06 09:01:00\n可以"
        with self.store._connect() as db:
            preview = paste_extract.preview_paste(
                db,
                dict(raw_text=dialog, source_platform="wechat", chat_name="小明", engine="auto"),
                worker_cfg=dict(backend="ollama", model="fixture", base_url="http://localhost"),
                llm_fn=fake_paste_llm,
            )
            self.assertEqual(preview["engine_used"], "llm")
            self.assertEqual(len(seen_prompts), 1)
            self.assertIn("可以", seen_prompts[0])
            self.assertEqual(len(preview["items"]), 1)

            # Pure noise pasted text must short-circuit without calling LLM
            noise_preview = paste_extract.preview_paste(
                db,
                dict(
                    raw_text="同学甲 2026-05-06 09:00:00\n哈哈哈哈\n同学乙 2026-05-06 09:01:00\n收到",
                    source_platform="wechat",
                    chat_name="水群",
                    engine="auto",
                ),
                worker_cfg=dict(backend="ollama", model="fixture", base_url="http://localhost"),
                llm_fn=lambda *_a, **_kw: self.fail("all-noise paste must not call LLM"),
            )
            self.assertEqual(noise_preview["items"], [])


if __name__ == "__main__":
    unittest.main()
