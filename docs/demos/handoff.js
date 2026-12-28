'use strict';

// Separate scenario. The simulated review never marks a real or example inbox item done.
let step = 0;
let starts = 0;
let revision = 1;
let withdrawn = false;
const steps = ['委托','起草','验收','交付'];
const labels = ['交给 AI →','查看模拟初稿 →','验收草稿 ✓','模拟已自行交付','重新体验 ↺'];
const titles = ['准备好委托了吗？','AI 已认领，正在起草','初稿已交回，请你验收','已验收，等待你交付','已记录模拟交付'];
const explanation = [
  '只有你明确委托的任务才会启动。你可以在起草期间撤回。',
  'Agent 正在整理对照方法与评估指标。撤回后本次成果不会写回，已启动次数仍会保留。',
  '检查对照条件和指标。你可以手动补充，也可以验收当前版本。',
  '草稿已通过验收。请在自己的聊天工具中发送，之后再记录交付。',
  '任务记录已更新。没有发送消息，也没有替你向外部平台提交。'
];

function render() {
  const limit = starts === 3;
  list.innerHTML = `<div class="row"><h2>独立示例</h2><span class="flag pending">开发预览</span></div>
    <h3>起草一份采样实验方案</h3>
    <dl><dt>截止</dt><dd>今天 17:00</dd><dt>接收人</dt><dd>林老师 · 由本人发送</dd></dl>
    <div class="brief"><b>本次可共享</b><p>任务标题、截止时间与以下要求</p>
      <blockquote>比较两种采样方法，写出对照条件与评估指标。</blockquote>
      <b>留在本机</b><p>原始会话、联系人信息和附件</p>
    </div>
    <div class="row quota"><span>模拟后台启动次数</span><b>${starts} / 3</b></div>`;
  const preview = step === 2 || step === 3;
  const exhausted = step === 0 && limit;
  const description = exhausted ? '真实后台每天最多启动 3 次。可以重新体验本演示。'
    : step === 0 && withdrawn ? '旧委托已撤回。再次点击「交给 AI」会启动一次新委托。'
    : explanation[step];
  detail.innerHTML = `<ol class="steps">${steps.map((name,i) => `<li class="${i < step?'passed':''}" ${i===step?'aria-current="step"':''}>
    <span>${i<step?'✓':i+1}</span>${name}</li>`).join('')}</ol>
    <h3>${exhausted?'当天模拟次数已用完':withdrawn && step===0?'已撤回委托':titles[step]}</h3>
    <p class="hint">${description}</p>
    <div class="paper">
      ${preview ? `<b>AI 初稿.md · 第 ${revision} 版</b>
        <p>固定样本量、数据集和训练参数，分别使用随机采样和分层采样。</p>
        <p>记录验证集准确率和训练耗时，对比两组差异。</p>
        ${revision === 2?'<p class="addition">补充 · 每组重复 5 次，报告均值与标准差。</p>':''}`
      : step===1 ? '<b>工作进度</b><p>✓ 已核对要求与交付格式</p><p>正在组织实验步骤…</p>'
      : step===4 ? '<b>交付记录</b><p>本人确认已向林老师交付实验方案。</p><p>外部平台提交状态保持不变。</p>'
      : '<b>预期成果</b><p>一份可继续编辑的 Markdown 文字初稿。</p><p>工作区 / AI 初稿.md</p>'}
    </div>
    <div class="actions">
      ${step===1 ? '<button class="secondary" id="withdraw">撤回委托</button>':''}
      ${step===2 && revision===1 ? '<button class="secondary" id="revise">我来补充重复次数</button>':''}
      <button id="advance" class="primary">${exhausted?labels[4]:labels[step]}</button>
    </div>`;
}

detail.onclick = event => {
  const action = event.target.closest('button')?.id;
  if (action === 'withdraw') {
    step = 0;
    withdrawn = true;
  } else if (action === 'revise') {
    revision = 2;
  } else if (action === 'advance') {
    if (step === 4 || (step === 0 && starts === 3)) {
      step = starts = 0;
      revision = 1;
    } else {
      if (step === 0) starts++;
      step++;
    }
    withdrawn = false;
  } else return;
  render();
  announce(detail.querySelector('h3').textContent + (action==='revise'?'。已补充重复次数。':''));
  restoreFocus('#advance');
};
render();
