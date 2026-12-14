#!/bin/bash
# macOS (Apple Silicon & Intel) One-Click Desktop Todo Studio & Floating Widget Launcher
set -e
cd "$(dirname "$0")"

if [ -x "./.venv/bin/python3" ]; then
  PY_BIN="./.venv/bin/python3"
elif [ -x "./.venv/bin/python" ]; then
  PY_BIN="./.venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PY_BIN="$(command -v python3)"
else
  echo "[Error] 未找到 python3，请先通过 Homebrew 安装：brew install python"
  exit 1
fi

if ! "$PY_BIN" -c "import PySide6" >/dev/null 2>&1; then
  echo "[Info] 检测到尚未安装依赖，正在创建 .venv 并安装 requirements.txt ..."
  "$PY_BIN" -m venv .venv
  ./.venv/bin/python3 -m pip install --upgrade pip
  ./.venv/bin/python3 -m pip install -r requirements.txt
  PY_BIN="./.venv/bin/python3"
fi

echo "正在启动 WeChat + QQ + WeCom 三端融合智能待办工作台 (macOS)..."
exec "$PY_BIN" run.py --app hybrid --mode both "$@"
