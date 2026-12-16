# 🤖 其他电脑上的 AI Agent 一键部署与定制提示词大全

> **换了一台新电脑？或者朋友想装同款？**
> 不必一步步手敲命令！只要目标 Windows 电脑上装了 **Claude Code / Cursor / Codex / Antigravity / Windsurf / Cline / OpenClaw** 中任意一款 AI 编程助手，直接**复制下面任意一整段提示词粘贴发给它**，Agent 就会自动帮你克隆仓库、建虚拟环境、探测微信/QQ/企微/Ollama、跑通验收测试并拉起桌面工作台！

[English Agent Prompts](AGENT_DEPLOY_PROMPTS.en.md) · [📖 纯手动保姆级部署指引](MANUAL_SETUP_GUIDE.md) · [返回首页 README](../README.md)

---

## 快速选择你要哪一条提示词

| 场景 | 直接跳到 |
| :--- | :--- |
| 🌟 **新手首选：在另一台 Windows 电脑全自动从零部署** | [Prompt 1：万能全自动一键部署提示词](#prompt-1万能全自动一键部署提示词推荐首选) |
| 🏢 **实习生 / 打工人办公电脑：零管理员权限安全用企微** | [Prompt 2：纯企业微信零管理员安全部署提示词](#prompt-2纯企业微信wecom零管理员安全部署提示词实习生职场电脑专用) |
| 🔗 **团队管理员 / 自建企业：配齐官方加密回调 + 内网穿透** | [Prompt 3：企业微信官方回调网关 + 内网穿透全自动配置提示词](#prompt-3企业微信官方回调网关--内网穿透全自动配置提示词管理员自建企业专用) |
| 🧩 **重度用户：微信 + QQ + 企业微信三端融合全开** | [Prompt 4：微信 + QQ + 企业微信三端融合工作台全开提示词](#prompt-4微信--qq--企业微信三端融合工作台全开提示词) |
| 🔌 **把微信消息与待办接进另一台电脑的 MCP 客户端** | [Prompt 5：MCP 工具直连提示词](#prompt-5mcp-工具直连提示词) |
| 🛠️ **部署报错一键排障，或让 AI 帮你 DIY 第 7 套专属皮肤** | [Prompt 6：排障自愈 & 换肤 DIY 二次开发提示词](#prompt-6排障自愈--换肤-diy-二次开发提示词) |

---

## Prompt 1：万能全自动一键部署提示词（推荐首选）

> 适配 **Claude Code / Cursor / Codex / Antigravity / Windsurf / Cline / OpenClaw**。把下面整段代码块原样发给另一台电脑的 AI Agent 即可：

```text
请在这台 Windows 电脑上帮我全自动部署并验证开源项目 wechat-agent-bridge（微信 + QQ + 企业微信三端融合本地待办工作台）。请严格按以下 8 步执行，每步如实汇报结果，遇到环境缺失先明确提示我，不要跳过关键校验：

1. 【环境检查】检查当前系统版本、Python（需 3.10+）、Git、pip，以及是否安装了 Node.js（仅微信本地解码需要）和 Ollama。
2. 【拉取代码】在合适的目录（默认当前工作区或 %USERPROFILE%\Apps\wechat-agent-bridge）执行：
   git clone https://github.com/BACKt2049/course-workbench.git
   进入仓库目录后先阅读根目录的 AGENTS.md 与 README.md，严格遵守项目的只读安全规范。
3. 【隔离安装依赖】创建独立虚拟环境 `.venv` 并安装 `requirements.txt`（PySide6、Pillow、pywin32、cryptography 等）；如果后面需要启用微信 4.x 本地解码且已装 Node.js，再编译 `third_party\wechat-cli`（`npm install && npm run build`）。
4. 【只读环境探测】运行 `.venv\Scripts\python.exe run.py --detect`，仅以只读方式检测本机是否安装了 PC 微信 4.x、PC QQNT、企业微信（WXWork）以及本地 Ollama 模型列表。严禁尝试登录任何账号、严禁注入进程或修改聊天客户端原文件。
5. 【向我确认 2 个简短问题】基于探测结果，只问我两个问题并等我回复：
   (a) 本机希望启用哪些聊天来源？（微信 / QQ / 企业微信 / 三端融合）
   (b) AI 提炼引擎选哪一种？（免费纯本地 Ollama 如 qwen2.5:7b / DeepSeek 官方 API / 其他 OpenAI 兼容 API）
6. 【安全配置】根据我的回答写入对应配置（严格保持只读模式、绝不开启任何发消息逻辑、绝不把 API Key 写入 Git 追踪文件或明文打印到日志）。如选 Ollama 且尚未拉取模型，帮我执行 `ollama pull qwen2.5:7b` 并验证 `http://127.0.0.1:11434/api/tags`。
7. 【冒烟测试】设置 `$env:QT_QPA_PLATFORM="offscreen"`，运行 `.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py" -v`（如本机装了 `pytest` 也可跑 `pytest -q`）确认核心自动化测试全部通过。
8. 【启动与交付】按我选择的模式启动桌面工作台与置顶小浮窗（例如 `python run.py --app hybrid --mode both`），并给我一份简短清单：安装路径、已启用平台、AI 后端状态、下次双击哪个 `.bat` 启动，以及如何一键检查更新。
```

---

## Prompt 2：纯企业微信（WeCom）零管理员安全部署提示词（实习生/职场电脑专用）

> 适合公司配发电脑、实习生、没有企业微信管理员权限的场景。明确禁止内存注入与进程 Hook，全程合规只读：

```text
请在这台办公 Windows 电脑上帮我部署 wechat-agent-bridge 的「纯企业微信（WeCom）零管理员合规模式」，我不是企业管理员，请严格遵守企业安全与合规边界：

1. 【合规红线】
   - 严禁对 WXWork.exe 做任何内存读取、DLL 注入、进程 Hook 或逆向破解。
   - 严禁修改、锁定或覆盖公司企业微信目录下的任何原始数据库文件。
   - 优先使用以下合规只读通道：剪贴板粘贴提纯（一键粘贴企微群通知）、导出文件拖拽目录（wecom_drop），或在征得我同意后再按需开启只读 UIA 桌面文本快照（uia_enabled 默认保持 false）。
2. 【部署与安装】
   - 克隆 `https://github.com/BACKt2049/course-workbench.git`（若已存在则先 `git pull`），阅读 `AGENTS.md`。
   - 创建 `.venv` 并安装 `requirements.txt`（纯企微模式无需安装 Node.js 或编译 wechat-cli）。
3. 【配置 AI 与企微只读来源】
   - 询问我使用本地 Ollama 还是 DeepSeek / 公司允许的 OpenAI 兼容 API，并配置到 `~/.wechat-agent-bridge/auto_worker.json`。
   - 配置 `~/.wechat_agent_bridge/wecom_config.json` 为无管理员只读模式（`source_mode` 设为 `"drop"` 或 `"auto"`，`uia_enabled: false`），并确认 `~/.wechat_agent_bridge/wecom_drop` 目录已创建。
4. 【端到端真实样本验收】
   - 在 `~/.wechat_agent_bridge/wecom_drop` 中放入一条虚拟测试通知文件（例如：`项目评审群` / `张工` / `请于本周五 18:00 前提交接口联调文档`），验证 `WeComMessageSource` 能正确解析并带有 `wecom` 来源标识，验收完成后清理该测试文件。
   - 运行企微相关单元测试 `.venv\Scripts\python.exe -m unittest discover -s tests -p "test_wecom_*.py" -v` 确认全部通过。
5. 【启动独立企微工作台】
   - 启动 `.venv\Scripts\python.exe run.py --app wecom --mode both`（默认「企微靛蓝」`wecom-indigo` 主题），并告诉我日常如何点「粘贴/导入企微消息提纯」直接复制企微群通知提纯，或把导出文件丢进 `~/.wechat_agent_bridge/wecom_drop` 自动提取待办。
```

---

## Prompt 3：企业微信官方回调网关 + 内网穿透全自动配置提示词（管理员/自建企业专用）

> 适合团队负责人、开发者或自建测试企业用户，全自动打通 `WXBizMsgCrypt` 加密回调与公网 HTTPS 隧道：

```text
请帮我在这台 Windows 电脑上配置 wechat-agent-bridge 的「企业微信官方只读回调网关 + 公网 HTTPS 内网穿透」，打通企微群/应用通知自动实时入库：

1. 【准备仓库与环境】
   - 如尚未安装，克隆 `https://github.com/BACKt2049/course-workbench.git`，创建 `.venv` 并安装 `requirements.txt`。
   - 阅读 `AGENTS.md` 与 `wecom_todo/config.py`、`wecom_todo/wecom_callback.py`，确认最新的配置字段与端口参数。
2. 【收集回调凭据（安全不落库）】
   - 引导我输入企业微信管理后台中的 `CorpID`、`Token`、`EncodingAESKey`（43位），并自动生成一个强随机 `webhook_secret`。
   - 写入本机 `~/.wechat_agent_bridge/wecom_config.json`（确认不在 Git 仓库中提交，日志输出时对密钥脱敏）。
3. 【启动本地只读回调网关】
   - 通过 `.venv\Scripts\python.exe run.py --wecom-callback --wecom-port 18796`（或双击 `启动_企微回调只读网关.bat`）启动本地服务。
   - 调用 `http://127.0.0.1:18796/health` 验证服务已就绪。
4. 【配置公网 HTTPS 隧道】
   - 检查本机是否安装 `cloudflared`（如未安装，提示或用 `winget install Cloudflare.cloudflared` 安装），启动 `cloudflared tunnel --url http://127.0.0.1:18796`（或按我要求使用 Tailscale Funnel / frp）。
   - 拿到公网 HTTPS 域名后，先请求 `https://<域名>/health` 确认外网可达。
5. 【端到端双通道联调验收】
   - 发送一条模拟 JSON Webhook 到 `POST http://127.0.0.1:18796/wecom/webhook`（带 `X-WeCom-Secret` 请求头），验证成功写入 `~/.wechat_agent_bridge/wecom_inbox.db` 并能在 `WeComMessageSource` 中读出；验证后清除测试数据。
   - 运行 `.venv\Scripts\python.exe -m unittest -v tests/test_wecom_crypto.py tests/test_wecom_callback.py` 验证官方 `WXBizMsgCrypt` 加解密与 `echostr` 校验全绿。
6. 【给我最终填入后台的 URL】
   - 清晰输出要填到企业微信管理后台「设置 API 接收 → URL」里的完整地址：`https://<域名>/wecom/callback`，并等我点击保存后帮我确认后台回调日志是否验签通过。
```

---

## Prompt 4：微信 + QQ + 企业微信三端融合工作台全开提示词

> 适合同时需要盯微信群、QQ 群和企业微信通知的用户，一次配齐三端统一工作台：

```text
请帮我在这台 Windows 电脑上完整部署 wechat-agent-bridge v3.1 的「微信 + QQ + 企业微信三端融合工作台」：

1. 克隆或更新 `https://github.com/BACKt2049/course-workbench.git`，阅读 `AGENTS.md`，使用 `.venv` 安装 `requirements.txt`。
2. 运行 `.venv\Scripts\python.exe run.py --detect` 自动盘点本机已安装的：
   - PC 微信 4.x（如存在且本机有 Node.js 18+，编译 `third_party\wechat-cli`）
   - PC QQNT `nt_msg.db` 或本机只读 OneBot 11（`127.0.0.1:3000`）
   - 企业微信（WXWork 本地目录 / 官方回调 / 导出拖拽目录）
   - 本地 Ollama 服务与模型
3. 向我汇报三端各自检测到什么，并一次性确认：
   - AI 引擎选择（本地 Ollama 或 DeepSeek / 自定义 OpenAI 兼容 API）
   - QQ 走本地只读库还是只读 OneBot
   - 企微走官方回调网关、导出目录还是零管理员粘贴模式
4. 写入 `~/.wechat-agent-bridge/auto_worker.json`、`~/.wechat-agent-bridge/hybrid_sources.json` 和 `~/.wechat_agent_bridge/wecom_config.json`，确保任一平台离线时其余平台依然正常同步。
5. 在 `$env:QT_QPA_PLATFORM="offscreen"` 下运行完整测试套件 `.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py" -v`，确认零失败。
6. 启动三端融合工作台与置顶小浮窗（`.venv\Scripts\python.exe run.py --app hybrid --mode both`），并告诉我如何在顶部切换「全部 / 微信 / QQ / 企微 / 手动」来源筛选与 6 套高定皮肤（含「企鹅星蓝」与「企微靛蓝」）。
```

---

## Prompt 5：MCP 工具直连提示词

> 让另一台电脑上的 **Claude Code / Codex / Antigravity / Cursor** 直接通过 MCP 协议只读检索本地微信记录、查看统计与协同整理待办：

```text
请帮我在这台 Windows 电脑上为本机 AI 客户端配置 wechat-agent-bridge 内置的只读 MCP Server：

1. 定位或克隆 `https://github.com/BACKt2049/course-workbench.git`，先阅读 `AGENTS.md` 与 `run.py`。
2. 检查 Node.js 18+ 是否已安装；如 `third_party\wechat-cli` 尚未构建，执行 `npm install && npm run build`。
3. 运行 `python run.py --detect` 查看本机已识别的 AI 客户端（Claude / Codex / Antigravity）与 MCP 注册状态。
4. 询问我要注册到哪几个客户端（`claude` / `codex` / `antigravity` / `all`），然后执行：
   `python run.py --setup-mcp <目标>`
5. 再次运行 `python run.py --detect` 确认状态变为 `INSTALLED`，并告诉我如何重启对应客户端使其加载这 14 个本地只读微信 MCP 工具（以及后续想卸载时如何用 `python run.py --remove-mcp <目标>` 干净移除）。
```

---

## Prompt 6：排障自愈 & 换肤 DIY 二次开发提示词

### 6A：部署报错一键自愈排障

```text
我在运行 wechat-agent-bridge 时遇到了下面的问题，请你直接在当前仓库里帮我定位根因、修复并回归验证（不要修改我的微信/QQ/企微原始聊天库，不要打印或泄露我的 API Key / Token）：

【我遇到的现象或报错日志】：
（在这里粘贴完整报错信息或现象描述）

请按以下顺序处理：
1. 先阅读 `AGENTS.md`，运行 `python run.py --detect` 和对应模块的最小复现命令，确认是环境依赖、端口冲突、配置字段还是代码逻辑问题。
2. 给出清晰的根因说明与最小改动修复方案；如涉及配置文件，先备份再改。
3. 修复后运行 `$env:QT_QPA_PLATFORM="offscreen"; python -m unittest discover -s tests -p "test_*.py" -v` 验证全部测试通过，并告诉我如何复测确认问题已解决。
```

### 6B：让 AI 帮你 DIY 第 7 套专属桌面主题皮肤

```text
请帮我给本地的 wechat-agent-bridge 定制并新增第 7 套同步主题皮肤，让桌面工作台、置顶小浮窗和边缘悬浮球三者实时联动换肤！

【我想要的视觉风格】：
（例如：「抹茶拿铁浅绿护眼风」/「樱花粉雾」/「终端黑客琥珀橙」/「苹果极简银灰」）

请按以下要求开发与验证：
1. 阅读 `AGENTS.md` 与 `bridge/desktop_todo_app.py` 中的 `THEME_OPTIONS` 和 `_THEME_PALETTES` 结构，保持原有 6 套皮肤（黑曜翡翠 / 瓷白晨雾 / 极光赛博 / 暖纸自习 / 企鹅星蓝 / 企微靛蓝）完全不变。
2. 新增我的第 7 套主题色板，确保文字与背景具备足够对比度、暗色/浅色状态徽章清晰易读、桌面端/浮窗/悬浮球三形态配色协调。
3. 在 `tests/test_desktop_todo_app.py` 中补充新主题的加载与样式渲染测试。
4. 在 `$env:QT_QPA_PLATFORM="offscreen"` 下运行 `python -m unittest -v tests/test_desktop_todo_app.py` 确认全绿，然后拉起窗口让我体验新皮肤！
```

---

## Prompt 7：macOS（Apple Silicon M1–M4 / Intel）一键部署提示词

> 适用于在 Mac 电脑上通过 **Claude Code / Cursor / Codex / Antigravity / Windsurf / Cline** 部署本项目的桌面待办工作台与手动/回调导入：

```text
请在这台 macOS（Apple Silicon / Intel）电脑上帮我自动部署开源项目 `wechat-agent-bridge`（v3.1.1+ 跨平台本地 AI 待办工作台），按以下步骤执行：

1. 检查 macOS 架构（arm64 / x86_64）、`python3`（需 3.10+）、`git` 以及本机是否安装 Ollama（`/opt/homebrew/bin/ollama` 或 `/Applications/Ollama.app`）。
2. 克隆 `https://github.com/BACKt2049/course-workbench.git` 到当前目录或 `~/Apps/wechat-agent-bridge`，阅读 `AGENTS.md` 与 `README.md`。
3. 创建虚拟环境 `python3 -m venv .venv` 并安装 `requirements.txt`（`pywin32` 已自动按平台跳过，仅安装跨平台 wheel）。
4. 运行 `.venv/bin/python3 run.py --detect` 检查环境；再询问我选本地免费 Ollama（如 `qwen2.5:7b`）还是 DeepSeek / OpenAI 兼容 API，并写入 `~/.wechat-agent-bridge/auto_worker.json`（绝不提交或回显密钥）。
5. 为 `启动_macOS桌面待办工作台.command` 与 `启动_macOS企微回调只读网关.command` 添加可执行权限（`chmod +x *.command`），并运行 `QT_QPA_PLATFORM=offscreen .venv/bin/python3 -m unittest -v tests/test_macos_compat.py` 确认全绿。
6. 启动 `.venv/bin/python3 run.py --app hybrid --mode both`，并告诉我如何在工作台顶部用「粘贴/导入聊天提纯」把 Mac 微信/QQ/企微群消息一键变成结构化待办。
```
