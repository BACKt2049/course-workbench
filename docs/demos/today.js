'use strict';

// A direct visit starts with a lab task. A prior decision in the inbox takes precedence.
const linked = messages.find(m => m.title && m.id === location.hash.slice(1));
if (!sample.openedInbox && sample.lab === undefined) {
  sample[linked?.id || 'lab'] = 'yes';
  saveExample();
}
const tasks = [
  ...messages.filter(m => decision(m) === 'yes'),
  {id:'review', title:'复习概率论第三章', category:'学习 · 期末复习', due:'今天 18:00'},
  {id:'notes', title:'整理本周文献笔记', category:'科研 · 文献阅读', due:'今天 21:00'}
];
const agenda = [
  ['08:30','高等数学 · 课程'],
  ['10:30',''],
  ['12:00','午间进度回顾'],
  ['13:30',''],
  ['15:30',''],
  ['18:30','']
];
const slots = agenda.filter(([,event]) => !event).map(([time]) => time);
let active = tasks.find(t => t.id === location.hash.substring(1)) || tasks[0];
const done = t => sample['done-' + t.id] === true;
const slot = t => slots.find(s => s === sample['slot-' + t.id]);
const busy = time => tasks.find(t => !done(t) && slot(t) === time);
const tooLate = time => active.due.startsWith('今天') && time >= active.due.slice(-5);

function render() {
  const count = tasks.filter(done).length;
  list.innerHTML = `<div class="row"><h2>待办清单</h2><span class="meta">已完成 ${count} / ${tasks.length}</span></div>
    <progress value="${count}" max="${tasks.length}" aria-label="已完成待办"></progress>
    <div class="tasks">${tasks.map(t => `<button class="task ${done(t)?'done':''}" data-id="${t.id}" aria-pressed="${t===active}">
      <span class="dot" aria-hidden="true">${done(t)?'✓':''}</span>
      <span><b>${t.title}</b><span class="meta">${t.due} · ${done(t)?'已完成':slot(t)?slot(t)+' 开始':'未排期'}</span></span>
    </button>`).join('')}</div>
    <a class="quiet-link" href="index.html">← 从消息中添加待办</a>`;
  detail.innerHTML = `<div class="row"><h2>今日日程</h2><span class="meta">每段专注 30 分钟</span></div>
    <h3>${active.title}</h3><p class="hint">${done(active)?'已完成，专注时间已释放。':
      slot(active)?'已安排在 ' + slot(active) + '。选择其他空档可改期。':
      '选择一个空档安排这项任务，原截止时间保留。'}</p>
    <div class="agenda">${agenda.map(([time,event]) => {
      const occupant = busy(time);
      const selected = occupant === active;
      const available = !event && !occupant && !done(active) && !tooLate(time);
      const label = event || occupant?.title || (done(active)?'可用时段':tooLate(time)?'已超过截止时间':'安排在这里');
      return `<div><time>${time}</time>${available || selected
        ? `<button data-slot="${time}" class="${selected?'booked':''}" aria-label="${time} ${selected?'取消安排':label}">${label}<span>${selected?'移除':'＋'}</span></button>`
        : `<span class="fixed">${label}</span>`}</div>`;
    }).join('')}</div>
    <div class="actions">
      ${active.id==='lab' && !done(active)?'<a href="handoff.html" class="secondary">体验 AI 交接 →</a>':''}
      <button id="complete" class="primary">${done(active)?'撤销完成':'标记完成 ✓'}</button>
    </div>`;
}

list.onclick = event => {
  const task = tasks.find(t => t.id === event.target.closest('[data-id]')?.dataset.id);
  if (!task) return;
  active = task;
  render();
  restoreFocus('[data-id="' + active.id + '"]');
  announce('正在安排' + active.title);
};

detail.onclick = event => {
  const time = event.target.closest('[data-slot]')?.dataset.slot;
  const key = 'slot-' + active.id;
  if (time && slots.includes(time)) {
    if (slot(active) === time) delete sample[key];
    else if (!busy(time) && !tooLate(time) && !done(active)) sample[key] = time;
    announce(slot(active) ? '已安排在 ' + time : '已取消安排。');
  } else if (event.target.closest('#complete')) {
    sample['done-' + active.id] = !done(active);
    const previous = sample['previous-' + active.id];
    if (done(active)) {
      sample['previous-' + active.id] = slot(active);
      delete sample[key];
    } else if (slots.includes(previous) && !busy(previous) && !tooLate(previous)) {
      sample[key] = previous;
    }
    announce(done(active) ? '已标记完成。' : '已恢复为待办。');
  } else return;
  saveExample();
  render();
  restoreFocus(time ? '[data-slot="' + time + '"]' : '#complete');
};
render();
