"""Local, user-initiated handoffs. Only trusted host configuration supplies argv."""

import ctypes
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import NamedTuple
from urllib.parse import quote, urlencode


class Target(NamedTuple):
    label: str
    kind: str
    hint: str
    commands: tuple = ()
    trust: str = "external"


TARGETS = {
    "codex_desktop": Target("Codex Desktop", "deeplink", "在新对话中核对指令后自行发送。"),
    "codex_cli": Target("Codex CLI", "cli", "在终端启动交互会话，直接提交指令和所选图片。", ("codex",)),
    "claude_code": Target("Claude Code", "cli", "在终端启动 Claude 并直接提交交接指令。", ("claude",)),
    "antigravity": Target("Antigravity", "editor", "打开目录后，在对话中粘贴指令。", ("antigravity", "agy")),
    "cursor": Target("Cursor", "editor", "打开目录后，在对话中粘贴指令。", ("cursor",)),
    "vscode": Target("VS Code", "editor", "打开目录后，在对话中粘贴指令。", ("code",)),
    "folder": Target("本地文件夹", "folder", "在文件管理器中打开本次交接目录。", trust="local"),
    "clipboard": Target("剪贴板", "clipboard", "复制目录、已选材料清单和交接指令。", trust="local"),
    "custom": Target("自定义命令", "cli", "在交接目录执行已配置的本机命令。"),
}


def target(key):
    if not isinstance(key, str) or key not in TARGETS:
        raise ValueError("请选择已注册的交接目标")
    return TARGETS[key]


def _custom():
    try:
        args = json.loads(os.environ.get("WECHAT_BRIDGE_HANDOFF_COMMAND", "[]"))
    except (ValueError, RecursionError):
        return []
    if not isinstance(args, list) or not all(isinstance(s, str) and "\0" not in s for s in args):
        return []
    return args


def _codex_protocol():
    if os.name == "nt":
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, "codex") as key:
                winreg.QueryValueEx(key, "URL Protocol")
            return True
        except OSError:
            return False
    if sys.platform == "darwin":
        return Path("/Applications/Codex.app").is_dir()
    try:
        return bool(subprocess.check_output(
            ["xdg-mime", "query", "default", "x-scheme-handler/codex"],
            stderr=subprocess.DEVNULL, timeout=2,
        ).strip())
    except (OSError, subprocess.SubprocessError):
        return False


def _command(key):
    if key == "custom":
        args = _custom()
        if args and (exe := shutil.which(args[0])):
            return [os.path.abspath(exe), *args[1:]]
    for name in target(key).commands:
        if exe := shutil.which(name):
            return [os.path.abspath(exe)]
    return []


def targets():
    result = []
    for key, item in TARGETS.items():
        hint, available = item.hint, True
        if item.kind in ("cli", "editor") and not _command(key):
            available = False
            if key == "custom":
                hint = ('设置环境变量 WECHAT_BRIDGE_HANDOFF_COMMAND 为 JSON 参数数组并重启工作台，'
                        '例如 ["my-agent","{path}","{prompt_file}"]，也支持 {prompt}。')
            else:
                hint = f"请安装 {item.label}，将 {' 或 '.join(item.commands)} 加入 PATH 并重启工作台。"
        elif key == "codex_desktop" and not _codex_protocol():
            available, hint = False, "请安装 Codex Desktop 并注册 codex:// 链接，或选择 Codex CLI。"
        elif key == "folder" and os.name != "nt" and not shutil.which(_opener()):
            available, hint = False, "请安装系统目录打开工具，或使用剪贴板复制路径。"
        result.append(dict(id=key, label=item.label, kind=item.kind, trust=item.trust,
                           available=available, hint=hint))
    return result


def deeplink(path, prompt):
    return "codex://threads/new?" + urlencode({"path": str(path), "prompt": prompt}, quote_via=quote)


def clipboard_text(path, prompt, files):
    return f"工作目录：{path}\n材料清单：\n" + "\n".join(f"- {f}" for f in files) + "\n" + prompt


