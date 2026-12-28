"""Isolated git-worktree Recursive Self-Improvement loop engine."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable

from .track_guardrails import (
    FROZEN_PATHS,
    TARGET_PROFILES,
    TRACKS,
    check_candidate,
    compute_frozen_hashes,
    target_track,
)
from .ledger import (
    LEDGER_SCHEMA,
    ExperimentRecord,
    append_record,
    decide_candidate,
    default_ledger_path,
    distill_lessons,
    load_records,
    now_utc_iso,
    render_brief_markdown,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


@dataclass
class LoopConfig:
    repo_root: Path = REPO_ROOT
    base_ref: str = "HEAD"
    profile: str = "extraction"
    max_rounds: int = 5
    max_consecutive_rejects: int = 3
    max_wall_seconds: int = 1800
    max_diff_lines: int = 400
    ledger_path: Path | None = None
    private_suite: Path | None = None
    feedback_summary: dict[str, Any] | None = None
    full_gate_on_keep: bool = True
    keep_branch_on_zero_wins: bool = False
    python_exe: str = sys.executable
    proposer_mode: str = ""


@dataclass
class LoopSummary:
    run_id: str
    branch: str
    branch_kept: bool
    base_commit: str
    final_commit: str
    profile: str
    start_score: float
    final_score: float
    start_llm_calls: int
    final_llm_calls: int
    rounds_run: int
    kept_rounds: int
    reverted_rounds: int
    blocked_rounds: int
    stop_reason: str
    ledger_path: str
    records: list[dict[str, Any]]
    track: str
    start_track_scores: dict[str, float]
    final_track_scores: dict[str, float]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _isolated_env(temp_root: Path, worktree: Path) -> dict[str, str]:
    roaming = temp_root / "AppData/Roaming"
    local = temp_root / "AppData/Local"
    xdg_cfg = temp_root / "xdg-config"
    xdg_data = temp_root / "xdg-data"
    for folder in (roaming, local, xdg_cfg, xdg_data):
        folder.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.update({
        "QT_QPA_PLATFORM": "offscreen",
        "PYTHONUTF8": "1",
        "PYTHONPATH": str(worktree),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPYCACHEPREFIX": str(temp_root / "pycache"),
        "PSModuleAnalysisCachePath": str(local / "ModuleAnalysisCache"),
        "TMP": str(temp_root),
        "TEMP": str(temp_root),
        "TMPDIR": str(temp_root),
        "WECHAT_BRIDGE_DATA_DIR": str(temp_root / "bridge"),
        "QQ_TODO_HOME": str(temp_root / "qq"),
        "WECOM_TODO_HOME": str(temp_root / "wecom"),
        "USERPROFILE": str(temp_root),
        "HOME": str(temp_root),
        "APPDATA": str(roaming),
        "LOCALAPPDATA": str(local),
        "XDG_CONFIG_HOME": str(xdg_cfg),
        "XDG_DATA_HOME": str(xdg_data),
    })
    return env


def _run_git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed (code={proc.returncode})")
    return proc


def evaluate_tracks(repo_root: Path, track: str, private_suite: Path | None = None) -> dict[str, Any]:
    """Run inside the isolated interpreter. Publish only each evaluator's public DTO."""
    if track not in (*TRACKS, "all"):
        raise ValueError("Unknown RSI evaluation track")
    reports = {}
    if track in ("extraction", "all"):
        from . import eval_v2

        reports["extraction"] = eval_v2.evaluate(repo_root, private_suite=private_suite).to_dict()
    if track in ("agent_protocol", "all"):
        from . import agent_eval

        reports["agent_protocol"] = agent_eval.evaluate(repo_root=repo_root).to_dict()
    if track in ("frontend_ui", "all"):
        from . import ui_probe

        reports["frontend_ui"] = ui_probe.run_probe(repo_root=repo_root).to_dict()
    if track != "all":
        return reports[track]

    extraction = reports["extraction"]
    failed = [dict(item, track=name) for name, report in reports.items() for item in report.get("failed_cases", [])]
    failed.extend(dict(track="extraction", dimension="extraction_v1", id=case, detail="anchor regression")
                  for case in extraction["v1_anchor"]["failed_ids"])
    failed.extend(dict(track="frontend_ui", dimension="workbench", id=key, detail="UI check failed")
                  for key, passed in reports["frontend_ui"]["checks"].items() if not passed)
    return {
        "schema": "rsi-multi-eval-v1", "tracks": reports,
        "track_scores": {name: report["total_score"] for name, report in reports.items()},
        "v1_zero_regression": extraction["v1_zero_regression"], "v1_anchor": extraction["v1_anchor"],
        "llm_calls_total": extraction["llm_calls_total"], "failed_cases": failed,
    }


