"""Local-only redacted user correction feedback ledger for RSI.

Stores only structural signals and PII-scrubbed patterns outside the repository
(under <data_dir>/rsi/). Sources marked model='local' never persist even
redacted text snippets—only structural feature tags and reason codes.
"""

from __future__ import annotations

from collections import Counter, deque
from datetime import datetime, timezone
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
from threading import Lock
from typing import Any
from uuid import uuid4

from .json_files import write_json

LOGGER = logging.getLogger(__name__)

SCHEMA_VERSION = "rsi-feedback-v1"
PRIVATE_EVAL_SCHEMA = "rsi-private-eval-v1"
MAX_LOG_LINES = 5000
_LOG_LOCK = Lock()
_TRACKS = {
    "receipt_recovered": "extraction",
    "candidate_accepted": "extraction",
    "candidate_ignored": "extraction",
    "deadline_corrected": "extraction",
    "title_corrected": "extraction",
    "proposal_accepted": "agent_protocol",
    "proposal_ignored": "agent_protocol",
    "artifact_accepted": "agent_protocol",
    "artifact_rejected": "agent_protocol",
    "category_adopted": "frontend_ui",
}
_REASONS = ("gap", "similar", "capped", "accept", "ignore", "reject", "adopt",
            "manual_edit", "added", "changed", "cleared")
_PLATFORMS = ("wechat", "qq", "wecom", "import", "manual", "course")
_SOURCE_KINDS = ("group", "private", "self", "agent")

_URL_RE = re.compile(r"(?i)(?:https?://|www\.)\S+")
_EMAIL_RE = re.compile(r"(?ai)(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PATH_RE = re.compile(
    r"(?i)(?:[a-z]:[\\/]+(?:users|documents and settings)|/(?:users|home))[\\/]+[^\s\"'<>]+"
)
_SECRET_RE = re.compile(
    r"(?ai)(?:(?:sk-(?:proj-)?[\w-]{12,}|gh[pousr]_[\w]{20,}|github_pat_[\w]{20,}|"
    r"AKIA[A-Z0-9]{16}|AIza[\w-]{25,}|xox[baprs]-[\w-]{16,}|Bearer\s+[\w.+/=-]{10,})"
    r"|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----)"
)
_CHAT_ID_RE = re.compile(r"(?ai)(?:wxid_[\w-]+|(?<![\w.-])[\w.-]+@chatroom)")
_MENTION_RE = re.compile(r"@(?!(?:所有人|全体成员|全体)\b)[\w\u4e00-\u9fff·.-]+")
_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d[-\s]?\d{4}[-\s]?\d{4}(?!\d)")
_LONG_DIGITS_RE = re.compile(r"(?<!\d)\d{6,}(?!\d)")
_WS_RE = re.compile(r"\s+")

_NUMBERED_RE = re.compile(r"(?:^|[\s:：;；])(?:[(（]\d{1,2}[)）]|(?:\d{1,2}|[一二三四五六七八九十])[.．、)）](?!\d))")
_TIME_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}|\d{1,2}[月/]\d{1,2}[日号]?|\d{1,2}[:：]\d{2}|"
    r"今天|今晚|明天|明晚|后天|本周|下周|周[一二三四五六日天]|星期[一二三四五六日天]|截止|ddl",
    re.I,
)
_QUESTION_RE = re.compile(r"[?？]|请问|是不是|要不要|需不需要|能不能|可以吗|吗$")
_NEGATION_RE = re.compile(r"不用|无需|不必|取消|算了|先停|免交|不要")

_ACTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("submit", re.compile(r"提交|上交|补交|上传|交(?:作业|报告|材料|表|论文)")),
    ("register", re.compile(r"报名|登记|申请|预约")),
    ("attend", re.compile(r"参加|参会|到场|签到|打卡|出席")),
    ("fill", re.compile(r"填写|填报|填表|问卷|回执|接龙")),
    ("review", re.compile(r"复习|预习|核对|验收|检查|准备|整理")),
    ("meeting", re.compile(r"开会|例会|组会|汇报|答辩|面试|讲座")),
    ("complete", re.compile(r"完成|做完|写完|跑完|调试|编写|运行")),
    ("cancel", re.compile(r"取消|暂停|暂缓|延后|推迟")),
)

