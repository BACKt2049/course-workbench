<div align="center">

# Beiyang Workbench 4.0 — WeChat + QQ + WeCom 3-in-1 Local AI To-Do Studio

**Never miss a deadline buried in WeChat, QQ, or WeCom (Enterprise WeChat) groups again.**
100% open-source, local-first Windows **WeChat + QQ + WeCom 3-in-1** to-do desktop studio & AI bridge

<p>
  <a href="https://github.com/shisisishi/wechat-agent-bridge/releases/tag/v4.0.0"><img src="https://img.shields.io/badge/release-v4.0.0-10b981?style=flat-square" alt="Release v4.0.0" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-38bdf8?style=flat-square" alt="MIT License" /></a>
  <img src="https://img.shields.io/badge/OS-Windows%2010%2F11%20%7C%20macOS%20(Apple%20Silicon)-0078d4?style=flat-square" alt="Windows 10/11 & macOS Apple Silicon" />
  <img src="https://img.shields.io/badge/Python-3.10%2B-3776ab?style=flat-square" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/Mode-Hybrid%20%7C%20WeChat%20%7C%20QQ%20%7C%20WeCom-2563eb?style=flat-square" alt="3-in-1 Hybrid WeChat QQ WeCom" />
  <img src="https://img.shields.io/badge/UI-PySide6%20%C2%B7%207%20Skins-8b5cf6?style=flat-square" alt="PySide6 7 Skins" />
  <img src="https://img.shields.io/badge/Updater-GitHub%20One--Click-f59e0b?style=flat-square" alt="GitHub Auto Updater" />
</p>

