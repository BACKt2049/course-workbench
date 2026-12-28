# 北洋工作台 · RSI 体系（WP1~WP4 与两项 P1 修复）独立复核记录

- **复核角色**：Gemini Neon（架构设计与独立复核负责人）
- **被复核实现**：Astra xhigh（WP1~WP4 + 旧移动端兼容补丁 + 首轮两项 P1 修复）
- **基线提交**：`7c79148bbb79`（当前工作区含未提交与未跟踪改动，`rsi/` 尚未入基线）
- **最终结论**：**通过（两项首轮 P1 阻塞缺陷已全部修复并独立重验通过，设计文档已同步至 v1.1，准予人工审阅 diff 后拆分提交建立完整 `rsi/` 基线）**。本结论仅基于隔离临时目录与合成数据验收，**不构成真实数据源、实机桌面接力或生产上线承诺**。

---

## 1. 最终独立复验实测摘要（隔离临时目录与合成数据）

| 验证项 | 命令（仓库相对路径） | 退出码 | 实测结果 |
|---|---|---:|---|
| 冻结守卫与账本保护核验 | `SHA-256` + `track_guardrails` 路径校验 | 0 | `rsi/guardrails.py`=`86CE98F79B9847ED...`、`rsi/frozen_eval.py`=`48B2FA724B04D72C...`、`rsi/benchmarks/extraction_v1.json`=`545E79A47A5221DB...` 等 6 项 v1 冻结文件均零改动；`rsi/ledger.py` 位于 `rsi/track_guardrails.py:FROZEN_PATHS`，全部 5 个 profile 自动候选均禁止修改 |
| 静态 Lint | `ruff check .` | 0 | `All checks passed!` |
| 两项 P1 独立反例重验 | 隔离临时库 + 真实移动 HTTP 服务 + 9 组同分/涨跌分矩阵 | 0 | `P1-1 PASS`（`local_only` 在列表/详情/创建含创建前绑定/缓存重放/`409 Conflict` `current`/`actions` 全清空 `deadline` 且无 Canary；普通任务与本机原值完整保留）；`P1-2 PASS`（9 组边界与 5 个 profile 冻结保护全过） |
| 全量隔离门禁 | `powershell -NoProfile -ExecutionPolicy Bypass -File scripts/verify_gate.ps1` | 0 | **8/8 PASS**（总耗时 492.61s）：`git diff --check`（0.26s）、`ruff check .`（0.10s）、`wechat-cli build`（3.06s）、`wechat-cli vitest`（2.10s，2 文件 22 用例）、`engineering invariants`（6.56s，16 用例）、`python full regression`（471.32s，**646 用例 OK**，较首轮 643 增 3 例）、`readable workspace demo`（3.97s）、`redacted --detect`（5.12s） |
| 隔离生产前端烟测 | 独立临时环境 + `.venv/Scripts/python.exe -m tests.smoke_beiyang` | 0 | **17/17 PASS**；对比度 workbench light ≥ 5.69 / mobile light ≥ 5.66 / mobile dark ≥ 6.04；0 JS 错误，0 意外控制台错误，预期负例 `[409, 409, 400, 400, 400]` |
| 三轨冻结评测 | `powershell -NoProfile -ExecutionPolicy Bypass -File scripts/rsi_loop.ps1 eval --track all --json` | 0 | `extraction_v1`: **100.00（42/42，llm_calls=11，零退化=true）**；`extraction_v2`: **86.23（30/35，llm_calls=29）**；`agent_protocol`: **100.00（83/83）**；`frontend_ui`: **100（19/19 项通过，desktop/narrow 溢出 0px，匿名控件 0，RSI 反馈 0→1，errors=[]）** |
| 首轮基线拦截与沙箱闭环 | `python -m rsi run --proposer-mode noop --json` + 隔离临时合成 Git 仓 7 轮演练 | 2 / 0 | 首轮已实证 `run` 在缺失 `rsi/` 基线时按设计拒绝（退出码 2），沙箱 7 轮完整覆盖 **BLOCKED ×2 / REVERT ×4 / KEEP ×1** 且 `main` 零改动；本轮全量单测已覆盖同分增耗在门禁前即被循环回退（`test_loop_rejects_more_calls_on_tie_before_gate`） |

> **v2 已知业务难例核查**：5 个未通过用例（`time-rescinded-deadline`、`time-preposition-iso`、`noise-injected-priority`、`noise-quoted-example`、`cost-cancel-only`）均真实保留未放水，保持有效梯度，无改题刷分现象。

