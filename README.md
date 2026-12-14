# 北洋工作台 · Course Workbench 4.0

面向校园与科研场景的 **本地优先、只读安全** 任务与课程工作台：统一汇集 **微信 / QQ / 企业微信** 零散消息与 **天津大学教务 / 智慧树知到** 课程 DDL，自动聚合多条聊天与附件为结构化任务，提供 **桌面灵动微浮条专注倒计时**、**日常 Routine 打卡**、**自适应可读工作区** 与 **多 AI Agent 隔离快照交接**。

## 演示预览 · v4.0.0

<p align="center">
  <a href="https://github.com/BACKt2049/course-workbench/releases/download/v4.0.0/beiyang-workbench-v4.0.0-demo.mp4">
    <img src="assets/demo-preview.gif" alt="北洋工作台 v4.0.0 演示预览" width="900">
  </a>
</p>

<p align="center">
  <a href="https://github.com/BACKt2049/course-workbench/releases/download/v4.0.0/beiyang-workbench-v4.0.0-demo.mp4"><strong>▶ 观看 1080p 完整演示视频（72 秒 · MP4）</strong></a>
  &nbsp;·&nbsp;
  <a href="https://github.com/BACKt2049/course-workbench/releases/tag/v4.0.0"><strong>⬇ 下载 Windows v4.0.0 正式安装包</strong></a>
  &nbsp;·&nbsp;
  <a href="demo/make_demo_video.py">合成数据录制脚本</a>
</p>

> 演示全片在完全隔离环境中使用 100% 合成校园/科研数据实拍，不含任何个人隐私或真实聊天记录。

