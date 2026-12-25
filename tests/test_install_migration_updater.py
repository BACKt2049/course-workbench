"""Synthetic, offline installation, storage, single-instance and local-only system settings checks."""

from contextlib import closing, contextmanager
import hashlib
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import Mock, patch

from bridge import recovery, updater, win_integration
from bridge.migration import VERSION as SCHEMA_VERSION
from bridge.mobile_todo_server import create_mobile_server
from bridge.storage import InboxStore
from bridge.storage_paths import (
    ROOTS, read_storage_pointer, resolve_storage_roots, storage_pointer_path, write_storage_pointer,
)
from bridge.task_api import TaskAPI
from bridge.task_workspace import TaskContextBuilder, file_hash


@contextmanager
def serving(server):
    with server:
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.pointer = storage_pointer_path(self.root, {})
        self.current = self.root / "current"
        self.roots = {name: self.current / name for name in ROOTS}
        self.target = self.root / "新数据"
        self.db = self.roots["bridge"] / "inbox.db"

    def store(self):
        self.db.parent.mkdir(parents=True)
        store = InboxStore(self.db)
        task, _ = store.service.create(title="合成任务")
        material = self.root / "作业.txt"
        material.write_bytes(b"synthetic material")
        TaskContextBuilder(store.service).attach(task.task_uuid, material, task.revision)
        return store

    def migrate(self):
        return recovery.migrate_storage(self.roots, self.target, pointer_path=self.pointer)

    def test_precedence_and_explicit_environment_isolation(self):
        base = self.root / ("AppData/Local" if os.name == "nt" else ".config")
        self.assertEqual(self.pointer, base / "BeiyangWorkbench/storage.json")
        self.assertIsNone(read_storage_pointer(self.pointer))
        self.assertEqual(resolve_storage_roots(home=self.root, env={}),
                         {k: self.root / v[1] for k, v in ROOTS.items()})
        write_storage_pointer(self.current, self.pointer)
        self.assertEqual(resolve_storage_roots(home=self.root, env={}), self.roots)
        self.assertEqual(resolve_storage_roots(home=self.root, env={"QQ_TODO_HOME": "other"}),
                         dict(self.roots, qq=self.root / "other"))
        self.assertEqual(storage_pointer_path(self.root, dict(LOCALAPPDATA=str(base), XDG_CONFIG_HOME=str(base))),
                         self.pointer)

    def test_damaged_pointer_preserved_even_on_write(self):
        self.pointer.parent.mkdir(parents=True)
        for raw in (b"{", b"[]", b'{"version":1,"data_root":"relative"}', b'{"version":true}'):
            self.pointer.write_bytes(raw)
            with self.assertRaisesRegex(ValueError, "storage.json"):
                resolve_storage_roots(home=self.root, env={})
            with self.assertRaises(ValueError):
                write_storage_pointer(self.current, self.pointer)
            self.assertEqual(self.pointer.read_bytes(), raw)

    def test_reject_overlaps_and_nonempty_targets(self):
        app = self.root / "app"
        with self.assertRaises(ValueError):
            resolve_storage_roots(home=self.root, env=dict(QQ_TODO_HOME="app/data"), install_dir=app)
        with self.assertRaises(ValueError):
            resolve_storage_roots(home=self.root, env=dict(QQ_TODO_HOME="a", WECOM_TODO_HOME="a"))
        self.target.mkdir()
        (self.target / "preserve").touch()
        for path in (Path("relative"), app, app / "data", self.target, self.db.parent, self.db.parent / "new"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                recovery.migrate_storage(self.roots, path, pointer_path=self.pointer, install_dir=app)
        self.assertFalse(self.pointer.exists())

    def test_wal_materials_workspaces_and_all_stores(self):
        store = self.store()
        self.target.mkdir()
        for name, rel in (("bridge", "workspaces/课程/说明.txt"), ("bridge", "config.json"),
                          ("bridge", "campus-sessions/site"), ("bridge", "logs/test.log"),
                          ("qq", "watermarks.json"), ("wecom", "wecom_config.json")):
            src = self.roots[name] / rel
            src.parent.mkdir(parents=True, exist_ok=True)
            src.write_bytes(b"{}")
        for name in ("test.tmp", "app.pid", "ipc_token.txt", "ignored-shm", "ignored-journal"):
            (self.db.parent / name).touch()
        for name, filename in (("qq", "inbox.db"), ("wecom", "wecom_inbox.db")):
            with closing(sqlite3.connect(self.roots[name] / filename)) as db:
                db.execute("CREATE TABLE sample(x)")
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            store.service.create(title="仅在 WAL")
            self.assertTrue(Path(str(self.db) + "-wal").is_file())
            result = self.migrate()
            self.assertEqual(result["old_roots"], self.roots)
            self.assertEqual(sum(result["counts"].values()), 2)
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        self.assertEqual(read_storage_pointer(self.pointer)["data_root"], str(self.target))
        files = json.loads((self.target / "migration_manifest.json").read_text(encoding="utf-8"))["files"]
        self.assertTrue(any(key.startswith("bridge/materials/") for key in files))
        for key in ("bridge/workspaces/课程/说明.txt", "bridge/config.json", "bridge/campus-sessions/site",
                    "bridge/logs/test.log", "qq/inbox.db", "wecom/wecom_inbox.db", "qq/watermarks.json",
                    "wecom/wecom_config.json"):
            self.assertIn(key, files)
        for key, checksum in files.items():
            self.assertEqual(file_hash(self.target / key), checksum)
            self.assertTrue((self.current / key).is_file())
        self.assertFalse(any(p.name.endswith(("-wal", "-shm", "-journal", ".tmp", ".pid", "ipc_token.txt"))
                             for p in self.target.rglob("*")))

    def test_copy_failure_never_switches_or_removes_source(self):
        self.store()
        write_storage_pointer(self.current, self.pointer)
        before = self.pointer.read_bytes()
        with patch.object(recovery.shutil, "copyfile", side_effect=OSError("interrupt")), self.assertRaises(OSError):
            self.migrate()
        self.assertEqual(self.pointer.read_bytes(), before)
        self.assertEqual(len(InboxStore(self.db).list_tasks()), 1)

    def test_active_actions_and_future_schema_abort(self):
        self.store()
        with closing(sqlite3.connect(self.db)) as db:
            for state in ("running", "queued", "future"):
                self.target = self.root / state
                db.execute("DELETE FROM action_runs")
                if state == "future":
                    db.execute(f"PRAGMA user_version={SCHEMA_VERSION + 1}")
                else:
                    db.execute("""INSERT INTO action_runs SELECT 'a',task_uuid,1,'','','','',?,'','','','',0
                                  FROM tasks""", (state,))
                db.commit()
                with self.assertRaises(ValueError):
                    self.migrate()
                self.assertFalse(self.pointer.exists())

    def test_active_database_lock_held_until_publish(self):
        self.store()
        write_storage_pointer(self.current, self.pointer)
        before = self.pointer.read_bytes()

        def fail_publish(*args):
            with closing(sqlite3.connect(self.db, timeout=0)) as other:
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    other.execute("BEGIN IMMEDIATE")
            raise OSError("simulated pointer failure")

        with patch.object(recovery, "write_storage_pointer", side_effect=fail_publish), self.assertRaises(OSError):
            self.migrate()
        self.assertEqual(self.pointer.read_bytes(), before)
        self.assertTrue(self.db.is_file())

    def test_copy_changes_and_status_mismatch_fail_before_publish(self):
        self.store()
        cfg = self.db.parent / "config.json"
        cfg.write_bytes(b"{}")
        original = recovery.shutil.copyfile

        def corrupt(src, dst):
            original(src, dst)
            if src == cfg:
                dst.write_bytes(b"changed")

        with patch.object(recovery.shutil, "copyfile", side_effect=corrupt), self.assertRaisesRegex(ValueError, "SHA"):
            self.migrate()
        self.assertEqual(cfg.read_bytes(), b"{}")
        self.assertEqual(list(self.target.iterdir()), [])
        with patch.object(recovery, "_counts", side_effect=[{"todo": 1}, {"done": 1}]), self.assertRaises(ValueError):
            self.migrate()
        self.assertFalse(self.pointer.exists())

    def test_wecom_saved_defaults_follow_two_moves_custom_paths_survive(self):
        from wecom_todo.config import load_wecom_config

        wecom = self.roots["wecom"]
        wecom.mkdir(parents=True)
        external = self.root / "custom/wecom_drop"
        raw = json.dumps(dict(inbox_db_path=str(wecom / "wecom_inbox.db"), drop_dir=str(external)))
        (wecom / "wecom_config.json").write_text(raw, encoding="utf-8")
        self.migrate()
        second = self.root / "second"
        recovery.migrate_storage({n: self.target / n for n in ROOTS}, second, pointer_path=self.pointer)
        with patch.dict(os.environ, {"WECOM_TODO_HOME": str(second / "wecom")}):
            cfg = load_wecom_config(apply_env=False)
            self.assertEqual(Path(cfg.inbox_db_path), second / "wecom/wecom_inbox.db")
            self.assertEqual(Path(cfg.drop_dir), external)
            self.assertEqual((second / "wecom/wecom_config.json").read_text(encoding="utf-8"), raw)

    def test_restore_and_tampered_material(self):
        self.store()
        saved = self.root / "backup"
        recovery.backup(self.db, saved)
        result = recovery.restore_from_backup(saved, self.target, pointer_path=self.pointer)
        self.assertTrue(result["verified"])
        self.assertTrue(all((self.target / n).is_dir() for n in ROOTS))
        before = self.pointer.read_bytes()
        with self.assertRaises(ValueError):
            recovery.restore_from_backup(saved, self.target / "bridge/new", pointer_path=self.pointer)
        next((saved / "materials").iterdir()).write_bytes(b"tampered")
        with self.assertRaises(ValueError):
            recovery.restore_from_backup(saved, self.root / "retry", pointer_path=self.pointer)
        self.assertEqual(before, self.pointer.read_bytes())

    def test_restore_from_backup_isolated_from_ambient_corrupt_default_pointer(self):
        self.store()
        saved = self.root / "backup_iso"
        recovery.backup(self.db, saved)
        corrupt_local = self.root / "ambient_local"
        corrupt_ptr = corrupt_local / "BeiyangWorkbench" / "storage.json"
        corrupt_ptr.parent.mkdir(parents=True)
        corrupt_ptr.write_bytes(b"{corrupt")
        with patch.dict(os.environ, {"LOCALAPPDATA": str(corrupt_local), "XDG_CONFIG_HOME": str(corrupt_local)}):
            result = recovery.restore_from_backup(saved, self.target, pointer_path=self.pointer)
        self.assertTrue(result["verified"])
        self.assertEqual(corrupt_ptr.read_bytes(), b"{corrupt")


class SingleInstanceLauncherTests(unittest.TestCase):
    def setUp(self):
        spec = spec_from_file_location(
            "launcher_single_instance_test",
            Path(__file__).resolve().parents[1] / "packaging/windows/launcher.py",
        )
        self.launcher = module_from_spec(spec)
        spec.loader.exec_module(self.launcher)
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()

    def test_first_instance_acquires_and_releases_mutex(self):
        kernel = Mock()
        kernel.CreateMutexW.return_value = 0x1234
        focus = Mock()
        acquired, guard = self.launcher.acquire_single_instance(
            argv=[],
            env={},
            kernel=kernel,
            get_last_error=lambda: 0,
            focus_existing=focus,
        )
        self.assertTrue(acquired)
        self.assertEqual(guard, (kernel, 0x1234))
        kernel.CreateMutexW.assert_called_once_with(None, False, self.launcher.MUTEX_NAME)
        kernel.CloseHandle.assert_not_called()
        focus.assert_not_called()

        self.launcher.release_single_instance(guard)
        kernel.CloseHandle.assert_called_once()

    def test_second_instance_detects_already_exists_focuses_and_exits(self):
        kernel = Mock()
        kernel.CreateMutexW.return_value = 0x5678
        focus = Mock(return_value=True)
        acquired, guard = self.launcher.acquire_single_instance(
            argv=[],
            env={},
            kernel=kernel,
            get_last_error=lambda: self.launcher.ERROR_ALREADY_EXISTS,
            focus_existing=focus,
        )
        self.assertFalse(acquired)
        self.assertIsNone(guard)
        kernel.CreateMutexW.assert_called_once_with(None, False, self.launcher.MUTEX_NAME)
        kernel.CloseHandle.assert_called_once()
        focus.assert_called_once_with()

    def test_cli_offscreen_and_allow_multi_bypass_single_instance_block(self):
        kernel = Mock()
        focus = Mock()
        cases = (
            (["--allow-multi"], {}),
            ([], {"BEIYANG_ALLOW_MULTI": "1"}),
            ([], {"QT_QPA_PLATFORM": "offscreen"}),
            (["--task-api", "GET", "/api/v1/tasks"], {}),
            (["--detect"], {}),
            (["--sync-wechat-once"], {}),
            (["--backup", "out"], {}),
        )
        for argv, env in cases:
            with self.subTest(argv=argv, env=env):
                acquired, guard = self.launcher.acquire_single_instance(
                    argv=argv,
                    env=env,
                    kernel=kernel,
                    get_last_error=lambda: self.launcher.ERROR_ALREADY_EXISTS,
                    focus_existing=focus,
                )
                self.assertTrue(acquired)
                self.assertIsNone(guard)
        kernel.CreateMutexW.assert_not_called()
        focus.assert_not_called()

    def test_launcher_reads_storage_pointer_and_respects_env_override(self):
        home = self.root / "home"
        data_root = self.root / "BeiyangData"
        pointer = storage_pointer_path(home, {})
        write_storage_pointer(data_root, pointer)

        env = {}
        bridge_root = self.launcher.configure_storage(self.root / "app", home, env)
        self.assertEqual(bridge_root, data_root / "bridge")
        self.assertEqual(Path(env["WECHAT_BRIDGE_DATA_DIR"]), data_root / "bridge")
        self.assertEqual(Path(env["QQ_TODO_HOME"]), data_root / "qq")
        self.assertEqual(Path(env["WECOM_TODO_HOME"]), data_root / "wecom")

        override = self.root / "override_bridge"
        env2 = {"WECHAT_BRIDGE_DATA_DIR": str(override)}
        self.assertEqual(self.launcher.configure_storage(self.root / "app", home, env2), override)
        self.assertEqual(Path(env2["QQ_TODO_HOME"]), data_root / "qq")


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(sys, "frozen", True, create=True))
        self.content = b"synthetic setup"
        self.sha = hashlib.sha256(self.content).hexdigest()
        self.name = "Workbench-Setup.exe"

    def server(self):
        content = self.content
        checksum = f"{self.sha}  {self.name}\n".encode()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_GET(self):
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "http://example.invalid/file")
                else:
                    self.send_response(200)
                self.end_headers()
                self.wfile.write(checksum if self.path == "/sum" else content)

        port = self.enterContext(serving(ThreadingHTTPServer(("127.0.0.1", 0), Handler)))
        return f"http://127.0.0.1:{port}"

    def check(self, assets):
        data = {"tag_name": "v9.1.0", "assets": assets}
        with patch.object(updater, "_http_get_json", return_value=(200, data, "")):
            result = updater.check_for_updates()
        self.assertEqual(result["install_mode"], "installer")
        self.assertTrue(result["has_update"])
        return result

    def test_release_digest_prefers_setup_and_guards_source_update(self):
        result = self.check([dict(name="tool.exe", browser_download_url="https://example.invalid/tool.exe"),
                             dict(name=self.name, browser_download_url="https://example.invalid/setup.exe",
                                  digest="sha256:" + self.sha)])
        self.assertEqual(result["installer_sha256"], self.sha)
        self.assertEqual(result["installer_name"], self.name)
        with patch.object(updater, "recover_installation") as recover:
            outcome = updater.apply_update(self.root, force_zip=True)
            recover.assert_not_called()
            self.assertFalse(outcome["ok"])
            self.assertEqual(outcome["mode"], "installer")

    def test_checksum_assets_and_safe_launch(self):
        url = self.server()
        for filename in (self.name + ".sha256", "SHA256SUMS.txt"):
            result = self.check([dict(name=self.name, browser_download_url=url + "/setup.exe"),
                                 dict(name=filename, browser_download_url=url + "/sum")])
            self.assertEqual(result["installer_sha256"], self.sha)
            downloaded = updater.download_and_verify_installer(result, dest_dir=self.root)
            self.assertTrue(downloaded["ok"])
            path = Path(downloaded["installer_path"])
            self.assertEqual(path.read_bytes(), self.content)
            for silent in (True, False):
                launch = Mock()
                self.assertTrue(updater.launch_installer_update(path, silent=silent, popen=launch)["ok"])
                launch.assert_called_once_with([str(path), *(["/SILENT"] if silent else []),
                                                "/CLOSEAPPLICATIONS", "/RESTARTAPPLICATIONS"], shell=False)

    def test_reject_missing_checksum_or_unsafe_url_before_network(self):
        with patch.object(updater, "_asset_open") as opened:
            for url, sha in (("https://example.invalid/setup.exe", ""), ("http://example.invalid/", self.sha),
                             ("file:///setup.exe", self.sha), ("http://localhost@other.invalid", self.sha)):
                info = dict(installer_url=url, installer_sha256=sha)
                self.assertFalse(updater.download_and_verify_installer(info, dest_dir=self.root)["ok"])
            opened.assert_not_called()

    def test_reject_corruption_and_redirect_without_leaving_files(self):
        base = self.server()
        for route in ("/setup", "/redirect"):
            info = dict(installer_url=base + route, installer_sha256="0"*64)
            self.assertFalse(updater.download_and_verify_installer(info, dest_dir=self.root)["ok"])
            self.assertEqual(list(self.root.iterdir()), [])

    def test_registry_only_changes_named_value_for_current_user(self):
        reg = Mock()
        key = reg.OpenKey.return_value = reg.CreateKeyEx.return_value = closing(Mock())
        reg.QueryValueEx.side_effect = [FileNotFoundError(), ("app", reg.REG_SZ), FileNotFoundError()]
        self.assertFalse(win_integration.get_autostart_status(reg_backend=reg)["enabled"])
        self.assertTrue(win_integration.set_autostart(True, reg_backend=reg)["enabled"])
        reg.CreateKeyEx.assert_called_once_with(reg.HKEY_CURRENT_USER, win_integration.RUN_KEY, 0, reg.KEY_SET_VALUE)
        reg.SetValueEx.assert_called_once_with(key.thing, "BeiyangWorkbench", 0, reg.REG_SZ, f'"{sys.executable}"')
        self.assertFalse(win_integration.set_autostart(False, reg_backend=reg)["enabled"])
        reg.DeleteValue.assert_called_once_with(key.thing, "BeiyangWorkbench")

    def test_source_autostart_fallback_is_a_supported_command(self):
        import run

        with patch.object(sys, "frozen", False), patch.object(sys, "executable", str(self.root / "python.exe")):
            command = win_integration._default_command()
            self.assertTrue(command.endswith('run.py" --desktop'))
            self.assertEqual(run.build_parser().parse_args(["--desktop"]).mode, "desktop")
        with patch.object(sys, "platform", "linux"):
            self.assertFalse(win_integration.get_autostart_status()["supported"])
            self.assertFalse(win_integration.set_autostart(True)["supported"])

    def test_installer_build_contract(self):
        folder = Path(__file__).resolve().parents[1] / "packaging/windows"
        script = (folder / "installer.iss").read_text(encoding="utf-8")
        for flag in ("DisableDirPage=no", "UsePreviousAppDir=yes", "CloseApplications=yes",
                     "CloseApplicationsFilter=*.exe", "RestartApplications=yes", "#ifndef VersionInfoVersion",
                     "Flags: unchecked; Check: not IsSandbox", "Root: HKCU;", "uninsdeletevalue; Check: not IsSandbox"):
            self.assertIn(flag, script)
        build = (folder / "build.ps1").read_text(encoding="utf-8")
        for term in ("bridge.__version__", "/DVersion=", "/DVersionInfoVersion=", "$setup.sha256", "$hash  $filename"):
            self.assertIn(term, build)