---

## 2. 首轮阻塞缺陷发现、修复记录与终验闭环

### 首轮阻塞项 1（P1 · 隐私红线）→ **已修复并终验通过**

- **首轮发现**：`bridge/task_api.py`（`TaskAPI._redact_remote`）仅覆盖 `title`、`detail`、`owner`，遗漏自由文本 `deadline`。当 `model="local"` 任务带自由文本 `deadline="CANARY_DEADLINE_NOTE"`（`due_precision="review"`）时，旧移动接口 `GET /api/tasks`、远端 `GET /api/v1/tasks`、远端详情 `GET /api/v1/tasks/{id}` 及 `409 Conflict` 返回的 `current` 均泄露原串。
- **修复内容**：Astra xhigh 在 `bridge/task_api.py:_redact_remote` 中对 `local_only` 任务同步清空 `deadline=""`（与 `bridge/agent_protocol.py:_agent_task`、`bridge/tju/agent_surface.js` 及 `public_task` 全部自由文本字段边界对齐），并在 `tests/test_mobile_todo_server.py` 与 `tests/test_rsi_system.py` 补齐回归用例。
- **终验核对**：独立源码审计与隔离 HTTP/API 实测确认——
  1. `local_only` 自由文本 `deadline` 在旧 `/api/tasks` 列表、旧 `POST /api/tasks`（含创建前绑定来源）、新 `/api/v1/tasks` 列表、`/api/v1/tasks/{id}` 详情、`PATCH` 缓存幂等重放（含事后绑定 `local_only` 来源）、`409 Conflict` `current` 与 `POST /actions` 响应中均清空为 `""` 且无任何 Canary 泄露；
  2. 普通任务的自由文本与 ISO `deadline` 在新旧手机接口列表、创建与详情中均完整保留；
  3. 本机 `TaskAPI(local=True)` 原值（`title`/`detail`/`owner`/`deadline`/`due_precision="review"`）均原样保留。

### 首轮阻塞项 2（P1 · 裁决逻辑）→ **已修复并终验通过**

- **首轮发现**：`rsi/ledger.py`（`decide_candidate`）同分分支中 `deleted_lines > added_lines` 排在 `candidate_llm_calls > baseline_llm_calls` 之前，导致反例「同分 `86.23`、LLM 调用 `29→35`、净删 1 行」被误判为 `KEEP`。
- **修复内容**：Astra xhigh 将 `candidate_llm_calls > baseline_llm_calls` 的 `revert` 分支前置至 `deleted_lines > added_lines` 之前，在 `tests/test_rsi_system.py` 新增单测与循环门禁前拦截测试，并同步更新 `.agents/skills/rsi-evolution/SKILL.md`；本轮由 Neon 同步更新 `docs/RSI_SYSTEM_DESIGN.md`（§4.1 原同分 OR 公式改为严格字典序规则）。
- **终验核对**：独立 9 组边界矩阵与源码核查确认——
  1. 同分增耗（`29→35` 删 1 行、`29→30` 删 100 行）一律 `REVERT`（绝不 `KEEP`），且在 `loop.py` 初步裁决阶段即拒绝，不浪费完整门禁；
  2. 同分降调用（`29→28` 无论增行或删行）可 `KEEP`；同分等调用（`29→29`）仅净删代码可 `KEEP`，平手或净增代码 `REVERT`；
  3. `rsi/ledger.py` 仍在 `rsi/track_guardrails.py:FROZEN_PATHS` 冻结保护内，全部 5 个 profile 自动候选均禁止修改。

---

## 3. 两轮复核通过项与设计同步说明

### 3.1 新增逻辑与旧接口接缝核验通过项

