"""Offline regression cases. Run directly for the list microbenchmark."""
from contextlib import contextmanager
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
import unittest
from unittest.mock import patch

from bridge import personal, extraction, ingestion, providers
from bridge.storage import InboxStore
from bridge.task_api import TaskAPI
from bridge.task_service import public_task


def seed_tasks(store, count):
    with store.service.transaction() as db:
        ids = [store.service.create(title=f"合成任务 {n}", db=db)[0].task_uuid for n in range(count)]
        db.executemany("INSERT INTO task_roles VALUES(?,?)", [(ids[0], "student"), (ids[0], "life")])
        db.execute("INSERT INTO handoff_dirs VALUES(?, 'life', 'demo')", (ids[0],))
        if count > 1:
            db.execute("INSERT INTO exam_reviews VALUES(?,?)", (ids[0], ids[-1]))
            db.execute("INSERT INTO handoff_dirs VALUES(?, 'club', 'demo')", (ids[-1],))
            store.service.change(ids[-1], "ignore", db=db)


def legacy(db, ids):
    return {tid: personal.details(db, tid) for tid in ids}


def measured(api, rounds=0):
    queries = []
    connect = api.store._connect

    @contextmanager
    def trace():
        with connect() as db:
            db.set_trace_callback(lambda sql: queries.append(1) if sql.lstrip().upper().startswith("SELECT") else None)
            yield db

    def get():
        return api.request("GET", "/api/v1/tasks")

    with patch.object(api.store, "_connect", trace):
        data = get()
    times = []
    for _ in range(rounds):
        start = perf_counter()
        get()
        times.append(1000 * (perf_counter() - start))
    return data, len(queries), round(median(times), 2) if times else None