_OBJECT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("homework", re.compile(r"大作业|作业|习题|练习")),
    ("experiment", re.compile(r"实验")),
    ("report", re.compile(r"报告|论文|周报|日报|总结")),
    ("exam", re.compile(r"考试|测验|期中|期末|补考")),
    ("lecture", re.compile(r"讲座|分享会|宣讲会|沙龙|会议")),
    ("form", re.compile(r"表单|表格|问卷|收集表|报名表|申请表|回执|名单")),
    ("code", re.compile(r"代码|仓库|PR|合并|脚本|程序|算法", re.I)),
    ("material", re.compile(r"材料|文档|课件|PPT|PDF|附件|模板", re.I)),
)


def rsi_dir(db_path: Path) -> Path:
    folder = (Path(db_path).resolve().parent / "rsi").resolve()
    root = Path(__file__).resolve().parents[1]
    if (root / ".git").exists() and folder.is_relative_to(root):
        raise PermissionError("RSI feedback must stay outside the repository")
    return folder


def feedback_log_path(db_path: Path) -> Path:
    return rsi_dir(db_path) / "feedback.jsonl"


def private_eval_path(db_path: Path) -> Path:
    return rsi_dir(db_path) / "private_eval_cases.json"


def scrub_pii(text: str, *, max_len: int = 80) -> str:
    """Mask URLs, emails, paths, credentials, chat IDs, mentions and long numbers."""
    if not isinstance(text, str) or not text.strip():
        return ""
    cleaned = _SECRET_RE.sub("<SECRET>", text)
    cleaned = _URL_RE.sub("<URL>", cleaned)
    cleaned = _EMAIL_RE.sub("<EMAIL>", cleaned)
    cleaned = _PATH_RE.sub("<PATH>", cleaned)
    cleaned = _CHAT_ID_RE.sub("<CHAT>", cleaned)
    cleaned = _MENTION_RE.sub("@<USER>", cleaned)
    cleaned = _PHONE_RE.sub("<ID>", cleaned)
    cleaned = _LONG_DIGITS_RE.sub("<ID>", cleaned)
    cleaned = _WS_RE.sub(" ", cleaned).strip()
    return cleaned[:max_len]


def extract_structural_features(text: str) -> dict[str, Any]:
    raw = text if isinstance(text, str) else ""
    length = len(raw.strip())
    bucket = "short" if length <= 20 else "medium" if length <= 80 else "long"
    actions = [name for name, pat in _ACTION_PATTERNS if pat.search(raw)] or ["other"]
    objects = [name for name, pat in _OBJECT_PATTERNS if pat.search(raw)] or ["other"]
    return {
        "length_bucket": bucket,
        "has_numbered_list": len(_NUMBERED_RE.findall(raw)) >= 2,
        "has_time_anchor": bool(_TIME_RE.search(raw)),
        "has_question": bool(_QUESTION_RE.search(raw)),
        "has_negation": bool(_NEGATION_RE.search(raw)),
        "action_classes": actions,
        "object_classes": objects,
    }


def safe_features(value: Any) -> dict[str, Any]:
    """Project untrusted/legacy features onto the same closed vocabulary as the extractor."""
    raw = value if isinstance(value, dict) else {}

    def classes(key, patterns):
        labels = raw.get(key)
        return [name for name, _ in patterns if isinstance(labels, list) and name in labels] or ["other"]

    length = raw.get("length_bucket")
    return {
        "length_bucket": length if length in ("short", "medium", "long") else "unknown",
        "has_numbered_list": raw.get("has_numbered_list") is True,
        "has_time_anchor": raw.get("has_time_anchor") is True,
        "has_question": raw.get("has_question") is True,
        "has_negation": raw.get("has_negation") is True,
        "action_classes": classes("action_classes", _ACTION_PATTERNS),
        "object_classes": classes("object_classes", _OBJECT_PATTERNS),
    }


def safe_delta(kind: str, value: Any) -> dict[str, Any]:
    """Preserve only typed correction metadata for both ledger and offline readers."""
    raw = value if isinstance(value, dict) else {}
    if kind.startswith("artifact_"):
        action = raw.get("action")
        return {
            "action": action if action in ("explain", "organize", "draft", "check", "desktop") else "unknown",
            "stale": raw.get("stale") is True,
        }
    if kind == "category_adopted":
        bucket = raw.get("confidence_bucket")
        return {"confidence_bucket": bucket if bucket in ("low", "medium", "high") else "unknown"}
    if kind == "deadline_corrected" and raw.get("deadline_change") in ("added", "changed", "cleared"):
        return {"deadline_change": raw["deadline_change"]}
    length = raw.get("len_delta")
    if kind == "title_corrected" and type(length) is int and abs(length) <= 500:
        return {"len_delta": length}
    return {}


