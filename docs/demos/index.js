'use strict';

let selected = 0;
sample.openedInbox = true;
saveExample();

function render() {
  const pending = messages.filter(m => decision(m) === 'pending').length;
  const status = {yes:'已加入', no:'已忽略', filtered:'已过滤', pending:'待确认'};
  list.innerHTML = '<div class="row"><h2>最近 3 小时</h2><span class="meta">' + pending +
    ' 条待确认</span></div><div class="threads">' + messages.map((m, i) => {
      const state = decision(m);
      return `<button class="thread" data-thread="${i}" aria-pressed="${selected === i}">
        <span class="avatar color${i}">${m.avatar}</span>
        <span class="summary">
          <span class="row"><b>${m.sender}</b><time>${m.time}</time></span>
          <span class="ellipsis">${m.snippet}</span>
          <span class="row"><span class="meta">${m.tag}</span><span class="flag ${state}">${status[state]}</span></span>
        </span></button>`;
    }).join('') + '</div>';

  const m = messages[selected];
  const state = decision(m);
  const text = m.key ? m.snippet.replace(m.key, '<mark>' + m.key + '</mark>') : m.snippet;
  const added = state === 'yes';
  detail.innerHTML = `<div class="row"><h2>消息原文</h2><span class="meta">${m.channel} · ${m.time}</span></div>
    <blockquote><span class="meta">${m.id === 'lab' ? '我 → 林老师' : m.sender}</span>${text}</blockquote>
    <div class="row"><div class="eyebrow">${m.title ? '识别出的待办' : '处理结果'}</div>
      <span class="flag ${state}">${status[state]}</span></div>
    <h3>${m.title || '无需新建待办'}</h3>
    ${m.title ? `<dl><dt>时间</dt><dd>${m.due}</dd><dt>分类</dt><dd>${m.category}</dd></dl>` : ''}
    <p class="hint">${m.reason}</p>
    <div class="actions">${state === 'pending'
      ? '<button class="secondary" data-choice="no">忽略</button><button class="primary" data-choice="yes">加入待办 <span>＋</span></button>'
      : state === 'filtered'
        ? '<button class="secondary" data-choice="next">返回第一条</button>'
        : '<button class="secondary" data-choice="undo">撤销' + (added?'加入':'忽略') + '</button>' +
          (added ? '<a class="primary" href="today.html#' + m.id + '">查看日程 →</a>'
                 : '<button class="primary" data-choice="next">下一条 →</button>')}</div>`;
}

list.onclick = event => {
  const button = event.target.closest('[data-thread]');
  if (!button) return;
  selected = Number(button.dataset.thread);
  render();
  restoreFocus('[data-thread="' + selected + '"]');
  announce('正在查看' + messages[selected].sender + '的消息。');
};

detail.onclick = event => {
  const choice = event.target.closest('[data-choice]')?.dataset.choice;
  if (!choice) return;
  const m = messages[selected];
  if (choice === 'next') {
    selected = (selected + 1) % messages.length;
    announce('正在查看' + messages[selected].sender + '的消息。');
  } else {
    if (choice === 'undo') {
      delete sample[m.id];
      delete sample['slot-' + m.id];
      delete sample['done-' + m.id];
    } else sample[m.id] = choice;
    saveExample();
    announce(({yes:'已加入待办。', no:'已忽略这条消息。', undo:'已恢复为待确认。'})[choice]);
  }
  render();
  restoreFocus('.actions .primary, .actions [data-choice="next"]');
};
render();