class Upgrade(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = InboxStore(Path(temp.name) / "test.db")

    def test_list_projection_and_query_count(self):
        api = TaskAPI(self.store, True)
        self.assertEqual(measured(api)[0], {"tasks": []})
        seed_tasks(self.store, 1000)
        with patch.object(personal, "details_batch", legacy):
            before, count, _ = measured(api)
        after, current, _ = measured(api)
        self.assertEqual((count, current), (3001, 7))
        self.assertEqual(before, after)
        self.assertEqual(len(api.request("GET", "/api/v1/tasks?role=none")["tasks"]), 999)
        self.assertEqual(len(api.request("GET", "/api/v1/tasks?role=life&undated=1")["tasks"]), 1)
        phone, count, _ = measured(TaskAPI(self.store))
        self.assertEqual(count, 1)
        self.assertEqual(phone["tasks"], [public_task(t) for t in self.store.list_tasks(include_archived=False)])
        self.assertEqual(len(phone["tasks"]), 999)


    def test_evidence_recovery_and_isolation(self):
        msg = dict(event_id="m", t="2026-12-11 12:00", text="请提交 Ａ组，实验报告。")
        good = dict(title="提交实验报告", message_id="m", quote="提交A组实验报告")
        reasons = []
        items = extraction.normalize([good, dict(good, message_id="bad"), dict(good, quote="完全无关"),
                                      None, dict(good, deadline=[]), dict(good, priority="bad"),
                                      dict(good, message_ids=[{}]), dict(good, title="a"*501),
                                      dict(good, message_id="bad", message_ids=["m"])], [msg], reasons)
        self.assertEqual(len(reasons), 8)
        self.assertEqual([i["evidence"] for i in items], [[["m", "提交 Ａ组，实验报告"]]])
        self.assertEqual(extraction.recover_fragment("请提交小组实验报告。", "提交小组试验报告"), "提交小组实验报告")
        with self.assertRaises(ValueError):
            extraction.normalize({}, [msg])

    def test_mixed_batch_replay(self):
        with self.store.service.transaction() as db:
            providers.configure(db, "wechat", dict(account_key="test", mode="all"), 0)
            sid = ingestion.register(db, "wechat", "test", "a", "group")
            ingestion.stage(db, sid, [dict(text="请提交 Ａ组，实验报告。", seq=1, time="2026-12-11 12:00")])
            eid = db.execute("SELECT event_id FROM source_events").fetchone()[0]
        valid = dict(title="提交实验报告", quote="提交A组实验报告", message_id=eid)
        def run(items):
            return extraction.run_queue(self.store, {}, dict(model="test", backend="ollama"), lambda _: items, None)
        result = run([valid, dict(valid, message_id="bad")])
        self.assertEqual((result["added_count"], result["pending"]), (1, 0))
        with self.store.service.transaction() as db:
            self.assertIn("隔离", db.execute("SELECT output FROM extraction_runs").fetchone()[0])
            self.assertEqual(db.execute("SELECT fragment FROM evidence").fetchone()[0], "提交 Ａ组，实验报告")
            db.execute("UPDATE source_events SET state='queued',batch_id='second'")
        self.assertEqual(run([valid])["added_count"], 0)
        self.assertEqual(len(self.store.list_tasks()), 1)

    def test_prompt_scenarios_and_real_message_references(self):
        import json
        from bridge import task_prompt

        examples = [json.loads(line)["tasks"][0] for line in task_prompt.SYSTEM_PROMPT.splitlines()
                    if line.startswith("{")]
        self.assertEqual(len(examples), 3)
        for ex in examples:
            self.assertEqual(set(ex.keys()), {"title", "detail", "deadline", "priority"})
        cases = ["周六下午三点半远程帮我装软件行吗？", "请大家明天17:00前提交实验报告",
                 "周二17:00举办秋季读书分享会，欢迎扫码报名"]
        msgs = [dict(text=text, event_id=str(i)*64, t="2026-05-06 09:00", is_self=False)
                for i, text in enumerate(cases, 1)]
        msgs.insert(1, dict(text="可以", event_id="0"*64, t="2026-05-06 09:01", is_self=True))

        def model(prompt):
            self.assertIn("[我]（仅供理解上一条）: 可以", prompt)
            self.assertNotIn("1"*64, prompt)
            self.assertEqual(prompt.count("[message_id="), 3)
            return list(examples) + [
                dict(examples[0], message_id="r222"),
                dict(examples[0], message_id="r2", quote="周六下午三点半远程帮我装软件"),
            ]

        result = extraction.extract(dict(messages=msgs, name="模拟", policy=ingestion.validate_policy({})),
                                    dict(backend="ollama"), model, None, [])
        self.assertEqual(sum("隔离" in r for r in result["reasons"]), 2)
        meeting, report, optional = result["tasks"]
        self.assertEqual((meeting["starts_at"], meeting["deadline"]), ("2026-05-09 15:30", ""))
        self.assertEqual(report["deadline"], "2026-05-07 17:00")
        self.assertEqual((optional["priority"], optional["deadline"]), ("low", ""))
        for i, task in enumerate(result["tasks"], 1):
            (ref, fragment), = task["evidence"]
            self.assertEqual(ref, str(i)*64)
            self.assertIn(fragment, cases[i-1])

    def test_original_scenes_and_notices_without_signup(self):
        from bridge import task_prompt
        original = (Path(__file__).resolve().parents[1] / "docs" / "微信任务识别-3.1.1原文.txt").read_text(encoding="utf-8")
        scenes = [line for line in original.splitlines() if "【" in line]
        self.assertEqual(len(scenes), 3)
        for scene in scenes:
            self.assertIn(scene, task_prompt.SYSTEM_PROMPT)
        self.assertNotIn("有明确参与方式的", task_prompt.SYSTEM_PROMPT)
        self.assertNotIn("八点半就写20:30", task_prompt.SYSTEM_PROMPT)
        for text in ("请下载附件", "课后请回复", "志愿招募", "约饭定在老地方"):
            conv = dict(name="模拟", is_group=True, policy={},
                        messages=[dict(text=text, is_self=False, event_id="notice")])
            self.assertIn(text, extraction.classify(conv)[2])
            conv["policy"] = dict(mode="quiet")
            self.assertFalse(extraction.classify(conv)[2])

        text = "周六下午三点，图书馆一楼有文学讲座"
        msg = dict(text=text, is_self=False, event_id="notice", t="2026-05-06 09:00")
        conv = dict(name="模拟", is_group=True, policy=ingestion.validate_policy({}), messages=[msg])
        def model(prompt):
            self.assertIn(text, prompt)
            return [dict(title="[活动通知/可选] 文学讲座", priority="high", message_id="notice",
                         quote=text, detail="图书馆一楼", deadline="")]
        item, = extraction.extract(conv, dict(backend="ollama"), model, None, [])["tasks"]
        self.assertEqual((item["priority"], item["deadline"], item["starts_at"]),
                         ("low", "", "2026-05-09 15:00"))
        self.assertEqual(item["evidence"], [["notice", text]])

    def test_direct_requests_survive_without_opening_restricted_sources(self):
        def prompt(text, **policy):
            return extraction.classify(dict(messages=[dict(text=text, is_self=False, event_id="demo")],
                                            name="模拟", policy=policy))[2]
        for text in ["希望你明天下午三点前提交实验报告", "1. 打印报名表\n2. 明天交到办公室"]:
            self.assertIn(text, prompt(text))
            self.assertFalse(prompt(text, mode="list"))
            self.assertFalse(prompt(text, collection="paused", priority="focus"))
            self.assertFalse(prompt(text, collection="excluded"))
        for noise in ["希望明天天晴", "愿望：出去玩", "转发：请大家提交报告", "可以", "优惠券今天领取"]:
            self.assertFalse(prompt(noise, priority="focus"))

    def test_empty_result_flags_one_request_without_promoting_or_leaking_it(self):
        # Precision-first: when the LLM explicitly returns [], respect it instead of regex-guessing tasks.
        text = "请大家明天17:00前提交实验报告，编号模拟数据"
        for platform in ("wechat", "qq", "wecom"):
            with self.store.service.transaction() as db:
                providers.configure(db, platform, dict(account_key="fixture", mode="all"), 0)
                sid = ingestion.register(db, platform, "fixture", "group", "模拟")
                ingestion.stage(db, sid, [dict(text=text, seq=1, time="2026-12-11 12:00")])
            calls = []
            def run():
                return extraction.run_queue(self.store, {}, dict(model="test", backend="ollama"),
                                            lambda prompt: calls.append(prompt) or [], None, provider=platform)
            result = run()
            self.assertEqual(result["llm_errors"], [])
            self.assertEqual(result["added_count"], 0)
            self.assertEqual(result["pending"], 0)
            self.assertEqual(run()["added_count"], 0)
            self.assertEqual(len(calls), 1)
        self.assertEqual(self.store.list_tasks(include_done=True), [])

    def test_empty_result_never_overrides_noise_policy_history_or_invalid_output(self):
        msg = dict(text="明天记得提交实验报告", t="2026-12-11 12:00", is_self=False, event_id="m1")
        policy = ingestion.validate_policy({})
        def check(msgs, *, recent=(), raw=None, **rules):
            data = dict(name="模拟", messages=msgs, recent_titles=recent, policy=dict(policy, **rules))
            result = extraction.extract(data, dict(backend="ollama"), lambda _: raw or [], None, [])
            self.assertFalse(result["tasks"])
        for phrase in ("我记得你提交了实验报告", "请你不用提交实验报告", "记得提交过报名表",
                       "请你提交后付款返现", "他说“记得提交作业”", "请大家点击链接报名", "今天好热闹",
                       "请你先不提交实验报告", "请你提醒他提交报告", "@同学甲 请你明天提交作业"):
            check([dict(msg, text=phrase)])
        for fields in (dict(is_self=True), dict(reply_id="quoted")):
            check([dict(msg, **fields)])
        for rule in (dict(mode="list"), dict(mode="quiet"), dict(collection="paused"),
                     dict(collection="excluded"), dict(prompt="只提取会议")):
            check([msg], **rule)
        check([msg], recent=["已完成 2026-12-12 提交实验报告"])
        check([msg, dict(msg, text="这项取消", event_id="m2")])
        check([msg, dict(msg, text="我已提交实验报告", event_id="m2", is_self=True)])
        check([msg], raw=[dict(title="提交实验报告", message_id="unrelated")])
        self.assertFalse(extraction.standalone_items([], [msg]))
        self.assertFalse(extraction.standalone_items([], [msg], policy=dict(mode="quiet")))
        self.assertEqual(extraction.standalone_items([], [msg], policy=policy,
                                                     recent=["已完成 2026-12-11 提交实验报告"]), [])
        for phrase in ("今天要求你喝水两大杯", "今天请你喝三杯水"):
            self.assertEqual(extraction.missed_request([dict(msg, text=phrase)], policy), [])

    def test_model_references_are_scoped_redacted_and_stateful(self):
        s = self.store.service
        with s.transaction() as db:
            providers.configure(db, "wechat", dict(account_key="test", mode="all"), 0)
            sid = ingestion.register(db, "wechat", "test", "peer", "模拟")
            ingestion.stage(db, sid, [dict(text="明天开会", seq=1, time="2026-12-11 12:00")])
            def add(account, peer, title):
                return s.create(db=db, title=title, detail="不应出现在提炼提示中",
                                source=("wechat", account, peer, "message", title))[0]
            add("another", "peer", "别的账号")
            add("test", "elsewhere", "别的对话")
            add("test", "peer", "准备会议资料")
            done = add("test", "peer", "打印名单")
            s.change(done.id, "complete", db=db)
            edited = add("test", "peer", "个人")
            s.change(edited.id, "edit", {"title": "手工备注"}, db=db)
        calls = []
        extraction.run_queue(self.store, {}, dict(model="test", backend="ollama"),
                             lambda prompt: calls.append(prompt) or [], None)
        prompt, = calls
        self.assertIn("未完成", prompt)
        self.assertIn("准备会议资料", prompt)
        self.assertIn("已完成", prompt)
        self.assertIn("打印名单", prompt)
        for value in ("手工备注", "别的对话", "别的账号", "不应出现在提炼提示中"):
            self.assertNotIn(value, prompt)

    def test_spoken_recall_and_authorization(self):
        from bridge.lead_time import evaluate_task_lead_time
        import re
        calls = []
        def invoke(prompt):
            calls.append(prompt)
            mid = re.search(r"\[message_id=(\w+)]", prompt)[1]
            m_ver = re.search(r"第(\d+)[场份版]", prompt)
            tag = f"第{m_ver[1]}次" if m_ver else ""
            if "提交实验报告" in prompt:
                return [dict(message_id=mid, title=f"提交实验报告{tag}", quote="今天提交实验报告", deadline="")]
            if "帮我发一下资料" in prompt:
                return [dict(message_id=mid, title=f"帮对方发送课程资料{tag}", quote="今天帮我发一下资料", deadline="")]
            return [dict(message_id=mid, title=f"参加线上答疑会{tag}", quote="今晚线上答疑", deadline="")]
        for idx, platform in enumerate(("wechat", "qq", "wecom"), 1):
            with self.store.service.transaction() as db:
                entries = [
                    dict(talker="focus", policy=dict(priority="focus")),
                    dict(talker="private", chat_type="private"), dict(talker="group"), dict(talker="memo"),
                    dict(talker="paused", policy=dict(collection="paused")),
                    dict(talker="excluded", policy=dict(collection="excluded")),
                    dict(talker="quiet", policy=dict(mode="quiet", priority="focus")),
                    dict(talker="list", policy=dict(mode="list")),
                    dict(talker="noise"), dict(talker="skip", selected=False),
                ]
                providers.configure(db, platform, dict(account_key=f"user-{idx}", conversations=entries), 0)
                for entry in entries:
                    key = entry["talker"]
                    sid = ingestion.register(db, platform, f"user-{idx}", key, key)
                    if key == "noise":
                        texts = ["哈哈哈", "优惠券今天领取", "转发：请大家提交实验报告", "🍉", "明天下午确认一下食堂鸡排"]
                    elif key == "focus":
                        texts = [f"今晚线上答疑第{idx}场"]
                    elif key == "private":
                        texts = [f"今天帮我发一下资料第{idx}份行吗？"]
                    elif key == "memo":
                        texts = [f"今日任务：整理实验报告第{idx}组"]
                    elif key == "quiet":
                        texts = ["今天记得喝水"]
                    else:
                        texts = [f"请大家今天提交实验报告第{idx}版"]
                    ingestion.stage(db, sid, [dict(seq=i+1, text=text, is_self=key=="memo",
                                                   time="2026-12-11 14:00") for i, text in enumerate(texts)])
            result = extraction.run_queue(self.store, {"account_key": f"user-{idx}"}, dict(backend="ollama", model="test"),
                                          invoke, None, provider=platform)
            self.assertEqual(result["llm_errors"], [])
            self.assertEqual({t["source_title"] for t in result["added_tasks"]}, {"focus", "private", "group", "memo"})
            for task in result["added_tasks"]:
                self.assertEqual((task["scheduled_date"], task["deadline"]), ("2026-12-11", ""))
                self.assertFalse(evaluate_task_lead_time(task)["has_deadline"])
        # focus + private + group hit LLM (memo is deterministic explicit self-checklist -> 3 * 3 = 9 calls)
        self.assertEqual(len(calls), 9)
        from datetime import date
        from bridge.task_service import today_group
        with patch("bridge.task_service.date") as clock:
            clock.today.return_value = date(2026, 12, 11)
            self.assertEqual([today_group(t) for t in self.store.list_tasks()], ["今天计划"] * 12)

    def test_semantic_gate_and_shared_schema(self):
        import json
        from bridge import auto_todo_worker as worker, hybrid_worker
        from qq_todo import auto_todo_worker as qq
        from wecom_todo import auto_todo_worker as wc
        from types import SimpleNamespace
        for prompt in (qq.EXTRACT_SYSTEM_PROMPT, wc.WECOM_EXTRACT_SYSTEM_PROMPT, hybrid_worker.WECOM_EXTRACT_SYSTEM_PROMPT):
            self.assertEqual(prompt, worker.SYSTEM_PROMPT)
            for line in prompt.splitlines():
                if line.startswith("{"):
                    item = json.loads(line)["tasks"][0]
                    self.assertEqual(set(item), set(worker.TODO_JSON_SCHEMA["properties"]["tasks"]["items"]["required"]))
        for group, own, priority, text, keep in [
            (True, False, "normal", "取回雨伞", False),
            (True, False, "focus", "取回雨伞", True),
            (False, False, "normal", "取回雨伞", False),
            (False, False, "normal", "帮我取回雨伞行吗？", True),
            (True, True, "normal", "取回雨伞", False),
            (True, True, "normal", "今日任务：取回雨伞", False),  # explicit self-checklist goes to `lists`, not LLM
        ]:
            msg = SimpleNamespace(timestamp=1800000000, text=text, is_self=own, msg_id="1", sender_name="test")
            listed, _, prompt = extraction.standalone_input([msg], "group" if group else "private", "a", "demo",
                                                            {"policies": {"a": {"priority": priority}}})
            if text.startswith("今日任务："):
                self.assertEqual(len(listed), 1)
                self.assertFalse(prompt)
            else:
                self.assertEqual(bool(prompt), keep, (group, own, priority, text))
        for mode, text in (("related", "我已提交报告"), ("list", "请你提交报告"), ("quiet", "今天记得喝水")):
            keep, _ = worker.compact_conversation_for_llm(dict(
                policy=dict(mode=mode, priority="focus"), messages=[dict(text=text, is_self=True)]
            ))
            self.assertFalse(keep)
        self.assertFalse(qq.is_noise_message("喝水"))
        self.assertFalse(wc.is_wecom_noise_message("喝水"))

    def test_time_semantics(self):
        from bridge.task_time import infer_times
        def infer(text):
            return infer_times(text, "2026-12-11 10:00")
        for day, date in [("今天",11),("今日",11),("当天",11),("今晚",11),("明天",12),("后天",13),("周一",14)]:
            value = infer(day+"记得吃药")
            self.assertEqual(value["scheduled_date"], f"2026-12-{date}")
            self.assertFalse(value["deadline"])
        self.assertEqual(infer("今天八点半取快递")["decision"], "candidate")
        self.assertEqual(infer("明天下午3点开会")["starts_at"], "2026-12-12 15:00")
        self.assertEqual(infer("周一前提交报告")["deadline"], "2026-12-14")
        for text in ("今天多喝一点水", "今天前往图书馆借书", "今天早一点睡"):
            self.assertEqual(infer(text)["scheduled_date"], "2026-12-11")
            self.assertEqual(infer(text)["deadline"], "")
        self.assertEqual(infer("明天，下午 3点开会")["starts_at"], "2026-12-12 15:00")
        self.assertEqual(infer("今天下午2点，开会")["starts_at"], "2026-12-11 14:00")
        self.assertEqual(infer("星期一前提交报告")["deadline"], "2026-12-14")

    def test_conflict_veto_and_scoped_suggestions(self):
        from bridge.auto_todo_worker import is_fuzzy_duplicate
        for a,b in [("喝两杯水","喝三杯水"), ("提交报告","不用提交报告"), ("周一开会","周二开会"),
                    ("领取两份资料","领取两张资料"), ("明天领取资料","后天领取资料")]:
            self.assertFalse(is_fuzzy_duplicate(a, [b], threshold=0))
        def create(account, source, day):
            return self.store.service.create(title="提交报告", scheduled_date=day,
                    source=("wechat",account,"chat","message",source))[0]
        first = create("a","1","2026-12-11")
        create("b","2","2026-12-11")
        create("a","3","2026-12-12")
        other = create("a","4","2026-12-11")
        self.store.service.create(title="提交报告", deadline="2026-12-14",
                                  source=("wechat","a","chat","message","5"))
        self.assertEqual([r["task_uuid"] for r in self.store.service.related(first.id,"suggestions")],[other.task_uuid])

    def test_atomic_drawer_save_replay_and_conflict(self):
        from bridge.task_service import Conflict
        task = self.store.service.create(title="测试原始任务")[0]
        api, mobile = TaskAPI(self.store, True), TaskAPI(self.store)
        route = "/api/v1/tasks/" + task.task_uuid
        body = dict(title="修改任务标题", scheduled_date="2026-12-11", roles=["mentor","student"],
                    expected_revision=task.revision)
        with self.assertRaises(PermissionError):
            mobile.request("PATCH", route, body, "phone")
        with self.assertRaises(KeyError):
            mobile.request("GET", "/api/v1/sync-status")
        with self.assertRaises(ValueError):
            api.request("PATCH", route, dict(body,roles=["missing"]), "bad")
        self.assertEqual(self.store.service.get(task.id), task)
        saved = api.request("PATCH", route, body, "commit")
        self.assertEqual(saved, api.request("PATCH", route, body, "commit"))
        self.assertEqual(saved["task"]["roles"], ["mentor","student"])
        self.assertEqual(set(saved["task"]["manual_fields"].split(",")), {"title","scheduled_date"})
        with self.assertRaises(Conflict):
            api.request("PATCH",route,dict(body,roles=[]),"stale")
        self.assertEqual(api.request("GET",route)["task"],saved["task"])

    def test_invalid_only_bounded_retry(self):
        with self.store.service.transaction() as db:
            providers.configure(db, "wechat", dict(account_key="user",mode="all"), 0)
            sid=ingestion.register(db,"wechat","user","target","demo")
            ingestion.stage(db,sid,[dict(seq=1,text="请提交报告",time="2026-12-11 10:00")])
        def run():
            return extraction.run_queue(self.store,dict(account_key="user"),dict(model="fixture",backend="ollama"),
                lambda _: [dict(title="报告",message_id="missing")],None)
        self.assertEqual(run()["pending"],1)
        second=run()
        self.assertEqual((second["pending"],second["added_count"],second["llm_errors"]),(0,0,[]))
        self.assertEqual(run()["candidates_sent_to_llm"],0)
        with self.store._connect() as db:
            self.assertEqual(tuple(db.execute("SELECT state,attempts FROM extraction_runs").fetchone()),("done",2))

    def test_scoped_qq_replay_and_distinct_sources(self):
        from qq_todo.storage import TodoStore
        store=TodoStore(self.store.db_path.parent / "qq-test.db")
        for source,scope,added in [("1","a:",True),("1","a:",False),("2","a:",True),("1","b:",True)]:
            _,created=store.upsert_ai_task(title="喝两杯水",source_msg_id=source,source_scope=scope)
            self.assertEqual(created,added)
        self.assertEqual(len(store.list_tasks()),3)

    def test_standalone_spoken_dates_roundtrip(self):
        from datetime import datetime
        from unittest.mock import Mock
        from qq_todo.auto_todo_worker import QQAutoTodoWorker
        from qq_todo.storage import TodoStore
        from qq_todo.qq_source import QQMessage
        from wecom_todo.auto_todo_worker import WeComAutoTodoWorker
        from wecom_todo.wecom_source import WeComMessage
        from bridge.task_service import digest

        stamp = datetime(2026,12,11,12)
        phrases = [
            ("今天要求你喝水两大杯", "今天喝两大杯水"),
            ("明天八点半取快递", "明天八点半取快递"),
            ("明天下午三点开会", "明天下午三点开会"),
        ]

        class Reader:
            mode = "local_db"
            account_key = "fixture"
            def __init__(self, message):
                self.message = message
            def fetch_recent_messages(self, since_ts, limit):
                return [self.message(f"m{i}", "local_db", "group", "one", "demo", "1", "A",
                                     int(stamp.timestamp()), phrase)
                        for i, (phrase, _) in enumerate(phrases,1)], {}

        def model(*args, **kwargs):
            self.assertIn("message_id=m1", args[-1])
            return {"tasks":[dict(title=title, message_id=f"m{i}", quote=phrase,
                                  detail="", deadline="", priority="normal")
                             for i, (phrase, title) in enumerate(phrases,1)]}
        with self.store.service.transaction() as db, patch("bridge.providers.time.time",return_value=1):
            for platform in ("qq","wecom"):
                providers.configure(db,platform,dict(account_key=digest("fixture"),
                    conversations=[dict(talker="one",policy=dict(priority="focus"))]),0)
        standalone = self.store.db_path.parent / "qq.db"
        client = Mock(settings=dict(provider="ollama",base_url="http://localhost"))
        client.chat_json.side_effect = model
        with patch("bridge.storage.InboxStore",return_value=self.store):
            worker = QQAutoTodoWorker({},TodoStore(standalone),source_manager=Reader(QQMessage),llm_client=client)
            self.assertEqual(worker.run_once()["added_count"], 3)
            self.assertEqual(worker.run_once()["added_count"], 0)
        reopened = TodoStore(standalone)
        qq = {row["title"]: row for row in reopened.list_tasks()}
        self.assertEqual(qq[phrases[0][1]]["scheduled_date"], "2026-12-11")
        self.assertEqual(qq[phrases[1][1]]["decision"], "candidate")
        self.assertEqual(qq[phrases[2][1]]["starts_at"], "2026-12-12 15:00")
        self.assertTrue(all(not t["due_text"] and t["due_ts"] is None for t in qq.values()))
        self.assertEqual(self.store.import_from_qq_store(standalone), 3)
        self.assertEqual(self.store.import_from_qq_store(standalone), 0)
        worker = WeComAutoTodoWorker({}, source=Reader(WeComMessage), store=self.store,
                                     worker_cfg={"backend":"ollama"}, llm_fn=model)
        self.assertEqual(worker.run_once()["added_count"], 3)
        tasks = self.store.list_tasks()
        self.assertEqual(len(tasks), 6)
        for task in tasks:
            expected = qq[task.title]
            self.assertEqual((task.scheduled_date, task.starts_at, task.decision, task.deadline),
                             (expected["scheduled_date"], expected["starts_at"], expected["decision"], ""))
        for item in qq.values():
            self.assertTrue(reopened.delete_task(item["id"]))
            for key in ("scheduled_date", "starts_at", "decision"):
                self.assertEqual(reopened.get_sync_meta(f"{key}:{item['id']}"), "")

    def test_standalone_long_chats_preserve_first_request_and_acceptance(self):
        import re
        from unittest.mock import Mock
        from qq_todo.auto_todo_worker import QQAutoTodoWorker
        from qq_todo.storage import TodoStore
        from qq_todo.qq_source import QQMessage
        from wecom_todo.auto_todo_worker import WeComAutoTodoWorker
        from wecom_todo.wecom_source import WeComMessage
        from bridge.task_service import digest

        class Reader:
            mode = "local_db"
            account_key = "fixture"
            def __init__(self, message):
                self.message = message
            def fetch_recent_messages(self, since_ts, limit):
                texts = ["周六下午三点半远程帮我装软件行吗？", "可以"] + [
                    f"模拟讨论第{n}段" for n in range(35)
                ]
                rows = [self.message(f"m{i}", "local_db", "group", "one", "模拟", "sender", "甲",
                                     1800000000 + i, phrase, is_self=i == 1)
                        for i, phrase in enumerate(texts)]
                return list(reversed(rows)), {}

        calls = []
        def model(*args, **kwargs):
            body = args[-1]
            calls.append(re.findall(r"\[message_id=m(\d+)\]", body))
            if "message_id=m0]" not in body:
                return {"tasks": []}
            self.assertIn("[我]（仅供理解上一条）: 可以", body)
            return {"tasks": [dict(title="远程安装软件", quote="周六下午三点半远程帮我装软件",
                                   message_id="m0", priority="normal", deadline="", detail="")]}

        with self.store.service.transaction() as db, patch("bridge.providers.time.time", return_value=1):
            for platform in ("qq", "wecom"):
                providers.configure(db, platform, dict(account_key=digest("fixture"),
                    conversations=[dict(talker="one", policy=dict(priority="focus", batch_size=10))]), 0)
        client = Mock(settings=dict(provider="ollama", base_url="http://localhost"))
        client.chat_json.side_effect = model
        with patch("bridge.storage.InboxStore", return_value=self.store):
            qq = QQAutoTodoWorker({}, TodoStore(self.store.db_path.parent / "qq.db"),
                                  source_manager=Reader(QQMessage), llm_client=client)
            wc = WeComAutoTodoWorker({}, source=Reader(WeComMessage), store=self.store,
                                     worker_cfg={"backend": "ollama"}, llm_fn=model)
            for worker in (qq, wc):
                calls.clear()
                result = worker.run_once()
                self.assertEqual(result["llm_errors"], [])
                self.assertEqual((result["groups_evaluated"], result["added_count"]), (1, 1))
                self.assertEqual(list(map(len, calls)), [9, 10, 10, 7])
                self.assertEqual([int(i) for call in calls for i in call], [0, *range(2, 37)])
                self.assertEqual(worker.run_once()["added_count"], 0)

    def test_course_suggestions_do_not_compare_unrelated_accounts(self):
        from bridge.campus.api import suggestions

        def create(account, key, title, group="测试课程", platform="wechat"):
            return self.store.service.create(
                title=title, source_title=group, source_platform=platform,
                source=("wechat", account, "chat", "message", key)
            )[0]
        base = create("a", "1", "整理实验数据并归档", platform="course")
        similar = create("a", "2", "整理实验数据")
        create("b", "3", "整理实验数据")
        create("b", "4", base.title, "其他课程")
        item = dict(task_uuid=base.task_uuid, title=base.title, source_title="测试课程",
                    deadline="", status="todo")
        with self.store._connect() as db:
            matches = suggestions(db, [item])
        self.assertEqual([m["chat"]["task_uuid"] for m in matches],[similar.task_uuid])
        self.assertNotIn("account_key",matches[0]["chat"])

    def test_queue_rejects_unselected_before_staging_and_local_only_before_model(self):
        from unittest.mock import Mock

        msg = dict(text="今天要求你喝水两大杯", time="2026-12-11 12:00", seq=1)
        invoke = Mock(return_value=[])
        settings = dict(backend="deepseek", model="demo", base_url="https://example.invalid")
        conv = dict(talker="skip", name="demo", messages=[msg])
        with self.store.service.transaction() as db:
            providers.configure(db,"wechat",dict(account_key="a", conversations=[
                dict(talker="skip", selected=False),
                dict(talker="local", policy=dict(model="local", priority="focus")),
            ]),0)
        for pulled in (dict(new_conversations=[conv]), dict(account_key="a",new_conversations=[conv]),
                       dict(account_key="b",new_conversations=[dict(conv,account_key="a")])):
            extraction.run_queue(self.store, pulled, dict(settings,direct_import=True), invoke, None)
        with self.store.service.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM source_events").fetchone()[0],0)
            sid = ingestion.register(db,"wechat","a","local","demo")
            ingestion.stage(db,sid,[msg])
        res = extraction.run_queue(self.store, dict(account_key="a"), settings, invoke, None)
        self.assertEqual(res["llm_errors"][0]["error"],"PermissionError")
        invoke.assert_not_called()
        self.assertEqual(self.store.list_tasks(),[])

    def test_course_detail_query_count_and_mobile_projection(self):
        from bridge.campus.api import load_course_details

        task = self.store.service.create(title="课程作业", source_platform="course")[0]
        rows = [dict(task_uuid=str(i), attachments=[], artifacts=0, chat=0) for i in range(500)]
        rows.append(dict(task_uuid=task.task_uuid, attachments=[], artifacts=0, chat=0))
        with self.store.service.transaction() as db:
            db.execute("INSERT INTO attachments VALUES(?,?,?)", (task.task_uuid, "demo.txt", "demo"))
            queries = []
            db.set_trace_callback(lambda sql: queries.append(1) if sql.startswith("SELECT") else None)
            load_course_details(db, rows)
            db.set_trace_callback(None)
        self.assertEqual(len(queries), 6)
        self.assertEqual(rows[-1]["attachments"], ["demo.txt"])
        self.assertEqual(rows[0]["attachments"], [])
        for local in (False, True):
            api = TaskAPI(self.store, local)
            course = api.request("GET","/api/v1/campus/overview")["courseTasks"][0]
            self.assertEqual(set(course) & {"attachments","artifacts","chat"},
                             {"attachments","artifacts","chat"} if local else set())

    def test_outgoing_prompt_and_references_on_all_model_backends(self):
        import io
        import json
        from unittest.mock import Mock
        from bridge import auto_todo_worker as worker, llm_client, task_prompt

        phrase = "请大家明天17:00前提交实验报告"
        event = dict(text=phrase, is_self=False, sender="模拟教师", event_id="a"*64, t="2026-12-11 12:00")
        conv = dict(name="模拟班级", messages=[event], is_group=True, policy=ingestion.validate_policy({}),
                    recent_titles=["未完成 2026-12-10 打印名单"])
        url = "http://127.0.0.1:1"
        calls = []
        def respond(request, **kwargs):
            body = json.loads(request.data)
            calls.append(body)
            content = json.dumps({"tasks": [dict(title="提交实验报告", message_id="r1", quote=phrase,
                                                 detail="", priority="normal", deadline="2026-12-12 17:00")]})
            answer = {"message": {"content": content}} if "format" in body else {
                "choices": [{"message": {"content": content}}]}
            return io.BytesIO(json.dumps(answer).encode())

        opener = Mock()
        opener.open.side_effect = respond
        with (patch.object(worker, "_no_proxy_opener", return_value=opener),
              patch.object(llm_client, "_opener_for_url", return_value=opener),
              patch("urllib.request.urlopen", side_effect=respond)):
            for backend, invoke in (
                ("ollama", lambda p: worker.call_ollama_extract(p, [], ollama_url=url)),
                ("deepseek", lambda p: worker.call_deepseek_extract(p, [], api_url=url, api_key="")),
                ("local_openai", lambda p: worker.call_openai_compatible_extract(
                    p, [], settings=dict(backend="local_openai", model="offline", base_url=url))),
            ):
                with self.subTest(backend=backend):
                    task, = extraction.extract(conv, dict(backend=backend), invoke, None, [])["tasks"]
                    self.assertEqual(task["evidence"], [[event["event_id"], phrase]])
                    self.assertEqual(task["deadline"], "2026-12-12 17:00")
                    system, user = calls[-1]["messages"]
                    self.assertEqual(system, {"role": "system", "content": task_prompt.SYSTEM_PROMPT})
                    for value in ("[message_id=r1]", "打印名单", phrase):
                        self.assertIn(value, user["content"])
                    self.assertNotIn(event["event_id"], user["content"])
                    self.assertNotIn("当前无未完成", user["content"])
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0]["format"], task_prompt.TODO_JSON_SCHEMA)
        self.assertEqual(calls[0]["options"]["num_predict"], task_prompt.EXTRACTION_TOKENS)
        self.assertEqual(calls[0]["options"]["num_ctx"], task_prompt.EXTRACTION_CONTEXT)
        self.assertEqual(calls[2]["max_tokens"], task_prompt.EXTRACTION_TOKENS)


if __name__ == "__main__":
    for n in (1, 100, 1000):
        with TemporaryDirectory() as root:
            api = TaskAPI(InboxStore(Path(root) / "bench.db"), True)
            seed_tasks(api.store, n)
            with patch.object(personal, "details_batch", legacy):
                before, *old = measured(api, 11)
            after, *new = measured(api, 11)
            assert before == after
            print(n, old, new, flush=True)
