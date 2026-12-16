"""Direct local WeChat 4.x database backend client (powered by bundled wechat-cli),
incremental sync puller, chat statistics fetcher, and AI Agent MCP config helper.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from .http_client import NoRedirect as _NoRedirect, local_opener, port_in_use
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .agents.detector import detect_wechat_environment
from .config import BUNDLES_DIR, DATA_DIR, LOGS_DIR
from .json_files import read_object, write_json
from .parser import ParsedBundle, build_bundle
from .storage import InboxStore

WATERMARKS_PATH = DATA_DIR / "wechat_db_watermarks.json"
DEFAULT_WECHAT_CLI_PORT = 5200
DEFAULT_WECHAT_URL = f"http://127.0.0.1:{DEFAULT_WECHAT_CLI_PORT}"
WECHAT_CLI_LOCATION_PATH = DATA_DIR / "wechat_cli_location.json"
_LOCAL_URL = re.compile(r"https?://(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]+)?", re.I)


@dataclass
class WeChatDBPaths:
    wechat_exe: str = ""
    wechat_version: str = ""
    data_root: str = ""
    account_dir: str = ""
    db_storage_dir: str = ""
    self_wxid: str = ""
    all_accounts: list[str] = field(default_factory=list)


def _strip_wxid_suffix(folder_name: str) -> str:
    """Turn 'wxid_abc123_52c6' into 'wxid_abc123' while preserving custom IDs."""
    m = re.match(r"^(.+)_[0-9a-fA-F]{4}$", folder_name.strip())
    if m and m.group(1):
        return m.group(1)
    return folder_name.strip()


def _read_xwechat_ini_roots() -> list[Path]:
    """Read WeChat 4.x FileSavePath hints from %APPDATA%/Tencent/xwechat/config/*.ini."""
    roots: list[Path] = []
    appdata = os.environ.get("APPDATA", "")
    if not appdata:
        return roots
    cfg_dir = Path(appdata) / "Tencent" / "xwechat" / "config"
    if not cfg_dir.is_dir():
        return roots
    for ini in sorted(cfg_dir.glob("*.ini")):
        try:
            raw = ini.read_text(encoding="utf-8", errors="ignore").strip().strip("\x00")
            if raw and len(raw) >= 2:
                p = Path(raw)
                if p.exists() and p not in roots:
                    roots.append(p)
        except (OSError, ValueError):
            continue
    return roots


def _read_registry_save_path() -> Path | None:
    if os.name != "nt":
        return None
    try:
        import winreg  # type: ignore

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Tencent\Weixin") as k:
            val, _ = winreg.QueryValueEx(k, "FileSavePath")
            if val and str(val).strip() and str(val).strip() != "MyDocument:":
                p = Path(str(val).strip())
                if p.exists():
                    return p
    except Exception:
        return None
    return None


def detect_wechat_db_paths() -> WeChatDBPaths:
    """Locate Windows WeChat 4.x installation and xwechat_files/*/db_storage directory (path check only)."""
    env = detect_wechat_environment()
    wx_exe = ""
    if env.install_path:
        p = Path(env.install_path)
        if p.is_file():
            wx_exe = str(p)
        elif (p / "Weixin.exe").is_file():
            wx_exe = str(p / "Weixin.exe")
        elif (p / "WeChat.exe").is_file():
            wx_exe = str(p / "WeChat.exe")
        else:
            wx_exe = env.install_path
    info = WeChatDBPaths(wechat_exe=wx_exe, wechat_version=env.version)

    candidate_bases: list[Path] = []
    for p in _read_xwechat_ini_roots():
        candidate_bases.append(p / "xwechat_files")
        candidate_bases.append(p)

    reg_p = _read_registry_save_path()
    if reg_p:
        candidate_bases.append(reg_p / "xwechat_files")
        candidate_bases.append(reg_p)

    home = Path.home()
    if sys.platform == "darwin":
        candidate_bases.extend(
            [
                home / "Library" / "Containers" / "com.tencent.xinWeChat" / "Data" / "Library" / "Application Support" / "com.tencent.xinWeChat",
                home / "Documents" / "xwechat_files",
            ]
        )
    else:
        candidate_bases.extend(
            [
                home / "Documents" / "xwechat_files",
                Path("D:/xwechat_files"),
                Path("E:/xwechat_files"),
            ]
        )

    found_accounts: list[tuple[float, Path, Path]] = []  # (mtime, account_dir, db_storage)
    seen_db_dirs: set[str] = set()

    for base in candidate_bases:
        if not base.is_dir():
            continue
        try:
            for sub in base.iterdir():
                if not sub.is_dir():
                    continue
                if sub.name.lower() in ("all_users", "backup", "applet", "wmpf"):
                    continue
                db_dir = sub / "db_storage"
                if db_dir.is_dir():
                    key = str(db_dir.resolve()).lower()
                    if key in seen_db_dirs:
                        continue
                    seen_db_dirs.add(key)
                    try:
                        mtime = db_dir.stat().st_mtime
                    except OSError:
                        mtime = 0.0
                    found_accounts.append((mtime, sub, db_dir))
        except OSError:
            continue

    found_accounts.sort(key=lambda x: x[0], reverse=True)
    info.all_accounts = [str(db_dir) for _, _, db_dir in found_accounts]
    if found_accounts:
        _, acc_dir, db_dir = found_accounts[0]
        info.data_root = str(acc_dir.parent)
        info.account_dir = str(acc_dir)
        info.db_storage_dir = str(db_dir)
        info.self_wxid = _strip_wxid_suffix(acc_dir.name)
    return info


def find_node_executable() -> str:
    """Locate Node.js executable on Windows and macOS (Apple Silicon / Intel)."""
    found = shutil.which("node")
    if found:
        return found
    for cand in (
        Path("/opt/homebrew/bin/node"),
        Path("/usr/local/bin/node"),
        Path("C:/Program Files/nodejs/node.exe"),
        Path("C:/Program Files (x86)/nodejs/node.exe"),
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "nodejs" / "node.exe",
    ):
        if cand.is_file():
            return str(cand)
    return ""


def _bundled_cli(project_root):
    return (project_root or Path(__file__).resolve().parent.parent) / "third_party" / "wechat-cli"


def resolve_wechat_cli_dir(project_root: Path | None = None, *, configured_dir: str = "",
                           location_path: Path | None = None, remember: bool = True) -> Path | None:
    def built(value):
        if isinstance(value, (str, Path)) and str(value).strip():
            try:
                path = Path(value).resolve()
                if path.is_dir() and (path / "dist" / "index.js").is_file():
                    return path
            except (OSError, RuntimeError, ValueError):
                return None

    override = built(configured_dir) or built(os.getenv("WECHAT_CLI_DIR"))
    if override:
        return override
    bundled = built(_bundled_cli(project_root))
    location = location_path or WECHAT_CLI_LOCATION_PATH
    try:
        saved = read_object(location)
        if not bundled:
            return built(saved.get("cli_dir"))
        if remember and not getattr(sys, "frozen", False) and saved.get("cli_dir") != str(bundled):
            write_json(location, dict(saved, cli_dir=str(bundled)), settings=True)
    except (OSError, ValueError, RecursionError) as exc:
        logging.warning("wechat-cli 位置记录不可用 (%s)", type(exc).__name__)
    return bundled


def _parse_env_file(path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    if not path.is_file():
        return result
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        v = v.strip()
        if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
            v = v[1:-1]
        result[k.strip()] = v
    return result


def _write_env_file(path: Path, values: dict[str, str]) -> None:
    lines = [f"{k}={v}" for k, v in values.items() if v is not None]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def workbench_version(status):
    version = status.get("workbenchVersion")
    minimum = status.get("workbenchMinVersion", 4)
    return version if type(version) is int and type(minimum) is int and minimum <= min(version, 5) else 0


_CONNECTION_MESSAGES = {
    "dir_not_found": ("目录不可用", "请选择安全的本机普通目录。", "请检查明文库和附件目录，不能使用链接、网络或工作台目录。"),
    "snapshot_changed": ("快照已变化", "读取期间快照发生变化。", "请在快照稳定后重试。"),
    "cli_not_found": ("未找到外部微信只读服务", "本机未找到已构建的外部 HTTP 服务。",
                      "可在向导中选择内置只读组件或导入微信记录。"),
    "bundled_unavailable": ("随包 wechat-cli 不可用", "未能启动只读组件。", "请修复安装或切换到内置 Python 引擎。"),
    "bundled_query_failed": ("随包 wechat-cli 读取失败", "快照查询未完成。", "请检查快照格式或切换到内置 Python 引擎。"),
    "node_missing": ("缺少 Node.js", "已找到 wechat-cli，但无法找到 Node.js。", "安装 Node.js 并加入 PATH 后重启。"),
    "service_offline": ("微信服务未就绪", "本机只读服务未启动或尚未就绪。", "检查服务地址，启动 wechat-cli 后重试。"),
    "port_occupied": ("微信服务端口异常", "本机端口已连接，但响应不符合 wechat-cli 接口。",
                      "检查端口占用、服务版本和访问设置后重试。"),
    "db_not_decrypted": ("微信数据库未就绪", "服务已运行，但没有可读取的已解密数据库。",
                         "请准备获授权的只读数据库副本，或使用「微信导出导入」。"),
    "wechat_not_running": ("无法取得微信数据库密钥", "未找到正在运行的微信进程，或未能读取只读密钥。",
                           "请先登录并保持 PC 微信 4.x 运行，再点击检测连接；工作台不会修改或发送消息。"),
    "decrypt_failed": ("微信数据库只读解密未完成", "未能从本机微信数据库生成完整的私有只读副本。",
                       "请确认微信已登录且数据目录属于当前账号，稍后重试。"),
    "live_query_failed": ("本机微信只读组件执行失败", "只读解密组件未能完成本次请求。",
                          "请检查安装完整性，或改用明文快照、外部只读服务。"),
    "account_unknown": ("无法识别微信账号", "服务未提供可确认的当前账号，或账号已发生变化。",
                        "请确认微信登录和数据库所属账号，重新读取目录。"),
    "ready": ("微信服务已连接", "服务和只读数据库已就绪。", "请核对当前账号的采集范围。"),
    "ready_empty_selection": ("已连接，尚未选择会话", "当前启用 0 个会话，默认不采集。",
                              "勾选需要的会话后点击「保存采集范围」。"),
}


def connection_state(state, **fields):
    title, detail, hint = _CONNECTION_MESSAGES[state]
    return dict(fields, code=state, title=title, detail=detail, action_hint=hint, can_import=True)


class WeChatConnectionError(ValueError):
    def __init__(self, diagnosis):
        self.diagnosis = diagnosis
        super().__init__(diagnosis["detail"])


def status_code(status):
    from .providers import wechat_account

    if not isinstance(status, dict) or type(status.get("hasData")) is not bool:
        return "port_occupied"
    try:
        if not status["hasData"] or int(status.get("dbCount") or 0) <= 0:
            return "db_not_decrypted"
    except (TypeError, ValueError, OverflowError):
        return "port_occupied"
    try:
        wechat_account(status)
    except ValueError:
        return "account_unknown"
    return "ready"


SNAPSHOT_MODES = ("native", "bundled", "live")


def native_mode(cfg):
    """Both local snapshot readers bypass HTTP service discovery and startup."""
    mode = cfg.get("wechat_reader_mode") or "auto"
    if mode not in ("auto", "http", *SNAPSHOT_MODES):
        raise ValueError("微信读取模式无效")
    return mode in SNAPSHOT_MODES or (mode == "auto" and bool(str(cfg.get("wechat_data_dir") or "").strip()))


def valid_local_url(url):
    try:
        return bool(_LOCAL_URL.fullmatch(url) and urllib.parse.urlsplit(url).port != 0)
    except ValueError:
        return False


_AUTH_FIELDS = ("wechat_db_auth_token", "wechat_db_token", "wechat_auth_token", "auth_token")


def reader_settings(worker_cfg, bridge_cfg=None):
    """Use the same endpoint and matching credentials for discovery and pulls."""
    bridge = getattr(bridge_cfg, "data", bridge_cfg)
    bridge = bridge if isinstance(bridge, dict) else {}
    cfg = {**bridge, **worker_cfg}
    bridge_url = str(bridge.get("wechat_db_url") or bridge.get("wechat_url")
                     or f"http://127.0.0.1:{cfg.get('wechat_db_port') or DEFAULT_WECHAT_CLI_PORT}").rstrip("/")
    url = str(worker_cfg.get("wechat_db_url") or worker_cfg.get("wechat_url") or bridge_url).rstrip("/")
    if url != bridge_url or any(key in worker_cfg for key in _AUTH_FIELDS):
        for key in _AUTH_FIELDS:
            if key not in worker_cfg:
                cfg.pop(key, None)
    cfg["wechat_db_url"] = url
    return cfg


def open_wechat_reader(worker_cfg=None, bridge_cfg=None, *, base_url="", http_client=None):
    if worker_cfg is None:
        from .auto_todo_worker import read_worker_config
        worker_cfg = read_worker_config()
    cfg = reader_settings(worker_cfg, bridge_cfg)
    if native_mode(cfg):
        from .wechat_sqlite_reader import NativeWeChatReader
        mode = cfg.get("wechat_reader_mode") or "native"
        if mode == "live":
            from .wechat_live import LiveWeChatReader
            return LiveWeChatReader(cfg.get("wechat_data_dir"), self_wxid=cfg.get("wechat_self_wxid"),
                                    media_dir=cfg.get("wechat_media_dir"))
        reader = NativeWeChatReader
        if mode == "bundled":
            from .wechat_cli_reader import BundledWeChatReader
            reader = BundledWeChatReader
        return reader(cfg.get("wechat_data_dir"), self_wxid=cfg.get("wechat_self_wxid"),
                      media_dir=cfg.get("wechat_media_dir"))
    configured_url = cfg["wechat_db_url"]
    url = (base_url or configured_url).rstrip("/")
    token = next((cfg[key] for key in _AUTH_FIELDS if cfg.get(key)), "") if url == configured_url else ""
    if not token and valid_local_url(url):
        directory = resolve_wechat_cli_dir(configured_dir=cfg.get("wechat_cli_dir", ""), remember=False)
        if isinstance(directory, Path):
            env = _parse_env_file(directory / ".env")
            if str(urllib.parse.urlsplit(url).port) == env.get("PORT", str(DEFAULT_WECHAT_CLI_PORT)):
                token = env.get("AUTH_TOKEN", "")
    return (http_client or WeChatDBClient)(base_url=url, auth_token=token)


def diagnose_wechat_connection(base_url="", cli_dir="", *, timeout=1.5, worker_cfg=None, data_dir=None,
                               reader_mode=None, self_wxid=None, media_dir=None):
    """Return only fixed messages, counts and locally generated timestamps."""
    if worker_cfg is None and not base_url and data_dir is None and reader_mode is None:
        from .auto_todo_worker import read_worker_config
        worker_cfg = read_worker_config()
    cfg = dict(worker_cfg or {})
    for key, value in (("data_dir", data_dir), ("reader_mode", reader_mode), ("self_wxid", self_wxid),
                       ("media_dir", media_dir), ("cli_dir", cli_dir or None)):
        if value is not None:
            cfg["wechat_" + key] = value
    if native_mode(cfg):
        from .wechat_sqlite_reader import SnapshotError
        mode = cfg.get("wechat_reader_mode") or "native"
        bundled = mode == "bundled"
        live = mode == "live"
        fields = dict(reader_mode="live" if live else "bundled" if bundled else "native",
                      has_cli=False, has_node=False, service_reachable=False,
                      snapshot_updated_at="", db_count=0, account_known=False)
        try:
            status = open_wechat_reader(cfg).get_status(timeout=timeout)
        except SnapshotError as exc:
            code = exc.code
        except (OSError, ValueError, sqlite3.Error, OverflowError):
            code = "db_not_decrypted"
        else:
            code = status_code(status)
            fields.update(service_reachable=True, has_node=bundled or live, has_cli=bundled or live,
                          snapshot_updated_at=status["snapshotMtime"],
                          db_count=status["dbCount"], account_known=code == "ready", needs_restart=False)
        report = connection_state(code, **fields)
        if code == "ready":
            title = ("随包微信组件 · 自动读取并解密已就绪" if live else
                     "随包 wechat-cli · 已就绪" if bundled else "内置微信只读引擎 · 已就绪")
            report.update(title=title, detail="已连接本机只读快照。" if not live else
                          "已从本机微信生成私有只读副本，原始数据库未修改。")
        elif code == "account_unknown":
            report.update(action_hint="请在向导中确认明文库所属的账号标识，检查是否与快照匹配。")
        elif code == "db_not_decrypted":
            report.update(detail="目录中没有可安全读取的明文 SQLite 快照。")
        return report
    has_cli = resolve_wechat_cli_dir(configured_dir=cli_dir, remember=False) is not None
    has_node = bool(find_node_executable())
    fields = dict(has_cli=has_cli, has_node=has_node, service_reachable=False, reader_mode="http",
                  snapshot_updated_at="", db_count=0, account_known=False)
    url = str(base_url or cfg.get("wechat_db_url") or cfg.get("wechat_url") or DEFAULT_WECHAT_URL).rstrip("/")
    if not valid_local_url(url):
        return connection_state("port_occupied", **fields)
    try:
        client = open_wechat_reader(cfg, base_url=url)
        if client.is_alive(timeout=timeout):
            status = client.get_status(timeout=timeout)
            code = status_code(status)
            fields["service_reachable"] = code != "port_occupied"
            if code in ("ready", "account_unknown"):
                fields.update(account_known=code == "ready", db_count=int(status["dbCount"]),
                              needs_restart=workbench_version(status) < 4)
            return connection_state(code, **fields)
        parsed = urllib.parse.urlsplit(url)
        if port_in_use(parsed.port or (443 if parsed.scheme == "https" else 80), parsed.hostname):
            return connection_state("port_occupied", **fields)
    except Exception:
        return connection_state("port_occupied", **fields)
    code = "cli_not_found" if not has_cli else "node_missing" if not has_node else "service_offline"
    return connection_state(code, **fields)


class WeChatDBClient:
    """HTTP client talking to local wechat-cli Web API (bypasses system VPN/HTTP proxies)."""

    def __init__(self, base_url: str = DEFAULT_WECHAT_URL, auth_token: str = "") -> None:
        self.base_url = base_url.rstrip("/")
        self.auth_token = auth_token.strip()
        self._rich_media = False
        self._opener = local_opener(_NoRedirect())

    def _local_url(self, method: str, path: str) -> str:
        if not _LOCAL_URL.fullmatch(self.base_url):
            raise PermissionError("仅允许访问本机 wechat-cli")
        reads = {"/api/health", "/api/status", "/api/sessions", "/api/messages", "/api/search",
                 "/api/stats", "/api/chat-stats", "/api/year-report", "/api/export"}
        if not (method == "GET" and path in reads or (method, path) == ("POST", "/api/refresh")):
            raise PermissionError("仅允许读取或刷新本机微信数据")
        return self.base_url + path

    def _headers(self, json_body: bool = False) -> dict[str, str]:
        h: dict[str, str] = {"Accept": "application/json"}
        if json_body:
            h["Content-Type"] = "application/json"
        if self.auth_token:
            h["Authorization"] = f"Bearer {self.auth_token}"
        return h

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> Any:
        url = self._local_url(method, path)
        if params:
            cleaned = {k: str(v) for k, v in params.items() if v is not None and v != ""}
            if cleaned:
                url = f"{url}?{urllib.parse.urlencode(cleaned)}"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers=self._headers(body is not None))
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                status = getattr(resp, "status", None)
                if path in ("/api/health", "/api/status") and isinstance(status, int) and status != 200:
                    raise ValueError("服务响应状态异常")
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            except (OSError, ValueError):
                err_body = ""
            raise RuntimeError(f"HTTP {exc.code} {path}: {err_body or exc.reason}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"无法连接本地 wechat-cli 服务 ({self.base_url}): {exc.reason}") from exc

    def _request_text(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> str:
        url = self._local_url("GET", path)
        if params:
            cleaned = {k: str(v) for k, v in params.items() if v is not None and v != ""}
            if cleaned:
                url = f"{url}?{urllib.parse.urlencode(cleaned)}"
        req = urllib.request.Request(url, method="GET", headers=self._headers(False))
        with self._opener.open(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="replace")

    def is_alive(self, timeout: float = 1.5) -> bool:
        try:
            data = self._request_json("GET", "/api/health", timeout=timeout)
            return isinstance(data, dict) and data.get("status") == "ok"
        except Exception:
            return False

    def get_status(self, timeout: float = 5.0) -> dict[str, Any]:
        self._rich_media = False
        data = self._request_json("GET", "/api/status", timeout=timeout)
        status = data if isinstance(data, dict) else {}
        caps = status.get("workbenchCapabilities", {})
        self._rich_media = workbench_version(status) >= 5 and (
            isinstance(caps, dict) and caps.get("richMedia") is True
            or isinstance(caps, list) and "richMedia" in caps
        )
        return status

    def refresh(self, timeout: float = 180.0) -> dict[str, Any]:
        return self._request_json("POST", "/api/refresh", body={}, timeout=timeout)

    def list_sessions(self, *, keyword: str = "", limit: int = 150, offset: int = 0) -> list[dict[str, Any]]:
        data = self._request_json(
            "GET",
            "/api/sessions",
            params={"keyword": keyword, "limit": limit, "offset": offset,"directory_only":1},
            timeout=15.0,
        )
        if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
            raise ValueError("wechat-cli 返回无效数据")
        return data

    def get_messages(
        self,
        talker_id: str,
        *,
        keyword: str = "",
        limit: int = 100,
        offset: int = 0,
        reverse: bool = True,
        start_time: int | None = None,
        end_time: int | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "talker_id": talker_id,
            "workbench": 1,
            "limit": limit,
            "offset": offset,
            "reverse": "true" if reverse else "false",
        }
        if self._rich_media:
            params["payload_version"] = 2
        if keyword:
            params["keyword"] = keyword
        if start_time is not None:
            params["start_time"] = int(start_time)
        if end_time is not None:
            params["end_time"] = int(end_time)
        data = self._request_json("GET", "/api/messages", params=params, timeout=20.0)
        if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
            raise ValueError("wechat-cli 返回无效数据")
        return data

    def search_messages(
        self,
        keyword: str,
        *,
        limit: int = 50,
        offset: int = 0,
        talker: str = "",
        start_time: int | None = None,
        end_time: int | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"keyword": keyword, "limit": limit, "offset": offset}
        if talker:
            params["talker"] = talker
        if start_time is not None:
            params["startTime"] = int(start_time)
        if end_time is not None:
            params["endTime"] = int(end_time)
        data = self._request_json("GET", "/api/search", params=params, timeout=25.0)
        return data if isinstance(data, list) else []

    def get_global_stats(self, timeout: float = 35.0) -> dict[str, Any]:
        data = self._request_json("GET", "/api/stats", timeout=timeout)
        return data if isinstance(data, dict) else {}

    def get_chat_stats(self, talker: str, timeout: float = 25.0) -> dict[str, Any]:
        data = self._request_json("GET", "/api/chat-stats", params={"talker": talker}, timeout=timeout)
        return data if isinstance(data, dict) else {}

    def get_year_report(self, year: int | None = None, timeout: float = 35.0) -> dict[str, Any]:
        params = {"year": year} if year else None
        data = self._request_json("GET", "/api/year-report", params=params, timeout=timeout)
        return data if isinstance(data, dict) else {}

    def export_chat(self, talker: str, fmt: str = "txt", timeout: float = 45.0) -> str:
        return self._request_text("/api/export", params={"talker": talker, "format": fmt}, timeout=timeout)


class WeChatCLIService:
    """Lifecycle manager for the bundled Node.js wechat-cli local server."""

    def __init__(self, project_root: Path | None = None, port: int = DEFAULT_WECHAT_CLI_PORT,
                 *, cli_dir: Path | None = None) -> None:
        self.cli_dir = cli_dir or resolve_wechat_cli_dir(project_root) or _bundled_cli(project_root)
        self.dist_entry = self.cli_dir / "dist" / "index.js"
        self.port = int(port)
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._proc: subprocess.Popen[Any] | None = None

    def is_built(self) -> bool:
        return self.dist_entry.is_file()

    def client(self) -> WeChatDBClient:
        env_vals = _parse_env_file(self.cli_dir / ".env")
        return WeChatDBClient(base_url=self.base_url, auth_token=env_vals.get("AUTH_TOKEN", ""))

    def ensure_env_file(self, *, auto_refresh_ms: int = 60000) -> Path:
        """Seed third_party/wechat-cli/.env with auto-detected paths while preserving user keys."""
        env_path = self.cli_dir / ".env"
        current = _parse_env_file(env_path)
        detected = detect_wechat_db_paths()

        if not current.get("WECHAT_DB_SRC_PATH") and detected.db_storage_dir:
            current["WECHAT_DB_SRC_PATH"] = detected.db_storage_dir
        if not current.get("WECHAT_PATH") and detected.wechat_exe:
            current["WECHAT_PATH"] = detected.wechat_exe
        if not current.get("SELF_WXID") and detected.self_wxid:
            current["SELF_WXID"] = detected.self_wxid
        current.setdefault("DATA_DIR", "decrypted")
        current.setdefault("PORT", str(DEFAULT_WECHAT_CLI_PORT))
        current.setdefault("AUTO_REFRESH_MS", str(auto_refresh_ms))

        self.cli_dir.mkdir(parents=True, exist_ok=True)
        _write_env_file(env_path, current)
        return env_path

    def start(self, wait_ready_sec: float = 7.0, *, detach: bool = False) -> tuple[bool, str]:
        cli = open_wechat_reader({"wechat_reader_mode": "http", "wechat_cli_dir": str(self.cli_dir)},
                                 base_url=self.base_url)
        if cli.is_alive(timeout=0.4):
            return True, "本地直连服务已在运行"
        host = "::1" if urllib.parse.urlsplit(self.base_url).hostname == "::1" else "127.0.0.1"
        if port_in_use(self.port, host):
            return False, f"端口 {self.port} 已被本机其他程序占用，无法启动 wechat-cli"
        if self.base_url.lower().startswith("https:"):
            return False, "本地 wechat-cli 仅支持以 HTTP 启动"
        if not self.is_built():
            return False, "未找到已构建的 wechat-cli，请检查目录配置"
        node = find_node_executable()
        if not node:
            return False, "未找到 Node.js，请确认已安装 Node.js >= 18。"
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if detach:
            flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        try:
            LOGS_DIR.mkdir(parents=True, exist_ok=True)
            with (LOGS_DIR / "wechat_cli.log").open("a", encoding="utf-8") as log:
                self._proc = subprocess.Popen(
                    [node, str(self.dist_entry), "web"], cwd=str(self.cli_dir),
                    env=dict(os.environ, HOST=host, PORT=str(self.port)),
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    close_fds=True, creationflags=flags,
                )
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"启动 wechat-cli 失败 ({type(exc).__name__})"
        if wait_ready_sec <= 0:
            return True, "已请求启动 wechat-cli"
        deadline = time.monotonic() + wait_ready_sec
        while (left := deadline - time.monotonic()) > 0:
            if cli.is_alive(timeout=min(0.8, left)):
                return True, "本地直连服务已启动"
            if self._proc.poll() is not None:
                return False, f"wechat-cli 提前退出 (exit={self._proc.returncode})，请查看 wechat_cli.log"
            time.sleep(min(0.25, max(0, deadline - time.monotonic())))
        return False, "等待 wechat-cli 启动超时，请查看 wechat_cli.log"

    def stop(self) -> None:
        if self._proc is not None:
            try:
                if self._proc.poll() is None:
                    self._proc.terminate()
                    try:
                        self._proc.wait(timeout=3.0)
                    except subprocess.TimeoutExpired:
                        self._proc.kill()
            except (OSError, subprocess.SubprocessError):
                pass
            self._proc = None


def ensure_wechat_cli_service(*, base_url: str = "", project_root: Path | None = None,
                              cli_dir: str = "", wait_ready_sec: float = 0.0,
                              detach: bool = False) -> tuple[bool, str]:
    url = (base_url or DEFAULT_WECHAT_URL).rstrip("/")
    if not _LOCAL_URL.fullmatch(url):
        return False, "仅允许访问本机 wechat-cli"
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
        if not port:
            raise ValueError
    except ValueError:
        return False, "wechat-cli 端口无效"
    directory = resolve_wechat_cli_dir(project_root, configured_dir=cli_dir) if cli_dir else None
    service = WeChatCLIService(project_root, port, cli_dir=directory)
    service.base_url = url
    return service.start(wait_ready_sec, detach=detach)


# ── Incremental WeChat DB -> ParsedBundle Sync ─────────────────────────────


def _parse_iso_to_unix(iso_str: str) -> int:
    if not iso_str:
        return 0
    s = iso_str.strip()
    try:
        return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
    except (OSError, OverflowError, ValueError):
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y/%m/%d %H:%M:%S"):
        try:
            return int(datetime.strptime(s[:19], fmt).timestamp())
        except (OSError, OverflowError, ValueError):
            continue
    return 0


def _format_msg_time(iso_str: str) -> str:
    ts = _parse_iso_to_unix(iso_str)
    if ts > 0:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
    return iso_str.replace("T", " ")[:19]


def session_display_name(session: dict[str, Any]) -> str:
    return (
        str(session.get("remark") or "").strip()
        or str(session.get("nickname") or "").strip()
        or str(session.get("alias") or "").strip()
        or str(session.get("username") or "未知会话").strip()
    )


def format_wechat_messages_as_text(messages: list[dict[str, Any]], session_title: str = "") -> str:
    """Convert wechat-cli message dicts into bridge's standard timestamped chat transcript."""
    lines: list[str] = []
    for m in messages:
        content = str(m.get("content") or "").strip()
        if not content:
            continue
        ts_label = _format_msg_time(str(m.get("time") or ""))
        if m.get("isSelf"):
            sender = "我"
        else:
            sender = str(m.get("sender") or session_title or m.get("talker") or "对方").strip()
        # Collapse embedded newlines gracefully while keeping readability
        lines.append(f"{sender} {ts_label}")
        lines.append(content)
        lines.append("")
    return "\n".join(lines).strip()