def _measurement(report: dict, target: str) -> dict:
    """Require complete, consistent evidence even for a deletion-only candidate."""
    if report["schema"] != "rsi-multi-eval-v1" or report.get("error") or report.get("errors"):
        raise ValueError("Invalid multi-track evaluation")
    tracks = report["tracks"]
    scores = {}
    for name in TRACKS:
        result = tracks[name]
        score = result["total_score"]
        if (type(score) not in (int, float) or not 0 <= score <= 100 or result.get("error")
                or result.get("errors") or score != report["track_scores"][name]):
            raise ValueError(f"Invalid {name} score")
        scores[name] = score
        if name == "frontend_ui":
            checks = result["checks"]
            if (result["metrics"]["errors"] != [] or not isinstance(checks, dict) or not checks
                    or any(type(value) is not bool for value in checks.values())):
                raise ValueError("UI probe did not complete cleanly")
        else:
            passed, total = result["passed_cases"], result["total_cases"]
            if (type(total) is not int or type(passed) is not int or not 0 <= passed <= total
                    or not total or not isinstance(result["dimensions"], dict) or not result["dimensions"]
                    or not isinstance(result["failed_cases"], list) or type(result["llm_calls_total"]) is not int
                    or result["llm_calls_total"] < 0):
                raise ValueError(f"Invalid {name} cases")
    extraction = tracks["extraction"]
    calls = extraction["llm_calls_total"]
    if type(report["llm_calls_total"]) is not int or calls != report["llm_calls_total"]:
        raise ValueError("Missing or invalid LLM call count")
    anchor = extraction["v1_anchor"]
    anchor_ok = (report["v1_zero_regression"] is True and extraction["v1_zero_regression"] is True
                 and anchor == report["v1_anchor"] and anchor["total_score"] == 100
                 and anchor["passed_cases"] == anchor["total_cases"] == 42 and anchor["failed_ids"] == [])
    if not isinstance(report["failed_cases"], list) or any(
        not isinstance(case["id"], str) for case in report["failed_cases"]
    ):
        raise ValueError("Invalid failed cases")
    return dict(report, total_score=scores[target], track_scores=scores, v1_zero_regression=anchor_ok,
                dimensions=tracks[target].get("dimensions", {}))


def run_frozen_eval_subprocess(
    worktree: Path,
    *,
    python_exe: str = sys.executable,
    private_suite: Path | None = None,
    track: str = "all",
    timeout: float | None = None,
) -> dict[str, Any]:
    """Start before importing bridge.config, which resolves runtime paths at import time."""
    with tempfile.TemporaryDirectory(prefix="beiyang-rsi-sub-") as tmp:
        env = _isolated_env(Path(tmp), worktree)
        cmd = [python_exe, "-B", "-c",
               "import json,sys; from pathlib import Path; from rsi.loop import evaluate_tracks; "
               "print(json.dumps(evaluate_tracks(Path.cwd(),sys.argv[1],"
               "Path(sys.argv[2]) if len(sys.argv)>2 else None),allow_nan=False))", track]
        if private_suite is not None:
            cmd.append(str(Path(private_suite).resolve()))
        proc = subprocess.run(
            cmd,
            cwd=str(worktree),
            env=env,
            timeout=timeout,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"{track} evaluation failed (code={proc.returncode}). Check fixtures and Playwright.")
        return json.loads(proc.stdout)