class DesktopTests(unittest.TestCase):
    def setUp(self):
        from PySide6.QtWidgets import QApplication
        from bridge.desktop_todo_app import DesktopMainWindow

        self.app = QApplication.instance() or QApplication([])
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.object(sys, "frozen", True, create=True))
        self.enterContext(patch.object(win_integration, "get_autostart_status",
                                       return_value=dict(enabled=False, supported=True)))
        self.window = DesktopMainWindow(InboxStore(self.root / "inbox.db"))
        self.addCleanup(self.app.processEvents)
        self.addCleanup(self.window.close)

    def wait_for(self, condition):
        for _ in range(400):
            self.app.processEvents()
            if condition():
                return
            time.sleep(0.01)
        self.fail("desktop operation timed out")

    def test_frozen_button_fallback_confirm_and_graceful_exit(self):
        from PySide6.QtWidgets import QMessageBox, QApplication
        from bridge import desktop_todo_app as desktop

        info = dict(ok=True, has_update=True, latest_version="9", installer_url="https://example.invalid/setup.exe")
        win = self.window
        win._on_update_check_finished(info)
        self.assertTrue(win._upd_apply_btn.isHidden())
        self.assertEqual(win._update_banner_btn.text(), "GitHub 发布页")
        path = self.root / "test.exe"
        path.write_bytes(b"synthetic")
        info["installer_sha256"] = file_hash(path)
        win._on_update_check_finished(info)
        self.assertFalse(win._upd_apply_btn.isHidden())
        self.assertTrue(win._upd_apply_btn.isEnabled())
        with (patch.object(desktop, "download_and_verify_installer",
                           return_value=dict(ok=True, installer_path=str(path))) as download,
              patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes),
              patch.object(desktop, "launch_installer_update", return_value=dict(ok=True)) as launch,
              patch.object(QApplication, "quit") as quit_app):
            win._upd_apply_btn.click()
            self.wait_for(lambda: quit_app.called)
            download.assert_called_once_with(info)
            launch.assert_called_once_with(path)
            quit_app.assert_called_once()

    def test_replaced_installer_after_confirmation_is_blocked(self):
        from PySide6.QtWidgets import QMessageBox
        from bridge import desktop_todo_app as desktop

        path = self.root / "test.exe"
        path.write_bytes(b"changed")
        self.window._latest_update_info = {"installer_sha256": "0"*64}
        with (patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes),
              patch.object(desktop, "launch_installer_update") as launch):
            self.window._on_update_apply_finished(dict(ok=True, installer_path=str(path)))
            launch.assert_not_called()
            self.assertFalse(path.exists())

    def test_desktop_migration_passes_active_store_and_exits_after_success(self):
        from PySide6.QtWidgets import QMessageBox, QFileDialog, QApplication

        with (patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.root / "new")),
              patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes),
              patch.object(QMessageBox, "information") as notice,
              patch.object(recovery, "migrate_storage") as migrate,
              patch.object(QApplication, "quit") as quit_app):
            self.window._migrate_btn.click()
            self.wait_for(lambda: quit_app.called)
            self.assertEqual(migrate.call_args.args[0]["bridge"], self.root)
            notice.assert_called_once()