def build_bundle_from_wechat_messages(
    *,
    talker: str,
    session_name: str,
    messages: list[dict[str, Any]],
    bundles_root: Path = BUNDLES_DIR,
    source: str = "wechat_db",
) -> ParsedBundle:
    """Persist pulled wechat-cli messages as a first-class ParsedBundle."""
    transcript = format_wechat_messages_as_text(messages, session_title=session_name)
    now_tag = datetime.now().strftime("%m-%d %H:%M")
    title = f"[微信直连] {session_name} ({len(messages)}条 · {now_tag})"
    return build_bundle(
        bundles_root=bundles_root,
        source=source,
        title=title,
        text=transcript,
    )


def pull_incremental_wechat_bundles(
    client: WeChatDBClient,
    store: InboxStore,
    *,
    watch_sessions: list[str] | None = None,
    max_sessions: int = 8,
    lookback_hours: int = 24,
    do_refresh: bool = True,
    bundles_root: Path = BUNDLES_DIR,
    watermarks_path: Path = WATERMARKS_PATH,
    on_progress: Any = None,
) -> tuple[list[ParsedBundle], dict[str, Any]]:
    """Compatibility view over the authorized queue. No duplicate transcript on disk."""
    meta: dict[str, Any] = {
        "connected": False,
        "has_data": False,
        "refreshed": False,
        "sessions_checked": 0,
        "messages_pulled": 0,
        "error": "",
    }

    def emit(msg: str) -> None:
        if callable(on_progress):
            on_progress(msg)

    if not client.is_alive(timeout=2.0):
        meta["error"] = "微信只读数据源不可用"
        return [], meta
    meta["connected"] = True

    try:
        status = client.get_status(timeout=5.0)
    except Exception as exc:
        meta["error"] = type(exc).__name__
        return [], meta

    if not status.get("hasData") or int(status.get("dbCount") or 0) <= 0:
        meta["error"] = "微信明文数据库未就绪"
        return [], meta
    meta["has_data"] = True
    from .providers import wechat_account,any_selected
    try:
        account=wechat_account(status)
        with store._connect() as db:
            if not any_selected(db,"wechat",account):
                return [],meta
    except ValueError:
        meta["error"]="无法确定微信账号"
        return [],meta
    if do_refresh:
        try:
            emit("正在刷新本地微信最新聊天数据库...")
            r = client.refresh(timeout=120.0)
            meta["refreshed"] = bool(r.get("success", True))
        except Exception:
            meta["refreshed"] = False

    from . import ingestion
    from .parser import ChatMessage
    from .task_service import now
    try:
        result, cursors = ingestion.fetch(store,client,{}, {},lookback_hours,max_sessions,0)
        pending = ingestion.queued(store,account=result["account_key"])
        ingestion.save_json(watermarks_path,cursors)
    except Exception as exc:
        meta["error"] = type(exc).__name__
        return [],meta
    meta.update(account_key=result["account_key"],sessions_checked=result["sessions_checked"])
    created = []
    for conv in pending:
        messages = [ChatMessage(m["sender"],m["t"],m["text"]) for m in conv["messages"] if not m["batch_id"]]
        if messages:
            created.append(ParsedBundle(conv["source_id"],conv["name"],"wechat_db",now(),"","","","",messages))
            meta["messages_pulled"]+=len(messages)
    return created, meta


