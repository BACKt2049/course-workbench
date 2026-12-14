"""One per-user pointer shared by the launcher and the three data stores."""

from collections.abc import Mapping
from datetime import datetime, timezone
from functools import lru_cache
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from .json_files import write_json


ROOTS = {
    "bridge": ("WECHAT_BRIDGE_DATA_DIR", ".wechat-agent-bridge"),
    "qq": ("QQ_TODO_HOME", ".qq-todo-studio"),
    "wecom": ("WECOM_TODO_HOME", ".wechat_agent_bridge"),
}


def storage_pointer_path(home: Path | None = None, env: Mapping[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    home = home or Path.home()
    if os.name == "nt":
        base = env.get("LOCALAPPDATA", "").strip() or home / "AppData" / "Local"
    else:
        base = env.get("XDG_CONFIG_HOME", "").strip() or home / ".config"
    return Path(base) / "BeiyangWorkbench" / "storage.json"


def read_storage_pointer(pointer_path: Path) -> dict | None:
    error = "storage.json 损坏或数据目录无效，已保留原文件，请检查后重试。"
    try:
        data = json.loads(pointer_path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError) as exc:
        raise ValueError(error) from exc
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
        raise ValueError(error)
    root = data.get("data_root")
    if not isinstance(root, str) or "\x00" in root or not Path(root).is_absolute():
        raise ValueError(error)
    if "updated_at" in data and not isinstance(data["updated_at"], str):
        raise ValueError(error)
    return data


def write_storage_pointer(data_root: Path, pointer_path: Path) -> Path:
    read_storage_pointer(pointer_path)
    if not data_root.is_absolute():
        raise ValueError("数据目录必须是绝对路径")
    root = data_root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=root):
        pass
    return write_json(pointer_path, {
        "version": 1, "data_root": str(root), "updated_at": datetime.now(timezone.utc).isoformat(),
    })


def resolve_storage_roots(*, install_dir: Path | None = None, home: Path | None = None,
                          env: Mapping[str, str] | None = None) -> dict[str, Path]:
    home = home or Path.home()
    env = os.environ if env is None else env
    overrides = {name: env.get(key, "").strip() for name, (key, _) in ROOTS.items()}
    pointer = None if all(overrides.values()) else read_storage_pointer(storage_pointer_path(home, env))
    roots = {}
    for name, (key, default) in ROOTS.items():
        if overrides[name]:
            raw = Path(overrides[name])
            path = home.joinpath(*raw.parts[1:]) if raw.parts[:1] == ("~",) else home / raw
        else:
            path = Path(pointer["data_root"]) / name if pointer else home / default
        path = path.resolve()
        if install_dir and path.is_relative_to(install_dir.resolve()):
            raise ValueError(f"请将 {key} 指向程序安装目录以外的个人数据文件夹。")
        if path in roots.values():
            raise ValueError("三个数据目录不能相同，请检查个人数据目录设置。")
        roots[name] = path
    return roots


def _root_id(path):
    return sha256(os.path.normcase(str(path)).encode("utf-8")).hexdigest()


@lru_cache(maxsize=8)
def _previous_wecom_roots(manifest, modified):
    data = json.loads(manifest.read_text(encoding="utf-8"))
    roots = data.get("wecom_roots", []) if isinstance(data, dict) else None
    if not isinstance(roots, list) or not all(isinstance(item, str) for item in roots):
        raise ValueError("迁移清单无效，请检查企微数据目录")
    return frozenset(roots)


def wecom_root_history(root):
    history = {_root_id(root)}
    manifest = root.parent / "migration_manifest.json"
    if root.name == "wecom" and manifest.is_file():
        history.update(_previous_wecom_roots(manifest, manifest.stat().st_mtime_ns))
    return history


def relocated_wecom_path(value, filename):
    """Saved settings can contain absolute defaults. Keep custom paths and config bytes intact."""
    if isinstance(value, str) and Path(value).name == filename:
        current = resolve_storage_roots()["wecom"]
        if _root_id(Path(value).parent) in wecom_root_history(current):
            return str(current / filename)
    return value
