"""CLI & GUI entry point for WeChat + QQ + WeCom 3-in-1 Agent Bridge."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def build_parser() -> argparse.ArgumentParser:
    from bridge import __version__
    parser = argparse.ArgumentParser(
        prog="wechat-agent-bridge",
        description=f"微信 + QQ + 企业微信（WeCom）三端融合 AI 待办与本地只读桥接工具（v{__version__}）",
    )
    parser.add_argument(
        "--app",
        choices=["hybrid", "wechat", "qq", "wecom"],
        default="hybrid",
        help=(
            "启动应用形态: hybrid(微信+QQ+企微三端混合待办，默认) / "
            "wechat(纯微信待办) / qq(独立 QQ 待办工作台) / wecom(企业微信待办工作台)"
        ),
    )
    parser.add_argument(
        "--wecom-callback",
        action="store_true",
        help="启动企业微信（WeCom）本地只读回调与 JSON Webhook 接收网关（默认 127.0.0.1:18796）",
    )
    parser.add_argument(
        "--wecom-mode",
        choices=["auto", "callback", "local_db", "uia", "drop"],
        default="",
        help="覆盖企业微信数据源模式: auto / callback / local_db / uia / drop",
    )
    parser.add_argument(
        "--wecom-host",
        default="",
        help="企业微信只读回调网关监听主机（留空沿用 wecom_config.json，默认 127.0.0.1）",
    )
    parser.add_argument(
        "--wecom-port",
        type=int,
        default=None,
        help="企业微信只读回调网关监听端口（留空沿用 wecom_config.json，默认 18796）",
    )
    parser.add_argument(
        "--ingest",
        nargs="+",
        default=[],
        help="把文件或 ZIP 归档保存到本地收件箱",
    )
    parser.add_argument(
        "--ingest-manifest",
        default="",
        help="导入由 Windows ShareTarget 助手生成的 manifest.json",
    )
    parser.add_argument(
        "--text",
        default="",
        help="直接导入一段聊天文本",
    )
    parser.add_argument(
        "--source",
        default="sendto",
        help="来源标识 (windows_share_target / sendto / cli / drop / wecom)",
    )
    parser.add_argument(
        "--mode",
        choices=["both", "widget", "window", "desktop", "pill"],
        default="both",
        help="桌面启动形态: both(桌面软件+小浮窗) / widget(仅置顶小浮窗) / desktop|window(仅桌面软件) / pill(边缘悬浮球)",
    )
    parser.add_argument(
        "--minimized",
        action="store_true",
        help="静默启动到边缘悬浮球模式",
    )
    parser.add_argument(
        "--detect",
        action="store_true",
        help="仅在命令行打印版本、微信 4.x、QQNT、企业微信（WeCom）本地状态、MCP 状态与本机 AI Agent 列表",
    )
    parser.add_argument(
        "--check-update",
        action="store_true",
        help="检查 GitHub 仓库最新 Release/提交版本",
    )
    parser.add_argument(
        "--update",
        action="store_true",
        help="从 GitHub 安全一键更新当前仓库（自动保护 .env、数据库与用户配置）",
    )
    parser.add_argument(
        "--force-zip",
        action="store_true",
        help="配合 --update 使用：强制通过 ZIP 覆盖更新（即使当前目录为 Git 仓库）",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="配合 --check-update / --update 使用：输出 JSON 格式结果",
    )
    parser.add_argument(
        "--setup-mcp",
        choices=["claude", "codex", "antigravity", "all"],
        default="",
        help="一键将内置 wechat-cli MCP Server 注册到本机 AI Agent (claude / codex / antigravity / all)",
    )
    parser.add_argument(
        "--remove-mcp",
        choices=["claude", "codex", "antigravity", "all"],
        default="",
        help="从本机 AI Agent 移除 wechat-cli MCP Server 配置",
    )
    parser.add_argument("--desktop", dest="mode", action="store_const", const="desktop",
                        help="仅启动桌面主窗口")
    from bridge.workbench_cli import options
    options(parser)
    return parser


def _preprocess_argv(argv: list[str] | None) -> list[str]:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0].strip().lower() == "wecom-gateway":
        return ["--wecom-callback", *raw[1:]]
    return raw


def _detect() -> int:
    """Local inventory only. Never print paths, account identifiers, URLs or provider text."""
    from bridge import __version__
    from bridge.agents.detector import detect_local_targets, detect_wechat_environment
    from bridge.hybrid_worker import (
        HYBRID_CONFIG_PATH, build_wecom_source_config, default_hybrid_config, load_or_create_hybrid_config,
    )
    from bridge.source_status import error_kind
    from bridge.updater import detect_install_mode
    from bridge.wechat_db_client import diagnose_wechat_connection, detect_wechat_db_paths, get_mcp_clients_status
    from bridge.win_integration import get_share_target_status, is_sendto_installed

    print(f"WeChat + QQ + WeCom Agent Bridge v{__version__} ({detect_install_mode(PROJECT_ROOT)})")
    print("本机检查（已脱敏）仅检查配置、文件和组件，不验证登录或消息读取权限。")
    try:
        cfg = load_or_create_hybrid_config() if HYBRID_CONFIG_PATH.is_file() else default_hybrid_config()
    except Exception as exc:
        print(f"混合配置读取失败（{error_kind(exc)}），以下按默认配置检查。")
        cfg = default_hybrid_config()

    def wechat():
        from bridge.auto_todo_worker import WORKER_CONFIG_PATH, worker_wechat_url
        from bridge.json_files import read_object

        worker = read_object(WORKER_CONFIG_PATH)
        report = diagnose_wechat_connection(worker_wechat_url(worker), worker.get("wechat_cli_dir", ""), worker_cfg=worker)
        if report["reader_mode"] in ("native", "bundled", "live"):
            label = {"native": "内置微信只读引擎", "bundled": "随包 wechat-cli",
                     "live": "本机微信只读快照"}[report["reader_mode"]]
            return report["code"] == "ready", (
                f"{label} [{report['code']}] 数据库={report['db_count']}，"
                f"快照={report['snapshot_updated_at'] or '未知'}，{report['detail']} {report['action_hint']}")
        installed = detect_wechat_environment().installed
        found = bool(detect_wechat_db_paths().db_storage_dir)
        return (found and report["has_cli"]) or report["service_reachable"], (
            f"客户端安装={bool(installed)}，数据库目录={found}，wechat-cli 已构建={report['has_cli']}，"
            f"Node.js={report['has_node']}，[{report['code']}] {report['detail']} {report['action_hint']}"
        )

    def qq():
        from qq_todo.config import detect_qq_nt_dbs

        mode = cfg["qq_source_mode"]
        if mode == "onebot":
            return bool(cfg["qq_onebot_url"]), "OneBot 地址已设置，连接请在来源设置中测试"
        dbs = int(Path(cfg["qq_db_path"]).is_file()) if cfg["qq_db_path"] else len(detect_qq_nt_dbs())
        note = "，可回退 OneBot（未探测）" if mode == "auto" else ""
        return bool(dbs), f"模式={mode}，QQNT 数据库={dbs} 个{note}"

    def wecom():
        wc = build_wecom_source_config(cfg)
        local = wc.resolved_wxwork_data_dir()
        available = {
            "callback": wc.is_callback_crypto_configured or Path(wc.inbox_db_path).is_file(),
            "drop": Path(wc.drop_dir).is_dir(),
            "local_db": bool(local and Path(local).exists()),
            "uia": wc.uia_enabled,
        }
        mode = wc.source_mode
        ready = any(available.values()) if mode == "auto" else available[mode]
        return ready, f"模式={mode}，已配置或发现=" + (", ".join(k for k, v in available.items() if v) or "无")

    for key, label, probe in (("wechat", "WeChat", wechat), ("qq", "QQ", qq), ("wecom", "WeCom", wecom)):
        if not cfg[key + "_enabled"]:
            print(f"[已关闭] {label}")
            continue
        try:
            ready, detail = probe()
            print(f"[{'已发现' if ready else '待配置'}] {label}  {detail}")
        except Exception as exc:
            print(f"[检查失败] {label}  {error_kind(exc)}")

    try:
        mcp = get_mcp_clients_status(PROJECT_ROOT)
        installed = [name for name in ("claude", "codex", "antigravity") if mcp.get(name, {}).get("installed")]
        print("MCP 已安装  " + (", ".join(installed) or "无"))
        share = get_share_target_status()
        print(f"ShareTarget MSIX={bool(share['installed'])}，SendTo={bool(is_sendto_installed())}")
        targets = detect_local_targets()
        print(f"本地 Agent 目标  已启用 {sum(bool(t.enabled) for t in targets)}/{len(targets)}")
    except Exception as exc:
        print(f"[检查失败] 系统集成  {error_kind(exc)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    from bridge.updater import recover_installation
    if not getattr(sys, "frozen", False):
        recover_installation(PROJECT_ROOT)
    parser = build_parser()
    parser.add_argument("--no-autostart-backend", action="store_true", help="仅启动桌面，不自动启动微信服务")
    args = parser.parse_args(_preprocess_argv(argv))

    from bridge.workbench_cli import handle
    handled = handle(args)
    if handled is not None:
        return handled

    if args.wecom_mode:
        os.environ["WECOM_SOURCE_MODE"] = args.wecom_mode
    if args.wecom_port is not None:
        os.environ["WECOM_CALLBACK_PORT"] = str(args.wecom_port)
    if args.wecom_host:
        os.environ["WECOM_CALLBACK_HOST"] = str(args.wecom_host)

    if args.wecom_callback:
        from wecom_todo.config import load_wecom_config
        from wecom_todo.wecom_callback import run_callback_server

        wcfg = load_wecom_config()
        if args.wecom_mode:
            wcfg.source_mode = args.wecom_mode
        return int(
            run_callback_server(
                wcfg,
                host=args.wecom_host or None,
                port=args.wecom_port,
                quiet=False,
            )
        )

    if args.check_update:
        from bridge.updater import _format_check_human, check_for_updates

        info = check_for_updates(project_root=PROJECT_ROOT)
        if args.as_json:
            print(json.dumps(info, ensure_ascii=False, indent=2))
        else:
            print(_format_check_human(info))
        return 0 if info.get("ok") else 1

    if args.update:
        from bridge.updater import apply_update

        res = apply_update(PROJECT_ROOT, force_zip=args.force_zip)
        if args.as_json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            tag = "OK" if res.get("ok") else "ERR"
            print(f"[{tag}] {res.get('message', '')}")
        return 0 if res.get("ok") else 1

    if args.setup_mcp:
        from bridge.wechat_db_client import WeChatCLIService, install_mcp_client

        svc = WeChatCLIService(PROJECT_ROOT)
        svc.ensure_env_file()
        targets = ["claude", "codex", "antigravity"] if args.setup_mcp == "all" else [args.setup_mcp]
        rc = 0
        for cid in targets:
            ok, msg = install_mcp_client(cid, PROJECT_ROOT)
            print(f"[{'OK' if ok else 'ERR'}] {cid}: {msg}")
            if not ok:
                rc = 1
        return rc

    if args.remove_mcp:
        from bridge.wechat_db_client import uninstall_mcp_client

        targets = ["claude", "codex", "antigravity"] if args.remove_mcp == "all" else [args.remove_mcp]
        rc = 0
        for cid in targets:
            ok, msg = uninstall_mcp_client(cid)
            print(f"[{'OK' if ok else 'ERR'}] {cid}: {msg}")
            if not ok:
                rc = 1
        return rc

    if args.detect:
        return _detect()

    mode = "pill" if args.minimized else args.mode
    if args.app == "qq":
        from qq_todo.desktop_todo_app import main as launch_qq_desktop

        qq_mode = "desktop" if mode == "window" else mode
        return int(launch_qq_desktop(["--mode", qq_mode]))

    if args.app in ("wechat", "hybrid"):
        from bridge.wechat_live import auto_configure_installed
        auto_configure_installed()

    from bridge.desktop_todo_app import main as launch_desktop

    os.environ["WECHAT_BRIDGE_APP_MODE"] = args.app
    launch_argv = ["--app", args.app, "--mode", mode]
    if args.no_autostart_backend:
        launch_argv.append("--no-autostart-backend")
    return int(launch_desktop(launch_argv))


if __name__ == "__main__":
    raise SystemExit(main())
