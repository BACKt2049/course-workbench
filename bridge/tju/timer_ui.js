"use strict";

function createFocusUI() {
  let offset = 0, selected, recommended, running, pip, busy = false;
  let records = new Map(), choices = [];
  const now = () => Date.now() + offset;
  const calibrate = stamp => { offset = Date.parse(stamp) - Date.now(); };
  const runnable = t => t.decision === "accepted" && !["done", "cancelled", "ignored"].includes(t.status);
  const current = t => t.subtasks.find(s => s.started_at) || t.subtasks.find(s => !s.done);
  const remaining = s => s.duration_seconds - s.elapsed_seconds -
    (s.started_at ? Math.max(0, now() - Date.parse(s.started_at)) / 1000 : 0);
  function timestamp(value, local) {
    if (!value) return NaN;
    const iso = value.replace(" ", "T") + (value.length === 10 ? "T00:00:00" : "");
    return Date.parse(iso + (local || /(?:Z|[+-]\d\d:\d\d)$/.test(iso) ? "" : "+08:00"));
  }
  function deadline(t) {
    if (t.due_precision === "review") return NaN;
    return timestamp(t.deadline?.length === 10 ? t.deadline + "T23:59:59" : t.deadline, t.timezone === "local");
  }
  function format(seconds, full = false) {
    const n = Math.ceil(Math.abs(seconds));
    const d = full ? Math.floor(n / 86400) : 0;
    const h = Math.floor((n - d * 86400) / 3600);
    const fields = [Math.floor(n / 60) % 60, n % 60];
    if (d || h || full) fields.unshift(h);
    return (seconds <= 0 ? "超时 " : "") + (d ? d + "天 " : "") +
      fields.map(v => String(v).padStart(2, "0")).join(":");
  }
  function clock(s) {
    return '<span data-seconds="' + s.subtask_id + '"></span>';
  }
  function tick() {
    if (pip?.closed) pip = null;
    const roots = [$("focusHero"), $("timerDetail"), $("list"), pip?.document.body];
    for (const root of roots) {
      if (!root || root.hidden) continue;
      for (const el of root.querySelectorAll("[data-seconds],[data-due]")) {
        const t = records.get(el.closest("[data-timer-id]").dataset.timerId);
        if (!t) continue;
        const sub = el.dataset.seconds && t.byId.get(el.dataset.seconds);
        const due = deadline(t);
        const seconds = sub ? remaining(sub) : (due - now()) / 1000;
        const label = format(seconds, !sub || !!el.closest(".timer-badge"));
        if (el.textContent !== label) el.textContent = label;
        el.classList.toggle("late", seconds <= 0);
        el.classList.toggle("soon", seconds > 0 && seconds <= 300 && (!sub || !!sub.started_at));
      }
      for (const bar of root.querySelectorAll("[data-time-progress]")) {
        const t = records.get(bar.closest("[data-timer-id]").dataset.timerId);
        if (!t) continue;
        const end = deadline(t);
        const start = timestamp(t.starts_at, t.timezone === "local") || timestamp(t.created_at, true);
        const value = now() >= end ? 100 : start < end ? Math.max(0, Math.floor(100 * (now() - start) / (end - start))) : 0;
        if (bar.value !== value) bar.value = value;
      }
    }
  }
  function reason(t) {
    const lesson = campus.data?.next;
    const minutes = lesson?.day === campus.data?.today && lesson && !campus.data.current ?
      Math.floor((timestamp(lesson.day + "T" + lesson.start) - now()) / 60000) : 0;
    const fits = minutes > 0 && t.subtasks.find(s => !s.done && remaining(s) > 0 && remaining(s) <= minutes * 60);
    if (running?.task_id === t.task_uuid) return "正在计时";
    const why = recommended?.task_id === t.task_uuid ? recommended.reason :
      t.delivery_status === "pending" ? "待交付" : "已选择";
    return why + (fits ? " · 课前空档可做「" + fits.title + "」" : "");
  }
  const button = (op, text, attrs = "") => '<button type="button" data-timer="' + op + '" ' + attrs + '>' + text + '</button>';
  function summary(t, mode) {
    const sub = current(t), total = t.subtasks.length, done = t.subtasks.filter(s => s.done).length;
    const hasDue = Number.isFinite(deadline(t));
    const detailMode = mode === "detail", small = mode === "pip";
    const canRun = runnable(t);
    return `<div class="focus-summary" data-timer-id="${t.task_uuid}">
      <div class="focus-line">
        ${detailMode ? "<strong>专注计时与有序子任务</strong>" : small ? "" :
          '<strong>此刻专注</strong><span class="focus-chip">' + esc(reason(t)) + '</span>'}
        ${detailMode ? button("pip","弹出小窗") : '<div class="focus-switch">' +
          button("prev","◀",'aria-label="上一个任务"' + (choices.length > 1 ? "" : " disabled")) +
          button("next","▶",'aria-label="下一个任务"' + (choices.length > 1 ? "" : " disabled")) + '</div>'}
      </div>
      ${detailMode ? "" : '<h2 title="' + esc(t.title) + '">' + esc(t.title) + '</h2>'}
      <div class="focus-readout">
        <div class="focus-clock">${hasDue ? '<span data-due></span>' : sub ? clock(sub) : "—"}<small>${hasDue ? "距截止" : sub ? "子任务" : "未设截止"}</small></div>
        <div class="focus-bars">
          <label>${hasDue ? "截止进度" : "无截止"}<progress data-time-progress max="100" value="0"></progress></label>
          <label>完成 ${done}/${total}<progress max="${total || 1}" value="${done}"></progress></label>
        </div>
      </div>
      <div class="focus-current">${sub ? (sub.started_at ? "▶ " : "○ ") + esc(sub.title) + " · " +
        (sub.started_at ? "剩余 " : "") + clock(sub) : total ? "子任务已全部完成" : canRun && !detailMode ? "开始后自动添加子任务" : "暂无子任务"}</div>
      ${total && done === total && t.delivery_status === "pending" ?
        '<p class="focus-warning">本地工作已完成，仍待实际交付或平台提交</p>' : ""}
      ${detailMode ? "" : `<div class="focus-actions" data-sid="${sub?.subtask_id || ""}">
        ${sub && canRun ? button(sub.started_at ? "pause" : "start", sub.started_at ? "暂停" : "开始",'class="primary"') +
          button("complete","完成子任务") : canRun ? button("quick_start","▶ 立即专注 25m",'class="primary"') : ""}
        ${small ? "" : button("pip","弹出置顶小窗") + button("open","打开详情")}
      </div>`}
    </div>`;
  }
  function paintHero() {
    if (pip?.closed) pip = null;
    const t = records.get(selected);
    $("focusHero").hidden = !["today", "tasks"].includes(view);
    $("focusHero").classList.toggle("focus-compact", view === "tasks");
    const empty = '<strong>此刻专注</strong><p>暂无待办，可在下方快录一项任务。</p>';
    $("focusHero").innerHTML = t ? summary(t, "hero") : empty;
    if (pip) pip.document.body.innerHTML = t ? summary(t, "pip") : empty;
    tick();
  }
  async function openPip(id) {
    if (pip?.closed) pip = null;
    if (!window.documentPictureInPicture?.requestWindow)
      return toast("当前浏览器不支持网页置顶小窗，可使用桌面端专注小浮窗");
    try {
      if (!pip) {
        const win = await window.documentPictureInPicture.requestWindow({width:392, height:230});
        pip = win;
        win.addEventListener("pagehide", () => { if (pip === win) pip = null; }, {once:true});
        win.document.title = "北洋 · 此刻专注";
        for (const name of ["theme", "workbench"]) {
          const link = win.document.createElement("link");
          link.rel = "stylesheet";
          link.href = new URL("/tju/" + name + ".css", location.href).href;
          win.document.head.append(link);
        }
        win.document.body.className = "focus-pip";
        win.document.body.onclick = click;
      }
      selected = id;
      paintHero();
      pip.focus();
    } catch {
      toast("无法打开置顶小窗，请检查浏览器权限或使用桌面端专注小浮窗");
    }
  }
  function fields(s) {
    return `<input name="name" aria-label="子任务名称" placeholder="下一步做什么？" maxlength="500" required value="${esc(s?.title)}">
      <input type="number" name="minutes" aria-label="预算分钟" min="0.016666666666666666" max="525600" step="any" required value="${s ? s.duration_seconds / 60 : 25}">分钟`;
  }
  function drawDetail() {
    const root = $("timerDetail");
    if (!root) return;
    const t = records.get(root.dataset.timerId);
    if (!t) {
      root.textContent = "当前任务不可计时";
      return;
    }
    if (!root.querySelector("ol")) {
      root.innerHTML = `<div class="timer-head"></div><ol></ol>
        <form class="sub-form" data-op="add">${fields()}
          <button class="primary">添加</button>
          <div>${[5,25,45,60].map(n => button("preset",n+"m",'data-min="'+n+'"')).join("")}</div></form>`;
      root.onclick = click;
      root.onsubmit = submit;
      root.ondragstart = e => {
        const grip = e.target.closest("[draggable]");
        if (grip) e.dataTransfer.setData("application/x-subtask", grip.closest("li").dataset.sid);
      };
      root.ondragover = e => { if (e.target.closest("li")) e.preventDefault(); };
      root.ondrop = e => {
        e.preventDefault();
        const target = e.target.closest("li");
        if (target) reorder(records.get(root.dataset.timerId), e.dataTransfer.getData("application/x-subtask"), target.dataset.sid);
      };
    }
    root.querySelector(".timer-head").innerHTML = summary(t, "detail");
    const list = root.querySelector("ol");
    // Keep live edit controls mounted across remote timer changes.
    const rows = new Map([...list.children].map(row => [row.dataset.sid, row]));
    const canRun = runnable(t);
    t.subtasks.forEach((s, index) => {
      const row = rows.get(s.subtask_id) || document.createElement("li");
      rows.delete(s.subtask_id);
      row.dataset.sid = s.subtask_id;
      if (!row.firstChild) row.innerHTML = '<div class="sub-line"></div>';
      row.firstChild.innerHTML = `<span draggable="true" title="拖动排序">≡</span>
        <span class="sub-name">${s.done ? "✓ 已完成" : s.started_at ? "▶" : "○"} ${esc(s.title)} · ${clock(s)}</span>
        ${button("up","↑",'aria-label="上移"' + (index ? "" : " disabled"))}
        ${button("down","↓",'aria-label="下移"' + (index === t.subtasks.length-1 ? " disabled" : ""))}
        ${s.done || !canRun ? "" : button(s.started_at ? "pause" : "start",s.started_at ? "暂停" : "开始")}
        ${s.done ? button("restore","恢复") : canRun ? button("complete","完成") : ""}
        ${button("edit","编辑")}${button("delete","删除")}`;
      if (list.children[index] !== row) list.insertBefore(row, list.children[index] || null);
    });
    for (const row of rows.values()) row.remove();
    tick();
  }
  async function change(t, action, subtask_id, data = {}) {
    if (busy) return false;
    busy = true;
    try {
      const res = await api("tasks/" + t.task_uuid + "/subtasks", "POST", {
        action, subtask_id, expected_revision:t.revision, ...data,
      });
      $("timerDetail")?.onSaved?.(t, res.task);
      if (action === "start" || action === "quick_start") selected = t.task_uuid;
      await load();
      return true;
    } finally {
      busy = false;
    }
  }
  function reorder(t, from, to) {
    const order = t.subtasks.map(s => s.subtask_id);
    if (!order.includes(from) || !order.includes(to) || from === to) return;
    const index = order.indexOf(to);
    order.splice(order.indexOf(from),1);
    order.splice(index,0,from);
    safely(() => change(t,"reorder",undefined,{order}));
  }
  function submit(e) {
    e.preventDefault();
    const form = e.target, t = records.get($("timerDetail").dataset.timerId);
    const title = form.elements.name.value.trim();
    const duration_seconds = Math.round(form.elements.minutes.valueAsNumber * 60);
    if (!title) return toast("请填写子任务名称");
    safely(async () => {
      if (!await change(t, form.dataset.op, form.closest("li")?.dataset.sid, {title,duration_seconds})) return;
      if (form.dataset.op === "edit") form.remove();
      else {
        form.elements.name.value = "";
        form.elements.name.focus();
      }
    }, form.querySelector("button"));
  }
  function click(e) {
    const b = e.target.closest("[data-timer]");
    if (!b) return;
    e.stopPropagation();
    const op = b.dataset.timer, id = b.closest("[data-timer-id]").dataset.timerId;
    const t = records.get(id), sid = b.closest("[data-sid]")?.dataset.sid;
    if (!t) return;
    if (op === "pip") return openPip(id);
    if (op === "open") return safely(() => detail(id));
    if (op === "prev" || op === "next") {
      if (!choices.length) return;
      selected = choices[(choices.indexOf(id) + (op === "next" ? 1 : -1) + choices.length) % choices.length];
      return paintHero();
    }
    if (op === "preset") {
      b.form.elements.minutes.value = b.dataset.min;
      return b.form.elements.name.focus();
    }
    if (op === "cancel") return b.form.remove();
    if (op === "edit") {
      const row = b.closest("li");
      if (!row.querySelector("form")) row.insertAdjacentHTML("beforeend",
        `<form class="sub-form" data-op="edit">${fields(t.byId.get(sid))}<button>保存</button>${button("cancel","取消")}</form>`);
      return row.querySelector("input").focus();
    }
    if (op === "up" || op === "down") {
      const i = t.subtasks.findIndex(s => s.subtask_id === sid);
      return reorder(t,sid,t.subtasks[i + (op === "up" ? -1 : 1)]?.subtask_id);
    }
    if (op === "delete" && !confirm("删除这个子任务及其计时记录？")) return;
    safely(() => change(t,op,sid),b);
  }
  function badge(id) {
    const t = records.get(id);
    if (!t || !runnable(t)) return "";
    const due = Number.isFinite(deadline(t)) ?
      `<span class="due-countdown" title="距截止" data-timer-id="${id}" data-due></span>` : "";
    const s = t.subtasks.find(s => s.started_at) || t.subtasks.find(s => !s.done && s.elapsed_seconds);
    if (!s) return due + button("quick_start", "⏱ 专注", `class="timer-badge" data-timer-id="${id}"`);
    return due + `<button class="timer-badge" data-timer-id="${id}" data-sid="${s.subtask_id}"
      data-timer="${s.started_at ? "pause" : "start"}" title="${s.started_at ? "暂停" : "继续"}">${s.started_at ? "▶" : "Ⅱ"} ${clock(s)}</button>`;
  }
  function sync(state) {
    const previous = running?.subtask_id;
    ({running,recommended} = state);
    records = new Map(state.tasks.map(t => {
      t.byId = new Map(t.subtasks.map(s => [s.subtask_id,s]));
      return [t.task_uuid,t];
    }));
    choices = state.tasks.filter(t => t.decision === "accepted" && (t.status !== "done" || t.delivery_status === "pending")).map(t => t.task_uuid);
    if (running && previous !== running.subtask_id) selected = running.task_id;
    if (!choices.includes(selected)) selected = running?.task_id || recommended?.task_id;
    paintHero();
    drawDetail();
  }
  $("focusHero").onclick = click;
  $("list").addEventListener("click",click);
  setInterval(tick,1000);
  return {sync, tick, calibrate, badge, drawDetail, hasPip: () => Boolean(pip && !pip.closed), prefer(id) { if (!running) selected = id; }};
}
