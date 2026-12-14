"use strict";

function setupQuickBar() {
  const form = $("quickBar"), input = $("quickText"), preview = $("quickPreview");
  function parse() {
    // Match the server's separators: only split on leading or whitespace-preceded `/`, preserving C/C++, 12/18 and URLs.
    const parts = [];
    let offset = 0;
    for (const m of input.value.matchAll(/https?:\/\/\S+|(?:^|\s)\/(?!\/)/gi)) {
      if (m[0].endsWith("/")) {
        const slash = m.index + m[0].length - 1;
        parts.push(input.value.slice(offset, slash));
        offset = m.index + m[0].length;
      }
    }
    parts.push(input.value.slice(offset));
    const head = parts.shift();
    const day = head.match(/今天|今日|当天|今早|今晚|明日|明天|明晚|明早|大?后天|[本这下]?(?:周|星期)[一二三四五六日天]|\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}月\d{1,2}[日号]?/)?.[0];
    const time = head.match(/(?:上午|早上|中午|下午|晚上|晚间)?\s*(?:\d{1,2}[:：]\d{2}|[一二三四五六七八九十两\d]{1,3}点(?:半|\d{1,2}分?)?)/)?.[0].trim();
    const labels = [];
    if (day || time) {
      const kind = /截止|交作业|提交|上交/.test(head) ? "截止" :
        /开会|会议|见面|讲座|上课|面试|赴约|活动|考试|预约|开始|分享会|答辩|讨论会/.test(head) ? "开始" : time ? "截止" : "计划";
      labels.push([kind, day || "今天", time].filter(Boolean).join(" "));
    }
    parts.forEach((part, i) => {
      const [, amount, unit, title] = part.trim().match(/^(?:(\d+)\s*(分钟|小时|[m分h时s秒])\s*)?(.*)$/i);
      const budget = amount ? amount + (/小时|时|h/i.test(unit) ? "h" : /秒|s/i.test(unit) ? "s" : "m") : "25m";
      labels.push("子任务 " + (i + 1) + ": " + (title || "待填写") + " " + budget);
    });
    preview.replaceChildren(...labels.map(label => {
      const chip = document.createElement("span");
      chip.textContent = label;
      return chip;
    }));
  }
  input.oninput = parse;
  input.onkeydown = e => {
    if (!e.isComposing && e.key === "Escape") input.blur();
  };
  form.onsubmit = e => {
    e.preventDefault();
    if (input.readOnly || !input.value.trim()) return;
    safely(async () => {
      input.readOnly = true;
      try {
        const {task} = await api("tasks/quick", "POST", {
          text: input.value, source_title: "工作台快录", expected_revision: 0,
        });
        input.value = "";
        parse();
        focusUI.prefer(task.task_uuid);
        await load();
        toast("已创建 · " + task.title);
      } finally {
        input.readOnly = false;
        input.focus();
      }
    }, form.querySelector("button"));
  };
  document.addEventListener("keydown", e => {
    if (e.isComposing || e.altKey || document.querySelector("dialog[open]")) return;
    const slash = e.key === "/" && !e.ctrlKey && !e.metaKey &&
      !e.target.closest("input,textarea,select,[contenteditable]");
    if (!slash && !((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k")) return;
    e.preventDefault();
    safely(async () => {
      if (form.hidden) await go("today");
      input.focus();
      form.scrollIntoView({block: "center"});
    });
  });
}