def _clean_signal(item: dict[str, Any]) -> dict[str, Any]:
    # Recheck every record at the storage boundary. Callers can mutate a built
    # dict, and a legacy ledger may contain extra keys or unsafe nested data.
    kind = item["kind"]
    local = item.get("local_only") is not False
    reason, source, platform = item.get("reason_code"), item.get("source_kind"), item.get("source_platform")
    keep_title = not local and kind in ("receipt_recovered", "candidate_ignored")
    keep_fragment = not local and kind == "receipt_recovered"
    payload = {
        "schema": SCHEMA_VERSION,
        "kind": kind,
        "reason_code": reason if reason in _REASONS else "",
        "source_kind": source if source in _SOURCE_KINDS else "unknown",
        "source_platform": platform if platform in _PLATFORMS else "unknown",
        "local_only": local,
        "features": safe_features(item.get("features")),
        "redacted_title": scrub_pii(item.get("redacted_title"), max_len=64) if keep_title else "",
        "redacted_fragment": scrub_pii(item.get("redacted_fragment")) if keep_fragment else "",
        "delta": safe_delta(kind, item.get("delta")),
    }
    digest_input = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    payload["signal_id"] = sha256(digest_input.encode("utf-8")).hexdigest()[:16]
    stamp = item.get("recorded_at")
    payload["recorded_at"] = stamp if isinstance(stamp, str) and re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00", stamp
    ) else datetime.now(timezone.utc).isoformat(timespec="seconds")
    return payload


