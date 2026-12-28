"""Standalone Offline AI Auto-Todo Worker (Ollama / DeepSeek / OpenAI-compatible).

Runs independently in the background every N minutes (default: 60m, quiet 23:00-06:00):
1. Checks local wechat-cli (http://127.0.0.1:5200) and pulls ONLY incremental new messages
   with accurate `isSelf` speaker roles (`[我]` vs `[对方: xxx]`).
2. Applies deterministic noise filtering (skips ads, stickers, pure banter, essay floods).
3. Sends each candidate conversation individually to the configured LLM (local Ollama,
   LM Studio / vLLM, DeepSeek API, or custom OpenAI-compatible API) using strict JSON
   structured output and `keep_alive: "30s"` so local VRAM is freed right after each cycle.
4. Deduplicates and commits curated to-dos directly to ~/.wechat-agent-bridge/inbox.db
   without reopening `status='done'` tasks.
"""

from __future__ import annotations

import argparse
import difflib
import json
from bridge.json_files import read_object, write_json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit
from .http_client import NoRedirect, is_direct_host, local_opener, opener_for_url
from . import wechat_db_client
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import DATA_DIR, ensure_data_dirs
from .extraction import normalize_entity
from .ingestion import WECHAT_PRIORITY_HOURS
from .hourly_todo_runner import (
    AGENT_WATERMARKS_PATH,
    PENDING_WATERMARKS_PATH,
    pull_new_messages_for_review,
)
from .llm_client import (
    chat_json_completion,
    complete_object,
    LLMOutputError,
    normalize_openai_chat_url,
    resolve_llm_settings,
    strip_thinking_blocks as strip_thinking_blocks,
    extract_json_object,
    ollama_payload,
    post_json,
)
from .storage import InboxStore
from .task_prompt import EXTRACTION_CONTEXT, EXTRACTION_TOKENS, STRONG_SIGNAL_RE, SYSTEM_PROMPT, TODO_JSON_SCHEMA

WORKER_CONFIG_PATH = DATA_DIR / "auto_worker.json"
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
DEFAULT_OLLAMA_MODEL = "qwen2.5:7b"
DEFAULT_OLLAMA_MODELS_DIR = ""
DEFAULT_RUNTIME_DIR = str(DATA_DIR / "runtime")
DEFAULT_INTERVAL_MINUTES = 60
DEFAULT_QUIET_HOURS_START = 23
DEFAULT_QUIET_HOURS_END = 6
DEFAULT_DEEPSEEK_URL = "https://api.deepseek.com"
DEFAULT_DEEPSEEK_MODEL = "deepseek-flash"
DEFAULT_WECHAT_URL = wechat_db_client.DEFAULT_WECHAT_URL

# Noise-only messages to strip before evaluating a conversation
NOISE_LINE_RE = re.compile(
    r"^(\[[^\]]{1,12}\]\s*)+$|"
    r"^(ok+|okay|kk+|yes|no|好|好的|好滴|好嘞|好哒|\+\s*1|1+|6+|啊+|噢+|哦+|"
    r"收到|收到啦|收到了|收到谢谢|谢谢|感谢|多谢|辛苦了|嗯+|哈哈+|呵+|嘿嘿+|笑死|呜呜+|泪目|"
    r"行|行吧|可以|没问题|对|是的|确实|没错|明白|了解|懂了|知道|知道了|"
    r"同问|蹲|蹲一个|dd|顶|帮顶|插眼|马住|mark|赞|牛|nb|tql|加油|冲|[？?！!。，,\.~～…]+)$",
    re.IGNORECASE,
)

PRIVATE_REQUEST_RE = re.compile(r"[?？]|求|帮|请|发我|发给|麻烦|约")
MAX_COMPACT_MSG_CHARS = 500
_OPTIONAL_TITLE_PREFIX_RE = re.compile(r"^\[活动通知/可选\]\s*")
_ORDINAL_PREFIX_RE = re.compile(
    r"第\s*(\d+|[零一二三四五六七八九十百]+)\s*(周|次|章|节|讲|课|期|批|轮|版|部分|题|组|套|届)"
)
_ORDINAL_LABEL_RE = re.compile(
    r"(实验|作业|任务|测验|考试|阶段|模块|课题|报告|练习|习题|lab|hw|week|part|ch)\s*(\d+|[一二三四五六七八九十]+)",
    re.IGNORECASE,
)
_CN_DIGIT_MAP = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}

AD_SENDER_KEYWORDS = ("优惠券", "福利官", "客服", "商城", "秒杀", "返现", "点单", "会员日")

# Signals indicating a previously tracked task may now be finished, resolved, or cancelled
COMPLETION_SIGNAL_RE = re.compile(
    r"(已交|交了|交完|交上去|已提交|提交了|发你了|发过去了|已发|已转|转账|收到转账|收到了|已收到|"
    r"搞定|弄好了|做好了|办好了|完成了|已完成|解决了|修好了|已登录|拿到了|取到了|已还|还给你|"
    r"算了|算了吧|真没事|不用了|不用啦|取消了|先停|先不续|改天再续|之后再续|已续费|续好了|"
    r"已报名|已打卡|已核对|已修改|已改名|开好了|发票发|已开票|已发送)",
    re.IGNORECASE,
)

COMPLETION_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "completed": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "reason": {"type": "string"},
                    "action": {"type": "string", "enum": ["complete","cancel","defer"]},
                    "message_id": {"type": "string"},
                },
                "required": ["id", "reason", "action","message_id"],
            },
        }
    },
    "required": ["completed"],
}

