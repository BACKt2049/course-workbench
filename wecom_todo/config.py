"""Configuration, runtime paths, and read-only WXWork local account discovery."""

from __future__ import annotations

from bridge.storage_paths import relocated_wecom_path, resolve_storage_roots
from bridge.json_files import read_object, write_json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

SQLITE_HEADER = b"SQLite format 3\x00"

VALID_SOURCE_MODES = ("auto", "callback", "local_db", "uia", "drop")

_WECOM_DB_PRIORITY = (
    "message.db",
    "message_plain.db",
    "session.db",
    "user.db",
    "contact.db",
)


def get_wecom_home_dir() -> Path:
    """Return isolated runtime data directory (`~/.wechat_agent_bridge` or `WECOM_TODO_HOME`)."""
    base = resolve_storage_roots()["wecom"]
    base.mkdir(parents=True, exist_ok=True)
    return base


def get_wecom_config_path() -> Path:
    """Return default WeCom JSON configuration file path."""
    return get_wecom_home_dir() / "wecom_config.json"


def get_default_drop_dir() -> Path:
    """Return default drop folder for exported WeCom chat logs/snapshots."""
    return get_wecom_home_dir() / "wecom_drop"


def get_default_inbox_db_path() -> Path:
    """Return default local SQLite inbox DB path for callback/webhook/clipboard messages."""
    return get_wecom_home_dir() / "wecom_inbox.db"


def _is_plaintext_sqlite(file_path: Path) -> bool:
    try:
        with open(file_path, "rb") as fh:
            return fh.read(len(SQLITE_HEADER)) == SQLITE_HEADER
    except OSError:
        return False


def _default_wxwork_roots() -> list[Path]:
    roots: list[Path] = []
    home = Path.home()
    candidates = [
        home / "Documents" / "WXWork",
        home / "OneDrive" / "Documents" / "WXWork",
        home / "Library" / "Containers" / "com.tencent.WeWorkMac" / "Data" / "Documents" / "Profiles",
    ]
    userprofile = os.environ.get("USERPROFILE", "").strip()
    if userprofile:
        up = Path(userprofile)
        candidates.append(up / "Documents" / "WXWork")
        candidates.append(up / "OneDrive" / "Documents" / "WXWork")

    seen: set[str] = set()
    for cand in candidates:
        key = str(cand).lower()
        if key not in seen:
            seen.add(key)
            roots.append(cand)
    return roots


def discover_wxwork_accounts(search_roots: list[Path] | None = None) -> list[dict[str, Any]]:
    """Scan standard Windows `~/Documents/WXWork/<uid>/Data` paths cleanly (strictly read-only).

    Returns a list of account dicts sorted with plaintext-DB accounts first:
        {
            "uid": str,
            "account_dir": str,
            "data_dir": str,
            "db_files": [{"name": str, "path": str, "size_bytes": int, "is_plaintext": bool}],
            "has_plaintext_db": bool,
            "has_encrypted_db": bool,
        }
    """
    roots = [Path(r) for r in search_roots] if search_roots is not None else _default_wxwork_roots()
    accounts: list[dict[str, Any]] = []
    seen_dirs: set[str] = set()

    for root in roots:
        if not root.is_dir():
            continue
        try:
            children = list(root.iterdir())
        except OSError:
            continue
        for acct_dir in children:
            if not acct_dir.is_dir():
                continue
            uid = acct_dir.name
            if uid.lower() in ("global", "cache", "log", "logs", "temp", "tmp", "update"):
                continue

            data_dir = acct_dir / "Data"
            if not data_dir.is_dir():
                # Some versions or user mirrors store DBs directly inside `<uid>/`
                if any(acct_dir.glob("*.db")):
                    data_dir = acct_dir
                else:
                    continue

            try:
                resolved_dir = str(data_dir.resolve())
            except OSError:
                resolved_dir = str(data_dir)
            dir_key = resolved_dir.lower()
            if dir_key in seen_dirs:
                continue
            seen_dirs.add(dir_key)

            db_files: list[dict[str, Any]] = []
            try:
                candidates = list(data_dir.glob("*.db")) + list(data_dir.glob("*.sqlite"))
            except OSError:
                candidates = []

            for db_file in candidates:
                if not db_file.is_file():
                    continue
                try:
                    size_bytes = int(db_file.stat().st_size)
                    resolved_db = str(db_file.resolve())
                except OSError:
                    size_bytes = 0
                    resolved_db = str(db_file)
                db_files.append(
                    {
                        "name": db_file.name,
                        "path": resolved_db,
                        "size_bytes": size_bytes,
                        "is_plaintext": _is_plaintext_sqlite(db_file),
                    }
                )

            def _db_sort_key(item: dict[str, Any]) -> tuple[int, int, int, str]:
                lname = item["name"].lower()
                prio = _WECOM_DB_PRIORITY.index(lname) if lname in _WECOM_DB_PRIORITY else 99
                return (0 if item["is_plaintext"] else 1, prio, -item["size_bytes"], lname)

            db_files.sort(key=_db_sort_key)
            has_plain = any(d["is_plaintext"] for d in db_files)
            has_enc = any(not d["is_plaintext"] for d in db_files)

            accounts.append(
                {
                    "uid": uid,
                    "account_dir": str(acct_dir),
                    "data_dir": resolved_dir,
                    "db_files": db_files,
                    "has_plaintext_db": has_plain,
                    "has_encrypted_db": has_enc,
                }
            )

    accounts.sort(
        key=lambda a: (
            not a["has_plaintext_db"],
            -len(a["db_files"]),
            a["uid"],
        )
    )
    return accounts


