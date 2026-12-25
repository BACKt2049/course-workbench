"""Offline checks for the read-only and data preservation rules in AGENTS.md."""

import ast
from contextlib import closing, redirect_stderr, redirect_stdout
import hashlib
import inspect
import io
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from bridge import config, ingestion, providers, updater, wechat_db_client
from bridge.auto_todo_worker import load_or_create_worker_config
from bridge.hybrid_worker import load_or_create_hybrid_config
from bridge.storage import InboxStore
from bridge.task_workspace import TaskContextBuilder
from qq_todo import config as qq_config, qq_onebot_client
from qq_todo.qq_local_db import QQLocalDBReader
from qq_todo.qq_protobuf import encode_simple_pb40800
from wecom_todo import config as wecom_config
from wecom_todo.wecom_local_db import read_plaintext_wecom_sqlite


REPO = Path(__file__).resolve().parents[1]
PERSONAL_PATH = re.compile(r"(?i)(?:[a-z]:[\\/]+(?:users|documents and settings)|/(?:users|home))[\\/]+(?!<|%|\$)[^\\/\s]+")
KEY_PATTERN = re.compile(
    r"(?i)\b(?:sk-(?:proj-)?[\w-]{16,}|gh[pousr]_[\w]{25,}|github_pat_[\w]{30,}|"
    r"AKIA[A-Z0-9]{16}|AIza[\w-]{35}|xox[baprs]-[\w-]{20,}|Bearer\s+[\w.+/=-]{12,})"
    r"|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"
)
SECRET_FIELD = re.compile(
    r"(?i)(?:\w+_)?(?:api_?key|(?:access_?|auth_?|refresh_?)?token|corp_?id|encoding_?aes_?key|"
    r"db_?key|(?:webhook_?)?secret|password|authorization)$"
)


def sensitive_lines(source, python):
    """Return locations only. Even a failing CI check must not echo a credential."""
    for n, line in enumerate(source.splitlines(), 1):
        if PERSONAL_PATH.search(line) or KEY_PATTERN.search(line):
            yield n
        if not python:
            for field, value in re.findall(r"""(\w+)["']?\s*[:=]\s*["']?([^\s"',}]+)""", line):
                if SECRET_FIELD.fullmatch(field) and len(value) >= 8 and not value.startswith(("<", "$", "{")):
                    yield n
    if not python:
        return
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Dict):
            fields = ((k.value, v) for k, v in zip(node.keys, node.values) if isinstance(k, ast.Constant))
        elif isinstance(node, ast.keyword):
            fields = [(node.arg, node.value)]
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            fields = [(t.slice.value if isinstance(t, ast.Subscript) and isinstance(t.slice, ast.Constant)
                       else ast.unparse(t).split(".")[-1], node.value) for t in targets]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if PERSONAL_PATH.search(node.value) or KEY_PATTERN.search(node.value):
                yield node.lineno
            continue
        else:
            continue
        for field, value in fields:
            if not SECRET_FIELD.fullmatch(str(field)) or not isinstance(value, ast.Constant):
                continue
            if isinstance(value.value, str) and re.fullmatch(r"<[A-Z_]+>|\$\{[A-Z_]+\}|synthetic-test-[\w-]+", value.value):
                continue
            if isinstance(value.value, (str, bytes)) and value.value:
                yield value.lineno


def route_calls(module, method):
    tree = ast.parse(inspect.getsource(module))
    return [node.args for node in ast.walk(tree) if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute) and node.func.attr == method]