COMPLETION_SYSTEM_PROMPT = """你是一个极其严谨的中文待办核对助手。给你一个微信会话的最新消息，以及与该会话可能相关的「未完成待办列表」。
聊天记录中每条消息都已基于真实发件人准确标注了角色：`[我]` 表示本人发送，`[对方: 姓名]` 表示他人发送，请严格区分发言者身份。
你的唯一任务是判断：最新消息中是否有【明确、直接的证据】表明其中某条待办已经完成、已沟通结清、或对方已取消/暂缓不再需要执行。

严格规则（宁漏勿误）：
1. 只有当最新聊天直接指向该待办内容，且确认已经办完、已交付/已发送/已提交、或双方达成「算了/不用了/取消」等结清结论时，才把该条目的 id 放入 completed。
2. 如果只是闲聊无关话题、只是约定「明天/之后再办」、或者仅是群里其他人（`[对方: ...]`）完成了而非 `[我]` 完成，绝对不要勾选！
3. 每项 message_id 必须引用对应输入证据。每项 action 明确区分 complete 已完成、cancel 已取消、defer 暂缓。只能输出「未完成待办列表」中给出的整数 id，并用 15~45 字写清聊天证据 reason。没有任何确凿证据时返回 {"completed": []}。"""

def read_worker_config():
    return read_object(WORKER_CONFIG_PATH) if WORKER_CONFIG_PATH.exists() else {"backend": "rules"}


def wechat_scope(db):
    count = db.execute("""SELECT count(*) FROM selection JOIN sources USING(source_id)
                          WHERE provider='wechat' AND account_key NOT IN ('self-import','paste')""").fetchone()[0]
    all_chats = db.execute("SELECT 1 FROM provider_rules WHERE provider='wechat' AND mode='all'").fetchone()
    return count, bool(all_chats)


