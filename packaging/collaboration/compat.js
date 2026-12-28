// Desktop 4.0.5.1 / 4.0.6. The task list is already loaded by the authenticated host.
// Use only its existing same-origin APIs. Do not infer a delegation from a note.
async function installedCollaboration() {
  const start = versionSeq, input = tasks;
  const [{runs}, reminders, history] = await Promise.all([
    api("runs"), api("reminders"), api("patrols").catch(()=>null)
  ]);
  const version = await api("version");
  if (start !== version.seq || input !== tasks) return null;
  const current = Date.parse(version.server_time);
  if (!Number.isFinite(current)) return null;
  const day = new Date(current + 8*3600000).toISOString().slice(0,10);
  const latest = new Map(), active = new Map();
  const actionable = new Map(), counts = {}, items = [];
  let used = 0;
  for (const r of runs) {
    let scope;
    if (r.action === "agent_claim") {
      try { scope = JSON.parse(r.scope); } catch { scope = null; }
      if (r.agent === "beiyang_auto" && scope?.day === day) used++;
    }
    if (r.stale) continue;
    if (!latest.has(r.task_id)) latest.set(r.task_id, {r, outcome:scope?.outcome});
    if (!active.has(r.task_id) && (["running","queued"].includes(r.status) ||
        (r.action === "desktop" && r.status === "waiting"))) active.set(r.task_id,r);
  }
  for (const e of reminders.reminders) {
    if (e.task_id) actionable.set(e.task_id + ":" + e.kind, e);
  }
  const states = {
    blocked:["需要补充","查看卡点，补充要求后再决定是否重新委托。"],
    expired:["执行中断","检查上次进度，决定是否重新委托。"],
    ready:["待你验收","查看执行记录，核对成果后决定是否接受。"],
    delivery:["等待交付","请核对是否已实际交付。"],
    overdue:["已逾期","核对完成情况或调整时间。"],
    due:["临近截止","核对剩余工作和截止时间。"],
    waiting:["等待接手","交接包已准备好，请核对接手方。"],
    running:["正在处理","查看本次执行进展。"]
  };
  for (const t of input) {
    if (t.decision !== "accepted" || t.status === "cancelled" ||
        ["submitted","graded"].includes(t.submission_status) ||
        ["confirmed","delivered"].includes(t.delivery_status) ||
        (t.defer_reason && !(Date.parse(t.deferred_until?.replace(" ","T")) <= current))) continue;
    const key = t.task_uuid, live = active.get(key);
    const {r, outcome} = latest.get(key) || {};
    const due = actionable.get(key+":deadline");
    const review = actionable.get(key+":artifact_review");
    const overdue = t.today_group === "已逾期" ||
      (due?.phase === "due" && t.deadline?.length > 10);
    let kind;
    if (t.status === "done") {
      if (t.delivery_status !== "pending") continue;
      kind = "delivery";
    } else if (live) kind = live.status === "waiting" ? "waiting" : "running";
    else if (t.status === "review") kind = "ready";
    else if (r?.action === "agent_claim" && t.revision === r.input_revision &&
             ["blocked","expired","ready"].includes(outcome)) kind = outcome;
    else if (r?.action === "agent_claim" && r.error === "认领已过期") kind = "expired";
    else if (overdue || due || t.today_group === "临近截止") kind = overdue ? "overdue" : "due";
    if (!kind) continue;
    const [label, hint] = states[kind];
    const owner = (live || r)?.agent==="beiyang_auto" ? "Codex" : live ? "Agent" : "";
    items.push({task_id:key, revision:t.revision, kind,label,hint,owner,overdue,
      deadline:t.due_precision==="review"?"":t.deadline,
      handled:kind==="ready" && (!review || !!review.delivered_at)});
    counts[kind] = (counts[kind] || 0) + 1;
  }
  const order = Object.keys(states);
  items.sort((a,b)=>order.indexOf(a.kind)-order.indexOf(b.kind) ||
    (a.deadline||"9999").localeCompare(b.deadline||"9999"));
  const patrol = history?.patrols?.[0];
  const status = !patrol ? "暂无巡检记录" : patrol.offline ? "数据源离线" :
    patrol.refresh_failed || patrol.failed_fetch?.length ? "采集有异常" :
    patrol.llm_errors?.length ? "提炼有异常" : "最近一轮";
  return {version_seq:start, counts, items, quiet:reminders.quiet, errors:{n:0},
    used, partial:runs.length>=200, last:patrol?.started_at?.slice(0,16)||"", status};
}

function installedSummary(info) {
  const needs=(info.counts.blocked||0)+(info.counts.expired||0)+(info.counts.ready||0);
  return `<div class="feedback-summary panel">
    <div><strong>协作动态 · v4.1.0</strong><small>${needs} 项需要接手或验收</small></div>
    <div><strong>后台起草 · 今日${info.partial?"至少":""} ${info.used} 次</strong>
      <small>${info.quiet?"免打扰中":"北京时间"} · ${info.partial?"仅统计最近 200 条执行记录":"按已有执行记录统计"}</small></div>
    <button data-view="patrols"><strong>${esc(info.status)} →</strong>
      <small>${esc(info.last)}</small></button>
  </div>`;
}