# ── AI Agent MCP Configuration Helpers (Claude Code / Codex / Antigravity) ─


def build_wechat_mcp_server_spec(project_root: Path) -> dict[str, Any]:
    """Return canonical stdio MCP server specification for bundled wechat-cli."""
    cli_dir = (project_root / "third_party" / "wechat-cli").resolve()
    entry = (cli_dir / "dist" / "index.js").resolve()
    node_exe = find_node_executable() or "node"
    env_file = _parse_env_file(cli_dir / ".env")
    detected = detect_wechat_db_paths()

    data_dir = env_file.get("DATA_DIR") or "decrypted"
    abs_data_dir = str((cli_dir / data_dir).resolve()) if not Path(data_dir).is_absolute() else data_dir
    env_map: dict[str, str] = {"DATA_DIR": abs_data_dir}
    src_path = env_file.get("WECHAT_DB_SRC_PATH") or detected.db_storage_dir
    if src_path:
        env_map["WECHAT_DB_SRC_PATH"] = src_path
    wx_path = env_file.get("WECHAT_PATH") or detected.wechat_exe
    if wx_path:
        env_map["WECHAT_PATH"] = wx_path
    self_wxid = env_file.get("SELF_WXID") or detected.self_wxid
    if self_wxid:
        env_map["SELF_WXID"] = self_wxid

    return {
        "command": node_exe,
        "args": [str(entry)],
        "env": env_map,
    }


