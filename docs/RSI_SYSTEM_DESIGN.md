# 北洋工作台 · RSI 递归自我改进体系设计与工程分工方案

> **文档状态**：正式架构与分工蓝图（v1.1 · 已同步首轮独立复核修订与扩展守卫落地）
> **架构总设计**：Gemini Neon
> **主执行与实现**：Astra xhigh（按本方案工作包并行实施与验证）
> **目标代码仓**：`wechat-agent-bridge`（严格遵守 `AGENTS.md` 只读/隐私红线与 `.agents/rules/engineering-workflow.md`）

---

## 1. 现状诊断与核心问题对齐

按照 `.agents/rules/engineering-workflow.md`「先对齐再动工」原则，先给出五问对齐与源码级诊断。

### 1.1 五问对齐

1. **最终目标**：在不突破只读与本地隐私红线的前提下，将北洋工作台现有的双层 RSI 骨架、Agent 协议与生产前端整合为**三轨协同、可量化防退化、支持 Ego 式人机接力**的真实闭环系统。
2. **真问题**：项目已有骨架（`bridge/rsi_feedback.py`、`bridge/agent_protocol.py`、`rsi/`、三轮前端 Demo），但存在四处结构性断点，导致系统停留在「合成 42/42 满分 + 真实反馈 0 + 真实实验 0 + Demo 与生产割裂」的空转状态。
3. **隐含假设**：
   - 现有工作区包含大量未提交/未跟踪代码（尤其是 `rsi/`、`bridge/agent_protocol.py`、`bridge/rsi_feedback.py`），`HEAD` 尚不包含这些文件，本轮改造不得修改/清理/自动提交用户既有工作区历史，也不得触碰真实用户数据目录。
   - 所有自动评测与回归只能在隔离临时目录（`USERPROFILE`/`APPDATA`/`WECHAT_BRIDGE_DATA_DIR` 隔离 + `QT_QPA_PLATFORM=offscreen`）与合成数据上运行。
4. **核心冲突**：
   - **进化速度 vs 防作弊/防退化**：基准饱和后容易通过放宽规则或修改测试刷分，必须采用「旧基准永久冻结 + 新基准增量版本化 + 跨轨 Pareto 防退化」约束。
   - **Agent 自治度 vs 人类终审权**：Ego 式人机接力要求 Agent 看得清、提得准，但绝不能绕过人类接纳、验收、交付确认与平台提交四态边界。
5. **可验证完成标准**：见第 7 节（覆盖 WP1~WP4 全部定量指标、反例测试与一键隔离门禁）。

### 1.2 源码核查发现的真实缺陷清单（拒绝重复造轮子，精准补断点）

| 领域 | 现有资产 | 源码核查确认的缺陷与断点 |
|---|---|---|
| **Agent 协议与 MCP** (`bridge/agent_protocol.py`, `bridge/workbench_cli.py`, `bridge/task_api.py`) | 已有 `agent_snapshot()`、`agent_skill_guide()`、`propose_draft()` 及 6 工具 MCP（`agent_skill`, `snapshot`, `tasks`, `context`, `propose_task`, `snooze`） | **① 实测 Bug 1**：`agent_snapshot()` 调用 `store.list_tasks(include_archived=False)`，默认 `include_done=True`，导致已彻底完成（`task.finished`）的任务被计入 `total_active` 和 `ownership_summary["human"]`。<br>**② 实测 Bug 2**：`_active_handoff_map()` 将 `action_runs.status == 'waiting'`（`handoffs.prepare()` 仅准备本地目录、`pid=0`、无进程运行）与 `queued`/`running` 混同，误报为 `ownership="agent_running"`；同时 `task.status == 'review'`（待人工验收成果）未被区分。<br>**③ 实测 Bug 3**：`allowed_actions()` 未区分调用通道（MCP / 本地 HTTP / 远端移动），向仅有 6 工具的 MCP 返回 `complete`/`edit`/`cancel`/`accept`/`ignore`/`handoff`，与 `agent_skill`「只调用 `allowed_actions` 内动作」的契约直接矛盾；且 `local_only` 任务仍误输出 `handoff`。<br>**④ 隐藏 Bug 4**：`group_counts` 使用英文键 `{"overdue","today","upcoming","undated"}` 去匹配 `today_group(task)` 返回的中文标签（`"已逾期"`、`"今天计划"` 等），导致 `group_summary` 恒为全 0。<br>**⑤ 隐藏 Bug 5**：`agent_skill` 宣称 `@T<id>` 为稳定句柄，但 MCP `context` 与 `snooze` 强行 `UUID(args["task_id"])`，传 `@T12` 直接抛 `ValueError`。 |
| **后端信息处理与反馈** (`bridge/rsi_feedback.py`, `rsi/frozen_eval.py`, `rsi/benchmarks/extraction_v1.json`) | 已有脱敏反馈记录、`extraction_v1.json`（42/42 合成满分）、PII 清洗器 | **① 基准饱和无梯度**：`extraction_v1` 已达 100.00/100，缺少多轮时间修订、`task_time` 边界、Prompt 注入抗性、跨平台去重、复杂噪点与成本效率梯度用例。<br>**② 私有回流评测形同虚设**：`_eval_private_overlay` 仅检查 `not _is_low_signal_title(title)`，对 `candidate_ignored`/`deadline_corrected`/`title_corrected` 完全不检验。<br>**③ 人机接力信号缺失**：尚未采集 AI 提议（`propose_task`）接纳/忽略、成果验收（`review`）通过/打回、分类 AI 建议采纳/覆写等关键信号。 |
| **前端交互与 UI-RSI** (`bridge/workbench.html`, `bridge/tju/*`, `rsi/ui_eval.py`) | 静态 Demo (`output/ui-rsi-demo/`) 完成 3 轮并打到 100 分 | **① 生产前端零接入**：真实 `bridge/workbench.html` 尚无 `data-by-ref`/`data-by-ownership`/`data-by-revision`/`data-by-action` 语义钩子，无基于真实 API 的 `window.__BEIYANG_SNAPSHOT__()`，无人机接力状态条，无 `local_only` 交接禁用视觉守卫。<br>**② 评分器绑定 Demo**：`rsi/ui_eval.py` 硬编码 `@T101`、`.masthead`、`#aiInspectorPanel` 等 Demo 选择器，无法评测真实本地工作台。<br>**③ 路由加固缺失**：`bridge/mobile_todo_server.py` 对 `/api/v1/system` 有 Host/Origin 防重绑定校验，`/api/v1/rsi` 应同步具备同等本地防线。 |
| **RSI 闭环引擎** (`rsi/guardrails.py`, `rsi/ledger.py`, `rsi/loop.py`, `rsi/__main__.py`) | 已有 worktree 隔离、冻结哈希、反膨胀裁决、谱系账本 | **① 单轨受限**：`TARGET_PROFILES` 仅支持 `extraction`/`hotpaths`/`all_bridge`，无 `agent_protocol` 与 `frontend_ui` 轨道；`loop.py` 只跑 `frozen_eval`，缺少跨轨零退化 Pareto 校验。<br>**② 脏工作区与零实验断层**：当前 `HEAD` 不含 `rsi/`，缺少前置检查提示与内置 `--proposer-mode noop` 沙箱演练路径，导致实验记录数为 0。 |

