"""WeChat model adapters and queue reporting."""

from dataclasses import asdict

from . import extraction
from .ingestion import WECHAT_PRIORITY_HOURS
from .llm_client import resolve_llm_settings, normalize_openai_chat_url
from .task_service import encode, now, uid


def model_calls(config, extractor=None, checker=None):
    from . import auto_todo_worker as worker

    settings = resolve_llm_settings(config)
    backend = settings["backend"]
    model = settings["model"]

    def call(prompt, related=None, *, existing_titles=None, done_titles=None):
        if backend == "rules":
            return []
        if related is None and extractor:
            return extractor(prompt, list(existing_titles or []))
        if related is not None and checker:
            return checker(prompt, related)
        if related is not None and extractor:
            return []
        if backend == "ollama":
            url = config.get("ollama_url") or worker.DEFAULT_OLLAMA_URL
            if not worker.ensure_ollama_running(
                url,
                ollama_models_dir=config.get("ollama_models_dir") or worker.DEFAULT_OLLAMA_MODELS_DIR,
                runtime_dir=config.get("runtime_dir") or worker.DEFAULT_RUNTIME_DIR,
            ):
                raise RuntimeError("Ollama 未启动")
            keep_alive = config.get("keep_alive") or "30s"
            if related is None:
                return worker.call_ollama_extract(
                    prompt,
                    list(existing_titles or []),
                    done_titles=done_titles,
                    model=model,
                    ollama_url=url,
                    keep_alive=keep_alive,
                )
            return worker.call_ollama_check_completions(
                prompt, related, model=model, ollama_url=url, keep_alive=keep_alive
            )
        if backend == "deepseek":
            if not settings["api_key"]:
                raise ValueError("未配置密钥")
            api_url = normalize_openai_chat_url(settings["base_url"])
            if related is None:
                return worker.call_deepseek_extract(
                    prompt,
                    list(existing_titles or []),
                    done_titles=done_titles,
                    model=model,
                    api_key=settings["api_key"],
                    timeout_sec=settings["timeout_sec"],
                    api_url=api_url,
                )
            return worker.call_deepseek_check_completions(
                prompt,
                related,
                model=model,
                api_key=settings["api_key"],
                timeout_sec=settings["timeout_sec"],
                api_url=api_url,
            )
        if related is None:
            return worker.call_openai_compatible_extract(
                prompt,
                list(existing_titles or []),
                done_titles=done_titles,
                settings=settings,
            )
        return worker.call_openai_compatible_check_completions(prompt, related, settings=settings)

    return dict(settings, legacy_extractor=bool(extractor)), call


def run(
    config,
    store,
    pulled,
    extractor,
    checker,
    watermarks,
    pending,
    *,
    max_seconds=None,
    max_batches=None,
    on_progress=None,
    cancel_check=None,
):
    run_id, stamp = uid(), now()
    settings, call = model_calls(config, extractor, checker)
    # Only the legacy in-memory adapter supplies raw conversations without an account.
    settings["direct_import"] = bool(pulled.get("ok") and "account_key" not in pulled and pulled.get("new_conversations"))
    budget = int(config.get("batch_budget") or 100)
    if max_batches is not None:
        budget = min(budget, max(1, int(max_batches)))
    result = extraction.run_queue(
        store,
        pulled,
        settings,
        call,
        call,
        budget,
        max_seconds=max_seconds,
        on_progress=on_progress,
        cancel_check=cancel_check,
    )
    result.update(
        {
            key: pulled.get(key, 0)
            for key in ("sessions_checked", "total_new_messages", "saved", "fetched", "excluded")
        }
    )
    result.update({key: pulled.get(key, []) for key in ("failed_fetch", "uncovered")})
    result.update(refresh_failed=bool(pulled.get("refresh_failed")), offline=not pulled.get("ok"))
    fetch_ok = bool(pulled.get("ok")) and not result["refresh_failed"] and not result["failed_fetch"]
    errors = (
        int(result["refresh_failed"])
        + len(result["failed_fetch"])
        + len(result["llm_errors"])
        + int(not pulled.get("ok"))
    )
    result.update(
        run_id=run_id,
        ok=not errors,
        fetch_ok=fetch_ok,
        partial=bool(errors and (fetch_ok or result["processed_batches"] or result["saved"])),
        draft_reply_enabled=False,
        drafts_created=0,
        truncated=pulled.get("truncated", False),
    )
    if pending.exists() and pulled.get("ok"):
        pending.replace(watermarks)
    labels = {
        "rules": "内置本地规则",
        "ollama": "本地模型",
        "deepseek": "DeepSeek",
        "local_openai": "本地 OpenAI 兼容",
        "openai_compatible": "自定义 API",
    }
    label = labels.get(settings["backend"], "模型")
    if not errors:
        label += f" ({settings['model']})"
    summary = (
        f"{label} 巡检 {result['sessions_checked']} 个会话，保存 {result['saved']} 条消息，"
        f"新增 {result['added_count']} 项，完成 {result['completed_count']} 项，"
        f"待处理 {result['pending']} 条，近 {WECHAT_PRIORITY_HOURS} 小时待处理 {result['priority_pending']} 条，"
        f"近 24 小时待处理 {result['recent_pending']} 条"
        f"（其中失败 {result['recent_failed']} 条），死信 {result['dead_letter_count']} 批，"
        f"排除 {result['excluded']} 个，未覆盖 {len(result['uncovered'])} 个，失败 {errors} 个。"
    )
    if result.get("review_count"):
        summary += f"本轮有 {result['review_count']} 条记录需核对，请在来源中查看消息处理记录。"
    if settings["backend"] == "rules" and not errors:
        summary += "（自动巡检未配置 AI 模型，仅处理本人明确清单，普通聊天已跳过）"
    if errors:
        if result["offline"]:
            reason = "数据源离线"
        elif result["refresh_failed"]:
            reason = "刷新失败，使用已有快照"
        elif result["failed_fetch"]:
            reason = "部分会话拉取失败"
        else:
            reason = "微信拉取正常，部分批次 AI 提炼异常"
        codes = sorted({item["error"] for item in result["llm_errors"]})
        summary = reason + ("（" + "、".join(codes) + "）" if codes else "") + "。" + summary
        if result.get("model_blocked"):
            summary += "本轮已暂停模型请求，未处理的消息保留到下次巡检。"
        result["error"] = summary
    result["summary"] = summary
    result["status"] = (
        "error" if result["offline"] else "partial" if result["partial"] else "error" if errors
        else "success" if result["processed_batches"] else "noop"
    )
    with store._connect() as db:
        report = {
            k: v for k, v in result.items() if k not in ("added_tasks", "completed_tasks", "status_changes")
        }
        db.execute("INSERT INTO patrols VALUES(?,?,?)", (run_id, stamp, encode(report)))
    result["log"] = asdict(
        store.record_sync_log(
            trigger_type="auto_worker",
            agent_name=label,
            bundles_scanned=result["sessions_checked"],
            new_tasks_count=result["added_count"],
            summary=summary,
            status=result["status"],
        )
    )
    return result
