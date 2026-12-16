# 📖 Manual Setup & Usage Guide (v3.1 · WeChat + QQ + WeCom 3-in-1)

> **Who this guide is for**: Everyday Windows users who prefer setting up and running the **WeChat / QQ / WeCom (Enterprise WeChat)** To-Do Desktop Studio manually step by step — no AI coding agent required.
> If you use **Claude Code / Cursor / Codex / Antigravity / Windsurf / Cline / OpenClaw**, you can copy one ready-made prompt from the [AI Agent Deployment Prompts Guide](AGENT_DEPLOY_PROMPTS.en.md) and let your agent configure everything automatically.

[中文保姆级手册](MANUAL_SETUP_GUIDE.md) · [🤖 Cross-PC AI Agent Deploy Prompts](AGENT_DEPLOY_PROMPTS.en.md) · [Back to README](../README.en.md)

---

## Table of Contents

- [Step 1: 5-Minute Environment Setup](#step-1-5-minute-environment-setup)
- [Step 2: Configure Your AI Backend (Free Local Ollama or Cloud API)](#step-2-configure-your-ai-backend-free-local-ollama-or-cloud-api)
- [Step 3: Connect Chat Platforms (Use One or All Three Together)](#step-3-connect-chat-platforms-use-one-or-all-three-together)
  - [3.1 WeChat (PC WeChat 4.x)](#31-wechat-pc-wechat-4x)
  - [3.2 QQ (PC QQNT — Local DB vs. Read-Only OneBot)](#32-qq-pc-qqnt--local-db-vs-read-only-onebot)
  - [3.3 WeCom / Enterprise WeChat (3 Clear Read-Only Pathways)](#33-wecom--enterprise-wechat-3-clear-read-only-pathways)
  - [3.4 3-in-1 Hybrid Mode (WeChat + QQ + WeCom)](#34-3-in-1-hybrid-mode-wechat--qq--wecom)
- [Step 4: Everyday Power Features](#step-4-everyday-power-features)
- [Step 5: Troubleshooting & FAQ](#step-5-troubleshooting--faq)

---

## Step 1: 5-Minute Environment Setup

### 1.1 System Requirements

| Requirement | Version / Details | Notes |
| :--- | :--- | :--- |
| **OS** | Windows 10 / 11 (64-bit) or macOS 12+ (Apple Silicon & Intel) | Windows supports all features; macOS supports the full Desktop Studio, 6 themes, floating widget, manual paste/file import (WeChat/QQ/WeCom), Ollama/Cloud AI, WeCom callback gateway & `wecom_drop` |
| **Python** | **3.10+** | Download from [python.org/downloads](https://www.python.org/downloads/windows/) and **check `Add python.exe to PATH`** on the first installer screen |
| **Node.js** *(WeChat mode only)* | **18+** | Required only for the bundled WeChat 4.x local decoder; optional if you only use **QQ** or **WeCom** |
| **Git** *(recommended)* | Latest | Enables `git clone` and fast-forward one-click updates; Release ZIP also works without Git |

Open **PowerShell** (`Win + X` → Terminal) and verify Python:

```powershell
python --version
pip --version
```

**Expected output**:

```text
Python 3.12.x
pip 24.x from ...
```

### 1.2 Download the Repository

- **Option A: Git Clone (recommended)**
  ```powershell
  git clone https://github.com/shisisishi/wechat-agent-bridge.git
  cd wechat-agent-bridge
  ```
- **Option B: GitHub Release ZIP (no Git needed)**
  1. Download the latest archive from [GitHub Releases](https://github.com/shisisishi/wechat-agent-bridge/releases).
  2. Extract it to a clean folder such as `C:\Users\<YourUsername>\Apps\wechat-agent-bridge`.
  3. Right-click inside the folder → **Open in Terminal**.

### 1.3 Install Python Dependencies

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

> **Note**: If PowerShell blocks script execution, run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once, or install directly via `.\.venv\Scripts\python.exe -m pip install -r requirements.txt`.
> No C/C++ compiler is required on Windows — `PySide6`, `Pillow`, `pywin32`, and `cryptography` all install cleanly from wheels.

### 1.4 Run the Environment Health Check

```powershell
python run.py --detect
```

You should see the app version along with auto-detected status for WeChat 4.x, QQNT databases, WeCom paths, MCP configs, and local AI tools.

---

## Step 2: Configure Your AI Backend (Free Local Ollama or Cloud API)

You can switch AI providers visually inside the **Sync & AI** tab of the desktop studio, or edit `C:\Users\<YourUsername>\.wechat-agent-bridge\auto_worker.json` directly.

### Option A: 100% Free Local Ollama (Zero Cost · Zero Data Leaves Your PC)

1. Install Windows [Ollama](https://ollama.com/).
2. Pull a fast, capable local model:
   ```powershell
   ollama pull qwen2.5:7b
   # Or: ollama pull qwen3:8b
   ```
3. Confirm the local Ollama server is listening:
   ```powershell
   curl.exe http://127.0.0.1:11434/api/tags
   ```
4. `ollama` is enabled by default (`http://127.0.0.1:11434`, `qwen2.5:7b`, `keep_alive: "30s"` so VRAM is released automatically right after each sync cycle).

Sample `~/.wechat-agent-bridge/auto_worker.json`:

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

### Option B: DeepSeek / Qwen / OpenAI-Compatible API (Best for Ultrabooks)

Only pre-filtered incremental message digests are sent to your configured API.

**DeepSeek Official API** (`~/.wechat-agent-bridge/auto_worker.json`):

```json
{
  "enabled": true,
  "backend": "deepseek",
  "deepseek_url": "https://api.deepseek.com",
  "deepseek_model": "deepseek-flash",
  "deepseek_api_key": "YOUR_DEEPSEEK_API_KEY",
  "interval_minutes": 30,
  "quiet_hours_start": 23,
  "quiet_hours_end": 6
}
```

> You can also leave `deepseek_api_key` empty and set the `DEEPSEEK_API_KEY` environment variable instead.

**Custom OpenAI-Compatible API (DashScope / SiliconFlow / OpenAI / Moonshot)**:

```json
{
  "enabled": true,
  "backend": "openai_compatible",
  "api_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
  "api_model": "qwen-plus",
  "api_key": "YOUR_API_KEY"
}
```

> For local **LM Studio / vLLM**, set `"backend": "local_openai"` and `"api_base_url": "http://127.0.0.1:1234/v1"` (API key optional).

---

## Step 3: Connect Chat Platforms (Use One or All Three Together)

Every integration is **strictly read-only**: zero third-party account logins, zero DLL injection, and zero unsolicited message-sending endpoints.

### 3.1 WeChat (PC WeChat 4.x)

1. Ensure PC WeChat 4.x is installed and has local data under `C:\Users\<YourUsername>\Documents\xwechat_files\`.
2. Build the bundled local read-only decoder once (requires Node.js 18+):
   ```powershell
   cd third_party\wechat-cli
   npm install
   npm run build
   cd ..\..
   ```
3. Run `python run.py --detect` and confirm `WeChat DB dir` and `wechat-cli bundled: built=True`.
4. Launch WeChat-only mode via `python run.py --app wechat --mode both`, or double-click **`启动_桌面待办软件与浮窗.bat`**.

---

### 3.2 QQ (PC QQNT — Local DB vs. Read-Only OneBot)

Configure `qq_source_mode` (`auto` | `local_db` | `onebot`) in the **Sync & AI** tab or `~/.wechat-agent-bridge/hybrid_sources.json`:

- **Path A — Local `nt_msg.db` Pure-Python SQLCipher 4 Read-Only**:
  - Reads `C:\Users\<YourUsername>\Documents\Tencent Files\<UIN>\nt_qq\nt_db\nt_msg.db` (or plaintext `nt_msg_plain.db`) directly in pure Python with zero C compiler.
  - Provide `qq_db_path` and `qq_db_key` (leave key empty for plaintext mirrors).
- **Path B — Local Read-Only OneBot 11 / NapCat**:
  - Point `qq_onebot_url` to your local `http://127.0.0.1:3000` service (and optional `qq_onebot_token`).
  - Only read-only history/group fetch endpoints are called; no message-sending APIs exist.
- Launch standalone QQ Studio by double-clicking **`启动_QQ待办软件与浮窗.bat`** (`python run.py --app qq --mode both`).

---

### 3.3 WeCom / Enterprise WeChat (3 Clear Read-Only Pathways)

Choose the pathway that matches your workplace permissions:

| Pathway | Best For | Admin Rights Needed? | Latency | Setup Time |
| :--- | :--- | :---: | :--- | :--- |
| **Path A: Official Callback / JSON Webhook Gateway** *(Recommended)* | Team leads, self-hosted orgs, or personal test orgs | Yes | **Real-time** | ~5 min |
| **Path B: Local Data Dir & Export Drop Folder** | Offline chat exports & local decrypted mirrors | **No** | Automatic on sync | ~1 min |
| **Path C: Zero-Admin Clipboard Paste / Optional Read-Only UIA** | **Employees, interns, managed work PCs** | **No** | Instant on paste | **10 sec** |

#### Path A (Recommended): Official WeCom Callback Gateway + JSON Webhook

1. In the [WeCom Admin Console](https://work.weixin.qq.com/), create or open a custom app, copy your **`CorpID`**, then open **Receive Messages → Set API Callback** to generate **`Token`** and **`EncodingAESKey`** (43 chars). Keep this tab open until step 4.
2. Save `C:\Users\<YourUsername>\.wechat_agent_bridge\wecom_config.json` (overridable via `WECOM_TODO_HOME` or `WECOM_*` environment variables):
   ```json
   {
     "source_mode": "callback",
     "callback_host": "127.0.0.1",
     "callback_port": 18796,
     "callback_path": "/wecom/callback",
     "webhook_json_path": "/wecom/webhook",
     "corp_id": "YOUR_CORP_ID",
     "token": "YOUR_CALLBACK_TOKEN",
     "encoding_aes_key": "YOUR_43_CHAR_ENCODING_AES_KEY",
     "webhook_secret": "YOUR_OPTIONAL_WEBHOOK_SECRET"
   }
   ```
3. Start the local read-only callback gateway by double-clicking **`启动_企微回调只读网关.bat`** (or `python run.py --wecom-callback --wecom-port 18796`, also supports `--wecom-host`, `--wecom-mode`, and positional alias `python run.py wecom-gateway`). Verify health:
   ```powershell
   curl.exe http://127.0.0.1:18796/health
   ```
4. Expose an HTTPS callback URL using **Cloudflare Tunnel** (`cloudflared tunnel --url http://127.0.0.1:18796`), **Tailscale Funnel**, or **frp**.
5. Paste `https://<your-https-domain>/wecom/callback` into the WeCom Admin Console and click **Save**. The gateway validates the SHA1 signature and decrypts `echostr` using standard `WXBizMsgCrypt`.

**Quick JSON Webhook Test (n8n / forwarders / local verification)**:

```powershell
curl.exe -X POST "http://127.0.0.1:18796/wecom/webhook" `
  -H "Content-Type: application/json" `
  -H "X-WeCom-Secret: YOUR_OPTIONAL_WEBHOOK_SECRET" `
  -d "{\"chat_name\":\"Backend Team\",\"sender\":\"Alex\",\"content\":\"Please submit the API spec by Friday 18:00\"}"
```

#### Path B: Local Data Discovery & Export Drop Folder

- Automatically scans `C:\Users\<YourUsername>\Documents\WXWork\<uid>\Data` strictly read-only without modifying live files.
- Drop exported WeCom chat logs (`.txt`, `.json`, `.jsonl`, `.csv`, or plaintext `.db`) into `C:\Users\<YourUsername>\.wechat_agent_bridge\wecom_drop\`; the worker parses and deduplicates them automatically on sync.

#### Path C: Zero-Admin Compliance Mode (Employees & Interns)

- Requires **zero corporate admin privileges** and never touches company client databases.
- Launch **`启动_企业微信待办软件与浮窗.bat`** (or 3-in-1 hybrid mode), copy any WeCom group notice with `Ctrl + C`, and click **「粘贴/导入企微消息提纯」** in the Desktop Studio (or **「企微粘贴」** on the Floating Widget) to distill structured deadlines with the `WeCom` badge immediately.
- Optional: set `"uia_enabled": true` in `~/.wechat_agent_bridge/wecom_config.json` to enable strictly read-only Windows UI Automation text capture from visible `WXWork.exe` windows (disabled by default; zero clicks, zero injection).

---

### 3.4 3-in-1 Hybrid Mode (WeChat + QQ + WeCom)

Run all three platforms in one unified inbox with graceful partial-failure isolation (if one platform is offline, the others keep syncing):

- **Double-click**: **`启动_三端混合待办_微信QQ企微.bat`**
- **CLI**:
  ```powershell
  python run.py --app hybrid --mode both
  ```

---

## Step 4: Everyday Power Features

- **6 Synchronized Themes**: Switch live across **Obsidian Jade / Porcelain Mist / Aurora Cyber / Warm Paper / QQ Midnight / WeCom Indigo (`企微靛蓝`)** — synced across the main studio, floating mini-widget, and edge pill.
- **Per-Platform Filters**: Filter instantly by **All / WeChat / QQ / WeCom / Manual**.
- **Always-On-Top Floating Widget**: 8-way resize, 3 presets, `Ctrl + Scroll / ± / 0` zoom, and persistent window geometry.
- **Isolated Mobile PWA Sync**: Double-click **`启动_手机在线同步.bat`** to expose **only** the to-do table on port `5201` with token-protected HTTPS via Cloudflare Tunnel.
- **Two-Level Categories, Built-in AI Triage and Pinning**: Create level-1/level-2 categories under Settings & Sources → Categories. New tasks created during sync are classified automatically by the currently active AI model: high-confidence results are written directly to a second-level category, while uncertain results become suggestions in the AI review queue instead of being guessed. Change any task's category or accept a suggestion in the task drawer; once a human confirms a category, it is locked and later AI runs will not overwrite it. Classification sends only the task title, brief requirement and category names, never raw chat logs. Categories do not change identities, sources or workspaces. Use the pin action in the task list or drawer to keep important tasks at the top of every active list.
- **One-Click Safe Updater**: Double-click **`检查更新并一键更新.bat`** or run `python run.py --update`. Works for both Git clones and Release ZIPs while protecting `.env`, `*.db`, and user settings.

---

## Step 5: Troubleshooting & FAQ

| Symptom | Root Cause | Fix |
| :--- | :--- | :--- |
| `'python' is not recognized` | Python wasn't added to `PATH` | Re-run Python installer → **Modify** → enable `Add Python to environment variables`, then reopen terminal |
| `.bat` launcher closes immediately | Dependencies not installed, Python not on `PATH`, or a non-`.venv` virtual env | Run `.\.venv\Scripts\python.exe run.py --app hybrid --mode both` (or `python run.py ...`) in PowerShell to inspect stderr; `.bat` launchers auto-detect `.venv` before falling back to system Python |
| Port already in use (`5200` / `5201` / `18796`) | Existing instance or conflicting local service | Run `netstat -ano \| findstr 18796` or pass `--wecom-port 18798` |
| Ollama connection refused (`11434`) | Ollama service not started or model not pulled | Start Ollama desktop app and run `ollama pull qwen2.5:7b` |
| DeepSeek / Cloud API `401` or timeout | Invalid key, empty balance, or proxy issue | Verify API key; the official DeepSeek base URL is `https://api.deepseek.com`. Click **Get models**, choose from the returned list, then **Test Connection** in **Sync & AI** |
| WeCom callback `echostr` verification fails | Tunnel unreachable, wrong path, or mismatched `CorpID`/`Token`/`EncodingAESKey` | Open `https://<domain>/health` in browser first, double-check all 3 credentials, and confirm URL ends with `/wecom/callback` |
| WeChat / QQ database not auto-detected | Custom storage drive (e.g. `D:\`) | Check file storage location in WeChat/QQ settings and enter the path manually in settings |
| Migrating to a new PC | All state lives in user data folders | Copy `C:\Users\<User>\.wechat-agent-bridge\` (unified inbox & AI/hybrid settings), `.wechat_agent_bridge\` (WeCom config/inbox/drop), and `.qq-todo-studio\` (standalone QQ) to the new PC |

---

> Still stuck? Join our [QQ Community Group](../README.en.md#-qq-community-group), open a [GitHub Issue](https://github.com/shisisishi/wechat-agent-bridge/issues), or hand the error to [Prompt 6 (Auto-Troubleshoot & Custom Skin DIY)](AGENT_DEPLOY_PROMPTS.en.md#prompt-6-self-healing-troubleshooting--custom-skin-diy).
