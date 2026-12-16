"""Automated QQ Group AI To-Do Extraction & Auto-Completion Worker.

Workflow (`QQAutoTodoWorker.run_once`):
1. Pull incremental QQ messages via `QQSourceManager` (local_db / onebot / auto).
2. Apply smart Chinese campus/group noise filtering (drops "收到", "+1", "1", "好的",
   "[图片]", stickers, pure filler) and count filtered noise messages.
3. Group remaining messages by chat, evaluate strong actionability signals, and send
   compact digests to the configured LLM (`LLMClient`) for structured JSON extraction.
4. Optionally check open tasks against completion evidence in new messages (`auto_complete_from_chat`).
5. Upsert tasks into `TodoStore` (never reopening completed tasks!) and record sync metrics.
"""

from __future__ import annotations

import argparse
import re
import time
from datetime import datetime
from typing import Any

from bridge.task_prompt import STRONG_SIGNAL_RE, SYSTEM_PROMPT as EXTRACT_SYSTEM_PROMPT, TODO_JSON_SCHEMA
from bridge.source_status import fetch_incomplete, scan_report
from bridge.extraction import normalize_entity, standalone_batches, standalone_input
from bridge.extraction import standalone_groups, standalone_noise, standalone_candidates

# Keep the original worker module imports available to callers.
from bridge.extraction import ACK as ACK, standalone_items as standalone_items
from bridge.source_status import fetch_failures as fetch_failures, fetch_summary as fetch_summary
from bridge.task_prompt import EXTRACTION_CONTEXT as EXTRACTION_CONTEXT, EXTRACTION_TOKENS as EXTRACTION_TOKENS

from .config import load_config
from .llm_client import LLMClient
from .qq_source import QQMessage as QQMessage, QQSourceManager
from .storage import TodoStore

# Smart Chinese campus / QQ group noise filter
NOISE_EXACT_RE = re.compile(
    r"^(?:"
    r"(?:\[[^\]]{1,12}\]\s*)+|"
    r"(?:\+\s*1|1+|2+|6+|ok+|okay|yes|no|kk+|好|好的|好滴|好嘞|好哒|行|行吧|可以|没问题|嗯+|哦+|啊+|"
    r"收到|收到啦|收到！|收到谢谢|收到了|已收到|已看|已阅|已填|已交|已报名|谢谢|感谢|谢谢老师|谢谢学长|谢谢大佬|"
    r"辛苦了|老师辛苦了|赞|厉害|牛|nb|tql|笑死|哈哈+|呵呵+|嘿嘿+|呜呜+|泪目|加油|冲|"
    r"同问|蹲|蹲一个|dd|顶|帮顶|插眼|马住|mark|收藏|对|是的|确实|没错|明白|了解|懂了|知道|知道了)"
    r"[\s！!。，,？?~～\.…]*)$",
    re.IGNORECASE,
)

# Evidence signals that an open task may already be completed or cancelled
COMPLETION_SIGNAL_RE = re.compile(
    r"(已交|交完了|已提交|提交完了|已上传|发过去了|已发送|搞定了|弄好了|完成了|已完成|解决了|"
    r"已报名|已填好|已填完|已打卡|已核对|已缴费|取消了|不用交了|不用了|改期了|作废了)",
    re.IGNORECASE,
)

COMPLETION_SYSTEM_PROMPT = """你是一个极其严谨的中文待办核对助手。给你一个 QQ 会话的最新消息和相关的「未完成待办列表」。
你的唯一任务是判断：最新消息中是否有【明确、直接的证据】表明某条待办已经被本人完成，或群通知已明确取消该事项。

严格规则（宁漏勿误）：
1. 仅当本人 `[我]` 明确表示已提交/已完成/已办理，或通知明确宣布取消该事项时，才把对应整数 id 放入 `completed`。
2. 群里其他同学说“已交/收到”，绝不代表本人已完成，严禁误勾！
3. 只能输出列表里给出的整数 id，并附 10~40 字原因。无确凿证据时返回 `{"completed": []}`。"""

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
                },
                "required": ["id", "reason"],
            },
        }
    },
    "required": ["completed"],
}