def load_or_create_worker_config(
    config_path: Path = WORKER_CONFIG_PATH,
    *,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ensure_data_dirs()
    fresh = not config_path.exists()
    defaults: dict[str, Any] = {
        "enabled": True,
        "backend": "rules" if fresh else "ollama",
        "model": DEFAULT_OLLAMA_MODEL,
        "ollama_url": DEFAULT_OLLAMA_URL,
        "keep_alive": "30s",
        "interval_minutes": DEFAULT_INTERVAL_MINUTES,
        "quiet_hours_start": DEFAULT_QUIET_HOURS_START,
        "quiet_hours_end": DEFAULT_QUIET_HOURS_END,
        "draft_reply_enabled": False,
        "ollama_models_dir": DEFAULT_OLLAMA_MODELS_DIR,
        "runtime_dir": DEFAULT_RUNTIME_DIR,
        "max_sessions": 25,
        "wechat_url": DEFAULT_WECHAT_URL,
        "deepseek_url": DEFAULT_DEEPSEEK_URL,
        "deepseek_model": DEFAULT_DEEPSEEK_MODEL,
        "deepseek_api_key": "",
        "api_base_url": "",
        "api_key": "",
        "api_model": "",
    }
    data = {**defaults, **read_object(config_path)}
    updates = {k: v for k, v in (overrides or {}).items() if v is not None}
    if updates:
        from .model_profiles import apply_overrides

        data = apply_overrides(data, updates)
    if (fresh and not config_path.exists()) or updates:
        write_json(config_path, data, settings=True, newline=False)
    return data


def is_local_patrol_disabled(config: dict[str, Any] | None) -> bool:
    """Return True when local/API patrol (Ollama/DeepSeek/OpenAI-compatible) is disabled or delegated to Swarm."""
    if not isinstance(config, dict):
        return False
    if config.get("enabled") is False:
        return True
    backend = str(config.get("backend") or "ollama").strip().lower()
    return backend in ("swarm", "disabled", "none")


def is_in_quiet_hours(
    config: dict[str, Any] | None,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Return (is_quiet, reason) when current local hour falls inside quiet_hours_start..quiet_hours_end.

    Supports cross-midnight windows such as 23..6 (23:00-05:59 quiet, 06:00-22:59 active).
    If quiet_hours_start or quiet_hours_end is not set in `config`, returns (False, "").
    """
    if not isinstance(config, dict):
        return False, ""
    raw_start = config.get("quiet_hours_start")
    raw_end = config.get("quiet_hours_end")
    if raw_start is None or raw_end is None or raw_start == "" or raw_end == "":
        return False, ""
    try:
        start_h = int(raw_start) % 24
        end_h = int(raw_end) % 24
    except (TypeError, ValueError):
        return False, ""
    if start_h == end_h:
        return False, ""
    current = now or datetime.now()
    hour = current.hour
    if start_h > end_h:
        in_quiet = hour >= start_h or hour < end_h
    else:
        in_quiet = start_h <= hour < end_h
    if in_quiet:
        return True, f"夜间静默时段（{start_h:02d}:00–{end_h:02d}:00，当前 {current.strftime('%H:%M')}），本轮跳过本地巡检"
    return False, ""


def format_message_role_label(msg: dict[str, Any]) -> tuple[bool, str]:
    """Normalize speaker role using 5200 `isSelf`/`is_self` so local models never mix roles."""
    is_self_raw = msg.get("isSelf") if "isSelf" in msg else msg.get("is_self")
    sender = str(msg.get("sender") or "").strip()
    if is_self_raw is True or (is_self_raw is None and sender in ("我", "[我]")):
        return True, "[我]"
    other_name = sender if sender and sender not in ("[对方]", "对方") else "对方"
    if other_name.startswith("[对方:") and other_name.endswith("]"):
        return False, other_name
    return False, f"[对方: {other_name}]"


def _build_ollama_subprocess_env(
    ollama_models_dir: str = "",
    runtime_dir: str = "",
) -> dict[str, str]:
    """Build subprocess env honoring optional custom Ollama models & runtime temp directory."""
    env = os.environ.copy()
    models_dir = str(ollama_models_dir or env.get("OLLAMA_MODELS") or DEFAULT_OLLAMA_MODELS_DIR).strip()
    if models_dir:
        env["OLLAMA_MODELS"] = models_dir
    rt_dir = str(runtime_dir or DEFAULT_RUNTIME_DIR).strip()
    if rt_dir:
        tmp_dir = Path(rt_dir) / "tmp"
        try:
            tmp_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        env["TMP"] = str(tmp_dir)
        env["TEMP"] = str(tmp_dir)
    return env


class PatrolFileLock:
    """Cross-process non-blocking file lock shared by desktop app and background patrol worker."""

    def __init__(self, lock_path: Path | None) -> None:
        self.lock_path = Path(lock_path) if lock_path else None
        self._fh: Any | None = None
        self.acquired = False

    def acquire(self) -> bool:
        if self.lock_path is None:
            self.acquired = True
            return True
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.lock_path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                if fh.tell() == 0 and self.lock_path.stat().st_size == 0:
                    fh.write(b" ")
                    fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:  # pragma: no cover
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fh.seek(0)
            fh.truncate()
            meta = json.dumps(
                {"pid": os.getpid(), "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")},
                ensure_ascii=False,
            )
            fh.write((meta + "\n").encode("utf-8"))
            fh.flush()
            self._fh = fh
            self.acquired = True
            return True
        except OSError:
            try:
                fh.close()
            except OSError:
                pass
            self._fh = None
            self.acquired = False
            return False

    def release(self) -> None:
        if self._fh is None:
            self.acquired = False
            return
        fh = self._fh
        self._fh = None
        self.acquired = False
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:  # pragma: no cover
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                fh.close()
            except OSError:
                pass

    def __enter__(self) -> PatrolFileLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


def _write_runtime_patrol_record(config: dict[str, Any], result: dict[str, Any]) -> None:
    """Persist cycle snapshot & compact rotated log inside runtime_dir/logs."""
    runtime_dir = str(config.get("runtime_dir") or "").strip()
    if not runtime_dir:
        return
    try:
        logs_dir = Path(runtime_dir) / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        snapshot = {
            "timestamp": now_str,
            "ok": bool(result.get("ok")),
            "skipped": bool(result.get("skipped", False)),
            "skip_code": str(result.get("skip_code") or ""),
            "reason": str(result.get("reason") or ""),
            "error": str(result.get("error") or ""),
            "model": str(config.get("model") or ""),
            "backend": str(config.get("backend") or ""),
            "draft_reply_enabled": bool(config.get("draft_reply_enabled", False)),
            "drafts_created": int(result.get("drafts_created", 0) or 0),
            "added_count": int(result.get("added_count", 0) or 0),
            "completed_count": int(result.get("completed_count", 0) or 0),
            "candidates_sent_to_llm": int(result.get("candidates_sent_to_llm", 0) or 0),
            "total_new_messages": int(result.get("total_new_messages", 0) or 0),
            "summary": str(((result.get("log") or {}).get("summary")) or result.get("reason") or result.get("error") or ""),
        }
        status_path = logs_dir / "last_cycle_status.json"
        write_json(status_path, snapshot)

        log_file = logs_dir / "patrol_cycles.log"
        if log_file.is_file() and log_file.stat().st_size > 5 * 1024 * 1024:
            backup = logs_dir / "patrol_cycles.log.1"
            os.replace(log_file, backup)
        tag = "SKIP" if snapshot["skipped"] else ("OK" if snapshot["ok"] else "ERR")
        line = (
            f"[{now_str}] {tag} | model={snapshot['model']} | added={snapshot['added_count']} | "
            f"done={snapshot['completed_count']} | drafts={snapshot['drafts_created']} | {snapshot['summary']}\n"
        )
        with open(log_file, "a", encoding="utf-8") as fh:
            fh.write(line)
    except Exception:
        pass


def _no_proxy_opener() -> urllib.request.OpenerDirector:
    from .llm_client import NoModelRedirect
    return local_opener(NoModelRedirect())


def _ollama_opener(url: str) -> urllib.request.OpenerDirector:
    try:
        host = (urlsplit(str(url or "")).hostname or "").strip().lower()
    except ValueError:
        host = ""
    if is_direct_host(host):
        return _no_proxy_opener()
    from .llm_client import NoModelRedirect
    return opener_for_url(url, NoModelRedirect())


def is_ad_or_ignored_conversation(conv: dict[str, Any]) -> bool:
    talker = str(conv.get("talker") or "").strip().lower()
    name = str(conv.get("name") or "").strip()
    if talker.endswith("@openim") or talker.startswith("gh_"):
        return True
    if any(k in name for k in AD_SENDER_KEYWORDS):
        return True
    return False


def noise_line(raw):
    text = str(raw or "").strip()
    return (
        not text
        or bool(NOISE_LINE_RE.fullmatch(text.rstrip("！!。，,~～… ")))
        or not re.search(r"\w", text)
        or text.startswith((
            "[视频号直播]",
            "[服务通知] 当前微信版本不支持",
            "[聊天记录]",
            "[转发]",
            "转发：",
            "转发:",
        ))
        or any(ad in text for ad in ("返现 ¥", "立即购买", "免单券", "官方点单小程序", "优惠券", "限时秒杀"))
    )


def compact_conversation_for_llm(conv: dict[str, Any], *, included=None) -> tuple[bool, str]:
    """Deterministically pre-filter a conversation and format a compact digest for small LLMs.

    Returns (should_send_to_llm, formatted_text).
    """
    if is_ad_or_ignored_conversation(conv):
        return False, ""

    name = str(conv.get("name") or conv.get("talker") or "未知会话").strip()
    is_group = bool(conv.get("is_group") or conv.get("chat_type") == "group"
                    or str(conv.get("talker", "")).endswith("@chatroom"))
    msgs = conv.get("messages") or []
    if not msgs:
        return False, ""

    # Compress homework-submission floods (e.g. classmates posting long essays starting with "作业")
    hw_msgs = [m for m in msgs if re.match(r"^\s*作业\s*[:：]", str(m.get("text") or ""))]
    non_hw_msgs = [m for m in msgs if m not in hw_msgs]

    lines: list[str] = []
    visible = []
    has_strong_signal = False

    if is_group and len(hw_msgs) >= 3 and not any(
        re.search(r"请|务必|截止|前提交|要求|@全体|@所有人", m["text"]) for m in hw_msgs
    ):
        self_submitted = any(format_message_role_label(m)[0] for m in hw_msgs)
        has_strong_signal = not self_submitted
        lines.append(
            f"[系统摘要] 群内有 {len(hw_msgs)} 条同学提交的「作业：...」长文本，本人(我)在此批消息中是否已提交: {'是' if self_submitted else '否'}"
        )
        candidate_msgs = non_hw_msgs
    else:
        candidate_msgs = msgs

    policy = conv.get("policy") or {}
    if policy.get("collection", "on") != "on" or policy.get("mode") == "list":
        return False, ""
    from .extraction import CHECKBOX, REJECT, checklist, delivery_reply

    has_explicit_self_checklist = False
    for m in candidate_msgs:
        is_self, role_label = format_message_role_label(m)
        raw = str(m.get("text") or "").strip()
        if noise_line(raw) or REJECT.search(raw) or delivery_reply(m, is_self):
            continue
        if policy.get("mode") == "quiet" and not re.search(r"截止|提交|@|请你", raw):
            continue
        clipped = raw[:MAX_COMPACT_MSG_CHARS] + ("…" if len(raw) > MAX_COMPACT_MSG_CHARS else "")
        if STRONG_SIGNAL_RE.search(clipped):
            has_strong_signal = True
        elif policy.get("mode") not in ("quiet", "list"):
            if policy.get("priority") == "focus":
                has_strong_signal = True
            elif not is_group and not is_self and PRIVATE_REQUEST_RE.search(clipped):
                has_strong_signal = True

        if is_self:
            header, parts = checklist(raw)
            if parts and (header or CHECKBOX.search(raw)):
                has_explicit_self_checklist = True

        ref = f"[message_id={m['event_id']}] " if m.get('event_id') else ""
        ts = str(m.get("t") or "").strip()
        visible.append((len(lines), m.get("event_id"), raw[:MAX_COMPACT_MSG_CHARS]))
        lines.append(f"{ref}[{ts}] {role_label}: {clipped}")
        if m.get("accepted_reply"):
            lines.append(f"[我]（仅供理解上一条）: {m['accepted_reply']}")

    if not lines:
        return False, ""

    if not has_strong_signal and not has_explicit_self_checklist:
        return False, ""
    if included is not None:
        # Track formatter positions, not marker text inside the message.
        included.update((ref, text) for i, ref, text in visible if ref and i >= len(lines) - 40)
    body = "\n".join(lines[-40:])
    conv_type = "群聊" if is_group else "私聊"
    header = f"会话名称：{name}（{conv_type}）\n最新消息（已按真实发件人标明 [我] 与 [对方: ...]）："
    return True, f"{header}\n{body}"


def ensure_ollama_running(
    ollama_url: str = DEFAULT_OLLAMA_URL,
    wait_sec: float = 12.0,
    *,
    ollama_models_dir: str = "",
    runtime_dir: str = "",
) -> bool:
    tags_url = f"{ollama_url.rstrip('/')}/api/tags"
    opener = _ollama_opener(tags_url)
    try:
        with opener.open(tags_url, timeout=3) as resp:
            if resp.status == 200:
                return True
    except Exception:
        pass

    try:
        host = (urlsplit(str(ollama_url or "")).hostname or "").strip().lower()
    except ValueError:
        host = ""
    if host not in ("", "127.0.0.1", "localhost", "::1"):
        return False

    ollama_bin = shutil.which("ollama")
    if not ollama_bin:
        for candidate in (
            Path("/opt/homebrew/bin/ollama"),
            Path("/usr/local/bin/ollama"),
            Path("/Applications/Ollama.app/Contents/Resources/ollama"),
            Path.home() / "AppData/Local/Programs/Ollama/ollama.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Programs/Ollama/ollama.exe",
        ):
            if candidate.is_file():
                ollama_bin = str(candidate)
                break
    if not ollama_bin:
        return False

    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    env = _build_ollama_subprocess_env(
        ollama_models_dir=ollama_models_dir,
        runtime_dir=runtime_dir,
    )
    try:
        subprocess.Popen(
            [ollama_bin, "serve"],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creation_flags,
        )
    except Exception:
        return False

    deadline = time.monotonic() + wait_sec
    while time.monotonic() < deadline:
        time.sleep(0.8)
        try:
            with opener.open(tags_url, timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            continue
    return False


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    return extract_json_object(raw_text, strict=True)


def extraction_input(conv_digest, existing_titles, done_titles):
    parts = [f"当前时间：{datetime.now():%Y-%m-%d %H:%M}"]
    for label, titles in (("已有未完成待办", existing_titles), ("已完成待办", done_titles)):
        if titles:
            parts.append(label + "（仅供去重）\n" + "\n".join(f"- {t}" for t in titles[:25]))
    parts.append(conv_digest)
    parts.append(
        '只返回严格 JSON：{"tasks":[{"title":"...","detail":"...","deadline":"...","priority":"high|normal|low"}]}。'
        '无真实事项返回 {"tasks":[]}，不生成回复。'
    )
    return "\n\n".join(parts)


def _completion_prompt(related_tasks, conv_digest, *, timestamp=True, ollama=False):
    tasks_block = "\n".join(
        f"- id={t['id']} | 标题={t.get('title','')} | 截止={t.get('deadline','')} | 详情={str(t.get('detail',''))[:100]}"
        for t in related_tasks
    )
    clock = f"当前时间：{datetime.now():%Y-%m-%d %H:%M}\n" if timestamp else ""
    instruction = '严格返回 JSON：{"completed": [{"id": 1, "reason": "简明聊天证据", "action": "complete", "message_id": "对应原消息ID"}]}。'
    if ollama:
        instruction = "请" + instruction + '无确凿证据请返回 {"completed": []}。'
    return f"{clock}与该会话相关的未完成待办列表：\n{tasks_block}\n\n最新聊天记录：\n{conv_digest}\n\n{instruction}"


def _ollama_json(model, ollama_url, keep_alive, timeout_sec, system, user_msg, schema, temperature, tokens, context):
    payload = ollama_payload(model, system, user_msg, keep_alive=keep_alive, schema=schema,
                             temperature=temperature, tokens=tokens, context=context)
    chat_url = f"{ollama_url.rstrip('/')}/api/chat"
    return complete_object(
        lambda body: post_json(_ollama_opener(chat_url).open, chat_url, body, timeout_sec),
        payload, ollama=True,
    )


def _deepseek_json(api_key, model, api_url, timeout_sec, system, user_msg, temperature):
    payload = {
        "max_tokens": EXTRACTION_TOKENS,
        "model": model,
        "temperature": temperature,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user_msg},
        ],
    }
    return complete_object(
        lambda body: post_json(urllib.request.urlopen, normalize_openai_chat_url(api_url), body, timeout_sec,
                               {"Authorization": f"Bearer {api_key}"}),
        payload,
    )


def _output_list(parsed, key, *aliases):
    if not isinstance(parsed, dict):
        raise LLMOutputError("non_object_json")
    for field in (key, *aliases):
        if field in parsed:
            if not isinstance(parsed[field], list):
                raise LLMOutputError(f"invalid_{key}_type")
            return parsed[field]
    raise LLMOutputError(f"missing_{key}_key")


def _extract_tasks_list(parsed: Any) -> list[dict[str, Any]]:
    return _output_list(parsed, "tasks", "todos", "items")


def _extract_completed_list(parsed: Any) -> list[Any]:
    return _output_list(parsed, "completed", "resolutions", "updates")


def call_ollama_extract(
    conv_digest: str,
    existing_titles: list[str],
    *,
    done_titles: list[str] | None = None,
    model: str = DEFAULT_OLLAMA_MODEL,
    ollama_url: str = DEFAULT_OLLAMA_URL,
    keep_alive: str = "30s",
    timeout_sec: float = 90.0,
) -> list[dict[str, Any]]:
    user_msg = extraction_input(conv_digest, existing_titles, done_titles)
    parsed = _ollama_json(model, ollama_url, keep_alive, timeout_sec, SYSTEM_PROMPT, user_msg,
                          TODO_JSON_SCHEMA, 0.1, EXTRACTION_TOKENS, EXTRACTION_CONTEXT)
    return _extract_tasks_list(parsed)


def call_deepseek_extract(
    conv_digest: str,
    existing_titles: list[str],
    *,
    done_titles: list[str] | None = None,
    api_key: str,
    model: str = DEFAULT_DEEPSEEK_MODEL,
    api_url: str = DEFAULT_DEEPSEEK_URL,
    timeout_sec: float = 45.0,
) -> list[dict[str, Any]]:
    user_msg = extraction_input(conv_digest, existing_titles, done_titles)
    parsed = _deepseek_json(api_key, model, api_url, timeout_sec, SYSTEM_PROMPT, user_msg, 0.1)
    return _extract_tasks_list(parsed)


def call_openai_compatible_extract(
    conv_digest: str,
    existing_titles: list[str],
    *,
    done_titles: list[str] | None = None,
    settings: dict[str, Any],
    timeout_sec: float | None = None,
) -> list[dict[str, Any]]:
    user_msg = extraction_input(conv_digest, existing_titles, done_titles)
    eff = dict(settings)
    if timeout_sec is not None:
        eff["timeout_sec"] = timeout_sec
    parsed = chat_json_completion(
        eff,
        SYSTEM_PROMPT,
        user_msg,
        temperature=0.1,
        max_tokens=EXTRACTION_TOKENS,
    )
    return _extract_tasks_list(parsed)


def find_related_open_tasks_for_conversation(
    conv: dict[str, Any],
    existing_tasks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Find open tasks strongly associated with this conversation for completion auditing."""
    if is_ad_or_ignored_conversation(conv):
        return []
    conv_name = str(conv.get("name") or "").strip()
    conv_norm = normalize_entity(conv_name)
    if not conv_norm:
        return []

    matched: list[dict[str, Any]] = []
    for t in existing_tasks:
        if str(t.get("status") or "todo") == "done":
            continue
        tid = t.get("id")
        if not tid:
            continue

        src = str(t.get("source_title") or "")
        owner = str(t.get("owner") or "")
        title = str(t.get("title") or "")
        detail = str(t.get("detail") or "")

        # Build candidate entity tokens from the task
        tokens: set[str] = set()
        for raw in (src, owner):
            if raw and raw not in ("桌面小浮窗", "桌面工作台", "桌面软件添加", "手动添加", "我"):
                for part in re.split(r"[/｜|、,，]", raw):
                    norm = normalize_entity(part)
                    if norm:
                        tokens.add(norm)
        for qm in re.findall(r"[「《“]([^」》”]{1,24})[」》”]", f"{title} {detail}"):
            norm = normalize_entity(qm)
            if norm:
                tokens.add(norm)

        hit = False
        for tok in tokens:
            if tok == conv_norm:
                hit = True
                break
            if len(tok) >= 2 and len(conv_norm) >= 2 and (tok in conv_norm or conv_norm in tok):
                hit = True
                break
        if not hit and len(conv_norm) >= 2 and conv_norm not in ("微信", "群聊", "通知", "官方"):
            if conv_norm in normalize_entity(title):
                hit = True
        if hit:
            matched.append(t)
    return matched[:6]


def format_conversation_for_completion_check(conv: dict[str, Any]) -> str:
    name = str(conv.get("name") or conv.get("talker") or "未知会话").strip()
    kind = "群聊" if conv.get("is_group") else "私聊"
    lines: list[str] = []
    for m in (conv.get("messages") or []):
        txt = " ".join(str(m.get("text") or "").split()).strip()
        if not txt:
            continue
        t_str = str(m.get("t") or "")
        _, role_label = format_message_role_label(m)
        prefix = f"[{t_str}] " if t_str else ""
        ref = f"[message_id={m['event_id']}] " if m.get("event_id") else ""
        lines.append(f"{ref}{prefix}{role_label}: {txt}")
    return f"会话：{name}（{kind}）\n" + "\n".join(lines)


def _validate_completion_items(raw_items: Any, related_tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    allowed_ids = {int(t["id"]) for t in related_tasks if t.get("id")}
    out: list[dict[str, Any]] = []
    seen: set[int] = set()
    if not isinstance(raw_items, list):
        return out
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        try:
            tid = int(item.get("id") or 0)
        except (TypeError, ValueError):
            continue
        reason = " ".join(str(item.get("reason") or "").split()).strip()
        if tid in allowed_ids and tid not in seen and reason and item.get("action") in ("complete", "cancel", "defer"):
            seen.add(tid)
            out.append({"id": tid, "reason": reason[:120], "action": item.get("action"), "message_id":item.get("message_id")})
    return out


def call_ollama_check_completions(
    conv_digest: str,
    related_tasks: list[dict[str, Any]],
    *,
    model: str = DEFAULT_OLLAMA_MODEL,
    ollama_url: str = DEFAULT_OLLAMA_URL,
    keep_alive: str = "30s",
    timeout_sec: float = 75.0,
) -> list[dict[str, Any]]:
    user_msg = _completion_prompt(related_tasks, conv_digest, ollama=True)
    parsed = _ollama_json(model, ollama_url, keep_alive, timeout_sec, COMPLETION_SYSTEM_PROMPT,
                          user_msg, COMPLETION_JSON_SCHEMA, 0.05, 320, 4096)
    return _validate_completion_items(_extract_completed_list(parsed), related_tasks)


def call_deepseek_check_completions(
    conv_digest: str,
    related_tasks: list[dict[str, Any]],
    *,
    api_key: str,
    model: str = DEFAULT_DEEPSEEK_MODEL,
    api_url: str = DEFAULT_DEEPSEEK_URL,
    timeout_sec: float = 45.0,
) -> list[dict[str, Any]]:
    user_msg = _completion_prompt(related_tasks, conv_digest, timestamp=False)
    parsed = _deepseek_json(api_key, model, api_url, timeout_sec, COMPLETION_SYSTEM_PROMPT, user_msg, 0.05)
    return _validate_completion_items(_extract_completed_list(parsed), related_tasks)


def call_openai_compatible_check_completions(
    conv_digest: str,
    related_tasks: list[dict[str, Any]],
    *,
    settings: dict[str, Any],
    timeout_sec: float | None = None,
) -> list[dict[str, Any]]:
    user_msg = _completion_prompt(related_tasks, conv_digest)
    eff = dict(settings)
    if timeout_sec is not None:
        eff["timeout_sec"] = timeout_sec
    parsed = chat_json_completion(
        eff,
        COMPLETION_SYSTEM_PROMPT,
        user_msg,
        temperature=0.05,
        max_tokens=512,
    )
    return _validate_completion_items(_extract_completed_list(parsed), related_tasks)


def _normalize_ordinal_num(token: str) -> str:
    if token.isdigit():
        # A pasted numeric identifier may exceed Python's whole-integer conversion limit.
        return "".join(str(int(digit)) for digit in token).lstrip("0") or "0"
    if token in _CN_DIGIT_MAP:
        return str(_CN_DIGIT_MAP[token])
    if token == "十":
        return "10"
    if len(token) == 2 and token[0] == "十" and token[1] in _CN_DIGIT_MAP:
        return str(10 + _CN_DIGIT_MAP[token[1]])
    if len(token) == 2 and token[1] == "十" and token[0] in _CN_DIGIT_MAP:
        return str(_CN_DIGIT_MAP[token[0]] * 10)
    if len(token) == 3 and token[1] == "十" and token[0] in _CN_DIGIT_MAP and token[2] in _CN_DIGIT_MAP:
        return str(_CN_DIGIT_MAP[token[0]] * 10 + _CN_DIGIT_MAP[token[2]])
    return token


def _ordinal_tokens(text: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    for num, unit in _ORDINAL_PREFIX_RE.findall(text):
        tokens.append((unit, _normalize_ordinal_num(num)))
    for label, num in _ORDINAL_LABEL_RE.findall(text):
        tokens.append((label.lower(), _normalize_ordinal_num(num)))
    return tokens


_TITLE_SEPARATORS = re.compile(r"[\s《》【】\[\]()（）:：,，。！？!?·\-_]+")
_TASK_STEP = re.compile(
    r"(?P<register>报名(?!表|单)(?:参加)?)|(?P<attend>参加|出席|参会)|(?P<check_in>签到|打卡)|"
    r"(?P<submit>提交|上交|上传|递交)|(?P<fill>填写|填报)|(?P<write>撰写|编写)|(?P<prepare>整理|准备)|"
    r"(?P<preview>预习)|(?P<review>复习)|(?P<download>下载)|(?P<print>打印)"
)
_TASK_OBJECT = re.compile(
    r"作业|实验(?!室)|报告|论文|代码|课件|练习|试卷|问卷|申请表|报名表|周报|月报|日报|ppt|讲座|分享会"
)


def _task_distinctions(title: str):
    from .task_time import DATE_TOKEN

    compact = re.sub(r"\s+", "", _OPTIONAL_TITLE_PREFIX_RE.sub("", title.strip()).lower())
    courses = set(re.findall(r"《([^《》]+)》", compact))
    clean = _TITLE_SEPARATORS.sub("", DATE_TOKEN.sub("", compact))
    step = _TASK_STEP.search(clean)
    objects = list(_TASK_OBJECT.finditer(clean))
    subject = ""
    if objects:
        # 提交高数作业, 高数作业已提交 and 我把高数作业交了 share the same subject.
        prefix = clean[:objects[0].start()]
        action = _TASK_STEP.search(prefix) or re.search(r"完成|(?:^|请|按时|尽快|记得|前)[交做](?!流|通|互|叉)", prefix)
        subject = prefix[action.end():] if action else prefix.rsplit("把", 1)[-1]
        subject = _ORDINAL_PREFIX_RE.sub("", subject).removeprefix("了")
        subject = subject.removesuffix("的").removesuffix("课程").removesuffix("课")
    # In 实验报告 and 实验代码 the last noun identifies the deliverable.
    return courses, step and step.lastgroup, objects and objects[-1].group(), subject, _ordinal_tokens(title)


def task_target_conflict(left: str, right: str) -> bool:
    """Veto weak matches on explicit differences. Missing attributes never establish identity."""
    return any(a and b and a != b for a, b in zip(_task_distinctions(left), _task_distinctions(right)))


def is_fuzzy_duplicate(title: str, existing_titles: Iterable[str], threshold: float = 0.68) -> bool:
    if not isinstance(title, str) or not title.strip():
        return False
    stripped = _OPTIONAL_TITLE_PREFIX_RE.sub("", title.strip())
    clean = _TITLE_SEPARATORS.sub("", stripped.lower())
    from .task_time import intent_conflict
    if not clean:
        return False
    for old in existing_titles:
        if not isinstance(old, str) or not old.strip():
            continue
        old_stripped = _OPTIONAL_TITLE_PREFIX_RE.sub("", old.strip())
        old_clean = _TITLE_SEPARATORS.sub("", old_stripped.lower())
        if not old_clean or intent_conflict(title, old):
            continue
        if stripped == old_stripped:
            return True
        if min(len(clean), len(old_clean)) < 4 and clean != old_clean:
            continue
        if (clean in old_clean or old_clean in clean
                or difflib.SequenceMatcher(None, clean, old_clean).ratio() >= threshold):
            if not task_target_conflict(stripped, old_stripped):
                return True
    return False


def worker_wechat_url(config):
    return str(config.get("wechat_db_url") or config.get("wechat_url") or DEFAULT_WECHAT_URL).rstrip("/")


def ensure_wechat_cli_running(wechat_url: str = DEFAULT_WECHAT_URL, wait_sec: float = 8.0,
                              *, cli_dir: str = "", config=None) -> tuple[bool, bool]:
    if config and wechat_db_client.native_mode(config):
        return _is_wechat_cli_fresh(wechat_url, config)
    ok, _ = wechat_db_client.ensure_wechat_cli_service(
        base_url=wechat_url, cli_dir=cli_dir, wait_ready_sec=wait_sec, detach=True)
    return _is_wechat_cli_fresh(wechat_url, config) if ok else (False, False)


def _is_wechat_cli_fresh(wechat_url: str, config=None) -> tuple[bool, bool]:
    """Two missed minute refreshes make the HTTP cache stale; snapshots stay readable."""
    cfg = config or {}
    if wechat_db_client.native_mode(cfg):
        report = wechat_db_client.diagnose_wechat_connection(worker_cfg=cfg)
        stamp = report["snapshot_updated_at"]
        return report["code"] == "ready", bool(stamp and 0 <= time.time() - datetime.fromisoformat(stamp).timestamp() <= 120)
    client = wechat_db_client.open_wechat_reader(cfg, base_url=wechat_url)
    if not client.is_alive(timeout=0.4):
        return False, False
    opener = local_opener(NoRedirect())
    try:
        request = urllib.request.Request(client.base_url + "/api/last-refresh", headers=client._headers())
        with opener.open(request, timeout=4) as r:
            lr = json.loads(r.read().decode("utf-8", "replace")).get("lastRefresh")
            stamp = datetime.fromisoformat(lr.replace("Z", "+00:00")).timestamp()
            return True, 0 <= time.time() - stamp <= 120
    except Exception:
        return True, False


def run_single_cycle(
    config: dict[str, Any],
    *,
    store: InboxStore | None = None,
    watermarks_path: Path = AGENT_WATERMARKS_PATH,
    pending_path: Path = PENDING_WATERMARKS_PATH,
    extractor_fn: Any | None = None,
    completion_checker_fn: Any | None = None,
    force_refresh: bool = False,
    lookback_hours: int = 0,
    now: datetime | None = None,
    ignore_quiet_hours: bool = False,
    lock_path: Path | None = None,
    max_seconds: float | None = None,
    max_batches: int | None = None,
    on_progress: Any | None = None,
    cancel_check: Any | None = None,
) -> dict[str, Any]:
    draft_reply_enabled = bool(config.get("draft_reply_enabled", False))
    if is_local_patrol_disabled(config):
        res = {
            "ok": True,
            "skipped": True,
            "skip_code": "disabled",
            "reason": "Swarm 托管巡查已接管，本地小模型巡检已关闭",
            "added_count": 0,
            "completed_count": 0,
            "draft_reply_enabled": draft_reply_enabled,
            "drafts_created": 0,
        }
        _write_runtime_patrol_record(config, res)
        return res

    if not ignore_quiet_hours:
        in_quiet, quiet_reason = is_in_quiet_hours(config, now=now)
        if in_quiet:
            res = {
                "ok": True,
                "skipped": True,
                "skip_code": "quiet_hours",
                "reason": quiet_reason,
                "added_count": 0,
                "completed_count": 0,
                "draft_reply_enabled": draft_reply_enabled,
                "drafts_created": 0,
            }
            _write_runtime_patrol_record(config, res)
            return res

    from .wechat_live import auto_configure_installed
    if auto_configure_installed():
        config = read_worker_config()

    effective_lock_path = lock_path
    if effective_lock_path is None:
        rt_dir = str(config.get("runtime_dir") or "").strip()
        if rt_dir:
            effective_lock_path = Path(rt_dir) / "patrol.lock"

    file_lock = PatrolFileLock(effective_lock_path)
    if not file_lock.acquire():
        res = {
            "ok": True,
            "skipped": True,
            "skip_code": "locked",
            "reason": "另一巡检进程正在运行（patrol.lock 已占用），本轮跳过防撞车",
            "added_count": 0,
            "completed_count": 0,
            "draft_reply_enabled": draft_reply_enabled,
            "drafts_created": 0,
        }
        _write_runtime_patrol_record(config, res)
        return res

    try:
        return _run_single_cycle_unlocked(
            config,
            store=store,
            watermarks_path=watermarks_path,
            pending_path=pending_path,
            extractor_fn=extractor_fn,
            completion_checker_fn=completion_checker_fn,
            force_refresh=force_refresh,
            # Late arrivals must get the same coverage as a manual WeChat rescan.
            # The reader still enforces consent and retains any earlier cursor.
            lookback_hours=max(WECHAT_PRIORITY_HOURS, lookback_hours or 0),
            draft_reply_enabled=draft_reply_enabled,
            max_seconds=max_seconds,
            max_batches=max_batches,
            on_progress=on_progress,
            cancel_check=cancel_check,
        )
    finally:
        file_lock.release()


def _run_single_cycle_unlocked(
    config: dict[str, Any],
    *,
    store: InboxStore | None,
    watermarks_path: Path,
    pending_path: Path,
    extractor_fn: Any | None,
    completion_checker_fn: Any | None,
    force_refresh: bool,
    lookback_hours: int,
    draft_reply_enabled: bool,
    max_seconds: float | None = None,
    max_batches: int | None = None,
    on_progress: Any | None = None,
    cancel_check: Any | None = None,
) -> dict[str, Any]:
    def report(text: str) -> None:
        if callable(on_progress):
            on_progress(text)

    wechat_url = worker_wechat_url(config)
    from .patrol import run
    store = store or InboxStore()
    if ((config.get("backend") == "rules" or config.get("onboarding_completed")) and not config.get("wechat_cli_dir")
            and wechat_url == DEFAULT_WECHAT_URL):
        with store._connect() as db:
            if not any(wechat_scope(db)):
                return dict(ok=True, skipped=True, skip_code="no_scope", reason="尚未选择微信会话",
                            added_count=0, completed_count=0, added_tasks=[], llm_errors=[])
    report("连接本地微信服务…")
    native = wechat_db_client.native_mode(config)
    alive, auto_refresh = _is_wechat_cli_fresh(wechat_url, config)
    if not alive and not native:
        report("正在启动本地微信服务…")
        alive, auto_refresh = ensure_wechat_cli_running(wechat_url, cli_dir=config.get("wechat_cli_dir", ""), config=config)
    pulled = {"ok": False, "account_key": ""}
    if alive:
        report("正在刷新并拉取微信消息…")
        try:
            pulled = pull_new_messages_for_review(
                base_url=wechat_url, worker_cfg=config, max_sessions=int(config.get("max_sessions") or 25),
                do_refresh=force_refresh or not auto_refresh, watermarks_path=watermarks_path,
                pending_path=pending_path, store=store, lookback_hours=lookback_hours, internal_queue=True,
            )
        except Exception as exc:
            pulled["error"] = type(exc).__name__
    if not pulled.get("ok"):
        pulled.setdefault("account_key","")
    if not alive and not native:
        # Retry only previously authorized on-disk work, never guess among multiple accounts.
        with store._connect() as db:
            accounts = db.execute("SELECT account_key FROM provider_rules WHERE provider='wechat'").fetchall()
            if len(accounts)==1:
                pulled["account_key"]=accounts[0][0]
    result = run(
        config,
        store,
        pulled,
        extractor_fn,
        completion_checker_fn,
        watermarks_path,
        pending_path,
        max_seconds=max_seconds,
        max_batches=max_batches,
        on_progress=on_progress,
        cancel_check=cancel_check,
    )
    # Best-effort: new tasks get categorized (or receive AI-generated category
    # proposals) after extraction. No real AI backend means a quick local no-op;
    # failures never break patrol.
    try:
        from .category_ai import classify_pending_quiet

        classified = None if result.get("model_blocked") else classify_pending_quiet(store, config, limit=8)
        if classified:
            result["category_classification"] = classified
    except Exception as exc:
        result["category_classification"] = {
            "error": type(exc).__name__,
            "message": "AI 分类暂未完成",
        }
    _write_runtime_patrol_record(config, result)
    return result


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(prog="auto-todo-worker")
    parser.add_argument("--once", action="store_true", help="Run one cycle and exit")
    parser.add_argument("--interval-minutes", type=int, default=None)
    parser.add_argument(
        "--backend",
        choices=["rules", "ollama", "deepseek", "local_openai", "openai_compatible", "swarm", "disabled", "none"],
        default=None,
    )
    parser.add_argument("--model", default=None)
    parser.add_argument("--force-refresh", action="store_true")
    parser.add_argument("--ignore-quiet-hours", action="store_true")
    args = parser.parse_args(argv)

    cfg = load_or_create_worker_config(
        overrides={
            "interval_minutes": args.interval_minutes,
            "backend": args.backend,
            "model": args.model,
        }
    )

    interval_min = max(1, int(cfg.get("interval_minutes") or DEFAULT_INTERVAL_MINUTES))
    model_name = resolve_llm_settings(cfg)["model"]
    qs = cfg.get("quiet_hours_start", DEFAULT_QUIET_HOURS_START)
    qe = cfg.get("quiet_hours_end", DEFAULT_QUIET_HOURS_END)
    print(
        f"[AutoTodoWorker] 启动离线静默巡检 | 引擎={cfg['backend']}:{model_name} | "
        f"间隔={interval_min}分钟 | 夜间静默={qs}:00–{qe}:00 | 自动草稿={'开' if cfg.get('draft_reply_enabled') else '关'} | "
        f"显存释放={cfg.get('keep_alive', '30s')}",
        flush=True,
    )

    if args.once:
        res = run_single_cycle(
            cfg,
            force_refresh=args.force_refresh,
            ignore_quiet_hours=args.ignore_quiet_hours,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2), flush=True)
        return 0 if res.get("ok") else 1

    try:
        while True:
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            try:
                res = run_single_cycle(
                    cfg,
                    force_refresh=args.force_refresh,
                    ignore_quiet_hours=args.ignore_quiet_hours,
                )
                if res.get("ok"):
                    if res.get("skipped"):
                        print(f"[{ts}] SKIP | {res.get('reason')}", flush=True)
                    else:
                        log_summary = ((res.get("log") or {}).get("summary")) or ""
                        print(
                            f"[{ts}] OK | added={res.get('added_count', 0)} | todo={res.get('todo_total', '?')} | {log_summary}",
                            flush=True,
                        )
                else:
                    print(f"[{ts}] WARN | {res.get('error')}", flush=True)
            except Exception as exc:
                print(f"[{ts}] ERROR | {exc}", flush=True)
            time.sleep(interval_min * 60)
    except KeyboardInterrupt:
        print("[AutoTodoWorker] 已停止。", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
