"""Windows GUI entry. No process killing or portable, EXE-relative data files."""

import ctypes
import multiprocessing
import os
from pathlib import Path
import sys

from bridge.storage_paths import ROOTS, resolve_storage_roots


MUTEX_NAME = "Local\\BeiyangWorkbenchDesktop"
ERROR_ALREADY_EXISTS = 183

_CLI_FLAGS = frozenset({
    "--task-api",
    "--detect",
    "--check-update",
    "--update",
    "--setup-mcp",
    "--remove-mcp",
    "--ingest",
    "--ingest-manifest",
    "--text",
    "--wecom-callback",
    "--sync-wechat-once",
    "--backup",
    "--restore",
    "--course-import",
    "--web",
    "--task-mcp",
    "--agent-skill",
    "--pair",
    "--devices",
    "--revoke",
    "-h",
    "--help",
    "wecom-gateway",
})


def configure_storage(install_dir, home, env):
    roots = resolve_storage_roots(install_dir=install_dir, home=home, env=env)
    env.update({ROOTS[name][0]: str(path) for name, path in roots.items()})
    return roots["bridge"]


def _is_gui_launch(argv):
    for arg in argv:
        token = str(arg or "").strip()
        if token in _CLI_FLAGS or token.split("=", 1)[0] in _CLI_FLAGS:
            return False
    return True


def _focus_existing_window():
    """Best-effort activation of an existing BeiyangWorkbench desktop window."""
    try:
        from bridge import win_integration

        hwnd = win_integration._find_window_for_app(process_name="BeiyangWorkbench.exe", title_hint="工作台")
        if hwnd and win_integration.bring_window_to_front(hwnd):
            return True
    except Exception:
        pass

    if os.name != "nt" or not hasattr(ctypes, "windll"):
        return False
    try:
        import ctypes.wintypes as wt

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        current_pid = os.getpid()
        found = []

        @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        def enum_cb(hwnd, _lparam):
            pid = wt.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if not pid.value or pid.value == current_pid:
                return True
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, len(buf))
            title = buf.value
            proc_handle = kernel32.OpenProcess(0x1000, False, pid.value)
            img_name = ""
            if proc_handle:
                try:
                    pbuf = ctypes.create_unicode_buffer(512)
                    psize = wt.DWORD(len(pbuf))
                    if kernel32.QueryFullProcessImageNameW(proc_handle, 0, pbuf, ctypes.byref(psize)):
                        img_name = Path(pbuf.value).name.lower()
                finally:
                    kernel32.CloseHandle(proc_handle)
            if img_name == "beiyangworkbench.exe" or "待办工作台" in title or "北洋工作台" in title:
                found.append(hwnd)
                return False
            return True

        user32.EnumWindows(enum_cb, 0)
        if found:
            hwnd = found[0]
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            user32.SetForegroundWindow(hwnd)
            return True
    except Exception:
        return False
    return False


def acquire_single_instance(
    *,
    argv=None,
    env=None,
    mutex_name=MUTEX_NAME,
    kernel=None,
    get_last_error=None,
    focus_existing=None,
):
    """Acquire a per-session Windows mutex for GUI launches.

    Returns ``(acquired, guard)``. When another GUI instance already holds the
    mutex (`ERROR_ALREADY_EXISTS`), closes the duplicate handle, activates the
    existing window, and returns ``(False, None)`` so the caller exits cleanly.
    CLI invocations, offscreen test runs, and explicit ``--allow-multi`` runs
    bypass the single-instance block.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    environ = os.environ if env is None else env
    if (
        "--allow-multi" in args
        or environ.get("BEIYANG_ALLOW_MULTI", "").strip() == "1"
        or environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen"
        or not _is_gui_launch(args)
    ):
        return True, None

    if kernel is None:
        if os.name != "nt":
            return True, None
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        kernel.CreateMutexW.restype = ctypes.c_void_p
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel.CloseHandle.restype = ctypes.c_bool

    error_fn = ctypes.get_last_error if get_last_error is None else get_last_error
    if get_last_error is None and hasattr(ctypes, "set_last_error"):
        ctypes.set_last_error(0)
    handle = kernel.CreateMutexW(None, False, mutex_name)
    last_error = int(error_fn() or 0)
    if handle and last_error == ERROR_ALREADY_EXISTS:
        kernel.CloseHandle(ctypes.c_void_p(handle) if isinstance(handle, int) else handle)
        (focus_existing or _focus_existing_window)()
        return False, None
    return True, (kernel, handle) if handle else None


def release_single_instance(guard):
    if not guard:
        return
    kernel, handle = guard
    if handle:
        kernel.CloseHandle(ctypes.c_void_p(handle) if isinstance(handle, int) else handle)


def main():
    multiprocessing.freeze_support()
    raw_argv = list(sys.argv[1:])
    if "--allow-multi" in sys.argv[1:]:
        sys.argv = [sys.argv[0], *[arg for arg in sys.argv[1:] if arg != "--allow-multi"]]
    try:
        if not any(os.environ.get(key, "").strip() for key, _ in ROOTS.values()):
            os.environ["BEIYANG_LAUNCHER_DEFAULTS"] = "1"
        root = configure_storage(Path(sys.executable).parent, Path.home(), os.environ)
        root.mkdir(parents=True, exist_ok=True)
        if not sys.argv[1:]:
            os.chdir(root)
    except (OSError, ValueError) as exc:
        message = str(exc) if isinstance(exc, ValueError) else "个人数据目录不可用。请检查磁盘和访问权限。"
        if _is_gui_launch(raw_argv):
            ctypes.windll.user32.MessageBoxW(None, message, "北洋工作台", 0x10)
        elif sys.stderr is not None:
            print(message, file=sys.stderr)
        return 1

    acquired, guard = acquire_single_instance(argv=raw_argv, env=os.environ)
    if not acquired:
        return 0

    try:
        from run import main as start
        return start()
    finally:
        release_single_instance(guard)


if __name__ == "__main__":
    raise SystemExit(main())
