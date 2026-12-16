# 📖 保姆级手动部署与使用指引（v3.1 · 微信 + QQ + 企业微信三端融合）

> **适合人群**：不使用 AI 编程工具、希望在自己的 Windows 电脑上按步骤手动安装并跑通 **微信 / QQ / 企业微信** 待办工作台的普通用户。
> 如果你电脑上已经装了 **Claude Code / Cursor / Codex / Antigravity / Windsurf / Cline / OpenClaw**，也可以直接复制 [AI Agent 一键部署提示词大全](AGENT_DEPLOY_PROMPTS.md)，让 AI 帮你全自动配好！

[English Manual Guide](MANUAL_SETUP_GUIDE.en.md) · [🤖 其他电脑 AI Agent 一键部署提示词](AGENT_DEPLOY_PROMPTS.md) · [返回首页 README](../README.md)

---

## 目录

- [第 1 步：5 分钟环境准备](#第-1-步5-分钟环境准备)
- [第 2 步：配置 AI 大模型（免费本地 或 云端 API）](#第-2-步配置-ai-大模型免费本地-或-云端-api)
- [第 3 步：按需接入聊天平台（可单开，也可三端全开）](#第-3-步按需接入聊天平台可单开也可三端全开)
  - [3.1 微信（WeChat 4.x）手动接入](#31-微信wechat-4x手动接入)
  - [3.2 QQ（QQNT）手动接入（路线 A 本地直读 vs 路线 B OneBot）](#32-qqqqnt手动接入路线-a-本地直读-vs-路线-b-onebot)
  - [3.3 企业微信（WeCom / WXWork）手动接入（3 条路线任选）](#33-企业微信wecom--wxwork手动接入3-条路线任选)
  - [3.4 三端融合模式（微信 + QQ + 企业微信）](#34-三端融合模式微信--qq--企业微信)
- [第 4 步：日常高频用法](#第-4-步日常高频用法)
- [第 5 步：常见问题与排障对照表（FAQ）](#第-5-步常见问题与排障对照表faq)

---

## 第 1 步：5 分钟环境准备

### 1.1 系统与基础软件

| 组件 | 要求 | 说明 |
| :--- | :--- | :--- |
| **操作系统** | Windows 10 / 11（64 位）或 macOS 12+（Apple Silicon / Intel） | Windows 支持全特性；macOS 支持完整桌面工作台、6 套皮肤、置顶浮窗、微信/QQ/企微手动粘贴与文件导入、Ollama/云端 AI、企微回调网关与 `wecom_drop` |
| **Python** | **3.10 或更高版本** | 前往 [python.org/downloads](https://www.python.org/downloads/windows/) 安装，**安装界面第一页务必勾选 `Add python.exe to PATH`** |
| **Node.js**（仅微信服务模式需要） | **18 或更高版本** | 仅启用「微信 4.x 本地只读解码」时需要；如果只用 **QQ** 或 **企业微信**，可以不装 Node.js |
| **Git**（推荐） | 任意新版 | 用于 `git clone` 与 Git 通道一键更新；不装 Git 也可直接下载 GitHub Release ZIP |

安装完 Python 后，按 `Win + X` 打开 **终端（PowerShell）**，输入下面命令确认环境正常：

```powershell
python --version
pip --version
```

**预期输出示例**：

```text
Python 3.12.x
pip 24.x from ...
```

### 1.2 下载项目代码（二选一）

- **方式 A：Git 克隆（推荐，后续一键更新最丝滑）**
  ```powershell
  git clone https://github.com/shisisishi/wechat-agent-bridge.git
  cd wechat-agent-bridge
  ```
- **方式 B：直接下载 Release ZIP（无需安装 Git）**
  1. 打开 [GitHub Releases](https://github.com/shisisishi/wechat-agent-bridge/releases)，下载最新版压缩包（如 `wechat-agent-bridge-v3.1.0.zip`）。
  2. 解压到一个不含中文空格干扰的固定目录，例如 `C:\Users\<你的用户名>\Apps\wechat-agent-bridge`。
  3. 在解压后的文件夹空白处右键 → **在终端中打开**。

### 1.3 安装 Python 依赖（推荐独立虚拟环境）

在项目根目录的 PowerShell 中执行：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

> **提示**：如果 PowerShell 提示「在此系统上禁止运行脚本」，可以先执行一次 `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`，或者直接跳过激活命令，改用 `.\.venv\Scripts\python.exe -m pip install -r requirements.txt`。
>
> 如果不想用虚拟环境，也可以直接运行全局 `pip install -r requirements.txt`（仓库根目录的 `.bat` 启动脚本会自动优先识别 `.venv` 虚拟环境，不存在时回退系统 Python）。

**预期结果**：成功安装 `PySide6`、`Pillow`、`pywin32`、`cryptography`，全程**不需要安装 Visual Studio C++ 编译器**。

### 1.4 一键环境体检

运行内置自检命令，查看当前电脑已检测到的微信、QQ、企业微信与本机 AI 工具状态：

```powershell
python run.py --detect
```

看到版本号与各平台检测摘要即说明基础环境完全就绪！

---

## 第 2 步：配置 AI 大模型（免费本地 或 云端 API）

待办提炼引擎支持在桌面软件 **「同步与 AI」** 设置页里可视化切换，也支持直接编辑配置文件 `~/.wechat-agent-bridge/auto_worker.json`（完整路径：`C:\Users\<你的用户名>\.wechat-agent-bridge\auto_worker.json`）。

### 方案 A：纯本地免费 Ollama（推荐 · 零费用、聊天 100% 不出本机）

适合电脑有 16GB 以上内存（有独显更快，纯核显/CPU 也能跑）的同学和职场用户：

1. 前往 [ollama.com](https://ollama.com/) 下载并安装 Windows 版 Ollama。
2. 在 PowerShell 拉取一个中文理解优秀的轻量模型（二选一）：
   ```powershell
   ollama pull qwen2.5:7b
   # 或使用更强的推理/指令模型：
   # ollama pull qwen3:8b
   ```
3. 验证 Ollama 本地服务已运行：
   ```powershell
   curl.exe http://127.0.0.1:11434/api/tags
   ```
   返回包含模型名称的 JSON 即正常。
4. 软件默认后端就是 `ollama`（`http://127.0.0.1:11434`，模型 `qwen2.5:7b`），每次巡检提炼完成后 **30 秒自动释放显存**（`keep_alive: "30s"`），不长期占显卡。

对应的 `~/.wechat-agent-bridge/auto_worker.json` 示例：

```json
{
  "enabled": true,
  "backend": "ollama",
  "ollama_url": "http://127.0.0.1:11434",
  "model": "qwen2.5:7b",
  "keep_alive": "30s",
  "interval_minutes": 60,
  "quiet_hours_start": 23,
  "quiet_hours_end": 6
}
```

### 方案 B：DeepSeek / 通义千问 / 任意 OpenAI 兼容 API（轻薄本首选）

适合没有独显、希望秒级出结果的轻薄本或办公电脑。日常只发送本地去噪过滤后的少量新消息摘要，费用极低。

- **方法 1（推荐 · 软件界面配置）**：打开桌面端 → 切到 **「同步与 AI」** 标签 → 后端选择 **DeepSeek 官方 API**（或 **自定义 OpenAI 兼容 API**）→ 粘贴 API Key → 点击 **「获取模型」**，从服务商实际返回的列表中选择模型 → 点击 **「测试连接」** → 显示绿色延迟后保存启用。模型名称不能手动填写；DeepSeek 官方 Base URL 为 `https://api.deepseek.com`（官方文档不使用 `/v1`）。
- **方法 2（手动编辑 `~/.wechat-agent-bridge/auto_worker.json`）**：

**DeepSeek 官方 API 示例**：

```json
{
  "enabled": true,
  "backend": "deepseek",
  "deepseek_url": "https://api.deepseek.com",
  "deepseek_model": "deepseek-flash",
  "deepseek_api_key": "你的_DeepSeek_API_Key",
  "interval_minutes": 30,
  "quiet_hours_start": 23,
  "quiet_hours_end": 6
}
```

> 也可以不把密钥写入 JSON，直接设置系统环境变量 `DEEPSEEK_API_KEY`，程序会自动读取。

**通义千问 / 硅基流动 / Kimi / LM Studio 等 OpenAI 兼容 API 示例**：

```json
{
  "enabled": true,
  "backend": "openai_compatible",
  "api_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
  "api_model": "qwen-plus",
  "api_key": "你的_API_Key"
}
```

> 如使用本机 **LM Studio / vLLM**，将 `backend` 设为 `"local_openai"`、`api_base_url` 设为 `"http://127.0.0.1:1234/v1"` 即可，无需 API Key。

---

## 第 3 步：按需接入聊天平台（可单开，也可三端全开）

本项目所有聊天接入均坚持 **严格只读、不登第三方协议、零发消息接口**。你可以按实际需要只配 1 个平台，也可以微信 + QQ + 企业微信三端融合！

### 3.1 微信（WeChat 4.x）手动接入

Windows 安装包内置只读查询组件与只读解密组件（不包含完整 wechat-cli HTTP 服务）。默认不读取微信进程内存；只有主动选择「自动读取并解密 · 随包微信只读组件（推荐）」时，才会只读扫描微信进程内存取得数据库密钥，并在工作台私有缓存生成只读解密副本，不注入、不 Hook、不写回原库。已解密的明文 SQLite 快照模式收在配置向导的高级模式中。

**方式 A　内置微信导出导入（零配置，推荐安装包用户）**

在本机工作台打开「设置与来源 → 来源与规则」，点击「导入微信导出记录」。选择已获授权的 ZIP、TXT 或 Markdown（.md）文件，单次上传最多 16 MB。可选身份，点击「导入并查看」打开任务。批量导入时展开路径选项，选择「递归扫描导出目录」。重复内容会跳过，导入不会开启自动采集。

**方式 B　连接本机只读 wechat-cli 服务**

准备已获授权、可读取的已解密数据库副本。另行安装 Node.js，配置并启动仅监听本机回环地址的 `wechat-cli` 服务。需要工作台定位服务时，将 `WECHAT_CLI_DIR` 指向包含 `dist/index.js` 的目录并重启。打开「来源与规则 → 微信」，根据连接提示检查服务和账号，再勾选会话并保存采集范围。默认不采集，空名单读取零条，切换账号后需重新确认。

源码用户可在项目根目录构建服务并检查组件。自检仅报告本机组件和服务状态，不验证消息权限。

```powershell
cd third_party\wechat-cli
npm ci
npm run build
cd ..\..
python run.py --detect
```

---

### 3.2 QQ（QQNT）手动接入（路线 A 本地直读 vs 路线 B OneBot）

QQ 模块支持两种纯只读路线，在桌面端 **「同步与 AI」** 或 `~/.wechat-agent-bridge/hybrid_sources.json` 中切换 `qq_source_mode`（`auto` / `local_db` / `onebot`）：

#### 路线 A：本地 `nt_msg.db` 纯 Python SQLCipher 4 只读（无需额外机器人）

1. 确认本机已安装新版 **PC QQ（QQNT）**，数据库位于：
   `C:\Users\<你的用户名>\Documents\Tencent Files\<你的QQ号>\nt_qq\nt_db\nt_msg.db`（或明文镜像 `nt_msg_plain.db`）。
2. 运行 `python run.py --detect`，查看 `[QQ]` 行是否自动发现数据库路径。
3. 如使用加密 `nt_msg.db`，在软件设置页或 `hybrid_sources.json` 中填入 `qq_db_path` 与 `qq_db_key`（如已是明文 `nt_msg_plain.db`，密钥留空即可）。
4. 独立 QQ 模式双击 **`启动_QQ待办软件与浮窗.bat`**（或命令行 `python run.py --app qq --mode both`）。

#### 路线 B：本机 OneBot 11 / NapCat 只读 HTTP API

1. 如果你本机已经跑着只读 OneBot 11 / NapCat HTTP 服务（默认 `http://127.0.0.1:3000`）：
2. 在设置页或 `hybrid_sources.json` 中设置：
   - `qq_source_mode`: `"onebot"`
   - `qq_onebot_url`: `"http://127.0.0.1:3000"`
   - `qq_onebot_token`: 你的访问令牌（如未设则留空）
3. 本项目**仅调用只读拉取接口**（`get_login_info`、`get_group_list`、`get_group_msg_history`），代码库中彻底移除了任何发消息接口。

---

### 3.3 企业微信（WeCom / WXWork）手动接入（3 条路线任选）

企业微信在不同使用场景下权限差异很大，v3.1 专门准备了 **3 条清晰分离的合规只读路线**，按你的身份直接对号入座：

| 路线 | 适合谁 | 需要企业管理员权限？ | 实时性 | 配置难度 |
| :--- | :--- | :---: | :--- | :--- |
| **路线 A：官方回调 / Webhook 只读网关**（推荐） | 团队负责人、个人自建企业、有应用管理权限的开发者 | 是（或个人免费建 1 个测试企业） | **秒级实时自动入库** | 中等（约 5 分钟） |
| **路线 B：本地目录 / 导出拖拽只读** | 想离线导入企微聊天记录或本地镜像的用户 | **不需要** | 丢入文件后自动提炼 | 极简（1 分钟） |
| **路线 C：零管理员剪贴板粘贴 / 可选只读 UIA** | **公司打工人、实习生、受控办公电脑** | **完全不需要** | 一键粘贴即刻提纯 | **零配置（10 秒上手）** |

#### 路线 A（推荐）：企业微信官方回调网关 + JSON Webhook

> 遵循企业微信官方开放接口规范，使用标准 `WXBizMsgCrypt`（SHA1 签名校验 + AES-256-CBC 解密），仅接收并入库到本地 SQLite，绝不主动群发消息。

**第 1 步：获取回调凭据**
1. 登录 [企业微信管理后台](https://work.weixin.qq.com/) → **应用管理** → 创建或打开一个自建应用（个人也可以免费注册一个企业用于个人效率管理）。
2. 在 **我的企业** 页面复制 **企业 ID（`CorpID`）**。
3. 在自建应用详情页找到 **接收消息** → 点击 **设置 API 接收**，点击随机生成并记下 **`Token`** 和 **`EncodingAESKey`**（43 位字母数字）。此时先不要点「保存」，等本地网关与公网 HTTPS 隧道就绪后再点保存校验！

**第 2 步：填写 `~/.wechat_agent_bridge/wecom_config.json`**
创建或编辑 `C:\Users\<你的用户名>\.wechat_agent_bridge\wecom_config.json`（也可用环境变量 `WECOM_TODO_HOME` 自定义目录，或通过 `WECOM_CORP_ID` / `WECOM_TOKEN` / `WECOM_ENCODING_AES_KEY` / `WECOM_WEBHOOK_SECRET` 环境变量注入）：

```json
{
  "source_mode": "callback",
  "callback_host": "127.0.0.1",
  "callback_port": 18796,
  "callback_path": "/wecom/callback",
  "webhook_json_path": "/wecom/webhook",
  "corp_id": "你的_CorpID",
  "token": "你的_Callback_Token",
  "encoding_aes_key": "你的_43位_EncodingAESKey",
  "webhook_secret": "自定义一段用于JSON转发校验的密钥"
}
```

**第 3 步：启动本地企微回调只读网关**
直接双击项目根目录的 **`启动_企微回调只读网关.bat`**，或在终端运行（支持 `--wecom-host` / `--wecom-port` / `--wecom-mode`，也支持位置别名 `python run.py wecom-gateway`）：

```powershell
python run.py --wecom-callback --wecom-port 18796
```

新开一个终端测试健康检查接口：

```powershell
curl.exe http://127.0.0.1:18796/health
```

**预期输出**：返回 `"ok": true` 与当前收件箱消息统计 JSON。

**第 4 步：暴露公网 HTTPS 回调地址（三选一）**
企业微信要求回调 URL 为可访问的 HTTPS 地址，推荐使用免费内网穿透工具：
- **Cloudflare Tunnel（最快零注册体验）**：
  ```powershell
  winget install Cloudflare.cloudflared
  cloudflared tunnel --url http://127.0.0.1:18796
  ```
  复制终端输出的 `https://xxxx.trycloudflare.com`（固定域名可配置 Named Tunnel）。
- **Tailscale Funnel**：`tailscale funnel 18796`
- **自建 frp**：将公网 HTTPS 域名反向代理到 `127.0.0.1:18796`。

**第 5 步：完成企微后台验证**
回到企业微信管理后台 **设置 API 接收**，在 URL 栏填入：
`https://<你的公网域名>/wecom/callback`
点击 **保存**。网关会自动完成 `GET /wecom/callback` 签名校验与 `echostr` 解密回传，后台提示「保存成功」后，发给应用或回调群的通知即会实时落入本地收件箱！

**附：JSON Webhook 快速测试（适合 n8n / 转发机器人 / 本地联调）**
如果你不想配 XML 加密回调，也可以直接向 `POST /wecom/webhook` 推送 JSON 消息（带可选 `X-WeCom-Secret` 请求头）：

```powershell
curl.exe -X POST "http://127.0.0.1:18796/wecom/webhook" `
  -H "Content-Type: application/json" `
  -H "X-WeCom-Secret: 自定义一段用于JSON转发校验的密钥" `
  -d "{\"chat_name\":\"产品研发组\",\"sender\":\"张经理\",\"content\":\"请各位在周五18:00前提交接口联调文档并更新风险清单\"}"
```

返回 `200 OK` 后，待办工作台下次同步或点击「立即同步」就会自动提炼出带 `企微` 徽章的待办！

---

#### 路线 B：本地目录发现 / 导出文件拖拽只读

无需管理员权限，也无需开启网络端口：

1. **自动发现本机企微目录**：程序会自动只读扫描 `C:\Users\<你的用户名>\Documents\WXWork\<uid>\Data`（绝不修改原文件，读取已解密镜像时采用只读快照模式）。
2. **拖拽导出目录（`~/.wechat_agent_bridge/wecom_drop/`）**：将企业微信导出的聊天记录文件（支持 `.txt`、`.json`、`.jsonl`、`.csv` 或明文 `.db`）直接复制或拖进 `C:\Users\<你的用户名>\.wechat_agent_bridge\wecom_drop\` 目录。
   - `.txt` 支持常见企微导出格式，例如：
     ```text
     李工 2026-12-06 10:30:00
     @所有人 下周二上午 10:00 评审 Q4 架构方案，请提前把 PPT 放到共享目录
     ```
3. 启动独立企微模式（双击 **`启动_企业微信待办软件与浮窗.bat`**）或三端融合模式，点击同步即可自动解析去重并交由 AI 提炼待办。

---

#### 路线 C（零管理员权限 · 打工人 / 实习生免折腾）

完全不需要企业管理员权限，也不触碰公司客户端数据库，**零合规风险**：

1. 直接双击 **`启动_企业微信待办软件与浮窗.bat`**（或三端融合模式 **`启动_三端混合待办_微信QQ企微.bat`**）。
2. 在企业微信电脑端选中群通知消息 → 按 `Ctrl + C` 复制。
3. 切回待办工作台，点击顶部 **「粘贴/导入企微消息提纯」** 快捷按钮（或置顶小浮窗里的 **「企微粘贴」**），把多行企微聊天记录贴入弹窗，AI（断网时自动降级规则提取）会立即将其提纯成带截止时间和 `企微` 徽章的结构化待办！
4. **进阶可选**：如需自动读取当前屏幕上可见的企微聊天窗口文本，可在 `~/.wechat_agent_bridge/wecom_config.json` 中手动将 `"uia_enabled": true` 打开只读 Windows UIA 窗口快照（默认关闭，仅读取界面文本，零点击、零注入）。

---

### 3.4 三端融合模式（微信 + QQ + 企业微信）

如果你同时混迹微信群、QQ 群和企业微信工作群，直接启用 **三端融合工作台**！任意某个平台当前未开启或离线时，其余平台照常稳定同步、互不阻塞：

- **双击启动**：项目根目录 **`启动_三端混合待办_微信QQ企微.bat`**
- **命令行启动**：
  ```powershell
  python run.py --app hybrid --mode both
  ```
- **单平台独立启动**：
  - 纯微信：`python run.py --app wechat --mode both`
  - 纯 QQ：`启动_QQ待办软件与浮窗.bat` 或 `python run.py --app qq --mode both`
  - 纯企业微信：`启动_企业微信待办软件与浮窗.bat` 或 `python run.py --app wecom --mode both`

---

## 第 4 步：日常高频用法

1. **6 套高定同步换肤**：在主工作台顶部或设置页一键切换 **黑曜翡翠 / 瓷白晨雾 / 极光赛博 / 暖纸自习 / 企鹅星蓝 / 企微靛蓝**，主窗口、置顶浮窗、边缘悬浮球实时联动换肤。
2. **多来源一键筛选**：顶部来源筛选条支持在 **全部 / 微信 / QQ / 企微 / 手动** 之间瞬切，每条待办带专属平台彩色徽章，一眼分清工作任务与校园/私人事务。
3. **常驻置顶小浮窗 & 边缘悬浮球**：
   - 小浮窗支持 8 方向自由拖拽缩放、3 档快捷尺寸、`Ctrl + 滚轮 / + / - / 0` 缩放字体，并自动记住屏幕位置。
   - 学习、开会或全屏演示时可一键折叠成 **边缘悬浮球**（`--mode pill`），不遮挡屏幕内容。
4. **智能提前预警**：解析到明确截止日期的任务会自动按类型提前 **7 天（项目/竞赛/报告）** 或 **3 天（考试/评审/报名）** 置顶预警。
5. **手机端 HTTPS 在线同步**：双击 **`启动_手机在线同步.bat`**，在隔离端口 `5201` 上启动手机端 PWA 清单并通过 Cloudflare Tunnel 生成带访问令牌的安全链接，**仅同步待办清单表，不暴露任何聊天数据库**。
6. **内置 GitHub 一键安全更新**：
   - 软件启动会自动静默检查是否有新版本。
   - 随时双击 **`检查更新并一键更新.bat`**（或执行 `python run.py --update`），同时兼容 Git Clone 与 Release ZIP 安装，更新前自动备份并严格保护 `.env`、`*.db` 本地数据库与 `~/.wechat-agent-bridge/` 个人配置。
7. **两级分类、内置 AI 归类与置顶**：在「设置与来源 → 分类管理」创建一级/二级分类。同步产生的新任务会由当前激活的 AI 模型自动尝试归类：优先归入已有的二级分类，高置信度直接写入；分类树为空或没有合适分类时，AI 会根据任务内容和来源消息生成「一级 / 二级」新分类建议，采用时自动创建分类并归入该任务；拿不准或新分类建议进入「AI 待确认」，不会硬填；你可以打开任意任务手动改一级/二级分类或采用建议，人工确认后该任务分类即锁定，AI 后续不会覆盖。桌面悬浮窗和主窗口都提供分类筛选、分类标签、分类管理与 AI 待确认列表。AI 分类会发送任务标题、简要要求、来源会话名、分类名称及最多 8 条来源消息摘要（每条截断）给当前模型；如果使用云端模型，这些内容会发送给该服务商，不会发送完整聊天库。分类不改变身份、来源或工作区。任务详情和列表上的置顶按钮可把重要事项固定在各列表最前。

---

## 第 5 步：常见问题与排障对照表（FAQ）

| 常见现象 | 原因定位 | 解决步骤 |
| :--- | :--- | :--- |
| 终端提示 `'python' 不是内部或外部命令` | 安装 Python 时未勾选 `Add python.exe to PATH` | 重新运行 Python 安装包选 **Modify**，勾选 `Add Python to environment variables`，重启终端再试 |
| 双击 `.bat` 窗口一闪而退 | 未安装依赖、Python 不在 `PATH`，或使用了其他名称的虚拟环境 | 打开 PowerShell 手动运行 `.\.venv\Scripts\python.exe run.py --app hybrid --mode both`（或 `python run.py ...`）查看报错；`.bat` 默认优先使用 `.venv`，其余自定义虚拟环境请先激活再运行 |
| 提示端口被占用（`5200` / `5201` / `18796`） | 已有旧实例或其他程序占用了该端口 | 执行 `netstat -ano \| findstr 18796` 查占用进程，或通过 `--wecom-port 18798` 更换端口 |
| Ollama 提示「连接被拒绝（11434）」或模型不存在 | Ollama 桌面服务未启动，或未拉取配置的模型 | 先启动 Ollama 应用，再执行 `ollama pull qwen2.5:7b`；在「同步与 AI」页点「测试连接」确认 |
| DeepSeek / 云端 API 提示 `401` 或超时 | API Key 填错、余额不足或系统代理异常 | 检查 Key 是否含多余空格；DeepSeek 官方 Base URL 应为 `https://api.deepseek.com`；点击「获取模型」选择模型后再「测试连接」查看精确诊断 |
| 企业微信后台保存回调 URL 提示 `echostr` 校验失败 | 1. 网关未启动或内网穿透地址填错<br>2. `Token` / `EncodingAESKey` / `CorpID` 与后台不一致<br>3. URL 漏写了 `/wecom/callback` 路径 | 1. 先浏览器访问 `https://<域名>/health` 确认公网能通<br>2. 逐字核对 `wecom_config.json` 与企微后台三项参数<br>3. 确认企微后台填写的是完整路径 `https://<域名>/wecom/callback` |
| 找不到微信 `xwechat_files` 或 QQ `nt_msg.db` | 客户端更改过默认文件保存盘符（如放到了 `D:\` 或 `E:\`） | 打开微信/QQ「设置 → 文件管理」查看实际存储路径，在软件设置页或配置文件中手动填入该目录 |
| 换新电脑如何迁移历史待办与配置？ | 待办与配置统一保存在用户目录下 | 将旧电脑的 `C:\Users\<旧用户名>\.wechat-agent-bridge\`（统一待办库与 AI/融合配置）、`.wechat_agent_bridge\`（企微配置/收件箱/导出目录）以及独立 QQ 模式的 `.qq-todo-studio\` 复制到新电脑对应用户目录即可无缝恢复 |

---

> 遇到文档未覆盖的问题？欢迎加入 [QQ 交流群](../README.md#-qq-交流群) 或在 [GitHub Issues](https://github.com/shisisishi/wechat-agent-bridge/issues) 反馈，或者直接把报错贴给 [排障自愈 AI 提示词](AGENT_DEPLOY_PROMPTS.md#prompt-6排障自愈--换肤-diy-二次开发提示词) 让 Agent 帮你一键排查！
