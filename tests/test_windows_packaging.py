"""Offline storage and native view regressions for the installed app."""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from bridge import updater


class InstallationTests(unittest.TestCase):
    def setUp(self):
        spec = spec_from_file_location("installer_entry", Path(__file__).parents[1] / "packaging/windows/launcher.py")
        self.launcher = module_from_spec(spec)
        spec.loader.exec_module(self.launcher)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "模拟用户"

    def test_agent_commands_do_not_open_a_window_on_storage_failure(self):
        for flag in ("--task-mcp", "--agent-skill"):
            self.assertFalse(self.launcher._is_gui_launch([flag]))
            with (patch.object(self.launcher.sys, "argv", ["app", flag]),
                  patch.object(self.launcher, "configure_storage", side_effect=OSError()),
                  patch.object(self.launcher.sys, "stderr", None),
                  patch.object(self.launcher.ctypes, "windll", create=True) as win):
                self.assertEqual(self.launcher.main(), 1)
                win.user32.MessageBoxW.assert_not_called()

    def test_relocation_uses_same_user_storage(self):
        env = {}
        first = self.launcher.configure_storage(self.root / "first", self.home, env)
        self.assertEqual(first, self.home / ".wechat-agent-bridge")
        self.assertEqual(Path(env["QQ_TODO_HOME"]), self.home / ".qq-todo-studio")
        self.assertEqual(Path(env["WECOM_TODO_HOME"]), self.home / ".wechat_agent_bridge")
        self.assertEqual(self.launcher.configure_storage(self.root / "second", self.home, {}), first)
        self.assertFalse(self.home.exists())

    def test_private_payload_rejected_even_with_renamed_or_nested_files(self):
        path = Path(__file__).parents[1] / "packaging/windows/verify_payload.py"
        spec = spec_from_file_location("verify_payload", path)
        verifier = module_from_spec(spec)
        spec.loader.exec_module(verifier)
        fixture = self.root / "fixture"
        fixture.write_bytes(b"")
        for name in ("third_party/x", "_internal/third_party/demo", ".env.local", "identity.PFX",
                     "inbox.db-wal", "demo.SQLite3-journal", "auto_worker.json", "config.json",
                     "foo/extract_key_v3.py", "bin/decrypt_db.exe", "assets/keys.json", "id_ed25519"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                verifier.check_file(fixture, name)
        for data in (b"SQLite format 3\x00", b"-----BEGIN " + b"RSA PRIVATE KEY-----"):
            fixture.write_bytes(data)
            with self.assertRaises(ValueError):
                verifier.check_file(fixture, "assets/renamed.dat")

    def test_theme_contrast_with_real_widget_selectors(self):
        from PySide6.QtGui import QColor, QPalette
        from PySide6.QtWidgets import QApplication
        from bridge.desktop_todo_app import DesktopMainWindow, _THEME_PALETTES
        from bridge.storage import InboxStore

        def luminance(value):
            rgb = QColor(value).getRgbF()[:3]
            channels = [x / 12.92 if x <= .04045 else ((x + .055) / 1.055) ** 2.4 for x in rgb]
            return sum(w * x for w, x in zip((.2126, .7152, .0722), channels))

        def readable(text, surface):
            a, b = sorted([luminance(text), luminance(surface)])
            self.assertGreaterEqual((b + .05) / (a + .05), 4.5, (text, surface))

        app = QApplication.instance() or QApplication([])
        win = DesktopMainWindow(InboxStore(self.root / "visual.db"))
        try:
            for tid, p in _THEME_PALETTES.items():
                with self.subTest(theme=tid):
                    win.set_theme(tid, persist=False)
                    nav = win._campus_buttons["schedule"]
                    for w in (nav, win._side_sync_btn, win._sync_stamp):
                        w.ensurePolished()
                    app.processEvents()
                    bg = "#063e6b" if tid == "tju" else p["sidebar"]
                    readable(nav.palette().color(QPalette.ButtonText).name(), bg)
                    tools = win._desktop_menu.parent()
                    self.assertEqual(tools.text(), "工具")
                    self.assertGreaterEqual(tools.width(), tools.fontMetrics().horizontalAdvance(tools.text()) + 20)
                    readable(win._sync_stamp.palette().color(QPalette.WindowText).name(), bg)
                    primary = win._side_sync_btn.palette().color(QPalette.ButtonText).name()
                    for surface in ("accent", "accent_hover"):
                        readable(primary, p[surface])
                    readable(p["done"], p["panel_bg"])
                    for surface in ("input_bg", "panel_bg", "btn_bg"):
                        readable(p["muted"], p[surface])
        finally:
            win.close()
            app.processEvents()

    def test_custom_data_roots_never_fall_back_to_the_installation(self):
        app = self.root / "Program Files"
        custom = self.root / "用户数据"
        env = dict(WECHAT_BRIDGE_DATA_DIR=str(custom), QQ_TODO_HOME="qq-override")
        self.assertEqual(self.launcher.configure_storage(app, self.home, env), custom)
        self.assertEqual(Path(env["QQ_TODO_HOME"]), self.home / "qq-override")
        for path in (app, app / "profiles", app / "a/../b", custom):
            with self.assertRaises(ValueError):
                self.launcher.configure_storage(app, self.home, dict(env, QQ_TODO_HOME=str(path)))

    def test_frozen_app_rejects_source_updates(self):
        with patch("sys.frozen", True, create=True), patch.object(updater, "recover_installation") as recover:
            update = updater.apply_update(self.root, force_zip=True)
            self.assertFalse(update["ok"])
            self.assertEqual(update["mode"], "installer")
            recover.assert_not_called()

    def test_native_backup_button_saves_restorable_copy(self):
        import time
        from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox
        from bridge.desktop_todo_app import DesktopMainWindow
        from bridge.recovery import restore
        from bridge.storage import InboxStore

        app = QApplication.instance() or QApplication([])
        (self.root / "source").mkdir()
        store = InboxStore(self.root / "source" / "inbox.db")
        with store.service.transaction() as db:
            store.service.create(db=db, title="备份验证")
        material = store.db_path.parent / "materials" / "sample.txt"
        material.parent.mkdir(exist_ok=True)
        material.write_bytes(b"fixture")
        location = self.root / "backup"
        location.mkdir()
        win = DesktopMainWindow(store)
        try:
            with patch.object(QFileDialog, "getExistingDirectory", side_effect=["", str(location)]), \
                    patch.object(QMessageBox, "information") as notice, patch.object(QMessageBox, "warning") as warn:
                win._backup_btn.click()
                self.assertEqual(list(location.iterdir()), [])
                win._backup_btn.click()
                self.assertFalse(win._backup_btn.isEnabled())
                for _ in range(400):
                    app.processEvents()
                    if win._backup_btn.isEnabled():
                        break
                    time.sleep(0.025)
                self.assertTrue(win._backup_btn.isEnabled())
                warn.assert_not_called()
                notice.assert_called_once()
            (backup,) = location.iterdir()
            self.assertTrue((backup / "backup.json").is_file())
            recovered = self.root / "recovered"
            result = restore(backup, recovered)
            self.assertTrue(result["verified"])
            self.assertEqual(sum(result["counts"].values()), 1)
            self.assertEqual((recovered / "materials" / "sample.txt").read_bytes(), b"fixture")
        finally:
            win.close()
            app.processEvents()

    def test_native_large_list_filters_and_last_page(self):
        from PySide6.QtWidgets import QApplication
        from bridge.desktop_todo_app import DesktopMainWindow, FloatingMiniWidget
        from bridge.storage import InboxStore
        from workbench_stress_fixture import seed

        app = QApplication.instance() or QApplication([])
        store = InboxStore(self.root / "test.db")
        seed(store, 118)
        win = DesktopMainWindow(store)
        widget = FloatingMiniWidget(store)
        try:
            for view in (win, widget):
                view.refresh_view()
                self.assertEqual(len(view._task_cards), 40)
                self.assertEqual(view._card_pager.page.maximum(), 4)
                view._card_pager.page.setValue(4)
                self.assertEqual(len(view._task_cards), 1)
            last = next(iter(widget._task_cards.values())).task
            store.service.change(last.id, "ignore", expected=last.revision)
            widget.refresh_view()
            self.assertEqual(widget._card_pager.page.value(), 3)
            self.assertEqual(len(widget._task_cards), 40)
            win._m_search.setText("测试任务 00010")
            win.refresh_view()
            self.assertEqual(len(win._task_cards), 1)
            self.assertTrue(win._card_pager.isHidden())
            win._m_search.clear()
            win.refresh_view()
            self.assertEqual(win._card_pager.page.value(), 1)
            self.assertEqual(len(win._task_cards), 40)
        finally:
            widget.close()
            win.close()
            app.processEvents()
