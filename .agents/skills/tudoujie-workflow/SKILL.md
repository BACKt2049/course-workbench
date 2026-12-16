---
name: tudoujie-workflow
description: >-
  Runbook for Principal-Engineer design alignment, subtraction audits,
  property-based invariant verification, instruction ablation, and dual-model
  (Neon + Codex) review loops in 北洋工作台. Use when starting a non-trivial
  feature, refactor, performance optimization, production audit, or
  AGENTS.md/rule cleanup.
---

# 北洋工作台 · 工程工作流手册

## 1. 动工前五问模板（非平凡任务必填）

1. **最终目标**：用自己的话复述用户要达成的业务结果。
2. **真问题**：剥离表象后，核心瓶颈或架构缺陷是什么。
3. **隐含假设**：当前需求暗含哪些前提，哪些值得质疑。
4. **潜在冲突**：有哪些子要求彼此冲突，或与只读/本地优先红线冲突。
5. **验收标准**：给出可复现命令、量化指标或反例清单，并点出用户可能未意识到的盲区。

## 2. 减法与生产边界清单

- **90% 极简替代**：如果删除当前模块或抽象，能否用更少代码和标准库解决 90% 的问题。
- **五大静默失败边界**：
  1. 工作区防覆写（三方哈希比对、手改不丢、冲突另存副本）。
  2. 任务生命周期（工作 / 验收 / 交付 / 平台提交四态分离，禁止静默复活或误提交）。
  3. 外部同步残缺保护（空截止保留原值、残缺课表禁止破坏性清理、拉取部分失败冻结失败范围水位）。
  4. 模型与隐私隔离（`model=local` 阻断全部外部 Agent、未知动作拒绝、脱敏诊断）。
  5. 提醒与水位闭环（租约恢复、待交付持续提醒、合并不丢定位）。
- **反例证伪**：交付前主动构造 2–3 个反例（损坏配置/清单、撤权后重放、并发中断、恶意路径）尝试推翻实现。
- **性能宣称**：任何加速宣称须附隔离环境 Before/After 中位数对比与输出等价哈希校验。

## 3. 双模型（Neon + Codex）委派与两轮对抗验收闭环

1. **委派约束**：默认选用 Codex `gpt-6.3-astra` · `xhigh`（除非用户另指定）；写清边界（不执行 `git commit`、不访问正式用户目录、不擅改 SQLite schema 版本号）与必过反例。
2. **主控两轮对抗审查（未过两轮禁止宣称验收完成）**：
   - **第一轮 · 新增逻辑自攻**：
     - **状态 × 入口交叉核验**：把 `candidate` / `review` / `done+pending` / `cancelled` / `ignored` / `local-only` 与全部入口（后端 API、桌面浮窗、Web 英雄卡、Web 详情抽屉、PiP）逐一交叉检查，杜绝“A 入口拦截了、B 入口仍可点击或越权”。
     - **边界与空态**：检查空列表除以零、异步刷新后的空指针、关闭小窗后的悬空句柄（如 `pip.closed`）、超限/负数/`NaN`/多日格式化。
   - **第二轮 · 旧代码接缝与真实脏输入攻击**：
     - **跨进程/跨端接缝**：不只看新文件，必查旧代码如何感知新写入（Windows NTFS 下 SQLite WAL 原地写不保证刷新 `stat()`，必须依赖事务递增 `local_version.seq`；检查内嵌 WebView 与独立浏览器同步延迟及异步重载竞态）。
     - **真实脏输入 & 前后端解析同构**：对任何自然语言/时间/符号解析器，用真实高频文本轰炸（`C/C++`、`TCP/IP`、`12/18`、URL、中置时间、缺失参数），验证 Python 后端与 JS 前端切分结果完全一致，失败时不清空用户输入。
3. **主控独立实跑门禁**：
   - 快速门禁：`powershell -ExecutionPolicy Bypass -File scripts\verify_gate.ps1 -Quick`
   - 完整门禁：`powershell -ExecutionPolicy Bypass -File scripts\verify_gate.ps1`
   - Web 改动必跑无头浏览器 E2E：`.\.venv\Scripts\python.exe -m tests.smoke_beiyang`（本机缓存可用 `PLAYWRIGHT_EXECUTABLE_PATH`）
   - 性能基准：`powershell -ExecutionPolicy Bypass -File scripts\verify_gate.ps1 -Quick -Bench`

## 4. 指令审计与消融流程

1. 盘点所有面向 Agent 的规则与文档（`AGENTS.md`、`.agents/`、`docs/`）。
2. 逐条归类：
   - 重复代码/类型已表达信息 → 删除。
   - 可自动检查的约束 → 转为 `tests/test_engineering_invariants.py`、Ruff 或 CI 门禁。
   - 不可替代的领域判断 → 保留极简规则。
3. 需验证规则收益时做三组隔离消融（A 完整指令 / B 仅领域知识 / C 最小根指令，每组 ≥ 3 次独立上下文，统一自动测试评判），删除无收益条目。
