"""Per-message results from the retained extraction receipt. Local UI only."""

from datetime import datetime, timedelta
import json

from . import providers
from .task_service import Conflict, digest, encode
from .task_time import infer_times, source_clock


# Never display batch-wide model output or free-form exception messages.
_LABELS = {
    "created": ("已建任务", "已关联这条原文。"),
    "candidate": ("已建待确认任务", "接纳前请核对内容和时间。"),
    "linked": ("已关联", "同一来源已有记录，未重复创建。"),
    "manual": ("匹配已有任务", "保留了手动设置的日程。"),
    "updated": ("已补充", "已关联到原任务，保留手动编辑的字段。"),
    "unchanged": ("未更新", "已有相同来源、消息较早或目标状态已变。"),
    "same": ("重复", "同名任务已保留，未重复创建。"),
    "similar": ("疑似重复", "与其他任务标题相似，已跳过。请核对是否为独立任务。"),
    "weak": ("已过滤", "内容太短或缺少具体动作。"),
    "merged": ("已合并", "同条消息已有对应的补充项。"),
    "capped": ("已跳过", "达到本轮提炼上限。"),
    "invalid": ("已隔离", "字段或原文引用校验未通过，未使用这项模型输出。"),
    "gap": ("需核对", "编号清单中该行没有可核实的独立结果。"),
    "conflict": ("未改状态", "完成消息与原任务的对象或动作不一致。"),
    "uncertain": ("未改状态", "原文有疑问、否定或不确定的表达。"),
    "changed": ("已改状态", "根据本条消息更新了任务状态。"),
    "pending": ("等待写入", "这批结果尚未写完。"),
    "unknown": ("旧版记录", "仅保留提炼结果，无法确定当时是否建单。"),
    "recovered": ("已恢复", "已单独加入待确认，原任务未改动。"),
}


_REVIEW = {"similar", "gap", "capped", "invalid", "conflict", "uncertain"}


def review_counts(output):
    """Count review signals once per primary message, even for a multi-source task."""
    counts = {}
    for item in output.get("skipped", []):
        if item["code"] in _REVIEW and item.get("event_id"):
            eid = item["event_id"]
            counts[eid] = counts.get(eid, 0) + 1
    for i, task in enumerate(output["tasks"]):
        if output["outcomes"].get(str(i), {}).get("code") in _REVIEW:
            eid = task["evidence"][0][0]
            counts[eid] = counts.get(eid, 0) + 1
    return counts


def cutoff(db, source):
    days = source["policy"]["retain_days"]
    if not days or not providers.source_allowed(db, source["source_id"]):
        raise PermissionError("来源已停用或未保留消息")
    return (datetime.now() - timedelta(days=days)).isoformat(sep=" ", timespec="seconds")


def _snapshot(db, source, eid):
    if not isinstance(eid, str) or not eid:
        raise ValueError("请选择一条消息")
    row = db.execute(
        """SELECT e.*, r.output, r.state run_state FROM source_events e
           LEFT JOIN extraction_runs r ON r.batch_id=e.batch_id AND r.source_id=e.source_id
           WHERE e.source_id=? AND e.event_id=? AND e.state!='held' AND e.body!='' AND e.saved_at>?""",
        (source["source_id"], eid, cutoff(db, source)),
    ).fetchone()
    if row is None:
        raise KeyError("消息不存在或快照已过期")
    return row, json.loads(row["output"] or "{}")


def _entries(output, eid):
    for i, task in enumerate(output.get("tasks", [])):
        refs = task.get("evidence", [])
        if not any(ref == eid for ref, _ in refs):
            continue
        outcome = output.get("outcomes", {}).get(str(i))
        if not outcome:
            outcome = dict(code="pending" if i >= output.get("applied", 0) else "unknown")
        yield dict(outcome, title=task["title"], fragment=refs[0][1] if len(refs) == 1 else "")
    for item in output.get("skipped", []):
        if item["event_id"] == eid:
            yield item
    for change in output.get("resolutions", []):
        if change.get("evidence", [None])[0] == eid:
            code = "changed" if change.get("applied") else "unchanged" if "applied" in change else "unknown"
            yield dict(code=code, title="任务状态", task_id=change["id"])


