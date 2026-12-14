"""Direct local WeChat 4.x database backend client (powered by bundled wechat-cli),
incremental sync puller, chat statistics fetcher, and AI Agent MCP config helper.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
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
                           location_path: Path | None = None) -> Path | None:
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
        if not getattr(sys, "frozen", False) and saved.get("cli_dir") != str(bundled):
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
        cli = WeChatDBClient(self.base_url)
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
        meta["error"] = "wechat-cli 本地服务未运行"
        return [], meta
    meta["connected"] = True

    try:
        status = client.get_status(timeout=5.0)
    except Exception as exc:
        meta["error"] = type(exc).__name__
        return [], meta

    if not status.get("hasData") or int(status.get("dbCount") or 0) <= 0:
        meta["error"] = "wechat-cli 尚未完成数据库解密"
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