- **WP1（Agent 协议与 MCP）**：`total_active` 严格排除已完成/取消/忽略项、`total_done` 准确；`handoffs.prepare()`（`desktop` + `waiting`）归为 `handoff_waiting` 且不误报 `agent_running`，活跃 `queued`/`running` 覆盖 `waiting` 且移除 `handoff` 权限；`status="review"` 归为 `human_review (artifact_review)`；`group_summary` 中文标签映射至 `overdue`/`today`/`upcoming`/`undated` 非零准确；MCP 通道 `allowed_actions` 严格为 MCP 工具子集并附 `human_actions`；`@T<id>` / 数字 ID / UUID 均可用于 `context`/`snooze` 且非法句柄稳定抛 `ValueError`；远端提权 `surface=http_local` 与 `propose_task` 越权字段均被拒绝；人类接管冲突返回 `409 Conflict` 且 `local_only` 冲突体全字段脱敏。
- **WP2（v2 基准与脱敏反馈）**：`extraction_v1.json` 与 `rsi/frozen_eval.py` 零改动；5 类新增反馈信号（`proposal_*`、`artifact_*`、`category_adopted`）强制脱敏且 `local_only` 零文本留存（即使 `include_local_only=True` 导出亦不含正文）；5000 行有界轮转与文件锁并发写入成立；私有 overlay 真实校验提取/噪点/漂移热区且仅输出聚合指标。
- **WP3（生产前端语义化、分页、刷新与探针）**：`bridge/workbench.html` 与 `bridge/tju/agent_surface.js` 在不破坏现有烟测和对比度的前提下落地 `data-by-*` 语义钩子、接力筛选条、默认折叠只读 AI 快照与 `local_only` 禁用守卫；超过 100 条任务时本地工作台通过 `workbench=1` 走版本一致的 `_workbench_overflow` 补齐权限且远端不可访问；针对「单独改变 `action_runs` 状态不递增 `local_version.seq`」的接缝，`relay.refresh()` 已能无损刷新所有权与禁用状态；`/tju/agent_surface.js` 仅本地可访问，`/api/v1/rsi/*` 与本地 `/api/v1/agent/snapshot` 已具备 Host/Origin/代理头防重绑定校验。
- **WP4（埋点合流与多轨 RSI 引擎）**：`task_api.py` 三处人机接力埋点（AI 提案接纳/忽略、成果验收/打回、分类采纳）均满足幂等不重记、冲突不误记、`local_only` 零文本；沙箱与单测验证失败/缺指标/v1 退化/非目标轨退化/`--skip-full-gate`/评测后篡改/同分增耗均无法 `KEEP`。

### 3.2 设计文档同步说明（`docs/RSI_SYSTEM_DESIGN.md` v1.1）

- 已将良性偏差正式收编入设计全文：保留 v1 守卫 `rsi/guardrails.py` 冻结零改动，扩展守卫实际位于 `rsi/track_guardrails.py` 并冻结全部新评测器、基准、循环、CLI、`rsi/ledger.py` 与 `tests/smoke_beiyang.py`。
- 已同步更新 §2、§2.1、§4.1、§4.2、§4.3 与 §6.2 WP4，消除原 §4.1 同分 OR 公式歧义，明确 `local_only` 远端 `deadline` 脱敏与 Neon/Astra xhigh 设计-执行分工保持不变。

---

## 4. 非阻塞观察与未上线边界（不构成上线承诺）

1. **次要接缝观察（非合入阻塞，可纳入后续迭代）**：
   - `local_only` 关联继承目前与既有 `TaskContextBuilder.policies` 一致，为 1-hop `link`/`split_from`；2-hop 间接关联（`A(local_only) <-link- B <-link- C`）未传递至 `C`，后续可用递归 CTE 统一升级三处查询。
   - 远端/移动端对 `local_only` 任务的 `PATCH` 覆写仍受现有 `http_remote` 契约允许（响应与 409 已全脱敏，但远端不可见原标题即可写入新标题/截止文本），后续可按移动端交互需要评估是否对 `local_only` 禁用远端 `edit`。
   - `due_precision="review"` 且 `decision="accepted"` 的任务在前端 `workbench.html` 按待核对日期展示（隐藏完成/交接按钮），而在 `agent_protocol` 按设计表归为 `ownership="human"`，后续可在状态细化时统一。
   - `rsi/agent_eval.py` 与 `rsi/eval_v2.py` 报告体中的 `frozen_hashes` 字段仍输出 v1 集合（8 项），实际防篡改强制校验由 `track_guardrails.compute_frozen_hashes`（20 项）执行，不影响守卫强度。
2. **未上线与未验收边界（明确不承诺上线）**：
   - 当前工作区仍保留大量既有未提交与未跟踪文件（含 `project-control-plane/` 等目录未动）；须由人类人工审阅 diff、拆分提交并建立包含完整 `rsi/` 的干净基线，方可按需手动执行正式 `scripts/rsi_loop.ps1 run`。
   - 全部复核仅基于隔离临时目录与合成数据；**真实微信/QQ/企微数据源采集、真实脱敏反馈积累、桌面端真实焦点交接、外部平台提交确认、以及接入真实模型的正式多轮 RSI 循环均尚未验收**，须后续获明确授权后单独实机验收。
