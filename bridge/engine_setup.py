"""Local-only engine configuration. Never serialize a worker config or a probe response."""
import os
import re
from threading import Lock

from . import auto_todo_worker as worker, llm_client, model_profiles, wechat_db_client
from .json_files import write_json

_lock = Lock()
STATES = {"offline_ready": "内置规则 · 离线已就绪", "ready": "连接成功", "model_missing": "Ollama 已运行，目标模型未安装",
          "offline": "Ollama 未启动或无法连接", "key_missing": "请填写 API Key", "failed": "连接失败，请检查地址、模型和密钥"}


def _public(cfg):
    settings = llm_client.resolve_llm_settings(cfg)
    backend = settings["backend"]
    if backend not in llm_client.LLM_PROVIDER_PRESETS:
        return dict(backend="disabled", provider_label="手动模式", model="", engine_state="disabled",
                    has_api_key=False, api_key_masked="", template_id="")
    key = settings["api_key"]
    model = settings["model"]
    secrets = (key, model_profiles.read_secret(cfg), model_profiles.read_secret(cfg, "deepseek_api_key"))
    if not re.fullmatch(r"[\w.-]+(?:[/:][\w.-]+)*", model) or any(k and k in model for k in secrets):
        model = ""
    if worker.is_local_patrol_disabled(cfg):
        state = "disabled"
    elif backend == "rules":
        state = "offline_ready"
    elif backend == "ollama":
        state = "offline"
        if not model_profiles.validate_profile(backend, settings["base_url"], model):
            state = llm_client.test_llm_connection(settings, timeout_sec=0.6).get("engine_state", state)
    elif settings["requires_api_key"]:
        state = "key_configured" if key else "key_missing"
    else:
        state = "configured"
    template = next((t["id"] for t in llm_client.CLOUD_MODEL_TEMPLATES if backend == t["backend"]
                     and t["base_url"] and model_profiles.same_endpoint(settings["base_url"], t["base_url"])), "")
    saved = [t["id"] for t in llm_client.CLOUD_MODEL_TEMPLATES if t["base_url"]
             and model_profiles.saved_key(cfg, t["id"], t["base_url"])]
    return dict(backend=backend, model=model, provider_label=settings["provider_label"], engine_state=state,
                saved_templates=saved,
                has_api_key=bool(key), api_key_masked=llm_client.mask_api_key(key), template_id=template)


def status_from_counts(selected, all_chats, count):
    from .wechat_live import auto_configure_installed
    auto_configure_installed()
    cfg = worker.read_worker_config()
    report = wechat_db_client.diagnose_wechat_connection(
        worker.worker_wechat_url(cfg), cfg.get("wechat_cli_dir", ""), timeout=0.5, worker_cfg=cfg)
    return dict(**_public(cfg), needs_onboarding=not (cfg.get("onboarding_completed") or selected or all_chats or count),
                templates=llm_client.CLOUD_MODEL_TEMPLATES, wechat_diagnosis=report, wechat_source=_source(cfg, report),
                selected_wechat_count=selected, task_count=count)


def status(db):
    selected, all_chats = worker.wechat_scope(db)
    count = db.execute("SELECT count(*) FROM tasks").fetchone()[0]
    return status_from_counts(selected, all_chats, count)


def _draft(cfg, body):
    backend = body["backend"]
    if backend not in llm_client.LLM_PROVIDER_PRESETS:
        raise ValueError("未知引擎")
    old = llm_client.resolve_llm_settings(cfg)
    same = old["backend"] == backend
    default = old if same else llm_client.resolve_llm_settings({"backend": backend})
    prefix = {"ollama": "ollama_url", "deepseek": "deepseek_url"}.get(backend, "api_base_url")
    url = body.get("base_url", body.get(prefix, default["base_url"])).strip().rstrip("/")
    if backend == "deepseek":
        url = llm_client.normalize_deepseek_base_url(url)
    field = "deepseek_model" if backend == "deepseek" else "api_model"
    model = body.get("model", body.get(field, default["model"])).strip()
    problem = model_profiles.validate_profile(backend, url, model)
    if problem:
        raise ValueError(problem)
    problem = model_profiles.validate_model_name(model)
    if problem:
        raise ValueError(problem)
    key = body.get("api_key", body.get("deepseek_api_key", "") if backend == "deepseek" else "").strip()
    profile = model_profiles.profile_id(backend, url)
    if not key and backend not in ("rules", "ollama"):
        keep = body.get("keep_existing_key") is True
        if same and model_profiles.same_endpoint(url, old["base_url"]):
            field = model_profiles.key_field(backend)
            existing = model_profiles.read_secret(cfg, field)
            if not existing and field + "_protected" in cfg:
                raise model_profiles.SecretUnavailable()
            if keep:
                key = existing
        elif keep:
            key = model_profiles.saved_key(cfg, profile, url, require_readable=True)
            if not key and ((same and old["api_key"]) or profile in cfg.get("model_profiles", {})):
                raise ValueError("更换地址后请重新填写密钥")
    result = dict(cfg, enabled=True, backend=backend, active_profile=profile)
    if backend == "ollama":
        result.update(ollama_url=url, model=model)
    elif backend == "deepseek":
        result.update(deepseek_url=url, deepseek_model=model)
    elif backend != "rules":
        result.update(api_base_url=url, api_model=model)
    return model_profiles.with_key(result, key)


