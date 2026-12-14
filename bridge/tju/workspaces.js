/* Multi-dimensional workspace & folder organization view (local workbench only). */
"use strict";
const workspaceUI = (() => {
  let overview = null;
  let dimension = "contact"; // contact | project | urgency | disk

  const MODES = {
    adaptive: "自适应（项目/课程优先，其余按联系人来源）",
    contact: "按联系人 / 群聊来源（方便回消息源核对）",
    project: "按项目 / 课程 / 身份",
    month: "按月份归档（YYYY-MM）",
  };
  const DIMS = [
    ["contact", "按联系人 / 来源"],
    ["project", "按项目 / 课程 / 空间"],
    ["urgency", "按轻重缓急"],
    ["disk", "仅已建磁盘目录"],
  ];

  function groupedItems(items) {
    const map = new Map();
    const filtered = dimension === "disk" ? items.filter(it => it.materialized) : items;
    for (const it of filtered) {
      let key;
      if (dimension === "contact") key = it.contact_group;
      else if (dimension === "project") key = it.project_group;
      else if (dimension === "urgency") key = it.urgency_group;
      else {
        const parts = (it.rel_path || "").split("/");
        key = parts.length > 1 ? parts.slice(0, -1).join("/") : "根目录 / 旧版目录";
      }
      if (!map.has(key)) map.set(key, []);
      map.get(key).push(it);
    }
    const order = ["已逾期", "高优 / 临近", "进行中 / 待交付", "普通待办", "已归档"];
    return [...map.entries()].sort((a, b) => {
      if (dimension === "urgency") return order.indexOf(a[0]) - order.indexOf(b[0]);
      if (a[0] === "未归类项目" || a[0] === "手动待办") return 1;
      if (b[0] === "未归类项目" || b[0] === "手动待办") return -1;
      return b[1].length - a[1].length || a[0].localeCompare(b[0], "zh-CN");
    });
  }

  function renderView() {
    const list = $("list");
    if (!overview) return;
    bind(list);
    const spaces = overview.spaces || [];
    const sum = overview.summary || {};
    const groups = groupedItems(overview.items || []);
    const spaceOpts = (cur) =>
      '<option value="">不指定项目空间</option>' +
      spaces.map(s => `<option value="${esc(s.space_id)}" ${cur === s.space_id ? "selected" : ""}>空间 · ${esc(s.name)}</option>`).join("");

    list.innerHTML = `
      <div class="panel ws-bar">
        <div class="ws-top">
          <div>
            <strong>新建工作区默认归类策略</strong>
            <p class="muted">切换策略不会擅自搬动已有目录；轻任务默认不建空文件夹，仅在有附件或交接时按需落盘。</p>
          </div>
          <div class="ws-controls">
            <select id="wsMode" aria-label="默认归类策略">
              ${Object.entries(MODES).map(([k, v]) => `<option value="${k}" ${overview.grouping_mode === k ? "selected" : ""}>${esc(v)}</option>`).join("")}
            </select>
            <button type="button" class="primary" data-ws-act="new-space">＋ 新建项目空间</button>
          </div>
        </div>
        <div class="ws-summary">
          <span>任务 ${sum.total_tasks || 0}</span>
          <span>已落盘目录 ${sum.materialized_count || 0}</span>
          <span>附件 ${sum.attachment_count || 0}</span>
          <span>成果 ${sum.artifact_count || 0}</span>
          <span>自定义项目空间 ${spaces.length}</span>
        </div>
        ${spaces.length ? `<div class="ws-spaces">${spaces.map(s =>
          `<span class="ws-space-chip">${esc(s.name)} <small>(${s.task_count})</small>
            <button type="button" data-ws-act="edit-space" data-sid="${esc(s.space_id)}" aria-label="编辑空间 ${esc(s.name)}">改</button>
            <button type="button" data-ws-act="del-space" data-sid="${esc(s.space_id)}" aria-label="删除空间 ${esc(s.name)}">×</button></span>`
        ).join("")}</div>` : ""}
      </div>
      <div class="ws-dims" role="tablist" aria-label="多维视图切换">
        ${DIMS.map(([k, label]) => `<button type="button" role="tab" data-ws-dim="${k}" aria-selected="${dimension === k}">${esc(label)}</button>`).join("")}
      </div>
      ${groups.length ? groups.map(([name, rows]) => `
        <div class="group"><h3>${esc(name)}</h3><b>${rows.length}</b></div>
        <div class="panel ws-panel">${rows.map(it => `
          <div class="row ws-row">
            <button type="button" class="body" data-task="${esc(it.task_uuid)}">
              <strong>${esc(it.title)}</strong>
              <div class="meta">
                <span>${esc(it.materialized ? "目录：" + it.rel_path : "未落盘（轻任务，按需建夹）")}</span>
                ${it.attachment_count ? `<span>附件 ${it.attachment_count}</span>` : ""}
                ${it.artifact_count ? `<span>成果 ${it.artifact_count}</span>` : ""}
                ${it.handoff_count ? `<span>交接 ${it.handoff_count} 次</span>` : ""}
                ${it.can_organize ? `<span class="limit">可整理至 ${esc(it.suggested_rel_path)}</span>` : ""}
              </div>
            </button>
            <div class="ws-row-acts">
              <select class="ws-assign" data-ws-assign="${esc(it.task_uuid)}" data-rev="${it.revision}" aria-label="指定项目空间">
                ${spaceOpts(it.space_id)}
              </select>
              ${it.can_organize ? `<button type="button" data-ws-act="organize" data-tid="${esc(it.task_uuid)}" data-rev="${it.revision}">按规则整理</button>` : ""}
              <button type="button" data-ws-act="open-dir" data-tid="${esc(it.task_uuid)}" data-rev="${it.revision}">${it.materialized ? "打开目录" : "创建目录"}</button>
            </div>
          </div>`).join("")}</div>
      `).join("") : '<div class="panel blank"><h2>当前视角暂无工作区</h2><p>轻任务不会自动建空目录；有材料或点“创建目录”后即可在此集中管理。</p></div>'}`;
  }

  function openSpaceEditor(sp) {
    const isEdit = Boolean(sp && sp.space_id);
    panel(isEdit ? "编辑项目空间" : "新建项目空间", `
      <p class="muted">把来自不同群聊或联系人的相关任务归到同一个项目空间，方便集中存放附件与成果。</p>
      <label>空间名称<input id="sp-name" value="${esc(sp?.name || "")}" placeholder="如：毕业论文 / 大创项目" /></label>
      <label>目录名（默认同空间名）<input id="sp-folder" value="${esc(sp?.folder || "")}" placeholder="如：科研_大创项目" /></label>
      <div class="flex"><button type="button" class="primary" id="sp-save">${isEdit ? "保存空间" : "创建空间"}</button></div>`);
    $("sp-save").onclick = (e) => safely(async () => {
      const name = $("sp-name").value.trim();
      const folder = $("sp-folder").value.trim() || name;
      await api(isEdit ? "workspaces/spaces/" + sp.space_id : "workspaces/spaces", isEdit ? "PATCH" : "POST", {
        expected_revision: 0,
        name,
        folder,
      });
      $("drawer").close();
      toast(isEdit ? "项目空间已更新" : "项目空间已创建");
      await load();
    }, e.currentTarget);
  }

  function bind(el) {
    if (!el || el.dataset.wsBound) return;
    el.dataset.wsBound = "1";
    el.addEventListener("change", (e) => {
      if (e.target.id === "wsMode") {
        const mode = e.target.value;
        safely(async () => {
          await api("workspaces/prefs", "PATCH", { expected_revision: 0, grouping_mode: mode });
          toast("默认工作区归类策略已更新");
          await load();
        }, e.target);
        return;
      }
      const assign = e.target.closest("[data-ws-assign]");
      if (assign) {
        safely(async () => {
          await api("tasks/" + assign.dataset.wsAssign + "/workspace/organize", "POST", {
            expected_revision: Number(assign.dataset.rev),
            space_id: assign.value,
            move: false,
          });
          toast(assign.value ? "已归入所选项目空间（如需移动已有文件夹，请点“按规则整理”）" : "已清除项目空间归属");
          await load();
        }, assign);
      }
    });
    el.addEventListener("click", (e) => {
      const dimBtn = e.target.closest("[data-ws-dim]");
      if (dimBtn) {
        dimension = dimBtn.dataset.wsDim;
        renderView();
        return;
      }
      const btn = e.target.closest("[data-ws-act]");
      if (!btn) return;
      const act = btn.dataset.wsAct;
      if (act === "new-space") return openSpaceEditor(null);
      if (act === "edit-space") {
        const sp = (overview?.spaces || []).find(s => s.space_id === btn.dataset.sid);
        if (sp) openSpaceEditor(sp);
        return;
      }
      safely(async () => {
        if (act === "del-space") {
          await api("workspaces/spaces/" + btn.dataset.sid + "/delete", "POST", { expected_revision: 0 });
          toast("已删除空间标签（磁盘文件已原样保留）");
        } else if (act === "organize") {
          await api("tasks/" + btn.dataset.tid + "/workspace/organize", "POST", {
            expected_revision: Number(btn.dataset.rev),
            move: true,
          });
          toast("工作区已安全归整到新路径");
        } else if (act === "open-dir") {
          await api("tasks/" + btn.dataset.tid + "/workspace", "POST", {
            expected_revision: Number(btn.dataset.rev),
            open: true,
          });
          toast("已打开任务目录");
        }
        await load();
      }, btn);
    });
  }

  async function render(data) {
    overview = data;
    renderView();
  }

  return { render };
})();