class EngineeringInvariants(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_onebot_only_uses_read_endpoints(self):
        allowed = {"/get_login_info", "/get_group_list", "/get_group_msg_history",
                   "/get_friend_list", "/get_friend_msg_history"}
        client = qq_onebot_client.QQOneBotClient()
        self.assertEqual(client._READ_ONLY_ENDPOINTS, allowed)
        calls = route_calls(qq_onebot_client, "_call_readonly")
        self.assertEqual({ast.literal_eval(args[0]) for args in calls}, allowed)
        self.assertNotRegex(inspect.getsource(qq_onebot_client), r"/send_(?:group_|private_)?(?:forward_)?msg")
        with patch.object(qq_onebot_client, "_opener_for_url") as opener:
            for path in ("/send_msg", "/send_private_msg", "/send_group_msg", "/delete_msg", "/get_login_info/.."):
                with self.assertRaises(PermissionError):
                    client._call_readonly(path)
            opener.assert_not_called()

    def test_wechat_client_only_uses_approved_local_routes(self):
        allowed = {("GET", "/api/" + path) for path in (
            "health", "status", "sessions", "messages", "search", "stats", "chat-stats", "year-report", "export"
        )} | {("POST", "/api/refresh")}
        calls = {(ast.literal_eval(a[0]), ast.literal_eval(a[1]))
                 for a in route_calls(wechat_db_client, "_request_json")}
        calls.update(("GET", ast.literal_eval(a[0])) for a in route_calls(wechat_db_client, "_request_text"))
        self.assertEqual(calls, allowed)
        with patch("urllib.request.build_opener") as build:
            client = wechat_db_client.WeChatDBClient()
            for method, path in (("POST", "/api/messages"), ("GET", "/api/send"), ("DELETE", "/api/status")):
                with self.assertRaises(PermissionError):
                    client._request_json(method, path)
            with self.assertRaises(PermissionError):
                client._request_text("/api/send")
            for base in ("http://example.invalid", "http://localhost@other.invalid", "http://127.0.0.1/send?"):
                with self.assertRaises(PermissionError):
                    wechat_db_client.WeChatDBClient(base).get_status()
            build.return_value.open.assert_not_called()
            build.return_value.open.return_value.__enter__.return_value.read.return_value = b"{}"
            client.get_status()
            client.refresh()
            self.assertEqual([c.args[0].method for c in build.return_value.open.call_args_list], ["GET", "POST"])

    def test_live_client_db_snapshot_never_mutates_source(self):
        qq = self.root / "nt_msg.db"
        wx = self.root / "message.db"
        with closing(sqlite3.connect(qq)) as db, db:
            db.execute("CREATE TABLE group_msg_table([40001],[40030],[40033],[40050],[40600],[40800])")
            db.execute("INSERT INTO group_msg_table VALUES(1,2,3,1700000000,NULL,?)",
                       (encode_simple_pb40800("合成消息"),))
        with closing(sqlite3.connect(wx)) as db, db:
            db.execute("CREATE TABLE messages(msg_id,conv_id,sender_id,create_time,content)")
            db.execute("INSERT INTO messages VALUES(1,'group','sender',1700000000,'合成消息')")
        before = {p: p.read_bytes() for p in (qq, wx)}
        for p in before:
            self.addCleanup(p.chmod, 0o600)
            p.chmod(0o400)
        self.assertEqual(QQLocalDBReader({"db_path": str(qq)}).fetch_recent_messages(0)[0].text, "合成消息")
        self.assertEqual(read_plaintext_wecom_sqlite(wx)[0][0]["text"], "合成消息")
        self.assertEqual(set(self.root.iterdir()), set(before))
        for path, data in before.items():
            self.assertEqual(hashlib.sha256(path.read_bytes()).digest(), hashlib.sha256(data).digest())
            self.assertEqual(path.read_bytes(), data)

    def test_runtime_paths_outside_repository(self):
        # A sandbox may itself be under build/. Use separate synthetic checkout and profile.
        repo = self.root / "checkout"
        home = self.root / "profile"
        env = dict(WECHAT_BRIDGE_DATA_DIR="", QQ_TODO_HOME="", WECOM_TODO_HOME="",
                   LOCALAPPDATA="", XDG_CONFIG_HOME="")
        with (patch.dict(os.environ, env), patch.object(Path, "home", return_value=home),
              patch.object(config, "__file__", str(repo / "bridge" / "config.py"))):
            dirs = (config._resolve_data_dir(), qq_config.get_data_dir(), wecom_config.get_wecom_home_dir())
        for path, default in zip(dirs, (".wechat-agent-bridge", ".qq-todo-studio", ".wechat_agent_bridge")):
            self.assertFalse(path.resolve().is_relative_to(repo))
            self.assertEqual(path, home / default)

    def test_updater_protects_user_data_and_blocks_zip_slip(self):
        for name in (".env", "inbox.db", "config.json", "auto_worker.json", "hybrid_sources.json", "wecom_config.json"):
            self.assertTrue(updater.is_protected_relpath(name), name)
            self.assertTrue(updater.is_protected_relpath("nested/" + name.upper()), name)
        target = self.root / "app"
        target.mkdir()
        for attack in ("../escaped", r"..\escaped", "pkg/../../escaped"):
            archive = self.root / "release.zip"
            with zipfile.ZipFile(archive, "w") as z:
                z.writestr("pkg/install.py", "new")
                z.writestr(attack, "outside")
            checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
            with patch.object(updater, "_download_zip_to_temp", return_value=(archive, checksum)):
                result = updater._apply_zip_update(target, dict(zip_url="fixture", zip_sha256=checksum))
            self.assertFalse(result["ok"])
            self.assertFalse((self.root / "escaped").exists())
            self.assertFalse((target / "install.py").exists())

    def test_local_only_blocks_all_external_agent_names(self):
        s = InboxStore(self.root / "inbox.db").service
        with s.transaction() as db:
            providers.configure(db, "wechat", dict(account_key="test", mode="all"), 0)
            sid = ingestion.register(db, "wechat", "test", "group", "群")
            ingestion.configure(db, sid, {"model": "local"}, 1)
            task, _ = s.create(db=db, title="材料", source=("wechat", "test", "group", "message", "1"))
        builder = TaskContextBuilder(s)
        for agent in ("codex", "claude", "codex_cli", "external", "Local", " ", "unknown"):
            with self.subTest(agent=agent), self.assertRaisesRegex(PermissionError, "来源仅允许本地处理"):
                builder.export(task.id, task.revision, agent=agent)
        self.assertFalse(builder.folder(task.task_uuid).exists())
        for agent in (None, "", "local"):
            builder.export(task.id, task.revision, agent=agent)

    def test_corrupted_config_file_is_never_overwritten(self):
        for name, load in (("auto_worker.json", load_or_create_worker_config),
                           ("hybrid_sources.json", load_or_create_hybrid_config)):
            path = self.root / name
            for raw in (b'{"enabled":', b"[]", b"\xff"):
                for overrides in (None, {"enabled": False}):
                    with self.subTest(name=name, raw=raw, overrides=overrides):
                        path.write_bytes(raw)
                        with self.assertRaises(ValueError):
                            load(path, overrides=overrides)
                        self.assertEqual(path.read_bytes(), raw)

    def test_no_committed_secrets_or_personal_paths(self):
        files = [REPO / "run.py", REPO / "AGENTS.md"]
        for name in ("bridge", "qq_todo", "wecom_todo"):
            root = REPO / name
            self.assertTrue(root.is_dir())
            files.extend(p for p in root.rglob("*") if p.suffix in {".py", ".js", ".html", ".css", ".sql"})
        for name in (".agents", "scripts", ".github"):
            root = REPO / name
            if root.is_dir():
                files.extend(p for p in root.rglob("*") if p.suffix in {".md", ".ps1", ".yml", ".yaml", ".json", ".py"})
        violations = [(str(p.relative_to(REPO)), n) for p in files
                      for n in set(sensitive_lines(p.read_text(encoding="utf-8-sig"), p.suffix == ".py"))]
        self.assertEqual(violations, [])
        for sample in ('key = "sk-" "0123456789abcdef0123"', 'token: str = "abcdef12345"',
                       'cfg = {"EncodingAESKey": "abcdef12345"}', 'f(webhook_secret="abc123")',
                       r'path = r"C:\Users\Example\Desktop"', 'p = "/home/example/db"'):
            self.assertTrue(list(sensitive_lines(sample, True)))
        self.assertTrue(list(sensitive_lines('config["api_key"] = "literal-value"', True)))
        self.assertFalse(list(sensitive_lines('token = "synthetic-test-fixture"', True)))
        self.assertTrue(list(sensitive_lines("CorpID = ww123456789abcde", False)))

    def test_diagnostics_redact_canary_values(self):
        import run
        from bridge import hybrid_worker, llm_client
        from bridge.agents import detector

        token = "canary-token-39018"
        owner = "canary-owner-7011"
        path = f"C:/Users/{owner}/Documents"
        secret = f"{path}?token={token}"
        wc = wecom_config.WeComConfig(source_mode="callback", callback_host=secret, token=token,
                                      encoding_aes_key=token, drop_dir=path, inbox_db_path=path, wxwork_data_dir=path)
        output = io.StringIO()
        with (patch("bridge.updater.recover_installation"),
              patch.object(hybrid_worker, "HYBRID_CONFIG_PATH", self.root / "hybrid.json"),
              patch.object(hybrid_worker, "build_wecom_source_config", return_value=wc) as probe,
              patch.object(detector, "detect_wechat_environment", return_value=SimpleNamespace(
                  installed=True, version=secret, install_path=path, supports_native_share=True)),
              patch.object(wechat_db_client, "detect_wechat_db_paths", return_value=SimpleNamespace(
                  self_wxid=token, db_storage_dir=path)),
              patch.object(wechat_db_client, "WeChatCLIService", return_value=SimpleNamespace(
                  is_built=lambda: True, base_url=secret)),
              patch.object(qq_config, "detect_qq_nt_dbs", return_value=[dict(path=path, uin=token)]),
              patch.object(wechat_db_client, "get_mcp_clients_status", return_value={
                  "codex": dict(installed=True, config_path=path)}),
              patch("bridge.win_integration.get_share_target_status", return_value=dict(installed=False)),
              patch("bridge.win_integration.is_sendto_installed", return_value=False),
              patch.object(detector, "detect_local_targets", return_value=[
                  SimpleNamespace(enabled=True, executable=secret, name=token, id=token, mode=path)]),
              redirect_stdout(output), redirect_stderr(output)):
            self.assertEqual(run.main(["--detect"]), 0)
            probe.assert_called_once()
            with patch.object(qq_config, "detect_qq_nt_dbs", side_effect=PermissionError(secret)):
                self.assertEqual(run.main(["--detect"]), 0)
        with patch.object(llm_client, "_opener_for_url") as opener:
            opener.return_value.open.side_effect = OSError(secret)
            diagnostic = llm_client.test_llm_connection(dict(backend="ollama"))
        self.assertFalse(diagnostic["ok"])
        self.assertIn("OSError", diagnostic["message"])
        for label in ("[已发现] WeChat", "[已发现] QQ", "[已发现] WeCom", "[检查失败] QQ", "PermissionError"):
            self.assertIn(label, output.getvalue())
        for value in (token, owner):
            self.assertNotIn(value, output.getvalue() + diagnostic["message"])

    def test_no_silent_broad_exception_in_core_40_modules(self):
        violations = []
        modules = ("task_workspace", "agent_bridge", "handoffs", "delivery", "task_service", "timer_engine",
                   "extraction", "ingestion", "actions", "course", "reminders", "routines",
                   "focus_panel", "task_api", "patrol", "wechat_import", "wechat_sqlite_reader", "engine_setup")
        for module in modules:
            tree = ast.parse((REPO / "bridge" / (module + ".py")).read_text(encoding="utf-8-sig"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.ExceptHandler):
                    continue
                types = node.type.elts if isinstance(node.type, ast.Tuple) else [node.type]
                broad = any(t and ast.unparse(t).split(".")[-1] in {"Exception", "BaseException"} for t in types)
                if node.type is None or (broad and all(isinstance(stmt, (ast.Pass, ast.Continue))
                                                        for stmt in node.body)):
                    violations.append((module, node.lineno))
        self.assertEqual(violations, [])

    def test_all_theme_palettes_complete(self):
        from bridge import desktop_todo_app as studio
        from qq_todo import desktop_todo_app as qq
        shared = set("""bg sidebar border text title muted done accent accent_hover accent_soft accent_text
                        accent_border banner_bg btn_bg btn_hover btn_text card_bg card_border card_done_bg
                        card_hover foot_bg header_bg icon_bg icon_hover input_bg input_border nav_hover
                        panel_bg shell_bg shell_border""".split())
        for options, palettes, extra in (
            (studio.THEME_OPTIONS, studio._THEME_PALETTES, "card_adv_bg card_exp_bg"),
            (qq.THEME_OPTIONS, qq.THEMES, "accent_alt primary primary_hover card_urgent_bg kpi_done kpi_noise kpi_pending name short_name"),
        ):
            self.assertTrue(options)
            self.assertCountEqual([row[0] for row in options], palettes.keys())
            for name, palette in palettes.items():
                with self.subTest(theme=name):
                    required = shared.union(extra.split())
                    self.assertFalse(required - palette.keys(), required - palette.keys())
                    for key in required:
                        self.assertIsInstance(palette[key], str)
                        self.assertTrue(palette[key].strip(), key)
                    if palettes is qq.THEMES:
                        self.assertIsInstance(palette["is_light"], bool)

    def test_readable_workspace_forbids_hash_names(self):
        service = InboxStore(self.root / "inbox.db").service
        builder = TaskContextBuilder(service)
        ids = ("01234567-89ab-cdef-0123-456789abcdef", "A0B1C2D3E4F5", "f1" * 32)
        for prefix in ids:
            task, _ = service.create(title=prefix + "_实验报告", deadline="2026-12-18")
            attachment = self.root / (prefix + "_模板.docx")
            attachment.write_bytes(b"synthetic")
            task = builder.attach(task.id, attachment, task.revision)
            folder, *_ = builder.export(task.id, task.revision)
            material, = (folder / "attachments").iterdir()
            self.assertIn("实验报告", folder.name)
            self.assertEqual(material.name, "模板.docx")
            self.assertEqual(material.read_bytes(), b"synthetic")
            for part in material.relative_to(self.root / "workspaces").parts:
                self.assertNotRegex(part, r"(?i)[0-9a-f]{12}|[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")

    def test_legacy_gui_handoff_never_simulates_paste(self):
        from bridge import win_integration
        from bridge.agents import gui_agents

        target = config.TargetConfig("fixture", "Demo", "custom_gui", auto_paste=True)
        bundle = SimpleNamespace(source="task", markdown_text="synthetic", bundle_dir=self.root)
        with (patch.object(gui_agents, "set_clipboard_text", return_value=True) as clipboard,
              patch.object(gui_agents, "focus_or_launch_desktop_app", return_value=(True, "focused")),
              patch.object(win_integration.ctypes, "windll", create=True) as win):
            result = gui_agents.DesktopHandoffAdapter(target).deliver(bundle, "test")
            self.assertTrue(result.ok)
            clipboard.assert_called_once_with(result.output_text)
            self.assertIn("手动粘贴", result.summary)
            self.assertFalse(win.mock_calls)

    def test_qq_facades_preserve_independent_defaults_and_shared_transport(self):
        from datetime import datetime
        from bridge import lead_time, llm_client
        from qq_todo import lead_time as qq_lead, llm_client as qq_llm

        self.assertIs(qq_lead.parse_deadline_datetime, lead_time.parse_deadline_datetime)
        now = datetime(2026, 12, 10, 8)
        due = datetime(2026, 12, 12, 10)
        info = qq_lead.evaluate_task_lead_time(dict(title="选课", due_text="2026-12-12 10:00"), now=now)
        self.assertEqual((info["lead_days"], info["due_ts"]), (3, int(due.timestamp())))
        self.assertIsNot(qq_llm.LLM_PROVIDER_PRESETS["ollama"], llm_client.LLM_PROVIDER_PRESETS["ollama"])
        client = qq_llm.LLMClient({"llm": {"provider": "openai_compatible", "api_key": "synthetic"}})
        self.assertEqual((client.provider, client.model), ("openai_compatible", "deepseek-flash"))
        self.assertEqual(qq_llm.resolve_llm_settings({})["timeout_sec"], 60)
        with patch.object(llm_client, "chat_json_completion", return_value={"tasks": []}) as chat:
            self.assertEqual(client.chat_json("rules", "input", max_tokens=17), {"tasks": []})
            self.assertEqual(chat.call_args.args[0]["backend"], client.provider)
            self.assertEqual(chat.call_args.kwargs["max_tokens"], 17)

    def test_corrupt_wecom_config_does_not_fall_back_to_auto(self):
        path = self.root / "wecom_config.json"
        for raw in (b'{"source_mode":', b"[]", b"\xff"):
            path.write_bytes(raw)
            with self.assertRaises(ValueError):
                wecom_config.load_wecom_config(path)
            self.assertEqual(path.read_bytes(), raw)

    def test_workflow_gate_and_instruction_budget(self):
        agents_lines = (REPO / "AGENTS.md").read_text(encoding="utf-8-sig").splitlines()
        self.assertLessEqual(len(agents_lines), 65, "Keep AGENTS.md concise; move automatable rules into tests/CI.")
        self.assertIn("scripts\\verify_gate.ps1", "\n".join(agents_lines))

        rule = (REPO / ".agents" / "rules" / "engineering-workflow.md").read_text(encoding="utf-8-sig")
        self.assertLessEqual(len(rule.splitlines()), 40)
        self.assertRegex(rule, r"(?m)^trigger:\s*always_on\s*$")
        self.assertIn("scripts\\verify_gate.ps1", rule)

        skill = (REPO / ".agents" / "skills" / "tudoujie-workflow" / "SKILL.md").read_text(encoding="utf-8-sig")
        self.assertRegex(skill, r"(?m)^name:\s*tudoujie-workflow\s*$")
        self.assertRegex(skill, r"(?m)^description:\s*")

        gate = (REPO / "scripts" / "verify_gate.ps1").read_text(encoding="utf-8-sig")
        for marker in ("QT_QPA_PLATFORM", "WECHAT_BRIDGE_DATA_DIR", "QQ_TODO_HOME", "WECOM_TODO_HOME",
                       "USERPROFILE", "APPDATA", "LOCALAPPDATA", "test_engineering_invariants",
                       "demo_readable_workspace_bridge.py", "--detect"):
            self.assertIn(marker, gate, f"verify_gate.ps1 missing required isolation/gate marker: {marker}")

        ci = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8-sig")
        self.assertIn("scripts\\verify_gate.ps1", ci)
        self.assertIn("windows-latest", ci)
