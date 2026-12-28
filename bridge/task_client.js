// Both pages keep the same idempotency key until the server confirms a write.
"use strict";
const taskClient = (() => {
  const keys = new Map();
  const inFlight = new Map();
  // A refresh following a write must not reuse a GET started before that write.
  let readGeneration = 0;
  const status = {
    todo: "待办",
    doing: "进行中",
    done: "已完成",
    review: "待验收",
    cancelled: "已取消",
    desktop: "桌面交接", waiting:"等待成果", missing:"文件已移除",
    queued: "排队中",
    running: "执行中",
    failed: "失败",
    success: "进程成功",
    unknown: "未知",
    submitted: "已提交",
    not_submitted: "未提交",
    graded: "已批改",
    returned: "已退回",
    withdrawn: "已撤回",
    pending: "待验收",
    verified: "已校验",
    accepted: "已验收",
    rejected: "已退回",
    stale: "输入已过期",
    invalid: "无效",
    draft: "生成初稿",
    check: "检查成果",
    organize: "整理材料",
    explain: "解释任务",
    on: "已启用",
    paused: "已暂停",
    excluded: "已排除",
  };
  function api(path, method = "GET", payload, operationKey = null) {
    const body = JSON.stringify(payload);
    const id = JSON.stringify([method, path, body, method === "GET" ? readGeneration : operationKey]);
    if (inFlight.has(id)) return inFlight.get(id);
    const headers = {};
    if (body) {
      if (!operationKey && !keys.has(id)) keys.set(id, Array.from(crypto.getRandomValues(new Uint32Array(4))).join("-"));
      headers["Content-Type"] = "application/json";
      headers["Idempotency-Key"] = operationKey || keys.get(id);
    }
    const signal = path === "version" && AbortSignal.timeout ? AbortSignal.timeout(8000) : undefined;
    const request = fetch("/api/v1/" + path, { method, headers, body, signal, credentials: "same-origin" })
      .then(async (response) => {
        const data = await response.json().catch(() => null);
        if (method !== "GET" && (response.ok || response.status === 409)) readGeneration++;
        if (!response.ok || !data?.ok) {
          const message = response.status === 401 ? "请重新登录" : data?.error || "连接失败，请重试";
          throw Object.assign(new Error(message), { status: response.status, current: data?.current, code: data?.code, diagnosis: data?.diagnosis });
        }
        keys.delete(id);
        return data;
      })
      .finally(() => {
        inFlight.delete(id);
        // Never keep a failed credential test or chat preview in the retry map.
        if (path.startsWith("setup/") || path==="imports/paste/preview" || payload?.mode==="extract_preview") keys.delete(id);
      });
    inFlight.set(id, request);
    return request;
  }
  function dates(task) {
    return [
      task.scheduled_date && "计划 " + task.scheduled_date,
      task.starts_at && "开始 " + task.starts_at,
      task.deadline && (task.due_precision === "review" ? "时间待核对 " : "截止 ") + task.deadline,
    ].filter(Boolean);
  }
  const attention = t => t.decision === "candidate" ? "待确认" :
    t.status === "done" && t.delivery_status === "confirmed" &&
    ["not_submitted", "returned", "withdrawn"].includes(t.submission_status) ? "交付冲突" : "";
  return { api, status, dates, attention };
})();
