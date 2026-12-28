---
name: rsi-evolution
description: >-
  Runbook for operating the Beiyang Workbench Dual-Layer RSI (Recursive
  Self-Improvement) system: frozen synthetic evaluation, anti-reward-hacking
  guardrails, redacted local feedback export, and isolated git-worktree
  Propose-Eval-Keep/Revert loops.
---

# 北洋工作台 · RSI 进化操作手册

## 1. 两层闭环结构

1. **产品层脱敏纠错回流**（`bridge/rsi_feedback.py`）：
   - 记录消息恢复、候选或 AI 提案接纳与忽略、成果验收、分类采纳、标题或截止日期修正。
   - 仅写入仓库外的 `<data_dir>/rsi/feedback.jsonl`，强制执行 PII 脱敏；标注 `model="local"` 的来源不保存任何文本片段，仅保存结构特征与原因码。
   - 本地 API：`GET /api/v1/rsi/summary`、`POST /api/v1/rsi/export-eval`（远端/移动端强制拒绝）。
2. **研发层受控自进化引擎**（`rsi/`）：
   - 三轨为 `extraction`（v1 锚点与 v2 难例）、`agent_protocol`（协议）和 `frontend_ui`（生产工作台）。旧配置 `hotpaths`、`all_bridge` 的目标轨仍为提取。
   - 独立 worktree 每轮检查白名单、冻结哈希、行数与隐私，三轨评测后胜出候选须过全量工程门禁。前端另跑无头烟测。需已安装依赖和 Playwright 浏览器。

## 2. 常用命令

```powershell
# 1. 默认评测 extraction，也可指定任一轨
powershell -ExecutionPolicy Bypass -File scripts\rsi_loop.ps1 eval --track all --json

# 2. 检查当前改动是否满足防作弊与隐私守卫
powershell -ExecutionPolicy Bypass -File scripts\rsi_loop.ps1 check --profile agent_protocol

# 3. 查看本地脱敏纠错统计 / 导出私有评测包（仅写仓库外目录）
powershell -ExecutionPolicy Bypass -File scripts\rsi_loop.ps1 feedback-summary
powershell -ExecutionPolicy Bypass -File scripts\rsi_loop.ps1 export-feedback

# 4. 基线需含完整 rsi/，工作区需干净。先做空改动演练，正式实验须单独授权
powershell -ExecutionPolicy Bypass -File scripts\rsi_loop.ps1 run --profile frontend_ui --max-rounds 1 --proposer-mode noop
powershell -ExecutionPolicy Bypass -File scripts\rsi_loop.ps1 run --profile extraction --max-rounds 5 --proposer-cmd "<your-proposer-cmd>" --report output\rsi-review.md

# 5. 查看实验谱系蒸馏报告
powershell -ExecutionPolicy Bypass -File scripts\rsi_loop.ps1 report
```

## 3. 绝对红线（不可违反）

- 禁止修改冻结文件。原守卫 `rsi/guardrails.py`、`rsi/frozen_eval.py`、`rsi/benchmarks/*`、`tests/test_engineering_invariants.py`、`scripts/verify_gate.ps1`、`AGENTS.md` 继续冻结。扩展守卫 `rsi/track_guardrails.py` 同时冻结自身、`eval_v2.py`、`agent_eval.py`、`ui_eval.py`、`ui_probe.py`、循环与 CLI、`tests/smoke_beiyang.py`。
- 禁止把真实聊天记录或 `<data_dir>/rsi/private_eval_cases.json` 复制或提交进 Git 仓库。
- 禁止在 `main` 分支上自动提交 RSI 改动；所有胜出提交留在 `rsi/*` 分支，经人工 `git diff` 审阅后再合入。
- v1 必须 42/42，非目标轨不得掉分。目标轨涨分可保留，同分时模型调用减少可保留，增加必须回退，次数相同仅净减代码可保留。`rsi/ledger.py` 仅限本次新基线冻结前的设计修订，自动候选始终禁止修改。`--skip-full-gate` 仅调试，不能保留候选。
