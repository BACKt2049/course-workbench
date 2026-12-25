"""Offline startup and consent boundaries for local message extraction."""
import base64
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

from bridge import auto_todo_worker as worker, extraction, ingestion, llm_client, model_profiles, patrol
from bridge.hybrid_worker import ingest_wecom_text
from bridge.paste_extract import preview_chat_extraction
from bridge.storage import InboxStore
from bridge.task_api import TaskAPI
from bridge.task_workspace import TaskContextBuilder


CHAT = ("老师 2026-12-10 10:10:00\n请在明天 18:00 前提交 C/C++ 实验报告\n"
        "助教 2026-12-10 10:20:00\n请在 12/18 前上传 TCP/IP 练习\n小王 2026-12-10 10:30:00\n哈哈好的收到谢谢")


class PhaseOne(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = self.root / "auto_worker.json"
        self.enterContext(patch.object(worker, "WORKER_CONFIG_PATH", self.config))
        self.store = InboxStore(self.root / "inbox.db")
        self.api = TaskAPI(self.store, local=True)
        self.enterContext(patch("bridge.wechat_db_client.diagnose_wechat_connection",
                                return_value={"code": "service_offline"}))

    def post(self, route, **body):
        return self.api.request("POST", "/api/v1/" + route, {"expected_revision": 0, **body}, str(uuid4()))

    def status(self):
        return self.api.request("GET", "/api/v1/setup/status")

    def snapshot(self):
        with self.store._connect() as db:
            return tuple(db.iterdump())

    def test_fresh_rules_and_disabled(self):
        self.assertTrue(self.status()["needs_onboarding"])
        self.assertFalse(self.config.exists())
        cfg = worker.load_or_create_worker_config(self.config)
        self.assertEqual(cfg["backend"], "rules")
        self.assertFalse(worker.is_local_patrol_disabled(cfg))
        settings = llm_client.resolve_llm_settings(dict(cfg, api_key="not-used"))
        self.assertEqual((settings["model"], settings["api_key"], settings["base_url"]), ("local-rules", "", ""))
        extraction.model_allowed({"model": "local"}, settings)
        with self.assertRaises(PermissionError):
            extraction.model_allowed({"model": "local"}, llm_client.resolve_llm_settings({"backend": "deepseek"}))
        with (patch.object(worker, "ensure_ollama_running") as start,
              patch("socket.socket.connect") as network, patch.object(llm_client, "chat_json_completion") as call):
            self.assertTrue(self.post("setup/test-engine", backend="rules")["ok"])
            result = patrol.run(cfg, self.store, dict(ok=True, new_conversations=[
                dict(talker="class", name="班级", messages=[
                    dict(seq=1, sender="老师", time="2026-12-10 10:00:00", text="请明天 18:00 前提交实验报告"),
                    dict(seq=2, sender="我", is_self=True, time="2026-12-10 10:05:00",
                         text="今日任务：\n1. 明天 18:00 前提交实验报告")])]),
                None, None, self.root / "watermarks", self.root / "pending")
            self.assertTrue(result["ok"], result["llm_errors"])
            self.assertFalse(result["llm_errors"])
            task, = result["added_tasks"]
            self.assertEqual(task["decision"], "candidate")
            self.assertEqual(task["title"], "明天 18:00 前提交实验报告")
            self.assertTrue(self.store.service.related(task["id"], "evidence"))
            start.assert_not_called()
            call.assert_not_called()
            network.assert_not_called()

    def test_no_scope_does_not_start_cli_or_warn(self):
        from bridge import desktop_todo_app as desktop
        cfg = worker.load_or_create_worker_config(self.config)
        with (patch.object(desktop, "InboxStore", return_value=self.store),
              patch.object(desktop, "load_or_create_worker_config", return_value=cfg),
              patch.object(desktop.wechat_db_client, "ensure_wechat_cli_service") as spawn,
              patch.object(worker, "_is_wechat_cli_fresh") as probe,
              patch.object(desktop.logging, "warning") as warning):
            desktop.ensure_background_wechat_service()
            result = worker.run_single_cycle(cfg, store=self.store, ignore_quiet_hours=True)
            self.assertEqual(result["skip_code"], "no_scope")
            spawn.assert_not_called()
            probe.assert_not_called()
            warning.assert_not_called()

    def test_ollama_states_and_local_only_cloud_fallback(self):
        for online, models, state in [(False, [], "offline"), (True, [], "model_missing"), (True, ["demo"], "ready")]:
            with patch.object(llm_client, "list_available_models", return_value=dict(ok=online, models=models, error="")):
                result = self.post("setup/test-engine", backend="ollama", model="demo")
                self.assertEqual(result["engine_state"], state)
        with self.store.service.transaction() as db:
            sid = ingestion.register(db, "wechat", "paste", "合成", "合成")
            ingestion.configure(db, sid, {"model": "local"}, 1)
        self.post("setup/engine", backend="deepseek", api_key="synthetic")
        with patch.object(llm_client, "chat_json_completion") as call:
            preview = self.post("imports/paste/preview", chat_name="合成", raw_text=CHAT)
            self.assertEqual(preview["engine_used"], "llm_failed")
            self.assertEqual(preview["fallback_reason"], "PermissionError")
            self.assertEqual(preview["items"], [])
            call.assert_not_called()

    def test_models_endpoint_and_deepseek_official_url(self):
        with patch.object(llm_client, "list_available_models",
                          return_value={"ok": True, "models": ["deepseek-flash", "deepseek-v4-pro"], "error": ""}) as listed:
            result = self.post("setup/models", backend="deepseek",
                               base_url="https://api.deepseek.com/v1", api_key="synthetic-test-only")
        self.assertTrue(result["ok"])
        self.assertEqual(result["models"], ["deepseek-flash", "deepseek-v4-pro"])
        self.assertEqual(listed.call_args.args[0]["base_url"], "https://api.deepseek.com")
        with self.assertRaisesRegex(ValueError, "DeepSeek 官方 API"):
            self.post("setup/engine", backend="deepseek", base_url="https://example.invalid/v1",
                      model="deepseek-flash", api_key="synthetic-test-only")

    def test_existing_and_corrupt_config(self):
        secret = "synthetic-only-" + uuid4().hex
        raw = dict(backend="openai_compatible", api_base_url="https://example.invalid/v1", api_key=secret,
                   api_model="fixture", unknown={"path": str(self.root)})
        original = json.dumps(raw).encode()
        self.config.write_bytes(original)
        self.assertEqual(worker.load_or_create_worker_config(self.config)["backend"], raw["backend"])
        self.assertEqual(self.config.read_bytes(), original)
        status = self.status()
        self.assertTrue(status["has_api_key"])
        self.assertNotIn("api_key", status)
        self.assertNotIn(secret, json.dumps(status))
        self.assertNotIn(self.root.name, json.dumps(status))
        args = dict(backend=raw["backend"], model="fixture2", api_key="", keep_existing_key=True)
        with self.assertRaises(ValueError):
            self.post("setup/test-engine", **args, base_url="https://other.invalid/v1")
        with patch.object(llm_client, "test_llm_connection", return_value=dict(ok=False, message=secret)) as test:
            result = self.post("setup/test-engine", **args)
            self.assertEqual(test.call_args.args[0]["api_key"], secret)
            self.assertNotIn(secret, json.dumps(result))
        self.assertEqual(self.config.read_bytes(), original)
        self.post("setup/engine", **args, dismiss_onboarding=True)
        saved = json.loads(self.config.read_bytes())
        self.assertEqual((model_profiles.read_secret(saved), saved["unknown"]), (secret, raw["unknown"]))
        if os.name == "nt":
            self.assertNotIn(secret, self.config.read_text(encoding="utf8"))
        self.assertFalse(self.status()["needs_onboarding"])
        self.config.write_bytes(b"{")
        with self.assertRaises(ValueError):
            self.post("setup/engine", backend="rules")
        self.assertEqual(self.config.read_bytes(), b"{")

    def test_web_provider_round_trip_and_archived_keys(self):
        keys = {}
        for template in llm_client.CLOUD_MODEL_TEMPLATES:
            if not template["base_url"]:
                continue
            name = template["id"]
            args = {k: template[k] for k in ("backend", "model", "base_url")}
            secret = keys[name] = "synthetic-test-" + uuid4().hex
            self.post("setup/engine", **args, api_key=secret)
            self.post("setup/engine", **args, keep_existing_key=True)
            status = self.status()
            self.assertEqual(status["template_id"], name)
            self.assertTrue(status["has_api_key"])
            self.assertEqual(status["api_key_masked"], llm_client.mask_api_key(secret))
            self.assertNotIn(secret, json.dumps(status))
            raw = self.config.read_text(encoding="utf8")
            saved = json.loads(raw)
            self.assertEqual(llm_client.resolve_llm_settings(saved)["api_key"], secret)
            if os.name == "nt":
                self.assertFalse(any(key in raw for key in keys.values()))
                self.assertEqual(saved["api_key"], saved["deepseek_api_key"])
                self.assertEqual(saved["api_key"], "")
                protected = model_profiles.key_field(args["backend"]) + "_protected"
                self.assertEqual([k for k in saved if k.endswith("_protected")], [protected])
        self.post("setup/engine", backend="rules")
        saved = worker.read_worker_config()
        self.assertFalse(saved["api_key"] or saved["deepseek_api_key"])
        self.assertFalse(any(k.endswith("_protected") for k in saved))
        self.assertCountEqual(self.status()["saved_templates"], keys)
        if os.name == "nt":
            self.assertTrue(saved["model_profiles"]["zhipu"]["protected"])
        for name, secret in keys.items():
            preset = model_profiles.PRESETS[name]
            self.post("setup/engine", backend=model_profiles.runtime_backend(name),
                      model=preset["default_model"], base_url=preset["default_url"], keep_existing_key=True)
            self.assertEqual(llm_client.resolve_llm_settings(worker.read_worker_config())["api_key"], secret)
        with patch.object(llm_client, "test_llm_connection", return_value=dict(ok=False)):
            self.post("setup/engine", backend="ollama")
        self.assertFalse(any(k.endswith("_protected") for k in worker.read_worker_config()))

    def test_corrupt_protected_never_falls_back_or_overwrites(self):
        for backend in ("openai_compatible", "deepseek"):
            field = model_profiles.key_field(backend)
            original = json.dumps({"backend": backend, field: uuid4().hex,
                                   field + "_protected": "Y29ycnVwdA=="}).encode()
            self.config.write_bytes(original)
            with (patch.dict(os.environ, DEEPSEEK_API_KEY=uuid4().hex, OPENAI_API_KEY=uuid4().hex),
                  patch.object(llm_client, "test_llm_connection") as probe):
                self.assertEqual(llm_client.resolve_llm_settings(worker.read_worker_config())["api_key"], "")
                self.assertEqual(self.status()["engine_state"], "key_missing")
                for route in ("setup/test-engine", "setup/engine"):
                    result = self.post(route, backend=backend, keep_existing_key=True)
                    self.assertEqual(result["engine_state"], "key_missing")
                    self.assertEqual(self.config.read_bytes(), original)
                self.assertFalse(self.post("setup/engine", backend="rules")["saved"])
                self.assertEqual(self.config.read_bytes(), original)
                probe.assert_not_called()

    def test_legacy_deepseek_duplicate_and_protection_failure(self):
        secret = uuid4().hex
        original = json.dumps(dict(backend="deepseek", deepseek_api_key=secret, api_key=secret)).encode()
        self.config.write_bytes(original)
        self.assertEqual(llm_client.resolve_llm_settings(worker.read_worker_config())["api_key"], secret)
        self.assertTrue(self.status()["has_api_key"])
        self.assertEqual(self.config.read_bytes(), original)
        if os.name == "nt":
            with patch("win32crypt.CryptProtectData", side_effect=RuntimeError(secret)), self.assertRaises(ValueError) as err:
                self.post("setup/engine", backend="rules")
            self.assertNotIn(secret, str(err.exception))
            self.assertEqual(self.config.read_bytes(), original)
        self.post("setup/engine", backend="rules")
        saved = worker.read_worker_config()
        self.assertEqual(list(saved["model_profiles"]), ["deepseek"])
        self.assertEqual(model_profiles.unpack(saved["model_profiles"]["deepseek"])["api_key"], secret)
        self.assertFalse(saved["api_key"] or saved["deepseek_api_key"])

    def test_worker_override_and_corrupt_archived_profile(self):
        secret = uuid4().hex
        worker.load_or_create_worker_config(self.config, overrides=dict(
            backend="deepseek", deepseek_api_key=secret, deepseek_url="https://api.deepseek.com/v1"))
        if os.name == "nt":
            self.assertNotIn(secret, self.config.read_text(encoding="utf8"))
        self.assertEqual(llm_client.resolve_llm_settings(worker.read_worker_config())["api_key"], secret)
        cfg = worker.load_or_create_worker_config(self.config, overrides=dict(backend="rules"))
        self.assertFalse(cfg["api_key"] or cfg["deepseek_api_key"])
        cfg["model_profiles"]["deepseek"]["protected"] = "bad"
        original = json.dumps(cfg).encode()
        self.config.write_bytes(original)
        with (patch.dict(os.environ, DEEPSEEK_API_KEY=uuid4().hex),
              patch.object(llm_client, "test_llm_connection") as probe):
            self.assertNotIn("deepseek", self.status()["saved_templates"])
            for route in ("setup/test-engine", "setup/engine"):
                self.assertEqual(self.post(route, backend="deepseek", keep_existing_key=True)["engine_state"],
                                 "key_missing")
            self.assertEqual(self.config.read_bytes(), original)
            probe.assert_not_called()

    def test_wechat_selection_requires_explicit_local_scope(self):
        route = "/api/v1/providers/wechat/selection"
        item = dict(talker="class@chatroom", selected=True)
        body = dict(expected_revision=0, account_key="fixture", conversations=[item])
        with self.assertRaises((KeyError, PermissionError)):
            TaskAPI(self.store).request("POST", route, body, str(uuid4()))
        for changes in (dict(mode="all"), dict(conversations=[]), dict(conversations=[dict(talker=item["talker"])])):
            with self.assertRaises(ValueError):
                self.api.request("POST", route, {**body, **changes}, str(uuid4()))
        with self.store._connect() as db:
            self.assertEqual(worker.wechat_scope(db), (0, False))

    def test_mobile_cannot_access_setup_or_import(self):
        mobile = TaskAPI(self.store)
        for route in ("setup/status", "setup/engine", "setup/test-engine", "imports/paste/preview",
                      "imports/paste/commit", "imports/wechat"):
            for method in ("GET", "POST"):
                with self.subTest(route=route, method=method), self.assertRaises(PermissionError):
                    mobile.request(method, "/api/v1/" + route, {"mode": "extract_preview"}, "test")

    def test_paste_no_write_edit_replay_and_revocation(self):
        before = self.snapshot()
        args = dict(raw_text=CHAT, chat_name="合成班群")
        preview = self.post("imports/paste/preview", **args)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.config.exists())
        self.assertEqual((preview["messages_parsed"], preview["engine_used"]), (3, "rules"))
        first, second = preview["items"]
        self.assertTrue(first["deadline"].startswith("2026-12-11"))
        self.assertIn("C/C++", first["quote"])
        self.assertIn("TCP/IP", second["quote"])
        self.assertEqual(first["decision"], "candidate")
        first.update(title="编辑过的报告", priority="high")
        second["selected"] = False
        result = self.post("imports/paste/commit", **args, **preview)
        task, = result["added_tasks"]
        self.assertEqual((task["source_platform"], task["decision"], task["title"]), ("wechat", "accepted", first["title"]))
        self.assertEqual(len(self.store.service.related(task["id"], "evidence")), 1)
        first["title"] = "又改了标题"
        self.assertEqual(self.post("imports/paste/commit", **args, **preview)["added_count"], 0)
        with self.store.service.transaction() as db:
            ingestion.configure(db, preview["source_id"], {"collection": "paused"}, 1)
        with self.assertRaises(PermissionError):
            self.post("imports/paste/commit", **args, **preview)
        with self.assertRaises(PermissionError):
            self.post("imports/paste/preview", **args)

    def test_noise_self_list_and_invalid_fragment_rollback(self):
        for text in ("哈哈好的收到谢谢", "已提交作业", "不用提交报告", "请问要提交吗？"):
            self.assertEqual(preview_chat_extraction(text)["items"], [])
        for text, explicit in (("今日任务\n1. 编写文档\n2. 复习高数", False), ("编写文档\n复习高数", True)):
            self.assertEqual(len(preview_chat_extraction(text, self_list=explicit)["items"]), 2)
        preview = self.post("imports/paste/preview", raw_text=CHAT)
        preview["items"][1]["quote"] = "并不存在的证据"
        before = self.snapshot()
        with self.assertRaises(ValueError):
            self.post("imports/paste/commit", raw_text=CHAT, **preview)
        self.assertEqual(self.snapshot(), before)

    def test_inline_senders_and_changed_message_with_identical_quote(self):
        text = "陈老师：请上传实验数据\n张助教：请核对名单"
        result = self.post("imports/paste/preview", raw_text=text)
        self.assertEqual([item["sender"] for item in result["items"]], ["陈老师", "张助教"])
        with self.assertRaises(ValueError):
            self.post("imports/paste/commit", raw_text=text.replace("陈老师", "王老师"), **result)
        self.assertFalse(self.store.list_tasks())

    def test_prompt_and_redacted_fallback(self):
        def model(settings, system, prompt, **kwargs):
            calls.append(system + prompt)
            raise TimeoutError("private-synthetic-error")

        calls = []
        args = dict(store=self.store, source_platform="wechat", llm_fn=model)
        result = ingest_wecom_text(CHAT, worker_cfg=dict(backend="openai_compatible"), **args)
        self.assertIn("微信", calls[0])
        self.assertNotIn("企微", calls[0])
        self.assertFalse(result["ok"])
        self.assertEqual((result["engine_used"], result["fallback_reason"]), ("llm_failed", "TimeoutError"))
        self.assertEqual(result["added_count"], 0)
        result = ingest_wecom_text(CHAT, worker_cfg=dict(backend="rules"), **args)
        self.assertEqual(result["engine_used"], "rules")
        self.assertEqual(len(calls), 1)

    def test_file_extract_archive_and_changed_input(self):
        path = self.root / "合成记录.txt"
        path.write_text(CHAT, encoding="utf-8")
        preview = self.post("imports/wechat", mode="extract_preview", path=str(path))
        self.assertEqual(len(preview["items"]), 2)
        path.write_text(CHAT + "!", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.post("imports/wechat", mode="extract_commit", path=str(path), **preview)
        path.write_text(CHAT, encoding="utf-8")
        self.assertEqual(self.post("imports/wechat", mode="extract_commit", path=str(path), **preview)["added_count"], 2)
        archive = self.post("imports/wechat", path=str(path))
        self.assertTrue(Path(archive["workspace"]).is_dir())
        self.assertTrue(self.post("imports/wechat", path=str(path), mode="archive")["duplicate"])

    def test_zip_upload_evidence_and_materials(self):
        path = self.root / "合成记录.zip"
        chat = CHAT.replace("提交 C/C++ 实验报告", "提交 C/C++ 实验报告，模板见表格.pdf")
        with ZipFile(path, "w") as z:
            z.writestr("聊天记录.txt", chat)
            z.writestr("表格.pdf", b"fixture")
        upload = dict(name=path.name, content=base64.b64encode(path.read_bytes()).decode())
        before = self.snapshot()
        preview = self.post("imports/wechat", mode="extract_preview", **upload)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(preview["attachments"][0]["name"], "表格.pdf")
        self.assertEqual(preview["items"][0]["matched_attachments"], ["表格.pdf"])
        self.assertEqual(preview["items"][1]["matched_attachments"], [])
        confirmed = dict(upload, mode="extract_commit", **preview)
        result = self.post("imports/wechat", **confirmed)
        self.assertEqual(result["added_count"], 2)
        self.assertEqual(self.post("imports/wechat", **confirmed)["added_count"], 0)
        by_cpp = [t for t in result["added_tasks"] if "C/C++" in t["title"]]
        by_tcp = [t for t in result["added_tasks"] if "TCP/IP" in t["title"]]
        self.assertEqual((len(by_cpp), len(by_tcp)), (1, 1))
        for task in result["added_tasks"]:
            self.assertEqual(len(self.store.service.related(task["id"], "evidence")), 1)
        cpp_folder = TaskContextBuilder(self.store.service).folder(by_cpp[0]["task_uuid"])
        tcp_folder = TaskContextBuilder(self.store.service).folder(by_tcp[0]["task_uuid"])
        self.assertEqual((cpp_folder / "attachments" / "表格.pdf").read_bytes(), b"fixture")
        self.assertFalse((tcp_folder / "attachments" / "表格.pdf").exists())

    def test_neon_phase1_counterexamples_bool_ref_and_no_db_hold_during_probe(self):
        preview = self.post("imports/paste/preview", raw_text=CHAT)
        before = self.snapshot()
        for bad_items in (["not-a-dict"], [dict(preview["items"][0], message_id=True)]):
            with self.subTest(bad_items=bad_items), self.assertRaises(ValueError):
                self.post("imports/paste/commit", raw_text=CHAT, **{**preview, "items": bad_items})
        self.assertEqual(self.snapshot(), before)
        active_conns = []
        orig_connect = self.store._connect

        class _Tracked:
            def __enter__(self_inner):
                ctx = orig_connect()
                self_inner._ctx = ctx
                active_conns.append(1)
                return ctx.__enter__()

            def __exit__(self_inner, *exc):
                active_conns.pop()
                return self_inner._ctx.__exit__(*exc)

        def check_no_db(*_a, **_kw):
            self.assertEqual(active_conns, [])
            return {"code": "service_offline"}

        with (patch.object(self.store, "_connect", _Tracked),
              patch("bridge.wechat_db_client.diagnose_wechat_connection", side_effect=check_no_db)):
            self.assertIn("wechat_diagnosis", self.status())

    def test_neon_phase3_counterexamples_recovery_wechat_save_and_deepseek_endpoint(self):
        # 1) Explicit new key replaces corrupt active/archived DPAPI blob instead of permanent lockout.
        corrupt = dict(backend="deepseek", deepseek_url="https://api.deepseek.com/v1",
                       deepseek_api_key="", deepseek_api_key_protected="Y29ycnVwdA==",
                       model_profiles={"deepseek": {"base_url": "https://api.deepseek.com/v1", "protected": "bad"}})
        self.config.write_text(json.dumps(corrupt), encoding="utf-8")
        # Saving unrelated WeChat data source must not crash or clobber the existing protected LLM blob.
        with patch("bridge.wechat_db_client.diagnose_wechat_connection",
                   return_value=dict(code="ready", reader_mode="http", title="ok", detail="", action_hint="", db_count=1)):
            wx = self.post("setup/wechat-source", reader_mode="http")
        self.assertTrue(wx["saved"])
        self.assertEqual(json.loads(self.config.read_text(encoding="utf-8"))["deepseek_api_key_protected"], "Y29ycnVwdA==")
        # Typing a brand-new key for DeepSeek recovers cleanly without manual JSON editing.
        fresh_key = "synthetic-recovery-" + uuid4().hex
        recovered = self.post("setup/engine", backend="deepseek", base_url="https://api.deepseek.com/v1",
                              model="deepseek-chat", api_key=fresh_key)
        self.assertTrue(recovered["has_api_key"])
        raw = self.config.read_text(encoding="utf-8")
        if os.name == "nt":
            self.assertNotIn(fresh_key, raw)
        self.assertEqual(llm_client.resolve_llm_settings(json.loads(raw))["api_key"], fresh_key)

        # 2) Legacy v3.x deepseek_url ending in /chat/completions matches the DeepSeek preset seamlessly.
        legacy_key = "synthetic-legacy-" + uuid4().hex
        self.config.write_text(json.dumps(dict(
            backend="deepseek", deepseek_url="https://api.deepseek.com/v1/chat/completions",
            deepseek_model="deepseek-chat", deepseek_api_key=legacy_key)), encoding="utf-8")
        self.assertEqual(self.status()["template_id"], "deepseek")
        self.post("setup/engine", backend="rules")
        self.assertIn("deepseek", self.status()["saved_templates"])
        self.post("setup/engine", backend="deepseek", base_url="https://api.deepseek.com/v1",
                  model="deepseek-chat", keep_existing_key=True)
        self.assertEqual(llm_client.resolve_llm_settings(worker.read_worker_config())["api_key"], legacy_key)

    def test_http_base_url_profiles_and_engine_setup_roundtrip(self):
        # 1) Remote and LAN http:// endpoints must be accepted for custom gateways, local_openai, and ollama.
        allowed = [
            ("openai_compatible", "http://192.168.1.50:8000/v1", "qwen2.5-72b"),
            ("openai_compatible", "http://llm-gateway.example.invalid:8080", "gpt-4o-mini"),
            ("gateway", "http://10.0.0.8:3000/v1", "deepseek-v3"),
            ("gateway", "HTTP://proxy.example.invalid:9000/openai/v1", "glm-4.5"),
            ("local_openai", "http://192.168.1.100:1234/v1", "qwen2.5-7b-instruct"),
            ("local_openai", "http://vllm.example.invalid:8000", "qwen3-8b"),
            ("ollama", "http://192.168.1.100:11434", "qwen2.5:7b"),
            ("ollama", "http://ollama.example.invalid:11434", "qwen2.5:14b"),
        ]
        for code, url, model in allowed:
            with self.subTest(code=code, url=url):
                self.assertEqual(model_profiles.validate_profile(code, url, model), "")

        # 2) Unsafe schemes, embedded credentials, query/fragment/whitespace/backslash, and wrong API paths stay blocked.
        rejected = [
            ("openai_compatible", "ftp://192.168.1.50:21/v1", "m"),
            ("openai_compatible", "file:///etc/passwd", "m"),
            ("gateway", "javascript:alert(1)", "m"),
            ("openai_compatible", "http://user:pass@192.168.1.50:8000/v1", "m"),
            ("gateway", "http://user@llm.example.invalid/v1", "m"),
            ("ollama", "http://192.168.1.50:11434?key=1", "qwen2.5:7b"),
            ("local_openai", "http://192.168.1.50:1234/v1#frag", "m"),
            ("openai_compatible", "http://192.168.1.50:8000/v1 bad", "m"),
            ("openai_compatible", "http://192.168.1.50:8000\\v1", "m"),
            ("openai_compatible", "http://192.168.1.50:8000/v1/responses", "m"),
            ("openai_compatible", "http://192.168.1.50:8000/v1/messages", "m"),
            ("openai_compatible", "http://192.168.1.50:0/v1", "m"),
            ("openai_compatible", "http://192.168.1.50:99999/v1", "m"),
        ]
        for code, url, model in rejected:
            with self.subTest(rejected=code, url=url):
                self.assertTrue(model_profiles.validate_profile(code, url, model))

        # 3) engine_setup saves, lists models, tests, and reloads remote & LAN http:// configs.
        secret = "synthetic-http-" + uuid4().hex
        remote_http = "http://llm-relay.example.invalid:8080/v1"
        with patch.object(
            llm_client, "list_available_models",
            return_value={"ok": True, "models": ["custom-http-model"], "error": ""},
        ) as listed:
            res = self.post("setup/models", backend="openai_compatible", base_url=remote_http, api_key=secret)
        self.assertTrue(res["ok"])
        self.assertEqual(res["models"], ["custom-http-model"])
        self.assertEqual(listed.call_args.args[0]["base_url"], remote_http)

        saved_pub = self.post(
            "setup/engine", backend="openai_compatible", base_url=remote_http,
            model="custom-http-model", api_key=secret,
        )
        self.assertEqual(saved_pub["backend"], "openai_compatible")
        self.assertEqual(saved_pub["model"], "custom-http-model")
        self.assertTrue(saved_pub["has_api_key"])
        resolved = llm_client.resolve_llm_settings(worker.read_worker_config())
        self.assertEqual(resolved["base_url"], remote_http)
        self.assertEqual(resolved["api_key"], secret)

        # LAN local_openai without API key
        lan_openai = "http://192.168.1.88:1234/v1"
        saved_lan = self.post("setup/engine", backend="local_openai", base_url=lan_openai, model="qwen3-8b")
        self.assertEqual(saved_lan["backend"], "local_openai")
        self.assertEqual(llm_client.resolve_llm_settings(worker.read_worker_config())["base_url"], lan_openai)

        # LAN Ollama over http://
        lan_ollama = "http://192.168.1.88:11434"
        with patch.object(llm_client, "test_llm_connection", return_value={"ok": True, "engine_state": "ready"}):
            saved_ollama = self.post("setup/engine", backend="ollama", base_url=lan_ollama, model="qwen2.5:7b")
        self.assertEqual(saved_ollama["backend"], "ollama")
        self.assertEqual(saved_ollama["engine_state"], "ready")
        self.assertEqual(llm_client.resolve_llm_settings(worker.read_worker_config())["base_url"], lan_ollama)
