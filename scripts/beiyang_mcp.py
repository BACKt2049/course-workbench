"""Project MCP entrypoint. Attach to an existing store without launcher side effects."""

from pathlib import Path
import sys


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from bridge.storage import InboxStore
    from bridge.workbench_cli import serve_mcp

    for stream in (sys.stdin, sys.stdout):
        stream.reconfigure(encoding="utf-8")
    serve_mcp(InboxStore(existing_only=True), collaboration=True)


if __name__ == "__main__":
    main()
