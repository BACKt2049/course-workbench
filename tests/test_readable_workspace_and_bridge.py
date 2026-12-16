"""Offline tests. No desktop launch, real clipboard writes or model calls."""

from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from bridge import agent_bridge, handoffs, ingestion, personal, providers, recovery
from bridge.agents.cli_agents import CodexCLIAdapter
from bridge.config import TargetConfig
from bridge.storage import InboxStore
from bridge.task_api import TaskAPI
from bridge.task_service import uid
from bridge.task_workspace import TaskContextBuilder, file_hash


class ReadableWorkspace(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = InboxStore(self.root / "inbox.db")
        self.s = self.store.service
        self.api = TaskAPI(self.store, local=True)
        self.builder = self.api.actions.builder
        self.task = self.s.create(title="实验三报告", deadline="2026-12-18",
                                  source_platform="course", source_title="大学物理实验")[0]

    def attach(self, name, data):
        path = self.root / name
        path.write_bytes(data)
        self.task = self.builder.attach(self.task.id, path, self.task.revision)

    def project(self):
        return self.builder.export(self.task.id, self.task.revision)[0]

    def post(self, suffix="", **fields):
        return self.api.request("POST", f"/api/v1/tasks/{self.task.id}/handoffs" + suffix,
                                dict(expected_revision=self.task.revision, **fields), uid())

    def history(self):
        return self.api.request("GET", f"/api/v1/tasks/{self.task.id}/handoffs")

    def launch(self, h, op="open"):
        return self.post("/" + h["run_id"] + "/" + op)

    def complete(self, h):
        out = Path(h["path"]) / "outputs" / "成果.md"
        if not out.exists():
            out.write_bytes(b"report")
        monitor = handoffs.Monitor(self.api.actions)
        for stamp in (1, 4):
            with patch("bridge.handoffs.time.monotonic", return_value=stamp):
                monitor.scan()
        artifact, = self.s.related(self.task.id, "artifacts")
        self.assertEqual(artifact["verification"], "verified")
        self.assertEqual(self.s.get(self.task.id).status, "review")
        self.assertEqual(self.builder.folder(self.task.task_uuid) / artifact["path"], out)
        return artifact

    def local_source(self, local=True):
        with self.s.transaction() as db:
            providers.configure(db, "wechat", dict(account_key="fixture", mode="all"), 0)
            sid = ingestion.register(db, "wechat", "fixture", "class", "导师群")
            self.task = self.s.create(db=db, title="活动总结", scheduled_date="2026-12-12",
                                      source=("wechat", "fixture", "class", "message", "1"))[0]
            personal.assign(db, "task", self.task.task_uuid, ["mentor"])
            if local:
                ingestion.configure(db, sid, {"model": "local"}, 1)
        return sid

    def test_readable_tree_and_duplicate_attachment_order(self):
        self.attach("模板.docx", b"first")
        self.attach("模板.docx", b"second")
        self.attach("模板.docx", b"second")
        self.attach("通知截图.png", b"image")
        base = self.project()
        self.assertEqual(base, self.root / "workspaces/课程/大学物理实验/2026-12-18_实验三报告")
        self.assertEqual(self.project(), base)
        manifest = json.loads((base / "manifest.json").read_bytes())
        expected = {"模板.docx": b"first", "模板 (2).docx": b"second", "通知截图.png": b"image"}
        self.assertEqual({p.name: p.read_bytes() for p in (base / "attachments").iterdir()}, expected)
        for name in expected:
            key = "attachments/" + name
            self.assertEqual(manifest["files"][key], file_hash(base / key))
        for path in base.rglob("*"):
            self.assertNotRegex(str(path.relative_to(self.root)), r"(?i)[0-9a-f]{12}|[0-9a-f]{8}-[0-9a-f]{4}-")
        (base / "attachments/模板 (2).docx").write_bytes(b"mine")
        self.project()
        self.assertEqual((base / "attachments/模板 (2).docx").read_bytes(), b"mine")
        self.assertEqual((base / "attachments/模板 (2).incoming-r4.docx").read_bytes(), b"second")

    def test_collisions_stable_edits_and_explicit_move(self):
        first = self.project()
        self.task = self.s.create(title="实验三报告", source_title="大学物理实验",
                                  deadline="2026-12-18", source_platform="course")[0]
        second = self.project()
        self.assertEqual(second.name, first.name + "-2")
        self.task = self.s.change(self.task.id, "edit", {"title": "修订:/版*.. "})
        self.assertEqual(TaskContextBuilder(self.s).folder(self.task.task_uuid), second)
        self.assertEqual(self.project(), second)
        h = self.post()
        (second / "work/保留.txt").write_bytes(b"mine")
        occupied = first.parent / "2026-12-18_修订版"
        occupied.mkdir()
        moved = self.builder.rename_workspace(self.task.task_uuid, self.task.revision)
        self.assertEqual(moved.name, occupied.name + "-2")
        self.assertTrue(first.is_dir() and occupied.is_dir() and not second.exists())
        self.assertEqual((moved / "work/保留.txt").read_bytes(), b"mine")
        self.assertEqual(self.project(), moved)
        handoffs.verify_inputs(self.builder, self.api.actions.get(h["run_id"]))
        self.assertTrue(Path(self.history()["handoffs"][0]["path"]).is_relative_to(moved))

    def test_selecting_second_template_keeps_picker_and_snapshot_in_sync(self):
        self.attach("模板.docx", b"first")
        self.attach("模板.docx", b"second")
        files = self.api.request("GET", f"/api/v1/tasks/{self.task.id}/attachments")["attachments"]
        self.assertEqual([f["workspace_name"] for f in files], ["模板.docx", "模板 (2).docx"])
        h = self.post(target="folder", files=[files[1]["digest"]])
        path, = (Path(h["path"]) / "attachments").iterdir()
        self.assertEqual((path.name, path.read_bytes()), ("模板 (2).docx", b"second"))

    def test_stale_selection_never_leaves_untracked_snapshots(self):
        for field in ("files", "evidence"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.post(**{field: ["missing"]})
        self.assertFalse((self.root / "workspaces").exists())
        self.assertEqual(Path(self.post()["workspace"]).name, "2026-12-18_实验三报告")

    def test_personal_category_date_fallback_and_windows_safe_title(self):
        self.task = self.s.create(title="<>*?." + "报" * 150, deadline="待定")[0]
        self.assertEqual(self.project(), self.root / "workspaces/个人" /
                         (self.task.created_at[:10] + "_" + "报" * 40))
        self.local_source()
        self.assertEqual(self.project(), self.root / "workspaces/学友导师/2026-12-12_活动总结")

    def test_old_v3_uuid_folder_and_scope_are_still_observed(self):
        with self.s.transaction() as db:
            db.execute("DROP TABLE workspace_dirs")
        InboxStore(self.store.db_path)
        with self.store._connect() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 5)
        old = self.root / "workspaces" / self.task.task_uuid
        old.mkdir(parents=True)
        (old / "requirements.md").write_bytes(b"handwritten")
        self.assertEqual(self.project(), old)
        self.assertEqual((old / "requirements.md").read_bytes(), b"handwritten")
        h = self.post()
        scope = "handoffs/课程/大学物理实验/" + h["run_id"]
        (old / scope).parent.mkdir(parents=True)
        Path(h["path"]).rename(old / scope)
        with self.s.transaction() as db:
            db.execute("UPDATE action_runs SET agent='codex',scope=? WHERE run_id=?", (scope, h["run_id"]))
        replay = self.history()["handoffs"][0]
        self.assertEqual(replay["target"], "codex_desktop")
        self.assertEqual(Path(replay["path"]), old / scope)
        self.complete(replay)

    def test_bundle_uses_only_verified_manifest_images_and_codex_native_args(self):
        for filename in ("截图.PNG", "表格.docx", "录音.mp3", "视频.mp4", "数据.bin"):
            self.attach(filename, filename.encode())
        rid = uid()
        root, checksum = self.builder.export(self.task.id, self.task.revision, rid, "draft", "codex")
        (root / "attachments/unlisted.png").write_bytes(b"ignored")
        bundle = self.builder.bundle(self.task, rid, root, checksum)
        self.assertCountEqual([a.kind for a in bundle.attachments],
                              ["image", "document", "audio", "video", "other"])
        image = root / "attachments/截图.PNG"
        adapter = CodexCLIAdapter(TargetConfig("fixture", "test", "codex_cli", executable=sys.executable))
        with patch("bridge.agents.cli_agents._run_streaming_process", return_value=(0, "", "", False)) as proc:
            self.assertTrue(adapter.deliver(bundle, "整理").ok)
        args = proc.call_args.args[0]
        self.assertEqual(args.count("-i"), 1)
        self.assertEqual(args[args.index("-i") + 1], str(image))
        image.write_bytes(b"changed")
        with self.assertRaises(ValueError):
            self.builder.bundle(self.task, rid, root, checksum)

    def test_local_only_for_all_external_targets_and_local_launch(self):
        self.local_source()
        self.attach("表格.docx", b"template")
        self.assertTrue(self.history()["local_only"])
        for key, item in agent_bridge.TARGETS.items():
            if item.trust == "external":
                with self.subTest(key=key), self.assertRaises(PermissionError):
                    self.post(target=key, trust="local")
        self.assertFalse((self.root / "workspaces").exists())
        with patch.object(agent_bridge, "open_path") as open_path:
            folder = self.post(target="folder")
            self.assertTrue(self.launch(folder)["opened"])
            open_path.assert_called_once_with(Path(folder["path"]))
        with (patch.object(agent_bridge, "copy_text", return_value=True) as copy,
              patch("subprocess.Popen", side_effect=AssertionError)):
            h = self.post(target="clipboard")
            self.assertTrue(self.launch(h)["copied"])
            text = copy.call_args.args[0]
            for part in (h["path"], "attachments/表格.docx", h["prompt"]):
                self.assertIn(part, text)

    def test_revoked_consent_blocks_relaunch_even_without_evidence(self):
        sid = self.local_source(False)
        runs = [self.post(target=k) for k, t in agent_bridge.TARGETS.items() if t.trust == "external"]
        with self.s.transaction() as db:
            ingestion.configure(db, sid, {"model": "local"}, 1)
        with patch.object(agent_bridge, "launch", side_effect=AssertionError):
            for h in runs:
                with self.subTest(h["target"]), self.assertRaises(PermissionError):
                    self.launch(h)
                with self.assertRaises(PermissionError):
                    handoffs.launch(self.builder, self.api.actions.get(h["run_id"]))

    def test_discovery_local_api_and_unknown_target(self):
        path = "/api/v1/handoff-targets"
        with self.assertRaises(KeyError):
            TaskAPI(self.store).request("GET", path)
        with (patch.object(agent_bridge, "_codex_protocol", return_value=True),
              patch("shutil.which", side_effect=lambda key: "found" if key == "agy" else None),
              patch.dict(os.environ, WECHAT_BRIDGE_HANDOFF_COMMAND='{"bad":1}')):
            targets = {t["id"]: t for t in self.api.request("GET", path)["targets"]}
        self.assertEqual(set(targets), {"codex_desktop", "codex_cli", "claude_code", "antigravity",
                                       "cursor", "vscode", "custom", "clipboard", "folder"})
        self.assertTrue(targets["antigravity"]["available"])
        self.assertFalse(targets["cursor"]["available"])
        self.assertFalse(targets["custom"]["available"])
        self.assertEqual({k for k, t in targets.items() if t["trust"] == "local"}, {"folder", "clipboard"})
        self.assertTrue(all(t["hint"] and t["kind"] and t["label"] for t in targets.values()))
        with self.assertRaises(ValueError):
            self.post(target="../outside")
        self.assertFalse(self.s.related(self.task.id, "runs"))

    def test_default_deeplink_collision_fallback_and_monitor(self):
        with patch("bridge.task_workspace.datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 12, 13, 40)
            h, other = self.post(), self.post()
        self.assertEqual(Path(h["path"]).name, "20261212-1340_codex_desktop")
        self.assertEqual(Path(h["path"]).parent, self.builder.folder(self.task.task_uuid) / "handoffs")
        self.assertEqual(other["path"], h["path"] + "-2")
        self.assertEqual(parse_qs(urlsplit(h["url"]).query), {"path": [h["path"]], "prompt": [h["prompt"]]})
        with patch.object(agent_bridge, "open_path", side_effect=[OSError(), None]) as opener:
            result = self.launch(h)
        self.assertEqual(opener.call_args_list[0].args[0], h["url"])
        self.assertEqual(result["fallback"], "folder")
        self.assertTrue(result["error"])
        run = self.api.actions.get(h["run_id"])
        self.assertEqual((run["agent"], run["status"]), ("codex_desktop", "waiting"))
        self.assertIn(result["error"], run["progress"])
        with patch.object(agent_bridge, "open_path", side_effect=OSError()):
            result = self.launch(other)
        self.assertEqual(result["fallback"], "clipboard")
        self.assertTrue(result["clipboard_ready"])
        self.complete(h)

    def test_interactive_targets_editor_and_tamper(self):
        self.attach("截图.png", b"image")
        self.attach("模板.docx", b"document")
        with (patch.object(agent_bridge, "_command", return_value=[sys.executable]) as command,
              patch.object(agent_bridge, "_spawn") as spawn,
              patch.object(agent_bridge, "copy_text", return_value=True) as copy):
            for key in ("codex_cli", "claude_code", "cursor", "vscode", "antigravity"):
                command.return_value = [sys.executable]
                h = self.post(target=key)
                self.assertTrue(self.launch(h)["opened"])
                self.assertEqual(spawn.call_args.kwargs["cwd"], Path(h["path"]))
                args = spawn.call_args.args[0]
                if key == "codex_cli":
                    self.assertEqual(args[1:3], ["-i", "attachments/截图.png"])
                if key in ("codex_cli", "claude_code"):
                    self.assertEqual(args[-1], h["prompt"])
                else:
                    self.assertEqual(args[-1], ".")
                    self.assertIn("模板.docx", copy.call_args.args[0])
            (Path(h["path"]) / "attachments/截图.png").write_bytes(b"modified")
            with self.assertRaises(ValueError):
                self.launch(h)
            self.assertEqual(spawn.call_count, 5)

    def test_custom_argv_templates_no_http_command_or_shell(self):
        self.task = self.s.change(self.task.id, "edit", {"title": "实验 & (三) {prompt}"})
        args = [sys.executable, "{path}", "--input={prompt_file}", "{prompt}"]
        with (patch.dict(os.environ, WECHAT_BRIDGE_HANDOFF_COMMAND=json.dumps(args)),
              patch("subprocess.Popen") as popen, patch.object(sys, "stdin") as stdin):
            stdin.isatty.return_value = True
            popen.return_value.wait.return_value = 0
            h = self.post(target="custom", command=["bad"])
            self.assertTrue(self.launch(h)["opened"])
            prompt_file = Path(h["path"]) / "handoff.md"
            self.assertEqual(prompt_file.read_text(encoding="utf-8"), h["prompt"])
            self.assertEqual(popen.call_args.args[0], [sys.executable, h["path"], "--input=" + str(prompt_file),
                                                       h["prompt"]])
            self.assertFalse(popen.call_args.kwargs["shell"])

    def test_real_local_process_receives_path_prompt_file_and_outputs(self):
        # This child is a local Python fixture. Hide its console during the test.
        program = self.root / "agent.py"
        program.write_text("""from pathlib import Path
import sys
assert Path.cwd() == Path(sys.argv[1])
assert Path(sys.argv[2]).read_text(encoding="utf-8") == sys.argv[3]
Path("outputs/成果.md").write_bytes(b"report")
""", encoding="utf-8")
        args = [sys.executable, str(program), "{path}", "{prompt_file}", "{prompt}"]
        with (patch.dict(os.environ, WECHAT_BRIDGE_HANDOFF_COMMAND=json.dumps(args)),
              patch.object(subprocess, "CREATE_NEW_CONSOLE", getattr(subprocess, "CREATE_NO_WINDOW", 0), create=True),
              patch.object(sys, "stdin") as stdin,
              patch.object(agent_bridge, "open_path", side_effect=AssertionError)):
            stdin.isatty.return_value = True
            h = self.post(target="custom")
            result = self.launch(h)
        self.assertTrue(result["opened"], result)
        output = Path(h["path"]) / "outputs/成果.md"
        for _ in range(100):
            if output.is_file() and output.stat().st_size:
                break
            time.sleep(0.05)
        self.assertEqual(output.read_bytes(), b"report")
        self.complete(h)

    def test_batch_shim_rejects_unsafe_arguments_and_allows_numbered_images(self):
        agent_bridge.check_batch_args(["codex.cmd", "-i", "attachments/截图 (2).png"])
        for filename in ("表格&下一项.png", "%TEMP%.png", "表格\n标题.png"):
            with self.subTest(filename=filename), self.assertRaises(ValueError):
                agent_bridge.check_batch_args(["codex.cmd", "-i", filename])

    def test_recovery_preserves_mapping_empty_dirs_and_verified_artifact(self):
        self.attach("报告.docx", b"report")
        base = self.project()
        h = self.post(target="clipboard")
        artifact = self.complete(h)
        self.s.change(self.task.id, "edit", {"title": "新标题"})
        archive, restored = self.root / "backup", self.root / "restored"
        recovery.backup(self.store.db_path, archive)
        self.assertTrue(recovery.restore(archive, restored)["verified"])
        api = TaskAPI(InboxStore(restored / "inbox.db"), local=True)
        folder = api.actions.builder.folder(self.task.task_uuid)
        self.assertEqual(folder, restored / base.relative_to(self.root))
        self.assertTrue((folder / "work").is_dir())
        self.assertEqual((folder / "attachments/报告.docx").read_bytes(), b"report")
        self.assertEqual((folder / artifact["path"]).read_bytes(), b"report")
        handoffs.verify_inputs(api.actions.builder, api.actions.get(h["run_id"]))