def _default_mcp_paths() -> dict[str, Path]:
    home = Path.home()
    return {
        "claude": home / ".claude.json",
        "codex": home / ".codex" / "config.toml",
        "antigravity": home / ".gemini" / "config" / "mcp_config.json",
    }


def _backup_if_exists(path: Path) -> None:
    if path.is_file() and path.stat().st_size > 0:
        bak = path.with_suffix(path.suffix + ".wechat_bridge.bak")
        if not bak.exists():
            shutil.copy2(path, bak)


def _format_toml_value(val: Any) -> str:
    if isinstance(val, list):
        inner = ", ".join(json.dumps(str(x), ensure_ascii=False) for x in val)
        return f"[{inner}]"
    return json.dumps(str(val), ensure_ascii=False)


def _remove_toml_section(text: str, section_header: str) -> str:
    lines = text.splitlines()
    out: list[str] = []
    skipping = False
    target = f"[{section_header}]"
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if stripped == target:
                skipping = True
                continue
            skipping = False
        if not skipping:
            out.append(line)
    # Trim trailing excess blank lines
    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out) + ("\n" if out else "")


def get_mcp_clients_status(
    project_root: Path,
    *,
    path_overrides: dict[str, Path] | None = None,
) -> dict[str, dict[str, Any]]:
    """Inspect whether 'wechat-cli' MCP server is configured for Claude Code, Codex, and Antigravity."""
    paths = _default_mcp_paths()
    if path_overrides:
        paths.update(path_overrides)

    result: dict[str, dict[str, Any]] = {}
    for key, label in (
        ("claude", "Claude Code CLI"),
        ("codex", "Codex CLI / Desktop"),
        ("antigravity", "Antigravity"),
    ):
        p = paths[key]
        installed = False
        if p.is_file():
            try:
                raw = p.read_text(encoding="utf-8", errors="ignore").strip()
                if key == "codex":
                    installed = "[mcp_servers.wechat-cli]" in raw
                elif raw:
                    parsed = json.loads(raw)
                    servers = parsed.get("mcpServers") if isinstance(parsed, dict) else None
                    installed = isinstance(servers, dict) and "wechat-cli" in servers
            except Exception:
                installed = False
        result[key] = {
            "id": key,
            "name": label,
            "config_path": str(p),
            "file_exists": p.is_file(),
            "installed": installed,
        }
    return result