[📖 **Manual Setup Guide**](docs/MANUAL_SETUP_GUIDE.en.md) · [🤖 **Cross-PC AI Agent Prompts**](docs/AGENT_DEPLOY_PROMPTS.en.md) · [🐧 **QQ Community Group**](#-qq-community-group) · [🎬 **Watch Promo Video**](https://shisisishi.github.io/wechat-agent-bridge/) · [✨ v4.0 Highlights](#v4-highlights) · [🔄 One-Click Updater](#-built-in-github-update-checker--safe-updater) · [🛠️ DIY Map](#-modular-diy-guide) · [中文文档](README.md)

</div>

> **v4.0.0 is released!** [Download the Windows installer](https://github.com/shisisishi/wechat-agent-bridge/releases/download/v4.0.0/BeiyangWorkbench-4.0.0-win-x64-Setup.exe) · [Release notes](https://github.com/shisisishi/wechat-agent-bridge/releases/tag/v4.0.0) · Upgrades back up the task database automatically; first-time users can choose the WeChat reader and conversation scope in the setup guide. The v3.1 sections below are retained as historical feature notes.
>
> Choose conversations per account under **来源与规则**. The initial selection is empty. History requires an explicit date range. [Preview the dashboard](docs/assets/beiyang4_today.png) and [review a handoff](docs/assets/beiyang4_handoff.png). Chat adapters are read-only. Review and send the prefilled Codex prompt yourself. Accepting a file and delivering it are separate steps.

---

> 👋 **Welcome to v3.1 — WeChat + QQ + WeCom 3-in-1!**
> Whether you're juggling dozens of WeChat and QQ campus/class groups or drowning in Enterprise WeChat (WeCom) project channels during work and internships, important deadlines get buried under "+1 / Received" replies fast. Built to stay **100% local, strictly read-only, and MIT open-source**, **v3.1** unifies **WeChat + QQ + WeCom** inside one repository — with 4 launch modes, **7 synchronized themes** (including **Peiyang Blue**), an always-on-top floating mini-widget, and a **built-in GitHub one-click safe updater**.

---

## 🧭 Quick Entry (Pick Your Preferred Setup Style)

| How You Prefer to Install | Direct Link | Effort |
| :--- | :--- | :--- |
| 📖 **Manual step-by-step setup (no AI coding tool needed)** | 👉 [**Manual Setup & Usage Guide (English)**](docs/MANUAL_SETUP_GUIDE.en.md) · [中文保姆级指引](docs/MANUAL_SETUP_GUIDE.md)<br>Covers Python, Ollama / DeepSeek API, WeChat / QQ / all 3 WeCom pathways & FAQ | ~5 minutes |
| 🤖 **Deploying on another PC with an AI Coding Agent?** | 👉 [**Cross-PC AI Agent Deploy Prompts (6 Ready-Made Scenarios)**](docs/AGENT_DEPLOY_PROMPTS.en.md) · [中文提示词](docs/AGENT_DEPLOY_PROMPTS.md)<br>Works with Claude Code, Cursor, Codex, Antigravity, Windsurf, Cline & OpenClaw | Copy-paste once |

### 🤖 Deploying on Another PC? Copy This Prompt to Any AI Agent

Paste the block below straight into **Claude Code / Cursor / Codex / Antigravity / Windsurf / Cline / OpenClaw** on the target Windows PC (see [`docs/AGENT_DEPLOY_PROMPTS.en.md`](docs/AGENT_DEPLOY_PROMPTS.en.md) for all 6 scenarios, and [`AGENTS.md`](AGENTS.md) for the repo-root Agent runbook):

```text
Please automatically deploy and verify `wechat-agent-bridge` (WeChat + QQ + WeCom 3-in-1 local AI To-Do Desktop Studio) on this Windows PC:
1. Check Windows, Python 3.10+, Git, pip (plus optional Node.js 18+ and Ollama), clone https://github.com/shisisishi/wechat-agent-bridge.git, and read AGENTS.md first.
2. Create an isolated `.venv` and install `requirements.txt`; if WeChat 4.x local decoding is needed and Node.js 18+ is installed, build `third_party\wechat-cli`.
3. Run `.venv\Scripts\python.exe run.py --detect` strictly read-only to inspect local WeChat 4.x, QQNT, WeCom, and Ollama status (never log into accounts, inject into processes, or modify live databases).
4. Ask me only 2 concise questions: (a) which platforms to enable (WeChat / QQ / WeCom / All 3 Hybrid), and (b) free local Ollama vs. DeepSeek / OpenAI-compatible API.
5. Configure read-only settings safely (never commit secrets or print raw API keys), then run `$env:QT_QPA_PLATFORM="offscreen"; python -m unittest discover -s tests -p "test_*.py"` to verify tests pass.
6. Launch the desktop studio + floating widget (`python run.py --app hybrid --mode both`) and give me a short summary with which `.bat` launcher to use next time and how to run one-click updates.
```

---

## 🐧 QQ Community Group

<div align="center">

**QQ Community Group (Wechat-agent-bridge)**
Scan to join for setup tips, bug reports, custom DIY skins, and feature ideas!

<img src="docs/assets/qq_group_qr.jpg" width="230" alt="QQ 交流群 Wechat-agent-bridge" />

</div>

https://github.com/user-attachments/assets/7730e0b4-52b3-4a2e-9af7-6ffc2c8d52cc

---

<a id="v4-highlights"></a>
## 🆕 v4.0.0 Release Highlights

**Beiyang Workbench 4.0** turns the three-platform to-do bridge into a local workspace for courses, tasks, evidence, handoffs and review.

| Area | New in v4.0.0 |
| :--- | :--- |
| 🎓 **Campus study workspace** | Today, timetable, exams, results/progress and reminders, with authorized read-only sync from Tianjin University academic sources and Zhidao |
| 🗂️ **Two-level categories + AI proposals** | AI assigns existing second-level categories when they fit; when the tree is empty or unsuitable it proposes new parent/second-level categories from task content and bounded source-message excerpts. One click adopts and creates the path; human-locked categories are never overwritten |
| 🪟 **Category-aware floating window** | Floating widget now has category filtering, category badges and the AI review queue; category management is consistent across the desktop window, floating widget and web workbench |
| 📖 **Automatic read-only WeChat reader** | Bundled wechat-cli read-only components locate the running PC WeChat process and create a private read-only decrypted snapshot. No injection, hooking, write-back or message sending; the process-detection bug is fixed |
| 🧩 **Unified task workspace** | Multiple identities, workspaces, evidence links, Codex new-chat handoffs, delivery/review states, reminders, Routines and campus workflows share one task model |
| 📦 **Windows 4.0.0 installer** | No administrator rights, bundled Python/Qt/read-only components; in-place upgrades preserve tasks, settings and keys, with an automatic database backup before migration |

---

## ✨ Highlights

| Area | Pain Point Solved | How v3.1 Solves It |
| :--- | :--- | :--- |
| 🧩 **3-in-1 · 4 Launch Modes** | Juggling campus WeChat/QQ plus workplace WeCom groups | Switch freely across **3-in-1 Hybrid (default)**, **WeChat-Only**, **QQ-Only**, and **WeCom-Only** (`--app hybrid\|wechat\|qq\|wecom` or double-click the matching `.bat`) |
| 🏢 **3 Compliant WeCom Pathways** `New in v3.1` | Admins want real-time sync; interns/employees lack admin rights | **Path A**: Official `WXBizMsgCrypt` callback + JSON Webhook read-only gateway (`127.0.0.1:18796`)<br>**Path B**: Local `WXWork` discovery & `wecom_drop/` export folder reader<br>**Path C**: Zero-admin clipboard paste extraction + optional read-only UIA snapshot |
| 🔒 **100% Read-Only · Zero Send APIs** | Account ban risks, cloud privacy leaks, or C-compiler headaches | **WeChat 4.x local decoder** + **pure-Python SQLCipher 4 QQ reader / read-only OneBot 11** + **compliant WeCom pathways** — zero third-party logins, zero DLL injection |
| 🔄 **GitHub Safe One-Click Updater** | Manual re-downloads or risking `.env` / DB overwrites | Silent startup version check, in-app update button, CLI `--check-update` / `--update`, and `检查更新并一键更新.bat` — works for both **Git clones** and **Release ZIPs** |
| 🤖 **Multi-LLM Engine** | Long group threads; need offline privacy or ultrabook speed | Switch seamlessly between local **Ollama / LM Studio / vLLM** (30s auto VRAM release) and **DeepSeek / OpenAI-compatible APIs** |
| 🎨 **7 Synchronized Skins & 3 Views** | Visual fatigue and switching windows constantly | **Peiyang Blue / Obsidian Jade / Porcelain Mist / Aurora Cyber / Warm Paper / QQ Midnight / WeCom Indigo (`企微靛蓝`)** synced across Desktop Studio, Floating Mini-Widget, and Edge Pill with `All / WeChat / QQ / WeCom` filters |
| ⏰ **Smart Lead-Time & DIY** | Spotting deadlines on the due date is too late | Auto-pins competitions/projects/reports **7 days early** and exams/reviews **3 days early**; ships with **14 native WeChat MCP tools** & isolated port-`5201` **HTTPS mobile PWA sync** |

---

## 🧩 4 App Modes & Read-Only Architecture

| Mode | CLI Command | Windows Double-Click Launcher | Best For |
| :--- | :--- | :--- | :--- |
| **WeChat + QQ + WeCom 3-in-1 (Default)** | `python run.py --app hybrid --mode both` | `启动_三端混合待办_微信QQ企微.bat` / `启动_桌面待办软件与浮窗.bat` | Unified inbox across all three chat platforms with source filter chips |
| **Standalone WeCom Mode** `New in v3.1` | `python run.py --app wecom --mode both` | `启动_企业微信待办软件与浮窗.bat` | Workplace & intern Enterprise WeChat studio (defaults to **WeCom Indigo**) |
| **WeCom Callback Read-Only Gateway** `New in v3.1` | `python run.py --wecom-callback --wecom-port 18796` | `启动_企微回调只读网关.bat` | Official `WXBizMsgCrypt` callback (`/wecom/callback`) & JSON webhook (`/wecom/webhook`) |
| **Standalone QQ Mode** | `python run.py --app qq --mode both` | `启动_QQ待办软件与浮窗.bat` | Dedicated QQNT to-do desktop studio & floating widget |
| **WeChat-Only Mode** | `python run.py --app wechat --mode both` | `python run.py --app wechat --mode both` | Users tracking PC WeChat 4.x groups exclusively |

---

## 🔄 Built-In GitHub Update Checker & Safe Updater

Upgrade cleanly without touching your tasks or API keys:

- **In-App**: Silent GitHub release check on startup with one-click update inside **Sync & AI**.
- **Script / CLI**: Double-click **`检查更新并一键更新.bat`**, or run:
  ```powershell
  python run.py --check-update
  python run.py --update
  ```
- **Personal Data Protection**:
  - **Git clones** run `git fetch` + `git pull --ff-only` and pause automatically if local DIY changes exist.
  - **Release ZIP installs** verify SHA-256 checksums, guard against Zip-Slip, back up to `.update_backup/`, and protect `.env`, `*.db`, and `~/.wechat-agent-bridge/` user settings.

---

## 🎨 7 Synchronized Skins & 3 Form Factors

Choose **天津大学 · 北洋蓝** under **界面风格** to update the desktop, [widget](docs/assets/tju_widget.png) and edge pill together. Existing profiles retain their saved theme.

Open **本地 Web 工作台** for the [calendar](docs/assets/tju_web.png). Blue dots show plans and start dates. Red dots show deadlines. Select a date, then an event to see its task. The mobile client supports [light](docs/assets/tju_phone.png) and [dark](docs/assets/tju_phone_dark.png) modes. The previews use sample tasks and [local assets](bridge/tju/README.md).

<div align="center">
  <img src="docs/assets/tju_desktop.png" alt="Peiyang Blue desktop preview" width="900" />
</div>

| Skin | Palette | Best For |
| :--- | :--- | :--- |
| **Tianjin University · Peiyang Blue** | Blue masthead, campus roofline and white cards | Default for new WeChat and hybrid profiles |
| **Obsidian Jade** | Deep charcoal + emerald accents | Late-night coding & dark setups |
| **Porcelain Mist** | Crisp morning white + mint green | Bright daytime study & crisp legibility |
| **Aurora Cyber** | Midnight indigo + neon cyan | Dual-monitor desk aesthetic |
| **Warm Paper** | Soft parchment + warm amber | Long reading & low-glare sessions |
| **QQ Midnight** | Starry navy + penguin ice-blue | Dedicated QQ & hybrid dark workspace |
| **WeCom Indigo (`企微靛蓝`)** `New in v3.1` | Executive sapphire-indigo + sky blue | Clean Enterprise WeChat / workplace focus |

---

## 🏗️ Architecture

```mermaid
flowchart LR
    WC["PC WeChat 4.x Local DB<br/>(SQLCipher 4)"] -->|Read-Only Local Decode| DEC["wechat-cli Local Cache<br/>127.0.0.1:5200"]
    QQ["PC QQNT nt_msg.db<br/>or Read-Only OneBot 11"] -->|Pure-Python SQLCipher 4<br/>Zero Send APIs| QQSRC["Dual Read-Only QQ Reader<br/>qq_todo/qq_source.py"]
    WECOM["WeCom / WXWork<br/>Callback / wecom_drop / Paste"] -->|WXBizMsgCrypt &<br/>3 Compliant Pathways| WCSRC["WeCom Read-Only Source<br/>wecom_todo/wecom_source.py"]

    DEC --> HYBRID["3-Way Hybrid AI Extractor<br/>bridge/hybrid_worker.py"]
    QQSRC --> HYBRID
    WCSRC --> HYBRID
    LLM["Local Ollama / LM Studio<br/>or DeepSeek / OpenAI API"] <--> HYBRID

    DEC --> MCP["14 Native WeChat MCP Tools<br/>Claude / Codex / Antigravity"]
    DEC --> WEB["Local Web Analytics<br/>http://127.0.0.1:5200"]

    HYBRID -->|Dedupe · Source Tags · Lead-Time| DB[("Unified SQLite Inbox<br/>~/.wechat-agent-bridge/inbox.db")]
    DB <--> UI["PySide6 Desktop / Floating Widget / Edge Pill<br/>Hybrid · WeChat · QQ · WeCom · 7 Skins"]
    UPD["GitHub Auto-Checker & Safe Updater<br/>bridge/updater.py"] <--> UI
    DB -.->|Isolated Port 5201<br/>To-Dos ONLY| MOBILE["Optional: Mobile HTTPS PWA Sync"]
```

---

## 🚀 Quick Start

> For detailed step-by-step instructions with sample JSON configs and WeCom callback setup, read the [**📖 Manual Setup Guide**](docs/MANUAL_SETUP_GUIDE.en.md). For hands-free setup on another PC, use [**🤖 Cross-PC AI Agent Prompts**](docs/AGENT_DEPLOY_PROMPTS.en.md).

```powershell
# 1. Clone and install pure-wheel Python dependencies (zero C compiler required)
git clone https://github.com/shisisishi/wechat-agent-bridge.git
cd wechat-agent-bridge
pip install -r requirements.txt

# 2. Build bundled wechat-cli local reader (skip if using QQ-only or WeCom-only mode)
cd third_party\wechat-cli
npm install && npm run build
cd ..\..

# 3. Launch v3.1 3-in-1 Hybrid Studio + Floating Widget
python run.py --app hybrid --mode both
```

### Run Automated Tests

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
python -m unittest discover -s tests -p "test_*.py" -v
```

---

### 🍎 macOS (Apple Silicon M1–M4 & Intel) Quick Start

Addressing [Issue #2](https://github.com/shisisishi/wechat-agent-bridge/issues/2), **v3.1.1 brings native macOS support** (`pywin32` is platform-gated in `requirements.txt` via PEP 508 markers):

```bash
git clone https://github.com/shisisishi/wechat-agent-bridge.git
cd wechat-agent-bridge
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Launch Desktop Studio + Floating Widget (or double-click 启动_macOS桌面待办工作台.command in Finder)
python3 run.py --app hybrid --mode both
```

- **Works natively on macOS**: Full PySide6 Desktop Studio, 7 synchronized themes, Floating Mini-Widget & Edge Pill, **one-click manual paste & file import (`.txt/.json/.csv/.md`) for WeChat / QQ / WeCom** with AI + offline rule extraction, local Ollama (auto-detects Apple Silicon `/opt/homebrew/bin/ollama`) or DeepSeek/OpenAI APIs, WeCom Callback Gateway & `wecom_drop`, read-only QQ OneBot 11, and GitHub safe one-click updates.
- **Windows-only features**: Bundled PC WeChat 4.x local SQLCipher decoder (`wechat-cli`) and Windows SendTo / ShareTarget extensions.

---

## 🛠️ Modular DIY Guide

| Module | Role | DIY Ideas |
| :--- | :--- | :--- |
| `bridge/desktop_todo_app.py` | 3-in-1 Studio, Floating Widget, Edge Pill & 7 skins | Add a custom skin or quick-action cards |
| `bridge/hybrid_worker.py` | 3-way WeChat + QQ + WeCom orchestrator & deduplication | Plug in Feishu, DingTalk, or email as a 4th source |
| `wecom_todo/` | `WXBizMsgCrypt` callback gateway, local reader, `wecom_drop` & paste parser | Connect n8n webhooks or custom workplace filters |
| `qq_todo/` | Pure-Python SQLCipher 4 reader, QQNT parser & read-only OneBot 11 | Extend attachment parsing or custom group allowlists |
| `bridge/updater.py` | GitHub release checker & Git/ZIP safe updater | Point to your own fork for personal one-click updates |
| `bridge/llm_client.py` | Zero-dependency multi-backend LLM HTTP client | Plug in custom LLM gateways or retry policies |
| `bridge/lead_time.py` | Deadline parsing & early pin rules | Customize advance-warning days per category |
| `bridge/storage.py` | Unified local SQLite task store with source platform tags | Add tags, subtasks, or Notion/Obsidian exporters |

---

## 📜 Credits & License

- Built on top of and hardened from [`zwl467135974/wechat-cli`](https://github.com/zwl467135974/wechat-cli) (MIT License preserved in `third_party/wechat-cli/LICENSE`).
- Released under the [MIT License](LICENSE). Stars, forks, and PRs are always welcome!

---

## 💬 Community & Support

If this open-source workbench helps you stay on top of every deadline, join our **QQ Community Group** above, scan to chat about DIY ideas on WeChat, or buy me a coffee:

<div align="center">

| Add on WeChat | Sponsor via WeChat Pay |
| :---: | :---: |
| <img src="docs/assets/wechat_qr.png" alt="WeChat Contact QR Code" width="220" /> | <img src="docs/assets/sponsor_qr.jpg" alt="WeChat Pay Sponsor QR Code" width="220" /> |

</div>
