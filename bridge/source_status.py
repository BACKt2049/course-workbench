"""Per-read diagnostics. Keep the list API without mutable state on shared clients."""

import re
from typing import TypeVar
from urllib.error import HTTPError, URLError

T = TypeVar("T")


class SourceProbeError(ValueError):
    """A built-in source probe reported a failure before any messages could be read."""

    def __init__(self, reason):
        super().__init__("QQ 尚未连接")
        self.reason = reason if re.fullmatch(r"HTTP \d{3}|[A-Za-z]+(?:Error|Exception)", str(reason)) else "unavailable"


def error_kind(exc: Exception) -> str:
    # Exception messages and remote response bodies can contain credentials or chat data.
    if isinstance(exc, SourceProbeError):
        return f"qq_probe: {exc.reason}"
    if isinstance(exc, HTTPError):
        return f"HTTP {int(exc.code)}"
    if isinstance(exc, URLError) and isinstance(exc.reason, Exception):
        return type(exc.reason).__name__
    return type(exc).__name__


class FetchBatch(list[T]):
    """Messages plus the outcome of independent reads in this call only."""

    def __init__(self):
        super().__init__()
        self.failures: list[str] = []
        self.completed = 0

    def fail(self, operation: str, exc: Exception):
        # Callers use fixed operation names and ordinals, never peer identifiers or paths.
        self.failures.append(f"{operation}: {error_kind(exc)}")

    @property
    def meta(self):
        partial = bool(self.failures and (self.completed or self))
        return dict(ok=not self.failures, partial=partial, failed_count=len(self.failures),
                    status="partial" if partial else "failed" if self.failures else "success",
                    failures=self.failures.copy())


def fetch_incomplete(meta):
    return bool(meta.get("ok") is False or meta.get("partial") or meta.get("partial_failure")
                or meta.get("failed_count") or meta.get("failures")
                or meta.get("status") in ("partial", "failed"))


def fetch_failures(meta):
    # Third-party adapters may return free-form error text. Only our operation codes are loggable.
    return [code for code in meta.get("failures") or [] if isinstance(code, str) and re.fullmatch(
        r"(?:group_history|private_history|group_list|private_list|login_info|onebot|local_db|local_db_pages|"
        r"drop_file|drop_jsonl|callback|drop|uia)(?:\[\d+\])?: (?:HTTP \d{3}|[A-Za-z]+(?:Error|Exception))", code
    )]


def fetch_summary(meta):
    if not fetch_incomplete(meta):
        return ""
    reasons = "、".join(fetch_failures(meta)[:3])
    return f"拉取失败 {meta.get('failed_count') or 1} 处" + (f"（{reasons}）" if reasons else "")


def sync_summary(row):
    """Build a tooltip without echoing historical free text, model names or paths."""
    from .llm_client import LLMOutputError

    text = row["summary"] or ""
    reasons = ("微信拉取正常，部分批次 AI 提炼异常", "数据源离线", "刷新失败，使用已有快照", "部分会话拉取失败")
    reason = next((prefix for prefix in reasons if text.startswith(prefix)), "")
    codes = sorted({code for code in re.findall(r"ValueError:([a-z_]+)", text) if code in LLMOutputError.messages})
    unit = "个会话" if row["trigger_type"] == "auto_worker" else "批"
    counts = f"检查 {row['bundles_scanned']} {unit}，新增 {row['new_tasks_count']} 项"
    return " · ".join(filter(None, [reason, *("ValueError:" + code for code in codes), counts]))


def scan_report(meta, mode, messages, filtered, evaluated, batches, added, errors, elapsed, dry_run, summary):
    problem = fetch_summary(meta)
    ok = not problem and (not errors or len(errors) < batches)
    return {
        "ok": ok,
        "status": "success" if ok else "partial" if messages or meta.get("partial") else "failed",
        "failed_count": meta.get("failed_count", int(bool(problem))),
        "failures": fetch_failures(meta),
        "source_mode": mode,
        "fetched_count": len(messages),
        "filtered_noise_count": filtered,
        "groups_evaluated": len(evaluated),
        "added_count": len(added),
        "added_tasks": added,
        "llm_errors": errors,
        "elapsed_ms": elapsed,
        "dry_run": dry_run,
        "message": summary + (" " + problem if problem else ""),
    }