class SystemTests(unittest.TestCase):
    def test_local_system_routes_and_mobile_denial(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        store = InboxStore(root / "inbox.db")
        store.service.create(title="synthetic-private-title")
        routes = {"status": None, "diagnostics": None, "autostart": {"enabled": True}, "updates/check": {}}
        with (patch.object(win_integration, "get_autostart_status", return_value=dict(enabled=False, supported=True)),
              patch.object(win_integration, "set_autostart", return_value=dict(ok=True, enabled=True)) as save,
              patch.object(updater, "check_for_updates", return_value=dict(ok=True, has_update=False)) as check):
            for local in (False, True):
                server = create_mobile_server(host="127.0.0.1", port=0, token="fixture", store=store, local=local)
                with serving(server) as port:
                    for route, payload in routes.items():
                        path = "/api/v1/system/" + route
                        method = "GET" if payload is None else "POST"
                        if not local:
                            with self.assertRaises(PermissionError):
                                TaskAPI(store).request(method, path, payload)
                        for forwarded in (False, True):
                            headers = {"Authorization": "Bearer fixture", "Content-Type": "application/json"}
                            if forwarded:
                                headers["X-Forwarded-For"] = "192.0.2.1"
                            with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as conn:
                                conn.request(method, path, json.dumps(payload) if payload is not None else None, headers)
                                response = conn.getresponse()
                                self.assertEqual(response.status, 200 if local and not forwarded else 403)
                                data = json.loads(response.read())
                                if route == "diagnostics" and response.status == 200:
                                    self.assertEqual(data["task_count"], 1)
                                    self.assertNotIn(str(root), str(data))
                                    self.assertNotIn("synthetic-private-title", str(data))
            save.assert_called_once_with(True)
            check.assert_called_once_with()

    def test_web_update_check_failure_not_silently_up_to_date(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        store = InboxStore(root / "inbox.db")
        with patch.object(updater, "check_for_updates", return_value=dict(ok=False, error="timeout")):
            res = TaskAPI(store, local=True).request("POST", "/api/v1/system/updates/check", {})
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("error"))
        js = (Path(__file__).resolve().parents[1] / "bridge/tju/personal.js").read_text(encoding="utf-8")
        self.assertIn("info.ok === false", js)
        self.assertIn("status.ok === false", js)