def run_verify_gate_subprocess(
    worktree: Path, *, quick: bool = True, python_exe: str = sys.executable,
    smoke: bool = False, timeout: float | None = None,
) -> bool:
    """A missing PowerShell, gate, or required smoke test is a failed gate."""
    script = worktree / "scripts" / "verify_gate.ps1"
    ps = shutil.which("powershell") or shutil.which("pwsh")
    if not ps or not script.is_file():
        return False
    commands = [[ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), "-PythonExe", python_exe]]
    if quick:
        commands[0].append("-Quick")
    elif smoke:
        commands.append([python_exe, "-m", "tests.smoke_beiyang"])
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="bg-") as tmp:
        env = _isolated_env(Path(tmp), worktree)
        for cmd in commands:
            remaining = None if timeout is None else max(0, timeout - (time.monotonic() - start))
            cwd = tmp if cmd[0] == ps else worktree
            proc = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, timeout=remaining)
            if proc.returncode:
                # Emit only known step labels. Test output may include machine paths.
                step = "smoke_beiyang" if cmd[0] != ps else "verify_gate"
                for label in ("git diff --check", "ruff check .", "wechat-cli build", "wechat-cli vitest",
                              "engineering invariants", "python full regression", "readable workspace demo",
                              "redacted --detect"):
                    if isinstance(proc.stderr, bytes) and f"Step '{label}' failed".encode() in proc.stderr:
                        step = label
                print(f"RSI verification failed at {step} (exit {proc.returncode})", file=sys.stderr)
                return False
    return True


def preflight(config: LoopConfig) -> str:
    """Read-only. Fail before opening feedback, the ledger, a branch or a worktree."""
    target_track(config.profile)
    if min(config.max_rounds, config.max_consecutive_rejects, config.max_wall_seconds) < 1 or config.max_diff_lines < 0:
        raise ValueError("Invalid RSI round, rejection, time or diff budget")
    repo = Path(config.repo_root).resolve()
    for value in (config.ledger_path, config.private_suite):
        if value is not None and Path(value).resolve().is_relative_to(repo):
            raise ValueError("RSI ledger and private suite must be outside the repository")
    base = _run_git(repo, "rev-parse", "--verify", "--end-of-options", f"{config.base_ref}^{{commit}}",
                    check=False)
    if base.returncode:
        raise ValueError("Invalid RSI base_ref: expected a committed Git revision")
    commit = base.stdout.strip()
    files = set(_run_git(repo, "ls-tree", "-r", "--name-only", commit, "--", *FROZEN_PATHS).stdout.splitlines())
    missing = sorted(set(FROZEN_PATHS) - files)
    if missing:
        raise ValueError(f"base_ref lacks the complete rsi/ baseline (missing {', '.join(missing)}). "
                         "Review and commit the baseline manually before running RSI.")
    if _run_git(repo, "status", "--porcelain", "--untracked-files=all").stdout:
        raise ValueError("Dirty working tree: review uncommitted changes before running RSI")
    return commit


def _fingerprint(worktree: Path, files: list[str]) -> dict[str, str]:
    result = {}
    for rel in files:
        file = worktree / rel
        result[rel] = sha256(file.read_bytes()).hexdigest() if file.is_file() else "deleted"
    return result


def _noop_proposer(worktree, brief, brief_json, brief_md):
    return "noop"


def _shell_proposer(proposer_cmd: str, deadline: float) -> Callable[[Path, dict[str, Any], Path, Path], str]:
    def propose(worktree: Path, brief: dict[str, Any], brief_json: Path, brief_md: Path) -> str:
        env = _isolated_env(brief_json.parent / "profile", worktree)
        env["RSI_BRIEF_JSON"] = str(brief_json)
        env["RSI_BRIEF_MD"] = str(brief_md)
        env["RSI_WORKTREE"] = str(worktree)
        env["RSI_ROUND"] = str(brief["round_index"])
        proc = subprocess.run(
            proposer_cmd,
            cwd=str(worktree),
            env=env,
            shell=True,
            timeout=max(0, deadline - time.monotonic()),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"proposer exited with code {proc.returncode}")
        return f"external proposer round {brief['round_index']}"

    return propose


