"""Unit tests for bridge.llm_client and multi-backend auto_todo_worker integration."""

from __future__ import annotations

import io
import json
import os
import socket
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from bridge import auto_todo_worker as worker
from bridge import llm_client
from bridge.storage import InboxStore


class _FakeResponse:
    def __init__(self, payload: dict, status: int = 200) -> None:
        self._body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


def _http_error(url: str, code: int, body: str = "") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url=url,
        code=code,
        msg=f"HTTP {code}",
        hdrs=None,
        fp=io.BytesIO(body.encode("utf-8")),
    )


class LlmClientTests(unittest.TestCase):
    def test_presets_contract_and_masking(self) -> None:
        self.assertEqual(
            set(llm_client.LLM_PROVIDER_PRESETS.keys()),
            {"rules", "ollama", "deepseek", "local_openai", "openai_compatible"},
        )
        for key, preset in llm_client.LLM_PROVIDER_PRESETS.items():
            self.assertTrue(preset["label"])
            self.assertEqual(bool(preset["default_url"]), key != "rules")
            self.assertTrue(preset["default_model"])
            self.assertIsInstance(preset["suggested_models"], list)
            self.assertTrue(preset["privacy_hint"])
            self.assertIs(preset["requires_api_key"], key in ("deepseek", "openai_compatible"))

        self.assertEqual(llm_client.mask_api_key(""), "")
        self.assertEqual(llm_client.mask_api_key("1234"), "***")
        self.assertEqual(llm_client.mask_api_key("key-abcdef1234569f"), "key-a***9f")

    def test_openai_url_normalization(self) -> None:
        cases = [
            ("https://api.deepseek.com", "https://api.deepseek.com/chat/completions", "https://api.deepseek.com/models"),
            ("https://api.deepseek.com/v1", "https://api.deepseek.com/chat/completions", "https://api.deepseek.com/models"),
            ("https://api.deepseek.com/v1/", "https://api.deepseek.com/chat/completions", "https://api.deepseek.com/models"),
            (
                "https://api.deepseek.com/v1/chat/completions",
                "https://api.deepseek.com/chat/completions",
                "https://api.deepseek.com/models",
            ),
            (
                "https://api.deepseek.com/beta",
                "https://api.deepseek.com/beta/chat/completions",
                "https://api.deepseek.com/beta/models",
            ),
            (
                "https://open.bigmodel.cn/api/paas/v4",
                "https://open.bigmodel.cn/api/paas/v4/chat/completions",
                "https://open.bigmodel.cn/api/paas/v4/models",
            ),
            ("http://127.0.0.1:1234", "http://127.0.0.1:1234/v1/chat/completions", "http://127.0.0.1:1234/v1/models"),
            ("http://127.0.0.1:1234/v1/models", "http://127.0.0.1:1234/v1/chat/completions", "http://127.0.0.1:1234/v1/models"),
        ]
        for raw, expected_chat, expected_models in cases:
            self.assertEqual(llm_client.normalize_openai_chat_url(raw), expected_chat)
            self.assertEqual(llm_client.normalize_openai_models_url(raw), expected_models)
        self.assertEqual(llm_client.normalize_openai_chat_url(""), "")
        self.assertEqual(llm_client.normalize_openai_models_url(""), "")

    def test_resolve_llm_settings_config_vs_env(self) -> None:
        with patch.object(os, "environ",
            {**os.environ,"DEEPSEEK_API_KEY": "key-env-deepseek-12345", "OPENAI_API_KEY": "key-env-openai-67890"},
        ):
            ds_cfg = llm_client.resolve_llm_settings(
                {
                    "backend": "deepseek",
                    "deepseek_api_key": "key-cfg-deepseek-99999",
                    "deepseek_model": "deepseek-v4-pro",
                    "deepseek_url": "https://api.deepseek.com/v1",
                }
            )
            self.assertEqual(ds_cfg["api_key"], "key-cfg-deepseek-99999")
            self.assertEqual(ds_cfg["model"], "deepseek-v4-pro")
            self.assertEqual(ds_cfg["base_url"], "https://api.deepseek.com")
            self.assertTrue(ds_cfg["requires_api_key"])

            ds_env = llm_client.resolve_llm_settings({"backend": "deepseek", "deepseek_api_key": ""})
            self.assertEqual(ds_env["api_key"], "key-env-deepseek-12345")

            custom_cfg = llm_client.resolve_llm_settings(
                {
                    "backend": "openai_compatible",
                    "api_base_url": "https://api.siliconflow.cn/v1",
                    "api_model": "Qwen/Qwen2.5-7B-Instruct",
                    "api_key": "",
                }
            )
            self.assertEqual(custom_cfg["api_key"], "")  # Never forward OpenAI credentials to other domains.
            self.assertEqual(llm_client.resolve_llm_settings({"backend":"openai_compatible"})["api_key"],"key-env-openai-67890")
            self.assertEqual(custom_cfg["base_url"], "https://api.siliconflow.cn/v1")

            local_cfg = llm_client.resolve_llm_settings(
                {
                    "backend": "local_openai",
                    "api_base_url": "http://127.0.0.1:1234/v1",
                    "api_model": "qwen3-8b",
                    "api_key": "",
                }
            )
            self.assertEqual(local_cfg["api_key"], "")
            self.assertFalse(local_cfg["requires_api_key"])

    @patch("urllib.request.getproxies", new=lambda: {
        "http": "http://proxy.example.invalid:8080", "https": "http://proxy.example.invalid:8080"
    })
    def test_opener_bypasses_proxy_for_localhost(self) -> None:
        local_opener = llm_client._opener_for_url("http://127.0.0.1:11434/api/tags")
        self.assertFalse(any(isinstance(h, urllib.request.ProxyHandler) for h in local_opener.handlers))

        local_v6 = llm_client._opener_for_url("http://[::1]:1234/v1/models")
        self.assertFalse(any(isinstance(h, urllib.request.ProxyHandler) for h in local_v6.handlers))

        lan_v4 = llm_client._opener_for_url("http://192.168.1.50:8000/v1/models")
        self.assertFalse(any(isinstance(h, urllib.request.ProxyHandler) for h in lan_v4.handlers))

        lan_10 = llm_client._opener_for_url("http://10.0.0.12:11434/api/tags")
        self.assertFalse(any(isinstance(h, urllib.request.ProxyHandler) for h in lan_10.handlers))

        remote_http = llm_client._opener_for_url("http://llm-relay.example.invalid:8080/v1/chat/completions")
        self.assertTrue(any(isinstance(h, urllib.request.ProxyHandler) for h in remote_http.handlers))

        cloud_opener = llm_client._opener_for_url("https://api.deepseek.com/chat/completions")
        self.assertIsInstance(cloud_opener, urllib.request.OpenerDirector)
        self.assertTrue(any(isinstance(h, urllib.request.ProxyHandler) for h in cloud_opener.handlers))

    def test_remote_opener_without_system_proxy(self) -> None:
        # urllib only registers a proxy handler if the system supplies a proxy.
        with patch("urllib.request.getproxies", return_value={}) as discovery:
            opener = llm_client._opener_for_url("https://llm-relay.example.invalid/v1/models")
        discovery.assert_called_once()
        self.assertFalse(any(isinstance(h, urllib.request.ProxyHandler) for h in opener.handlers))

    def test_http_non_loopback_normalization_and_real_http_server(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading

        cases = [
            (
                "http://192.168.1.50:8000",
                "http://192.168.1.50:8000/v1/chat/completions",
                "http://192.168.1.50:8000/v1/models",
            ),
            (
                "http://192.168.1.50:8000/v1",
                "http://192.168.1.50:8000/v1/chat/completions",
                "http://192.168.1.50:8000/v1/models",
            ),
            (
                "http://llm.example.invalid:9000/openai/v1/",
                "http://llm.example.invalid:9000/openai/v1/chat/completions",
                "http://llm.example.invalid:9000/openai/v1/models",
            ),
            (
                "http://10.0.0.8:3000/v1/chat/completions",
                "http://10.0.0.8:3000/v1/chat/completions",
                "http://10.0.0.8:3000/v1/models",
            ),
        ]
        for raw, expected_chat, expected_models in cases:
            self.assertEqual(llm_client.normalize_openai_chat_url(raw), expected_chat)
            self.assertEqual(llm_client.normalize_openai_models_url(raw), expected_models)

        seen_paths: list[str] = []

        class _MockHTTPHandler(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: object) -> None:
                return

            def _reply(self, payload: dict) -> None:
                raw_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw_bytes)))
                self.end_headers()
                self.wfile.write(raw_bytes)

            def do_GET(self) -> None:
                seen_paths.append(f"GET {self.path}")
                self._reply({"data": [{"id": "http-custom-model"}]})

            def do_POST(self) -> None:
                seen_paths.append(f"POST {self.path}")
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                self._reply({
                    "id": "chatcmpl-http",
                    "choices": [{"message": {"role": "assistant", "content": '{"tasks":[{"title":"HTTP测试待办"}]}'}}],
                })

        server = ThreadingHTTPServer(("127.0.0.1", 0), _MockHTTPHandler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            # Test without trailing /v1 to ensure /v1/models and /v1/chat/completions are called cleanly.
            base = f"http://127.0.0.1:{server.server_address[1]}"
            cfg = {
                "backend": "openai_compatible",
                "api_base_url": base,
                "api_model": "http-custom-model",
                "api_key": "synthetic-http-key",
            }
            listed = llm_client.list_available_models(cfg, timeout_sec=5.0)
            self.assertEqual(listed, {"ok": True, "models": ["http-custom-model"], "error": ""})
            tested = llm_client.test_llm_connection(cfg, timeout_sec=5.0)
            self.assertTrue(tested["ok"], tested)
            completed = llm_client.chat_json_completion(cfg, "sys", "usr")
            self.assertEqual(completed, {"tasks": [{"title": "HTTP测试待办"}]})
            self.assertIn("GET /v1/models", seen_paths)
            self.assertIn("POST /v1/chat/completions", seen_paths)
        finally:
            server.shutdown()
            server.server_close()

    def test_strip_thinking_blocks_and_json_extraction(self) -> None:
        raw = (
            "<think>\n先分析一下消息：明天交作业。\n</think>\n"
            "```json\n"
            '{"tasks": [{"title": "明天提交自动控制作业", "detail": "提交PDF", "deadline": "2026-12-03 18:00", "priority": "high"}]}\n'
            "```"
        )
        parsed = llm_client.extract_json_object(raw)
        self.assertEqual(len(parsed["tasks"]), 1)
        self.assertEqual(parsed["tasks"][0]["title"], "明天提交自动控制作业")

        worker_parsed = worker._extract_json_object(raw)
        self.assertEqual(worker_parsed["tasks"][0]["title"], "明天提交自动控制作业")

    def test_list_available_models_ollama_and_openai(self) -> None:
        def fake_open_ollama(opener, req, timeout=None):
            self.assertEqual(req.full_url, "http://127.0.0.1:11434/api/tags")
            return _FakeResponse({"models": [{"name": "qwen2.5:7b"}, {"name": "deepseek-r1:8b"}]})

        with patch.object(urllib.request.OpenerDirector, "open", fake_open_ollama):
            res_ollama = llm_client.list_available_models(
                {"backend": "ollama", "ollama_url": "http://127.0.0.1:11434"}
            )
        self.assertEqual(res_ollama, {"ok": True, "models": ["qwen2.5:7b", "deepseek-r1:8b"], "error": ""})

        def fake_open_openai(opener, req, timeout=None):
            self.assertEqual(req.full_url, "https://api.deepseek.com/models")
            self.assertEqual(req.get_header("Authorization"), "Bearer key-test-secret-8899")
            return _FakeResponse({"data": [{"id": "deepseek-flash"}, {"id": "deepseek-v4-pro"}]})

        with patch.object(urllib.request.OpenerDirector, "open", fake_open_openai):
            res_ds = llm_client.list_available_models(
                {
                    "backend": "deepseek",
                    "deepseek_url": "https://api.deepseek.com",
                    "deepseek_api_key": "key-test-secret-8899",
                }
            )
        self.assertEqual(res_ds, {"ok": True, "models": ["deepseek-flash", "deepseek-v4-pro"], "error": ""})

    def test_connection_ollama_and_cloud_diagnostics(self) -> None:
        with patch.object(
            urllib.request.OpenerDirector,
            "open",
            lambda opener, req, timeout=None: _FakeResponse({"models": [{"name": "qwen2.5:7b"}]}),
        ):
            ok_res = llm_client.test_llm_connection({"backend": "ollama", "model": "qwen2.5:7b"})
            self.assertTrue(ok_res["ok"])
            self.assertIn("qwen2.5:7b", ok_res["models"])

            missing_res = llm_client.test_llm_connection({"backend": "ollama", "model": "qwen3:8b"})
            self.assertFalse(missing_res["ok"])
            self.assertIn("ollama pull qwen3:8b", missing_res["message"])
            self.assertIn("qwen2.5:7b", missing_res["models"])

        def fake_ds_ok(opener, req, timeout=None):
            if req.full_url.endswith("/chat/completions"):
                self.assertEqual(req.full_url, "https://api.deepseek.com/chat/completions")
                return _FakeResponse({"id": "cmpl-1", "choices": [{"message": {"content": "OK"}}]})
            self.assertEqual(req.full_url, "https://api.deepseek.com/models")
            return _FakeResponse({"data": [{"id": "deepseek-flash"}, {"id": "deepseek-v4-pro"}]})

        with patch.object(urllib.request.OpenerDirector, "open", fake_ds_ok):
            ds_ok = llm_client.test_llm_connection(
                {"backend": "deepseek", "deepseek_api_key": "key-super-secret-xyz99", "deepseek_model": "deepseek-flash"}
            )
            ds_unlisted = llm_client.test_llm_connection(
                {"backend": "deepseek", "deepseek_api_key": "key-super-secret-xyz99", "deepseek_model": "deepseek-chat"}
            )
        self.assertTrue(ds_ok["ok"])
        self.assertGreaterEqual(ds_ok["latency_ms"], 0)
        self.assertIn("deepseek-flash", ds_ok["models"])
        self.assertFalse(ds_unlisted["ok"])
        self.assertIn("不在服务商返回的模型列表中", ds_unlisted["message"])

        secret = "key-super-secret-leakcheck99"
        for code, expected_kw in [(401, "API Key 无效"), (402, "余额不足"), (404, "接口地址错误或服务商不支持模型列表接口")]:
            with patch.object(
                urllib.request.OpenerDirector,
                "open",
                lambda opener, req, timeout=None, c=code: (_ for _ in ()).throw(
                    _http_error(req.full_url, c, f"error with {secret}")
                ),
            ):
                res = llm_client.test_llm_connection({"backend": "deepseek", "deepseek_api_key": secret})
            self.assertFalse(res["ok"])
            self.assertIn(expected_kw, res["message"])
            self.assertNotIn(secret, res["message"])

        with patch.object(
            urllib.request.OpenerDirector,
            "open",
            lambda opener, req, timeout=None: (_ for _ in ()).throw(
                urllib.error.URLError(ConnectionRefusedError("[WinError 10061] connection refused"))
            ),
        ):
            refused = llm_client.test_llm_connection(
                {"backend": "local_openai", "api_base_url": "http://127.0.0.1:1234/v1"}
            )
        self.assertFalse(refused["ok"])
        self.assertIn("未启动", refused["message"])

        with patch.object(
            urllib.request.OpenerDirector,
            "open",
            lambda opener, req, timeout=None: (_ for _ in ()).throw(socket.timeout("timed out")),
        ):
            timed_out = llm_client.test_llm_connection({"backend": "deepseek", "deepseek_api_key": secret})
        self.assertFalse(timed_out["ok"])
        self.assertIn("超时", timed_out["message"])

    def test_chat_json_completion_retries_without_response_format_and_strips_think(self) -> None:
        seen_payloads: list[dict] = []

        def fake_open(opener, req, timeout=None):
            body = json.loads(req.data.decode("utf-8"))
            seen_payloads.append(body)
            if "response_format" in body:
                raise _http_error(req.full_url, 400, '{"error": "response_format json_object is not supported"}')
            return _FakeResponse(
                {
                    "choices": [
                        {
                            "message": {
                                "content": '<think>分析中...</think>{"tasks": [{"title": "周五提交实验报告", "priority": "high"}]}'
                            }
                        }
                    ]
                }
            )

        with patch.object(urllib.request.OpenerDirector, "open", fake_open):
            result = llm_client.chat_json_completion(
                {
                    "backend": "local_openai",
                    "api_base_url": "http://127.0.0.1:1234/v1",
                    "api_model": "deepseek-r1-distill-qwen-7b",
                },
                "sys",
                "usr",
            )
        self.assertEqual(len(seen_payloads), 2)
        self.assertIn("response_format", seen_payloads[0])
        self.assertNotIn("response_format", seen_payloads[1])
        self.assertEqual(result["tasks"][0]["title"], "周五提交实验报告")

    def test_output_limits_retry_once_and_classify(self):
        secret = "canary-private-content"
        for backend in ("ollama", "local_openai"):
            def response(content, reason="length"):
                msg = dict(reasoning=secret, content=content)
                return (dict(message=msg, done_reason=reason) if backend == "ollama"
                        else dict(choices=[dict(message=msg, finish_reason=reason)]))

            def invoke(tokens=1536):
                return llm_client.chat_json_completion(dict(backend=backend), "sys", "user", max_tokens=tokens)

            with self.subTest(backend=backend), patch.object(llm_client, "post_json", side_effect=[
                response(None), response('{"tasks":[]}', "stop")
            ]) as post:
                self.assertEqual(invoke(), {"tasks": []})
                bodies = [call.args[2] for call in post.call_args_list]
                self.assertEqual([b["options"]["num_predict"] if backend == "ollama" else b["max_tokens"]
                                  for b in bodies], [1536, 3072])
            for content, reason, code in ((None, "length", "reasoning_exhausted"),
                                          ("{" + secret, "length", "truncated_json"),
                                          ("", "stop", "empty_content"), (secret, "stop", "invalid_json"),
                                          ("[]", "stop", "non_object_json")):
                with self.subTest(code=code), patch.object(llm_client, "post_json", return_value=response(
                    content, reason)) as post, self.assertRaises(llm_client.LLMOutputError) as caught:
                    invoke(3000)
                self.assertEqual(post.call_count, 2 if reason == "length" else 1)
                if post.call_count == 2:
                    body = post.call_args.args[2]
                    self.assertEqual(body["options"]["num_predict"] if backend == "ollama" else body["max_tokens"], 4096)
                self.assertEqual(caught.exception.code, code)
                self.assertNotIn(secret, str(caught.exception))
            with patch.object(llm_client, "post_json", return_value=response("")) as post:
                with self.assertRaises(llm_client.LLMOutputError):
                    invoke(4096)
                post.assert_called_once()
        for key, extract in (("tasks", worker._extract_tasks_list), ("completed", worker._extract_completed_list)):
            for value, code in (({}, f"missing_{key}_key"), ({key: secret}, f"invalid_{key}_type")):
                with self.assertRaises(llm_client.LLMOutputError) as caught:
                    extract(value)
                self.assertEqual(llm_client.llm_error_code(caught.exception), "ValueError:" + code)
                self.assertNotIn(secret, str(caught.exception))
        self.assertNotIn(secret, str(llm_client.LLMOutputError(secret)))
        self.assertEqual(llm_client.llm_error_code(type(secret, (Exception,), {})()), "Exception")

    def test_worker_transports_share_length_retry(self):
        msg = dict(content="", reasoning_content="private")
        for call, answer in (
            (lambda: worker.call_deepseek_extract("p", [], api_key="fixture"),
             dict(choices=[dict(message=msg, finish_reason="length")])),
            (lambda: worker.call_ollama_extract("p", []), dict(message=msg, done_reason="length")),
        ):
            with patch.object(worker, "post_json", return_value=answer) as post:
                with self.assertRaises(llm_client.LLMOutputError) as caught:
                    call()
                self.assertEqual(caught.exception.code, "reasoning_exhausted")
                self.assertEqual(post.call_count, 2)

    def test_worker_run_single_cycle_multi_backends(self) -> None:
        cases = [
            (
                "deepseek",
                {
                    "deepseek_api_key": "key-cfg-only-key-1234",
                    "deepseek_url": "https://api.deepseek.com/v1",
                    "deepseek_model": "deepseek-flash",
                },
                "DeepSeek (deepseek-flash)",
            ),
            (
                "local_openai",
                {
                    "api_base_url": "http://127.0.0.1:1234/v1",
                    "api_model": "qwen2.5-7b-instruct",
                    "api_key": "",
                },
                "本地 OpenAI 兼容 (qwen2.5-7b-instruct)",
            ),
            (
                "openai_compatible",
                {
                    "api_base_url": "https://api.siliconflow.cn/v1",
                    "api_model": "Qwen/Qwen2.5-7B-Instruct",
                    "api_key": "key-sf-key-5678",
                },
                "自定义 API (Qwen/Qwen2.5-7B-Instruct)",
            ),
        ]
        llm_reply = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "tasks": [
                                    {
                                        "title": "明天下午五点前提交奖学金申请表",
                                        "detail": "班主任通知提交奖学金申请表",
                                        "deadline": "2026-12-03 17:00",
                                        "priority": "high",
                                    }
                                ]
                            },
                            ensure_ascii=False,
                        )
                    }
                }
            ]
        }
        fake_pulled = {
            "ok": True,
            "sessions_checked": 1,
            "sessions_with_new": 1,
            "total_new_messages": 1,
            "new_conversations": [
                {
                    "talker": "teacher_01",
                    "name": "班主任",
                    "messages": [
                        {
                            "sender": "班主任",
                            "isSelf": False,
                            "text": "请明天下午五点前提交奖学金申请表",
                            "time": "2026-12-02 10:00",
                        }
                    ],
                }
            ],
            "existing_tasks": [],
        }

        for backend, extra_cfg, expected_agent in cases:
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                store = InboxStore(tmp_path / "inbox.db")
                cfg = worker.load_or_create_worker_config(
                    tmp_path / "auto_worker.json",
                    overrides={"backend": backend, **extra_cfg},
                )
                self.assertFalse(worker.is_local_patrol_disabled(cfg))
                clean_env = {k: v for k, v in os.environ.items() if k not in ("DEEPSEEK_API_KEY", "OPENAI_API_KEY")}
                with (
                    patch.object(os, "environ", clean_env),
                    patch.object(worker, "_is_wechat_cli_fresh", return_value=(True, True)),
                    patch.object(worker, "pull_new_messages_for_review", return_value=fake_pulled),
                    patch.object(urllib.request, "urlopen", lambda req, timeout=None: _FakeResponse(llm_reply)),
                    patch.object(
                        urllib.request.OpenerDirector, "open", lambda opener, req, timeout=None: _FakeResponse(llm_reply)
                    ),
                ):
                    res = worker.run_single_cycle(
                        cfg,
                        store=store,
                        watermarks_path=tmp_path / "wm.json",
                        pending_path=tmp_path / "pending.json",
                        ignore_quiet_hours=True,
                    )
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["added_count"], 1)
                runs = store.list_sync_logs(limit=1)
                self.assertEqual(len(runs), 1)
                self.assertEqual(runs[0].agent_name, expected_agent)
                self.assertIn(expected_agent, runs[0].summary)
                tasks = store.list_tasks(include_done=False)
                self.assertEqual(len(tasks), 1)
                self.assertEqual(tasks[0].title, "明天下午五点前提交奖学金申请表")
                self.assertIn("deepseek_api_key", cfg)
                self.assertIn("api_base_url", cfg)
                self.assertIn("api_key", cfg)
                self.assertIn("api_model", cfg)


if __name__ == "__main__":
    unittest.main()
