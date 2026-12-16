"""Explicit, read-only snapshot preparation for a local WeChat 4.x database.

The helper runs only after the user selects this data source. It scans the
running WeChat process memory for the SQLCipher key, decrypts into a private
cache under the workbench data directory, and never writes to the source.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
from datetime import datetime, timezone

from . import wechat_cli_reader
from .config import DATA_DIR
from .json_files import read_object, write_json
from .wechat_sqlite_reader import NativeWeChatReader, SnapshotError, _plain, local_directory

CACHE_ROOT = DATA_DIR / "wechat-live"


def available() -> bool:
    return os.name == "nt" and wechat_cli_reader.prepare_components() is not None


def source_id(source: Path) -> str:
    return hashlib.sha256(str(source.resolve()).casefold().encode("utf-8")).hexdigest()[:32]


def infer_account(source: Path) -> str:
    folder = source.parent.name
    match = re.match(r"^(.+)_[0-9a-fA-F]{4}$", folder)
    return match.group(1) if match else folder


def normalize_source(value) -> Path:
    path = local_directory(value)
    nested = path / "db_storage"
    if path.name.lower() != "db_storage" and nested.is_dir():
        path = local_directory(nested)
    return path


def _source_signature(source: Path):
    rows = []
    try:
        for base, dirs, names in os.walk(source):
            dirs[:] = [d for d in dirs if not _is_reparse(Path(base) / d)]
            for name in names:
                path = Path(base) / name
                if not (name.lower().endswith(".db") or name.lower().endswith(".db-wal")):
                    continue
                info = _plain(path)
                with path.open("rb") as stream:
                    header = stream.read(32)
                rows.append((path.relative_to(source).as_posix(), info.st_size, info.st_mtime_ns,
                             hashlib.sha256(header).hexdigest()))
    except (OSError, ValueError) as exc:
        raise SnapshotError("dir_not_found") from exc
    return [list(row) for row in sorted(rows)]


def _is_reparse(path: Path) -> bool:
    try:
        return bool(getattr(path.lstat(), "st_file_attributes", 0)
                    & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    except OSError:
        return False


def _cache_paths(source: Path):
    CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    try:
        _plain(CACHE_ROOT, directory=True)
    except (OSError, SnapshotError) as exc:
        raise SnapshotError("dir_not_found") from exc
    ident = source_id(source)
    return CACHE_ROOT / ident, CACHE_ROOT / (ident + ".json"), CACHE_ROOT / (ident + ".keys.json")


def _manifest_matches(signature, manifest) -> bool:
    try:
        return manifest.get("signature") == signature
    except AttributeError:
        return False


def _cache_complete(cache: Path) -> bool:
    try:
        session = cache / "session" / "session.db"
        contact = cache / "contact" / "contact.db"
        message = cache / "message"
        return (session.is_file() and contact.is_file() and message.is_dir() and
                any(p.name.lower().startswith("message") and p.suffix == ".db" for p in message.iterdir()))
    except OSError:
        return False


def _load_keys(path: Path):
    try:
        saved = read_object(path)
        protected = saved.get("protected")
        if not isinstance(protected, str) or not protected:
            return {}
        from .model_profiles import unprotect_secret
        value = unprotect_secret(protected)
        parsed = json.loads(value) if value else {}
        return parsed if isinstance(parsed, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _save_keys(path: Path, keys) -> None:
    if not keys:
        return
    try:
        from .model_profiles import protect_secret
        protected = protect_secret(json.dumps(keys, ensure_ascii=False))
        write_json(path, {"protected": protected}, settings=True)
    except (OSError, ValueError):
        # A cache miss only triggers another explicit key scan; never write keys in plaintext.
        pass


def _clear_cache(cache: Path) -> None:
    if not cache.exists():
        cache.mkdir(parents=True, exist_ok=False)
        return
    _plain(cache, directory=True)
    shutil.rmtree(cache)
    cache.mkdir(parents=True, exist_ok=False)


def _request(source: Path, cache: Path, keys) -> dict:
    assets = wechat_cli_reader.prepare_components()
    if not assets:
        raise SnapshotError("bundled_unavailable")
    node, helper = assets
    # Never pass ambient Node options, service credentials, or model settings.
    # The helper shells out to Windows `tasklist` to locate Weixin.exe; without a
    # minimal system PATH it silently reports that Weixin is not running even when
    # it is. Pass only Windows' own directories, never the caller's PATH.
    system_root = (
        os.environ.get("SystemRoot")
        or os.environ.get("SYSTEMROOT")
        or os.environ.get("WINDIR")
        or r"C:\Windows"
    )
    system32 = os.path.join(system_root, "System32")
    env = {k: os.environ[k] for k in ("TEMP", "TMP", "TZ") if k in os.environ}
    env.update(
        SYSTEMROOT=system_root,
        WINDIR=system_root,
        COMSPEC=os.path.join(system32, "cmd.exe"),
        PATH=os.pathsep.join((system32, system_root, os.path.join(system32, "WindowsPowerShell", "v1.0"))),
    )
    payload = {"method": "prepare", "source": str(source), "out": str(cache), "keys": keys}
    try:
        result = subprocess.run(
            [node, "--no-warnings", helper], cwd=helper.parent, env=env,
            input=json.dumps(payload).encode("utf-8"), stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=180,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False,
        )
        data = json.loads(result.stdout.decode("utf-8", "replace") or "{}")
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        raise SnapshotError("live_query_failed") from None
    if not isinstance(data, dict):
        raise SnapshotError("live_query_failed")
    if data.get("ok"):
        return data
    reason = data.get("reason")
    raise SnapshotError({"no_keys": "wechat_not_running", "key_extract_failed": "wechat_not_running",
                         "decrypt_failed": "decrypt_failed", "no_database": "db_not_decrypted",
                         "source_missing": "dir_not_found"}.get(reason, "live_query_failed"))


def prepare_snapshot(source_dir, *, force=False) -> dict:
    """Decrypt the current source snapshot into the private cache if it changed."""
    if os.name != "nt":
        raise SnapshotError("bundled_unavailable")
    source = normalize_source(source_dir)
    cache, manifest_path, keys_path = _cache_paths(source)
    signature = _source_signature(source)
    try:
        manifest = read_object(manifest_path)
    except (OSError, ValueError):
        manifest = {}
    if not force and _manifest_matches(signature, manifest) and _cache_complete(cache):
        return {"cache_dir": cache, "db_count": int(manifest.get("dbCount") or 0),
                "updated_at": str(manifest.get("preparedAt") or "")}
    _clear_cache(cache)
    keys = _load_keys(keys_path)
    result = _request(source, cache, keys)
    if not result.get("ok"):
        raise SnapshotError("decrypt_failed")
    if isinstance(result.get("keys"), dict) and result["keys"]:
        _save_keys(keys_path, result["keys"])
    if not _cache_complete(cache):
        raise SnapshotError("decrypt_failed")
    stamp = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    write_json(manifest_path, {"signature": signature, "dbCount": int(result.get("dbCount") or 0),
                               "preparedAt": stamp}, settings=True)
    return {"cache_dir": cache, "db_count": int(result.get("dbCount") or 0), "updated_at": stamp}


def auto_configure_installed() -> bool:
    """First-run convenience for the installed app only: preset the live source.

    This writes only the data-source configuration; it never selects a
    conversation, reads message bodies, or changes an explicit existing source.
    """
    if os.name != "nt" or not getattr(sys, "frozen", False) or not available():
        return False
    if os.environ.get("WECHAT_BRIDGE_DISABLE_AUTO_WECHAT") == "1":
        return False
    from . import auto_todo_worker as worker
    from . import wechat_db_client
    DEFAULT_WECHAT_URL = wechat_db_client.DEFAULT_WECHAT_URL

    try:
        cfg = worker.read_worker_config()
    except ValueError:
        return False
    if cfg.get("onboarding_completed") or cfg.get("wechat_auto_source_disabled"):
        return False
    if any(cfg.get(key) for key in ("wechat_reader_mode", "wechat_data_dir", "wechat_db_url", "wechat_cli_dir")):
        return False
    if str(cfg.get("wechat_url") or "").strip().rstrip("/") not in ("", DEFAULT_WECHAT_URL):
        return False
    detected = wechat_db_client.detect_wechat_db_paths().db_storage_dir
    if not detected:
        return False
    try:
        source = normalize_source(detected)
    except SnapshotError:
        return False
    cfg = dict(cfg, wechat_reader_mode="live", wechat_data_dir=str(source),
               wechat_self_wxid=cfg.get("wechat_self_wxid") or infer_account(source))
    try:
        write_json(worker.WORKER_CONFIG_PATH, cfg, settings=True)
    except (OSError, ValueError):
        return False
    return True


class LiveWeChatReader(NativeWeChatReader):
    """Native reader over a freshly prepared private snapshot of local WeChat."""

    def __init__(self, data_dir, *, self_wxid="", media_dir=""):
        source = normalize_source(data_dir)
        cache, _, _ = _cache_paths(source)
        cache.mkdir(parents=True, exist_ok=True)
        self.source_dir = source
        super().__init__(cache, self_wxid=self_wxid or infer_account(source), media_dir=media_dir,
                         allow_cache=True)

    def _prepare(self, *, force=False):
        prepare_snapshot(self.source_dir, force=force)

    def get_status(self, timeout=5):
        self._prepare()
        return dict(super().get_status(timeout), readerMode="live")

    def is_alive(self, timeout=1.5):
        try:
            self.get_status(timeout)
            return True
        except (OSError, ValueError, sqlite3.Error, OverflowError):
            return False

    def refresh(self, timeout=180):
        self._prepare(force=True)
        status = super().get_status(timeout)
        return dict(success=True, dbCount=status["dbCount"], snapshotMtime=status["snapshotMtime"])

    def list_sessions(self, *, keyword="", limit=150, offset=0):
        self._prepare()
        return super().list_sessions(keyword=keyword, limit=limit, offset=offset)

    def get_messages(self, talker_id, **kwargs):
        self._prepare()
        return super().get_messages(talker_id, **kwargs)
