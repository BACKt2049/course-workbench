"""Unit tests for Unified Lead-Time Advance Alert & Deadline Intelligence Engine."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from bridge.auto_todo_worker import (
    DEFAULT_INTERVAL_MINUTES,
    DEFAULT_OLLAMA_MODEL,
    SYSTEM_PROMPT,
    load_or_create_worker_config,
)
from bridge.lead_time import (
    build_advance_alerts,
    classify_lead_days,
    evaluate_task_lead_time,
    parse_deadline_datetime,
    sort_tasks_with_lead_time,
)
from bridge.storage import InboxStore


class LeadTimeEngineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 12, 2, 0, 6, 0)

    def test_lead_days_classification_7_3_1(self) -> None:
        self.assertEqual(classify_lead_days(title="申请冬季科创冬令营", has_deadline=True), (7, "competition"))
        self.assertEqual(classify_lead_days(title="提交课程调研报告纸质版", has_deadline=True), (7, "competition"))
        self.assertEqual(classify_lead_days(title="提交全国算法大赛参赛作品", has_deadline=True), (7, "competition"))
        self.assertEqual(classify_lead_days(title="参加大学英语四级（CET-4）笔试", has_deadline=True), (3, "registration"))
        self.assertEqual(classify_lead_days(title="确认云服务器续费账单", has_deadline=True), (3, "registration"))
        self.assertEqual(classify_lead_days(title="参加社团招新面试", has_deadline=True), (3, "registration"))
        self.assertEqual(classify_lead_days(title="参加周五社团常规排练", has_deadline=True), (1, "standard"))
        self.assertEqual(classify_lead_days(title="无截止时间事项", has_deadline=False), (0, "none"))

    def test_exact_hour_minute_expiration_and_time_ranges(self) -> None:
        sample = {
            "id": 74,
            "title": "[竞赛/活动] 提交秋季编程黑客松作品",
            "deadline": "2026-11-30 18:00",
            "status": "todo",
            "priority": "low",
        }
        lt_before = evaluate_task_lead_time(sample, now=datetime(2026, 11, 30, 17, 59, 0))
        self.assertFalse(lt_before["is_expired"])
        self.assertTrue(lt_before["is_in_advance_window"])
        self.assertIn("今天截止", lt_before["advance_badge"])

        lt_after = evaluate_task_lead_time(sample, now=datetime(2026, 11, 30, 18, 1, 0))
        self.assertTrue(lt_after["is_expired"])
        self.assertFalse(lt_after["is_in_advance_window"])
        self.assertEqual(lt_after["advance_badge"], "⛔ 已截止")

        lt_dec2 = evaluate_task_lead_time(sample, now=self.now)
        self.assertTrue(lt_dec2["is_expired"])
        self.assertEqual(lt_dec2["deadline_display"], "2026-11-30 18:00")
        self.assertEqual(lt_dec2["advance_badge"], "⛔ 已截止")

        # Explicit HH:MM-HH:MM range stays active until end time (16:00)
        d, dl_dt, exp_dt, tm = parse_deadline_datetime(
            due_text="2026-12-02 14:00-16:00",
            now=self.now,
        )
        self.assertEqual(d.isoformat(), "2026-12-02")
        self.assertEqual(tm, "14:00")
        self.assertEqual(dl_dt, datetime(2026, 12, 2, 14, 0, 0))
        self.assertEqual(exp_dt, datetime(2026, 12, 2, 16, 0, 0))

    def test_advance_window_promotion_and_completed_at_bottom_sort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = InboxStore(db_path=Path(tmp) / "inbox.db")
            t_far, _ = store.add_task(title="参加《程序设计》期末上机考试", deadline="12月27日 14:00-16:00", priority="high")
            t_exp, _ = store.add_task(title="提交秋季编程大赛初赛作品", deadline="2026-11-30 18:00", priority="high")
            t_1208, _ = store.add_task(title="提交开源创新大赛决赛作品", deadline="2026-12-08 17:00", priority="normal")
            t_1207, _ = store.add_task(title="打印课程调研报告纸质版", deadline="12月7日（周一）", priority="high")
            t_1205, _ = store.add_task(title="投递科创冬令营申请材料", deadline="2026-12-05", priority="normal")
            t_today, _ = store.add_task(title="参加学生社团面试", deadline="12月2日-3日", priority="normal")
            t_done, _ = store.add_task(title="已完成历史任务", deadline="2026-12-03", priority="high")
            store.toggle_task(t_done.id, True)

            for task, expected_days in ((t_1205, 3), (t_1207, 5), (t_1208, 6)):
                lt = evaluate_task_lead_time(task, now=self.now)
                self.assertTrue(lt["is_in_advance_window"], f"{task.title} should be in 7-day advance window")
                self.assertEqual(lt["lead_days"], 7)
                self.assertEqual(lt["days_left"], expected_days)
                self.assertIn("提前预警", lt["advance_badge"])

            lt_far = evaluate_task_lead_time(t_far, now=self.now)
            self.assertFalse(lt_far["is_in_advance_window"])
            self.assertEqual(lt_far["lead_days"], 3)

            ordered = sort_tasks_with_lead_time(store.list_tasks(include_done=True), now=self.now)
            ordered_ids = [t.id for t in ordered]
            # Bucket order: today -> advance window (12-05, 12-07, 12-08) -> future (12-27) -> expired (11-30) -> done
            self.assertEqual(
                ordered_ids,
                [t_today.id, t_1205.id, t_1207.id, t_1208.id, t_far.id, t_exp.id, t_done.id],
            )

            enriched = [
                {
                    "id": t.id,
                    "title": t.title,
                    "status": t.status,
                    "priority": t.priority,
                    "lead_time": evaluate_task_lead_time(t, now=self.now),
                }
                for t in ordered
            ]
            alerts = build_advance_alerts(enriched)
            self.assertEqual([a["id"] for a in alerts], [t_today.id, t_1205.id, t_1207.id, t_1208.id])

    def test_auto_todo_worker_prompt_and_defaults_preserved(self) -> None:
        self.assertIn("YYYY-MM-DD HH:MM", SYSTEM_PROMPT)
        self.assertIn("lead_time.py", SYSTEM_PROMPT)
        self.assertEqual(DEFAULT_OLLAMA_MODEL, "qwen2.5:7b")
        self.assertEqual(DEFAULT_INTERVAL_MINUTES, 60)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_or_create_worker_config(Path(tmp) / "auto_worker.json")
            self.assertEqual(cfg["model"], "qwen2.5:7b")
            self.assertEqual(cfg["interval_minutes"], 60)
            self.assertEqual(cfg["quiet_hours_start"], 23)
            self.assertEqual(cfg["quiet_hours_end"], 6)
            self.assertFalse(cfg["draft_reply_enabled"])


if __name__ == "__main__":
    unittest.main()
