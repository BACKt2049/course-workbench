// Local workbench only. Never infer permission from a missing item or a task title.
"use strict";
function createAgentSurface() {
  const owners = {
    human_review: "待我拍板", agent_running: "AI 运行中",
    handoff_waiting: "交接已就绪", human_delivery: "待交付",
  };
  const bar = $("byRelay"), chips = $("byOwners"), inspector = $("byInspector");
  let snapshot = null, selected = "", currentView = "", refreshDrawer, lastRead = 0, generation = 0;
  const items = new Map();

  // Return a copy. Calling the public inspector must never change the grants used by row().
  window.__BEIYANG_SNAPSHOT__ = () => structuredClone(snapshot);

  async function fetchSnapshot() {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 8000);
    try {
      const response = await fetch("/api/v1/agent/snapshot?surface=http_local&limit=100&include_done=1&workbench=1",
        {signal: controller.signal, credentials: "same-origin", cache: "no-store"});
      return response.ok ? await response.json() : null;
    } catch {
      return null; // The task list remains usable. sync() shows an explicit retry state.
    } finally {
      clearTimeout(timer);
    }
  }

  function counts(source, keys) {
    return Object.fromEntries(keys.filter(k => Number.isSafeInteger(source?.[k]) && source[k] >= 0)
      .map(k => [k, source[k]]));
  }

  function feedback(summary) {
    if (!summary) return {};
    const kinds = ["receipt_recovered", "candidate_accepted", "candidate_ignored", "title_corrected",
      "deadline_corrected", "proposal_accepted", "proposal_ignored", "artifact_accepted",
      "artifact_rejected", "category_adopted"];
    return {
      ...counts(summary, ["total_signals", "local_only_count", "deduped_signal_count"]),
      by_kind: counts(summary.by_kind, kinds),
      by_track: counts(summary.by_track, ["extraction", "agent_protocol", "frontend_ui"]),
      // Keep diagnostics structural even if more free-form fields are added later.
      top_patterns: (Array.isArray(summary.top_patterns) ? summary.top_patterns : []).filter(Boolean).slice(0, 5).map(({pattern, count}) => ({
        kind: String(pattern).split(":")[0], count,
      })).filter(p => kinds.includes(p.kind) && Number.isSafeInteger(p.count)),
    };
  }

  function validRow(item) {
    return item && /^@T[1-9]\d*$/.test(item.ref) && typeof item.task_uuid === "string" &&
      Number.isSafeInteger(item.revision) && typeof item.local_only === "boolean" &&
      Array.isArray(item.allowed_actions) && (Object.hasOwn(owners, item.ownership) ||
        ["human", "done"].includes(item.ownership));
  }

  function sync(data, seq, nextView) {
    generation++;
    lastRead = Date.now();
    if (currentView !== nextView) selected = "";
    currentView = nextView;
    bar.hidden = !["today", "tasks"].includes(currentView);
    snapshot = null;
    items.clear();
    if (data?.schema === "beiyang-agent-snapshot-v1" && data.local === true && data.surface === "http_local" &&
        data.version_seq === seq && /^\d+$/.test(seq) && Array.isArray(data.items) &&
        data.returned === data.items.length && data.ownership_summary && data.items.every(validRow) &&
        (data.workbench_rows === undefined || (Array.isArray(data.workbench_rows) && data.workbench_rows.every(validRow)))) {
      const {ok, workbench_rows = [], ...page} = data;
      // The bounded public snapshot excludes detail previews and local-only text.
      page.items = page.items.map(({detail_preview, ...item}) => item.local_only === false ? item :
        {...item, title: "（仅本机显示）", deadline: ""});
      page.ownership_summary = counts(page.ownership_summary, [...Object.keys(owners), "human",
        "receipt_reviews", "local_only_redacted"]);
      page.rsi_feedback = feedback(page.rsi_feedback);
      snapshot = page;
      for (const item of [...workbench_rows, ...page.items]) items.set(item.task_uuid, item);
    }
    if (!snapshot) selected = "";
    const partial = snapshot && items.size < snapshot.total_active + snapshot.total_done;
    $("byRelayRetry").hidden = !!snapshot && !partial;
    $("byRelayRetry").textContent = partial ? "部分未核实，重试" : "接力状态暂不可用，重试";
    $("byRelayToggle").disabled = $("byInspectToggle").disabled = !snapshot;
    chips.hidden = !snapshot || $("byRelayToggle").getAttribute("aria-expanded") === "false";
    if (!snapshot) toggleInspector(false);
    inspector.textContent = snapshot ? JSON.stringify({
      version_seq: snapshot.version_seq, ownership_summary: snapshot.ownership_summary,
      rsi_feedback: snapshot.rsi_feedback,
    }, null, 2) : "";
    refreshDrawer?.();
  }

  // Run status and source-policy changes need not increment the task version.
  // Recheck them without refetching /tasks or disturbing focus on an unchanged list.
  async function refresh(force = false) {
    if (loading || (bar.hidden && !active) || (!force && Date.now() - lastRead < 10000)) return;
    const ticket = ++generation, id = loadId;
    const data = await fetchSnapshot();
    if (ticket !== generation || id !== loadId) return;
    const previous = new Map(items);
    sync(data, versionSeq, view);
    if (bar.hidden) return;
    if (previous.size !== items.size || [...items].some(([uuid, row]) => {
      const prior = previous.get(uuid);
      return !prior || prior.ownership !== row.ownership || prior.local_only !== row.local_only ||
        prior.revision !== row.revision || blocked(prior) !== blocked(row);
    })) render();
  }

  function itemFor(t) {
    const item = items.get(t.task_uuid);
    return item?.revision === t.revision && item.ref === "@T" + t.id ? item : null;
  }

  function blocked(item) {
    if (!item) return "交接权限尚未核实，请刷新本地列表";
    if (item.local_only) return "仅本地来源禁止外部交接";
    if (item.ownership === "agent_running") return "AI 正在处理，暂不能重复交接";
    return item.allowed_actions.includes("handoff") ? "" : "当前任务状态不允许交接";
  }

  function describe(t) {
    const item = itemFor(t), reason = blocked(item);
    const state = ["agent_running", "handoff_waiting"].includes(item?.ownership)
      ? `<span class="tag by-owner">${owners[item.ownership]}</span>` : "";
    return {
      attributes: `data-by-ref="@T${t.id}" data-by-revision="${t.revision}" data-by-ownership="${item?.ownership ?? "unknown"}" data-by-local-only="${item?.local_only ?? "unknown"}"`,
      badge: state + (item?.local_only ? '<span class="tag by-local" title="仅本地来源禁止外部交接">仅本地</span>' : ""),
      guard: reason ? `disabled aria-disabled="true" title="${reason}"` : "",
    };
  }

  // personal.extend() checks source policies again and provides the local folder/clipboard choices.
  function guardDrawer(t) {
    const run = $("run"), start = $("newThread"), target = $("f-target");
    if (!run || !$("drawer").open) return;
    for (const button of document.querySelectorAll('#confirmDelivery,[data-decision="confirm"]')) {
      button.dataset.byAction = "confirm_delivery";
      button.setAttribute("aria-label", button.textContent);
    }
    const cliLocked = run.disabled;
    let targetLocked = start?.disabled;
    refreshDrawer = () => {
      if (!run.isConnected) return;
      const reason = blocked(itemFor(t));
      run.disabled = cliLocked || !!reason;
      run.title = reason;
      if (!start || !target) return;
      start.dataset.byAction = "handoff";
      start.setAttribute("aria-label", start.textContent);
      const external = !["folder", "clipboard"].includes(target.value);
      start.disabled = targetLocked || (external && !!reason);
      start.title = external ? reason : "";
    };
    target?.addEventListener("change", () => {
      targetLocked = start.disabled; // showTarget() has applied availability first.
      refreshDrawer();
    });
    refreshDrawer();
  }
  $("drawer").addEventListener("close", () => { refreshDrawer = null; });

  function toggleInspector(open) {
    inspector.hidden = !open;
    $("byInspectToggle").setAttribute("aria-expanded", String(open));
  }
  $("byInspectToggle").onclick = () => toggleInspector(inspector.hidden);
  $("byRelayRetry").onclick = () => safely(load, $("byRelayRetry"));
  $("byRelayToggle").onclick = () => {
    chips.hidden = !chips.hidden;
    $("byRelayToggle").setAttribute("aria-expanded", String(!chips.hidden));
    if (chips.hidden && selected) {
      selected = "";
      render();
    }
  };
  for (const [key, name] of Object.entries(owners)) {
    const button = document.createElement("button");
    button.dataset.byOwner = key;
    button.setAttribute("aria-controls", "list");
    button.innerHTML = name + "<b>0</b>";
    button.onclick = () => {
      selected = selected === key ? "" : key;
      if (view === "today") byState = "all";
      render();
    };
    chips.append(button);
  }

  function filter(rows) {
    if (bar.hidden || !snapshot) return rows;
    const totals = {human_review: 0, agent_running: 0, handoff_waiting: 0, human_delivery: 0};
    const matches = [];
    for (const task of rows) {
      const key = itemFor(task)?.ownership;
      if (Object.hasOwn(totals, key)) totals[key]++;
      if (key === selected) matches.push(task);
    }
    for (const button of chips.children) {
      const key = button.dataset.byOwner;
      button.lastElementChild.textContent = totals[key];
      button.setAttribute("aria-pressed", String(key === selected));
      button.setAttribute("aria-label", `${owners[key]} ${totals[key]} 项，筛选全部任务`);
    }
    return selected ? matches : rows;
  }
  return {fetchSnapshot, sync, refresh, describe, guardDrawer, filter, clear: () => { selected = ""; },
    get owner() { return selected; }, get label() { return owners[selected]; }};
}
