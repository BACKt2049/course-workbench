"""UI-RSI evaluator scoring AI affordance, layout hygiene, interaction & visual craft.

Designed to work with Ego Browser (`ego-browser nodejs`) so real rendered
snapshots (`page.snapshot()`), multi-viewport geometry, interactive workflows
and screenshots are captured and scored reproducibly without touching real DBs.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
from typing import Any


@dataclass
class UiEvalScore:
    schema: str
    round_label: str
    total_score: float
    ai_affordance: float
    layout_hygiene: float
    interaction_e2e: float
    visual_craft: float
    checks: dict[str, bool]
    metrics: dict[str, Any]
    findings: list[str]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def score_telemetry(round_label: str, telemetry: dict[str, Any]) -> UiEvalScore:
    """Compute a deterministic 0-100 UI-RSI score from Ego Browser telemetry."""
    snap = telemetry.get("agent_snapshot") or {}
    desktop = telemetry.get("desktop") or {}
    narrow = telemetry.get("narrow") or {}
    inter = telemetry.get("interaction") or {}
    ego_snap = str(telemetry.get("ego_snapshot_text") or "")
    ego_lines = [ln for ln in ego_snap.splitlines() if ln.strip()]

    checks: dict[str, bool] = {}
    findings: list[str] = []

    # 1. AI Affordance (35 pts)
    items = snap.get("items") if isinstance(snap.get("items"), list) else []
    checks["snapshot_schema_valid"] = (
        snap.get("schema") == "beiyang-agent-snapshot-v1"
        and bool(snap.get("version_seq"))
        and isinstance(snap.get("ownership_summary"), dict)
        and len(items) >= 4
        and all(
            isinstance(it.get("ref"), str)
            and it["ref"].startswith("@T")
            and isinstance(it.get("allowed_actions"), list)
            and bool(it.get("ownership"))
            for it in items
        )
    )
    checks["zero_anonymous_controls"] = int(desktop.get("anonymous_controls", 99)) == 0
    checks["dom_semantic_hooks"] = (
        int(desktop.get("semantic_task_cards", 0)) >= 4
        and int(desktop.get("semantic_action_buttons", 0)) >= 4
    )
    checks["ego_snapshot_readable"] = (
        "@T101" in ego_snap
        and ("待我拍板" in ego_snap or "AI 协作中" in ego_snap)
        and 10 <= len(ego_lines) <= 260
    )

    ai_score = 0.0
    if checks["snapshot_schema_valid"]:
        ai_score += 10.0
    else:
        findings.append("window.__BEIYANG_SNAPSHOT__() schema or @T handles incomplete")
    if checks["zero_anonymous_controls"]:
        ai_score += 10.0
    else:
        findings.append(f"Found {desktop.get('anonymous_controls')} anonymous controls without aria-label/text")
    if checks["dom_semantic_hooks"]:
        ai_score += 8.0
    else:
        findings.append("Task cards or action buttons missing data-by-ref / data-by-action attributes")
    if checks["ego_snapshot_readable"]:
        ai_score += 7.0
    else:
        findings.append(f"Ego page.snapshot() compactness/semantic markers missed (lines={len(ego_lines)})")

    # 2. Layout Hygiene (25 pts)
    checks["desktop_no_overflow"] = int(desktop.get("overflow_px", 99)) <= 1
    checks["desktop_zero_errors"] = len(desktop.get("errors") or []) == 0
    checks["desktop_above_fold"] = bool(desktop.get("above_fold_ready"))
    checks["narrow_no_overflow"] = int(narrow.get("overflow_px", 99)) <= 1
    checks["narrow_zero_errors"] = len(narrow.get("errors") or []) == 0

    layout_score = 0.0
    if checks["desktop_no_overflow"]:
        layout_score += 6.0
    else:
        findings.append(f"Desktop horizontal overflow: {desktop.get('overflow_px')}px")
    if checks["desktop_zero_errors"]:
        layout_score += 4.0
    else:
        findings.append(f"Desktop JS/console errors: {desktop.get('errors')}")
    if checks["desktop_above_fold"]:
        layout_score += 3.0
    else:
        findings.append("Key controls (header/status/list) not cleanly visible above the fold at 1440x900")
    if checks["narrow_no_overflow"]:
        layout_score += 8.0
    else:
        findings.append(f"Narrow (728px) horizontal overflow: {narrow.get('overflow_px')}px")
    if checks["narrow_zero_errors"]:
        layout_score += 4.0
    else:
        findings.append(f"Narrow JS/console errors: {narrow.get('errors')}")

    # 3. Interactive Workflow Integrity (25 pts)
    checks["filter_ownership_works"] = bool(inter.get("filter_changed_count"))
    checks["drawer_evidence_diff_visible"] = bool(inter.get("drawer_opened")) and bool(
        inter.get("has_evidence_and_diff")
    )
    checks["approval_updates_snapshot_and_rsi"] = (
        bool(inter.get("version_seq_bumped"))
        and bool(inter.get("review_count_decremented"))
        and int(inter.get("rsi_signals_after", 0)) > int(inter.get("rsi_signals_before", 0))
    )
    checks["quick_capture_live_preview"] = bool(inter.get("quick_preview_ok"))
    checks["ai_inspector_toggle"] = bool(inter.get("ai_inspector_ok"))

    inter_score = 0.0
    if checks["filter_ownership_works"]:
        inter_score += 5.0
    else:
        findings.append("Ownership filter pill did not filter visible tasks")
    if checks["drawer_evidence_diff_visible"]:
        inter_score += 6.0
    else:
        findings.append("Detail drawer did not display evidence chain and change diff")
    if checks["approval_updates_snapshot_and_rsi"]:
        inter_score += 6.0
    else:
        findings.append("Human approval/recovery failed to bump version_seq or record RSI feedback")
    if checks["quick_capture_live_preview"]:
        inter_score += 4.0
    else:
        findings.append("Quick capture bar live preview did not respond")
    if checks["ai_inspector_toggle"]:
        inter_score += 4.0
    else:
        findings.append("Missing live AI Semantic Snapshot Inspector toggle for user transparency")

    # 4. Visual Craft (15 pts)
    checks["peiyang_brand_identity"] = bool(desktop.get("has_peiyang_blue"))
    checks["typography_hierarchy"] = (
        float(desktop.get("h1_font_px", 0)) >= 20.0
        and float(desktop.get("body_font_px", 0)) >= 13.0
    )
    checks["hit_targets_comfortable"] = float(desktop.get("min_button_height_px", 0)) >= 32.0
    checks["local_only_visual_guard"] = bool(desktop.get("local_only_handoff_disabled"))

    visual_score = 0.0
    if checks["peiyang_brand_identity"]:
        visual_score += 4.0
    else:
        findings.append("Missing authentic Peiyang Blue brand visual tokens")
    if checks["typography_hierarchy"]:
        visual_score += 4.0
    else:
        findings.append("Typography scale below comfortable reading hierarchy")
    if checks["hit_targets_comfortable"]:
        visual_score += 3.0
    else:
        findings.append(f"Small hit targets detected (min height={desktop.get('min_button_height_px')}px)")
    if checks["local_only_visual_guard"]:
        visual_score += 4.0
    else:
        findings.append("local_only task did not visually disable external Agent handoff")

    total = round(ai_score + layout_score + inter_score + visual_score, 2)
    return UiEvalScore(
        schema="beiyang-ui-rsi-score-v1",
        round_label=round_label,
        total_score=total,
        ai_affordance=round(ai_score, 2),
        layout_hygiene=round(layout_score, 2),
        interaction_e2e=round(inter_score, 2),
        visual_craft=round(visual_score, 2),
        checks=checks,
        metrics={
            "ego_snapshot_lines": len(ego_lines),
            "desktop_overflow_px": desktop.get("overflow_px"),
            "narrow_overflow_px": narrow.get("overflow_px"),
            "anonymous_controls": desktop.get("anonymous_controls"),
            "min_button_height_px": desktop.get("min_button_height_px"),
            "h1_font_px": desktop.get("h1_font_px"),
            "rsi_signals_after": inter.get("rsi_signals_after"),
        },
        findings=findings,
    )


def score_workbench_telemetry(round_label: str, telemetry: dict[str, Any]) -> UiEvalScore:
    """Score v2 measurements from the production list, without relying on demo IDs."""
    snap = telemetry.get("agent_snapshot") or {}
    items = snap.get("items") or []
    views = {name: telemetry.get(name) or {} for name in ("desktop", "narrow")}
    inter = telemetry.get("interaction") or {}
    checks, findings = {}, []

    def points(name, weight, passed, message):
        checks[name] = bool(passed)
        if passed:
            return weight
        findings.append(message)
        return 0

    def number(value, default=-1):
        return value if type(value) in (int, float) and value >= 0 else default

    def both(predicate):
        return all(predicate(view) for view in views.values())

    def valid_item(item):
        return (
            isinstance(item, dict)
            and re.fullmatch(r"@T[1-9]\d*", str(item.get("ref", "")))
            and number(item.get("revision")) >= 1
            and item.get("ownership") in (
                "human", "human_review", "agent_running", "handoff_waiting", "human_delivery", "done"
            )
            and type(item.get("local_only")) is bool
            and isinstance(item.get("allowed_actions"), list)
            and not (item["local_only"] and "handoff" in item["allowed_actions"])
        )

    valid = (
        telemetry.get("schema") == "beiyang-ui-rsi-telemetry-v2"
        and snap.get("schema") == "beiyang-agent-snapshot-v1"
        and snap.get("local") is True and snap.get("surface") == "http_local"
        and str(snap.get("version_seq", "")).isdigit()
        and isinstance(snap.get("ownership_summary"), dict)
        and isinstance(items, list) and len(items) >= 4
        and all(valid_item(item) for item in items)
        and len({item["ref"] for item in items}) == len(items)
    )
    lines = number(telemetry.get("snapshot_text_lines"))
    ai = (
        points("snapshot_schema_valid", 10, valid, "本地快照、稳定句柄或权限字段不完整")
        + points("zero_anonymous_controls", 10, both(lambda v: v.get("anonymous_controls") == 0),
                 "存在缺少无障碍名称的控件")
        + points("dom_semantic_hooks", 8, both(lambda v: (
            number(v.get("semantic_task_cards")) >= max(4, number(snap.get("total_active")))
            and number(v.get("semantic_action_buttons")) >= 4
            and v.get("actions_complete", True) is True
        )), "任务行或操作缺少语义属性，或与快照不一致")
        + points("snapshot_readable", 7, 10 <= lines <= 260, "页面无障碍摘要缺失或过长")
    )
    layout = 0
    for name, view in views.items():
        layout += points(f"{name}_no_overflow", 6 if name == "desktop" else 8,
                         0 <= number(view.get("overflow_px")) <= 1, f"{name} 横向溢出或缺少测量")
        layout += points(f"{name}_zero_errors", 4, view.get("errors") == [], f"{name} 浏览器报错或缺少记录")
    layout += points("above_fold_ready", 3, both(lambda v: v.get("above_fold_ready") is True),
                     "首屏未呈现标题、接力筛选和任务")

    before, after = (number(inter.get(f"rsi_signals_{key}")) for key in ("before", "after"))
    interaction = (
        points("filter_ownership_works", 5, number(inter.get("filter_changed_count")) > 0, "归属筛选未生效")
        + points("drawer_opened", 4, inter.get("drawer_opened") is True, "未打开任务详情")
        + points("version_seq_bumped", 4, inter.get("version_seq_bumped") is True, "接纳后版本未增长")
        + points("review_count_decremented", 3, inter.get("review_count_decremented") is True, "拍板数未减少")
        + points("rsi_feedback_growth", 5, 0 <= before < after, "接纳后 RSI 反馈未增长")
        + points("ai_inspector_toggle", 4, inter.get("ai_inspector_ok") is True, "只读摘要未正确展开、脱敏或更新")
    )
    visual = (
        points("peiyang_brand_identity", 3, both(lambda v: v.get("has_peiyang_blue") is True), "缺少北洋蓝标识")
        + points("typography_hierarchy", 3, both(lambda v: (
            number(v.get("h1_font_px")) >= 20 and number(v.get("body_font_px")) >= 13
            and number(v.get("min_contrast", 4.5)) >= 4.5
        )), "标题层级或文字对比度不足")
        + points("hit_targets_comfortable", 3, both(lambda v: number(v.get("min_button_height_px")) >= 32),
                 "主要操作点击区域低于 32px")
        + points("local_only_visual_guard", 6, valid and any(item["local_only"] for item in items)
                 and both(lambda v: v.get("local_only_handoff_disabled") is True),
                 "仅本地标识或外部交接守卫缺失")
    )
    return UiEvalScore(
        schema="beiyang-ui-rsi-score-v2", round_label=round_label, total_score=ai + layout + interaction + visual,
        ai_affordance=ai, layout_hygiene=layout, interaction_e2e=interaction, visual_craft=visual,
        checks=checks, findings=findings,
        metrics={
            "snapshot_text_lines": lines, "rsi_signals_before": before, "rsi_signals_after": after,
            **{f"{key}_overflow_px": v.get("overflow_px") for key, v in views.items()},
            "overflow_px": max(number(v.get("overflow_px")) for v in views.values()),
            "anonymous_controls": max(number(v.get("anonymous_controls")) for v in views.values()),
            "min_button_height_px": min(number(v.get("min_button_height_px")) for v in views.values()),
            "errors": [key for key, v in views.items() if v.get("errors") != []],
        },
    )


def score_file(round_label: str, telemetry_path: Path, output_path: Path | None = None) -> UiEvalScore:
    telemetry = json.loads(Path(telemetry_path).read_text(encoding="utf-8-sig"))
    scorer = score_workbench_telemetry if telemetry.get("schema") == "beiyang-ui-rsi-telemetry-v2" else score_telemetry
    result = scorer(round_label, telemetry)
    if output_path is not None:
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        Path(output_path).write_text(
            json.dumps(result.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return result
