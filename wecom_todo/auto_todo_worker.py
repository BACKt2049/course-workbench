"""Automated WeCom (企业微信) AI To-Do Extraction Worker.

Mirrors `qq_todo/auto_todo_worker.py` and reuses `bridge.storage.InboxStore` +
`bridge.llm_client.chat_json_completion` so standalone WeCom mode and 3-way hybrid mode
share the exact same SQLite todo store (`~/.wechat-agent-bridge/inbox.db`) and LLM config.
"""

from __future__ import annotations

import argparse
import re
import time
from dataclasses import asdict
from datetime import datetime
from typing import Any, Callable

from bridge.task_prompt import (
    STRONG_SIGNAL_RE as WECOM_STRONG_SIGNAL_RE,
    SYSTEM_PROMPT as WECOM_EXTRACT_SYSTEM_PROMPT,
    TODO_JSON_SCHEMA as WECOM_TODO_JSON_SCHEMA,
)
from bridge.source_status import scan_report
from bridge.extraction import normalize_inbox_priority, standalone_batches, standalone_input
from bridge.extraction import standalone_groups, standalone_noise, standalone_candidates

# Keep the original worker module imports available to callers.
from bridge.extraction import ACK as ACK, standalone_items as standalone_items
from bridge.source_status import fetch_failures as fetch_failures, fetch_summary as fetch_summary
from bridge.task_prompt import EXTRACTION_CONTEXT as EXTRACTION_CONTEXT, EXTRACTION_TOKENS as EXTRACTION_TOKENS

from .config import WeComConfig, load_wecom_config
from .wecom_source import WeComMessage as WeComMessage, WeComMessageSource

# Enterprise & campus chat noise filter (drops pure acknowledgements / stickers / filler)
WECOM_NOISE_EXACT_RE = re.compile(
    r"^(?:"
    r"(?:\[[^\]]{1,12}\]\s*)+|"
    r"(?:\+\s*1|1+|2+|6+|ok+|okay|yes|no|kk+|roger|copy|noted|done|好|好的|好滴|好嘞|行|可以|没问题|"
    r"收到|收到啦|收到！|收到谢谢|收到了|已收到|已看|已阅|已悉|辛苦|辛苦了|谢谢|感谢|多谢|赞|棒|加油|"
    r"嗯+|哦+|啊+|哈哈+|呵呵+|好的收到|收到好的|明白|了解|懂了|知道了)"
    r"[\s！!。，,？?~～\.…]*)$",
    re.IGNORECASE,
)

def is_wecom_noise_message(text: str) -> bool:
    """Return True if a WeCom message is pure filler/acknowledgement noise."""
    return standalone_noise(text, WECOM_NOISE_EXACT_RE, WECOM_STRONG_SIGNAL_RE)


