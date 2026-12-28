"""Extend the immutable v1 guard without changing its profiles or global state."""

from __future__ import annotations

from fnmatch import fnmatchcase
from hashlib import sha256
from pathlib import Path

from . import guardrails as v1

TRACKS = ("extraction", "agent_protocol", "frontend_ui")
TARGET_PROFILES = {
    **v1.TARGET_PROFILES,
    "agent_protocol": (
        "bridge/agent_protocol.py", "bridge/workbench_cli.py", "bridge/task_api.py",
        "tests/test_agent_protocol.py",
    ),
    "frontend_ui": (
        "bridge/workbench.html", "bridge/tju/agent_surface.js", "bridge/tju/workbench.css",
        "bridge/mobile_todo_server.py", "tests/test_ui_rsi_live.py",
    ),
}
FROZEN_PATHS = (*v1.FROZEN_PATHS,
    "rsi/track_guardrails.py", "rsi/agent_eval.py", "rsi/eval_v2.py", "rsi/ui_eval.py",
    "rsi/ui_probe.py", "rsi/benchmarks/extraction_v2.json", "rsi/benchmarks/agent_affinity_v1.json",
    "rsi/__main__.py", "rsi/loop.py", "rsi/ledger.py", "rsi/__init__.py", "tests/smoke_beiyang.py",
)


def target_track(profile: str) -> str:
    if profile not in TARGET_PROFILES:
        raise ValueError(f"Unknown RSI target profile: {profile!r}")
    return profile if profile in TRACKS else "extraction"


def is_frozen_path(path: str) -> bool:
    path = path.replace("\\", "/").removeprefix("./")
    return path in FROZEN_PATHS or v1.is_frozen_path(path) or any(
        fnmatchcase(path, pattern) for pattern in v1.FROZEN_GLOBS
    )


def is_allowed_path(path: str, profile: str) -> bool:
    target_track(profile)
    path = path.replace("\\", "/").removeprefix("./")
    if is_frozen_path(path) or ".." in path.split("/"):
        return False
    if profile in v1.TARGET_PROFILES:
        return v1.is_allowed_path(path, profile)
    return path in TARGET_PROFILES[profile]


def compute_frozen_hashes(repo_root: Path) -> dict[str, str]:
    hashes = v1.compute_frozen_hashes(repo_root)
    for rel in FROZEN_PATHS:
        if rel not in hashes:
            path = Path(repo_root) / rel
            hashes[rel] = sha256(path.read_bytes()).hexdigest() if path.is_file() else "MISSING"
    return hashes


def check_candidate(
    repo_root: Path, *, base_ref: str = "HEAD", profile: str = "extraction",
    max_diff_lines: int = 400, expected_frozen_hashes: dict[str, str] | None = None,
    require_rsi_branch: bool = False,
) -> v1.GuardrailReport:
    target_track(profile)
    extended = profile not in v1.TARGET_PROFILES
    report = v1.check_candidate(
        repo_root, base_ref=base_ref, profile="all_bridge" if extended else profile,
        max_diff_lines=max_diff_lines, require_rsi_branch=require_rsi_branch,
    )
    report.profile = profile
    # For new profiles replace only v1's allowlist decision, never its other checks.
    violations = [v for v in report.violations if not (extended and v["code"] == "out_of_scope_edit")]
    report.frozen_hashes = compute_frozen_hashes(repo_root)
    for rel, expected in (expected_frozen_hashes or {}).items():
        if report.frozen_hashes.get(rel, "MISSING") != expected:
            violations.append(dict(code="frozen_hash_mismatch", detail=f"Frozen file hash changed: {rel}"))

    # v1 normalizes leading dots and Git may abbreviate renames. Verify literal paths too.
    tracked = v1._git(repo_root, "diff", "--no-renames", "--name-only", "-z", base_ref, "--")
    new = v1._git(repo_root, "ls-files", "--others", "--exclude-standard", "-z")
    literal = set((tracked + new).split("\0")) - {""}
    if literal != set(report.changed_files):
        violations.append(dict(code="ambiguous_path", detail="Diff paths must be literal and unambiguous"))
    for rel in report.changed_files:
        if is_frozen_path(rel) and not v1.is_frozen_path(rel):
            violations.append(dict(code="frozen_tamper", detail=f"Modification of frozen file is forbidden: {rel}"))
        elif extended and not is_allowed_path(rel, profile) and not v1.is_frozen_path(rel):
            violations.append(dict(code="out_of_scope_edit", detail=f"Outside {profile} allowlist: {rel}"))
        elif (Path(repo_root) / rel).is_symlink():
            violations.append(dict(code="unsafe_path", detail="Candidate cannot replace files with symlinks"))
    report.violations = violations
    report.ok = not violations
    return report