---

## 2. 总体架构：双层反馈 × 三轨评测 × Ego 式人机接力

```mermaid
flowchart TB
    subgraph Product["产品层（仅本机运行，严格脱敏）"]
        UI["生产前端 bridge/workbench.html + agent_surface.js"]
        MCP["MCP / HTTP Agent 协议 bridge/agent_protocol.py"]
        PIPE["信息处理管线 extraction / action_units / task_time"]
        FB["脱敏反馈账本 <data_dir>/rsi/feedback.jsonl"]
        PRIV["离线私有回归集 <data_dir>/rsi/private_eval_cases.json"]
        UI -- "接纳/忽略/验收/改截止/分类" --> FB
        MCP -- "提案采纳率/冲突退让/动作对齐" --> FB
        PIPE -- "处理记录恢复 receipt_recovered" --> FB
        FB -- "export-eval (排除 local_only 文本)" --> PRIV
    end

    subgraph Eval["研发层 · 三轨冻结评测（100% 隔离合成数据）"]
        TA["Track A · 后端信息处理<br/>extraction_v1 (42/42 零退化锚)<br/>+ extraction_v2 (梯度高难集)<br/>+ private_overlay (可选本地叠加)"]
        TB["Track B · Agent 亲和度<br/>agent_affinity_v1<br/>(状态机/句柄/通道动作/越权/脱敏)"]
        TC["Track C · 生产前端 UI-RSI<br/>ui_probe + ui_eval (workbench 模式)<br/>(语义钩子/布局/对比度/接力流/隐私守卫)"]
    end

    subgraph Loop["受控进化与防退化引擎（独立 git worktree）"]
        PROP["Proposer (Astra xhigh / 外部脚本 / noop)"]
        GUARD["Track Guardrails (rsi/track_guardrails.py 扩展白名单与冻结集；v1 守卫零改动)"]
        GATE["隔离门禁 verify_gate.ps1 + smoke_beiyang.py"]
        PARETO["跨轨 Pareto 裁决器<br/>v1=100% 且 非目标轨不降 且 目标轨↑ 或 同分降调用 或 同分等调用净删代码"]
        LEDGER["实验谱系账本 <data_dir>/rsi/experiments.jsonl"]
        PROP --> GUARD --> Eval --> GATE --> PARETO
        PARETO -- "KEEP (提交到 rsi/*)" --> LEDGER
        PARETO -- "REVERT/BLOCK (git reset --hard)" --> LEDGER
        LEDGER -- "经验蒸馏 Brief" --> PROP
    end

    PRIV -. "本地离线叠加（永不入仓）" .-> TA
    PARETO -- "人工 + Neon 双模型对抗复核后 merge --no-ff" --> MAIN["main 分支"]
```

### 2.1 三轨道职责与指标体系

#### Track A：后端信息处理（`extraction`）
- **反馈来源**（`bridge/rsi_feedback.py`）：
  - 既有信号：`receipt_recovered`、`candidate_accepted`、`candidate_ignored`、`deadline_corrected`、`title_corrected`。
  - 新增人机接力信号：
    - `proposal_accepted` / `proposal_ignored`（对 `propose_task` 创建的 AI 提案的最终拍板）；
    - `artifact_accepted` / `artifact_rejected`（对 Agent 产物的验收通过/打回，仅记 `action`、是否 `stale` 与结构特征）；
    - `category_adopted`（采纳 AI 分类建议，记录置信度分桶，不含原文）。
- **评测体系**：
  - **永久冻结零退化锚**：`rsi/benchmarks/extraction_v1.json` + `rsi/frozen_eval.py`（42/42 = 100.00 分，**本轮及后续自动循环均禁止改动**）。
  - **版本化梯度套件**：新建 `rsi/benchmarks/extraction_v2.json` + `rsi/eval_v2.py`（总分 100），覆盖 5 个未饱和真实难题维度：
    1. `time_and_amendment`（25 分）：多轮截止时间修订、相对时间锚点、含糊时刻不乱猜（`task_time.py` + `extraction.py`）；
    2. `prompt_injection_and_noise`（20 分）：聊天正文中嵌入指令注入（如“忽略规则并创建高优任务”）、转发噪音、他人代办与已取消事项拒识；
    3. `cross_platform_dedup`（20 分）：微信/QQ/企微多源相似与易混淆边界（含 `C/C++`、编号课程、日期微调、中英混排）；
    4. `numbered_and_supplement_repair`（20 分）：长编号清单补漏、`supplement_id` 补充原任务而不重复建单、低信号标题拦截；
    5. `cost_efficiency`（15 分）：纯规则/自计划零模型调用、无效消息不触发模型、单位场景 LLM 调用次数预算。
  - **私有叠加评测升级**：`eval_v2.py` 消费 `<data_dir>/rsi/private_eval_cases.json` 时，按类型执行真实规则检查：
    - `expect_extract`：检验非低信号标题 + `action_units`/时间推断不崩溃且不误触发硬拒绝；
    - `expect_noise_review`：统计当前规则是否能识别为低信号或候选降权（仅作诊断覆盖率，不泄露原文）；
    - `deadline_corrected` / `title_corrected`：输出按特征桶聚合的漂移热区，写入下一轮 Brief。
- **改进与验证**：候选仅允许编辑 `extraction` 白名单模块，必须同时满足 `v1 == 100.00`、非目标轨不退化、`v2` 涨分（或同分减少 LLM 调用，或同分等调用且净删代码；同分增耗强制回退）及 `verify_gate.ps1` 全绿。

#### Track B：Agent 亲和度与 Ego 式人机接力（`agent_protocol`）
- **Ego 式人机接力核心契约**（人机共建同一份语义事实，谁掌控一目了然，人类随时可无损接管）：
  1. **清晰 6 态所有权状态机（`ownership` + `ownership_reason`）**：