def list_models(body):
    """Fetch the provider's own model list; the UI never accepts a typed model."""
    with _lock:
        current = worker.read_worker_config()
    backend = body.get("backend") or current.get("backend") or "ollama"
    if backend not in llm_client.LLM_PROVIDER_PRESETS:
        raise ValueError("未知引擎")
    if backend == "rules":
        return {"ok": True, "models": ["local-rules"], "error": ""}
    draft = _draft(current, dict(body, backend=backend, model=body.get("model") or "__fetch__"))
    settings = llm_client.resolve_llm_settings(draft)
    if settings["requires_api_key"] and not settings["api_key"]:
        return {"ok": False, "models": [],
                "error": "请先填写 API Key；若已有保存的密钥，请保留原密钥后再获取模型。"}
    result = llm_client.list_available_models(settings)
    if result.get("ok") and not result.get("models"):
        if backend == "ollama":
            message = "Ollama 已连接，但尚未安装任何模型。请先运行 `ollama pull <模型名>`，再重新获取。"
        else:
            message = "服务商返回了空模型列表。请确认 API Key 有模型权限，并确认接口支持 /models 接口；" + llm_client._connection_hint(backend)
        return {"ok": False, "models": [], "error": message}
    return result


def _safe_message(text, settings, cfg):
    value = str(text or "").strip()[:500]
    secrets = (
        settings.get("api_key", ""), model_profiles.read_secret(cfg),
        model_profiles.read_secret(cfg, "deepseek_api_key"),
        os.environ.get("DEEPSEEK_API_KEY", ""), os.environ.get("OPENAI_API_KEY", ""),
    )
    for secret in secrets:
        if secret:
            value = value.replace(secret, "***")
    return value


def configure(body, *, test=False):
    with _lock:
        current = worker.read_worker_config()
        if test and "backend" not in body:
            body = dict(body, backend=current.get("backend", "ollama"), keep_existing_key=True)
        try:
            cfg = _draft(current, body) if "backend" in body else dict(current)
            if not test:
                if body.get("dismiss_onboarding") is True:
                    cfg["onboarding_completed"] = True
                elif "backend" not in body:
                    raise ValueError("请选择引擎")
                cfg = model_profiles.for_storage(current, cfg)
                write_json(worker.WORKER_CONFIG_PATH, cfg, settings=True)
        except model_profiles.SecretUnavailable:
            message = "无法解密模型密钥，请检查 Windows 账户。原配置已保留。"
            return dict(ok=False, saved=False, engine_state="key_missing", has_api_key=False,
                        api_key_masked="", message=message, error=message)
    if not test:
        return _public(cfg)
    settings = llm_client.resolve_llm_settings(cfg)
    if settings["requires_api_key"] and not settings["api_key"]:
        state = "key_missing"
        message = STATES[state]
    else:
        result = llm_client.test_llm_connection(settings)
        ok = bool(result.get("ok"))
        state = result.get("engine_state", "ready" if ok else "failed")
        if state not in STATES:
            state = "ready" if ok else "failed"
        message = _safe_message(result.get("message") or STATES[state], settings, cfg) or STATES[state]
    ok = state in ("offline_ready", "ready")
    return dict(ok=ok, engine_state=state, message=message, error="" if ok else message)