def install_mcp_client(
    client_id: str,
    project_root: Path,
    *,
    path_overrides: dict[str, Path] | None = None,
) -> tuple[bool, str]:
    """Safely register 'wechat-cli' MCP server into Claude Code, Codex, or Antigravity config."""
    paths = _default_mcp_paths()
    if path_overrides:
        paths.update(path_overrides)
    if client_id not in paths:
        return False, f"不支持的客户端：{client_id}"

    spec = build_wechat_mcp_server_spec(project_root)
    target = paths[client_id]
    target.parent.mkdir(parents=True, exist_ok=True)
    _backup_if_exists(target)

    try:
        if client_id == "codex":
            existing = target.read_text(encoding="utf-8") if target.is_file() else ""
            cleaned = _remove_toml_section(existing, "mcp_servers.wechat-cli")
            cleaned = _remove_toml_section(cleaned, "mcp_servers.wechat-cli.env")
            block_lines = [
                "",
                "[mcp_servers.wechat-cli]",
                f"command = {_format_toml_value(spec['command'])}",
                f"args = {_format_toml_value(spec['args'])}",
                "",
                "[mcp_servers.wechat-cli.env]",
            ]
            for ek, ev in spec["env"].items():
                block_lines.append(f"{ek} = {_format_toml_value(ev)}")
            new_text = cleaned.rstrip() + ("\n" if cleaned.strip() else "") + "\n".join(block_lines).lstrip("\n" if not cleaned.strip() else "") + "\n"
            target.write_text(new_text, encoding="utf-8")
            return True, f"已写入 Codex MCP 配置：{target}"

        # JSON clients: claude & antigravity
        data: dict[str, Any] = {}
        if target.is_file():
            raw = target.read_text(encoding="utf-8").strip()
            if raw:
                loaded = json.loads(raw)
                if isinstance(loaded, dict):
                    data = loaded
        servers = data.get("mcpServers")
        if not isinstance(servers, dict):
            servers = {}
            data["mcpServers"] = servers
        servers["wechat-cli"] = spec
        target.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return True, f"已写入 {client_id} MCP 配置：{target}"
    except Exception as exc:
        return False, f"写入 MCP 配置失败 ({target}): {exc}"


