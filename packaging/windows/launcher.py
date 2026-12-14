"""Windows GUI entry. No process killing or portable, EXE-relative data files."""

import ctypes
import multiprocessing
import os
from pathlib import Path
import sys


def configure_storage(install_dir, home, env):
    # Preserve the source app's per-user locations and explicit overrides.
    # Resolve relative overrides against the profile, never a shortcut's cwd.
    roots = {}
    for key, default in (
        ("WECHAT_BRIDGE_DATA_DIR", ".wechat-agent-bridge"),
        ("QQ_TODO_HOME", ".qq-todo-studio"),
        ("WECOM_TODO_HOME", ".wechat_agent_bridge"),
    ):
        raw = Path(env.get(key, "").strip() or default).expanduser()
        path = (home / raw).resolve()
        if path.is_relative_to(install_dir.resolve()):
            raise ValueError(f"请将 {key} 指向程序安装目录以外的个人数据文件夹。")
        roots[key] = str(path)
    if len({Path(p) for p in roots.values()}) != len(roots):
        raise ValueError("三个数据目录不能相同，请检查个人数据目录设置。")
    env.update(roots)
    return Path(roots["WECHAT_BRIDGE_DATA_DIR"])


def main():
    multiprocessing.freeze_support()
    try:
        root = configure_storage(Path(sys.executable).parent, Path.home(), os.environ)
        root.mkdir(parents=True, exist_ok=True)
        if not sys.argv[1:]:
            os.chdir(root)
    except (OSError, ValueError) as exc:
        message = str(exc) if isinstance(exc, ValueError) else "个人数据目录不可用。请检查磁盘和访问权限。"
        ctypes.windll.user32.MessageBoxW(None, message, "北洋工作台", 0x10)
        return 1

    # Inno Setup checks this handle before replacing files during an upgrade.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.restype = ctypes.c_void_p
    handle = kernel.CreateMutexW(None, False, "Local\\BeiyangWorkbenchDesktop")
    try:
        from run import main as start
        return start()
    finally:
        if handle:
            kernel.CloseHandle(ctypes.c_void_p(handle))


if __name__ == "__main__":
    raise SystemExit(main())