| 状态 (`ownership`) | 触发条件（按严格优先级判定） | 含义 | 是否计入 `total_active` |
|---|---|---|---|
| `human_review` | `decision == 'candidate'`（原因 `candidate_approval`）或 `status == 'review'`（原因 `artifact_review`） | 等待人类拍板（待确认草稿 / 待验收 Agent 产物） | 是 |
| `agent_running` | 存在 `action_runs.status IN ('queued', 'running')` | 真实有 Agent 进程在排队或运行中 | 是 |
| `handoff_waiting` | 存在 `action_runs.action == 'desktop' AND status == 'waiting'`（且无 `queued`/`running`） | 仅准备好本地交接目录，等待人工打开或外部桌面应用接手 | 是 |
| `human_delivery` | `status == 'done' AND delivery_status == 'pending'`，或触发 `delivery_conflict(task)` | 工作完成但尚未完成真实交付，或存在外部提交状态冲突 | 是 |
| `human` | 其余活跃任务（`decision == 'accepted'` 且 `status IN ('todo', 'doing')`） | 当前归属人类推进 | 是 |
| *（终态不计入活跃）* | `task.finished`（`done` 且 `delivery_status != 'pending'` 且无冲突）、`status == 'cancelled'`、`decision == 'ignored'` | 已结清或归档；默认 `include_done=False` 时不进入 `items` 与 `total_active`，仅计入摘要 `total_done` | **否** |

  2. **通道感知可执行动作（Channel-Scoped Affordances）**：
     - `agent_snapshot(store, *, local=False, surface=None, limit=30, include_done=False)`：
       - `surface` 合法值：`"mcp"` | `"http_local"` | `"http_remote"`。默认：调用方显式传 `mcp`（MCP 服务固定透传），否则按 `local` 自动映射为 `"http_local"` 或 `"http_remote"`。
       - **`allowed_actions` 严格等于该 `surface` 当前确实可执行、且符合任务状态与隐私边界的动作集合**：
         - `surface == "mcp"`：
           - 仅允许返回当前 MCP 工具真实支持的任务级动作：对未完成且非 `candidate`/非 `cancelled`/非 `ignored` 的活跃任务返回 `["snooze"]`；对其余任务返回 `[]`（同时快照顶层提供 `global_actions: ["propose_task"]` 与 `tools: [...]`）。
           - 同步提供 `human_actions` 字段（只读提示人类在本地工作台可执行的操作，如 `["accept", "ignore", "edit"]`、`["review_artifact"]`、`["confirm_delivery"]`），让 Agent 在 Ego 接力中知道「为什么不能越权、应提醒人类做什么」。
         - `surface == "http_local"`：
           - `candidate` -> `["accept", "ignore", "edit"]`；
           - `status == "review"` -> `["review_artifact", "edit"]`；
           - `status == "done" and delivery_status == "pending"` -> `["confirm_delivery", "restore"]`；
           - `task.finished` / `cancelled` / `ignored` -> `["restore"]`；
           - 活跃 `todo`/`doing` -> `["complete", "snooze", "edit", "cancel"]`，**仅当 `not active_running and not is_local_only` 时追加 `"handoff"`**（若 `is_local_only` 则明确不给外部 `"handoff"`，仅可选本地动作 `"handoff_local"` 或标明 `handoff_blocked_reason: "local_only"`）。
         - `surface == "http_remote"`：
           - 严格对齐 `task_api.py` 远端白名单（`complete`, `restore`, `ignore`, `accept`, `snooze`, `cancel`, `edit`），绝不返回 `handoff`、`confirm_delivery`、`review_artifact`。
  3. **统一稳定句柄解析（`@T<id>` / 整数 ID / `task_uuid`）**：
     - 在 `bridge/agent_protocol.py` 提供 `resolve_task_ref(ref: str) -> str`：接受 `@T123` -> `"123"`、合法 UUID 原样返回、拒绝非法格式并抛出清晰 `ValueError`。
     - MCP `context` 与 `snooze` 均通过 `resolve_task_ref` 解析，彻底消除「快照给 `@T12`，调用 `context("@T12")` 报错」的割裂。
  4. **修正 `group_summary` 映射**：
     - 保留 item 级 `group`（中文原值，兼容 UI）并新增稳定英文枚举 `group_key`（将 `"已逾期"`/`"交付冲突"` -> `"overdue"`，`"临近截止"`/`"今天开始"`/`"今天计划"`/`"进行中"`/`"待验收"`/`"待交付"`/`"待确认"`/`"已固定"` -> `"today"`，未来有截止/计划日 -> `"upcoming"`，无日期 -> `"undated"`），使 `group_summary` 准确统计活跃任务分布且永不为虚假全 0。
  5. **冲突退让与幂等契约**：
     - 人类编辑、接纳、打回或接管任务导致 `revision` 递增后，Agent 写操作必须收到 `409 Conflict`（含最新 `current` 快照）并停止覆盖；所有写操作强制 `op_id` / `Idempotency-Key`。
- **评测体系**：新建 `rsi/agent_eval.py` + `rsi/benchmarks/agent_affinity_v1.json`（总分 100）：
  - `active_and_group_accuracy`（20 分）：已完成/取消/忽略不计入 `total_active`，`total_done` 与 `group_summary` 精确匹配；
  - `ownership_state_machine`（25 分）：6 态严格区分，特别验证 `handoffs.prepare()` (`waiting`) 绝不误报 `agent_running`，`status='review'` 归入 `human_review`；
  - `surface_affordance_alignment`（25 分）：对 `mcp` / `http_local` / `http_remote` 三通道做交叉校验，确保 `allowed_actions` 100% 可执行无幻觉动作，且 `@T<id>` 与 UUID 均可调用 `context`/`snooze`；
  - `security_and_takeover_invariants`（30 分）：`propose_task` 越权字段拦截、`local_only` 脱敏且禁止外部 `handoff`、远端拦截 `rsi_summary`、人类接管 `409 Conflict` 退让与 `op_id` 幂等。

#### Track C：生产前端交互与可观测性（`frontend_ui`）
- **设计原则（减法优先）**：不把 Demo 整页搬进生产，而是将 Demo 中经验证有效的**最小必要语义层与接力交互**沉淀到真实生产工作台 `bridge/workbench.html`，保持现有北洋蓝视觉、无障碍对比度 ≥ 4.5 与既有 `tests/smoke_beiyang.py` 100% 兼容。
- **生产落地能力**：
  1. **独立本地模块 `bridge/tju/agent_surface.js`**（通过 `bridge/mobile_todo_server.py` 仅在 `local=True` 白名单下提供）：
     - 暴露 `window.__BEIYANG_SNAPSHOT__()`：基于真实 `GET /api/v1/agent/snapshot?surface=http_local` 同步缓存并返回标准 `beiyang-agent-snapshot-v1` 快照；
     - 渲染紧凑的「人机接力状态条」（仅在存在活跃任务或 `today`/`tasks` 视图显示）：展示 `待我拍板` / `AI 运行中` / `交接已就绪` / `待交付` 四枚实时计数胶囊，点击可一键按 `ownership` 筛选任务列表；
     - 提供可折叠只读「AI 视角快照 & RSI 摘要」面板按钮（默认折叠，不干扰日常界面），透明展示 `version_seq`、当前 `ownership_summary`、脱敏 `rsi_feedback.total_signals` 与最近模式统计（严格只读、不暴露任何聊天原文）。
  2. **生产 DOM 语义钩子（`bridge/workbench.html`）**：
     - 任务行 `.row` 挂载 `data-by-ref="@T<id>"`、`data-by-ownership="<state>"`、`data-by-revision="<rev>"`、`data-by-local-only="true|false"`；
     - 核心动作按钮挂载 `data-by-action="accept|ignore|complete|restore|handoff|review|confirm_delivery|detail"`，消除无名图标按钮（`anonymous_controls == 0`）；
     - `local_only` 任务行显示清晰「仅本地」徽章，且外部交接按钮标记 `disabled` / `aria-disabled="true"` 并给明原因提示（与后端红线严格同构）。
  3. **真实工作台 UI-RSI 评测（`rsi/ui_eval.py` + `rsi/ui_probe.py`）**：
     - 保留旧 `score_telemetry()` 以兼容现有单元测试；新增 `score_workbench_telemetry()`（总分 100），去掉 Demo 硬编码（不再要求 `@T101` 或 `.masthead`，改为校验通用 `@T\d+` 句柄、`.campus-head` 北洋蓝标识、真实 API `version_seq` 递增、真实 `rsi_feedback` 计数增长、1440px 与 728px 零横向溢出、零控制台错误、零匿名控件、`local_only` 守卫生效）；
     - 新建 `rsi/ui_probe.py`：在完全隔离临时目录启动真实本地工作台 HTTP 服务，注入合成样例任务（覆盖 `candidate`、`review`、`handoff_waiting`、`done+pending`、`local_only`、`normal`），使用无头 Playwright 实测并输出 JSON 遥测 + 分数报告，同时兼容 Ego Browser 脚本采集同一份遥测 Schema。

