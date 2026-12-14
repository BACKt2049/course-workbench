"""QQ-specific reminders and due_ts, using the shared deadline parser and ordering."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Iterable

from bridge.lead_time import (
    CN_DIGIT_MAP as CN_DIGIT_MAP,
    build_lead_time as _build_lead_time,
    WEEKDAY_MAP as WEEKDAY_MAP,
    parse_deadline_datetime as parse_deadline_datetime,
    task_lead_sort_key as _shared_sort_key,
)

LEAD_7_KEYWORDS: tuple[str, ...] = (
    "[竞赛/活动]",
    "大赛",
    "竞赛",
    "冬令营",
    "夏令营",
    "创业营",
    "申请",
    "作品",
    "截稿",
    "提交",
    "调研报告",
    "实践报告",
    "实验报告",
    "报告",
    "presentation",
    "ppt",
    "论文",
    "蓝桥杯",
    "美赛",
    "kaggle",
    "挑战杯",
    "三创赛",
    "黑客松",
    "hackathon",
)

# 3-day lead time: registrations, interviews, exams, ticketing, renewals, printing, forms, payments
LEAD_3_KEYWORDS: tuple[str, ...] = (
    "报名",
    "面试",
    "考试",
    "cet",
    "四级",
    "六级",
    "口语",
    "上机",
    "抢票",
    "抢课",
    "选课",
    "续费",
    "到期",
    "打印",
    "汇报",
    "填表",
    "补录",
    "缴费",
    "答辩",
    "测验",
    "月考",
    "期中",
    "期末",
    "笔试",
)


@dataclass
class LeadTimeInfo:
    has_deadline: bool
    deadline_iso: str
    deadline_date: str
    deadline_time: str
    deadline_display: str
    due_ts: int | None
    lead_days: int
    lead_category: str  # competition | registration | standard | none
    early_start_date: str
    days_left: int | None
    hours_left: float | None
    is_expired: bool
    is_in_advance_window: bool
    advance_badge: str
    effective_action_date: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def classify_lead_days(
    *,
    title: str = "",
    detail: str = "",
    due_text: str = "",
    category: str = "",
    has_deadline: bool = True,
) -> tuple[int, str]:
    """Return `(lead_days, lead_category)` according to task nature."""
    if not has_deadline:
        return 0, "none"

    primary_blob = f"{title} {due_text} {category}".strip().lower()
    if any(kw in primary_blob for kw in LEAD_7_KEYWORDS):
        return 7, "competition"
    if any(kw in primary_blob for kw in LEAD_3_KEYWORDS):
        return 3, "registration"
    return 1, "standard"


def _normalize_task_dict(task: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": int(task.get("id") or 0),
        "title": str(task.get("title") or "").strip(),
        "detail": str(task.get("detail") or "").strip(),
        "due_text": str(task.get("due_text") or task.get("deadline") or "").strip(),
        "priority": str(task.get("priority") or "medium").strip().lower(),
        "status": str(task.get("status") or "pending").strip().lower(),
        "category": str(task.get("category") or "").strip(),
        "created_at": str(task.get("created_at") or "").strip(),
    }


def evaluate_task_lead_time(
    task: dict[str, Any],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute structured lead-time advance-alert metadata for a task dict."""
    cur_now = now or datetime.now()
    f = _normalize_task_dict(task)

    has_plan = task.get("scheduled_date") or task.get("starts_at") or task.get("decision") == "candidate"
    parsed = parse_deadline_datetime(
        due_text=f["due_text"],
        title="" if has_plan else f["title"],
        detail="" if has_plan else f["detail"],
        now=cur_now,
        created_at=f["created_at"],
        range_mode="start",
    )

    lead = classify_lead_days(
        title=f["title"],
        detail=f["detail"],
        due_text=f["due_text"],
        category=f["category"],
        has_deadline=True,
    )

    info = _build_lead_time(parsed, lead, f["status"] == "done", cur_now)
    info["due_ts"] = int(parsed[1].timestamp()) if parsed[1] else None
    # QQ cards also show remaining hours for a date without an explicit time.
    if info["is_in_advance_window"] and info["days_left"] == 0:
        hours = info["hours_left"]
        if hours >= 1.0:
            info["advance_badge"] = f"🚨 今天截止 · 剩 {int(round(hours))} 小时"
        elif hours > 0:
            info["advance_badge"] = f"🚨 今天截止 · 剩 {max(1, int(round(hours * 60)))} 分钟"
        else:
            info["advance_badge"] = "🚨 今天截止"
    return info


def task_lead_sort_key(
    task: dict[str, Any],
    *,
    now: datetime | None = None,
    lead_time: dict[str, Any] | None = None,
) -> tuple[Any, ...]:
    """Sort key keeping pending tasks prioritized by lead-time urgency and completed tasks at bottom."""
    cur_now = now or datetime.now()
    f = _normalize_task_dict(task)
    lt = lead_time if lead_time is not None else evaluate_task_lead_time(task, now=cur_now)

    return _shared_sort_key(f, now=cur_now, lead_time=lt)


def sort_tasks_with_lead_time(
    tasks: Iterable[dict[str, Any]],
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    cur_now = now or datetime.now()
    return sorted(tasks, key=lambda t: task_lead_sort_key(t, now=cur_now))
