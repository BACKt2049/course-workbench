/* Recurring routines card for Today view and full Routine manager. */
"use strict";
const routineUI = (() => {
  let state = { today: "", routines: [], today_routines: [], stats: { total: 0, today_total: 0, today_done: 0, today_pending: 0 } };
  const DAYS = [[1, "一"], [2, "二"], [3, "三"], [4, "四"], [5, "五"], [6, "六"], [7, "日"]];
  const CADENCE_TEXT = { daily: "每天", weekdays: "工作日", weekends: "周末", weekly: "每周指定星期" };
  const drafts = new WeakMap();

  // Keep preview local while typing. Parity cases run against routines.parse_routine_text.
  function number(raw) {
    if (/^\d+$/.test(raw)) return Number(raw);
    const n = ch => "零一二三四五六七八九十".indexOf(ch === "两" ? "二" : ch);
    if (raw.length === 1) return n(raw);
    if (raw.length === 2 && raw[0] === "十" && n(raw[1]) > 0) return 10 + n(raw[1]);
    if (raw[1] === "十" && n(raw[0]) > 0 && (raw.length === 2 || n(raw[2]) > 0))
      return n(raw[0]) * 10 + (raw.length === 2 ? 0 : n(raw[2]));
    return NaN;
  }

  function parseRoutine(text) {
    let work = text.trim().replace(/\s+/g, " ");
    let cadence = "daily", weekdays = [], time_of_day = "", target_count = 1, unit = "";
    const weekly = /每?\s*(?:周|星期|礼拜)\s*([一二三四五六日天](?:[\s、,，/和与及]*(?:每?\s*(?:周|星期|礼拜))?[一二三四五六日天])*)/;
    const match = work.match(weekly);
    if (/每?\s*个?\s*工作日/.test(work)) {
      cadence = "weekdays";
      weekdays = [1, 2, 3, 4, 5];
      work = work.replace(/每?\s*个?\s*工作日/, " ");
    } else if (/每?\s*周末/.test(work)) {
      cadence = "weekends";
      weekdays = [6, 7];
      work = work.replace(/每?\s*周末/, " ");
    } else if (match) {
      cadence = "weekly";
      weekdays = DAYS.filter(([, label]) => match[1].replace(/天/g, "日").includes(label)).map(([day]) => day);
      work = work.replace(weekly, " ");
    } else work = work.replace(/每天|每日|天天/, " ");

    const tm = work.match(/(?:(上午|早上|早晨|清晨|中午|下午|晚上|晚间|夜里)\s*)?(?:(\d{1,2})\s*[:：]\s*(\d{2})|([一二三四五六七八九十两\d]{1,3})\s*点(?:\s*(半)|(\d{1,2})\s*分?)?)/);
    if (tm) {
      let hour = number(tm[2] || tm[4]);
      const minute = tm[5] ? 30 : Number(tm[3] || tm[6] || 0);
      if (hour >= 0 && hour <= 23 && minute <= 59) {
        if ((/下午|晚上|晚间|夜里/.test(tm[1]) && hour >= 1 && hour <= 11) ||
            (tm[1] === "中午" && hour >= 1 && hour <= 5)) hour += 12;
        else if (/早上|早晨|清晨|上午/.test(tm[1]) && hour === 12) hour = 0;
        time_of_day = [hour, minute].map(v => String(v).padStart(2, "0")).join(":");
        work = work.replace(tm[0], " ");
      }
    }
    const times = work.match(/[xX×*]\s*(\d{1,2})(?![\p{L}\p{N}_])/u);
    const count = work.match(/([一二两三四五六七八九十\d]{1,2})\s*(杯|次|组|轮|遍|颗|粒|袋|回)/);
    if (times && Number(times[1]) > 0) {
      target_count = Number(times[1]);
      unit = "次";
      work = work.replace(times[0], " ");
    } else if (!times && count && number(count[1]) >= 1 && number(count[1]) <= 20) {
      target_count = number(count[1]);
      unit = count[2];
    }
    const title = work.trim().replace(/\s+/g, " ").replace(/^(?:必须|都要|需要|记得|定时|打卡|固定)\s*/, "")
      .replace(/^[ ，,。；;]+|[ ，,。；;]+$/g, "");
    return title ? { title: [...title].slice(0, 120).join(""), cadence, weekdays, time_of_day,
      target_count, unit, remind_minutes: time_of_day ? 15 : -1 } : null;
  }

  function preview(field) {
    const area = field.form.querySelector(".rt-preview");
    const rule = parseRoutine(field.value);
    if (!rule) {
      area.textContent = field.value.trim() ? "请补充日常名称" : "";
      return;
    }
    const period = rule.cadence === "weekly" ? "每周" + rule.weekdays.map(d => DAYS[d - 1][1]).join("、")
      : CADENCE_TEXT[rule.cadence];
    const chips = [period, rule.time_of_day || "时间不限", rule.target_count + (rule.unit || "次"),
      rule.remind_minutes < 0 ? "不弹通知" : "提前 " + rule.remind_minutes + " 分钟提醒"];
    area.innerHTML = chips.map(value => "<span>" + esc(value) + "</span>").join("");
  }

  function restoreDraft(el) {
    const field = el.querySelector("[data-rt-quick] input");
    field.value = drafts.get(el) || "";
    preview(field);
  }

  function dots(r) {
    return '<span class="rt-dots" title="近 7 天打卡">' + (r.recent_7 || []).map(d => {
      const cls = !d.scheduled ? "off" : d.status === "done" ? "done" : d.status === "skipped" ? "skip" : "todo";
      return `<i class="${cls}" title="${esc(d.date)} ${esc(d.weekday)} ${d.scheduled ? d.count + "/" + d.target_count : "非周期"}"></i>`;
    }).join("") + "</span>";
  }

  function rowHtml(r, manage = false) {
    const done = r.today_status === "done";
    const skipped = r.today_status === "skipped";
    const multi = Number(r.target_count) > 1;
    const unit = r.unit ? " " + esc(r.unit) : "";
    const prog = multi ? `<span class="rt-count">${r.today_count}/${r.target_count}${unit}</span>` : "";
    const streak = r.streak > 0 ? `<span class="rt-streak">连胜 ${r.streak} 天</span>` : "";
    const timeTag = r.time_of_day ? `<span class="rt-time">${esc(r.time_of_day)}</span>` : "";
    const actions = manage
      ? `<div class="rt-actions">
          ${r.scheduled_today ? (multi
            ? `<button type="button" class="primary rt-btn" data-rt-act="inc" data-rt="${esc(r.routine_id)}" ${done ? "disabled" : ""}>+1</button>`
            : `<button type="button" class="${done ? "" : "primary"} rt-btn" data-rt-act="${done ? "reset" : "done"}" data-rt="${esc(r.routine_id)}">${done ? "已完成 ✓" : "打卡"}</button>`) : ""}
          <button type="button" class="rt-btn" data-rt-act="pause" data-rt="${esc(r.routine_id)}">${r.paused ? "恢复" : "暂停"}</button>
          <button type="button" class="rt-btn" data-rt-act="edit" data-rt="${esc(r.routine_id)}">编辑</button>
        </div>`
      : `<div class="rt-actions">
          ${skipped
            ? `<button type="button" class="rt-btn" data-rt-act="reset" data-rt="${esc(r.routine_id)}">恢复今日</button>`
            : multi
              ? `${r.today_count > 0 ? `<button type="button" class="rt-btn" data-rt-act="dec" data-rt="${esc(r.routine_id)}" aria-label="减一次">-1</button>` : ""}
                 <button type="button" class="${done ? "" : "primary"} rt-btn" data-rt-act="${done ? "reset" : "inc"}" data-rt="${esc(r.routine_id)}">${done ? "已完成 ✓" : "+1"}</button>`
              : `<button type="button" class="${done ? "" : "primary"} rt-btn" data-rt-act="${done ? "reset" : "done"}" data-rt="${esc(r.routine_id)}">${done ? "已完成 ✓" : "打卡"}</button>`}
          ${!done && !skipped ? `<button type="button" class="rt-btn rt-ghost" data-rt-act="skip" data-rt="${esc(r.routine_id)}">跳过</button>` : ""}
          <button type="button" class="rt-btn rt-ghost" data-rt-act="edit" data-rt="${esc(r.routine_id)}">编辑</button>
        </div>`;

    return `<div class="rt-row${done ? " is-done" : ""}${skipped ? " is-skip" : ""}${r.paused ? " is-paused" : ""}">
      <div class="rt-main">
        <div class="rt-title-line">
          <strong>${esc(r.title)}</strong>${prog}${timeTag}${r.paused ? '<span class="tag">已暂停</span>' : ""}
        </div>
        <div class="rt-meta">
          <span>${esc(r.cadence_label)}</span>${streak}${dots(r)}
        </div>
      </div>
      ${actions}
    </div>`;
  }

  function bindContainer(el) {
    if (!el || el.dataset.rtBound) return;
    el.dataset.rtBound = "1";
    el.addEventListener("input", e => {
      if (!e.target.matches("[data-rt-quick] input")) return;
      drafts.set(el, e.target.value);
      preview(e.target);
    });
    el.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-rt-act],[data-rt-open]");
      if (!btn) return;
      if (btn.dataset.rtOpen === "new") return openEditor({});
      if (btn.dataset.rtOpen === "manage") return go("routines");
      const id = btn.dataset.rt;
      const item = (state.routines || []).find(r => r.routine_id === id);
      if (!item) return;
      const act = btn.dataset.rtAct;
      if (act === "edit") return openEditor(item);
      safely(async () => {
        if (act === "pause") {
          await api("routines/" + id, "PATCH", { expected_revision: item.revision, paused: !item.paused });
          toast(item.paused ? "已恢复日常" : "已暂停日常");
        } else if (act === "inc") {
          await api("routines/" + id + "/checkin", "POST", { expected_revision: 0, delta: 1 });
        } else if (act === "dec") {
          await api("routines/" + id + "/checkin", "POST", { expected_revision: 0, delta: -1 });
        } else if (act === "done") {
          await api("routines/" + id + "/checkin", "POST", { expected_revision: 0, status: "done" });
        } else if (act === "skip") {
          await api("routines/" + id + "/checkin", "POST", { expected_revision: 0, status: "skipped" });
        } else if (act === "reset") {
          await api("routines/" + id + "/checkin", "POST", { expected_revision: 0, status: "reset" });
        }
        await load();
      }, btn);
    });
    el.addEventListener("submit", (e) => {
      const form = e.target.closest("form[data-rt-quick]");
      if (!form) return;
      e.preventDefault();
      const field = form.querySelector("input");
      const value = field.value;
      const text = value.trim();
      if (!text) return;
      safely(async () => {
        await api("routines", "POST", { expected_revision: 0, text });
        if (drafts.get(el) === value) drafts.delete(el);
        if (field.isConnected && field.value === value) {
          field.value = "";
          preview(field);
        }
        toast("已添加日常打卡");
        await load();
      }, form.querySelector("button[type=submit]"));
    });
  }

  function renderTodayCard() {
    const box = $("routineCard");
    if (!box) return;
    bindContainer(box);
    box.hidden = view !== "today";
    if (view !== "today") return;
    const items = state.today_routines || [];
    const st = state.stats || { today_done: 0, today_total: 0, total: 0 };
    const headStat = st.today_total ? `今日 ${st.today_done}/${st.today_total}` : (st.total ? "今日无周期项" : "习惯与每周例会");
    box.innerHTML = `<div class="rt-head">
        <div><strong>日常打卡 · Routine</strong><small class="muted">${esc(headStat)}</small></div>
        <div class="rt-head-acts">
          <button type="button" class="rt-btn" data-rt-open="new">＋ 详细新建</button>
          <button type="button" class="rt-btn" data-rt-open="manage">全部 (${st.total})</button>
        </div>
      </div>
      <form class="rt-quick" data-rt-quick>
        <input type="text" autocomplete="off" aria-label="快录日常"
          placeholder="一句话添加日常：每天喝2杯水 / 每周三 14:30 开组会 / 工作日 22:00 复盘" />
        <button type="submit" class="primary">添加日常</button>
        <div class="rt-preview" aria-live="polite"></div>
      </form>
      <div class="rt-list">${items.length
        ? items.map(r => rowHtml(r, false)).join("")
        : '<p class="muted rt-empty">今天还没有安排周期打卡，在上方输入“每天喝2杯水”或“每周三 14:30 开组会”即可开始。</p>'}</div>`;
    restoreDraft(box);
  }

  function renderManager() {
    const list = $("list");
    bindContainer(list);
    const items = state.routines || [];
    const active = items.filter(r => !r.paused);
    const paused = items.filter(r => r.paused);
    list.innerHTML = `<div class="by-between">
        <p class="muted">日常规则按日期自动刷新打卡记录，不会把漏打的习惯堆成逾期垃圾任务；带时间点的日常会自动触发桌面提醒与浮窗倒计时。</p>
        <button type="button" class="primary" data-rt-open="new">＋ 新建日常</button>
      </div>
      <form class="panel rt-quick rt-quick-panel" data-rt-quick>
        <input type="text" autocomplete="off" aria-label="快录日常"
          placeholder="快录示例：每天喝2杯水 / 每周三 14:30 开组会 / 每周一三五跑步" />
        <button type="submit" class="primary">添加日常</button>
        <div class="rt-preview" aria-live="polite"></div>
      </form>
      <div class="group"><h3>启用中的日常</h3><b>${active.length}</b></div>
      <div class="panel rt-panel">${active.length ? active.map(r => rowHtml(r, true)).join("") : '<p class="muted rt-empty">暂无日常规则。</p>'}</div>
      ${paused.length ? `<div class="group"><h3>已暂停</h3><b>${paused.length}</b></div>
      <div class="panel rt-panel">${paused.map(r => rowHtml(r, true)).join("")}</div>` : ""}`;
    restoreDraft(list);
  }

  function openEditor(r) {
    const isEdit = Boolean(r && r.routine_id);
    const cadence = r.cadence || "daily";
    const days = Array.isArray(r.weekdays) ? r.weekdays : [3];
    const remind = r.remind_minutes != null ? r.remind_minutes : (r.time_of_day ? 15 : -1);
    const dayChecks = DAYS.map(([n, label]) =>
      `<label class="by-check"><input type="checkbox" name="rtDay" value="${n}" ${days.includes(n) ? "checked" : ""}>周${label}</label>`
    ).join("");
    panel(isEdit ? "编辑日常规则" : "新建日常规则", `
      <label>日常名称<input id="rt-title" value="${esc(r.title || "")}" placeholder="如：喝两杯水 / 开组会" /></label>
      <label>重复周期<select id="rt-cadence">
        ${Object.entries(CADENCE_TEXT).map(([k, v]) => `<option value="${k}" ${cadence === k ? "selected" : ""}>${v}</option>`).join("")}
      </select></label>
      <div id="rt-days-wrap" ${cadence === "weekly" ? "" : "hidden"}><small class="muted">选择星期（可多选）</small><div class="by-chips">${dayChecks}</div></div>
      <div class="flex">
        <label>每日目标次数<input id="rt-target" type="number" min="1" max="99" value="${esc(r.target_count || 1)}" /></label>
        <label>单位（可选）<input id="rt-unit" value="${esc(r.unit || "")}" placeholder="杯 / 次 / 组" /></label>
      </div>
      <div class="flex">
        <label>固定时间（可选）<input id="rt-time" type="time" value="${esc(r.time_of_day || "")}" /></label>
        <label>提醒设置<select id="rt-remind">
          <option value="-1" ${remind < 0 ? "selected" : ""}>不弹通知</option>
          <option value="0" ${remind === 0 ? "selected" : ""}>到点提醒</option>
          <option value="10" ${remind === 10 ? "selected" : ""}>提前 10 分钟</option>
          <option value="15" ${remind === 15 ? "selected" : ""}>提前 15 分钟</option>
          <option value="30" ${remind === 30 ? "selected" : ""}>提前 30 分钟</option>
          <option value="60" ${remind === 60 ? "selected" : ""}>提前 1 小时</option>
        </select></label>
      </div>
      <label>备注（可选）<input id="rt-note" value="${esc(r.note || "")}" placeholder="补充要求或准备事项" /></label>
      <div class="flex">
        <button type="button" class="primary" id="rt-save">${isEdit ? "保存修改" : "创建日常"}</button>
        ${isEdit ? '<button type="button" id="rt-delete">删除规则</button>' : ""}
      </div>`);
    $("rt-cadence").onchange = () => {
      $("rt-days-wrap").hidden = $("rt-cadence").value !== "weekly";
    };
    $("rt-time").onchange = () => {
      if ($("rt-time").value && Number($("rt-remind").value) < 0) $("rt-remind").value = "15";
    };
    $("rt-save").onclick = (e) => safely(async () => {
      const cad = $("rt-cadence").value;
      const picked = [...document.querySelectorAll('#detail input[name="rtDay"]:checked')].map(n => Number(n.value));
      const payload = {
        expected_revision: isEdit ? r.revision : 0,
        title: $("rt-title").value.trim(),
        cadence: cad,
        weekdays: cad === "weekly" ? picked : [],
        target_count: Number($("rt-target").value || 1),
        unit: $("rt-unit").value.trim(),
        time_of_day: $("rt-time").value.trim(),
        remind_minutes: Number($("rt-remind").value),
        note: $("rt-note").value.trim(),
      };
      await api(isEdit ? "routines/" + r.routine_id : "routines", isEdit ? "PATCH" : "POST", payload);
      $("drawer").close();
      toast(isEdit ? "日常规则已更新" : "日常规则已创建");
      await load();
    }, e.currentTarget);
    if ($("rt-delete")) {
      $("rt-delete").onclick = (e) => safely(async () => {
        await api("routines/" + r.routine_id + "/delete", "POST", { expected_revision: r.revision });
        $("drawer").close();
        toast("已删除日常规则");
        await load();
      }, e.currentTarget);
    }
  }

  function sync(data) {
    state = data || state;
    renderTodayCard();
  }

  return { sync, renderTodayCard, renderManager, openEditor, parseRoutine, stats: () => state.stats };
})();