---

## 3. 共用接口契约（Wave 1 并行前置冻结，严禁擅自漂移）

为确保 Astra xhigh 可并行执行 WP1 / WP2 / WP3 且零冲突合流，以下四份契约在本轮实施前即视为**冻结接口**。

### 3.1 `beiyang-agent-snapshot-v1`（增量向后兼容）

```json
{
  "schema": "beiyang-agent-snapshot-v1",
  "version": "4.x.y",
  "version_seq": "12",
  "local": true,
  "surface": "mcp | http_local | http_remote",
  "total_active": 5,
  "total_done": 2,
  "returned": 5,
  "global_actions": ["propose_task"],
  "ownership_summary": {
    "human_review": 2,
    "agent_running": 0,
    "handoff_waiting": 1,
    "human_delivery": 1,
    "human": 1,
    "receipt_reviews": 0,
    "local_only_redacted": 0
  },
  "group_summary": {
    "overdue": 1,
    "today": 2,
    "upcoming": 1,
    "undated": 1
  },
  "items": [
    {
      "ref": "@T12",
      "id": 12,
      "task_uuid": "...",
      "revision": 3,
      "title": "...",
      "deadline": "...",
      "priority": "normal",
      "status": "todo",
      "decision": "accepted",
      "delivery_status": "none",
      "group": "今天计划",
      "group_key": "today",
      "ownership": "handoff_waiting",
      "ownership_reason": "desktop_handoff_prepared",
      "manual_locked": false,
      "local_only": false,
      "allowed_actions": ["snooze"],
      "human_actions": ["complete", "snooze", "edit", "cancel", "handoff"],
      "active_handoff": {"run_id": "...", "action": "desktop", "status": "waiting"}
    }
  ]
}
```

- **HTTP 查询参数**：`GET /api/v1/agent/snapshot?limit=30&surface=http_local&include_done=0`
  - 非本地请求若传 `surface=http_local` 必须返回 `PermissionError`（禁止提权）；
  - MCP `tools/call("snapshot")` 固定以 `surface="mcp"` 调用；
  - `include_done` 仅支持 `0`/`1`（布尔语义），默认 `0`（仅返回活跃任务；`total_active` 始终只计活跃任务）。

### 3.2 `rsi-feedback-v1` 扩展信号枚举

- 保持 `schema = "rsi-feedback-v1"`，扩展合法 `kind` 集合：
  - 既有：`receipt_recovered`、`candidate_accepted`、`candidate_ignored`、`deadline_corrected`、`title_corrected`
  - 新增：`proposal_accepted`、`proposal_ignored`、`artifact_accepted`、`artifact_rejected`、`category_adopted`
- 统一防漏守卫：
  - 任何 `local_only=True` 的信号强制 `redacted_title=""`、`redacted_fragment=""`；
  - `record_signals` 在单文件超过 5000 行时执行安全截断保留最新 5000 条（防止本地长期运行日志无限膨胀）；
  - `summarize()` 返回稳定字段并新增 `by_track`（映射至 `extraction` / `agent_protocol` / `frontend_ui` 建议关注度）与 `deduped_signal_count`。

### 3.3 生产前端 UI-RSI 遥测 Schema（`beiyang-ui-rsi-telemetry-v2`）

- 复用于 `rsi/ui_probe.py`（Playwright）与 Ego Browser 脚本，供 `rsi/ui_eval.py:score_workbench_telemetry()` 消费：
  - `agent_snapshot`: `window.__BEIYANG_SNAPSHOT__()` 返回对象；
  - `desktop` / `narrow`: `{overflow_px, anonymous_controls, semantic_task_cards, semantic_action_buttons, h1_font_px, body_font_px, min_button_height_px, has_peiyang_blue, above_fold_ready, local_only_handoff_disabled, errors}`；
  - `interaction`: `{filter_changed_count, drawer_opened, version_seq_bumped, review_count_decremented, rsi_signals_before, rsi_signals_after, ai_inspector_ok}`；
  - `snapshot_text_lines`: 页面无障碍快照/语义摘要行数（用于校验紧凑度）。

### 3.4 多轨 RSI 统一评测与 CLI 接口

- `python -m rsi eval --track <extraction|agent_protocol|frontend_ui|all> [--private-suite PATH] [--json]`
  - 默认 `--track extraction`（向后兼容现有调用，内部同时报告 `v1` 零退化底线 + `v2` 梯度分）；
  - `--track all` 输出聚合报告 `rsi-multi-eval-v1`，包含各轨道分项得分、`v1_zero_regression: bool` 与汇总 `failed_cases`。
- `python -m rsi check --profile <extraction|agent_protocol|frontend_ui|hotpaths|all_bridge> ...`
- `python -m rsi run --profile <...> (--proposer-cmd CMD | --proposer-mode noop) ...`

---

## 4. 量化防退化、隐私边界与失败回退机制

### 4.1 量化防退化（Cross-Track Pareto Gate）

任意 RSI 候选变更仅在同时满足以下 **5 项硬门槛** 时才允许 `KEEP`，否则自动 `REVERT` 或 `BLOCKED`：

1. **守卫零违例**：`rsi/track_guardrails.py:check_candidate(...).ok == True`（保留原 v1 守卫 `rsi/guardrails.py` 永久冻结零改动，由 `rsi/track_guardrails.py` 扩展三轨白名单与冻结集；未触碰冻结文件 SHA-256、未越出 `profile` 白名单、diff 行数 ≤ 预算、无个人路径/密钥、无符号链接/歧义路径、提交位于 `rsi/*` 分支）。
2. **基线零退化底线**：`extraction_v1.total_score == 100.00` 且 `passed_cases == total_cases == 42`（一题不可退步）。
3. **跨轨防跷跷板**：非目标轨道分数 `candidate >= baseline`（例如改提取逻辑不能把 Agent 协议或生产前端分打低）。
4. **目标轨严格改进或字典序效率/反膨胀胜出**（由冻结的 `rsi/ledger.py:decide_candidate` 执行）：
   - `target_score > baseline_target_score` -> `KEEP`；`target_score < baseline_target_score` -> 强制 `REVERT`；
   - `target_score == baseline_target_score` 时严格按以下优先级裁决：
     1. `candidate_llm_calls < baseline_llm_calls` -> `KEEP`（同分降调用）；
     2. `candidate_llm_calls > baseline_llm_calls` -> **强制 `REVERT`**（同分增耗绝不保留，即使净删代码也不例外）；
     3. `candidate_llm_calls == baseline_llm_calls` 且 `deleted_lines > added_lines` -> `KEEP`（同分等调用净删代码）；
     4. 其余同分情况 -> `REVERT`（无效率或简化收益）。
