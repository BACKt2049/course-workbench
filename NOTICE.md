# Third-Party Notices & Attributions

本仓库（`BACKt2049/course-workbench` · 北洋工作台 4.0）在演进过程中承接、集成了以下开源项目，并借鉴了多个社区项目与工程方法论的设计思路。在此集中列出许可证信息与致谢说明。

## 1. 继承自本仓库早期版本（`course-workbench`）的来源与致谢

- **[qianhan-111/campus-workbench](https://github.com/qianhan-111/campus-workbench)**（「今天 · 校园课程工作台」）
  - 产品构想、页面结构与界面布局、早期校园前端骨架及课程 / DDL 弹窗与提示文案改编来源。
- **[qianhan-111/qianhan-app](https://github.com/qianhan-111/qianhan-app)**
  - 早期个人管理应用思路参考。
- **[hicccc77/WeFlow](https://github.com/hicccc77/WeFlow)**
  - 早期规划阶段参考的微信流生态项目。

## 2. 上游代码基座与内置第三方组件

- **[shisisishi/wechat-agent-bridge](https://github.com/shisisishi/wechat-agent-bridge)**（MIT License）
  - 版权声明：`Copyright (c) 2026 shisisishi`（详见根目录 `LICENSE`）。
  - 贡献范围：三端（微信 / QQ / 企微）只读消息采集底座、SQLite 统一待办库、PySide6 桌面端与浮窗体系、QQNT 纯 Python SQLCipher 4 解密及 GitHub 安全更新器基座。本仓库 4.0 在此基础上继续完成了校园教务融合、全周期提醒引擎、三层多消息与附件聚合、自适应工作区、Routine 打卡、专注倒计时引擎及稳定性自愈重构。
- **[wechat-cli](https://github.com/zwl467135974/wechat-cli)**（GitHub 镜像 / 原项目 **[wyler_admin/wechat-cli](https://gitee.com/wyler_admin/wechat-cli)**，MIT License）
  - 完整许可证文本保留于 `third_party/wechat-cli/LICENSE`。
  - 贡献范围：Windows PC 微信 4.x 本地只读数据库解码与回环服务（`third_party/wechat-cli/`）；本仓库在其之上收口只读路由并扩展富媒体 v5 协议。

## 3. 设计启发与工程实践参考

- **[freestylefly/WeChatBridge](https://github.com/freestylefly/WeChatBridge)**
  - 借鉴其将微信转发聊天与 ZIP 归档作为中介对接 AI 工作流的设计理念，落地于 `bridge/wechat_import.py` 的富媒体解析与安全 ZIP 流式导入引擎。
- **BeijingTaskTimer**
  - 借鉴其轻量置顶微浮条、实时倒计时与有序子任务分段计时交互，落地于 `bridge/timer_engine.py` 与 `bridge/focus_panel.py`。
- **「土豆姐（Tudoujie）」AI 工程工作流方法论**
  - 借鉴第一性原理先对齐再动工、代码减法审计、属性测试与状态机不变量、指令防膨胀及双模型对抗审查实践，固化于 `.agents/rules/engineering-workflow.md`、`.agents/skills/tudoujie-workflow/SKILL.md` 及 `tests/test_engineering_invariants.py`。
- **官方参考文档**
  - [Codex 桌面深链与参数](https://learn.chatgpt.com/docs/app/commands)、[Codex CLI 参考](https://learn.chatgpt.com/docs/cli/reference)、[Codex MCP 接入](https://learn.chatgpt.com/docs/extend/mcp?surface=cli)、[GitHub Releases API](https://docs.github.com/en/rest/releases/releases)。

## 4. Python / Node.js 运行时开源依赖

核心依赖声明见根目录 `requirements.txt` 及 `third_party/wechat-cli/package.json`（包括 PySide6 / Qt、Playwright、cryptography、TypeScript、Vitest 等），各自归属其原许可证与版权方。
