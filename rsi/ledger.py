"""Append-only experiment lineage ledger, keep/revert decision and lesson distillation."""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

from bridge.storage_paths import resolve_storage_roots

LEDGER_SCHEMA = "rsi-experiment-v1"


@dataclass
class ExperimentRecord:
    schema: str
    run_id: str
    round_index: int
    recorded_at: str
    profile: str
    branch: str
    base_commit: str
    candidate_commit: str
    hypothesis: str
    baseline_score: float
    candidate_score: float
    delta_score: float
    baseline_llm_calls: int
    candidate_llm_calls: int
    diff_lines: int
    added_lines: int
    deleted_lines: int
    changed_files: list[str]
    gate_passed: bool
    guardrail_ok: bool
    guardrail_violations: list[dict[str, str]]
    decision: str  # keep | revert | blocked
    reason: str
    failed_case_ids: list[str]
    track: str = "extraction"
    track_scores: dict[str, float] = field(default_factory=dict)
    baseline_track_scores: dict[str, float] = field(default_factory=dict)
    v1_anchor_ok: bool | None = None
    non_target_regressed: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def default_ledger_path() -> Path:
    return resolve_storage_roots()["bridge"] / "rsi" / "experiments.jsonl"


def now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def decide_candidate(
    *,
    guardrail_ok: bool,
    guardrail_violations: list[dict[str, str]],
    gate_passed: bool,
    changed_files: list[str],
    baseline_score: float,
    candidate_score: float,
    baseline_llm_calls: int,
    candidate_llm_calls: int,
    added_lines: int,
    deleted_lines: int,
    v1_anchor_ok: bool = True,
    non_target_regressed: bool = False,
) -> tuple[str, str]:
    """Prefer higher scores, then fewer model calls, then less code."""
    if not guardrail_ok:
        codes = ", ".join(sorted({v.get("code", "unknown") for v in guardrail_violations})) or "guardrail"
        return "blocked", f"blocked by guardrail ({codes})"
    if not changed_files:
        return "revert", "no-op candidate (no files modified)"
    if v1_anchor_ok is not True:
        return "revert", "extraction_v1 requires 42/42 and 100.00"
    if non_target_regressed is not False:
        return "revert", "non-target track regressed"
    if (any(type(s) not in (int, float) or not 0 <= s <= 100 for s in (baseline_score, candidate_score))
            or any(type(n) is not int or n < 0 for n in (baseline_llm_calls, candidate_llm_calls))):
        return "revert", "invalid evaluation metrics"
    if not gate_passed:
        return "revert", "verification gate failed"

    delta = candidate_score - baseline_score
    if delta > 0:
        return "keep", f"score improved {baseline_score:.2f} -> {candidate_score:.2f} (+{delta:.2f})"
    if delta < 0:
        return "revert", f"score regressed {baseline_score:.2f} -> {candidate_score:.2f} ({delta:.2f})"

    if candidate_llm_calls < baseline_llm_calls:
        return (
            "keep",
            f"tied score {candidate_score:.2f} with fewer LLM calls "
            f"({baseline_llm_calls} -> {candidate_llm_calls})",
        )
    if candidate_llm_calls > baseline_llm_calls:
        return (
            "revert",
            f"tied score {candidate_score:.2f} but increased LLM calls "
            f"({baseline_llm_calls} -> {candidate_llm_calls})",
        )
    if deleted_lines > added_lines:
        net = deleted_lines - added_lines
        return "keep", f"tied score {candidate_score:.2f} with net code reduction (-{net} lines)"
    return "revert", f"tied score {candidate_score:.2f} with no efficiency or simplicity gain"


def append_record(path: Path, record: ExperimentRecord) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    with target.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(line + "\n")
    return target


def load_records(path: Path) -> list[dict[str, Any]]:
    target = Path(path)
    if not target.is_file():
        return []
    items: list[dict[str, Any]] = []
    for raw in target.read_text(encoding="utf-8-sig").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("schema") == LEDGER_SCHEMA:
            obj.setdefault("track", "extraction")
            obj.setdefault("track_scores", {})
            items.append(obj)
    return items