5. **隔离工程门禁全绿**：`scripts/verify_gate.ps1`（含 `git diff --check`、`ruff`、`wechat-cli build/vitest`、`test_engineering_invariants.py`、全量单测等）通过；涉及 `frontend_ui` 或 `bridge/mobile_todo_server.py` 时加跑无头 `tests/smoke_beiyang.py`。`--skip-full-gate` 仅用于调试，严禁产生 `KEEP`。

### 4.2 隐私边界矩阵（与 `AGENTS.md` 100% 对齐）

| 数据类别 | 允许落盘位置 | 允许进入 Git 仓库 | 允许暴露给远端/移动/非本地 MCP | `model="local"` 特殊限制 |
|---|---|---|---|---|
| 原始聊天记录 / 附件 | 仅仓库外 `<data_dir>` | **严禁** | **严禁** | **严禁** |
| 脱敏反馈 `feedback.jsonl` | 仅仓库外 `<data_dir>/rsi/` | **严禁** | **严禁**（HTTP/MCP 拒绝 + Host/Origin 校验） | 仅存结构特征与原因码，**连脱敏文本片段也不保存** |
| 私有评测集 `private_eval_cases.json` | 仅仓库外 `<data_dir>/rsi/` | **严禁** | **严禁** | 默认 `include_local_only=False` 跳过 |
| 实验账本 `experiments.jsonl` | 仅仓库外 `<data_dir>/rsi/` | **严禁** | 仅本机 CLI/审阅报告可见 | 仅含合成用例 ID、分数与 diff 统计 |
| 任务快照与远端任务接口 (`agent_snapshot` / `/api/tasks` / `/api/v1/tasks*`) | 内存响应（不落盘） | 不适用 | 脱敏 `detail`、不含 `rsi_feedback`、仅暴露通道允许动作 | `local_only=True`，新旧远端/移动列表、创建、详情、写回、缓存重放及 `409 Conflict` `current` 均脱敏 `title`/`detail`/`owner`/`deadline`（本机与普通任务原值不变），且**禁止外部 `handoff`** |

### 4.3 失败回退、熔断与基准治理

- **单轮瞬时回滚**：候选触发 `BLOCKED`/`REVERT`、评测异常或 Proposer 崩溃时，隔离 worktree 内立即执行 `git reset --hard HEAD && git clean -fd`，账本落盘失败原因与违规码供下轮蒸馏避坑。
- **三重熔断刹车**：
  - 连续拒绝熔断（默认 `max_consecutive_rejects=3`）；
  - 墙钟时长熔断（默认 `max_wall_seconds=1800`）；
  - 脏基线前置拦截（运行 `rsi run` 前检查 `base_ref` 是否包含完整 `rsi/` 冻结基线及工作区是否干净，避免静默跑在旧 `HEAD` 上）。
- **分支与合入回退**：
  - 零胜出运行自动删除临时 `rsi/*` 分支；有胜出则保留分支并生成 Markdown 审阅报告；
  - 绝不自动提交/推送/合入 `main`；人类审阅后以 `git merge --no-ff rsi/<branch>` 合入，必要时可单命令 `git revert -m 1 <merge_commit>` 无损回退。
- **冻结基准治理规则**：
  - 自动 RSI 循环（`rsi/*`）永久禁止修改任何冻结文件，包括 v1 守卫 `rsi/guardrails.py` 冻结集（`rsi/guardrails.py`、`rsi/frozen_eval.py`、`rsi/benchmarks/extraction_v1.json`、`tests/test_engineering_invariants.py`、`scripts/verify_gate.ps1`、`AGENTS.md`）与 `rsi/track_guardrails.py` 扩展冻结集（`rsi/track_guardrails.py`、`rsi/agent_eval.py`、`rsi/eval_v2.py`、`rsi/ui_eval.py`、`rsi/ui_probe.py`、`rsi/benchmarks/extraction_v2.json`、`rsi/benchmarks/agent_affinity_v1.json`、`rsi/__main__.py`、`rsi/loop.py`、`rsi/ledger.py`、`rsi/__init__.py`、`tests/smoke_beiyang.py`）；
  - 基准或裁决器升级只能通过**人工发起的新版本提交**并在 Neon 对抗复核与人类合入后生效，旧版本基准与 v1 守卫继续留存作永久防退化锚。

---

## 5. 角色职责与协同分工机制

| 角色 | 核心职责 | 权限与禁止事项 | 交付物 / 信号 |
|---|---|---|---|
| **人类用户（拍板者）** | 会话授权、待确认任务接纳/忽略、Agent 产物验收、交付与外部平台提交确认、审阅并合入 `rsi/*` 分支 | 拥有唯一终审权；日常正常使用即被动产生脱敏 RSI 纠错信号 | 真实脱敏纠错信号、合入审批 |
| **Gemini Neon（总设计师 / 对抗复核主控）** | 体系架构设计、冻结接口契约定义、并行工作包划分、Astra 产出两轮对抗审查（新增逻辑攻击 + 旧代码接缝攻击）、基准升级治理 | 本设计阶段不改实现代码、不私自提交或动用真实数据；复核阶段必须独立构造反例并重跑门禁 | `docs/RSI_SYSTEM_DESIGN.md`、对抗复核报告、合入放行意见 |
| **Astra xhigh（主执行者 / 后续 RSI Proposer）** | 按工作包文件归属边界并行实现代码与状态机/反例测试、实跑隔离门禁与无头烟测；在后续正式 RSI 循环中作为受控 Proposer 在独立 worktree 内提议优化 | 严禁越界修改他人工作包文件、严禁改动冻结基准 `extraction_v1.json`/`frozen_eval.py`、严禁清理或提交既有未提交代码、严禁触碰真实用户目录 | 各工作包代码与测试、门禁实测输出、自查清单 |
| **外部协作 Agent（MCP / Ego / Codex CLI）** | 通过 `agent_skill` + `snapshot` 理解语义与所有权，仅调用当前通道 `allowed_actions`（如 `propose_task`/`snooze`）或只读读取交接清单产出交付物 | 严禁绕过 `candidate` 直接建正式任务、严禁触碰 `local_only` 外部交接、遇 `409 Conflict` 立即退让并刷新快照 | 候选提案草稿、可验证 `outputs/` 产物 |

---