def render_review_report(summary: LoopSummary) -> str:
    lines = [
        f"# 北洋工作台 RSI 进化实验报告 ({summary.run_id})",
        "",
        f"- **实验分支**: `{summary.branch}` ({'已保留待审阅' if summary.branch_kept else '无胜出改动已清理'})",
        f"- **基线提交**: `{summary.base_commit}` -> **最终提交**: `{summary.final_commit}`",
        f"- **优化靶点**: `{summary.profile}`",
        *[f"- `{name}` {score:.2f} → {summary.final_track_scores[name]:.2f}"
          for name, score in summary.start_track_scores.items()],
        f"- **总分变化**: `{summary.start_score:.2f}` -> `{summary.final_score:.2f}` "
        f"({summary.final_score - summary.start_score:+.2f})",
        f"- **模拟模型调用**: `{summary.start_llm_calls}` -> `{summary.final_llm_calls}`",
        f"- **轮次统计**: 共 `{summary.rounds_run}` 轮 | 保留 `{summary.kept_rounds}` | "
        f"回滚 `{summary.reverted_rounds}` | 守卫拦截 `{summary.blocked_rounds}`",
        f"- **停止原因**: `{summary.stop_reason}`",
        "",
        "## 逐轮记录",
        "",
        "| 轮次 | 决策 | 分数变化 | 改动行数 | 假设 | 判定理由 |",
        "|---:|---|---:|---:|---|---|",
    ]
    for rec in summary.records:
        lines.append(
            f"| {rec['round_index']} | `{rec['decision']}` | "
            f"{rec['baseline_score']:.2f} -> {rec['candidate_score']:.2f} ({rec['delta_score']:+.2f}) | "
            f"{rec['diff_lines']} | {rec['hypothesis']} | {rec['reason']} |"
        )
    if summary.branch_kept and summary.kept_rounds > 0:
        lines.extend([
            "",
            "## 人工审阅与合入命令",
            "",
            "```powershell",
            f"git diff {summary.base_commit}..{summary.branch}",
            f"git merge --no-ff {summary.branch}",
            "```",
        ])
    return "\n".join(lines) + "\n"


