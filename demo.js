'use strict';

// Only predefined example IDs, decisions and time slots are kept in this tab.
const sampleKey = 'beiyang-demo-v1';
const list = document.querySelector('#list');
const detail = document.querySelector('#detail');
const notice = document.querySelector('#notice');

function readExample() {
  try {
    const saved = JSON.parse(sessionStorage.getItem(sampleKey));
    if (saved && typeof saved === 'object' && !Array.isArray(saved)) return saved;
  } catch {
    // Some browsers block storage for offline files. Each scene also runs on its own.
  }
  return {};
}

const sample = readExample();
function saveExample() {
  try {
    sessionStorage.setItem(sampleKey, JSON.stringify(sample));
  } catch {
    // Keep this page interactive in memory.
  }
}

document.getElementById('reset').onclick = () => {
  try { sessionStorage.removeItem(sampleKey); } catch { /* memory only */ }
  if (location.hash) history.replaceState(null, '', location.href.split('#')[0]);
  location.reload();
};

// An older page restored by Back/Forward should reflect later decisions.
window.addEventListener('pageshow', event => {
  if (event.persisted) location.reload();
});

const messages = [
  {
    id: 'lab', sender: '林老师', avatar: '林', channel: '微信私聊', tag: '本人发言',
    time: '09:12', snippet: '老师，我今天 17:00 前把采样实验方案发给您。',
    title: '把采样实验方案发给林老师', due: '今天 17:00', category: '科研 · 采样实验',
    reason: '你主动承诺了交付物和时间。', key: '今天 17:00 前'
  },
  {
    id: 'course', sender: '机器学习课程群', avatar: '课', channel: '微信群聊', tag: '课程通知',
    time: '09:05', snippet: '请各组今天 20:00 前提交模型对比表，每组交一份。',
    title: '提交模型对比表', due: '今天 20:00', category: '课程 · 机器学习',
    reason: '每组只交一份，请确认是否由你负责。', key: '今天 20:00 前'
  },
  {
    id: 'meet', sender: '课题组周会', avatar: '研', channel: '微信群聊', tag: '会议通知',
    time: '08:48', snippet: '明天 10:00 在 B301 开组会，记得带实验记录。',
    title: '带实验记录到 B301 参加组会', due: '明天 10:00', category: '科研 · 组会',
    reason: '明天开会，可以提前安排时间准备实验记录。', key: '明天 10:00'
  },
  {
    id: 'reply', sender: '程同学', avatar: '程', channel: '微信私聊', tag: '普通回复',
    time: '08:21', snippet: '收到啦，辛苦！', reason: '这是一条回应，没有新的要求或承诺。'
  }
];

function decision(m) {
  if (!m.title) return 'filtered';
  const value = sample[m.id];
  return value === 'yes' || value === 'no' ? value : 'pending';
}

function announce(text) {
  notice.textContent = text;
}

function restoreFocus(selector) {
  document.querySelector(selector)?.focus({preventScroll:true});
}