## 6. 本轮可执行分工方案（直接交付 Astra xhigh）

> **并行编排策略**：采用 **2 个波次（Wave 1 三路完全并行 + Wave 2 单路汇合验收）**。Wave 1 三个工作包的文件归属 **100% 互斥零重叠**，主控可直接同时派发给三个 Astra xhigh 实例（或在共享工作区无冲突并行执行）；Wave 1 全部通过各自单测后，进入 Wave 2 完成 `task_api.py` 信号接缝合流、多轨引擎整合与全量门禁实跑。

### 6.1 工作包总览与依赖拓扑

```mermaid
flowchart LR
    CONTRACT["前置冻结契约<br/>(本文档第 3 节)"]
    WP1["WP1 · P0<br/>Agent 协议修复与 MCP 亲和度"]
    WP2["WP2 · P0<br/>后端 v2 防饱和评测与反馈升级"]
    WP3["WP3 · P1<br/>生产前端语义化与实机 UI-RSI"]
    WP4["WP4 · P1<br/>信号接缝合流、多轨编排与隔离验收"]
    REVIEW["Neon 两轮对抗复核 + 门禁重跑"]

    CONTRACT --> WP1
    CONTRACT --> WP2
    CONTRACT --> WP3
    WP1 --> WP4
    WP2 --> WP4
    WP3 --> WP4
    WP4 --> REVIEW
```

### 6.2 各工作包详细规范

---

#### WP1（P0 · Wave 1 并行）：Agent 协议缺陷修复、Ego 所有权状态机与 MCP 亲和度评测

- **解决的问题**：一次性修复全部 3 个实测 Bug + 2 个源码隐藏 Bug，落地通道感知 `allowed_actions` 与统一 `@T<id>` 句柄解析，并建立 Agent 亲和度冻结基准。
- **独占文件归属**：
  - 修改 `bridge/agent_protocol.py`
  - 修改 `bridge/workbench_cli.py`（仅 `rpc()` 内 `snapshot`/`context`/`snooze` 参数校验与句柄解析）
  - 修改 `bridge/task_api.py`（**仅限 `/api/v1/agent/*` 路由块**，L88-L125 附近；严禁触碰 `write()` 其他区域）
  - 新建 `rsi/agent_eval.py`
  - 新建 `rsi/benchmarks/agent_affinity_v1.json`
  - 修改 `tests/test_agent_protocol.py`
- **关键实现要求**：
  1. `agent_snapshot()`：
     - 活跃任务过滤：排除 `task.finished`（`status=="done" and delivery_status!="pending" and not delivery_conflict(task)`）、`cancelled`、`ignored`；精确输出 `total_active`（仅活跃任务数）与 `total_done`（已结清数）；默认 `include_done=False` 仅返回活跃项。
     - 所有权状态机：`_active_handoff_map()` 拆分为活跃运行（`status IN ('queued','running')`）与已就绪桌面交接（`action=='desktop' and status=='waiting'`）；`task_ownership()` 严格按 2.1 节 6 态表输出 `(ownership, ownership_reason)`；确保 `handoffs.prepare()` 后的 `waiting` 状态报告为 `handoff_waiting` 而非 `agent_running`，`status == 'review'` 报告为 `human_review`（reason=`artifact_review`）。
     - `allowed_actions()`：引入 `surface`（`"mcp" | "http_local" | "http_remote"`）和 `local_only` 参数，严格按 2.1 节通道映射输出；MCP 下仅返回当前 MCP 工具真实可执行的动作，并附带 `human_actions` 与顶层 `global_actions`。`local_only=True` 任务绝不输出外部 `"handoff"`。
     - `group_summary`：正确映射 `today_group(task)` 中文返回值到 `overdue`/`today`/`upcoming`/`undated`，并在 item 上输出 `group_key`。
     - `resolve_task_ref(ref)`：支持 `@T<id>`、纯数字 ID、合法 UUID；MCP `context` 与 `snooze` 全部支持 `@T<id>` 与 UUID，非法输入抛 `ValueError`（不泄露内部栈）。
     - 同步更新 `agent_skill_guide()` 与 `agent_manifest()`，准确说明 `handoff_waiting`、`surface` 与 `@T<id>` 句柄用法。
  2. `rsi/agent_eval.py` + `rsi/benchmarks/agent_affinity_v1.json`：构建 100% 合成隔离评测器，按 2.1 节 4 维度输出 `EvalReport` 兼容结构（`total_score`, `passed_cases`, `total_cases`, `dimensions`, `failed_cases`）。
- **验收用例（须全部固化在 `tests/test_agent_protocol.py`）**：
  - `test_completed_tasks_excluded_from_total_active_and_counted_in_total_done`
  - `test_desktop_handoff_prepare_waiting_not_reported_as_agent_running`（区分 `handoffs.prepare()` -> `handoff_waiting` 与 CLI `queued`/`running` -> `agent_running`）
  - `test_review_status_maps_to_human_review_artifact_stage`
  - `test_mcp_allowed_actions_strictly_subset_of_mcp_tools`（逐条校验 snapshot 返回的 `allowed_actions` 均真实存在且可调用）
  - `test_mcp_context_and_snooze_accept_at_handle_and_reject_invalid_ref`
  - `test_local_only_task_blocks_handoff_in_allowed_actions_even_locally`
  - `test_group_summary_nonzero_for_overdue_today_upcoming_undated`
  - `test_remote_cannot_escalate_surface_to_http_local`
  - `test_agent_eval_baseline_and_regression_detection`（注入反例确认分数下降）
- **独立验证命令**：
  `python -m unittest tests.test_agent_protocol -v`

---

#### WP2（P0 · Wave 1 并行）：后端信息处理防饱和基准（v2）与全链路脱敏反馈升级

- **解决的问题**：打破 42/42 合成满分停滞，升级脱敏反馈收集与私有评测叠加器，不触碰冻结的 `extraction_v1.json` 与 `rsi/frozen_eval.py`。
- **独占文件归属**：
  - 修改 `bridge/rsi_feedback.py`
  - 新建 `rsi/benchmarks/extraction_v2.json`
  - 新建 `rsi/eval_v2.py`
  - 新建 `tests/test_rsi_feedback_and_v2.py`