def uninstall_mcp_client(
    client_id: str,
    *,
    path_overrides: dict[str, Path] | None = None,
) -> tuple[bool, str]:
    """Remove 'wechat-cli' MCP entry without touching other user settings."""
    paths = _default_mcp_paths()
    if path_overrides:
        paths.update(path_overrides)
    if client_id not in paths:
        return False, f"不支持的客户端：{client_id}"

    target = paths[client_id]
    if not target.is_file():
        return True, "配置文件不存在，无需移除。"
    try:
        if client_id == "codex":
            existing = target.read_text(encoding="utf-8")
            cleaned = _remove_toml_section(existing, "mcp_servers.wechat-cli")
            cleaned = _remove_toml_section(cleaned, "mcp_servers.wechat-cli.env")
            target.write_text(cleaned, encoding="utf-8")
            return True, f"已从 Codex 移除 wechat-cli MCP：{target}"

        raw = target.read_text(encoding="utf-8").strip()
        if not raw:
            return True, "配置文件为空。"
        data = json.loads(raw)
        if isinstance(data, dict) and isinstance(data.get("mcpServers"), dict):
            data["mcpServers"].pop("wechat-cli", None)
            target.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return True, f"已从 {client_id} 移除 wechat-cli MCP：{target}"
    except Exception as exc:
        return False, f"移除失败：{exc}"