def copy_text(text):
    """Use Windows Unicode clipboard directly. The web client can also copy the payload."""
    if os.name != "nt":
        return False
    user, kernel = ctypes.windll.user32, ctypes.windll.kernel32
    ptr = ctypes.c_void_p
    kernel.GlobalAlloc.restype = kernel.GlobalLock.restype = user.SetClipboardData.restype = ptr
    user.GetDesktopWindow.restype = ptr
    if not user.OpenClipboard(ptr(user.GetDesktopWindow())):
        return False
    handle = None
    try:
        data = (text + "\0").encode("utf-16-le")
        handle = ptr(kernel.GlobalAlloc(2, len(data)))  # GMEM_MOVEABLE
        buffer = kernel.GlobalLock(handle)
        if not buffer:
            return False
        ctypes.memmove(buffer, data, len(data))
        kernel.GlobalUnlock(handle)
        if not user.EmptyClipboard() or not user.SetClipboardData(13, handle):  # CF_UNICODETEXT
            return False
        handle = None  # Windows owns this allocation now.
        return True
    finally:
        if handle:
            kernel.GlobalFree(handle)
        user.CloseClipboard()


def _opener():
    return "open" if sys.platform == "darwin" else "xdg-open"


def check_batch_args(args):
    # Windows may route .cmd/.bat through cmd.exe even with shell=False.
    for arg in args:
        if re.search(r'[%!^&|<>"\r\n]', arg) or (" " not in arg and re.search(r"[()]", arg)):
            raise ValueError("批处理启动器无法安全传递这些参数，请改用可执行文件。")


def _spawn(args, cwd=None, interactive=False):
    flags = 0
    if os.name == "nt":
        if Path(args[0]).suffix.lower() in (".bat", ".cmd"):
            check_batch_args(args)
        flags = subprocess.CREATE_NEW_CONSOLE if interactive else subprocess.CREATE_NO_WINDOW
    elif interactive and not (sys.stdin and sys.stdin.isatty()):
        terminal = shutil.which("x-terminal-emulator") or shutil.which("xterm")
        if not terminal:
            raise ValueError("没有可用的交互终端，请从终端启动工作台。")
        args = [terminal, "-e", *args]
    process = subprocess.Popen(args, cwd=cwd, shell=False, creationflags=flags)
    try:
        if process.wait(timeout=0.2):
            raise OSError("启动器退出")
    except subprocess.TimeoutExpired:
        pass


def open_path(value):
    if os.name == "nt":
        os.startfile(str(value))
    else:
        _spawn([_opener(), str(value)])


def launch(key, path, prompt, files, images=()):
    """Return an explicit outcome, including copyable instructions on launch failure."""
    item = target(key)
    text = clipboard_text(path, prompt, files)
    result = dict(opened=False, copied=False, clipboard_text=text, fallback="", error="")
    try:
        if key == "clipboard":
            result["copied"] = copy_text(text)
            result["clipboard_ready"] = True
            return result
        if key == "folder":
            open_path(path)
        elif key == "codex_desktop":
            open_path(deeplink(path, prompt))
        else:
            args = _command(key)
            if not args:
                raise ValueError(f"未找到 {item.label}，请检查安装和命令配置。")
            if key == "custom":
                values = dict(path=str(path), prompt=prompt, prompt_file=str(path / "handoff.md"))
                args = [args[0], *(re.sub(r"\{(path|prompt|prompt_file)\}", lambda m: values[m[1]], a)
                                    for a in args[1:])]
            elif item.kind == "editor":
                args.append(".")
                result["copied"] = copy_text(text)
                result["clipboard_ready"] = True
            else:
                if key == "codex_cli":
                    for image in images:
                        args.extend(["-i", image])
                    args.append("--")
                args.append(prompt)
            _spawn(args, cwd=path, interactive=item.kind == "cli")
        result["opened"] = True
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        result["error"] = str(exc) if isinstance(exc, ValueError) else f"未能启动 {item.label}，请检查安装和权限。"
        if key not in ("folder", "clipboard"):
            try:
                open_path(path)
                result["fallback"] = "folder"
                return result
            except (OSError, ValueError, subprocess.SubprocessError):
                result["error"] += " 交接目录也未能打开。"
        result.update(fallback="clipboard", clipboard_ready=True)
    return result