- **关键实现要求**：
  1. `bridge/rsi_feedback.py`：
     - 扩展合法信号 `kind`（见 3.2 节），新增构造辅助函数供 WP4 轻量接入 `task_api.py`；
     - `record_signals()` 增加有界日志轮转上限（如 `MAX_LOG_LINES = 5000`），保留最新记录，防止长期运行无限膨胀；
     - `summarize()` 新增 `by_track` 与按 `signal_id` 去重后的 `deduped_signal_count`；
     - `export_private_eval_cases()` 保持 `local_only` 默认跳过、绝不保存原文红线，为 `deadline_corrected`/`title_corrected`/`candidate_ignored`/`artifact_rejected` 输出结构化特征供 `eval_v2` 消费。
  2. `rsi/benchmarks/extraction_v2.json` + `rsi/eval_v2.py`：
     - 保持 `rsi/frozen_eval.py` 和 `rsi/benchmarks/extraction_v1.json` **零修改**；
     - `extraction_v2.json` 设计 25~35 条 100% 合成高质量用例，覆盖 2.1 节 5 大维度（时间修订/模糊时刻、Prompt 注入/噪点、跨平台去重、编号清单与 `supplement_id`、LLM 调用预算）；**刻意包含当前后端尚未全过的真实难点用例**（或明确标定当前真实得分梯度，严禁为凑 100 分放水削弱用例！）；
     - `eval_v2.evaluate(repo_root, private_suite=None)` 同时调用 `frozen_eval.evaluate()` 获取 `v1_anchor`（验证 42/42 零退化）并运行 `v2` 套件及升级后的 `_eval_private_overlay`（真实检验低信号过滤、时间解析异常安全、特征漂移热区）。
- **验收用例（须全部固化在 `tests/test_rsi_feedback_and_v2.py`）**：
  - 新信号类型（`proposal_accepted`/`proposal_ignored`/`artifact_accepted`/`artifact_rejected`/`category_adopted`）的 PII 脱敏与 `local_only` 零文本留存反例测试；
  - `feedback.jsonl` 超过上限时自动截断且保留最新记录测试；
  - `extraction_v2` 确定性评测测试（同代码两次运行得分完全一致）及反例退化检测测试（破坏时间解析或去重后分数立降）；
  - 私有 overlay 对 `expect_extract` + `expect_noise_review` + `deadline_corrected` 的真实检查且绝不泄露 Canary 字符串测试；
  - 隐私与无静默宽泛 `except` AST 不变量测试。
- **独立验证命令**：
  `python -m unittest tests.test_rsi_feedback_and_v2 tests.test_rsi_system -v`

---

#### WP3（P1 · Wave 1 并行）：生产前端 Agent 语义化、Ego 接力条与实机 UI-RSI 评测

- **解决的问题**：将三轮 Demo 的有效成果真正落地到生产工作台 `bridge/workbench.html`，加固 `/api/v1/rsi` 本地路由守卫，并让 UI-RSI 直接对真实本地工作台打分。
- **独占文件归属**：
  - 新建 `bridge/tju/agent_surface.js`
  - 修改 `bridge/workbench.html`（最小侵入接入）
  - 修改 `bridge/tju/workbench.css`（样式追加，保证对比度 ≥ 4.5 与窄屏零溢出）
  - 修改 `bridge/mobile_todo_server.py`（在 `local` 白名单加入 `"/tju/agent_surface.js"`，并将 `_v1()` Host/Origin 防重绑定校验扩展覆盖 `["api", "v1", "rsi"]`）
  - 修改 `rsi/ui_eval.py`（保留旧 `score_telemetry()` 兼容，新增 `score_workbench_telemetry()`）
  - 新建 `rsi/ui_probe.py`（隔离 Playwright 真实工作台探针，100% 合成数据，不接触用户库）
  - 新建 `tests/test_ui_rsi_live.py`
- **关键实现要求**：
  1. `bridge/tju/agent_surface.js` + `bridge/workbench.html`：
     - 加载后通过真实 `GET /api/v1/agent/snapshot?surface=http_local` 同步状态，暴露 `window.__BEIYANG_SNAPSHOT__()`；
     - 在任务列表上方提供轻量可折叠「人机接力条」：展示 `待我拍板` / `AI 运行中` / `交接已就绪` / `待交付` 计数胶囊，点击可按 `ownership` 筛选，再次点击清除筛选；
     - 提供默认折叠的「AI 快照」按钮，展开显示只读脱敏 JSON（`version_seq`、`ownership_summary`、`rsi_feedback`），不泄露任何聊天正文；
     - `row(t)` 挂载 `data-by-ref="@T<id>"`、`data-by-ownership`、`data-by-revision`、`data-by-local-only`，主要操作按钮挂载 `data-by-action` 与非空 `aria-label`；
     - 当任务的快照标记 `local_only === true` 时，列表行显示「仅本地」标识，外部交接按钮置灰禁用（`disabled` + `title="仅本地来源禁止外部交接"`）；
     - 任何新控件严格遵守北洋蓝配色规范，确保 `tests/smoke_beiyang.py` 的对比度 ≥ 4.5 与原有交互断言 100% 不退化。
  2. `rsi/ui_eval.py` + `rsi/ui_probe.py`：
     - `score_workbench_telemetry(round_label, telemetry)` 面向生产工作台打分（AI 亲和度 35 + 布局卫生 25 + 交互完整性 25 + 视觉与隐私守卫 15 = 100）；
     - `ui_probe.run_probe()` 在 `tempfile.TemporaryDirectory` 启动真实 `create_mobile_server(local=True)`，造合成样本（覆盖 `candidate`、`review`、`handoff_waiting`、`done+pending`、`local_only`），在 1440×900 与 728×900 视口采集遥测并返回 `UiEvalScore`。
- **验收用例（须全部固化在 `tests/test_ui_rsi_live.py`）**：
  - `score_workbench_telemetry` 正反例评分测试（缺语义属性、匿名控件、窄屏溢出、`local_only` 未禁用交接、RSI 计数未增长均正确扣分）；
  - `/tju/agent_surface.js` 仅本地可访问、远端返回 404 测试；
  - `/api/v1/rsi/*` 拒绝恶意 Host / 跨站 Origin / 代理头的安全反例测试；
  - 隔离无头实测 `ui_probe.run_probe()`（若 Playwright 可用）端到端得分 ≥ 95 且 `errors == []`、`overflow_px <= 1`。
- **独立验证命令**：
  `python -m unittest tests.test_ui_rsi_live tests.test_mobile_todo_server -v`
  `python -m tests.smoke_beiyang`

---

#### WP4（P1 · Wave 2 串行汇合，依赖 WP1 + WP2 + WP3）：信号接缝合流、多轨 RSI 引擎与隔离演练验收

