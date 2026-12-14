"""Windows GUI entry. No process killing or portable, EXE-relative data files."""

import ctypes
import multiprocessing
import os
from pathlib import Path
import sys

from bridge.storage_paths import ROOTS, resolve_storage_roots


def configure_storage(install_dir, home, env):
    roots = resolve_storage_roots(install_dir=install_dir, home=home, env=env)
    env.update({ROOTS[name][0]: str(path) for name, path in roots.items()})
    return roots["bridge"]


def main():
    multiprocessing.freeze_support()
    try:
        if not any(os.environ.get(key, "").strip() for key, _ in ROOTS.values()):
            os.environ["BEIYANG_LAUNCHER_DEFAULTS"] = "1"
        root = configure_storage(Path(sys.executable).parent, Path.home(), os.environ)
        root.mkdir(parents=True, exist_ok=True)
        if not sys.argv[1:]:
            os.chdir(root)
    except (OSError, ValueError) as exc:
        message = str(exc) if isinstance(exc, ValueError) else "个人数据目录不可用。请检查磁盘和访问权限。"
        ctypes.windll.user32.MessageBoxW(None, message, "北洋工作台", 0x10)
        return 1

    # Windows Restart Manager coordinates replacement while the GUI shuts down.
    from run import main as start
    return start()


if __name__ == "__main__":
    raise SystemExit(main())
