"""Scheduled entry point. Always bind to an explicit existing workbench store."""

import argparse
import json
import os
from pathlib import Path
import sys
from uuid import uuid4


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--codex", type=Path)
    parser.add_argument("action", choices=("once", "status", "pause", "resume"))
    args = parser.parse_args()
    root = args.data_dir
    if not root.is_absolute() or not (root / "inbox.db").is_file():
        parser.error("需要已存在的工作台数据目录")
    os.environ["WECHAT_BRIDGE_DATA_DIR"] = str(root)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from bridge.storage import InboxStore
    from bridge import unattended
    from bridge.timer_engine import now_beijing

    store = InboxStore(root / "inbox.db", existing_only=True)
    control = root / unattended.CONTROL
    flag = control / "paused"
    status = control / "last.json"
    code = 0
    if args.action == "pause":
        control.mkdir(exist_ok=True)
        flag.touch()
    elif args.action == "resume":
        flag.unlink(missing_ok=True)
    elif args.action == "once":
        if not args.codex or not args.codex.is_absolute() or not args.codex.is_file():
            parser.error("需要本机 Codex 可执行文件")
        control.mkdir(exist_ok=True)
        try:
            result = unattended.tick(store, args.codex)
        except Exception as exc:
            # No exception messages, prompts, paths or task data in unattended logs.
            result, code = "error-" + type(exc).__name__, 1
        temp = control / (uuid4().hex + ".tmp")
        temp.write_text(json.dumps({"at": now_beijing().isoformat(timespec="seconds"), "state": result}),
                        encoding="utf-8")
        temp.replace(status)
    if sys.stdout:
        with store._connect() as db:
            count = unattended.used(db, now_beijing().date().isoformat())
        last = json.loads(status.read_text(encoding="utf-8")) if status.exists() else None
        print(json.dumps(dict(paused=flag.exists(), used=count, limit=unattended.LIMIT, last=last)))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