class WeComAutoTodoWorker:
    """Orchestrates incremental WeCom scanning, noise filtering, LLM extraction & InboxStore upsert."""

    def __init__(
        self,
        config: WeComConfig | dict[str, Any] | None = None,
        *,
        source: WeComMessageSource | None = None,
        store: Any | None = None,
        worker_cfg: dict[str, Any] | None = None,
        llm_fn: Callable[..., dict[str, Any]] | None = None,
    ) -> None:
        self.config = (
            config
            if isinstance(config, WeComConfig)
            else WeComConfig.from_dict(config) if isinstance(config, dict) else load_wecom_config()
        )
        self.source = source or WeComMessageSource(self.config)
        self._store = store
        self._worker_cfg = worker_cfg
        self._llm_fn = llm_fn

    def _get_store(self) -> Any:
        if self._store is None:
            from bridge.storage import InboxStore

            self._store = InboxStore()
        return self._store

    def _get_worker_cfg(self) -> dict[str, Any]:
        if self._worker_cfg is None:
            from bridge.auto_todo_worker import load_or_create_worker_config

            self._worker_cfg = load_or_create_worker_config()
        return self._worker_cfg

    def run_once(
        self,
        *,
        lookback_hours: float | None = None,
        dry_run: bool = False,
        limit: int = 500,
    ) -> dict[str, Any]:
        """Run one scan -> noise filter -> LLM extraction -> InboxStore commit cycle."""
        from bridge import auto_todo_worker as bridge_worker
        from bridge import llm_client as bridge_llm

        t0 = time.perf_counter()
        hours = float(lookback_hours if lookback_hours is not None else self.config.lookback_hours)
        since_ts = max(0, int(time.time()) - int(hours * 3600)) if hours > 0 else 0

        try:
            from bridge.providers import standalone_batch
            messages,source_meta = standalone_batch(self._get_store(),"wecom",self.source,since_ts,
                bridge_llm.resolve_llm_settings(self._get_worker_cfg()),limit)
        except Exception as exc:
            return {
                "ok": False, "status": "failed", "failed_count": 1,
                "platform": "wecom",
                "source_mode": self.source.mode,
                "fetched_count": 0,
                "filtered_noise_count": 0,
                "groups_evaluated": 0,
                "added_count": 0,
                "added_tasks": [],
                "error": type(exc).__name__,
                "message":"请检查企微连接、账号和采集授权",
            }

        source_mode = str(source_meta.get("source_mode") or f"wecom_{self.source.mode}")
        grouped, filtered_noise_count = standalone_groups(messages, is_wecom_noise_message, "企微群聊")

        store = self._get_store()
        worker_cfg = self._get_worker_cfg()
        llm_settings = bridge_llm.resolve_llm_settings(worker_cfg)

        evaluated = set()
        batches_evaluated = 0
        added_tasks: list[dict[str, Any]] = []
        llm_errors: list[str] = []
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
        ollama_checked = False

        def chat(*args, **kwargs):
            fn = self._llm_fn if self._llm_fn is not None else bridge_llm.chat_json_completion
            return fn(llm_settings, *args, **kwargs)

        for (chat_type, chat_id, chat_name), chat_msgs in standalone_batches(grouped, source_meta):
            listed, ordinary, digest = standalone_input(chat_msgs, chat_type, chat_id, chat_name, source_meta)
            if not digest and not listed:
                filtered_noise_count += len(chat_msgs)
                continue

            evaluated.add((chat_type, chat_id))
            batches_evaluated += 1
            if digest and self._llm_fn is None and llm_settings["backend"] == "ollama" and not ollama_checked:
                ollama_checked = True
                ollama_url = str(
                    worker_cfg.get("ollama_url")
                    or llm_settings.get("base_url")
                    or bridge_worker.DEFAULT_OLLAMA_URL
                )
                bridge_worker.ensure_ollama_running(
                    ollama_url,
                    ollama_models_dir=str(worker_cfg.get("ollama_models_dir") or ""),
                    runtime_dir=str(worker_cfg.get("runtime_dir") or ""),
                )
            chat_kind = {"group": "群聊", "private": "私聊", "app": "应用通知"}.get(chat_type, "群聊")

            # Legacy titles have no reliable account binding.
            existing_block = done_block = "（无）"
            user_prompt = (
                f"当前时间：{now_str}\n"
                f"已有未完成待办（请勿重复输出）：\n{existing_block}\n\n"
                f"已完成待办（用户已打勾，严禁重开）：\n{done_block}\n\n"
                f"企业微信会话：{chat_name}（{chat_kind}）\n"
                f"最新消息：\n{digest}\n\n"
                '请按系统格式返回任务，引用对应的 message_id 和连续原文 quote。'
            )

            try:
                candidates = standalone_candidates(
                    chat, WECOM_EXTRACT_SYSTEM_PROMPT, WECOM_TODO_JSON_SCHEMA, user_prompt,
                    listed, ordinary, digest,
                    source_meta.get("policies", {}).get(str(chat_id), {}) if not listed and len(chat_msgs) == 1 else None,
                )
            except Exception as exc:
                llm_errors.append(type(exc).__name__)
                continue

            for item in candidates:
                title = item["title"]
                detail = item.get("detail", "")
                ref = item["evidence"][0][0]
                deadline = item["deadline"]
                prio = normalize_inbox_priority(item.get("priority", "normal"), title=title)
                src_title = chat_name if chat_name.startswith("企微") else f"企微 · {chat_name}"

                if dry_run:
                    added_tasks.append(
                        {
                            "title": title[:80],
                            "detail": detail,
                            "deadline": deadline,
                            "scheduled_date": item.get("scheduled_date", ""),
                            "starts_at": item.get("starts_at", ""),
                            "decision": item.get("decision", "accepted"),
                            "priority": prio,
                            "source_platform": "wecom",
                            "source_title": src_title[:80],
                        }
                    )
                else:
                    task, created = store.service.create(
                        source=("wecom",source_meta["account_key"],chat_id,"standalone",ref+":"+title),
                        title=title[:80],
                        detail=detail,
                        owner="我",
                        **{k: item[k] for k in ("deadline", "starts_at", "scheduled_date", "decision",
                                                "time_raw", "time_origin") if k in item},
                        priority=prio,
                        source_bundle_id=f"wecom:{chat_id}",
                        source_title=src_title[:80],
                        source_platform="wecom",
                        deduplicate=True,
                    )
                    if created:
                        added_tasks.append(asdict(task))

        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        summary = (
            f"企业微信扫描完成（{source_mode}）：拉取 {len(messages)} 条消息，过滤 {filtered_noise_count} 条噪音，"
            f"评估 {len(evaluated)} 个会话，新增 {len(added_tasks)} 项待办（耗时 {elapsed_ms} ms）。"
        )
        report = scan_report(source_meta, source_mode, messages, filtered_noise_count, evaluated,
                             batches_evaluated, added_tasks, llm_errors, elapsed_ms, dry_run, summary)
        report["platform"] = "wecom"
        if not dry_run:
            store.record_sync_log(
                trigger_type="wecom_worker",
                agent_name=f"企微同步 ({llm_settings['model']})",
                bundles_scanned=len(evaluated),
                new_tasks_count=len(added_tasks),
                summary=report["message"],
                status=("success" if added_tasks else "noop") if report["ok"] else "error",
            )

        return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="企业微信 (WeCom) AI 待办自动巡检 Worker")
    parser.add_argument("--once", action="store_true", help="仅执行一次扫描并退出")
    parser.add_argument("--dry-run", action="store_true", help="演练模式（不写入待办库）")
    parser.add_argument("--lookback-hours", type=float, default=None, help="回溯小时数")
    parser.add_argument("--interval-minutes", type=int, default=15, help="循环巡检间隔（分钟）")
    args = parser.parse_args(argv)

    worker = WeComAutoTodoWorker()
    if args.once:
        res = worker.run_once(lookback_hours=args.lookback_hours, dry_run=args.dry_run)
        print(res.get("message", ""))
        return 0 if res.get("ok") else 1

    interval_min = max(1, int(args.interval_minutes or 15))
    print(f"[wecom-todo] 企业微信 AI 自动巡检已启动：每 {interval_min} 分钟扫描一次（Ctrl+C 停止）")
    try:
        while True:
            worker.config = load_wecom_config()
            worker.source = WeComMessageSource(worker.config)
            res = worker.run_once(lookback_hours=args.lookback_hours, dry_run=args.dry_run)
            ts = datetime.now().strftime("%H:%M:%S")
            print(f"[{ts}] {res.get('message', '')}")
            time.sleep(interval_min * 60)
    except KeyboardInterrupt:
        print("\n[wecom-todo] 企业微信自动巡检已停止。")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
