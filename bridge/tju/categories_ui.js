/* Local workbench: two-level categories, AI review and human adjustment. */
/* Runs as a classic script; global workbench helpers are resolved at call time. */
"use strict";
const categoryUI = (() => {
  let categories = [];

  const byId = (id) => categories.find((cat) => cat.category_id === id);
  const roots = () => categories.filter((cat) => !cat.parent_id);
  const childrenOf = (id) => categories.filter((cat) => cat.parent_id === id);
  function pathOf(id) {
    const cat = byId(id);
    if (!cat) return [];
    const parent = cat.parent_id ? byId(cat.parent_id) : null;
    return parent ? [parent, cat] : [cat];
  }
  function labelOf(id) { return pathOf(id).map((cat) => cat.name).join(" / "); }
  function subtreeIds(id) {
    const ids = new Set([id]);
    for (const cat of categories) if (cat.parent_id === id) ids.add(cat.category_id);
    return ids;
  }
  function colorStyle(color) {
    const value = /^#[0-9a-fA-F]{6}$/.test(String(color || "")) ? color : "#165794";
    return `--cat:${value};--cat-bg:${value}18;--cat-bd:${value}44;`;
  }
  function badge(t) {
    const label = labelOf(t.category_id);
    if (!label) {
      const suggestion = suggestedPath(t);
      if (suggestion) {
        return '<span class="by-cat by-cat-none">AI 建议 · ' + esc(suggestion) + '</span>' +
          (t.category_needs_review ? '<span class="by-review">AI 待确认</span>' : "");
      }
      if (!categories.length) return "";
      const pending = t.category_needs_review ? '<span class="by-review">AI 待确认</span>' : "";
      return '<span class="by-cat by-cat-none">未分类</span>' + pending + (t.category_id ? "" : "");
    }
    const source = t.category_source === "ai" ? '<span class="by-cat-origin">AI</span>' : t.category_source === "human" ? '<span class="by-cat-origin">人工</span>' : "";
    const pending = t.category_needs_review ? '<span class="by-review">AI 待确认</span>' : "";
    return '<span class="by-cat" style="' + colorStyle(t.category_color) + '">' + esc(label) + source + "</span>" + pending;
  }
  function suggestedPath(t) {
    if (t.category_id) return "";
    const existing = labelOf(t.category_suggestion_id);
    if (existing) return existing;
    if (t.category_suggestion_parent) {
      return [t.category_suggestion_parent, t.category_suggestion_child].filter(Boolean).join(" / ");
    }
    return "";
  }
  function aiNote(t) {
    if (!t.task_uuid) return "";
    const confidence = Math.round((Number(t.category_confidence) || 0) * 100);
    if (t.category_id && t.category_source === "ai") {
      const review = t.category_needs_review;
      return '<div class="by-ai-note ' + (review ? "review" : "") + '"><strong>AI 自动分类' + (review ? " · 待确认" : "") + "</strong><span>置信度 " + confidence + "% · 匹配现有分类树完成二级归类，一级随之确定。改选并保存后转为人工分类，AI 不会覆盖。" + (review ? ' <button type="button" id="confirmAiCategory">确认当前分类</button>' : "") + "</span></div>";
    }
    if (t.category_id && t.category_source === "human") {
      return '<div class="by-ai-note human"><strong>人工分类 · 已锁定</strong><span>你已手动确认过这个分类，内置 AI 不会覆盖；随时可以再次调整。</span></div>';
    }
    if (!t.category_id && t.category_suggestion_id) {
      const name = labelOf(t.category_suggestion_id) || "未知分类";
      return '<div class="by-ai-note review"><strong>AI 建议 · 待确认</strong><span>AI 拿不准，暂未自动写入。建议：' + esc(name) + (confidence ? "（" + confidence + "%）" : "") + '。你可以采用建议，或从下方选择。<button type="button" id="useCategorySuggestion">采用建议</button></span></div>';
    }
    if (!t.category_id && t.category_suggestion_parent) {
      const name = [t.category_suggestion_parent, t.category_suggestion_child].filter(Boolean).join(" / ");
      return '<div class="by-ai-note review"><strong>AI 建议新建分类 · 待确认</strong><span>AI 根据消息建议新建分类：' + esc(name) + (confidence ? "（" + confidence + "%）" : "") + '。分类尚未创建；采用后会创建并归入该分类。<button type="button" id="useNewCategorySuggestion">采用建议并创建分类</button></span></div>';
    }
    return '<div class="by-ai-note"><strong>未分类</strong><span>内置 AI 暂时没有把握或尚未处理，可以直接手动选择分类。</span></div>';
  }
  function rootSelectValue(id) {
    const cat = byId(id);
    return cat ? (cat.parent_id || cat.category_id) : "";
  }
  function childSelectValue(id) {
    const cat = byId(id);
    return cat && cat.parent_id ? cat.category_id : "";
  }
  function rootOptions(selected) {
    return '<option value="">未分类</option>' + roots().map((cat) =>
      '<option value="' + esc(cat.category_id) + '" ' + (cat.category_id === selected ? "selected" : "") + '>' + esc(cat.name) + "</option>",
    ).join("");
  }
  function childOptions(rootId, selected) {
    const children = childrenOf(rootId);
    if (!rootId) return '<option value="">请先选择一级分类</option>';
    if (!children.length) return '<option value="">该一级分类下暂无二级分类</option>';
    return '<option value="">只归到一级分类</option>' + children.map((cat) =>
      '<option value="' + esc(cat.category_id) + '" ' + (cat.category_id === selected ? "selected" : "") + '>' + esc(cat.name) + "</option>",
    ).join("");
  }
  function drawerFields(t) {
    const rootId = rootSelectValue(t.category_id);
    const childId = childSelectValue(t.category_id);
    const children = childrenOf(rootId);
    return aiNote(t) +
      '<label class="by-field"><span>一级分类</span><select id="f-category-parent">' + rootOptions(rootId) + "</select></label>" +
      '<label class="by-field"><span>二级分类（可选）</span><select id="f-category-child" ' + (children.length ? "" : "disabled") + '>' + childOptions(rootId, childId) + "</select></label>";
  }
  function bindEditor(t) {
    const parent = document.getElementById("f-category-parent");
    const child = document.getElementById("f-category-child");
    if (!parent || !child) return;
    function syncChild(selected) {
      const items = childrenOf(parent.value);
      child.disabled = !items.length;
      child.innerHTML = childOptions(parent.value, selected || "");
    }
    parent.onchange = () => syncChild("");
    const use = document.getElementById("useCategorySuggestion");
    if (use) use.onclick = () => {
      const cat = byId(t.category_suggestion_id);
      if (!cat) return;
      parent.value = cat.parent_id || cat.category_id;
      syncChild(cat.parent_id ? cat.category_id : "");
      use.hidden = true;
    };
    const confirm = document.getElementById("confirmAiCategory");
    if (confirm) confirm.onclick = async () => {
      if (!t.category_id) return;
      confirm.disabled = true;
      try {
        await api("tasks/" + t.task_uuid, "PATCH", { expected_revision: t.revision, category_id: t.category_id });
        await load();
        toast("已确认分类并转为人工锁定");
      } catch (err) {
        toast(err.message || "确认分类失败");
      } finally {
        confirm.disabled = false;
      }
    };
    const useNew = document.getElementById("useNewCategorySuggestion");
    if (useNew) useNew.onclick = async () => {
      if (!t.task_uuid || !t.category_suggestion_parent) return;
      useNew.disabled = true;
      try {
        await api("tasks/" + t.task_uuid + "/category-suggestion", "POST", { expected_revision: t.revision });
        await load();
        document.getElementById("drawer").close();
        toast("已采用建议并创建分类");
      } catch (err) {
        toast(err.message || "采用分类建议失败");
        useNew.disabled = false;
      }
    };
  }
  function readSelection() {
    const parent = document.getElementById("f-category-parent");
    const child = document.getElementById("f-category-child");
    if (!parent) return "";
    if (!parent.value) return "";
    if (child && !child.disabled && child.value) return child.value;
    return parent.value;
  }
  function matches(t) {
    const select = document.getElementById("categoryFilter");
    const key = select ? select.value : "";
    if (!key) return true;
    if (key === "__none__") return !t.category_id;
    return subtreeIds(key).has(t.category_id);
  }
  function buildFilter() {
    const select = document.getElementById("categoryFilter");
    if (!select) return;
    const current = select.value;
    let html = '<option value="">全部分类</option><option value="__none__">未分类</option>';
    for (const root of roots()) {
      html += '<option value="' + esc(root.category_id) + '">' + esc(root.name) + "</option>";
      for (const child of childrenOf(root.category_id)) {
        html += '<option value="' + esc(child.category_id) + '">　└ ' + esc(child.name) + "</option>";
      }
    }
    select.innerHTML = html;
    if ([...select.options].some((option) => option.value === current)) select.value = current;
  }
  function pendingTasks() {
    return (typeof tasks !== "undefined" ? tasks : []).filter((t) => t.category_needs_review && typeof archive === "function" && !archive(t));
  }
  function sync(data) {
    categories = Array.isArray(data) ? data : [];
    buildFilter();
    const review = pendingTasks();
    const button = document.getElementById("aiReviewButton");
    if (button) {
      button.hidden = !review.length;
      button.innerHTML = "AI 待确认 <span>" + review.length + "</span>";
    }
  }
  async function run(button, action) {
    if (button) button.disabled = true;
    try {
      await action();
    } catch (err) {
      toast(err && err.message ? err.message : "操作失败，请重试");
    } finally {
      if (button) button.disabled = false;
    }
  }
  async function classify(button) {
    await run(button, async () => {
      const result = await api("categories/classify", "POST", { retry: true });
      await load();
      toast(result.message || "AI 分类完成");
    });
  }
  function openForm(cat, prefillParent) {
    const parentId = cat ? (cat.parent_id || "") : (prefillParent || "");
    const hasChildren = !!cat && childrenOf(cat.category_id).length > 0;
    const options = '<option value="">作为一级分类</option>' + roots().map((root) =>
      '<option value="' + esc(root.category_id) + '" ' + (root.category_id === parentId ? "selected" : "") + '>' + esc(root.name) + "</option>",
    ).join("");
    panel(cat ? "编辑分类" : (parentId ? "新增二级分类" : "新增一级分类"),
      input("name", "分类名称", cat ? cat.name : "") +
      '<label class="by-field"><span>所属一级分类</span><select id="f-parent" ' + (hasChildren ? "disabled" : "") + ">" + options + "</select></label>" +
      input("color", "标识颜色", cat ? cat.color : "#4a82bd") +
      (hasChildren ? '<p class="muted">这个一级分类下已有二级分类，不能改成二级分类。</p>' : "") +
      (cat ? '<p class="muted">已有任务引用时不能删除分类。</p>' : "") +
      '<div class="flex"><button id="saveCategory" class="primary">保存分类</button></div>');
    const color = document.getElementById("f-color");
    if (color) color.type = "color";
    const save = document.getElementById("saveCategory");
    save.onclick = () => run(save, async () => {
      const body = {
        name: document.getElementById("f-name").value.trim(),
        color: document.getElementById("f-color").value,
      };
      const parentSelect = document.getElementById("f-parent");
      if (parentSelect && !parentSelect.disabled) body.parent_id = parentSelect.value;
      await api(cat ? "categories/" + cat.category_id : "categories", cat ? "PATCH" : "POST", {
        expected_revision: cat ? cat.revision : 0,
        ...body,
      });
      document.getElementById("drawer").close();
      await load();
      toast(cat ? "分类已更新" : "分类已创建");
    });
  }
  function remove(cat, button) {
    if (!confirm("删除分类「" + cat.name + "」？已有任务或子分类引用时会被拒绝。")) return;
    run(button, async () => {
      await api("categories/" + cat.category_id + "/delete", "POST", { expected_revision: cat.revision });
      await load();
      toast("分类已删除");
    });
  }
  function openTask(t) {
    if (typeof detail === "function") return detail(t.task_uuid);
    if (typeof window.detail === "function") return window.detail(t.task_uuid);
    return Promise.resolve();
  }
  async function confirmSuggestion(t, button) {
    const category = t.category_id;
    if (!category && !t.category_suggestion_id && !t.category_suggestion_parent) {
      toast("这条任务没有可采用的 AI 分类建议");
      return;
    }
    await run(button, async () => {
      if (category) {
        await api("tasks/" + t.task_uuid, "PATCH", { expected_revision: t.revision, category_id: category });
      } else {
        await api("tasks/" + t.task_uuid + "/category-suggestion", "POST", { expected_revision: t.revision });
      }
      await load();
      toast("已采用分类，之后 AI 不会覆盖这条人工分类");
    });
  }
  function taskReviewHtml(t) {
    const path = labelOf(t.category_id || t.category_suggestion_id) || suggestedPath(t) || "未分类";
    const confidence = Math.round((Number(t.category_confidence) || 0) * 100);
    const label = t.category_id ? "AI 归类 · 待确认" : (t.category_suggestion_parent ? "AI 建议新分类 · 待确认" : "AI 建议 · 待确认");
    return '<div class="row by-review-row"><div class="body"><strong>' + esc(t.title) + "</strong><div class=\"meta\"><span class=\"by-cat by-cat-none\">" + label + "</span><span>" + esc(path) + (confidence ? " · " + confidence + "%" : "") + "</span></div></div>" +
      '<button type="button" data-confirm-task="' + esc(t.task_uuid) + '">' + (t.category_id ? "确认" : "采用建议") + '</button><button type="button" data-adjust-task="' + esc(t.task_uuid) + '">调整分类</button></div>';
  }
  function manage() {
    const review = pendingTasks();
    const cards = roots().map((root) => {
      const children = childrenOf(root.category_id);
      const childHtml = children.map((child) => '<div class="by-cat-child"><span class="by-cat-dot" style="' + colorStyle(child.color) + '"></span><b>' + esc(child.name) + '</b><span class="muted">' + (child.open_count || 0) + ' 项待办</span><button type="button" data-cat-edit="' + esc(child.category_id) + '">编辑</button><button type="button" data-cat-delete="' + esc(child.category_id) + '">删除</button></div>').join("");
      return '<div class="panel by-cat-card"><div class="by-cat-head"><span class="by-cat-dot" style="' + colorStyle(root.color) + '"></span><h3>' + esc(root.name) + '</h3><span class="muted">' + (root.subtree_open_count || root.open_count || 0) + ' 项待办</span></div><div class="by-cat-actions"><button type="button" data-cat-child="' + esc(root.category_id) + '">＋ 二级分类</button><button type="button" data-cat-edit="' + esc(root.category_id) + '">编辑</button><button type="button" data-cat-delete="' + esc(root.category_id) + '">删除</button></div>' + (childHtml || '<p class="muted">暂无二级分类</p>') + "</div>";
    }).join("");
    $("list").innerHTML =
      '<div class="by-between"><div><h2>任务分类</h2><p class="muted">最多两级；内置 AI 优先归入已有分类，也会根据消息内容提出新分类建议；采用建议时会自动创建分类。人工确认过的分类不会被覆盖。</p></div><div class="by-chips"><button id="addRootCategory" class="primary">新增一级分类</button><button id="runAiCategories">AI 生成分类建议</button></div></div>' +
      '<section class="panel by-ai-panel"><div class="by-between"><div><h3>内置 AI 分类</h3><p class="muted">自动处理新任务；分类树为空或没有合适分类时，根据消息生成一级/二级分类建议。人工确认过的分类不会被覆盖。</p></div><span class="muted">待确认 ' + review.length + ' 项</span></div>' +
      (review.length ? '<div class="by-review-list">' + review.map(taskReviewHtml).join("") + "</div>" : '<p class="muted">目前没有待确认的 AI 分类。</p>') + "</section>" +
      (cards ? '<div class="by-grid">' + cards + "</div>" : '<div class="panel blank"><h2>还没有分类</h2><p>可以让 AI 根据未分类任务生成分类建议，也可以直接新增一级分类。</p></div>');
    $("addRootCategory").onclick = () => openForm(null, "");
    $("runAiCategories").onclick = () => classify($("runAiCategories"));
    $("list").querySelectorAll("[data-cat-edit]").forEach((button) => {
      button.onclick = () => openForm(byId(button.dataset.catEdit));
    });
    $("list").querySelectorAll("[data-cat-child]").forEach((button) => {
      button.onclick = () => openForm(null, button.dataset.catChild);
    });
    $("list").querySelectorAll("[data-cat-delete]").forEach((button) => {
      button.onclick = () => remove(byId(button.dataset.catDelete), button);
    });
    $("list").querySelectorAll("[data-confirm-task]").forEach((button) => {
      button.onclick = () => { const task = tasks.find((item) => item.task_uuid === button.dataset.confirmTask); if (task) confirmSuggestion(task, button); };
    });
    $("list").querySelectorAll("[data-adjust-task]").forEach((button) => {
      button.onclick = () => { const task = tasks.find((item) => item.task_uuid === button.dataset.adjustTask); if (task) openTask(task); };
    });
  }

  return { sync, badges: badge, drawerFields, bindEditor, readSelection, matches, manage, classify, pending: pendingTasks };
})();
