"""Launch the Beiyang Workbench Visual Agent Console (127.0.0.1:18765)."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys
import urllib.request


def _already_running(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/console/health", timeout=1.5) as resp:
            return resp.status == 200
    except Exception:
        return False


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if stream and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = argparse.ArgumentParser(description="北洋工作台 · Agent 任务可视化调度台")
    parser.add_argument("--port", type=int, default=18765)
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--codex", type=Path, default=None)
    args = parser.parse_args()

    if args.data_dir is not None:
        os.environ["WECHAT_BRIDGE_DATA_DIR"] = str(args.data_dir)

    repo_root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(repo_root))

    from bridge.agent_console import create_server
    from bridge.storage import InboxStore

    if _already_running(args.port):
        print(f"北洋工作台 Agent 调度台已在运行：http://127.0.0.1:{args.port}", flush=True)
        return 0

    db_path = (args.data_dir / "inbox.db") if args.data_dir else None
    store = InboxStore(db_path, existing_only=True) if db_path else InboxStore(existing_only=True)
    server, service = create_server(store, host="127.0.0.1", port=args.port, codex_exe=args.codex)
    print(f"北洋工作台 Agent 调度台已启动：http://127.0.0.1:{args.port}", flush=True)
    print(f"数据目录：{store.db_path.parent}", flush=True)
    print(f"本机 Codex：{'已就绪' if service.codex_exe else '未检测到'}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
