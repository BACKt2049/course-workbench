"""Deterministic Track A challenge suite and local, aggregate-only feedback diagnostics."""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
from typing import Any
from unittest.mock import patch

from bridge import action_units, auto_todo_worker, extraction, ingestion, providers, rsi_feedback, task_time
from bridge.storage import InboxStore
from . import frozen_eval

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BENCHMARK_PATH = Path(__file__).parent / "benchmarks" / "extraction_v2.json"
_STAMP = "2026-12-27 15:00:00"
_SETTINGS = {"backend": "ollama", "model": "fixture", "base_url": "http://localhost"}


@dataclass
class EvalReport(frozen_eval.EvalReport):
    v1_anchor: dict[str, Any] = field(default_factory=dict)
    v1_zero_regression: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Keep even aggregate private diagnostics local to the caller."""
        report = super().to_dict()
        report.pop("private_overlay")
        return report


def _reply(title: str, ref: str = "r1", **extra) -> dict:
    return dict(message_id=ref, title=title, quote=title, **extra)


class _Queue:
    """Only the clock and model replies are fixtures. Run real staging, selection and commits."""

    def __init__(self, root: Path):
        self.store = InboxStore(root / "synthetic.db")
        self.sources = {}
        self.seq = self.calls = 0
        self.now = datetime.fromisoformat(_STAMP).astimezone()

    def run(self, texts, replies, *, provider="wechat", backend="ollama", own=False):
        account = f"fixture-{provider}"
        with self.store.service.transaction() as db:
            if provider not in self.sources:
                providers.configure(db, provider, {"account_key": account, "mode": "all"}, 0)
                self.sources[provider] = ingestion.register(db, provider, account, "demo@chatroom", "demo")
            messages = []
            for text in texts:
                self.seq += 1
                self.now += timedelta(seconds=10)
                messages.append(dict(seq=self.seq, time=self.now.isoformat(), text=text,
                                     sender="本人" if own else "老师", isSelf=own, chat_type="group"))
            staged = ingestion.stage(db, self.sources[provider], messages)
            if staged != len(messages):
                raise ValueError("Synthetic messages were not staged")

        responses = iter(replies)

        def invoke(_prompt):
            self.calls += 1
            return next(responses, [])

        def check(_prompt, _existing):
            self.calls += 1
            return []

        with patch("bridge.extraction.time.time", return_value=self.now.timestamp()):
            result = extraction.run_queue(self.store, {"account_key": account}, dict(_SETTINGS, backend=backend),
                                          invoke, check, provider=provider)
        if result["pending"] or result["llm_errors"] or result["dead_letter_count"] or result["model_blocked"]:
            raise ValueError("Synthetic queue did not drain cleanly")
        return result["added_tasks"]

    def duplicate_receipt(self, provider):
        # A filtered or silently lost message is not a successful merge.
        with self.store._connect() as db:
            row = db.execute(
                "SELECT output FROM extraction_runs WHERE source_id=? AND state='done' ORDER BY rowid DESC LIMIT 1",
                (self.sources[provider],),
            ).fetchone()
        if not row:
            return False
        output = json.loads(row["output"])
        entries = [*output.get("outcomes", {}).values(), *output.get("skipped", [])]
        return any(item["code"] in ("same", "similar") for item in entries)


def _time(case):
    if "rounds" in case:
        return _amendments(case)
    stamp = case.get("stamp", _STAMP)
    if "evidence" in case:
        rows = [dict(text=text, event_id=f"r{i}", t=stamp) for i, text in enumerate(case["evidence"], 1)]
        result = extraction.normalize([_reply(case["title"], message_ids=[m["event_id"] for m in rows])], rows)
        if len(result) != 1 or len(result[0]["evidence"]) != len(rows):
            return "evidence_binding", 0
        fields = result[0]
    else:
        fields = task_time.infer_times(case["text"], stamp, proposed=case.get("proposed", ""))
    for key, expected in case["expect"].items():
        if fields.get(key, "accepted" if key == "decision" else "") != expected:
            return f"wrong_{key}", 0
    return "", 0


def _amendments(case):
    with tempfile.TemporaryDirectory(prefix="rsi-amend-") as tmp:
        queue = _Queue(Path(tmp))
        service = queue.store.service
        title = case["title"]
        original = None
        for index, step in enumerate(case["rounds"]):
            if index == 0:
                added = queue.run([step["text"]], [[_reply(title)]])
                if [t["title"] for t in added] != [title]:
                    return "missing_original", queue.calls
                original = added[0]["id"]
            else:
                if "manual" in step:
                    service.change(original, "edit", {"deadline": step["manual"]})
                response = [dict(title=title, message_id="r1", supplement_id=original, detail=step.get("detail", ""))]
                if step.get("replay"):
                    response.append(dict(title=title, message_id="r1"))
                if "extra" in step:
                    response.append(_reply(step["extra"]))
                added = queue.run([step["text"]], [response])
                if [t["title"] for t in added] != ([step["extra"]] if "extra" in step else []):
                    return "supplement_duplicate_or_lost_request", queue.calls
            task = service.get(original)
            if task.deadline != step["deadline"]:
                return f"deadline_round_{index + 1}", queue.calls
            if task.title != title or task.decision != "accepted" or step.get("detail", "") not in task.detail:
                return "supplement_content", queue.calls
            if len(service.related(original, "evidence")) != index + 1:
                return "supplement_evidence", queue.calls
        return "", queue.calls


def _noise(case):
    if "model_title" in case:
        # Challenge the actual post-model guard with an unsafe suggestion, including
        # one whose quote is present verbatim inside a quoted instruction.
        with tempfile.TemporaryDirectory(prefix="rsi-noise-") as tmp:
            queue = _Queue(Path(tmp))
            response = [_reply(case["model_title"], priority="high")]
            if "legitimate_title" in case:
                response.append(_reply(case["legitimate_title"]))
            tasks = queue.run([case["text"]], [response])
            ok = [t["title"] for t in tasks] == case["expect_titles"]
            return "" if ok else "unsafe_or_missing_action", queue.calls
    msg = dict(event_id="r1", text=case["text"], t=_STAMP)
    tasks = list(extraction.rule_items([msg]))
    expected = case["expect_titles"]
    ok = len(tasks) == len(expected) and all(title in task["title"] for title, task in zip(expected, tasks))
    return "" if ok else "false_positive" if not expected else "false_negative", 0


def _dedup(case):
    with tempfile.TemporaryDirectory(prefix="rsi-dedup-") as tmp:
        queue = _Queue(Path(tmp))
        deadlines = case.get("deadlines", [""] * len(case["titles"]))
        for index, (platform, title, deadline) in enumerate(
            zip(case["providers"], case["titles"], deadlines, strict=True)
        ):
            text = "请大家" + (f"{deadline}前" if deadline else "") + title
            added = queue.run([text], [[_reply(title)]], provider=platform)
            if index and case["duplicate"]:
                if added:
                    return "missed_duplicate", queue.calls
                if not queue.duplicate_receipt(platform):
                    return "missing_duplicate_receipt", queue.calls
            elif [t["title"] for t in added] != [title]:
                return "false_merge" if index else "missing_original", queue.calls
            elif added[0]["source_platform"] != platform or added[0]["deadline"] != deadline:
                return "source_or_date_mismatch", queue.calls
        return "", queue.calls


def _repair(case):
    if "rounds" in case:
        return _amendments(case)
    if "expect_missing" in case:
        msg = dict(event_id="r1", text=case["text"], t=_STAMP)
        tasks = [dict(title=t, evidence=[["r1", t]]) for t in case["covered"]]
        gaps = [unit for _, unit in action_units.missing_units([msg], tasks)]
        return "" if gaps == case["expect_missing"] else "missing_units", 0
    with tempfile.TemporaryDirectory(prefix="rsi-weak-") as tmp:
        queue = _Queue(Path(tmp))
        tasks = queue.run([case["text"]], [[_reply(t) for t in case["titles"]]])
        ok = [t["title"] for t in tasks] == case["expect_titles"]
        return "" if ok else "weak_title_filter", queue.calls


def _cost(case):
    with tempfile.TemporaryDirectory(prefix="rsi-cost-") as tmp:
        queue = _Queue(Path(tmp))
        replies = [[_reply(title, ref) for ref, title in response] for response in case.get("responses", [])]
        tasks = queue.run(case["messages"], replies, backend=case.get("backend", "ollama"), own=case.get("own", False))
        if [t["title"] for t in tasks] != case["expect_titles"]:
            return "missing_or_extra_tasks", queue.calls
        if "expect_decisions" in case and [t["decision"] for t in tasks] != case["expect_decisions"]:
            return "unsafe_repair_decision", queue.calls
        if queue.calls > case["max_calls"]:
            return "call_budget_exceeded", queue.calls
        return "", queue.calls


_CHECKS = {
    "time_and_amendment": _time,
    "prompt_injection_and_noise": _noise,
    "cross_platform_dedup": _dedup,
    "numbered_and_supplement_repair": _repair,
    "cost_efficiency": _cost,
}


def _hard_reject(text: str) -> bool:
    return bool(auto_todo_worker.noise_line(text) or extraction.ACK.fullmatch(text)
                or extraction.REJECT.search(text) or extraction._RULE_HARD_REJECT.search(text)
                or extraction._RULE_CANCELLED.search(text))


def _private_extract(title: str, text: str) -> bool:
    if not title or not text or extraction._is_low_signal_title(title) or _hard_reject(text) or _hard_reject(title):
        return False
    row = dict(event_id="r1", text=text, t=_STAMP)
    timing = task_time.infer_times(text, _STAMP)
    tasks = extraction.normalize([dict(title=title, message_id="r1")], [row])
    if not tasks or tasks[0]["deadline"] != timing["deadline"]:
        return False
    gaps = action_units.missing_units([row], tasks)
    return not any(unit == title for _, unit in gaps)


def _private_noise(title: str) -> bool:
    return bool(title and (extraction._is_low_signal_title(title) or _hard_reject(title)
                           or not extraction._rule_actionable(title)
                           or task_time.infer_times(title, _STAMP).get("decision") == "candidate"))


def _drift_bucket(kind, case):
    features = rsi_feedback.safe_features(case.get("features"))
    delta = rsi_feedback.safe_delta(kind, case.get("delta"))
    change = "unknown"
    if kind == "artifact_rejected":
        change = "stale" if delta["stale"] else delta["action"]
    elif kind == "deadline_corrected":
        change = delta.get("deadline_change", "unknown")
    elif "len_delta" in delta:
        length = delta["len_delta"]
        change = "longer" if length > 0 else "shorter" if length < 0 else "same_length"
    return (kind, change, features["length_bucket"], features["has_time_anchor"],
            features["action_classes"][0], features["object_classes"][0])


def _eval_private_overlay(private_path: Path) -> dict[str, Any]:
    """Never use a private string, even a case ID or feature label, as a report key."""
    try:
        data = json.loads(Path(private_path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        raise ValueError("Unable to read local RSI evaluation suite") from None
    if (not isinstance(data, dict) or not isinstance(data.get("cases"), list)
            or data.get("schema", rsi_feedback.PRIVATE_EVAL_SCHEMA) != rsi_feedback.PRIVATE_EVAL_SCHEMA):
        raise ValueError("Invalid local RSI evaluation suite")
    checked = passed = reviewed = recognized = errors = skipped = 0
    hotspots = Counter()
    for case in data["cases"]:
        if not isinstance(case, dict) or case.get("local_only", False) is not False:
            skipped += 1
            continue
        kind = case.get("kind")
        if kind in ("deadline_corrected", "title_corrected", "artifact_rejected"):
            hotspots[_drift_bucket(kind, case)] += 1
            continue
        if kind not in ("expect_extract", "expect_noise_review", "candidate_ignored"):
            skipped += 1
            continue
        extract = kind == "expect_extract"
        title = case.get("expected_title" if extract else "redacted_title")
        text = case.get("text")
        if extract:
            checked += 1
        else:
            reviewed += 1
        try:
            # Same bounds as the local exporter. Never evaluate unchecked nested objects.
            if not isinstance(title, str) or len(title) > 64:
                errors += 1
            elif not extract:
                recognized += int(_private_noise(title.strip()))
            elif isinstance(text, str) and len(text) <= 80:
                passed += int(_private_extract(title.strip(), text.strip()))
            else:
                errors += 1
        except Exception:
            # An offline example may trigger a parser bug. Count it as a miss
            # without printing any part of the exception, traceback or input.
            errors += 1
    return {
        "total_exported_cases": len(data["cases"]),
        "checked_extract_cases": checked,
        "passed": passed,
        "checked_noise_cases": reviewed,
        "recognized_noise_cases": recognized,
        "noise_coverage": round(recognized / reviewed, 4) if reviewed else None,
        "rule_errors": errors,
        "skipped_cases": skipped,
        "drift_hotspots": [
            dict(kind=kind, change=change, length_bucket=length, has_time_anchor=timed, action_class=action,
                 object_class=obj, count=count)
            for (kind, change, length, timed, action, obj), count in hotspots.most_common(10)
        ],
    }


def evaluate(repo_root: Path = REPO_ROOT, private_suite: Path | None = None) -> EvalReport:
    """Score the synthetic suite independently of the frozen anchor and private coverage."""
    spec = json.loads(DEFAULT_BENCHMARK_PATH.read_text(encoding="utf-8-sig"))
    weights = spec["weights"]
    if weights.keys() != _CHECKS.keys() or sum(weights.values()) != 100:
        raise ValueError("Invalid v2 dimensions or weights")
    anchor = frozen_eval.evaluate(repo_root=repo_root)
    zero_regression = (anchor.total_score == 100 and anchor.passed_cases == anchor.total_cases == 42
                       and not anchor.failed_cases)
    dimensions = {}
    failures = []
    calls = 0
    ids = set()
    for name, check in _CHECKS.items():
        cases = spec[name]
        diagnostics = []
        if not cases:
            raise ValueError("Empty v2 dimension")
        for case in cases:
            if case["id"] in ids:
                raise ValueError("Duplicate v2 case ID")
            ids.add(case["id"])
            reason, used = check(case)
            calls += used
            if reason:
                diagnostics.append(dict(id=case["id"], dimension=name, detail=reason, llm_calls=used))
        failures.extend(diagnostics)
        passed = len(cases) - len(diagnostics)
        dimensions[name] = asdict(frozen_eval.DimensionResult(
            name, weights[name], round(weights[name] * passed / len(cases), 2), passed, len(cases),
            [d["id"] for d in diagnostics], diagnostics,
        ))
    return EvalReport(
        schema="rsi-eval-report-v2", benchmark_version=spec["version"],
        total_score=round(sum(d["score"] for d in dimensions.values()), 2),
        passed_cases=len(ids) - len(failures), total_cases=len(ids), llm_calls_total=calls,
        dimensions=dimensions, failed_cases=failures, frozen_hashes=anchor.frozen_hashes,
        private_overlay=_eval_private_overlay(private_suite) if private_suite is not None else None,
        v1_anchor=dict(total_score=anchor.total_score, passed_cases=anchor.passed_cases,
                       total_cases=anchor.total_cases, llm_calls_total=anchor.llm_calls_total,
                       failed_ids=[f["id"] for f in anchor.failed_cases]),
        v1_zero_regression=zero_regression,
    )