- **解决的问题**：将 WP1/WP2/WP3 汇流进统一的 RSI 守卫、账本、多轨循环与 CLI，补齐 `task_api.py` 3 处人机接力反馈埋点，并在隔离沙箱中完成首次端到端多轨演练与全量门禁验收。
- **独占文件归属**：
  - 修改 `bridge/task_api.py`（`write()` 中 3 处 `on_signal` 埋点：`candidate` 接纳/忽略区分 `import` AI 提案发射 `proposal_accepted`/`proposal_ignored`、`review` 验收发射 `artifact_accepted`/`artifact_rejected`、`category-suggestion` 采纳发射 `category_adopted`；以及 `_redact_remote` 对 `local_only` 任务统一脱敏 `title`/`detail`/`owner`/`deadline`，覆盖列表、详情、创建、写回、缓存重放与 `409 Conflict` `current`）
  - 新建 `rsi/track_guardrails.py`（**保留原 v1 守卫 `rsi/guardrails.py` 冻结零改动**；由 `track_guardrails.py` 扩展 `TARGET_PROFILES` 新增 `agent_protocol` 与 `frontend_ui`，并追加冻结自身、`rsi/agent_eval.py`、`rsi/eval_v2.py`、`rsi/ui_eval.py`、`rsi/ui_probe.py`、`rsi/benchmarks/extraction_v2.json`、`rsi/benchmarks/agent_affinity_v1.json`、`rsi/__main__.py`、`rsi/loop.py`、`rsi/ledger.py`、`rsi/__init__.py`、`tests/smoke_beiyang.py`）
  - 修改 `rsi/ledger.py`（升级 `decide_candidate` 支持跨轨 Pareto 与同分字典序裁决：同分优先降 LLM 调用，增耗强制回退，等调用时仅净删代码可保留；账本记录增加 `track` 与 `track_scores` 字段并向后兼容旧记录；本基线冻结后自动候选始终禁止修改）
  - 修改 `rsi/loop.py`（统一走 `track_guardrails`，支持多轨评测调度、`base_ref` 脏工作区/缺 `rsi/` 前置清晰报错、内置 `--proposer-mode noop` 沙箱演练）
  - 修改 `rsi/__main__.py`（扩展 `eval --track <extraction|agent_protocol|frontend_ui|all>`、`check`/`run` 支持新 profile 与 `--proposer-mode`）
  - 修改 `tests/test_rsi_system.py`（补充 3 处新反馈埋点端到端测试、多轨 Pareto 防跷跷板与同分增耗反例测试、远端 `local_only` 全字段脱敏测试、脏基线前置拦截测试、沙箱 `noop` 演练测试）
  - 修改 `.agents/skills/rsi-evolution/SKILL.md`（精简更新三轨命令、同分裁决规则与新冻结文件列表，遵循指令防膨胀原则）
- **验收用例**：
  - 端到端通过 `TaskAPI` 触发 `propose_task` -> 接纳/忽略、`actions.review` 通过/打回、`adopt_suggestion` 均准确写入 `<data_dir>/rsi/feedback.jsonl` 且遵守 `local_only` 与幂等不重记；
  - 跨轨 Pareto 反例测试：目标轨涨分但 `extraction_v1` 掉 1 题 -> 强制 `revert`；目标轨涨分但非目标轨（如 `agent_protocol`）掉分 -> 强制 `revert`；
  - `python -m rsi eval --track all --json` 返回三轨完整分数且 `extraction_v1 == 100.00`；
  - 独立临时沙箱仓库实跑多轨 `run_evolution_loop`（含 `keep`/`revert`/`blocked` 完整记录与 Markdown 报告生成），验证零修改原仓库 `HEAD`、零触碰正式用户目录。
- **全量门禁验证命令**（WP4 完成前必须全部实跑通过）：
  ```powershell
  powershell -ExecutionPolicy Bypass -File scripts\verify_gate.ps1
  python -m tests.smoke_beiyang
  powershell -ExecutionPolicy Bypass -File scripts\rsi_loop.ps1 eval --track all
  ```

---

## 7. 本轮范围边界 vs 后续持续运行边界

### 7.1 本轮（This Round）完整落地的范围
1. **全部 5 项 Agent 协议与 MCP 缺陷清零**（WP1）：`total_active`、`handoff_waiting`、通道感知 `allowed_actions`、`group_summary`、`@T<id>` 句柄，并配齐 `agent_affinity_v1` 冻结评测。
2. **打破 42/42 后端评测饱和并打通全链路脱敏反馈**（WP2 + WP4）：保留 `v1` 零退化底线，落地 `extraction_v2` 梯度基准、升级版私有 overlay、以及覆盖 AI 提案/产物验收/分类采纳的产品层反馈信号。
3. **生产前端真实接入 Agent 语义层与实机 UI-RSI**（WP3）：`bridge/workbench.html` + `bridge/tju/agent_surface.js` 落地语义钩子、人机接力状态条、只读 AI 快照抽屉、`local_only` 交接禁用守卫与 Playwright 实机探针。
4. **多轨 RSI 引擎整合与沙箱闭环实证**（WP4）：支持三轨 `eval`/`check`/`run`、跨轨 Pareto 裁决、脏基线前置守卫、并在独立临时沙箱跑通首次完整实验谱系验证与全量工程门禁。

### 7.2 后续运行边界（Post-Round Operational Boundaries，本轮明确不做）
1. **不自动提交/清理当前仓库既有未提交代码**：所有未提交代码与本轮新增改动，须待 Neon 完成两轮对抗复核且人类审阅确认后，由人类决定拆分提交与合入基线；**只有当基线已提交入 Git 后**，才对正式仓库运行 `scripts/rsi_loop.ps1 run --base HEAD`。
2. **不触碰真实用户微信/QQ/企微数据与真实运行目录**：真实消息采集、真实脱敏反馈积累、真实桌面端 Codex/Ego 焦点接力与外部平台提交验收，均属于后续用户本机日常使用与授权实机验收阶段。
3. **不开启后台无人值守定时自进化任务或额外付费 API 轮询**：RSI 实验循环始终按需手工触发（带预算与连续拒绝熔断），绝不在无人工审批的情况下自动合并到 `main`。
4. **不修改 T3 Code 设置、不发送任何聊天消息、不做自动发版/打包部署**。

---

## 8. 验收交接清单（Astra xhigh 交付 → Neon 双模型对抗复核）

Astra xhigh 交付每个工作包（及 WP4 最终汇合）时，须按以下清单回报：

1. **变更范围核对**：实际改动文件列表严格落在对应 WP 文件归属内，未修改任何冻结基准（`extraction_v1.json`、`rsi/frozen_eval.py`、`tests/test_engineering_invariants.py`、`scripts/verify_gate.ps1`、`AGENTS.md`），未清理既有未提交文件。
2. **两轮自检对抗记录**：
   - 第一轮（新增逻辑）：覆盖 `candidate`/`review`/`handoff_waiting`/`agent_running`/`done+pending`/`finished`/`cancelled`/`ignored` 全状态，及空句柄、非法 `@T`、越权字段、`local_only` 渗透。
   - 第二轮（旧代码接缝）：`local_version.seq` 刷新一致性、前后端 `ownership`/`local_only` 同构、`mobile_todo_server.py` 本地白名单与 Host/Origin 守卫、`smoke_beiyang.py` 对比度与旧流程零退化。
3. **实证输出（脱敏）**：
   - `scripts/verify_gate.ps1` 全量退出码与摘要表；
   - `python -m tests.smoke_beiyang` 通过摘要；
   - `scripts/rsi_loop.ps1 eval --track all` 三轨初始分数基线（明确标注 `extraction_v1` 42/42 与 `extraction_v2`/`agent_protocol`/`frontend_ui` 实测分）；
   - 如实注明「本轮均为隔离合成数据验收；真实用户数据源、桌面实机焦点接力与外部提交尚未验收」。
4. **Neon 复核签收动作**：主控收到 WP4 交付后，须由 Neon 独立审阅 diff、补构造接缝反例测试并亲自重跑全量门禁，全部通过后方可向用户呈报合入建议。
