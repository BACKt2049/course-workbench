"""Zero-Admin-Privilege, Strictly Read-Only WeCom Clipboard & Windows UIA Reader.

Design invariants:
- ZERO mouse clicks, ZERO keyboard simulation, ZERO DLL injection, ZERO memory reading.
- Clipboard parser (`parse_wecom_clipboard_text`) works on any PC with zero admin privileges
  and handles multi-message WeCom PC chat copies, single notices, and bracketed formats.
- Optional Windows UIA snapshot (`capture_wecom_uia_snapshot`) only reads visible accessibility
  text nodes of `WXWork.exe` when explicitly opted in (`uia_enabled=True`), returning a clean
  empty list and actionable diagnostic hint whenever WXWork is not open.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import sys
import time
from datetime import datetime
from typing import Any

# Pattern 1: "张三 2026-12-06 10:30:00" or "张三(研发部) 2026/12/06 10:30" or "张三 10:30"
_WECOM_HEADER_RE = re.compile(
    r"^(?P<sender>[^\r\n:：\[\]]{1,48}?)\s+"
    r"(?P<dt>(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}\s+)?\d{1,2}:\d{2}(?::\d{2})?)\s*$"
)

# Pattern 2: "[2026-12-06 10:30:00] 张三: 内容" or "[10:30] 张三：内容"
_BRACKET_LINE_RE = re.compile(
    r"^\[(?P<dt>(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}\s+)?\d{1,2}:\d{2}(?::\d{2})?)\]\s*"
    r"(?P<sender>[^:：\[\]]{1,48}?)\s*[:：]\s*(?P<body>.*)$"
)

# Pattern 3: "张三: 内容" / "张三：内容" (inline chat copy without timestamps)
_INLINE_SPEAKER_RE = re.compile(
    r"^(?P<sender>[\u4e00-\u9fffa-zA-Z0-9_\-.（）()]{1,24})\s*[:：]\s*(?P<body>.+)$"
)

# Optional top chat title header: "# 产品研发组" or "【产品研发组】"
_CHAT_TITLE_RE = re.compile(r"^(?:#\s*|【)([^】\r\n]{1,60})(?:】)?\s*$")


def _parse_dt_str(dt_str: str, fallback_ts: int) -> int:
    raw = str(dt_str or "").strip().replace("/", "-")
    if not raw:
        return fallback_ts
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return int(datetime.strptime(raw, fmt).timestamp())
        except ValueError:
            continue
    # Time-only format ("10:30" or "10:30:00") anchored to fallback_ts's date
    base_dt = datetime.fromtimestamp(fallback_ts)
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            t = datetime.strptime(raw, fmt)
            combined = base_dt.replace(hour=t.hour, minute=t.minute, second=t.second, microsecond=0)
            return int(combined.timestamp())
        except ValueError:
            continue
    return fallback_ts


def _make_record(
    *,
    chat_name: str,
    sender_name: str,
    timestamp: int,
    text: str,
    source_mode: str = "wecom_clipboard",
    chat_type: str = "group",
) -> dict[str, Any]:
    clean_text = text.strip()
    clean_chat = chat_name.strip() or "企业微信群聊"
    clean_sender = sender_name.strip() or "企业成员"
    chat_id = "clip_" + hashlib.sha1(clean_chat.encode("utf-8")).hexdigest()[:12]
    digest = hashlib.sha1(
        f"{source_mode}|{clean_chat}|{clean_sender}|{timestamp}|{clean_text}".encode(
            "utf-8", errors="ignore"
        )
    ).hexdigest()[:16]
    return {
        "msg_id": f"wclip_{digest}",
        "platform": "wecom",
        "source_mode": source_mode,
        "chat_type": chat_type,
        "chat_id": chat_id,
        "chat_name": clean_chat,
        "group_id": chat_id,
        "group_name": clean_chat,
        "sender_id": clean_sender,
        "sender_name": clean_sender,
        "timestamp": int(timestamp),
        "msg_type": "text",
        "text": clean_text,
        "is_self": clean_sender in ("我", "本人", "Me", "me"),
    }


def parse_wecom_clipboard_text(
    raw_text: str,
    default_chat: str = "企业微信群聊",
    *,
    default_ts: int | None = None,
    source_mode: str = "wecom_clipboard",
) -> list[dict[str, Any]]:
    """Parse copied WeCom chat messages/blocks into clean normalized message dicts.

    Supports:
    1. Standard WeCom PC multi-message copy:
           王经理 2026-12-06 10:30:00
           请各位周五 18:00 前提交接口文档
    2. Bracketed timestamps:
           [2026-12-06 10:30:00] 王经理: 请各位周五前提交接口文档
    3. Simple speaker lines (`王经理：周五前提交接口文档`)
    4. Plain unstructured pasted notices (captured cleanly as a single message).
    """
    text = str(raw_text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return []

    base_ts = int(time.time()) if default_ts is None else int(default_ts)
    lines = text.split("\n")
    chat_name = str(default_chat or "企业微信群聊").strip() or "企业微信群聊"

    # Optional explicit chat title header on the first non-empty line
    start_idx = 0
    first_non_empty = lines[0].strip()
    m_title = _CHAT_TITLE_RE.match(first_non_empty)
    if m_title and len(lines) > 1:
        candidate_title = m_title.group(1).strip()
        if candidate_title and not _WECOM_HEADER_RE.match(first_non_empty):
            chat_name = candidate_title
            start_idx = 1

    body_lines = lines[start_idx:]

    # Pass 1: Standard WeCom header-block or bracketed-line formats
    structured_records: list[dict[str, Any]] = []
    cur_sender: str | None = None
    cur_ts: int = base_ts
    cur_buf: list[str] = []

    def _flush_current() -> None:
        nonlocal cur_sender, cur_buf
        if cur_sender is not None:
            joined = "\n".join(cur_buf).strip()
            if joined:
                structured_records.append(
                    _make_record(
                        chat_name=chat_name,
                        sender_name=cur_sender,
                        timestamp=cur_ts,
                        text=joined,
                        source_mode=source_mode,
                    )
                )
        cur_sender = None
        cur_buf = []

    matched_structured_headers = 0
    for line in body_lines:
        stripped = line.strip()
        m_hdr = _WECOM_HEADER_RE.match(stripped)
        if m_hdr:
            _flush_current()
            matched_structured_headers += 1
            cur_sender = m_hdr.group("sender").strip()
            cur_ts = _parse_dt_str(m_hdr.group("dt"), base_ts)
            continue

        m_brk = _BRACKET_LINE_RE.match(stripped)
        if m_brk:
            _flush_current()
            matched_structured_headers += 1
            cur_sender = m_brk.group("sender").strip()
            cur_ts = _parse_dt_str(m_brk.group("dt"), base_ts)
            inline_body = m_brk.group("body").strip()
            if inline_body:
                cur_buf.append(inline_body)
            continue

        if cur_sender is not None:
            if stripped or cur_buf:
                cur_buf.append(line.rstrip())

    _flush_current()
    if matched_structured_headers > 0 and structured_records:
        return structured_records

    # Pass 2: Speaker-prefixed lines ("王经理：内容") if at least 2 lines match
    speaker_hits: list[tuple[str, str]] = []
    non_empty_lines = [ln.strip() for ln in body_lines if ln.strip()]
    for ln in non_empty_lines:
        # Avoid false positives on URLs ("https://...") or time strings ("10:30 ...")
        if re.match(r"^(?:https?|ftp)://", ln, re.IGNORECASE) or re.match(r"^\d{1,2}:\d{2}", ln):
            continue
        m_sp = _INLINE_SPEAKER_RE.match(ln)
        if m_sp:
            sender = m_sp.group("sender").strip()
            msg_body = m_sp.group("body").strip()
            # Filter common notice prefixes like "注意：" / "时间：" / "截止："
            if sender not in ("时间", "地点", "截止", "注意", "备注", "链接", "附件", "主题"):
                speaker_hits.append((sender, msg_body))

    if len(speaker_hits) >= 2 and len(speaker_hits) >= len(non_empty_lines) * 0.6:
        out: list[dict[str, Any]] = []
        for idx, (sender, msg_body) in enumerate(speaker_hits):
            out.append(
                _make_record(
                    chat_name=chat_name,
                    sender_name=sender,
                    timestamp=base_ts + idx,
                    text=msg_body,
                    source_mode=source_mode,
                )
            )
        return out

    # Pass 3: Plain notice / single pasted message block
    clean_block = "\n".join(body_lines).strip()
    if not clean_block:
        return []
    return [
        _make_record(
            chat_name=chat_name,
            sender_name="企业微信消息",
            timestamp=base_ts,
            text=clean_block,
            source_mode=source_mode,
        )
    ]


def read_windows_clipboard_text() -> str:
    """Safely read plain UTF-8 text from the OS clipboard (Windows & macOS, strictly read-only)."""
    if sys.platform == "darwin":
        try:
            proc = subprocess.run(
                ["pbpaste"],
                capture_output=True,
                timeout=3,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                return proc.stdout.decode("utf-8", errors="replace")
        except Exception:
            pass
        return ""
    if sys.platform != "win32":
        return ""
    try:
        import win32clipboard  # type: ignore
        import win32con  # type: ignore

        win32clipboard.OpenClipboard()
        try:
            if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                data = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
                return str(data or "")
        finally:
            win32clipboard.CloseClipboard()
    except Exception:
        pass

    try:
        ps_clip = (
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            "$OutputEncoding = [System.Text.Encoding]::UTF8; "
            "Get-Clipboard -Raw"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_clip],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=3,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout or ""
    except Exception:
        pass
    return ""


def _capture_via_uiautomation_pkg(max_items: int = 80) -> tuple[str, list[str]] | None:
    """Optional read-only UIA scrape via `uiautomation` Python package if installed."""
    try:
        import uiautomation as auto  # type: ignore
    except Exception:
        return None

    try:
        win = auto.WindowControl(searchDepth=1, ClassName="WeWorkWindow")
        if not win.Exists(0.6, 0.1):
            win = auto.WindowControl(searchDepth=1, SubName="企业微信")
        if not win.Exists(0.6, 0.1):
            return None

        chat_title = (win.Name or "").strip() or "企业微信当前会话"
        texts: list[str] = []
        seen: set[str] = set()
        queue = [win]
        visited = 0
        while queue and visited < 500 and len(texts) < max_items:
            ctrl = queue.pop(0)
            visited += 1
            try:
                ctype = str(getattr(ctrl, "ControlTypeName", "") or "")
                name = str(getattr(ctrl, "Name", "") or "").strip()
                if ctype in ("ListItemControl", "TextControl", "EditControl") and len(name) >= 2:
                    if name not in seen and name != chat_title:
                        seen.add(name)
                        texts.append(name)
                children = ctrl.GetChildren()
                if children:
                    queue.extend(children[:40])
            except Exception:
                continue
        return chat_title, texts
    except Exception:
        return None


def _capture_via_powershell_uia(timeout_sec: float = 4.0) -> tuple[str, list[str]] | None:
    """Strictly read-only Windows UIAutomation snapshot via PowerShell (zero clicks/input)."""
    if sys.platform != "win32":
        return None

    ps_script = r"""