def _parse_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    raw = str(value).strip().lower()
    if raw in ("1", "true", "yes", "y", "on"):
        return True
    if raw in ("0", "false", "no", "n", "off"):
        return False
    return default


def _parse_str_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [x.strip() for x in value.replace("，", ",").split(",") if x.strip()]
    if isinstance(value, (list, tuple, set)):
        return [str(x).strip() for x in value if str(x).strip()]
    return []


def _normalize_url_path(path_str: str, default: str) -> str:
    raw = str(path_str or "").strip()
    if not raw:
        return default
    if not raw.startswith("/"):
        raw = "/" + raw
    return raw


@dataclass
class WeComConfig:
    """Configuration for WeCom (企业微信 / WXWork) read-only sources & callback receiver."""

    source_mode: str = "auto"  # "auto" | "callback" | "local_db" | "uia" | "drop"
    callback_host: str = "127.0.0.1"
    callback_port: int = 18796
    callback_path: str = "/wecom/callback"
    webhook_json_path: str = "/wecom/webhook"
    corp_id: str = ""
    token: str = ""
    encoding_aes_key: str = ""
    webhook_secret: str = ""
    wxwork_data_dir: str = ""
    db_key: str = ""
    header_skip_bytes: int = 0
    page_size: int = 4096
    kdf_iter: int = 64000
    hmac_alg: str = "HMAC_SHA512"
    kdf_alg: str = "PBKDF2_HMAC_SHA512"
    drop_dir: str = ""
    inbox_db_path: str = ""
    uia_enabled: bool = False
    clipboard_watch: bool = False
    include_private_chats: bool = True
    group_whitelist: list[str] = field(default_factory=list)
    group_blacklist: list[str] = field(default_factory=list)
    lookback_hours: int = 24

    def __post_init__(self) -> None:
        mode = str(self.source_mode or "auto").strip().lower()
        self.source_mode = mode if mode in VALID_SOURCE_MODES else "auto"
        self.callback_host = str(self.callback_host or "127.0.0.1").strip() or "127.0.0.1"
        try:
            self.callback_port = max(0, min(65535, int(self.callback_port)))
        except (TypeError, ValueError):
            self.callback_port = 18796
        self.callback_path = _normalize_url_path(self.callback_path, "/wecom/callback")
        self.webhook_json_path = _normalize_url_path(self.webhook_json_path, "/wecom/webhook")
        self.corp_id = str(self.corp_id or "").strip()
        self.token = str(self.token or "").strip()
        self.encoding_aes_key = str(self.encoding_aes_key or "").strip()
        self.webhook_secret = str(self.webhook_secret or "").strip()
        self.wxwork_data_dir = str(self.wxwork_data_dir or "").strip()
        self.db_key = str(self.db_key or "").strip()
        try:
            self.header_skip_bytes = max(0, int(self.header_skip_bytes))
        except (TypeError, ValueError):
            self.header_skip_bytes = 0
        try:
            self.page_size = int(self.page_size) or 4096
        except (TypeError, ValueError):
            self.page_size = 4096
        try:
            self.kdf_iter = max(1, int(self.kdf_iter))
        except (TypeError, ValueError):
            self.kdf_iter = 64000
        self.hmac_alg = str(self.hmac_alg or "HMAC_SHA512").strip() or "HMAC_SHA512"
        self.kdf_alg = str(self.kdf_alg or "PBKDF2_HMAC_SHA512").strip() or "PBKDF2_HMAC_SHA512"
        self.drop_dir = str(self.drop_dir or "").strip() or str(get_default_drop_dir())
        self.inbox_db_path = str(self.inbox_db_path or "").strip() or str(get_default_inbox_db_path())
        self.uia_enabled = _parse_bool(self.uia_enabled, default=False)
        self.clipboard_watch = _parse_bool(self.clipboard_watch, default=False)
        self.include_private_chats = _parse_bool(self.include_private_chats, default=True)
        self.group_whitelist = _parse_str_list(self.group_whitelist)
        self.group_blacklist = _parse_str_list(self.group_blacklist)
        try:
            self.lookback_hours = max(1, min(720, int(self.lookback_hours or 24)))
        except (TypeError, ValueError):
            self.lookback_hours = 24

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "WeComConfig":
        if not isinstance(data, dict):
            return cls()
        known = {f for f in cls.__dataclass_fields__}
        filtered = {k: v for k, v in data.items() if k in known and v is not None}
        return cls(**filtered)

    @property
    def is_callback_crypto_configured(self) -> bool:
        return bool(self.token and self.encoding_aes_key)

    def resolved_wxwork_data_dir(self) -> str:
        """Return configured `wxwork_data_dir` or auto-discover the best local account."""
        if self.wxwork_data_dir:
            return str(Path(self.wxwork_data_dir).expanduser())
        accounts = discover_wxwork_accounts()
        if accounts:
            return str(accounts[0]["data_dir"])
        return ""