def build_signal(
    *,
    kind: str,
    reason_code: str = "",
    source_kind: str = "unknown",
    source_platform: str = "wechat",
    local_only: bool = False,
    title: str = "",
    fragment: str = "",
    delta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create one privacy-safe feedback record. Never stores raw chat bodies."""
    if not isinstance(kind, str) or kind not in _TRACKS:
        raise ValueError("Unsupported RSI feedback kind")
    return _clean_signal({
        "kind": kind,
        "reason_code": reason_code,
        "source_kind": source_kind,
        "source_platform": source_platform,
        "local_only": local_only,
        "features": extract_structural_features(f"{title} {fragment}"),
        "redacted_title": title,
        "redacted_fragment": fragment,
        "delta": delta,
    })


def build_proposal_signal(*, accepted: bool, local_only: bool, title: str = "",
                          source_platform: str = "import") -> dict[str, Any]:
    if type(accepted) is not bool:
        raise ValueError("Expected a proposal decision")
    return build_signal(
        kind="proposal_accepted" if accepted else "proposal_ignored",
        reason_code="accept" if accepted else "ignore", source_kind="agent",
        source_platform=source_platform, local_only=local_only, title=title,
    )


def build_artifact_signal(*, accepted: bool, action: str, stale: bool, local_only: bool,
                          title: str = "", source_platform: str = "unknown") -> dict[str, Any]:
    if type(accepted) is not bool or type(stale) is not bool:
        raise ValueError("Expected an artifact decision and stale flag")
    return build_signal(
        kind="artifact_accepted" if accepted else "artifact_rejected",
        reason_code="accept" if accepted else "reject", source_kind="agent",
        source_platform=source_platform, local_only=local_only, title=title,
        delta={"action": action, "stale": stale},
    )


def build_category_signal(*, confidence: float, local_only: bool, title: str = "",
                          source_platform: str = "unknown") -> dict[str, Any]:
    bucket = "unknown"
    if type(confidence) in (float, int) and 0 <= confidence <= 1:
        bucket = "high" if confidence >= 0.8 else "medium" if confidence >= 0.5 else "low"
    return build_signal(
        kind="category_adopted", reason_code="adopt", source_kind="agent",
        source_platform=source_platform, local_only=local_only, title=title,
        delta={"confidence_bucket": bucket},
    )


def _known_signal(item: Any) -> bool:
    return (isinstance(item, dict) and item.get("schema") == SCHEMA_VERSION
            and isinstance(item.get("kind"), str) and item["kind"] in _TRACKS)


def record_signals(db_path: Path, signals: list[dict[str, Any]]) -> int:
    """Keep the latest signals after commit. Serialize read/replace across local writers."""
    incoming = deque(maxlen=MAX_LOG_LINES)
    count = 0
    for item in signals:
        if _known_signal(item):
            incoming.append(json.dumps(_clean_signal(item), ensure_ascii=False, sort_keys=True,
                                       separators=(",", ":")).encode("utf-8") + b"\n")
            count += 1
    if not count:
        return 0
    try:
        path = feedback_log_path(db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Lock a stable sibling, since replacement changes the ledger's file handle.
        with _LOG_LOCK, path.with_suffix(".lock").open("a+b") as lock:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX)
            keep = MAX_LOG_LINES - len(incoming)
            previous = deque(maxlen=keep)
            if keep and path.is_file():
                with path.open("rb") as fh:
                    previous.extend(fh)
            tmp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
            try:
                with tmp.open("xb") as fh:
                    fh.writelines(previous)
                    if previous and not previous[-1].endswith(b"\n"):
                        fh.write(b"\n")
                    fh.writelines(incoming)
                tmp.replace(path)
            finally:
                tmp.unlink(missing_ok=True)
    except OSError as exc:
        LOGGER.warning("Failed to append RSI feedback (%s)", type(exc).__name__)
        return 0
    return count


def load_signals(db_path: Path) -> list[dict[str, Any]]:
    path = feedback_log_path(db_path)
    if not path.is_file():
        return []
    with _LOG_LOCK, path.open("rb") as fh:
        lines = deque(fh, maxlen=MAX_LOG_LINES)
    records = []
    for line in lines:
        try:
            item = json.loads(line)
        except (ValueError, RecursionError):
            LOGGER.warning("Skipped malformed RSI feedback record")
            continue
        if _known_signal(item):
            records.append(_clean_signal(item))
    return records


def summarize(db_path: Path) -> dict[str, Any]:
    """Return redacted aggregate diagnostics suitable for local API & CLI."""
    records = load_signals(db_path)
    by_kind = Counter(r.get("kind", "unknown") for r in records)
    by_track = dict.fromkeys(_TRACKS.values(), 0)
    for kind, count in by_kind.items():
        by_track[_TRACKS[kind]] += count
    by_reason = Counter(r.get("reason_code", "") for r in records if r.get("reason_code"))
    by_source = Counter(r.get("source_kind", "unknown") for r in records)
    patterns = Counter(
        f"{r.get('kind')}:{r.get('reason_code') or '-'}:"
        f"{','.join(r.get('features', {}).get('action_classes', ['other']))}:"
        f"{','.join(r.get('features', {}).get('object_classes', ['other']))}"
        for r in records
    )
    local_only_count = sum(1 for r in records if r.get("local_only"))
    return {
        "schema": SCHEMA_VERSION,
        "total_signals": len(records),
        "deduped_signal_count": len({r["signal_id"] for r in records}),
        "by_track": by_track,
        "local_only_count": local_only_count,
        "by_kind": dict(by_kind),
        "by_reason": dict(by_reason),
        "by_source_kind": dict(by_source),
        "top_patterns": [{"pattern": p, "count": c} for p, c in patterns.most_common(10)],
        "private_eval_exists": private_eval_path(db_path).is_file(),
    }


def export_private_eval_cases(db_path: Path, *, include_local_only: bool = False) -> dict[str, Any]:
    """Convert redacted local signals into an offline private regression pack outside the repo."""
    if type(include_local_only) is not bool:
        raise ValueError("include_local_only must be boolean")
    records = load_signals(db_path)
    seen: set[str] = set()
    cases: list[dict[str, Any]] = []
    skipped_local_only = 0
    for rec in records:
        if rec.get("local_only") and not include_local_only:
            skipped_local_only += 1
            continue
        sid = str(rec.get("signal_id", ""))
        if not sid or sid in seen:
            continue
        seen.add(sid)
        kind = rec.get("kind", "")
        title = rec.get("redacted_title", "")
        fragment = rec.get("redacted_fragment", "")
        case = {key: rec[key] for key in ("kind", "reason_code", "source_kind", "local_only", "features", "delta")}
        case["id"] = f"priv-signal-{sid}"
        if kind == "receipt_recovered" and title and fragment:
            case.update(kind="expect_extract", text=fragment, expected_title=title)
        elif kind == "candidate_ignored" and title:
            case.update(kind="expect_noise_review", redacted_title=title)
        cases.append(case)

    out_path = private_eval_path(db_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    write_json(
        out_path,
        {
            "schema": PRIVATE_EVAL_SCHEMA,
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "case_count": len(cases),
            "skipped_local_only": skipped_local_only,
            "cases": cases,
        },
    )
    return {
        "schema": PRIVATE_EVAL_SCHEMA,
        "case_count": len(cases),
        "skipped_local_only": skipped_local_only,
        "filename": out_path.name,
    }


def task_source_is_local_only(db, task_uuid: str) -> bool:
    from .task_service import local_only_task_ids

    return task_uuid in local_only_task_ids(db)
