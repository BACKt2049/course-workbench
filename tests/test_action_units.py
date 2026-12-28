"""Synthetic checks for ordinary messages after model normalization."""
from itertools import product
import unittest

from bridge.action_units import missing_units
from bridge.extraction import normalize


def message(text, event_id="a", **extra):
    return dict(event_id=event_id, text=text, t="2026-12-27T12:00:00+08:00", **extra)


class ActionUnits(unittest.TestCase):
    def test_partial_outputs_repetitions_and_context_only_references(self):
        units = ["填写实验预约表", "整理文献清单", "上传项目代码"]
        src = message("请大家本周完成：\n" + "\n".join(f"{n}. {s}" for n, s in enumerate(units, 1)))
        other = dict(src, event_id="b")
        for subset in product([False, True], repeat=3):
            with self.subTest(subset=subset):
                raw = [dict(title=s, message_id="a", message_ids=["a", "b"], quote=s)
                       for s, include in zip(units, subset) if include]
                tasks = normalize(raw * 2, [src, other])
                self.assertEqual(missing_units([src, other], tasks),
                                 [(src, s) for s, include in zip(units, subset) if not include] +
                                 [(other, s) for s in units])

    def test_full_message_fallback_must_single_out_one_action(self):
        first, second = "提交实验一报告", "提交实验二报告"
        src = message(f"请按时完成：1、{first}；2、{second}。")
        tasks = normalize([dict(title=first, message_id="a")], [src])
        self.assertEqual(tasks[0]["evidence"], [["a", src["text"]]])
        missing = missing_units([src], tasks)
        self.assertEqual(missing, [(src, second)])
        self.assertIs(missing[0][0], src)
        for title in ["提交实验报告", first + "和" + second]:
            tasks = normalize([dict(title=title, message_id="a")], [src])
            self.assertEqual(missing_units([src], tasks), [(src, first), (src, second)])

    def test_punctuation_and_dates_preserve_exact_retry_text(self):
        a, b = "请于12/18前提交 C/C++ 1.2.3 作业", "周五前上传 TCP/IP 报告至 https://example.org/v2.1"
        for template in ("一、{} 二、{}", "1. {}\r\n2. {}", "（1）{}；（2）{}", "1）{}\n2）{}"):
            with self.subTest(template=template):
                src = message("请各位：\n" + template.format(a, b))
                tasks = normalize([dict(title="提交编程作业", quote="提交 C/C++ 1.2.3 作业")], [src])
                self.assertEqual(missing_units([src], tasks), [(src, b)])
                self.assertIn(b, src["text"])

    def test_overlapping_titles_and_wrong_action_cannot_mask_loss(self):
        src = message("1.提交实验报告\n2.提交实验报告附件\n3.写作业")
        tasks = normalize([dict(title="提交实验报告附件", message_id="a"),
                           dict(title="写作业", message_id="a", quote="写作业")], [src])
        self.assertEqual(missing_units([src], tasks), [(src, "提交实验报告")])
        conflict = dict(title="写作业", evidence=[["a", "提交实验报告附件"]])
        self.assertEqual(missing_units([src], [conflict]), missing_units([src], []))

    def test_invalid_evidence_never_clears_gap(self):
        src = message("1.填写预约表\n2.提交发票")
        tasks = [dict(title="填写预约表", evidence=e) for e in
                 ([], [["b", "填写预约表"]], [["a", "提交预约表"]], [["a", "填"]])]
        self.assertEqual(missing_units([src], tasks), [(src, "填写预约表"), (src, "提交发票")])

    def test_no_inferences_from_uncertain_or_malformed_lists(self):
        actions = "1. 提交实验报告\n2. 整理文献清单"
        for body in (
            "", "提交实验报告，整理文献清单", "请在 12/18 14:30 提交作业", "1.2.3 运行测试\n2.0 更新软件",
            "1. 提交实验报告", actions.replace("2.", "3."), "1. 提交作业\n2. 已完成报告",
            "1. 参加讲座\n2. 14:30 教学楼", "1. 提交报告\n2. 提交报告",
            "二选一：\n" + actions, "供参考：\n" + actions, "如果有空：\n" + actions,
            "无需再做：\n" + actions, "已完成：\n" + actions, actions + "吗？",
            "1. 上传资料\n2. 整理笔记\n无需办理", actions + "a" * 500,
        ):
            with self.subTest(body=body):
                self.assertEqual(missing_units([message(body)], []), [])
        for flag in [dict(forwardTree=True), dict(truncated=True), dict(appType=57)]:
            self.assertEqual(missing_units([message(actions, **flag)], []), [])