> ## 来源与致谢
>
> ### 继承自本仓库早期版本（`course-workbench`）的致谢
> - 本项目的产品构想、页面结构与界面布局、部分前端骨架与课程 / DDL 弹窗及提示文案改编自 **[qianhan-111/campus-workbench](https://github.com/qianhan-111/campus-workbench)**（「今天 · 校园课程工作台」）；
> - 个人管理应用思路参考了 **[qianhan-111/qianhan-app](https://github.com/qianhan-111/qianhan-app)**；
> - 微信流规划参考了 **[hicccc77/WeFlow](https://github.com/hicccc77/WeFlow)**。
>
> 感谢上述原项目提供的产品思路与前端实现。
>
> ### 4.0 架构演进、上游基座与设计参考
> - **[shisisishi/wechat-agent-bridge](https://github.com/shisisishi/wechat-agent-bridge)**（MIT License）：4.0 版本的上游核心代码基座（三端只读消息采集、SQLite 统一待办库、PySide6 桌面端、QQNT 纯 Python 解密与安全更新器）；
> - **[wechat-cli](https://github.com/zwl467135974/wechat-cli)** / **[wyler_admin/wechat-cli](https://gitee.com/wyler_admin/wechat-cli)**（MIT License，原许可证保留在 `third_party/wechat-cli/LICENSE`）：Windows PC 微信本地只读解码与回环服务组件，本仓收口只读路由并扩展富媒体 v5 协议；
> - **[freestylefly/WeChatBridge](https://github.com/freestylefly/WeChatBridge)**：微信转发 ZIP 中介对接 AI 工作流的理念启发；
> - **BeijingTaskTimer**：桌面紧凑置顶专注倒计时条与有序子任务分段计时的交互启发；
> - **「土豆姐（Tudoujie）」AI 工程工作流方法论**：第一性原理设计对齐、减法审计、属性与状态机测试、指令防膨胀与双模型对抗审查实践。
>
> 完整归属与第三方许可证清单见 [NOTICE.md](NOTICE.md) 与 [LICENSE](LICENSE)。

---

## 核心能力（4.0）

| 模块 | 能力摘要 |
| --- | --- |
| **三端只读消息聚合** | 微信（本地只读 `wechat-cli` v5 富媒体 + 安全 ZIP 导入）、QQ（只读本地库 / OneBot）、企业微信（只读库 / 投递）统一入库；**默认未授权，空名单零采集**，失败范围冻结水位防漏单。 |
| **三层多消息与附件聚合** | 15 分钟静默切批（保留上下文窗口）→ LLM 多消息 `message_ids` 聚合与同发件人附件/截图关联 → 跨天补充与防重（`supplement_id`），保护用户手改字段。 |
| **校园教务与智慧树融合** | 天津大学融合门户 / 智慧树知到课表、考试、作业与答案同步；**工作完成、成果验收、待交付、外部平台提交**四态分离，绝不自动替用户标记平台已提交。 |
| **专注倒计时与灵动微浮条** | 服务端权威计时引擎 + 有序子任务 + 自动截止倒计时；桌面提供极简置顶微浮条（`5m / 25m / 45m / 60m`、进度条、到期提示）与 Web 端全视图专注卡。 |
| **日常 Routine 打卡** | 支持每日 / 每周习惯打卡与自然语言快录（实时预览筹码），桌面浮条 `常` 按钮与 Web / 移动端统一联动，纳入每日提醒。 |
| **自适应可读工作区** | 按身份/课程、日期、任务名生成人类可读目录（附件保留原名、重名自动序号），支持三方哈希冲突保护（不覆盖手改稿）及兼容旧版 UUID 目录。 |
| **多 Agent 隔离快照交接** | 支持 Codex Desktop / Codex CLI / Claude Code / Antigravity / Cursor / VS Code / 本地文件夹 / 剪贴板 / 自定义命令；每次交接生成独立只读快照，**仅本地来源严禁传往外部目标**。 |
| **全周期提醒与稳定性自愈** | 覆盖截止、日程、待确认、待验收、待交付、来源异常 6 类事件（90 秒领取租约防漏发）；回环端口冲突回退、服务误杀自愈、SQLite WAL + 15s busy timeout、Web 退避重连与 7 套主题 WCAG AA 暗色护栏。 |
| **选盘安装、迁移与安全更新** | Windows 安装包免管理员权限、支持自由选盘与可选开机自启；`storage.json` 单指针收口三端数据，支持一键原子迁移至 D 盘（全量 SHA-256 校验、原目录冷备保留）、从备份恢复与 SHA-256 强校验安装版一键更新。 |

---

## 安全与隐私边界

本仓库仅包含**去敏感化后的程序源码、自动化测试与合成 Demo**，不包含任何聊天记录、解密数据库、密钥、`.env`、个人绝对路径或账号凭据。

- **只读红线**：绝不向微信 / QQ / 企业微信发送消息、不做 DLL 注入或模拟按键粘贴，绝不回写客户端原始数据库。
- **默认零采集**：首次运行不采集任何会话；只有用户显式加入白名单或明确授权全量采集后才读取消息。
- **数据仓外存放**：所有运行期数据库、配置、密钥、工作区和备份默认保存在用户本地数据目录（仓库外部）。
- **手机端最小权限**：局域网同步仅暴露已授权任务视图与打卡，禁止通过任务/附件/调试接口泄露原始聊天或触发外部 Agent 交接。

---

## 目录结构

```text
course-workbench/
├─ run.py                       # 统一 CLI / Web / 桌面启动入口
├─ launch_desktop.pyw           # Windows 无黑窗桌面启动入口
├─ bridge/                      # 核心后端、SQLite 任务引擎、计时/Routine/提醒/工作区/桌面与 Web UI
│  ├─ campus/                   # 天津大学教务与智慧树知到同步模块
│  └─ tju/                      # 零构建现代 Web 工作台前端资源
├─ qq_todo/                     # QQ 只读采集与纯 Python SQLCipher 4 解密模块
├─ wecom_todo/                  # 企业微信只读采集与回调网关
├─ third_party/wechat-cli/      # 微信 4.x 本地只读解码服务源码（MIT，不含 decrypted / .env / node_modules）
├─ packaging/windows/           # PyInstaller + Inno Setup Windows 打包脚本
├─ scripts/verify_gate.ps1      # 一键完全隔离的工程验收门禁脚本
├─ demo/                        # 合成数据可读工作区与 Agent 交接演示
├─ tests/                       # 400+ 项自动化回归、属性状态机、静默边界与无头浏览器冒烟测试
└─ .agents/                     # 跨会话工程工作流约束与审查 Runbook
```

---

## 快速开始（源码运行）

环境要求：**Python 3.11+**（推荐 3.12）、**Node.js 20+**（仅构建 `third_party/wechat-cli` 时需要）。

```powershell
# 1. 创建隔离虚拟环境并安装 Python 依赖
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 2. （可选，使用本地微信只读读取时）编译 wechat-cli
Push-Location third_party\wechat-cli
npm ci
npm run build
Pop-Location

# 3. 启动桌面工作台与专注浮窗（或使用 --web 仅启动本地 Web 工作台）
.\.venv\Scripts\python.exe run.py --desktop
# 或：.\.venv\Scripts\python.exe run.py --web
```

常用本机辅助命令：

```powershell
# 查看脱敏后的本机组件可见性检测
.\.venv\Scripts\python.exe run.py --detect

# 运行合成数据可读工作区与多 Agent 交接演示（使用临时隔离目录，不碰用户数据）
.\.venv\Scripts\python.exe demo\demo_readable_workspace_bridge.py
```

---

## 一键隔离验收门禁与打包

所有测试均强制隔离 `USERPROFILE` / `APPDATA` / `WECHAT_BRIDGE_DATA_DIR` / `QQ_TODO_HOME` / `WECOM_TODO_HOME` 与 `QT_QPA_PLATFORM=offscreen`，绝不触碰正式用户数据目录：

```powershell
# 快速门禁（静态检查 + Ruff + Vitest + 工程不变量 + Demo + 脱敏检测）
powershell -ExecutionPolicy Bypass -File scripts\verify_gate.ps1 -Quick

# 完整门禁（含全部 Python 单元测试、属性状态机与静默边界测试）
powershell -ExecutionPolicy Bypass -File scripts\verify_gate.ps1
```

Windows 安装包构建（需本机 `.venv` 已安装 PyInstaller / Inno Setup）：

```powershell
powershell -ExecutionPolicy Bypass -File packaging\windows\build.ps1
```

---

## 许可协议

本项目采用 **MIT License** 开源，详见 [LICENSE](LICENSE)；第三方组件许可证与上游致谢详见 [NOTICE.md](NOTICE.md)。