def run_evolution_loop(
    config: LoopConfig,
    *,
    proposer_cmd: str = "",
    proposer_mode: str = "",
    proposer_fn: Callable[[Path, dict[str, Any], Path, Path], str] | None = None,
    eval_fn: Callable[[Path], dict[str, Any]] | None = None,
    gate_fn: Callable[[Path, bool], bool] | None = None,
) -> LoopSummary:
    """Use a pinned baseline. Only verified wins advance the comparison point."""
    mode = proposer_mode or config.proposer_mode
    if mode not in ("", "noop") or sum((bool(mode), bool(proposer_cmd.strip()), proposer_fn is not None)) != 1:
        raise ValueError("Choose exactly one proposer: command, callback or noop")
    base_commit = preflight(config)
    repo = Path(config.repo_root).resolve()
    target = target_track(config.profile)
    ledger_path = (Path(config.ledger_path) if config.ledger_path is not None else default_ledger_path()).resolve()
    if ledger_path.is_relative_to(repo):
        raise ValueError("RSI ledger must be outside the repository")
    run_id = datetime.now(timezone.utc).strftime("rsi-%Y%m%d-%H%M%S-%f")
    branch = f"rsi/{run_id}-{config.profile}"
    deadline = time.monotonic() + config.max_wall_seconds
    propose = _noop_proposer if mode else proposer_fn or _shell_proposer(proposer_cmd, deadline)
    records = []
    consecutive_rejects = 0
    stop_reason = "max_rounds_reached"
    final_commit = base_commit
    branch_created = False
    branch_kept = False

    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError("wall budget exceeded")
        return seconds

    def evaluate():
        result = eval_fn(worktree) if eval_fn else run_frozen_eval_subprocess(
            worktree, python_exe=config.python_exe, private_suite=config.private_suite, timeout=remaining()
        )
        return _measurement(result, target)

    def verify(quick):
        if gate_fn:
            return gate_fn(worktree, quick) is True
        # A Git worktree omits ignored dependencies. Use a private copy, never
        # point the test runner or its caches into the user's installation.
        package = Path("third_party/wechat-cli")
        deps = package / "node_modules"
        if (worktree / package / "package.json").is_file() and not (worktree / deps).exists():
            if not (repo / deps).is_dir():
                return False
            shutil.copytree(repo / deps, worktree / deps, ignore=shutil.ignore_patterns(".vite", ".cache"))
        return run_verify_gate_subprocess(
            worktree, quick=quick, python_exe=config.python_exe, timeout=remaining(),
            smoke=target == "frontend_ui" or "bridge/mobile_todo_server.py" in guard.changed_files,
        )

    def inspect_candidate():
        result = check_candidate(
            worktree, base_ref=final_commit, profile=config.profile,
            max_diff_lines=config.max_diff_lines, expected_frozen_hashes=frozen, require_rsi_branch=True,
        )
        if result.branch != branch or _run_git(worktree, "rev-parse", "HEAD").stdout.strip() != final_commit:
            result.ok = False
            result.violations.append(dict(code="unexpected_head", detail="Proposer changed branch or HEAD"))
        return result

    with tempfile.TemporaryDirectory(prefix="rsi-wt-") as directory:
        worktree = Path(directory) / "repo"
        brief_dir = Path(directory) / "brief"
        brief_dir.mkdir()
        try:
            _run_git(repo, "worktree", "add", "-b", branch, str(worktree), base_commit)
            branch_created = True
            frozen = compute_frozen_hashes(worktree)
            if "MISSING" in frozen.values():
                raise ValueError("Missing frozen RSI files in baseline")
            try:
                start = current = evaluate()
            except (KeyError, TypeError, AttributeError, ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
                raise ValueError(f"Invalid multi-track RSI baseline ({type(exc).__name__})") from exc
            if not current["v1_zero_regression"]:
                raise ValueError("Baseline extraction_v1 must score 100.00 (42/42)")
            for index in range(1, config.max_rounds + 1):
                if time.monotonic() >= deadline:
                    stop_reason = "wall_budget_exceeded"
                    break
                if consecutive_rejects >= config.max_consecutive_rejects:
                    stop_reason = "consecutive_reject_brake"
                    break
                brief = dict(
                    run_id=run_id, round_index=index, max_rounds=config.max_rounds, profile=config.profile,
                    editable_patterns=TARGET_PROFILES[config.profile], frozen_paths=tuple(frozen),
                    baseline_eval=deepcopy(current), lessons=distill_lessons(load_records(ledger_path)),
                    feedback_summary=config.feedback_summary or {},
                )
                brief_json = brief_dir / f"round-{index}.json"
                brief_md = brief_dir / f"round-{index}.md"
                brief_json.write_text(json.dumps(brief, ensure_ascii=False, indent=2), encoding="utf-8")
                brief_md.write_text(render_brief_markdown(**brief), encoding="utf-8")
                proposal_failed = False
                try:
                    hypothesis = str(propose(worktree, brief, brief_json, brief_md) or f"round {index}")[:160]
                except Exception as exc:
                    # A callback is an external boundary. Never log its message or stdout.
                    hypothesis = f"proposer failure ({type(exc).__name__})"
                    proposal_failed = True
                guard = inspect_candidate()
                candidate = None
                passed = False
                regressed = None
                decision, reason = "revert", "no-op candidate (no files modified)"
                if not guard.ok:
                    decision = "blocked"
                    reason = "blocked by guardrail: " + ", ".join(sorted({v["code"] for v in guard.violations}))
                elif proposal_failed:
                    reason = hypothesis
                elif guard.changed_files:
                    stage = "evaluation"
                    try:
                        before = _fingerprint(worktree, guard.changed_files)
                        candidate = evaluate()
                        regressed = any(candidate["track_scores"][name] < current["track_scores"][name]
                                        for name in TRACKS if name != target)
                        decision_args = dict(
                            guardrail_ok=guard.ok, guardrail_violations=guard.violations,
                            changed_files=guard.changed_files, baseline_score=current["total_score"],
                            candidate_score=candidate["total_score"], baseline_llm_calls=current["llm_calls_total"],
                            candidate_llm_calls=candidate["llm_calls_total"], added_lines=guard.added_lines,
                            deleted_lines=guard.deleted_lines, v1_anchor_ok=candidate["v1_zero_regression"],
                            non_target_regressed=regressed,
                        )
                        # Only a potential win merits the full suite. A skipped gate never counts as passed.
                        preliminary, reason = decide_candidate(gate_passed=True, **decision_args)
                        if preliminary == "keep":
                            stage = "verification gate"
                            # The full script builds wechat-cli before checking invariants.
                            # A fresh worktree has no dist/ for the quick script to inspect.
                            passed = verify(not config.full_gate_on_keep) and config.full_gate_on_keep
                            decision, reason = decide_candidate(gate_passed=passed, **decision_args)
                            if decision == "keep":
                                remaining()
                                # Do not let a pre-staged change, a tool side effect, or an
                                # intervening edit ride along on an earlier evaluation.
                                guard = inspect_candidate()
                                if not guard.ok or _fingerprint(worktree, guard.changed_files) != before:
                                    guard.ok = False
                                    guard.violations.append(dict(code="candidate_changed", detail="Diff changed after eval"))
                                    decision, reason = "blocked", "candidate changed after evaluation"
                    except Exception as exc:
                        decision, reason = "revert", f"{stage} failed ({type(exc).__name__})"
                        passed = False

                previous_commit = final_commit
                if decision == "keep":
                    _run_git(worktree, "reset", "--mixed", final_commit)
                    _run_git(worktree, "add", "--", *guard.changed_files)
                    _run_git(worktree, "-c", "user.name=Beiyang RSI Bot", "-c", "user.email=rsi@local.invalid",
                             "commit", "-m", f"rsi({config.profile}/r{index}): {hypothesis[:72]}")
                    final_commit = _run_git(worktree, "rev-parse", "HEAD").stdout.strip()
                    branch_kept = True
                    consecutive_rejects = 0
                else:
                    consecutive_rejects += 1
                    if _run_git(worktree, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == branch:
                        _run_git(worktree, "reset", "--hard", final_commit)
                        _run_git(worktree, "clean", "-fd")
                    else:
                        stop_reason = "unexpected_branch"

                measured = candidate or current
                record = ExperimentRecord(
                    schema=LEDGER_SCHEMA, run_id=run_id, round_index=index, recorded_at=now_utc_iso(),
                    profile=config.profile, branch=branch, base_commit=previous_commit, candidate_commit=final_commit,
                    hypothesis=hypothesis, baseline_score=current["total_score"], candidate_score=measured["total_score"],
                    delta_score=round(measured["total_score"] - current["total_score"], 2),
                    baseline_llm_calls=current["llm_calls_total"], candidate_llm_calls=measured["llm_calls_total"],
                    diff_lines=guard.diff_lines, added_lines=guard.added_lines, deleted_lines=guard.deleted_lines,
                    changed_files=guard.changed_files, gate_passed=passed, guardrail_ok=guard.ok,
                    guardrail_violations=guard.violations, decision=decision, reason=reason,
                    failed_case_ids=[c["id"] for c in candidate["failed_cases"]] if candidate else [],
                    track=target, baseline_track_scores=current["track_scores"],
                    track_scores=candidate["track_scores"] if candidate else {},
                    v1_anchor_ok=candidate["v1_zero_regression"] if candidate else None,
                    non_target_regressed=regressed,
                )
                append_record(ledger_path, record)
                records.append(record.to_dict())
                if decision == "keep":
                    current = candidate
                if stop_reason == "unexpected_branch":
                    break
            branch_kept |= config.keep_branch_on_zero_wins
        finally:
            if branch_created:
                _run_git(repo, "worktree", "remove", "--force", str(worktree))
                if not branch_kept:
                    _run_git(repo, "branch", "-D", branch)

    return LoopSummary(
        run_id=run_id, branch=branch, branch_kept=branch_kept, base_commit=base_commit, final_commit=final_commit,
        profile=config.profile, start_score=start["total_score"], final_score=current["total_score"],
        start_llm_calls=start["llm_calls_total"], final_llm_calls=current["llm_calls_total"],
        rounds_run=len(records), kept_rounds=sum(r["decision"] == "keep" for r in records),
        reverted_rounds=sum(r["decision"] == "revert" for r in records),
        blocked_rounds=sum(r["decision"] == "blocked" for r in records),
        stop_reason=stop_reason, ledger_path=str(ledger_path), records=records, track=target,
        start_track_scores=start["track_scores"], final_track_scores=current["track_scores"],
    )
