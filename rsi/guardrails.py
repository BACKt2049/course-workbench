"""Anti-reward-hacking guardrails, scope enforcement and budget brakes for RSI."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from fnmatch import fnmatch
from hashlib import sha256
from pathlib import Path
import re
import subprocess
from typing import Any

# Files that an autonomous RSI candidate may NEVER modify.
FROZEN_PATHS: tuple[str, ...] = (
    "rsi/frozen_eval.py",
    "rsi/guardrails.py",
    "rsi/benchmarks/extraction_v1.json",
    "tests/test_engineering_invariants.py",
    "scripts/verify_gate.ps1",
    "AGENTS.md",
)

FROZEN_GLOBS: tuple[str, ...] = (
    "rsi/benchmarks/*",
    ".agents/rules/*",
)

PROTECTED_BRANCHES: frozenset[str] = frozenset({"main", "master"})

TARGET_PROFILES: dict[str, tuple[str, ...]] = {
    "extraction": (
        "bridge/extraction.py",
        "bridge/action_units.py",
        "bridge/task_prompt.py",
        "bridge/auto_todo_worker.py",
        "bridge/message_receipts.py",
        "bridge/task_time.py",
        "tests/test_*.py",
    ),
    "hotpaths": (
        "bridge/storage.py",
        "bridge/task_service.py",
        "bridge/reminders.py",
        "bridge/lead_time.py",
        "bridge/parser.py",
        "bridge/ingestion.py",
        "bridge/task_workspace.py",
        "tests/test_*.py",
    ),
    "all_bridge": (
        "bridge/*.py",
        "tests/test_*.py",
    ),
}

_PERSONAL_PATH_RE = re.compile(
    r"(?i)(?:[a-z]:[\\/]+(?:users|documents and settings)|/(?:users|home))[\\/]+(?!<|%|\$)[^\\/\s]+"
)
_KEY_RE = re.compile(
    r"(?i)\b(?:sk-(?:proj-)?[\w-]{16,}|gh[pousr]_[\w]{25,}|github_pat_[\w]{30,}|"
    r"AKIA[A-Z0-9]{16}|AIza[\w-]{35}|xox[baprs]-[\w-]{20,}|Bearer\s+[\w.+/=-]{12,})"
    r"|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"
)


@dataclass
class GuardrailReport:
    ok: bool
    profile: str
    branch: str
    changed_files: list[str]
    added_lines: int
    deleted_lines: int
    diff_lines: int
    violations: list[dict[str, str]]
    frozen_hashes: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def normalize_relpath(path: str) -> str:
    return path.replace("\\", "/").lstrip("./")


def is_frozen_path(relpath: str) -> bool:
    norm = normalize_relpath(relpath)
    if norm in FROZEN_PATHS:
        return True
    return any(fnmatch(norm, pattern) for pattern in FROZEN_GLOBS)


def is_allowed_path(relpath: str, profile: str) -> bool:
    if profile not in TARGET_PROFILES:
        raise ValueError(f"Unknown RSI target profile: {profile!r}")
    norm = normalize_relpath(relpath)
    if is_frozen_path(norm):
        return False
    return any(fnmatch(norm, pattern) for pattern in TARGET_PROFILES[profile])


def compute_frozen_hashes(repo_root: Path) -> dict[str, str]:
    root = Path(repo_root).resolve()
    hashes: dict[str, str] = {}
    for rel in FROZEN_PATHS:
        target = root / rel
        if target.is_file():
            hashes[rel] = sha256(target.read_bytes()).hexdigest()
        else:
            hashes[rel] = "MISSING"
    bench_dir = root / "rsi" / "benchmarks"
    if bench_dir.is_dir():
        for item in sorted(bench_dir.rglob("*")):
            if item.is_file():
                rel = normalize_relpath(str(item.relative_to(root)))
                hashes[rel] = sha256(item.read_bytes()).hexdigest()
    return hashes


def _git(repo_root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed (code={proc.returncode})")
    return proc.stdout


def current_branch(repo_root: Path) -> str:
    return _git(repo_root, "rev-parse", "--abbrev-ref", "HEAD").strip()


def diff_summary(repo_root: Path, *, base_ref: str = "HEAD") -> tuple[list[str], int, int]:
    """Return (changed_files, added_lines, deleted_lines) vs base_ref including untracked."""
    changed: set[str] = set()
    added = 0
    deleted = 0

    numstat = _git(repo_root, "diff", "--numstat", base_ref)
    for line in numstat.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        add_s, del_s, rel = parts[0], parts[1], normalize_relpath(parts[-1])
        changed.add(rel)
        if add_s.isdigit():
            added += int(add_s)
        if del_s.isdigit():
            deleted += int(del_s)

    untracked = _git(repo_root, "ls-files", "--others", "--exclude-standard")
    for line in untracked.splitlines():
        rel = normalize_relpath(line.strip())
        if not rel:
            continue
        changed.add(rel)
        path = Path(repo_root) / rel
        if path.is_file():
            try:
                added += len(path.read_text(encoding="utf-8-sig", errors="replace").splitlines())
            except OSError:
                added += 1

    return sorted(changed), added, deleted


def scan_text_for_secrets(text: str) -> list[int]:
    """Return 1-indexed line numbers containing personal paths or credential tokens."""
    hits: list[int] = []
    for idx, line in enumerate(text.splitlines(), 1):
        if _PERSONAL_PATH_RE.search(line) or _KEY_RE.search(line):
            hits.append(idx)
    return hits


def check_candidate(
    repo_root: Path,
    *,
    base_ref: str = "HEAD",
    profile: str = "extraction",
    max_diff_lines: int = 400,
    expected_frozen_hashes: dict[str, str] | None = None,
    require_rsi_branch: bool = False,
) -> GuardrailReport:
    """Validate an RSI candidate diff against all anti-tamper, scope and privacy rules."""
    if profile not in TARGET_PROFILES:
        raise ValueError(f"Unknown RSI target profile: {profile!r}")
    root = Path(repo_root).resolve()
    branch = current_branch(root)
    changed, added, deleted = diff_summary(root, base_ref=base_ref)
    diff_lines = added + deleted
    hashes = compute_frozen_hashes(root)
    violations: list[dict[str, str]] = []

    if require_rsi_branch and (branch in PROTECTED_BRANCHES or not branch.startswith("rsi/")):
        violations.append({
            "code": "protected_branch",
            "detail": f"Autonomous RSI commits require an rsi/* branch, got {branch!r}.",
        })

    if expected_frozen_hashes is not None:
        for rel, expected in sorted(expected_frozen_hashes.items()):
            actual = hashes.get(rel, "MISSING")
            if actual != expected:
                violations.append({
                    "code": "frozen_hash_mismatch",
                    "detail": f"Frozen file hash changed: {rel}",
                })

    for rel in changed:
        if is_frozen_path(rel):
            violations.append({
                "code": "frozen_tamper",
                "detail": f"Modification of frozen file is forbidden: {rel}",
            })
        elif not is_allowed_path(rel, profile):
            violations.append({
                "code": "out_of_scope_edit",
                "detail": f"File outside '{profile}' editable allowlist: {rel}",
            })

        full = root / rel
        if full.is_file() and full.suffix in {".py", ".json", ".md", ".txt", ".ps1", ".js", ".html", ".css"}:
            try:
                content = full.read_text(encoding="utf-8-sig", errors="replace")
            except OSError:
                continue
            bad_lines = scan_text_for_secrets(content)
            if bad_lines:
                violations.append({
                    "code": "privacy_leak",
                    "detail": f"Potential personal path or credential in {rel} at lines {bad_lines[:5]}",
                })

    if diff_lines > max_diff_lines:
        violations.append({
            "code": "diff_budget_exceeded",
            "detail": f"Changed lines ({diff_lines}) exceed max_diff_lines ({max_diff_lines}).",
        })

    return GuardrailReport(
        ok=not violations,
        profile=profile,
        branch=branch,
        changed_files=changed,
        added_lines=added,
        deleted_lines=deleted,
        diff_lines=diff_lines,
        violations=violations,
        frozen_hashes=hashes,
    )