def distill_lessons(records: list[dict[str, Any]], *, max_recent: int = 8) -> dict[str, Any]:
    """Summarize historical wins, regressions and guardrail blocks for next-round context."""
    total = len(records)
    kept = [r for r in records if r.get("decision") == "keep"]
    reverted = [r for r in records if r.get("decision") == "revert"]
    blocked = [r for r in records if r.get("decision") == "blocked"]

    recurring_failures = Counter(
        cid for r in records for cid in r.get("failed_case_ids", []) if isinstance(cid, str)
    )
    recurring_blocks = Counter(
        v.get("code", "unknown")
        for r in blocked
        for v in r.get("guardrail_violations", [])
        if isinstance(v, dict)
    )

    return {
        "total_rounds": total,
        "kept_rounds": len(kept),
        "reverted_rounds": len(reverted),
        "blocked_rounds": len(blocked),
        "keep_rate": round(len(kept) / total, 4) if total else 0.0,
        "cumulative_score_gain": round(sum(float(r.get("delta_score", 0.0)) for r in kept), 2),
        "recent_kept": [
            {
                "run_id": r.get("run_id"),
                "round": r.get("round_index"),
                "hypothesis": r.get("hypothesis", ""),
                "reason": r.get("reason", ""),
                "changed_files": r.get("changed_files", []),
            }
            for r in kept[-max_recent:]
        ],
        "recent_reverted": [
            {
                "run_id": r.get("run_id"),
                "round": r.get("round_index"),
                "hypothesis": r.get("hypothesis", ""),
                "reason": r.get("reason", ""),
            }
            for r in (reverted + blocked)[-max_recent:]
        ],
        "recurring_failed_cases": [
            {"case_id": cid, "count": cnt} for cid, cnt in recurring_failures.most_common(10)
        ],
        "recurring_guardrail_blocks": dict(recurring_blocks),
    }


def render_brief_markdown(
    *,
    run_id: str,
    round_index: int,
    max_rounds: int,
    profile: str,
    editable_patterns: tuple[str, ...],
    frozen_paths: tuple[str, ...],
    baseline_eval: dict[str, Any],
    lessons: dict[str, Any],
    feedback_summary: dict[str, Any] | None = None,
) -> str:
    lines = [
        f"# RSI Round Brief — {run_id} (Round {round_index}/{max_rounds})",
        "",
        f"- **Target Profile**: `{profile}`",
        f"- **Current Baseline Score**: `{baseline_eval['total_score']:.2f} / 100.00` "
        f"(LLM calls={baseline_eval['llm_calls_total']})",
        f"- **Track scores**: {json.dumps(baseline_eval.get('track_scores', {}))}",
        f"- **Editable Allowlist**: {', '.join(f'`{p}`' for p in editable_patterns)}",
        f"- **Frozen (DO NOT EDIT)**: {', '.join(f'`{p}`' for p in frozen_paths)}",
        "",
        "## Dimension Breakdown",
    ]
    for name, dim in baseline_eval.get("dimensions", {}).items():
        lines.append(
            f"- `{name}`: {dim['score']:.2f}/{dim['weight']:.2f} ({dim['passed']}/{dim['total']})"
        )
    failed = baseline_eval.get("failed_cases", [])
    lines.append("")
    lines.append("## Failing Cases")
    if failed:
        for item in failed[:15]:
            lines.append(f"- `{item['id']}` ({item.get('dimension', item.get('track'))}): {item.get('detail', '')}")
    else:
        lines.append("- None. Focus on reducing LLM calls, simplifying code, or resolving private feedback signals.")

    if feedback_summary and feedback_summary.get("total_signals", 0) > 0:
        lines.append("")
        lines.append("## Redacted Product Feedback Signals")
        lines.append(f"- Total local signals: {feedback_summary['total_signals']}")
        lines.append(f"- By kind: `{json.dumps(feedback_summary.get('by_kind', {}), ensure_ascii=False)}`")
        top = feedback_summary.get("top_patterns", [])[:5]
        for entry in top:
            lines.append(f"- Pattern `{entry['pattern']}` x{entry['count']}")

    lines.append("")
    lines.append("## Distilled Lessons from Prior Rounds")
    lines.append(
        f"- Total={lessons['total_rounds']}, Kept={lessons['kept_rounds']}, "
        f"Reverted={lessons['reverted_rounds']}, Blocked={lessons['blocked_rounds']}, "
        f"Cumulative Gain={lessons['cumulative_score_gain']:+.2f}"
    )
    for item in lessons.get("recent_kept", [])[-3:]:
        lines.append(f"- [KEEP] {item['hypothesis']} -> {item['reason']}")
    for item in lessons.get("recent_reverted", [])[-3:]:
        lines.append(f"- [REVERT/BLOCK] {item['hypothesis']} -> {item['reason']}")

    return "\n".join(lines) + "\n"
