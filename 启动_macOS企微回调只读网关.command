#!/bin/bash
# macOS (Apple Silicon & Intel) WeCom Read-Only Callback & JSON Webhook Gateway Launcher
set -e
cd "$(dirname "$0")"

if [ -x "./.venv/bin/python3" ]; then
  PY_BIN="./.venv/bin/python3"
elif [ -x "./.venv/bin/python" ]; then
  PY_BIN="./.venv/bin/python"
else
  PY_BIN="$(command -v python3)"
fi

echo "================================================================"
echo "  企业微信 (WeCom) 本地只读回调 & JSON Webhook 网关 (macOS)"
echo "  默认监听: http://127.0.0.1:18796 (支持 wecom_config.json / --wecom-port)"
echo "================================================================"
exec "$PY_BIN" run.py --wecom-callback "$@"
