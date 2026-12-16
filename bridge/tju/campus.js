"use strict";
function createCampus({ mobile = false, go, openTask, reload, toast }) {
  const api = taskClient.api;
  const esc = (v) =>
    String(v ?? "").replace(
      /[&<>"']/g,
      (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c],
    );
  const host = document.getElementById("campus");
  const home = document.getElementById("campusHome");
  const pop = document.createElement("dialog");
  pop.className = "cp-pop";
  document.body.append(pop);
  const dayNames = "一二三四五六日";
  const parse = (v) => new Date(v + "T12:00:00Z");
  const shift = (value, i) => new Date(parse(value).getTime() + 86400000 * i).toISOString().slice(0, 10);
  const offset = (d, b) => Math.round((parse(d) - parse(b)) / 86400000);
  const monday = (d) => shift(d, -((parse(d).getUTCDay() + 6) % 7));
  const md = (d) => Number(d.slice(5, 7)) + "月" + Number(d.slice(8)) + "日";
  const min = (t) => Number(t.slice(0, 2)) * 60 + Number(t.slice(3, 5));
  const color = (name) => [...name].reduce((n, c) => (n * 31 + c.charCodeAt(0)) % 7, 0);
  const open = (t) => t.status !== "done" || t.delivery_status === "pending" || !!taskClient.attention(t);
  const empty = (label) =>
    `<div class="cp-card cp-empty">${esc(label)}${mobile ? "" : '<button data-cp="platforms">管理课程平台</button>'}</div>`;
  const btn = (k, label, value = "", cls = "") =>
    `<button data-cp="${k}" data-value="${esc(value)}" class="${cls}">${esc(label)}</button>`;
  const info = (...parts) => parts.filter(Boolean).map(esc).join(" · ");
  const allExams = () => data.courseTasks.filter(t => t.kind === "exam");
  const addExam = () => mobile ? "" : btn("newExam", "＋ 添加考试", "", "cp-main");
  let data,
    view,
    selected = "",
    daily = mobile,
    serial = 0,
    timer,
    preview,
    groupList = [],
    lastStatus = "";
  function dialog(title, content) {
    pop.innerHTML = `<header><h2>${esc(title)}</h2>${btn("close", "关闭")}</header><div class="cp-inner">${content}<p class="cp-error" role="status"></p></div>`;
    if (!pop.open) pop.showModal();
    pop.scrollTop = 0;
  }
  function fail(e) {
    const message = e.status === 409 ? "数据已更新，请刷新页面核对后重试" : e.message;
    if (pop.open) pop.querySelector(".cp-error").textContent = message;
    else toast(message);
  }
  function summary() {
    const x = data.next,
      exam = data.exam;
    const week = !data.termStart
      ? "学期设置"
      : data.week > 0 && data.week < 54
        ? `第 ${data.week} 周`
        : "学期外";
    const countdown = exam ? offset(exam.at.slice(0, 10), data.today) : 0;
    const total = allExams().length;
    home.innerHTML = `<button data-cp="schedule" class="cp-short"><small>${esc(week)}　/　下一节课</small>
   <strong>${esc(x?.name || (data.hasSlots ? "近期暂无课程" : "查看我的课表"))}</strong>
   <span>${x ? info(md(x.day) + "（北京）", x.start, x.room) : data.current ? "正在上课 · " + esc(data.current.name) : data.termStart ? "本周安排与上课地点" : "设置开学日期，查看教学周"}</span></button>
   <button class="cp-short cp-exam" data-cp="exams"><small>考试安排${total ? " · 共 " + total + " 场" : ""}${exam ? "　/　" + (countdown === 0 ? "今天" : "还有 " + countdown + " 天") : ""}</small>
   <strong>${esc(exam?.title || (total ? "暂无即将开始的考试" : "近期暂无考试"))}</strong><span>${exam ? info(exam.at, data.courseTasks.find((t) => t.task_uuid === exam.task_uuid)?.place) : total ? "查看全部考试" : mobile ? "查看考试安排" : "查看或添加考试"}</span></button>`;
  }
  async function load(next, range) {
    const id = ++serial;
    view = next;
    clearTimeout(timer);
    const calendarOnly = ["inbox", "tasks", "archive"].includes(view);
    if (!calendarOnly && !["schedule", "courses", "exams", "today", "platforms"].includes(view)) {
      host.hidden = home.hidden = true;
      return;
    }
    let query = range || "";
    if (next === "schedule" && selected) {
      let d = monday(selected);
      query = `?from=${d}&to=${shift(d, 6)}`;
    }
    const result = await api("campus/overview" + query);
    if (id !== serial) return;
    if (
      mobile &&
      data &&
      host.dataset.page === next &&
      host.dataset.selected === selected &&
      host.dataset.mode === String(daily) &&
      JSON.stringify(data) === JSON.stringify(result)
    )
      return;
    data = result;
    if (calendarOnly) {
      host.hidden = home.hidden = true;
      return;
    }
    if (!selected) selected = data.today;
    host.dataset.page = next;
    host.dataset.selected = selected;
    host.dataset.mode = String(daily);
    host.hidden = next === "today";
    home.hidden = next !== "today";
    if (next === "today") {
      summary();
      return;
    }
    if (next === "platforms" && !mobile) {
      lastStatus = "";
      host.innerHTML = '<p class="cp-muted">正在读取平台状态…</p>';
      await status();
      return;
    }
    render();
  }
  function render() {
    if (view === "schedule") timetable();
    if (view === "courses") courses();
    if (view === "exams") exams();
  }
  function timetable() {
    const first = monday(selected),
      dates = Array.from({ length: 7 }, (_, i) => shift(first, i));
    const n = data.termStart ? Math.floor(offset(first, data.termStart) / 7) + 1 : 0;
    const label = !data.termStart ? "未设置学期" : n < 1 ? "开学前" : n > 53 ? "学期外" : "第 " + n + " 周";
    const sub = daily
      ? md(selected) + " 周" + dayNames[dates.indexOf(selected)]
      : md(first) + " – " + md(dates[6]);
    const nav = `<div class="cp-bar"><div class="cp-week"><strong>${label}</strong>${esc(sub)}</div>
    <div class="cp-actions">${btn("step", daily ? "前一天" : "上周", -1)}${btn("now", daily ? "今天" : "本周", "", "cp-main")}${btn("step", daily ? "后一天" : "下周", 1)}
    ${btn("mode", daily ? "周视图" : "日视图")}${mobile ? "" : btn("refreshSchool", "同步教务") + btn("term", "学期设置") + btn("new", "＋ 添加课程")}</div></div>`;
    const notice = data.termStart
      ? ""
      : `<div class="cp-card cp-prompt">已读取 ${data.slots.length} 条排课。请在电脑端设置开学日，启用按周筛选。${mobile ? "" : btn("term", "设置开学日")}</div>`;
    const events = data.events.map((x) => ({ ...x }));
    for (const t of data.courseTasks) {
      if (!open(t) || t.kind !== "exam") continue;
      const stamp = t.starts_at || t.deadline;
      if (!stamp || !dates.includes(stamp.slice(0, 10)) || stamp.length < 16) continue;
      const start = stamp.slice(11, 16);
      events.push({
        day: stamp.slice(0, 10),
        name: t.title,
        start,
        end: "",
        exam: true,
        room: t.place,
        id: t.task_uuid,
      });
    }
    const slotButton = (
      s,
      style = "",
    ) => `<button title="${info(s.name, s.start, s.end, s.room, s.teacher)}" class="cp-block tone${s.exam ? 7 : color(s.name)} ${s.conflict ? "collision" : ""} ${data.current?.slot_id === s.slot_id && data.current?.day === s.day ? "happening" : ""}" style="${style}" data-cp="${s.exam ? "task" : "class"}" data-value="${esc(s.id || s.slot_id)}">
   <small>${esc(s.start)}${s.end ? "–" + esc(s.end) : " 考试"}</small><b>${esc(s.name)}</b><span>${esc(s.room || "地点待定")}</span>${s.conflict ? "<em>冲突</em>" : ""}</button>`;
    let content;
    if (daily) {
      const today = events.filter((e) => e.day === selected).sort((a, b) => a.start.localeCompare(b.start));
      content = `<div class="cp-dates">${dates.map((d, i) => `<button data-cp="jump" data-value="${d}" aria-pressed="${d === selected}">${dayNames[i]}<b>${Number(d.slice(8))}</b></button>`).join("")}</div>
      <div class="cp-daily">${today.map((s) => slotButton(s)).join("") || empty("这一天没有课程或考试")}</div>`;
    } else {
      const start = Math.floor(Math.min(480, ...events.map((e) => min(e.start))) / 60);
      const end = Math.ceil(
        Math.max(1200, ...events.map((e) => (e.end ? min(e.end) : min(e.start) + 60))) / 60,
      );
      const hrs = Array.from({ length: end - start }, (_, i) => start + i);
      content = `<div class="cp-grid-scroll"><div class="cp-grid" style="--hours:${hrs.length}">
      <div class="cp-day">北京<br>时间</div>${dates.map((d, i) => `<button data-cp="jump" data-value="${d}" class="cp-day ${d === data.today ? "is-today" : ""}">周${dayNames[i]} <b>${Number(d.slice(5, 7))}/${Number(d.slice(8))}</b></button>`).join("")}
      <div class="cp-hours">${hrs.map((h) => `<span>${String(h).padStart(2, "0")}:00</span>`).join("")}</div>
      ${dates
        .map((d) => {
          const day = events.filter((e) => e.day === d).sort((a, b) => a.start.localeCompare(b.start));
          let groups = [],
            stop = -1;
          for (const s of day) {
            const at = min(s.start);
            s.until = s.end ? min(s.end) : at + 60;
            if (at >= stop) groups.push([]);
            groups.at(-1).push(s);
            stop = Math.max(stop, s.until);
          }
          return `<div class="cp-col ${d === data.today ? "is-today" : ""}">${groups
            .map((g) =>
              g
                .map((s, j) => {
                  const at = min(s.start);
                  if (g.length > 1) s.conflict = true;
                  return slotButton(
                    s,
                    `top:calc(var(--hour) * ${at / 60 - start} + 2px);height:calc(var(--hour) * ${(s.until - at) / 60} - 4px);left:calc(${(100 * j) / g.length}% + 3px);width:calc(${100 / g.length}% - 6px)`,
                  );
                })
                .join(""),
            )
            .join("")}</div>`;
        })
        .join("")}</div></div>`;
    }
    host.innerHTML =
      nav +
      notice +
      (!data.termStart && data.slots.length
        ? '<div class="cp-card"><strong>全部排课 · 尚未按周筛选</strong>' +
          data.slots
            .slice()
            .sort((a, b) => a.weekday - b.weekday || a.start.localeCompare(b.start))
            .map(
              (s) =>
                '<div class="cp-task">' +
                btn(
                  "class",
                  "周" +
                    dayNames[s.weekday - 1] +
                    "　" +
                    s.start +
                    "–" +
                    s.end +
                    "　" +
                    s.name +
                    "　" +
                    s.room +
                    "　" +
                    s.weeks +
                    " 周 " +
                    s.parity,
                  s.slot_id,
                ) +
                "</div>",
            )
            .join("") +
          "</div>"
        : !data.slots.length && !events.length
          ? empty("尚未添加课程，可同步天津大学教务课表或手动添加。")
          : content) +
      `<div class="cp-foot">时间均为北京时间 · ${events.length} 项周安排 · 点击课程查看教师、周次与任务</div>`;
    const exams = allExams();
    host.insertAdjacentHTML("beforeend",'<div class="cp-bar"><strong>考试安排 · '+exams.length+' 场</strong><div class="cp-actions">'+btn("exams","查看全部")+addExam()+'</div></div><div class="cp-card">'+
      (exams.filter(open).map(taskItem).join("")||'<p class="cp-muted">暂无待参加的考试</p>')+"</div>");
    groupList = groups();
  }
  function groups() {
    const map = new Map();
    const group = (name) => {
      if (!map.has(name)) map.set(name, { name, slots: [], tasks: [] });
      return map.get(name);
    };
    data.slots.forEach((s) => group(s.name).slots.push(s));
    data.progress.forEach((p) => (group(p.courseGroup || p.name).percent = p.percent));
    data.courseTasks.forEach((t) => group(t.courseGroup || t.source_title).tasks.push(t));
    return [...map.values()].sort(
      (a, b) =>
        b.tasks.filter(open).length - a.tasks.filter(open).length || a.name.localeCompare(b.name, "zh-CN"),
    );
  }
  function taskItem(t) {
    const date = t.starts_at || t.deadline;
    const title = info(
      t.provider === "manual-exam" ? "手动添加" : t.kind === "exam" ? (t.provider === "tju" ? "教务同步" : "考试") : t.kind === "quiz" ? "测验" : "作业",
      t.starts_at ? (t.kind === "exam" ? date + (date.length === 10 ? " 时间待定" : "") : "开始 " + date) : date ? "截止 " + date : "日期待定",
      t.place,
      t.seat ? "座位 " + t.seat : "",
    );
    return `<div class="cp-task"><button data-cp="task" data-value="${t.task_uuid}"><small>${title}</small><strong>${esc(t.title)}</strong>
    <span>${info(t.source_title, taskClient.attention(t) || (t.delivery_status === "pending" ? "待交付" : taskClient.status[t.status]), t.provider === "zhs" ? "平台" + (taskClient.status[t.submission_status] || "未知") : "", t.chat ? "已关联微信" : "", t.artifacts ? t.artifacts + " 份成果" : "")}</span></button>
    ${mobile ? "" : `<div class="cp-actions">${t.provider === "manual-exam" ? btn("editExam","编辑考试",t.task_uuid) : ""}${btn("folder", "打开材料目录", t.task_uuid)}${open(t) && !taskClient.attention(t) ? btn("agent", t.delivery_status === "pending" ? "核对交付" : "交给 Codex", t.task_uuid) : ""}</div>`}
    ${t.attachments?.length ? `<small>材料　${t.attachments.map(esc).join("、")}</small>` : ""}</div>`;
  }
  function exams() {
    const tasks = allExams();
    const manual = tasks.filter(t => t.provider === "manual-exam").length;
    const school = tasks.filter(t => t.provider === "tju").length;
    host.innerHTML =
      `<div class="cp-bar"><strong>考试安排 · ${tasks.length} 场</strong><div class="cp-actions"><span>${info(school && "教务 " + school + " 场", manual && "手动 " + manual + " 场", "北京时间")}</span>${addExam()}</div></div>` +
      (tasks.length
        ? `<div class="cp-card">${tasks.map(taskItem).join("")}</div>`
        : empty(mobile ? "暂无考试安排" : "暂无考试，可手动添加或同步教务。")) +
      (data.archivedExams ? btn("archive", "另有 " + data.archivedExams + " 场已取消或忽略，前往归档查看", "", "cp-notice") : "");
  }
  function courses() {
    groupList = groups();
    const reviews = data.courseTasks.filter((t) => t.review);
    host.innerHTML = `<div class="cp-bar"><strong>全部课程 · ${groupList.length}</strong><div class="cp-actions">${mobile ? "" : btn("platforms", "课程平台") + btn("syncall", "同步已登录平台", "", "cp-main")}</div></div>
    ${data.matches?.length ? btn("matches", "发现 " + data.matches.length + " 条可能重复的微信任务 · 核对关联", "", "cp-notice") : ""}
    ${reviews.length ? btn("reviews", reviews.length + " 条历史任务缺少平台编号 · 核对来源", "", "cp-notice") : ""}
    ${
      groupList.length
        ? `<div class="cp-cards">${groupList
            .map((g, i) => {
              const pending = g.tasks.filter(open),
                teachers = [...new Set(g.slots.map((s) => s.teacher).filter(Boolean))];
              return `<button data-cp="course" data-value="${i}" class="cp-card cp-course tone${color(g.name)}">
       <small>${info(g.slots.some((s) => s.provider === "tju") ? "天津大学教务" : g.slots.length ? "手动排课" : "", g.percent != null || g.tasks.some((t) => t.provider === "zhs") ? "知到" : "", g.slots[0]?.category) || "课程任务"}</small>
       <strong>${esc(g.name)}</strong><span>${esc(teachers.join("、") || g.tasks.length + " 项课程任务")}</span>
       ${progress(g)}<span class="cp-due">${pending.length ? "待完成 " + pending.length + " 项　" + esc((pending[0].deadline || pending[0].starts_at).slice(0, 16)) : "暂无待办"}</span></button>`;
            })
            .join("")}</div>`
        : empty("暂无课程，登录后可同步课表、作业与进度。")
    }`;
  }
  function progress(g) {
    return g.percent == null
      ? ""
      : `<span>学习进度 ${g.percent}%</span><progress aria-label="学习进度" value="${g.percent}" max="100"></progress>`;
  }
  function course(g) {
    if (!g) return;
    const sorted = g.tasks.slice().sort((a, b) => Number(open(b)) - Number(open(a)));
    dialog(
      g.name,
      progress(g) +
        g.slots
          .map(
            (s) =>
              `<p>${info("周" + dayNames[s.weekday - 1], s.start + "–" + s.end, s.room, s.teacher, s.weeks ? s.weeks + " 周" : "", s.parity)}</p>`,
          )
          .join("") +
        (mobile
          ? ""
          : '<div class="cp-actions"><a href="https://classes.tju.edu.cn/eams/homeExt.action" target="_blank" rel="noreferrer">教务系统 ↗</a><a href="https://onlineweb.zhihuishu.com/onlinestuh5" target="_blank" rel="noreferrer">知到 ↗</a></div>') +
        `<h3>课程任务 · ${g.tasks.length}</h3>` +
        (sorted.map(taskItem).join("") || "<p>暂无关联任务</p>"),
    );
  }
  function showClass(id) {
    const s = data.slots.find((x) => x.slot_id === id);
    if (!s) return;
    const tasks = data.courseTasks.filter((t) => (t.courseGroup || t.source_title) === s.name);
    dialog(
      s.name,
      `<strong>周${dayNames[s.weekday - 1]}　${esc(s.start)} – ${esc(s.end)}</strong>
    <p>${info(s.weeks ? s.weeks + " 周" : "每周", s.parity, s.category)}</p><p>教室　${esc(s.room || "待定")}</p><p>教师　${esc(s.teacher || "待定")}</p><p>${esc(s.note)}</p>
    <div class="cp-actions">${mobile ? "" : btn("edit", "编辑课程", id) + btn("remove", "从课表移除", id)}</div>
    <h3>关联任务 · ${tasks.length}</h3>${tasks.map(taskItem).join("") || "<p>暂无关联作业</p>"}`,
    );
  }

  const save = (k, body = {}) => api("campus/" + k, "POST", { expected_revision: data.revision, ...body });
  async function status() {
    clearTimeout(timer);
    const res = await api("campus/status");
    if (view !== "platforms") return;
    const items = Object.entries(res.platforms);
    if (JSON.stringify(res.platforms) !== lastStatus) {
      lastStatus = JSON.stringify(res.platforms);
      host.innerHTML =
        '<div class="cp-bar"><strong>平台连接</strong><span>登录成功、启动工作台或手动同步时更新</span></div><div class="cp-platforms">' +
        items
          .map(
            ([
              key,
              x,
            ]) => `<section class="cp-card cp-platform" data-campus-site="${key}"><small>${key === "tju" ? "教务系统　/　课表与考试" : "智慧树　/　作业、测验与学习进度"}</small><h2>${esc(x.label)}</h2>
      <p class="${["error", "expired"].includes(x.state) ? "cp-error" : ""}" role="status">${key === "tju" && !x.busy && ["success","partial"].includes(x.state) ? "上次同步读取　" : ""}${esc(x.message)}</p>
      ${x.qr ? `<img width="210" height="210" src="data:image/png;base64,${x.qr}" alt="请扫码登录${esc(x.label)}">` : ""}
      <div class="cp-actions">${x.busy ? btn("cancel", "取消", key) : x.connected ? btn("sync", "立即同步", key, "cp-main") + btn("login", "重新扫码", key) + btn("logout", "退出登录", key) : btn("login", "扫码登录", key, "cp-main")}${key === "tju" ? btn("exams", "查看考试安排") : ""}</div>
      <small>最近同步　${esc(x.last_success || "暂无记录")}</small></section>`,
          )
          .join("") +
        `</div><section class="cp-card cp-transfer"><div><strong>导入旧课程工作台</strong><p>预览课表、任务、进度与本地附件。原文件保留，登录状态需重新授权。</p></div>
      ${btn("preview", data.imported ? "再次预览" : "预览数据", "", "cp-main")}</section><p class="cp-muted">只读取课程信息与已授权材料，不自动提交作业。退出后会清除本机登录凭据并保留已同步内容。</p>`;
    }
    if (items.some(([, x]) => x.busy)) timer = setTimeout(() => status().catch(fail), 1600);
  }
  function examEditor(t = {}) {
    const names = [...new Set(data.slots.map(s => s.name))];
    const stamp = t.starts_at || "";
    const course = t.source_title === "手动考试" ? "" : t.source_title;
    dialog(t.task_uuid ? "编辑考试" : "添加考试", `
      <form class="cp-form cp-exam-form" data-save="exam" data-revision="${t.revision || 0}">
        <input type="hidden" name="task_uuid" value="${esc(t.task_uuid)}">
        <label>考试名称<input name="title" value="${esc(t.title)}" maxlength="180" placeholder="例如 高等数学期末考试" required autofocus></label>
        <label>关联课程（可选）<input name="course" list="cp-exam-courses" value="${esc(course)}" maxlength="180" placeholder="选择或输入课程名"></label>
        <datalist id="cp-exam-courses">${names.map(name => `<option value="${esc(name)}"></option>`).join("")}</datalist>
        <label>考试日期<input name="date" type="date" required value="${esc(stamp.slice(0,10) || (view === "schedule" ? selected : ""))}"></label>
        <label>开始时间（北京时间，可选）<input name="time" type="time" value="${esc(stamp.slice(11,16))}"></label>
        <label>考场（可选）<input name="place" value="${esc(t.place)}" maxlength="180" placeholder="教学楼和教室"></label>
        <label>座位号（可选）<input name="seat" value="${esc(t.seat)}" maxlength="40"></label>
        <label class="cp-wide">备注（可选）<textarea name="notes" rows="2" maxlength="4000" placeholder="考试范围、携带物品等">${esc(t.notes)}</textarea></label>
        <small class="cp-muted">手动考试独立保存，教务同步不会覆盖。</small>
        <button class="cp-main" type="submit">保存考试</button>
      </form>`);
  }
  function editor(s = {}) {
    const inp = (label, key, type = "text", value = "", extra = "") =>
      `<label>${label}<input name="${key}" type="${type}" value="${esc(s[key] ?? value)}" ${extra}></label>`;
    const choice = (label, k, items, active) =>
      `<label>${label}<select name="${k}">${items.map(([id, title]) => `<option value="${id}" ${id === active ? "selected" : ""}>${title}</option>`).join("")}</select></label>`;
    dialog(
      s.slot_id ? "编辑课程" : "添加课程",
      `<form class="cp-form" data-save="slot">${inp("课名", "name", "text", "", "required")}${inp("教师", "teacher")}
    ${choice(
      "星期",
      "weekday",
      [...dayNames].map((x, i) => [i + 1, "周" + x]),
      s.weekday || ((parse(selected).getUTCDay() + 6) % 7) + 1,
    )}
    ${inp("教室", "room")}${inp("开始时间", "start", "time", "08:30", "required")}${inp("结束时间", "end", "time", "10:05", "required")}
    ${inp("上课周次", "weeks", "text", "1-16", 'placeholder="1-8,10-16" required')}${choice(
      "单双周",
      "parity",
      ["每周", "单周", "双周"].map((x) => [x, x]),
      s.parity,
    )}
    ${inp("类别", "category")}${inp("备注", "note")}<input type="hidden" name="slot_id" value="${esc(s.slot_id)}"><button class="cp-main">保存到课表</button></form>`,
    );
  }
  pop.addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = e.target;
    const b = f.querySelector("button");
    if (b.disabled || !f.reportValidity()) return;
    b.disabled = true;
    try {
      const body = Object.fromEntries(new FormData(f));
      if (f.dataset.save === "exam") body.expected_revision = Number(f.dataset.revision);
      await save(f.dataset.save, body);
      pop.close();
      await reload();
      if (f.dataset.save === "exam") toast("考试已保存");
    } catch (err) {
      fail(err);
    } finally {
      b.disabled = false;
    }
  });
  async function run(k, v) {
    const task = (id) => data.courseTasks.find((x) => x.task_uuid === id);
    if (["schedule", "courses", "exams", "today", "platforms"].includes(k)) return go(k);
    if (k === "close") return pop.close();
    if (k === "course") return course(groupList[+v]);
    if (k === "class") return showClass(v);
    if (k === "task" || k === "agent") {
      pop.close();
      return openTask(v, k === "agent");
    }
    if (k === "folder") {
      await api("tasks/" + v + "/workspace", "POST", { expected_revision: task(v).revision, open: true });
      return;
    }
    if (k === "step" || k === "now" || k === "jump" || k === "mode") {
      if (k === "step") selected = shift(selected, +v * (daily ? 1 : 7));
      if (k === "now") selected = data.today;
      if (k === "jump") {
        selected = v;
        daily = true;
      }
      if (k === "mode") daily = !daily;
      return load("schedule");
    }
    if (mobile) return;
    if (k === "archive") return go("archive");
    if (k === "newExam") return examEditor();
    if (k === "editExam") return examEditor(task(v));
    if (k === "term") {
      return dialog(
        "学期设置",
        `<p>请选择第一教学周内的日期，保存时自动对齐到周一。课表与考试采用北京时间。</p>
    <form class="cp-form" data-save="term"><label>开学日期<input type="date" name="date" required value="${esc(data.termStart || "")}"></label><button class="cp-main">保存学期</button></form>`,
      );
    }
    if (k === "new" || k === "edit") return editor(data.slots.find((x) => x.slot_id === v));
    if (k === "remove")
      return dialog(
        "从课表移除",
        `<p>移除这条排课的所有周次，保留关联任务。</p>${btn("confirmRemove", "确认移除", v, "cp-main")}`,
      );
    if (k === "confirmRemove") await save("slot", { slot_id: v, remove: true });
    if (k === "preview") {
      const response = await api("campus/preview");
      preview = response.preview;
      data.revision = response.revision;
      if (preview.error) return dialog("旧工作台数据", esc(preview.error));
      const p = preview;
      return dialog(
        "导入预览",
        `<p>第一教学周　${esc(p.termStart || "未设置")}</p><p>${p.classes} 条排课 · ${p.exams} 场考试 · ${p.progress} 条学习进度</p>
     <p>${p.tasks} 项任务，其中 ${p.done} 项已完成，${p.review} 项需要核对来源。</p>
     <p>${p.references} 处附件引用 · ${p.files} 个文件 · ${p.missing} 个未找到</p>
     <p>导入前会备份数据库。同一份数据只导入一次，缺失文件会跳过。</p>${btn("import", "确认导入全部", "", "cp-main")}`,
      );
    }
    if (k === "import") {
      const r = await save("import", { signature: preview.signature });
      pop.close();
      toast(r.already ? "这份数据已导入" : "导入成功，已保留原文件");
      return go("courses");
    }
    if (k === "refreshSchool") {
      const state = (await api("campus/status")).platforms.tju;
      if (!state.connected) return go("platforms");
      if (!state.busy) await save("tju/sync");
      toast("正在同步教务课表和考试…");
      const poll = async () => {
        if (view !== "schedule") return;
        const current = (await api("campus/status")).platforms.tju;
        if (current.busy) {
          timer = setTimeout(() => poll().catch(fail), 1600);
          return;
        }
        toast(current.message);
        if (!pop.open) await reload();
      };
      return poll();
    }
    if (k === "syncall") {
      const states = Object.entries((await api("campus/status")).platforms);
      await Promise.allSettled(
        states.filter(([, x]) => x.connected && !x.busy).map(([site]) => save(site + "/sync")),
      );
      return go("platforms");
    }
    if (["login", "sync", "cancel", "logout"].includes(k)) {
      await save(v + "/" + k);
      return status();
    }
    if (k === "reviews")
      return dialog(
        "历史任务核对",
        "<p>以下记录缺少完整的平台编号，请核对原任务。确认后仅移除提示。</p>" +
          data.courseTasks
            .filter((t) => t.review)
            .map((t) => taskItem(t) + btn("review", "已核对", t.task_uuid))
            .join(""),
      );
    if (k === "review") await save("review", { task: v });
    if (k === "matches")
      return dialog(
        "核对微信任务",
        "<p>确认合并后保留课程任务、两边的来源和消息证据，原微信任务归档。</p>" +
          data.matches
            .map(
              ({ course, chat }, i) =>
                `<div class="cp-pair"><strong>课程　${esc(task(course).title)}</strong><p>${info(task(course).source_title, task(course).deadline)}</p><strong>微信　${esc(chat.title)}</strong><p>${info(chat.source_title, chat.deadline)}</p>${btn("merge", "确认合并", i, "cp-main")}</div>`,
            )
            .join(""),
      );
    if (k === "merge") {
      const { course, chat } = data.matches[+v];
      await save("merge", {
        task: course,
        other: chat.task_uuid,
        expected_revision: task(course).revision,
        other_revision: chat.revision,
      });
    }
    pop.close();
    await reload();
  }
  document.addEventListener("click", async (e) => {
    const b = e.target.closest("button[data-cp]");
    if (!b) return;
    b.disabled = true;
    try {
      await run(b.dataset.cp, b.dataset.value);
    } catch (err) {
      fail(err);
    } finally {
      b.disabled = false;
    }
  });
  let touch;
  host.addEventListener(
    "touchstart",
    (e) => {
      touch = e.target.closest(".cp-daily") && e.touches[0];
    },
    { passive: true },
  );
  host.addEventListener(
    "touchend",
    (e) => {
      if (!touch) return;
      const end = e.changedTouches[0],
        dx = end.clientX - touch.clientX;
      if (Math.abs(dx) > 55 && Math.abs(end.clientY - touch.clientY) < 45)
        run("step", dx > 0 ? -1 : 1).catch(fail);
      touch = null;
    },
    { passive: true },
  );
  return {
    load,
    get data() {
      return data;
    },
    showClass,
    busy: () => pop.open,
    reset() {
      clearTimeout(timer);
      serial++;
      pop.close();
      data = null;
      selected = "";
      home.hidden = host.hidden = true;
      host.innerHTML = home.innerHTML = pop.innerHTML = "";
      groupList = [];
    },
  };
}