_ENV_FIELD_MAP: tuple[tuple[str, str, str], ...] = (
    ("WECOM_SOURCE_MODE", "source_mode", "str"),
    ("WECOM_CALLBACK_HOST", "callback_host", "str"),
    ("WECOM_CALLBACK_PORT", "callback_port", "int"),
    ("WECOM_CALLBACK_PATH", "callback_path", "str"),
    ("WECOM_WEBHOOK_JSON_PATH", "webhook_json_path", "str"),
    ("WECOM_CORP_ID", "corp_id", "str"),
    ("WECOM_TOKEN", "token", "str"),
    ("WECOM_ENCODING_AES_KEY", "encoding_aes_key", "str"),
    ("WECOM_WEBHOOK_SECRET", "webhook_secret", "str"),
    ("WECOM_WXWORK_DATA_DIR", "wxwork_data_dir", "str"),
    ("WECOM_DB_KEY", "db_key", "str"),
    ("WECOM_DROP_DIR", "drop_dir", "str"),
    ("WECOM_INBOX_DB_PATH", "inbox_db_path", "str"),
    ("WECOM_UIA_ENABLED", "uia_enabled", "bool"),
    ("WECOM_CLIPBOARD_WATCH", "clipboard_watch", "bool"),
    ("WECOM_GROUP_WHITELIST", "group_whitelist", "list"),
    ("WECOM_GROUP_BLACKLIST", "group_blacklist", "list"),
    ("WECOM_LOOKBACK_HOURS", "lookback_hours", "int"),
)


def load_wecom_config(
    path: Path | str | None = None,
    *,
    apply_env: bool = True,
    auto_discover_wxwork: bool = False,
) -> WeComConfig:
    """Load `WeComConfig` from `wecom_config.json` and overlay `WECOM_*` environment variables."""
    cfg_path = Path(path).expanduser() if path is not None else get_wecom_config_path()
    merged = read_object(cfg_path)
    if path is None:
        for key, filename in (("inbox_db_path", "wecom_inbox.db"), ("drop_dir", "wecom_drop")):
            if key in merged:
                merged[key] = relocated_wecom_path(merged[key], filename)

    if apply_env:
        for env_key, field_name, kind in _ENV_FIELD_MAP:
            val = os.environ.get(env_key)
            if val is None or str(val).strip() == "":
                continue
            if kind == "int":
                try:
                    merged[field_name] = int(str(val).strip())
                except ValueError:
                    pass
            elif kind == "bool":
                merged[field_name] = _parse_bool(val, default=False)
            elif kind == "list":
                merged[field_name] = _parse_str_list(val)
            else:
                merged[field_name] = str(val).strip()

    cfg = WeComConfig.from_dict(merged)
    if auto_discover_wxwork and not cfg.wxwork_data_dir:
        discovered = cfg.resolved_wxwork_data_dir()
        if discovered:
            cfg.wxwork_data_dir = discovered
    return cfg


def save_wecom_config(
    cfg: WeComConfig | dict[str, Any],
    path: Path | str | None = None,
) -> Path:
    """Atomically persist `WeComConfig` to `wecom_config.json`."""
    cfg_path = Path(path).expanduser() if path is not None else get_wecom_config_path()
    normalized = cfg if isinstance(cfg, WeComConfig) else WeComConfig.from_dict(cfg)
    return write_json(cfg_path, normalized.to_dict(), settings=True)
