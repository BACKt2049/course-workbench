"""Cross-platform macOS (Apple Silicon & Intel) compatibility regression tests (Issue #2)."""

from __future__ import annotations

import os
import plistlib
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


class MacOSPackagingAndLaunchersTests(unittest.TestCase):
    def test_requirements_gates_pywin32_to_win32_only(self) -> None:
        req = (PROJECT_ROOT / "requirements.txt").read_text(encoding="utf-8")
        lines = [ln.strip() for ln in req.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        pywin_lines = [ln for ln in lines if "pywin32" in ln.lower()]
        self.assertEqual(len(pywin_lines), 1)
        self.assertIn('sys_platform == "win32"', pywin_lines[0])

    def test_macos_command_launchers_exist_and_use_unix_lf(self) -> None:
        for name in ("启动_macOS桌面待办工作台.command", "启动_macOS企微回调只读网关.command"):
            p = PROJECT_ROOT / name
            self.assertTrue(p.is_file(), f"Missing macOS launcher: {name}")
            raw = p.read_bytes()
            self.assertTrue(raw.startswith(b"#!/bin/bash\n"), f"{name} must start with #!/bin/bash LF")
            self.assertNotIn(b"\r\n", raw, f"{name} must use Unix LF line endings for macOS bash")


class MacOSRuntimeCompatTests(unittest.TestCase):
    def test_win_integration_macos_pbcopy_pbpaste_and_safe_guards(self) -> None:
        from bridge import win_integration as wi

        captured: dict[str, bytes] = {}

        def _fake_run(cmd, **kwargs):
            if cmd == ["pbcopy"]:
                captured["clip"] = kwargs.get("input", b"")
                return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
            if cmd == ["pbpaste"]:
                return SimpleNamespace(returncode=0, stdout=captured.get("clip", b""), stderr=b"")
            raise AssertionError(f"Unexpected command on darwin: {cmd}")

        with (
            patch.object(wi.sys, "platform", "darwin"),
            patch.object(wi.os, "name", "posix"),
            patch.object(wi, "winreg", None),
            patch.object(wi.subprocess, "run", side_effect=_fake_run),
        ):
            self.assertTrue(wi.set_clipboard_text("微信班群：周五提交报告"))
            payload = wi.read_clipboard_payload()
            self.assertEqual(payload.text, "微信班群：周五提交报告")
            self.assertFalse(wi.is_developer_mode_enabled())
            st = wi.get_share_target_status()
            self.assertFalse(st["installed"])
            self.assertFalse(st["developer_mode"])

    def test_detector_macos_wechat_app_and_zero_powershell(self) -> None:
        from bridge.agents import detector

        with tempfile.TemporaryDirectory(prefix="mac_wechat_app_") as tmp:
            app_dir = Path(tmp) / "WeChat.app"
            plist_path = app_dir / "Contents" / "Info.plist"
            plist_path.parent.mkdir(parents=True)
            with open(plist_path, "wb") as fh:
                plistlib.dump({"CFBundleShortVersionString": "4.0.3"}, fh)

            orig_path = detector.Path

            def _mock_path(*args, **kwargs):
                p = orig_path(*args, **kwargs)
                if str(p).replace("\\", "/") == "/Applications/WeChat.app":
                    return app_dir
                return p

            with (
                patch.object(detector.sys, "platform", "darwin"),
                patch.object(detector, "winreg", None),
                patch.object(detector, "Path", side_effect=_mock_path),
            ):
                env = detector.detect_wechat_environment()
                self.assertTrue(env.installed)
                self.assertEqual(env.version, "4.0.3")

            with (
                patch.object(detector.sys, "platform", "darwin"),
                patch.object(detector.subprocess, "run", side_effect=AssertionError("Must not call PowerShell on macOS")),
                patch.object(detector, "_find_cli_executable", return_value="/opt/homebrew/bin/codex"),
            ):
                cli_path, aumid = detector._find_codex_cli_and_aumid()
                self.assertEqual(cli_path, "/opt/homebrew/bin/codex")
                self.assertEqual(aumid, "")

    def test_wecom_uia_reader_pbpaste_on_macos(self) -> None:
        from wecom_todo import wecom_uia_reader as uia

        with (
            patch.object(uia.sys, "platform", "darwin"),
            patch.object(
                uia.subprocess,
                "run",
                return_value=SimpleNamespace(returncode=0, stdout="王经理 2026-12-08 10:00:00\n明天开会".encode("utf-8")),
            ),
        ):
            txt = uia.read_windows_clipboard_text()
            self.assertIn("明天开会", txt)

    def test_manual_paste_ingest_supports_wechat_and_qq_on_macos(self) -> None:
        from bridge.hybrid_worker import ingest_wecom_text
        from bridge.storage import InboxStore

        with tempfile.TemporaryDirectory(prefix="mac_paste_") as tmp:
            store = InboxStore(db_path=Path(tmp) / "inbox.db")
            res = ingest_wecom_text(
                "陈老师 2026-12-08 09:30:00\n紧急：本周五 18:00 前提交机器学习课程大作业 PDF",
                store=store,
                chat_name="机器学习班群",
                source_platform="wechat",
                use_llm=False,
            )
            self.assertTrue(res["ok"], res)
            self.assertGreaterEqual(res["added_count"], 1)
            tasks = store.list_tasks(status="todo", source_platform="wechat")
            self.assertEqual(len(tasks), res["added_count"])
            self.assertTrue(tasks[0].source_title.startswith("微信 · "))

    def test_chat_import_dialog_instantiates_headless_with_platform_selector(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        from bridge.desktop_todo_app import ChatImportDialog

        app = QApplication.instance() or QApplication([])
        dlg = ChatImportDialog(initial_text="明天 14:00 评审产品原型", default_platform="wechat")
        self.assertEqual(dlg.source_platform(), "wechat")
        self.assertEqual(dlg.raw_text(), "明天 14:00 评审产品原型")
        self.assertEqual(dlg.chat_name(), "微信群通知")
        dlg.close()
        app.processEvents()


if __name__ == "__main__":
    unittest.main(verbosity=2)