def is_noise_message(text: str) -> bool:
    """Return True if a QQ chat message is pure water/filler noise."""
    return standalone_noise(text, NOISE_EXACT_RE, STRONG_SIGNAL_RE)


class QQAutoTodoWorker:
    """Orchestrates incremental QQ message scanning, noise filtering, and AI todo extraction."""

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        store: TodoStore | None = None,
        *,
        source_manager: QQSourceManager | None = None,
        llm_client: LLMClient | None = None,
    ) -> None:
        self.config = config if isinstance(config, dict) else load_config()
        self.store = store if store is not None else TodoStore()
        self.source_manager = source_manager or QQSourceManager(self.config)
        self.llm_client = llm_client or LLMClient(self.config)

    def _compute_since_ts(self, cursor: str, lookback_hours: float | None = None) -> int:
        sync_cfg = self.config.get("sync") or {}
        hours = float(
            lookback_hours
            if lookback_hours is not None
            else (sync_cfg.get("lookback_hours") or 24)
        )
        now_ts = int(time.time())
        fallback_since = max(0, now_ts - int(hours * 3600))
        if lookback_hours is not None:
            return fallback_since
        try:
            watermark = int(self.store.get_sync_meta("last_message_ts:"+cursor, "0") or 0)
        except ValueError:
            watermark = 0
        if watermark > 0:
            # Small 60s overlap to avoid boundary misses; deduplication handles repeats cleanly
            return max(fallback_since, watermark - 60)
        return fallback_since

    def _find_related_open_tasks(
        self,
        chat_name: str,
        group_id: str,
        open_tasks: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        norm_chat = normalize_entity(chat_name)
        norm_gid = normalize_entity(group_id)
        matched: list[dict[str, Any]] = []
        for task in open_tasks:
            src_norm = normalize_entity(task.get("source_chat") or "")
            title_norm = normalize_entity(task.get("title") or "")
            if src_norm and (
                (norm_chat and (src_norm == norm_chat or src_norm in norm_chat or norm_chat in src_norm))
                or (norm_gid and norm_gid in src_norm)
            ):
                matched.append(task)
            elif norm_chat and len(norm_chat) >= 2 and norm_chat in title_norm:
                matched.append(task)
        return matched[:8]

    def run_once(
        self,
        lookback_hours: float | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Run one full scan -> noise filter -> LLM extract -> TodoStore commit cycle."""
        t0 = time.perf_counter()
        def since_ts(cursor):
            return self._compute_since_ts(cursor,lookback_hours)

        try:
            from bridge.storage import InboxStore
            from bridge.providers import standalone_batch
            from .llm_client import resolve_llm_settings

            settings = getattr(self.llm_client,"settings",None) or resolve_llm_settings(self.config)
            messages,source_meta = standalone_batch(InboxStore(),"qq",self.source_manager,since_ts,
                dict(settings,backend=settings["provider"]))
        except Exception as exc:
            return {
                "ok": False, "status": "failed", "failed_count": 1,
                "source_mode": self.source_manager.mode,
                "fetched_count": 0,
                "filtered_noise_count": 0,
                "groups_evaluated": 0,
                "added_count": 0,
                "completed_count": 0,
                "added_tasks": [],
                "completed_ids": [],
                "dry_run": dry_run,
                "error": type(exc).__name__,
                "message": "请检查 QQ 连接、账号和采集授权",
            }

        source_mode = str(source_meta.get("source_mode") or "qq_local_db")
        grouped, filtered_noise_count = standalone_groups(messages, is_noise_message, "QQ群")
        max_msg_ts = max((msg.timestamp for msg in messages), default=0)

        auto_complete = bool((self.config.get("sync") or {}).get("auto_complete_from_chat", True))
        evaluated = set()
        batches_evaluated = 0
        added_tasks: list[dict[str, Any]] = []
        completed_ids: list[int] = []
        llm_errors: list[str] = []

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M")

        for (chat_type, group_id, group_name), chat_msgs in standalone_batches(grouped, source_meta):
            listed, ordinary, digest_body = standalone_input(chat_msgs, chat_type, group_id, group_name, source_meta)
            if not digest_body and not listed:
                filtered_noise_count += len(chat_msgs)
                continue

            evaluated.add((chat_type, group_id))
            batches_evaluated += 1
            chat_kind = "群聊" if chat_type == "group" else "私聊"

            # Do not forward titles from other chats or accounts to this model.
            from bridge.task_service import digest
            scope = digest([source_meta["account_key"],chat_type,group_id])+":"
            scoped = self.store.scoped_tasks(scope)
            pending_tasks = [t for t in scoped if t["status"] != "done" and t["decision"] != "candidate"]
            pending_titles = [t["title"] for t in pending_tasks]
            done_titles = [t["title"] for t in scoped if t["status"]=="done"]
            existing_block = (
                "\n".join(f"- {t}" for t in pending_titles[:30])
                if pending_titles
                else "（当前无未完成待办）"
            )
            done_block = (
                "\n".join(f"- {t}" for t in done_titles[:30])
                if done_titles
                else "（无）"
            )
            user_prompt = (
                f"当前时间：{now_str}\n"
                f"已有未完成待办（请勿重复输出）：\n{existing_block}\n\n"
                f"已完成待办（用户已打勾，严禁重开）：\n{done_block}\n\n"
                f"会话名称：{group_name}（{chat_kind}）\n"
                f"过滤水群后的最新消息：\n{digest_body}\n\n"
                '请按系统格式返回任务，引用对应的 message_id 和连续原文 quote。'
            )

            try:
                candidates = standalone_candidates(
                    self.llm_client.chat_json, EXTRACT_SYSTEM_PROMPT, TODO_JSON_SCHEMA, user_prompt,
                    listed, ordinary, digest_body,
                    source_meta.get("policies", {}).get(str(group_id), {}) if not listed and len(chat_msgs) == 1 else None,
                    recent=pending_titles + done_titles,
                )
            except Exception as exc:
                llm_errors.append(type(exc).__name__)
                continue

            for item in candidates:
                title = item["title"]
                detail = item.get("detail", "")
                ref = item["evidence"][0][0]
                due_text = item["deadline"]
                priority = item.get("priority", "normal")
                category = "QQ 群通知"

                if dry_run:
                    added_tasks.append(
                        {
                            "title": title,
                            "detail": detail,
                            "due_text": due_text,
                            "scheduled_date": item.get("scheduled_date", ""),
                            "starts_at": item.get("starts_at", ""),
                            "decision": item.get("decision", "accepted"),
                            "priority": "medium" if priority == "normal" else priority,
                            "category": category,
                            "source_type": source_mode,
                            "source_chat": group_name,
                        }
                    )
                    pending_titles.append(title)
                else:
                    saved, created = self.store.upsert_ai_task(
                        title=title,
                        detail=detail,
                        priority=priority,
                        due_text=due_text,
                        category=category,
                        source_type=source_mode,
                        source_chat=group_name,
                        source_msg_id=ref, source_scope=scope,
                        scheduled_date=item.get("scheduled_date", ""),
                        starts_at=item.get("starts_at", ""),
                        decision=item.get("decision", "accepted"),
                    )
                    if created:
                        added_tasks.append(saved)
                        pending_titles.append(saved["title"])

            # Optional conservative auto-completion audit
            if auto_complete and pending_tasks and any(
                COMPLETION_SIGNAL_RE.search(m.text) for m in chat_msgs
            ):
                related = self._find_related_open_tasks(group_name, group_id, pending_tasks)
                if related:
                    allowed_ids = {int(t["id"]) for t in related}
                    task_lines = "\n".join(
                        f"- id={t['id']} | {t['title']} | 截止={t['due_text'] or '无'}"
                        for t in related
                    )
                    comp_prompt = (
                        f"会话：{group_name}（{chat_kind}）\n"
                        f"相关未完成待办：\n{task_lines}\n\n"
                        f"最新聊天记录：\n{digest_body}\n\n"
                        '如存在明确完成或取消证据，返回 {"completed": [{"id": 123, "reason": "..."}]}，否则返回 {"completed": []}。'
                    )
                    try:
                        comp_res = self.llm_client.chat_json(
                            COMPLETION_SYSTEM_PROMPT,
                            comp_prompt,
                            temperature=0.0,
                            max_tokens=400,
                            ollama_format=COMPLETION_JSON_SCHEMA,
                        )
                    except Exception as exc:
                        llm_errors.append(type(exc).__name__)
                        comp_res = {}
                    raw_comp = comp_res.get("completed") if isinstance(comp_res, dict) else []
                    for citem in raw_comp if isinstance(raw_comp, list) else []:
                        if not isinstance(citem, dict):
                            continue
                        try:
                            cid = int(citem.get("id"))
                        except (TypeError, ValueError):
                            continue
                        if cid not in allowed_ids or cid in completed_ids:
                            continue
                        if not dry_run:
                            updated = self.store.set_task_status(cid, "done")
                            if updated is not None:
                                completed_ids.append(cid)
                        else:
                            completed_ids.append(cid)

        if not dry_run:
            try:
                prev_noise = int(self.store.get_sync_meta("filtered_noise_count", "0") or 0)
            except ValueError:
                prev_noise = 0
            self.store.set_sync_meta("filtered_noise_count", prev_noise + filtered_noise_count)
            self.store.set_sync_meta("last_sync_at", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
            self.store.set_sync_meta("last_source_mode", source_mode)
            if max_msg_ts > 0 and not llm_errors and not source_meta.get("truncated") and not fetch_incomplete(source_meta):
                self.store.set_sync_meta("last_message_ts:"+source_meta["cursor"], max_msg_ts)

        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        summary = (
            f"扫描完成：拉取 {len(messages)} 条消息，过滤 {filtered_noise_count} 条水群噪音，"
            f"提炼 {len(added_tasks)} 条新待办，自动画勾 {len(completed_ids)} 条（耗时 {elapsed_ms} ms）。"
        )
        report = scan_report(source_meta, source_mode, messages, filtered_noise_count, evaluated,
                             batches_evaluated, added_tasks, llm_errors, elapsed_ms, dry_run, summary)
        if llm_errors:
            report["message"] += f" 部分群组 AI 调用失败：{'; '.join(llm_errors[:2])}"
        return dict(report, completed_count=len(completed_ids), completed_ids=completed_ids)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="QQ 待办助手自动巡检后台 Worker")
    parser.add_argument("--once", action="store_true", help="仅执行一次扫描并退出")
    parser.add_argument("--dry-run", action="store_true", help="演练模式（不写入数据库）")
    parser.add_argument("--lookback-hours", type=float, default=None, help="回溯小时数")
    parser.add_argument("--interval-minutes", type=int, default=None, help="循环巡检间隔（分钟）")
    args = parser.parse_args(argv)

    cfg = load_config()
    worker = QQAutoTodoWorker(config=cfg)

    if args.once:
        res = worker.run_once(lookback_hours=args.lookback_hours, dry_run=args.dry_run)
        print(res.get("message", ""))
        return 0 if res.get("ok") else 1

    interval_min = max(
        1,
        int(args.interval_minutes or (cfg.get("sync") or {}).get("interval_minutes") or 15),
    )
    print(f"[qq-todo-studio] 自动巡检已启动：每 {interval_min} 分钟巡检一次 QQ 群聊（Ctrl+C 停止）")
    try:
        while True:
            worker.config = load_config()
            worker.source_manager = QQSourceManager(worker.config)
            worker.llm_client = LLMClient(worker.config)
            res = worker.run_once(lookback_hours=args.lookback_hours, dry_run=args.dry_run)
            ts = datetime.now().strftime("%H:%M:%S")
            print(f"[{ts}] {res.get('message', '')}")
            time.sleep(interval_min * 60)
    except KeyboardInterrupt:
        print("\n[qq-todo-studio] 自动巡检已停止。")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
