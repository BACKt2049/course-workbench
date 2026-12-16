# 🤖 Cross-PC AI Agent One-Click Deployment & Customization Prompts

> **Setting up on another PC or sharing with a teammate?**
> Instead of running commands manually, copy **one self-contained prompt below** into **Claude Code / Cursor / Codex / Antigravity / Windsurf / Cline / OpenClaw** on the target Windows machine. Your agent will clone the repo, create an isolated `.venv`, safely inspect installed chat apps & Ollama, run verification tests, and launch the desktop studio automatically.

[中文 Agent 部署提示词大全](AGENT_DEPLOY_PROMPTS.md) · [📖 Manual Setup Guide](MANUAL_SETUP_GUIDE.en.md) · [Back to README](../README.en.md)

---

## Pick Your Prompt

| Scenario | Jump to Prompt |
| :--- | :--- |
| 🌟 **Default Choice: Full Auto-Deploy on Any Windows PC** | [Prompt 1: Universal All-in-One Deploy](#prompt-1-universal-all-in-one-auto-deploy-prompt-recommended) |
| 🏢 **Work PC / Intern: Zero-Admin Safe WeCom Setup** | [Prompt 2: WeCom Zero-Admin Compliance Setup](#prompt-2-wecom-zero-admin-safe-deploy-prompt-for-work-pcs--interns) |
| 🔗 **Team Admin / Self-Hosted Org: Official Callback + HTTPS Tunnel** | [Prompt 3: WeCom Official Callback Gateway + Tunnel](#prompt-3-wecom-official-callback-gateway--https-tunnel-prompt-for-admins) |
| 🧩 **Power User: WeChat + QQ + WeCom 3-in-1 Workbench** | [Prompt 4: Full 3-in-1 Hybrid Workbench](#prompt-4-wechat--qq--wecom-3-in-1-hybrid-workbench-prompt) |
| 🔌 **Connect Local MCP Clients on Another PC** | [Prompt 5: MCP Client Integration](#prompt-5-mcp-tool-integration-prompt) |
| 🛠️ **Auto-Fix Errors or DIY Your 7th Custom Skin** | [Prompt 6: Self-Healing Troubleshooting & Custom Skin DIY](#prompt-6-self-healing-troubleshooting--custom-skin-diy) |

---

## Prompt 1: Universal All-in-One Auto-Deploy Prompt (Recommended)

> Works with **Claude Code, Cursor, Codex, Antigravity, Windsurf, Cline, and OpenClaw**:

```text
Please automatically deploy and verify the open-source project `wechat-agent-bridge` (WeChat + QQ + WeCom 3-in-1 local AI To-Do Desktop Studio) on this Windows PC. Follow these 8 steps cleanly and report concise results at each step:

1. [Environment Check] Check Windows version, Python (3.10+ required), Git, pip, plus optional Node.js 18+ (only needed for WeChat 4.x local decoding) and local Ollama.
2. [Clone Repo] Clone `https://github.com/BACKt2049/course-workbench.git` into the current workspace or `%USERPROFILE%\Apps\wechat-agent-bridge`. Read `AGENTS.md` and `README.en.md` first and follow all read-only safety rules.
3. [Isolated Dependencies] Create a `.venv` virtual environment and install `requirements.txt` (`PySide6`, `Pillow`, `pywin32`, `cryptography`). If WeChat mode will be enabled and Node.js 18+ is available, build `third_party\wechat-cli` (`npm install && npm run build`).
4. [Read-Only Discovery] Run `.venv\Scripts\python.exe run.py --detect` to inspect installed PC WeChat 4.x, PC QQNT, WeCom (WXWork), and Ollama models strictly read-only. Never log into chat accounts, inject into processes, or modify live client databases.
5. [Ask 2 Short Questions] Based on what you detected, ask me only 2 concise questions and wait for my reply:
   (a) Which chat platforms should be enabled? (WeChat / QQ / WeCom / All 3 Hybrid)
   (b) Which AI backend should be used? (Free local Ollama e.g. `qwen2.5:7b` / DeepSeek API / Custom OpenAI-compatible API)
6. [Safe Configuration] Write the matching config files in strictly read-only mode. Never commit secrets/API keys into the git repo and never echo raw keys in logs. If Ollama is chosen and the model is missing, run `ollama pull qwen2.5:7b` and verify `http://127.0.0.1:11434/api/tags`.
7. [Smoke Verification] Set `$env:QT_QPA_PLATFORM="offscreen"` and run `.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py" -v` (or `pytest -q` if installed) to confirm tests pass.
8. [Launch & Handoff] Launch the desktop studio + floating widget for my chosen mode (e.g., `python run.py --app hybrid --mode both`) and summarize: install path, active sources, AI status, which `.bat` launcher to double-click next time, and how to run one-click updates.
```

---

## Prompt 2: WeCom Zero-Admin Safe Deploy Prompt (For Work PCs & Interns)

```text
Please set up `wechat-agent-bridge` on this work Windows PC in **WeCom-only zero-admin compliance mode**. I do not have WeCom admin privileges, so follow strict workplace safety boundaries:

1. [Compliance Boundaries]
   - Zero memory reading, zero DLL injection, zero process hooking on `WXWork.exe`.
   - Never modify or lock any live corporate WeCom database files.
   - Use strictly compliant read-only pathways: clipboard paste extraction, the `wecom_drop` export folder, or opt-in read-only UIA snapshot (`uia_enabled` stays `false` by default).
2. [Install]
   - Clone `https://github.com/BACKt2049/course-workbench.git` (or `git pull`), read `AGENTS.md`, create `.venv`, and install `requirements.txt` (no Node.js required for WeCom-only mode).
3. [Configure AI & WeCom]
   - Ask whether I want local Ollama or a cloud OpenAI-compatible API, then configure `~/.wechat-agent-bridge/auto_worker.json`.
   - Configure `~/.wechat_agent_bridge/wecom_config.json` with `source_mode` set to `"drop"` or `"auto"` and `uia_enabled: false`, ensuring `~/.wechat_agent_bridge/wecom_drop` exists.
4. [End-to-End Sample Verification]
   - Drop a temporary synthetic notice file into `~/.wechat_agent_bridge/wecom_drop` (e.g., `Project Review` / `Alex` / `Submit API integration spec by Friday 18:00`), verify `WeComMessageSource` parses it with platform `wecom`, then delete the temporary sample file.
   - Run `.venv\Scripts\python.exe -m unittest discover -s tests -p "test_wecom_*.py" -v` and confirm all tests pass.
5. [Launch]
   - Start `.venv\Scripts\python.exe run.py --app wecom --mode both` (`wecom-indigo` theme default) and show me how to use the quick paste-ingest button or drop exported files into `~/.wechat_agent_bridge/wecom_drop`.
```

---

## Prompt 3: WeCom Official Callback Gateway + HTTPS Tunnel Prompt (For Admins)

```text
Please configure the **WeCom Official Read-Only Callback Gateway + HTTPS Tunnel** for `wechat-agent-bridge` on this Windows PC:

1. Clone or update `https://github.com/BACKt2049/course-workbench.git`, read `AGENTS.md`, `wecom_todo/config.py`, and `wecom_todo/wecom_callback.py`, and install `requirements.txt` in `.venv`.
2. Ask me for my WeCom Admin Console `CorpID`, `Token`, and 43-char `EncodingAESKey`, generate a strong random `webhook_secret`, and save them into `~/.wechat_agent_bridge/wecom_config.json` (never commit secrets and mask them in output).
3. Start the local callback gateway (`.venv\Scripts\python.exe run.py --wecom-callback --wecom-port 18796`) and verify `GET http://127.0.0.1:18796/health`.
4. Set up a public HTTPS tunnel via `cloudflared tunnel --url http://127.0.0.1:18796` (install via `winget install Cloudflare.cloudflared` if missing, or use Tailscale Funnel / frp if I prefer) and verify `https://<public-domain>/health`.
5. Run a live local test against `POST http://127.0.0.1:18796/wecom/webhook` with `X-WeCom-Secret`, confirm ingestion into `~/.wechat_agent_bridge/wecom_inbox.db`, clean up the test record, and run `.venv\Scripts\python.exe -m unittest -v tests/test_wecom_crypto.py tests/test_wecom_callback.py`.
6. Give me the exact callback URL `https://<public-domain>/wecom/callback` to paste into the WeCom Admin Console and verify the `echostr` handshake once I click Save.
```

---

## Prompt 4: WeChat + QQ + WeCom 3-in-1 Hybrid Workbench Prompt

```text
Please deploy the full **WeChat + QQ + WeCom 3-in-1 Hybrid Workbench** (`wechat-agent-bridge` v3.1) on this Windows PC:

1. Clone or update `https://github.com/BACKt2049/course-workbench.git`, read `AGENTS.md`, and install `requirements.txt` into `.venv`.
2. Run `.venv\Scripts\python.exe run.py --detect` to discover local PC WeChat 4.x (build `third_party\wechat-cli` if Node.js 18+ is present), PC QQNT `nt_msg.db` / local OneBot 11, WeCom paths, and Ollama.
3. Summarize what is available and ask me in one concise message:
   - Preferred AI backend (Ollama vs DeepSeek / OpenAI-compatible API)
   - Preferred QQ mode (`local_db` vs `onebot` vs `auto`)
   - Preferred WeCom pathway (official callback vs `wecom_drop` vs clipboard zero-admin)
4. Configure `~/.wechat-agent-bridge/auto_worker.json`, `~/.wechat-agent-bridge/hybrid_sources.json`, and `~/.wechat_agent_bridge/wecom_config.json` so all enabled sources sync independently without blocking each other.
5. Run `$env:QT_QPA_PLATFORM="offscreen"; .venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py" -v` and confirm 100% pass.
6. Launch `.venv\Scripts\python.exe run.py --app hybrid --mode both` and briefly explain how to use the `All / WeChat / QQ / WeCom / Manual` source filters and the 6 synchronized themes.
```

---

## Prompt 5: MCP Tool Integration Prompt

```text
Please register the bundled read-only WeChat MCP Server from `wechat-agent-bridge` into my local AI coding clients on this Windows PC:

1. Locate or clone `https://github.com/BACKt2049/course-workbench.git`, read `AGENTS.md` and `run.py`.
2. Ensure Node.js 18+ is available and build `third_party\wechat-cli` (`npm install && npm run build`) if not yet built.
3. Run `python run.py --detect` to check installed MCP clients (`claude`, `codex`, `antigravity`).
4. Ask which target(s) I want registered (`claude` / `codex` / `antigravity` / `all`) and run `python run.py --setup-mcp <target>`.
5. Re-run `python run.py --detect` to confirm `INSTALLED` status and tell me how to restart the client (and how to cleanly remove it later with `python run.py --remove-mcp <target>`).
```

---

## Prompt 6: Self-Healing Troubleshooting & Custom Skin DIY

### 6A: Auto-Troubleshoot Any Setup or Runtime Error

```text
I hit the following issue while setting up or running `wechat-agent-bridge`. Please diagnose the root cause, fix it cleanly, and verify with tests (never modify live WeChat/QQ/WeCom databases and never print raw API keys or tokens):

[Error message or symptom]:
(Paste your error log or description here)

Steps:
1. Read `AGENTS.md`, run `python run.py --detect`, and reproduce the issue minimally to isolate environment vs. config vs. code causes.
2. Explain the root cause briefly and apply the minimal clean fix (back up user config files before editing).
3. Run `$env:QT_QPA_PLATFORM="offscreen"; python -m unittest discover -s tests -p "test_*.py" -v` to confirm zero regressions, then show me how to verify the fix.
```

### 6B: DIY Your 7th Custom Synchronized Theme Skin

```text
Please design and implement a 7th synchronized desktop theme skin for `wechat-agent-bridge` that updates the Desktop Studio, Always-On-Top Floating Widget, and Edge Pill together!

[Desired theme aesthetic]:
(e.g., "Matcha Latte soft light", "Sakura Mist", "Amber CRT Terminal", or "Minimalist Silver")

Requirements:
1. Read `AGENTS.md` and inspect `THEME_OPTIONS` & `_THEME_PALETTES` in `bridge/desktop_todo_app.py`. Keep all 6 built-in themes intact.
2. Add the new theme palette with strong text/background legibility across cards, badges, hover states, and floating overlays.
3. Add a unit test in `tests/test_desktop_todo_app.py` verifying the new theme registers and renders cleanly.
4. Run `$env:QT_QPA_PLATFORM="offscreen"; python -m unittest -v tests/test_desktop_todo_app.py` and launch the preview window for me to inspect.
```

---

## Prompt 7: macOS (Apple Silicon & Intel) One-Click Deploy Prompt

```text
Please automatically deploy `wechat-agent-bridge` (v3.1.1+ cross-platform local AI To-Do Desktop Studio) on this macOS (Apple Silicon / Intel) computer:

1. Check macOS architecture (`uname -m`), `python3` (3.10+ required), `git`, and optional local Ollama (`/opt/homebrew/bin/ollama` or `/Applications/Ollama.app`).
2. Clone `https://github.com/BACKt2049/course-workbench.git` into the current folder or `~/Apps/wechat-agent-bridge` and read `AGENTS.md`.
3. Create `.venv` (`python3 -m venv .venv`) and run `.venv/bin/python3 -m pip install -r requirements.txt` (`pywin32` is automatically skipped on macOS via PEP 508 markers).
4. Run `.venv/bin/python3 run.py --detect`, then ask whether I prefer free local Ollama (`qwen2.5:7b`) or a DeepSeek / OpenAI-compatible API, and configure `~/.wechat-agent-bridge/auto_worker.json` (never commit or echo raw API keys).
5. Run `chmod +x 启动_macOS*.command` and verify `QT_QPA_PLATFORM=offscreen .venv/bin/python3 -m unittest -v tests/test_macos_compat.py` passes.
6. Launch `.venv/bin/python3 run.py --app hybrid --mode both` and show me how to paste copied WeChat/QQ/WeCom notices or import `.txt/.json/.csv/.md` chat files directly in the studio.
```
