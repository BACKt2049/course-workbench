"""Unified CLI entrypoint for the Beiyang Workbench RSI system."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from bridge import rsi_feedback
from bridge.storage_paths import resolve_storage_roots
from . import ledger, loop, track_guardrails as guardrails

REPO_ROOT = Path(__file__).resolve().parents[1]


def _default_db_path() -> Path:
    return resolve_storage_roots()["bridge"] / "inbox.db"


def _print_json(data: object) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m rsi",
        description="北洋工作台 RSI（递归自我改进）冻结评测、守卫、脱敏回流与隔离实验循环 CLI",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_eval = sub.add_parser("eval", help="运行冻结合成基准评测并打分")
    p_eval.add_argument("--track", choices=(*guardrails.TRACKS, "all"), default="extraction")
    p_eval.add_argument("--private-suite", default="", help="可选：仓库外私有脱敏评测集 JSON 路径")
    p_eval.add_argument("--json", action="store_true", dest="as_json", help="输出 JSON")

    p_check = sub.add_parser("check", help="检查当前工作区改动是否满足 RSI 防作弊与隐私守卫")
    p_check.add_argument("--profile", choices=sorted(guardrails.TARGET_PROFILES), default="extraction")
    p_check.add_argument("--base", default="HEAD", help="对比基准 ref（默认 HEAD）")
    p_check.add_argument("--max-diff-lines", type=int, default=400)
    p_check.add_argument("--require-rsi-branch", action="store_true")
    p_check.add_argument("--json", action="store_true", dest="as_json")

    p_fb = sub.add_parser("feedback-summary", help="查看本地脱敏用户纠错信号统计")
    p_fb.add_argument("--db", default="", help="可选：指定 inbox.db 路径")
    p_fb.add_argument("--json", action="store_true", dest="as_json")

    p_exp = sub.add_parser("export-feedback", help="导出本地脱敏纠错信号为私有评测集（仅写仓库外目录）")
    p_exp.add_argument("--db", default="", help="可选：指定 inbox.db 路径")
    p_exp.add_argument("--include-local-only", action="store_true")
    p_exp.add_argument("--json", action="store_true", dest="as_json")

    p_run = sub.add_parser("run", help="在隔离 git worktree 中运行受控多轮 RSI 实验循环")
    proposer = p_run.add_mutually_exclusive_group(required=True)
    proposer.add_argument("--proposer-cmd", default="", help="候选改动生成命令（读取 RSI_BRIEF_JSON / RSI_BRIEF_MD）")
    proposer.add_argument("--proposer-mode", choices=["noop"], default="", help="空改动演练")
    p_run.add_argument("--profile", choices=sorted(guardrails.TARGET_PROFILES), default="extraction")
    p_run.add_argument("--base", default="HEAD")
    p_run.add_argument("--max-rounds", type=int, default=5)
    p_run.add_argument("--max-rejects", type=int, default=3)
    p_run.add_argument("--max-seconds", type=int, default=1800)
    p_run.add_argument("--max-diff-lines", type=int, default=400)
    p_run.add_argument("--ledger", default="", help="实验账本 JSONL 路径（默认在仓库外用户数据目录）")
    p_run.add_argument("--private-suite", default="", help="可选：私有脱敏评测集路径")
    p_run.add_argument("--report", default="", help="可选：输出人工审阅 Markdown 报告路径")
    p_run.add_argument("--skip-full-gate", action="store_true", help="仅调试快速门禁，禁止保留改动")
    p_run.add_argument("--json", action="store_true", dest="as_json")

    p_rep = sub.add_parser("report", help="从实验谱系账本蒸馏经验与趋势")
    p_rep.add_argument("--ledger", default="")
    p_rep.add_argument("--json", action="store_true", dest="as_json")
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, OSError):
        pass
    args = build_parser().parse_args(argv)

    if args.cmd == "eval":
        priv = Path(args.private_suite) if args.private_suite else None
        try:
            if priv is not None and priv.resolve().is_relative_to(REPO_ROOT):
                raise ValueError("Private suites must be outside the repository")
            report = loop.run_frozen_eval_subprocess(REPO_ROOT, track=args.track, private_suite=priv)
        except (RuntimeError, ValueError, OSError) as exc:
            message = str(exc) if isinstance(exc, RuntimeError) else "Invalid evaluation input or output"
            if args.as_json:
                _print_json({"error": message})
            else:
                print(message, file=sys.stderr)
            return 2
        if args.as_json:
            _print_json(report)
        else:
            if "v1_anchor" in report:
                anchor = report["v1_anchor"]
                print(f"extraction_v1: {anchor['total_score']:.2f} ({anchor['passed_cases']}/{anchor['total_cases']})")
            for name, result in report.get("tracks", {args.track: report}).items():
                label = "extraction_v2" if name == "extraction" else name
                print(f"{label}: {result['total_score']:.2f} / 100.00", end="")
                if "total_cases" in result:
                    print(f" ({result['passed_cases']}/{result['total_cases']}, llm_calls={result['llm_calls_total']})")
                else:
                    print()
                for dim, values in result.get("dimensions", {}).items():
                    print(f"  - {dim}: {values['score']:.2f}/{values['weight']:.2f}")
                for finding in result.get("findings", []):
                    print(f"  * {finding}")
            for item in report.get("failed_cases", []):
                print(f"  * [{item['id']}] {item['detail']}")
        ui = report["tracks"]["frontend_ui"] if args.track == "all" else report
        return 2 if report.get("v1_zero_regression") is False or ui.get("metrics", {}).get("errors") else 0

    if args.cmd == "check":
        report = guardrails.check_candidate(
            REPO_ROOT,
            base_ref=args.base,
            profile=args.profile,
            max_diff_lines=args.max_diff_lines,
            require_rsi_branch=args.require_rsi_branch,
        )
        if args.as_json:
            _print_json(report.to_dict())
        else:
            status = "PASS" if report.ok else "BLOCKED"
            print(
                f"RSI Guardrails [{status}] profile={report.profile} branch={report.branch} "
                f"files={len(report.changed_files)} diff_lines={report.diff_lines}"
            )
            for v in report.violations:
                print(f"  * [{v['code']}] {v['detail']}")
        return 0 if report.ok else 2

    if args.cmd == "feedback-summary":
        db_path = Path(args.db) if args.db else _default_db_path()
        summary = rsi_feedback.summarize(db_path)
        if args.as_json:
            _print_json(summary)
        else:
            print(
                f"RSI Feedback: total={summary['total_signals']} "
                f"local_only={summary['local_only_count']} by_kind={summary['by_kind']}"
            )
        return 0

    if args.cmd == "export-feedback":
        db_path = Path(args.db) if args.db else _default_db_path()
        exported = rsi_feedback.export_private_eval_cases(
            db_path, include_local_only=bool(args.include_local_only)
        )
        if args.as_json:
            _print_json(exported)
        else:
            print(
                f"Exported {exported['case_count']} private eval cases "
                f"(skipped_local_only={exported['skipped_local_only']}) -> {exported['filename']}"
            )
        return 0

    if args.cmd == "run":
        cfg = loop.LoopConfig(
            repo_root=REPO_ROOT,
            base_ref=args.base,
            profile=args.profile,
            max_rounds=args.max_rounds,
            max_consecutive_rejects=args.max_rejects,
            max_wall_seconds=args.max_seconds,
            max_diff_lines=args.max_diff_lines,
            ledger_path=Path(args.ledger) if args.ledger else None,
            private_suite=Path(args.private_suite) if args.private_suite else None,
            proposer_mode=args.proposer_mode,
            full_gate_on_keep=not args.skip_full_gate,
        )
        try:
            loop.preflight(cfg)
            if args.report and Path(args.report).exists():
                raise ValueError("Choose a new report path to preserve the existing file")
            if not cfg.proposer_mode:
                cfg.feedback_summary = rsi_feedback.summarize(_default_db_path())
            summary = loop.run_evolution_loop(cfg, proposer_cmd=args.proposer_cmd)
        except (ValueError, RuntimeError) as exc:
            if args.as_json:
                _print_json({"error": str(exc)})
            else:
                print(f"RSI run refused: {exc}", file=sys.stderr)
            return 2
        md = loop.render_review_report(summary)
        if args.report:
            report_path = Path(args.report)
            report_path.parent.mkdir(parents=True, exist_ok=True)
            with report_path.open("x", encoding="utf-8") as report_file:
                report_file.write(md)
        if args.as_json:
            _print_json(summary.to_dict())
        else:
            print(md)
        return 0

    if args.cmd == "report":
        ledger_path = Path(args.ledger) if args.ledger else ledger.default_ledger_path()
        records = ledger.load_records(ledger_path)
        lessons = ledger.distill_lessons(records)
        if args.as_json:
            _print_json(lessons)
        else:
            print(
                f"RSI Lineage: total={lessons['total_rounds']} kept={lessons['kept_rounds']} "
                f"reverted={lessons['reverted_rounds']} blocked={lessons['blocked_rounds']} "
                f"gain={lessons['cumulative_score_gain']:+.2f}"
            )
            for item in lessons["recent_kept"]:
                print(f"  [KEEP] r{item['round']}: {item['hypothesis']} -> {item['reason']}")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