def _summary(row, output, entries):
    state = row["state"]
    if state == "queued":
        return "这条消息仍在队列中，部分结果可能尚未写入。"
    if state in ("failed", "dead_letter"):
        return "处理失败，等待重试。" if state == "failed" else "多次处理失败，已停止自动重试。"
    if not output:
        return "没有保留当时的提炼记录。"
    if "outcomes" not in output:
        return "旧版记录不含逐项去向，仅展示可核对的结果。"
    if state == "filtered":
        return "消息已过滤，未建立任务。"
    notices = []
    if entries:
        notices.append(f"本条消息有 {len(entries)} 条处理记录。")
    elif row["event_id"] in output.get("sent_ids", []):
        notices.append("已送入提炼模型，没有可归到本条的任务结果。")
    else:
        notices.append("未生成独立任务，本条可能被过滤或仅用于上下文。")
    if any(not r["event_id"] for r in output.get("skipped", [])):
        notices.append("同批还有无法确定对应消息的无效引用。")
    return "".join(notices)


def _can_recover(row, item):
    return (row["state"] == row["run_state"] == "done"
            and item["code"] in ("gap", "similar", "capped")
            and bool(item.get("fragment")) and item["fragment"] in row["body"])


def _version(row, source, entries):
    return digest([source["revision"], row["event_id"], row["batch_id"], row["body"], entries])


def inspect(db, source, eid):
    row, output = _snapshot(db, source, eid)
    entries = list(_entries(output, eid))
    items = []
    recovered = output.get("recovered", {}).get(eid, {})
    for index, item in enumerate(entries):
        ref = recovered.get(str(index))
        status, reason = _LABELS["recovered" if ref else item["code"]]
        items.append(dict(index=index, title=item["title"], status=status, reason=reason,
                          task_id=ref or item.get("task_id"), recoverable=not ref and _can_recover(row, item)))
    return dict(state=row["state"], summary=_summary(row, output, entries), items=items,
                review_count=output.get("review_counts", {}).get(eid, 0),
                version=_version(row, source, entries))


def recover(service, db, source, revision, body, *, on_signal=None):
    """Use only the saved candidate and original fragment, never client-supplied task fields."""
    from . import extraction, rsi_feedback

    if source["revision"] != revision:
        raise Conflict()
    eid, index = body.get("event_id"), body.get("index")
    row, output = _snapshot(db, source, eid)
    entries = list(_entries(output, eid))
    if body.get("version") != _version(row, source, entries):
        raise Conflict()
    if type(index) is not int or not 0 <= index < len(entries) or not _can_recover(row, entries[index]):
        raise ValueError("该项不能单独恢复")
    previous = output.setdefault("recovered", {}).setdefault(eid, {})
    if str(index) in previous:
        return {"task_id": previous[str(index)]}
    item = entries[index]
    stamp = source_clock(row["sent_at"], source["policy"]["timezone"])
    fields = infer_times(item["fragment"], stamp)
    fields.update(title=item["title"], owner="我", decision="candidate")
    task, created = extraction.create_from_evidence(service, db, source, fields, [[eid, item["fragment"]]])
    if not created and task.decision != "candidate":
        raise Conflict()
    previous[str(index)] = task.id
    counts = output.get("review_counts", {})
    if eid in counts:
        counts[eid] = max(0, counts[eid] - 1)
    db.execute("UPDATE extraction_runs SET output=? WHERE batch_id=? AND source_id=? AND state='done'",
               (encode(output), row["batch_id"], source["source_id"]))
    if on_signal is not None:
        source_kind = (
            "self"
            if row["is_self"]
            else "group"
            if source.get("chat_type") == "group" or str(source.get("talker", "")).endswith("@chatroom")
            else "private"
        )
        on_signal(
            rsi_feedback.build_signal(
                kind="receipt_recovered",
                reason_code=item["code"],
                source_kind=source_kind,
                source_platform=source.get("provider", "wechat"),
                local_only=source.get("policy", {}).get("model") == "local",
                title=item["title"],
                fragment=item["fragment"],
            )
        )
    return {"task_id": task.id}
