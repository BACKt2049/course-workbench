"""Standalone WeCom (企业微信) Desktop Todo Studio & Floating Widget Launcher.

Clean thin wrapper reusing `bridge/desktop_todo_app.py` with standalone WeCom app mode
(`WECHAT_BRIDGE_APP_MODE=wecom`) and WeCom Indigo (`wecom-indigo`) default theme.
"""

from __future__ import annotations

import argparse
import os
from typing import Sequence

DEFAULT_WECOM_THEME_ID = "wecom-indigo"


def build_launch_argv(mode: str = "both", *, supports_app_flag: bool = True) -> list[str]:
    norm_mode = "desktop" if mode == "window" else (mode or "both")
    argv = ["--mode", norm_mode]
    if supports_app_flag:
        argv = ["--app", "wecom", *argv]
    return argv


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="企业微信 (WeCom) 智能待办桌面工作台与置顶小浮窗")
    parser.add_argument(
        "--mode",
        choices=["both", "widget", "window", "desktop", "pill"],
        default="both",
        help="启动形态: both(桌面软件+小浮窗) / widget(仅置顶小浮窗) / desktop|window(仅桌面软件) / pill(边缘悬浮球)",
    )
    parser.add_argument(
        "--theme",
        default=DEFAULT_WECOM_THEME_ID,
        help="默认皮肤主题（默认 wecom-indigo 企微靛蓝）",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    os.environ["WECHAT_BRIDGE_APP_MODE"] = "wecom"
    os.environ.setdefault("WECHAT_BRIDGE_DEFAULT_THEME", str(args.theme or DEFAULT_WECOM_THEME_ID))

    from bridge.desktop_todo_app import main as launch_bridge_desktop

    launch_argv = build_launch_argv(args.mode)
    return int(launch_bridge_desktop(launch_argv))


if __name__ == "__main__":
    raise SystemExit(main())
