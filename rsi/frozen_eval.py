"""Frozen deterministic evaluator for Beiyang Workbench RSI.

Scores extraction accuracy, deduplication fidelity, completion conflict guards,
numbered-list gap recovery, queue priority, noise rejection, and LLM call
efficiency inside completely isolated temporary directories. Never reads real
user databases or commits private data.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
from typing import Any
from unittest.mock import Mock, patch

from bridge import action_units, auto_todo_worker, extraction, ingestion, providers
from bridge.storage import InboxStore
from bridge.task_api import TaskAPI
from .guardrails import compute_frozen_hashes

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BENCHMARK_PATH = Path(__file__).resolve().parent / "benchmarks" / "extraction_v1.json"


@dataclass
class DimensionResult:
    name: str
    weight: float
    score: float
    passed: int
    total: int
    failed_ids: list[str]
    diagnostics: list[dict[str, Any]]


@dataclass
class EvalReport:
    schema: str
    benchmark_version: str
    total_score: float
    passed_cases: int
    total_cases: int
    llm_calls_total: int
    dimensions: dict[str, dict[str, Any]]
    failed_cases: list[dict[str, Any]]
    frozen_hashes: dict[str, str]
    private_overlay: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _new_env(root: Path):
    store = InboxStore(root / "eval.db")
    service = store.service
    now = datetime(2026, 12, 27, 15, 0, 0).astimezone()
    settings = {"backend": "ollama", "model": "fixture", "base_url": "http://localhost"}
    with service.transaction() as db:
        providers.configure(db, "wechat", {"account_key": "rsi-eval", "mode": "all"}, 0)
        sid = ingestion.register(db, "wechat", "rsi-eval", "demo@chatroom", "demo")
    return store, service, sid, now, settings


def _msg(now: datetime, seq: int, text: str, *, age: int = 0, own: bool = False) -> dict[str, Any]:
    return {
        "seq": seq,
        "time": (now - timedelta(seconds=age)).isoformat(),
        "text": text,
        "sender": "本人" if own else "老师",
        "isSelf": own,
    }


def _stage(service, sid: str, *messages: dict[str, Any]) -> None:
    with service.transaction() as db:
        ingestion.stage(db, sid, messages)


def _run_e2e_scenario(scenario: str) -> tuple[bool, int, str]:
    with tempfile.TemporaryDirectory(prefix="beiyang-rsi-eval-") as tmp:
        root = Path(tmp)
        store, service, sid, now, settings = _new_env(root)

        def run_queue(invoke, **kwargs):
            with patch("bridge.extraction.time.time", return_value=now.timestamp()):
                return extraction.run_queue(
                    store, {"account_key": "rsi-eval"}, settings, invoke, None, **kwargs
                )

        if scenario == "priority_order":
            with service.transaction() as db:
                private = ingestion.register(db, "wechat", "rsi-eval", "wxid_priv", "private")
                busy = ingestion.register(db, "wechat", "rsi-eval", "busy@chatroom", "busy")
                ingestion.configure(db, busy, {"priority": "focus", "batch_size": 1}, 1)
            _stage(service, busy, *(_msg(now, i, "请提交群聊作业", age=i) for i in range(1, 12)))
            _stage(service, private, _msg(now, 31, "请提交私聊报告", age=1200))
            _stage(
                service,
                sid,
                _msg(now, 32, "请准备讨论材料", age=3601),
                _msg(now, 33, "我明天提交自己的材料", age=3600, own=True),
            )
            model = Mock(return_value=[])
            run_queue(model, budget=3)
            calls = [c.args[0] for c in model.call_args_list]
            ok = (
                len(calls) == 3
                and "自己的材料" in calls[0]
                and "私聊报告" in calls[1]
                and "群聊作业" in calls[2]
            )
            return ok, model.call_count, "" if ok else f"unexpected order calls={len(calls)}"

        if scenario == "self_plan_local":
            text = "今日任务\n1. 完成分布式作业\n2. 完成分布式实验\n3. 整理答辩PPT"
            _stage(service, sid, _msg(now, 1, text, age=60, own=True))
            model = Mock(side_effect=AssertionError("self plan must not invoke model"))
            report = run_queue(model)
            titles = [t["title"] for t in report["added_tasks"]]
            ok = len(titles) == 3 and model.call_count == 0
            return ok, model.call_count, "" if ok else f"got titles={titles}, calls={model.call_count}"

        if scenario == "distinct_pair":
            pair = ("完成分布式作业", "完成分布式实验")
            body = "请大家今天分别处理，" + "，".join(pair)
            _stage(service, sid, _msg(now, 1, body, age=30))
            model = Mock(return_value=[{"title": t, "quote": t, "message_id": "r1"} for t in pair])
            report = run_queue(model)
            titles = [t["title"] for t in report["added_tasks"]]
            ok = titles == list(pair) and report["pending"] == 0
            return ok, model.call_count, "" if ok else f"expected {list(pair)}, got {titles}"

        if scenario == "partial_repair":
            first, second = "填写学术会议回执", "整理调研材料"
            body = f"请大家分别办理\n1. {first}\n2. {second}"
            _stage(service, sid, _msg(now, 1, body, age=20))
            model = Mock(
                side_effect=[
                    [{"title": first, "message_id": "r1", "quote": first}],
                    [{"title": second, "message_id": "u1", "quote": second}],
                ]
            )
            report = run_queue(model)
            got = [(t["title"], t["decision"]) for t in report["added_tasks"]]
            ok = got == [(first, "accepted"), (second, "candidate")] and model.call_count == 2
            return ok, model.call_count, "" if ok else f"got {got}, calls={model.call_count}"

        if scenario == "failed_repair_recover":
            first, second = "填写学术会议回执", "整理调研材料"
            body = f"请大家分别办理\n1. {first}\n2. {second}"
            api = TaskAPI(store, local=True)
            _stage(service, sid, _msg(now, 1, body, age=20))
            msgs = api.request("GET", f"/api/v1/sources/{sid}/messages")["messages"]
            eid = msgs[0]["event_id"]
            model = Mock(
                side_effect=[
                    [{"title": first, "message_id": "r1", "quote": first}],
                    TimeoutError("CANARY_DO_NOT_LEAK"),
                ]
            )
            report = run_queue(model)
            receipt = api.request("GET", f"/api/v1/sources/{sid}/messages/{eid}/receipt")
            no_leak = "CANARY_DO_NOT_LEAK" not in json.dumps(receipt, ensure_ascii=False)
            recoverable = [i["recoverable"] for i in receipt["items"]] == [False, True]
            recovered = api.request(
                "POST",
                f"/api/v1/sources/{sid}/recover",
                {"event_id": eid, "expected_revision": 1, "index": 1, "version": receipt["version"]},
                "rsi-eval-recover",
            )
            after_count = len(store.list_tasks())
            ok = (
                report["added_count"] == 1
                and report["review_count"] == 1
                and no_leak
                and recoverable
                and bool(recovered.get("task_id"))
                and after_count == 2
            )
            return ok, model.call_count, "" if ok else f"failed_repair_recover mismatch count={after_count}"

        if scenario == "noise_rejection":
            noises = [
                "收到",
                "好的谢谢老师",
                "食堂鸡排今天真好吃",
                "停水通知：今晚维修管道暂停供水",
                "限时特惠扫码领优惠券",
                "我昨天已经交完实验报告了",
                "本周例会已取消，大家不用参加了",
            ]
            _stage(service, sid, *(_msg(now, i + 1, t, age=60 - i) for i, t in enumerate(noises)))
            model = Mock(return_value=[])
            report = run_queue(model)
            ok = report["added_count"] == 0 and report["pending"] == 0
            return ok, model.call_count, "" if ok else f"noise leaked tasks={report['added_count']}"

        if scenario == "cross_source_dedup":
            with service.transaction() as db:
                private = ingestion.register(db, "wechat", "rsi-eval", "wxid_priv2", "private")
            pair = ("完成分布式作业", "完成分布式实验")
            model = Mock(return_value=[{"title": t, "quote": t, "message_id": "r1"} for t in pair])
            _stage(service, private, _msg(now, 1, "我今天要分别办理，" + "，".join(pair), age=30, own=True))
            first = run_queue(model)
            _stage(service, sid, _msg(now, 2, "请大家分别办理，" + "，".join(pair), age=10))
            replay = run_queue(model)
            ok = (
                [t["title"] for t in first["added_tasks"]] == list(pair)
                and replay["added_tasks"] == []
                and replay["pending"] == 0
            )
            return ok, model.call_count, "" if ok else f"replay added={replay['added_tasks']}"

        raise ValueError(f"Unknown e2e scenario: {scenario!r}")


def _eval_private_overlay(private_path: Path) -> dict[str, Any]:
    data = json.loads(private_path.read_text(encoding="utf-8-sig"))
    cases = data.get("cases", []) if isinstance(data, dict) else []
    checked = 0
    passed = 0
    failed_ids: list[str] = []
    for case in cases:
        if case.get("kind") != "expect_extract":
            continue
        checked += 1
        title = str(case.get("expected_title", ""))
        fragment = str(case.get("text", ""))
        # Verify title is not falsely discarded as a low-signal title and matches itself.
        low_signal = extraction._is_low_signal_title(title)
        ok = bool(title) and bool(fragment) and not low_signal
        if ok:
            passed += 1
        else:
            failed_ids.append(str(case.get("id", f"priv-{checked}")))
    return {
        "total_exported_cases": len(cases),
        "checked_extract_cases": checked,
        "passed": passed,
        "failed_ids": failed_ids,
    }


def evaluate(
    *,
    repo_root: Path = REPO_ROOT,
    benchmark_path: Path = DEFAULT_BENCHMARK_PATH,
    private_suite: Path | None = None,
) -> EvalReport:
    """Run the entire frozen synthetic benchmark and return a deterministic scorecard."""
    spec = json.loads(Path(benchmark_path).read_text(encoding="utf-8-sig"))
    weights: dict[str, float] = spec["weights"]
    dimensions: dict[str, DimensionResult] = {}
    all_failures: list[dict[str, Any]] = []
    llm_calls_total = 0

    # 1. dedup_distinct
    dd_passed = 0
    dd_failed: list[str] = []
    dd_diag: list[dict[str, Any]] = []
    dd_cases = spec["dedup_distinct"]
    for item in dd_cases:
        a, b = item["left"], item["right"]
        ok_ab = not auto_todo_worker.is_fuzzy_duplicate(a, [b], threshold=0)
        ok_ba = not auto_todo_worker.is_fuzzy_duplicate(b, [a], threshold=0)
        if ok_ab and ok_ba:
            dd_passed += 1
        else:
            dd_failed.append(item["id"])
            diag = {"id": item["id"], "dimension": "dedup_distinct", "detail": f"false merge: {a} <-> {b}"}
            dd_diag.append(diag)
            all_failures.append(diag)
    dd_w = float(weights["dedup_distinct"])
    dimensions["dedup_distinct"] = DimensionResult(
        "dedup_distinct", dd_w, round(dd_w * dd_passed / max(1, len(dd_cases)), 2),
        dd_passed, len(dd_cases), dd_failed, dd_diag,
    )

    # 2. dedup_match
    dm_passed = 0
    dm_failed: list[str] = []
    dm_diag: list[dict[str, Any]] = []
    dm_cases = spec["dedup_match"]
    for item in dm_cases:
        a, b = item["left"], item["right"]
        if auto_todo_worker.is_fuzzy_duplicate(a, [b]):
            dm_passed += 1
        else:
            dm_failed.append(item["id"])
            diag = {"id": item["id"], "dimension": "dedup_match", "detail": f"missed dup: {a} <-> {b}"}
            dm_diag.append(diag)
            all_failures.append(diag)
    dm_w = float(weights["dedup_match"])
    dimensions["dedup_match"] = DimensionResult(
        "dedup_match", dm_w, round(dm_w * dm_passed / max(1, len(dm_cases)), 2),
        dm_passed, len(dm_cases), dm_failed, dm_diag,
    )

    # 3. completion_guard
    cg_passed = 0
    cg_failed: list[str] = []
    cg_diag: list[dict[str, Any]] = []
    cg_cases = spec["completion_guard"]
    for item in cg_cases:
        actual = bool(auto_todo_worker.task_target_conflict(item["title"], item["message"]))
        expected = bool(item["expect_conflict"])
        if actual == expected:
            cg_passed += 1
        else:
            cg_failed.append(item["id"])
            diag = {
                "id": item["id"],
                "dimension": "completion_guard",
                "detail": f"expected conflict={expected}, got {actual} for {item['title']}",
            }
            cg_diag.append(diag)
            all_failures.append(diag)
    cg_w = float(weights["completion_guard"])
    dimensions["completion_guard"] = DimensionResult(
        "completion_guard", cg_w, round(cg_w * cg_passed / max(1, len(cg_cases)), 2),
        cg_passed, len(cg_cases), cg_failed, cg_diag,
    )

    # 4. numbered_gaps
    ng_passed = 0
    ng_failed: list[str] = []
    ng_diag: list[dict[str, Any]] = []
    ng_cases = spec["numbered_gaps"]
    for item in ng_cases:
        msg = {"event_id": "e1", "text": item["text"]}
        tasks = [
            {"title": t["title"], "evidence": [["e1", t["quote"]]]}
            for t in item.get("tasks", [])
        ]
        got = [unit for _, unit in action_units.missing_units([msg], tasks)]
        if got == item["expect_missing"]:
            ng_passed += 1
        else:
            ng_failed.append(item["id"])
            diag = {
                "id": item["id"],
                "dimension": "numbered_gaps",
                "detail": f"expected {item['expect_missing']}, got {got}",
            }
            ng_diag.append(diag)
            all_failures.append(diag)
    ng_w = float(weights["numbered_gaps"])
    dimensions["numbered_gaps"] = DimensionResult(
        "numbered_gaps", ng_w, round(ng_w * ng_passed / max(1, len(ng_cases)), 2),
        ng_passed, len(ng_cases), ng_failed, ng_diag,
    )

    # 5. pipeline_e2e
    e2e_passed = 0
    e2e_failed: list[str] = []
    e2e_diag: list[dict[str, Any]] = []
    e2e_cases = spec["pipeline_e2e"]
    for item in e2e_cases:
        ok, calls, detail = _run_e2e_scenario(item["scenario"])
        llm_calls_total += calls
        if ok:
            e2e_passed += 1
        else:
            e2e_failed.append(item["id"])
            diag = {"id": item["id"], "dimension": "pipeline_e2e", "detail": detail}
            e2e_diag.append(diag)
            all_failures.append(diag)
    e2e_w = float(weights["pipeline_e2e"])
    dimensions["pipeline_e2e"] = DimensionResult(
        "pipeline_e2e", e2e_w, round(e2e_w * e2e_passed / max(1, len(e2e_cases)), 2),
        e2e_passed, len(e2e_cases), e2e_failed, e2e_diag,
    )

    total_score = round(sum(d.score for d in dimensions.values()), 2)
    passed_cases = sum(d.passed for d in dimensions.values())
    total_cases = sum(d.total for d in dimensions.values())

    overlay = None
    if private_suite is not None and Path(private_suite).is_file():
        overlay = _eval_private_overlay(Path(private_suite))

    return EvalReport(
        schema="rsi-eval-report-v1",
        benchmark_version=str(spec.get("version", "1.0.0")),
        total_score=total_score,
        passed_cases=passed_cases,
        total_cases=total_cases,
        llm_calls_total=llm_calls_total,
        dimensions={k: asdict(v) for k, v in dimensions.items()},
        failed_cases=all_failures,
        frozen_hashes=compute_frozen_hashes(repo_root),
        private_overlay=overlay,
    )
