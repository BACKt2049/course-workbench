"""Run the packaged wechat-cli workbench service over private one-shot pipes."""
from contextlib import ExitStack
from importlib.util import find_spec
import json
import os
from pathlib import Path
import subprocess
import sys

from .wechat_sqlite_reader import NativeWeChatReader, SnapshotError, snapshot_uri


def _components(relative):
    root = Path(__file__).resolve().parents[1]
    if getattr(sys, "frozen", False):
        driver = root / "playwright" / "driver"
        service = root / "wechat-cli" / relative
    else:
        package = find_spec("playwright")
        if not package or not package.origin:
            return None
        driver = Path(package.origin).parent / "driver"
        service = root / "third_party/wechat-cli/dist" / relative
    node = driver / ("node.exe" if os.name == "nt" else "node")
    return (node, service) if node.is_file() and service.is_file() else None


def components():
    return _components("workbench.mjs")


def prepare_components():
    return _components("prepare.mjs")


def _request(method, **params):
    assets = components()
    if not assets:
        raise SnapshotError("bundled_unavailable")
    node, service = assets
    # Never pass ambient Node options, service credentials, or model settings.
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TZ") if k in os.environ}
    try:
        result = subprocess.run(
            [node, "--no-warnings", service], cwd=service.parent, env=env,
            input=json.dumps(dict(method=method, **params)).encode(), stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=5 if method == "health" else 30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=True,
        )
        data = json.loads(result.stdout)
        if method == "health" and data == {"version": 5}:
            return data
        if method != "health" and isinstance(data, list) and all(isinstance(row, dict) for row in data):
            return data
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        raise SnapshotError("bundled_unavailable" if method == "health" else "bundled_query_failed") from None
    raise SnapshotError("bundled_unavailable")


class BundledWeChatReader(NativeWeChatReader):
    def get_status(self, timeout=5):
        if self._bound_account is None:
            _request("health")
        return dict(super().get_status(timeout), readerMode="bundled")

    def list_sessions(self, *, keyword="", limit=150, offset=0):
        files, _ = self._scan()
        if "session.db" not in files:
            raise SnapshotError("db_not_decrypted")
        if limit <= 0:
            return []
        with ExitStack() as stack:
            directory = {name: stack.enter_context(snapshot_uri(files[name + ".db"]))
                         for name in ("session", "contact") if name + ".db" in files}
            return _request("sessions", files=directory,
                            options=dict(keyword=keyword, limit=min(500, int(limit)), offset=max(0, int(offset))))

    def get_messages(self, talker_id, *, keyword="", limit=100, offset=0, reverse=True,
                     start_time=None, end_time=None):
        if not talker_id or limit <= 0:
            return []
        offset = max(0, int(offset))
        with self._message_page(offset, reverse) as (paths, contact, _), ExitStack() as stack:
            files = dict(shards=[stack.enter_context(snapshot_uri(path)) for path in paths])
            if contact:
                files["contact"] = stack.enter_context(snapshot_uri(contact))
            options = dict(keyword=keyword, limit=int(limit), offset=offset, reverse=reverse,
                           startTime=start_time, endTime=end_time)
            return _request("messages", files=files, talker=talker_id, options=options)