def _source(cfg, report):
    from .wechat_cli_reader import components, prepare_components

    return dict(mode=cfg.get("wechat_reader_mode") or "auto",
                bundled_cli_available=bool(components()),
                live_reader_available=os.name == "nt" and bool(prepare_components()),
                has_data_dir=bool(cfg.get("wechat_data_dir")), has_media_dir=bool(cfg.get("wechat_media_dir")),
                has_self_wxid=bool(cfg.get("wechat_self_wxid")), builtin_reader_ready=True,
                snapshot_updated_at=report.get("snapshot_updated_at", ""))


def configure_wechat(body, *, test=False):
    from .wechat_sqlite_reader import local_directory

    with _lock:
        current = worker.read_worker_config()
    mode = body.get("reader_mode", "auto")
    if mode not in ("auto", "http", *wechat_db_client.SNAPSHOT_MODES):
        raise ValueError("请选择微信读取方式")
    cleaned = {}
    for key in ("wechat_data_dir", "wechat_media_dir", "wechat_self_wxid", "wechat_db_url"):
        if key in body:
            if not isinstance(body[key], str):
                raise ValueError("请检查微信数据源字段")
            cleaned[key] = body[key].strip()
    if mode == "live":
        from .wechat_live import available, infer_account, normalize_source
        if not available():
            raise ValueError("当前安装缺少本机微信只读解密组件")
        if not cleaned.get("wechat_data_dir"):
            detected = wechat_db_client.detect_wechat_db_paths().db_storage_dir
            if not detected:
                raise ValueError("未找到本机微信数据库，请先登录 PC 微信 4.x 或手动填写 db_storage 目录")
            cleaned["wechat_data_dir"] = detected
    draft = dict(current, wechat_reader_mode=mode)
    if "wechat_data_dir" in cleaned and cleaned["wechat_data_dir"] != str(current.get("wechat_data_dir") or "").strip():
        # An account or media grant for a previous snapshot cannot follow a new directory.
        draft.update(wechat_self_wxid="", wechat_media_dir="")
    draft.update(cleaned)
    if mode == "live":
        from .wechat_sqlite_reader import SnapshotError
        try:
            source = normalize_source(draft["wechat_data_dir"])
            if draft.get("wechat_media_dir"):
                from .wechat_sqlite_reader import local_directory
                local_directory(draft["wechat_media_dir"])
        except SnapshotError:
            raise ValueError("请检查微信数据目录、附件目录和访问权限") from None
        draft["wechat_data_dir"] = str(source)
        if not draft.get("wechat_self_wxid"):
            draft["wechat_self_wxid"] = infer_account(source)
    if ("wechat_self_wxid" in cleaned and draft["wechat_self_wxid"] != current.get("wechat_self_wxid", "")
            and "wechat_media_dir" not in cleaned):
        draft["wechat_media_dir"] = ""
    if "wechat_db_url" in cleaned:
        url = draft["wechat_db_url"].rstrip("/")
        if not wechat_db_client.valid_local_url(url):
            raise ValueError("仅支持本机回环服务地址")
        if url != worker.worker_wechat_url(current) and any(
            current.get(key) for key in ("wechat_db_auth_token", "wechat_db_token", "wechat_auth_token", "auth_token")
        ):
            raise ValueError("更换服务地址前请先更新本机访问配置")
        draft["wechat_db_url"] = url
    if draft.get("wechat_self_wxid") and not re.fullmatch(r"[\w.@-]{1,128}", draft["wechat_self_wxid"]):
        raise ValueError("请检查账号标识")
    if not wechat_db_client.native_mode(draft):
        for key in ("wechat_data_dir", "wechat_media_dir"):
            if cleaned.get(key):
                local_directory(draft[key])
        if not wechat_db_client.valid_local_url(worker.worker_wechat_url(draft)):
            raise ValueError("仅支持本机回环服务地址")
    # Never hold _lock across filesystem WAL copying or HTTP network probing.
    report = wechat_db_client.diagnose_wechat_connection(
        worker.worker_wechat_url(draft), draft.get("wechat_cli_dir", ""), worker_cfg=draft)
    if not test:
        if report["code"] != "ready":
            raise wechat_db_client.WeChatConnectionError(report)
        with _lock:
            if worker.read_worker_config() != current:
                raise ValueError("检测期间配置已变化，请重新打开向导")
            write_json(worker.WORKER_CONFIG_PATH, draft, settings=True)
    return dict(wechat_diagnosis=report, wechat_source=_source(draft, report), saved=not test)
