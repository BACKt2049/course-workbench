"""Configuration, isolated runtime paths, and local QQNT database discovery."""

from __future__ import annotations

import copy
from bridge.json_files import read_object, write_json
import os
from pathlib import Path
from typing import Any

SQLITE_HEADER = b"SQLite format 3\x00"


def default_config() -> dict[str, Any]:
    """Return a fresh deep copy of the default qq-todo-studio configuration."""
    return copy.deepcopy(
        {
            "qq_source_mode": "local_db",  # "local_db" | "onebot" | "auto"
            "local_db": {
                "db_path": "",
                "db_key": "",
                "header_skip_bytes": 1024,
                "page_size": 4096,
                "kdf_iter": 4000,
                "hmac_alg": "HMAC_SHA1",
                "kdf_alg": "PBKDF2_HMAC_SHA512",
                "include_private_chats": False,
            },
            "onebot": {
                "base_url": "http://127.0.0.1:3000",
                "access_token": "",
                "timeout_sec": 12,
                "max_groups": 40,
                "messages_per_group": 40,
                "include_private_chats": False,
            },
            "llm": {
                "provider": "ollama",
                "base_url": "http://127.0.0.1:11434",
                "model": "qwen2.5:7b",
                "api_key": "",
                "timeout_sec": 45,
                "keep_alive": "30s",
            },
            "sync": {
                "enabled": True,
                "interval_minutes": 15,
                "lookback_hours": 24,
                "auto_complete_from_chat": True,
                "group_whitelist": [],
                "group_blacklist": [],
            },
            "ui": {
                "theme": "qq_midnight",
                "start_mode": "both",
            },
        }
    )


def get_data_dir() -> Path:
    """Return isolated runtime data directory (`~/.qq-todo-studio` or `QQ_TODO_HOME`)."""
    override = os.environ.get("QQ_TODO_HOME", "").strip()
    if override:
        data_dir = Path(override).expanduser()
    else:
        data_dir = Path.home() / ".qq-todo-studio"
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def get_db_path() -> Path:
    """Return SQLite inbox database path inside the isolated data directory."""
    return get_data_dir() / "inbox.db"


def get_config_path() -> Path:
    """Return main JSON config path inside the isolated data directory."""
    return get_data_dir() / "config.json"


def get_ui_state_path() -> Path:
    """Return UI state JSON path (window geometry, zoom, theme) inside the data directory."""
    return get_data_dir() / "ui_state.json"


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def load_config(path: Path | None = None) -> dict[str, Any]:
    """Only a missing file may use defaults. Damaged scope settings require recovery."""
    cfg_path = Path(path) if path is not None else get_config_path()
    return _deep_merge(default_config(), read_object(cfg_path))


def save_config(cfg: dict[str, Any], path: Path | None = None) -> Path:
    """Atomically merge with defaults and persist configuration JSON."""
    cfg_path = Path(path) if path is not None else get_config_path()
    merged = _deep_merge(default_config(), cfg if isinstance(cfg, dict) else {})
    return write_json(cfg_path, merged, settings=True)


def _is_plaintext_sqlite(file_path: Path) -> bool:
    try:
        with open(file_path, "rb") as fh:
            return fh.read(len(SQLITE_HEADER)) == SQLITE_HEADER
    except OSError:
        return False


def _default_tencent_roots() -> list[Path]:
    roots: list[Path] = []
    home = Path.home()
    candidates = [
        home / "Documents" / "Tencent Files",
        home / "OneDrive" / "Documents" / "Tencent Files",
        home / "Library" / "Containers" / "com.tencent.qq" / "Data" / "Library" / "Application Support" / "QQ",
    ]
    userprofile = os.environ.get("USERPROFILE", "").strip()
    if userprofile:
        up = Path(userprofile)
        candidates.append(up / "Documents" / "Tencent Files")
        candidates.append(up / "OneDrive" / "Documents" / "Tencent Files")

    seen: set[str] = set()
    for c in candidates:
        key = str(c).lower()
        if key not in seen:
            seen.add(key)
            roots.append(c)
    return roots


def detect_qq_nt_dbs(search_roots: list[Path] | None = None) -> list[dict[str, Any]]:
    """Scan standard Windows QQNT database locations for `nt_msg.db` and `nt_msg_plain.db`.

    Returns a list of dicts:
        `{"path": str, "uin": str, "size_bytes": int, "is_plaintext": bool}`
    """
    roots = [Path(r) for r in search_roots] if search_roots is not None else _default_tencent_roots()
    found: list[dict[str, Any]] = []
    seen_paths: set[str] = set()

    for root in roots:
        if not root.is_dir():
            continue
        try:
            account_dirs = list(root.iterdir())
        except OSError:
            continue
        for acct_dir in account_dirs:
            if not acct_dir.is_dir():
                continue
            uin = acct_dir.name
            nt_db_dir = acct_dir / "nt_qq" / "nt_db"
            if not nt_db_dir.is_dir():
                continue
            for filename in ("nt_msg_plain.db", "nt_msg.db"):
                db_file = nt_db_dir / filename
                if not db_file.is_file():
                    continue
                try:
                    resolved = str(db_file.resolve())
                except OSError:
                    resolved = str(db_file)
                norm_key = resolved.lower()
                if norm_key in seen_paths:
                    continue
                seen_paths.add(norm_key)
                try:
                    size_bytes = int(db_file.stat().st_size)
                except OSError:
                    size_bytes = 0
                found.append(
                    {
                        "path": resolved,
                        "uin": uin,
                        "size_bytes": size_bytes,
                        "is_plaintext": _is_plaintext_sqlite(db_file),
                    }
                )

    found.sort(key=lambda item: (not item["is_plaintext"], -item["size_bytes"], item["path"]))
    return found