$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8
$proc = Get-Process -Name WXWork -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
if (-not $proc) { exit 2 }
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$root = [System.Windows.Automation.AutomationElement]::FromHandle($proc.MainWindowHandle)
if (-not $root) { exit 3 }
$title = $root.Current.Name
Write-Output ("__TITLE__:" + $title)
$cond = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
    [System.Windows.Automation.ControlType]::ListItem
)
$items = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
$count = 0
foreach ($it in $items) {
    $txt = ($it.Current.Name -replace "[\r\n]+", " ").Trim()
    if ($txt.Length -ge 2) {
        Write-Output $txt
        $count++
        if ($count -ge 60) { break }
    }
}
"""
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=max(1.5, float(timeout_sec)),
            check=False,
        )
    except Exception:
        return None

    if proc.returncode != 0:
        return None

    chat_title = "企业微信当前会话"
    lines: list[str] = []
    for raw_line in (proc.stdout or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("__TITLE__:"):
            title_val = line[len("__TITLE__:") :].strip()
            if title_val:
                chat_title = title_val
            continue
        lines.append(line)
    return chat_title, lines


def capture_wecom_uia_snapshot(
    *,
    default_chat: str = "企业微信当前会话",
    timeout_sec: float = 4.0,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Capture visible text from an open `WXWork.exe` window strictly read-only.

    NEVER clicks, scrolls, injects DLLs, or reads process memory.
    Returns `(messages, meta)` — gracefully returning `([], meta_with_hint)` when WXWork is not open.
    """
    if sys.platform != "win32":
        return [], {
            "ok": False,
            "available": False,
            "source_mode": "wecom_uia",
            "hint": "Windows UIA 只读快照仅支持 Windows 桌面环境；可使用回调网关、wecom_drop 导出目录或复制粘贴导入。",
        }

    scraped = _capture_via_uiautomation_pkg()
    backend = "uiautomation"
    if scraped is None:
        scraped = _capture_via_powershell_uia(timeout_sec=timeout_sec)
        backend = "powershell_uia"

    if scraped is None:
        return [], {
            "ok": False,
            "available": False,
            "source_mode": "wecom_uia",
            "hint": "未检测到正在运行的企业微信 (WXWork.exe) 桌面窗口。请先打开企业微信主窗口，或直接使用「复制企微消息粘贴提纯」/ 回调网关。",
        }

    chat_title, raw_lines = scraped
    effective_chat = chat_title or default_chat
    if not raw_lines:
        return [], {
            "ok": True,
            "available": True,
            "backend": backend,
            "source_mode": "wecom_uia",
            "chat_name": effective_chat,
            "hint": "已检测到企业微信窗口，但当前未暴露可读的列表消息节点（可点开目标群聊或直接复制消息粘贴提纯）。",
        }

    combined = "\n".join(raw_lines)
    records = parse_wecom_clipboard_text(
        combined,
        default_chat=effective_chat,
        source_mode="wecom_uia",
    )
    return records, {
        "ok": True,
        "available": True,
        "backend": backend,
        "source_mode": "wecom_uia",
        "chat_name": effective_chat,
        "count": len(records),
        "hint": f"已通过只读 UIA ({backend}) 读取 {len(records)} 条可见消息。",
    }
