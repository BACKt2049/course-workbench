"""Headless Qt smoke tests for DesktopTodoController, MainWindow, FloatingMiniWidget & Pill."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QApplication, QLineEdit

from bridge.desktop_todo_app import (
    DesktopMainWindow,
    DesktopTodoController,
    FloatingMiniWidget,
    OBSIDIAN_QSS,
    THEME_OPTIONS,
    TaskCardWidget,
)
from bridge.storage import InboxStore
from bridge.llm_client import resolve_llm_settings
from bridge.model_profiles import PRESETS as LLM_PROVIDER_PRESETS


class DesktopTodoAppTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setStyleSheet(OBSIDIAN_QSS)

    def test_paste_dialog_runs_off_main_thread_and_reports_engine(self):
        from threading import get_ident
        from PySide6.QtTest import QTest
        from bridge import desktop_todo_app as desktop

        with tempfile.TemporaryDirectory() as tmp:
            store = InboxStore(Path(tmp) / "inbox.db")
            win = DesktopMainWindow(store, worker_config_path=Path(tmp) / "worker.json")
            self.addCleanup(win.close)
            calls = []

            def ingest(*args, **kwargs):
                calls.append(get_ident())
                return {"added_count": 0, "summary": "内置规则 · 测试"}

            with (patch.object(desktop, "WeComPasteDialog") as dialog,
                  patch.object(desktop, "ingest_wecom_text", side_effect=ingest),
                  patch.object(desktop.QApplication, "clipboard", return_value=None)):
                dlg = dialog.return_value
                dlg.exec.return_value = desktop.QDialog.DialogCode.Accepted
                dlg.raw_text.return_value = "请大家提交模拟报告"
                dlg.self_list.isChecked.return_value = False
                win._open_wecom_paste_dialog()
                self.assertEqual(dialog.call_args.kwargs["default_platform"], "wechat")
                self.assertTrue(win._paste_thread.wait(3000))
                QTest.qWait(30)
                self.assertIsNone(win._paste_thread)
                self.assertNotEqual(calls[0], get_ident())
                self.assertIn("内置规则", win._sync_stamp.text())

    def test_model_profile_mismatch_and_switch(self):
        with tempfile.TemporaryDirectory() as tmp, patch("bridge.desktop_todo_app._check_local_http", return_value=False):
            store = InboxStore(db_path=Path(tmp)/"inbox.db")
            cfg = Path(tmp)/"worker.json"
            win = DesktopMainWindow(store, worker_config_path=cfg)
            try:
                win._load_worker_cfg(force=True)
                win._select_backend("openai_compatible")
                win._cfg_api_key.setText("fixture-only")
                win._save_worker_cfg()
                self.assertIn("获取模型", win._cfg_msg.text())
                self.assertEqual(json.loads(cfg.read_text())["backend"],"rules")
                win._select_backend("zhipu")
                self.assertFalse(win._cfg_api_key.text())
                win._cfg_api_key.setText("fixture-zhipu")
                win._provider_models["zhipu"] = ["glm-5.4"]
                win._populate_model_picker(["glm-5.4"], "glm-5.4")
                win._provider_drafts.setdefault("zhipu", {})["model"] = "glm-5.4"
                win._save_worker_cfg()
                raw = cfg.read_text(encoding="utf-8")
                self.assertEqual(resolve_llm_settings(json.loads(raw))["api_key"], "fixture-zhipu")
                if os.name == "nt":
                    self.assertNotIn("fixture-zhipu", raw)
                    self.assertTrue(json.loads(raw)["api_key_protected"])
                win._load_worker_cfg(force=True)
                self.assertEqual(win._cfg_api_key.text(), "fixture-zhipu")
                self.assertIn("open.bigmodel.cn/api/paas/v4/chat/completions",win._cfg_target.text())
                win._select_backend("gateway")
                win._cfg_base_url.setText("https://example.invalid/v1")
                win._cfg_api_key.setText("fixture-gateway")
                win._provider_models["gateway"] = ["gateway-model"]
                win._populate_model_picker(["gateway-model"], "gateway-model")
                win._provider_drafts.setdefault("gateway", {})["model"] = "gateway-model"
                win._save_worker_cfg()
                win._load_worker_cfg(force=True)
                self.assertEqual(win._selected_backend(),"gateway")
                win._select_backend("zhipu")
                self.assertEqual(win._cfg_api_key.text(),"fixture-zhipu")
                win._cfg_base_url.textEdited.emit("https://example.invalid")
                self.assertFalse(win._cfg_api_key.text())
            finally:
                win.close()

    def test_desktop_gateway_http_base_url_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch("bridge.desktop_todo_app._check_local_http", return_value=False):
            store = InboxStore(db_path=Path(tmp) / "inbox.db")
            cfg = Path(tmp) / "worker.json"
            win = DesktopMainWindow(store, worker_config_path=cfg)
            try:
                win._load_worker_cfg(force=True)
                win._select_backend("gateway")
                self.assertIn("HTTP/HTTPS", win._cfg_base_url.placeholderText())
                win._cfg_base_url.setText("http://192.168.1.50:8000/v1")
                win._cfg_api_key.setText("fixture-http-gateway")
                self.assertEqual(win._describe_profile(), "")
                self.assertIn("http://192.168.1.50:8000/v1/chat/completions", win._cfg_target.text())
                win._provider_models["gateway"] = ["http-model"]
                win._populate_model_picker(["http-model"], "http-model")
                win._provider_drafts.setdefault("gateway", {})["model"] = "http-model"
                win._save_worker_cfg()
                saved = json.loads(cfg.read_text(encoding="utf-8"))
                self.assertEqual(saved["api_base_url"], "http://192.168.1.50:8000/v1")
                self.assertEqual(saved["api_model"], "http-model")
            finally:
                win.close()

    def test_controller_modes_and_live_task_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = InboxStore(db_path=Path(tmp) / "inbox.db")
            store.add_task(
                title="准备周四小组 Presentation",
                detail="多放图表与案例",
                deadline="12月3日",
                priority="high",
                source_title="group name",
            )
            ctrl = DesktopTodoController(store=store)
            try:
                ctrl.show_both()
                self.assertEqual(ctrl.main_window._kpi_todo_val.text(), "1")
                self.assertEqual(ctrl.main_window._kpi_high_val.text(), "1")
                self.assertIn("1", ctrl.pill_widget._label.text())

                # Add task from floating widget -> immediately syncs to MainWindow + InboxStore
                ctrl.floating_widget._add_input.setText("晚饭后去操场跑步")
                ctrl.floating_widget._add_task()
                self.assertEqual(ctrl.main_window._kpi_todo_val.text(), "2")
                self.assertEqual(len(store.list_tasks(include_done=True)), 2)

                # Mark first task done -> KPI & progress ring update
                first_id = store.list_tasks(include_done=False)[0].id
                ctrl.floating_widget._on_toggle(first_id, True)
                self.assertEqual(ctrl.main_window._kpi_todo_val.text(), "1")
                self.assertEqual(ctrl.main_window._kpi_done_val.text(), "1")

                # Mode switching smoke check
                ctrl.show_pill()
                self.assertTrue(ctrl.pill_widget.isVisible())
                ctrl.show_floating()
                self.assertTrue(ctrl.floating_widget.isVisible())
                ctrl.show_main()
                self.assertTrue(ctrl.main_window.isVisible())
            finally:
                ctrl._watch_timer.stop()
                ctrl._auto_patrol_timer.stop()
                ctrl.floating_widget.close()
                ctrl.main_window.close()
                ctrl.pill_widget.close()

    def test_floating_close_and_collapse_preserve_main_window(self) -> None:
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QPushButton
        from qq_todo.desktop_todo_app import DesktopAppController as QQController
        from qq_todo.storage import TodoStore

        self.addCleanup(self.app.setStyleSheet, self.app.styleSheet())
        with tempfile.TemporaryDirectory() as tmp, patch(
            "qq_todo.desktop_todo_app.get_ui_state_path", return_value=Path(tmp) / "qq-ui.json"
        ):
            for mode, collapse_label in (("hybrid", "—"), ("qq", "●")):
                with self.subTest(mode=mode):
                    if mode == "qq":
                        ctrl = QQController(store=TodoStore(Path(tmp) / "qq.db"), config={"sync": {"enabled": False}})
                    else:
                        ctrl = DesktopTodoController(store=InboxStore(Path(tmp) / "inbox.db"))
                    main, widget, pill = ctrl.main_window, ctrl.floating_widget, ctrl.pill_widget
                    buttons = {b.text(): b for b in (widget._header if mode == "qq" else widget.focus_panel)
                               .findChildren(QPushButton)}

                    def check_windows(expected):
                        self.app.processEvents()
                        self.assertEqual((main.isVisible(), widget.isVisible(), pill.isVisible()), expected)

                    try:
                        ctrl.show_both()
                        check_windows((True, True, False))
                        QTest.mouseClick(buttons["×"], Qt.MouseButton.LeftButton)
                        check_windows((True, False, False))
                        ctrl.show_floating()
                        widget.close()
                        check_windows((True, False, False))
                        ctrl.show_floating()
                        QTest.mouseClick(buttons[collapse_label], Qt.MouseButton.LeftButton)
                        check_windows((True, False, True))
                        pill.clicked_expand.emit()
                        check_windows((True, True, False))
                        main.close()
                        check_windows((False, True, False))
                        QTest.mouseClick(buttons[collapse_label], Qt.MouseButton.LeftButton)
                        check_windows((False, False, True))
                        ctrl.show_both()
                        main.switch_to_pill.emit()
                        check_windows((False, False, True))
                    finally:
                        ctrl._watch_timer.stop()
                        if mode == "qq":
                            ctrl._auto_scan_timer.stop()
                        else:
                            ctrl._auto_patrol_timer.stop()
                            ctrl._clock.stop()
                        for window in (widget, main, pill, ctrl.tray):
                            if window is not None:
                                window.hide()

    def test_floating_widget_cards_never_clip_horizontally(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = InboxStore(db_path=Path(tmp) / "inbox.db")
            store.add_task(
                title="下载《历年几何与代数B月考二(2017-2025)试题及答案》备考本周六月考",
                detail="老师11:59刚上传2017-2025历年月考真题及答案PDF和《5-1特征值与特征向量.PPT》；另注意课代表通知今日作业已提交",
                deadline="本周六（11月28日）月考前",
                priority="high",
                source_title="线性代数课程通知群",
            )
            ctrl = DesktopTodoController(store=store)
            try:
                ctrl.floating_widget.toggle_focus()
                ctrl.show_floating()
                self.app.processEvents()
                self.assertEqual(
                    ctrl.floating_widget._scroll.horizontalScrollBarPolicy(),
                    Qt.ScrollBarPolicy.ScrollBarAlwaysOff,
                )
                self.assertEqual(
                    ctrl.main_window._scroll.horizontalScrollBarPolicy(),
                    Qt.ScrollBarPolicy.ScrollBarAlwaysOff,
                )
                card = ctrl.floating_widget._list_lay.itemAt(0).widget()
                self.assertIsInstance(card, TaskCardWidget)
                viewport_w = ctrl.floating_widget._scroll.viewport().width()
                self.assertLessEqual(
                    card.minimumSizeHint().width(),
                    viewport_w,
                    f"Card min width {card.minimumSizeHint().width()} exceeds viewport {viewport_w}",
                )
                self.assertLessEqual(
                    ctrl.floating_widget._list_host.minimumSizeHint().width(),
                    viewport_w,
                )
            finally:
                ctrl._watch_timer.stop()
                ctrl._auto_patrol_timer.stop()
                ctrl.floating_widget.close()
                ctrl.main_window.close()
                ctrl.pill_widget.close()

    def test_chronological_lead_time_order(self) -> None:
        from datetime import date, timedelta

        later = date.today() + timedelta(days=5)
        with tempfile.TemporaryDirectory() as tmp:
            store = InboxStore(db_path=Path(tmp) / "inbox.db")
            store.add_task(title="较晚的报告", deadline=f"{later.month}月{later.day}日", priority="high")
            store.add_task(title="明晚远程安装", deadline="明天 19:00", priority="high")
            store.add_task(title="明晚例会", deadline="明天晚上8:30", priority="high")
            ctrl = DesktopTodoController(store=store)
            try:
                ctrl.show_floating()
                self.app.processEvents()

                # Floating widget must sort strictly by time ascending (19:00 -> 20:30 -> +5d)
                titles = []
                for i in range(ctrl.floating_widget._list_lay.count() - 1):
                    w = ctrl.floating_widget._list_lay.itemAt(i).widget()
                    if isinstance(w, TaskCardWidget):
                        titles.append(w.task.title)
                self.assertEqual(titles, ["明晚远程安装", "明晚例会", "较晚的报告"])
            finally:
                ctrl._watch_timer.stop()
                ctrl._auto_patrol_timer.stop()
                ctrl.floating_widget.close()
                ctrl.main_window.close()
                ctrl.pill_widget.close()

    def test_floating_widget_resize_edges_zoom_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = InboxStore(db_path=Path(tmp) / "inbox.db")
            store.add_task(
                title="提交年度项目总结报告（测试长标题在不同缩放与宽度下不裁剪）",
                detail="测试拖拽放大缩小与字号缩放时的完整排版与零横向裁剪",
                deadline="11月28日（明天）",
                priority="high",
                source_title="项目协作群",
            )
            state_file = Path(tmp) / "widget_ui_state.json"
            w = FloatingMiniWidget(store, state_path=state_file)
            try:
                w.refresh_view()
                w.show()
                self.app.processEvents()

                w.toggle_focus()
                self.app.processEvents()
                # Larger comfortable default size in list mode
                self.assertGreaterEqual(w.width(), 480)
                self.assertGreaterEqual(w.height(), 680)

                # 8-way edge & corner hit-testing
                self.assertEqual(w._hit_test_edges(QPoint(4, 4)), "TL")
                self.assertEqual(w._hit_test_edges(QPoint(w.width() - 4, w.height() - 4)), "BR")
                self.assertEqual(w._hit_test_edges(QPoint(w.width() - 4, w.height() // 2)), "R")
                self.assertEqual(w._hit_test_edges(QPoint(w.width() // 2, 4)), "T")
                self.assertEqual(w._hit_test_edges(QPoint(w.width() // 2, w.height() // 2)), "")

                # Programmatic drag-resize simulation on bottom-right corner
                start_w, start_h = w.width(), w.height()
                w._begin_resize("BR", QPoint(100, 100))
                w._apply_resize(QPoint(220, 180))
                self.assertEqual(w.width(), start_w + 120)
                self.assertEqual(w.height(), start_h + 80)
                w._resize_edges = ""
                w._save_ui_state()

                # Zoom in/out + zero horizontal clipping at multiple widths & scales
                w.set_zoom(1.2)
                self.assertEqual(w.get_zoom(), 1.2)
                self.assertEqual(w._zoom_lbl.text(), "120%")
                for test_w in (380, 500, 680):
                    w.resize(test_w, 640)
                    w.refresh_view()
                    self.app.processEvents()
                    card = w._list_lay.itemAt(0).widget()
                    self.assertIsInstance(card, TaskCardWidget)
                    viewport_w = w._scroll.viewport().width()
                    self.assertLessEqual(card.minimumSizeHint().width(), viewport_w)

                # Size preset cycling
                w.cycle_size_preset()
                self.assertTrue(state_file.is_file())
                saved_w, saved_h, saved_zoom = w.width(), w.height(), w.get_zoom()
            finally:
                w.close()

            # Re-open widget -> must restore persisted width, height & zoom
            w2 = FloatingMiniWidget(store, state_path=state_file)
            try:
                self.assertEqual(w2.width(), saved_w)
                self.assertEqual(w2.height(), saved_h)
                self.assertAlmostEqual(w2.get_zoom(), saved_zoom, places=2)
            finally:
                w2.close()

    def test_offscreen_corner_position_clamped_and_recenter(self) -> None:
        from PySide6.QtCore import QRect

        with tempfile.TemporaryDirectory() as tmp:
            store = InboxStore(db_path=Path(tmp) / "inbox.db")
            state_file = Path(tmp) / "widget_ui_state.json"
            state_file.write_text('{"width": 680, "height": 860, "x": 1650, "y": 980, "zoom": 1.0}', encoding="utf-8")
            w = FloatingMiniWidget(store, state_path=state_file)
            try:
                screen_geo = QRect(0, 0, 1707, 1020)
                w.restore_saved_position(screen_geo)
                # Must stay comfortably inside screen with safe margins (never stuck at bottom-right corner)
                self.assertLessEqual(w.x() + w.width(), screen_geo.right() - 30)
                self.assertLessEqual(w.y() + w.height(), screen_geo.bottom() - 30)
                self.assertGreaterEqual(w.x(), 30)
                self.assertGreaterEqual(w.y(), 30)
            finally:
                w.close()

            ctrl = DesktopTodoController(store=store)
            try:
                ctrl.recenter_windows()
                self.assertTrue(ctrl.main_window.isVisible())
                self.assertTrue(ctrl.floating_widget.isVisible())
            finally:
                ctrl._watch_timer.stop()
                ctrl._auto_patrol_timer.stop()
                ctrl.floating_widget.close()
                ctrl.main_window.close()
                ctrl.pill_widget.close()

    def test_ai_provider_switching_presets_and_draft_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = InboxStore(db_path=Path(tmp) / "inbox.db")
            cfg_path = Path(tmp) / "auto_worker.json"
            win = DesktopMainWindow(store, worker_config_path=cfg_path)
            try:
                win._load_worker_cfg(force=True)
                self.assertEqual(win._selected_backend(), "rules")
                win._select_backend("ollama")
                self.assertIn("🔒", win._cfg_privacy_lbl.text())
                self.assertFalse(win._cfg_api_key.isEnabled())
                self.assertFalse(win._cfg_model.isEditable())
                self.assertEqual(win._current_model(), "")
                win._on_llm_models_finished({"ok": True, "models": ["qwen2.5:7b", "qwen3:8b"], "error": ""})
                win._cfg_model.setCurrentIndex(win._cfg_model.findData("qwen3:8b"))

                # Switch to DeepSeek -> docs URL, fetched-only model, API key enabled
                win._select_backend("deepseek")
                self.assertEqual(win._selected_backend(), "deepseek")
                self.assertEqual(win._cfg_base_url.text(), "https://api.deepseek.com")
                self.assertEqual(win._current_model(), "")
                self.assertTrue(win._cfg_api_key.isEnabled())
                self.assertIn("☁️", win._cfg_privacy_lbl.text())
                win._cfg_api_key.setText("key-draft-deepseek-999")
                win._on_llm_models_finished(
                    {"ok": True, "models": ["deepseek-flash", "deepseek-v4-pro"], "error": ""})
                win._cfg_model.setCurrentIndex(win._cfg_model.findData("deepseek-v4-pro"))
                self.assertEqual(win._current_model(), "deepseek-v4-pro")

                # Switch to Local OpenAI (LM Studio / vLLM)
                win._select_backend("local_openai")
                self.assertEqual(win._selected_backend(), "local_openai")
                self.assertEqual(win._cfg_base_url.text(), "http://127.0.0.1:1234/v1")
                self.assertIn("🔒", win._cfg_privacy_lbl.text())
                win._cfg_base_url.setText("http://127.0.0.1:8000/v1")

                # Switch to Custom OpenAI-compatible API
                win._select_backend("openai_compatible")
                self.assertEqual(win._selected_backend(), "openai_compatible")
                self.assertEqual(win._cfg_base_url.text(), "https://api.openai.com/v1")
                self.assertIn("☁️", win._cfg_privacy_lbl.text())

                # Switch back -> unsaved per-provider edits must be preserved
                win._select_backend("deepseek")
                self.assertEqual(win._cfg_api_key.text(), "key-draft-deepseek-999")
                self.assertEqual(win._current_model(), "deepseek-v4-pro")
                win._select_backend("local_openai")
                self.assertEqual(win._cfg_base_url.text(), "http://127.0.0.1:8000/v1")
                win._select_backend("ollama")
                self.assertEqual(win._current_model(), "qwen3:8b")
            finally:
                win.close()

    def test_save_and_reload_deepseek_config_preserves_unrelated_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = InboxStore(db_path=Path(tmp) / "inbox.db")
            cfg_path = Path(tmp) / "auto_worker.json"
            cfg_path.write_text(
                json.dumps({"backend": "ollama", "quiet_hours_start": 22, "custom_note": "keep-me"}),
                encoding="utf-8",
            )
            win = DesktopMainWindow(store, worker_config_path=cfg_path)
            try:
                win._load_worker_cfg(force=True)
                win._select_backend("deepseek")
                self.assertEqual(win._cfg_base_url.text(), "https://api.deepseek.com")
                win._cfg_api_key.setText("key-live-test-key-42")
                win._on_llm_models_finished(
                    {"ok": True, "models": ["deepseek-flash", "deepseek-v4-pro"], "error": ""})
                win._cfg_model.setCurrentIndex(win._cfg_model.findData("deepseek-v4-pro"))
                self.assertEqual(win._current_model(), "deepseek-v4-pro")
                self.assertEqual(win._cfg_api_key.echoMode(), QLineEdit.EchoMode.Password)
                win._cfg_key_toggle_btn.click()
                self.assertEqual(win._cfg_api_key.echoMode(), QLineEdit.EchoMode.Normal)

                with patch("bridge.desktop_todo_app._check_local_http", return_value=False):
                    win._save_worker_cfg()

                saved = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["backend"], "deepseek")
                self.assertEqual(saved["deepseek_url"], "https://api.deepseek.com")
                self.assertEqual(saved["deepseek_model"], "deepseek-v4-pro")
                self.assertEqual(resolve_llm_settings(saved)["api_key"], "key-live-test-key-42")
                self.assertEqual(saved["api_key"], "")
                self.assertNotIn("api_key_protected", saved)
                if os.name == "nt":
                    self.assertEqual(saved["deepseek_api_key"], "")
                    self.assertTrue(saved["deepseek_api_key_protected"])
                    self.assertNotIn("key-live-test-key-42", cfg_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["custom_note"], "keep-me")
                self.assertEqual(saved["quiet_hours_start"], 22)
            finally:
                win.close()

            win2 = DesktopMainWindow(store, worker_config_path=cfg_path)
            try:
                with patch("bridge.desktop_todo_app._check_local_http", return_value=False):
                    win2._switch_tab(1)
                self.assertEqual(win2._selected_backend(), "deepseek")
                self.assertEqual(win2._cfg_base_url.text(), "https://api.deepseek.com")
                self.assertEqual(win2._current_model(), "")
                self.assertIn("deepseek-v4-pro", win2._cfg_model.placeholderText())
                self.assertEqual(win2._provider_drafts["deepseek"]["model"], "deepseek-v4-pro")
                self.assertEqual(win2._cfg_api_key.text(), "key-live-test-key-42")
                self.assertIn("DeepSeek API (deepseek-v4-pro)", win2._svc_status_lbl.text())
                self.assertIn("已配置密钥", win2._svc_status_lbl.text())
            finally:
                win2.close()

    def test_desktop_presets_are_readable_after_web_switch(self):
        from bridge import auto_todo_worker as worker, engine_setup

        with tempfile.TemporaryDirectory() as tmp, patch("bridge.desktop_todo_app._check_local_http", return_value=False):
            cfg = Path(tmp) / "auto_worker.json"
            self.enterContext(patch.object(worker, "WORKER_CONFIG_PATH", cfg))
            win = DesktopMainWindow(InboxStore(Path(tmp) / "inbox.db"), worker_config_path=cfg)
            try:
                for code in ("deepseek", "zhipu", "dashscope", "siliconflow"):
                    win._load_worker_cfg(force=True)
                    win._select_backend(code)
                    secret = "synthetic-test-" + code
                    win._cfg_api_key.setText(secret)
                    model = str(LLM_PROVIDER_PRESETS[code]["default_model"])
                    win._provider_models[code] = [model]
                    win._populate_model_picker([model], model)
                    win._provider_drafts.setdefault(code, {})["model"] = model
                    win._save_worker_cfg()
                    self.assertEqual(engine_setup._public(worker.read_worker_config())["template_id"], code)
                    engine_setup.configure(dict(backend="rules"))
                    win._load_worker_cfg(force=True)
                    self.assertEqual(win._selected_backend(), "rules")
                    win._select_backend(code)
                    self.assertEqual(win._cfg_api_key.text(), secret)
                    if os.name == "nt":
                        self.assertNotIn("synthetic-test-", cfg.read_text(encoding="utf-8"))
            finally:
                win.close()

    def test_unreadable_desktop_key_cannot_use_environment_or_overwrite_original(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, DEEPSEEK_API_KEY="synthetic-test-env"):
            cfg = Path(tmp) / "auto_worker.json"
            original = json.dumps(dict(backend="deepseek", deepseek_api_key_protected="broken")).encode()
            cfg.write_bytes(original)
            win = DesktopMainWindow(InboxStore(Path(tmp) / "inbox.db"), worker_config_path=cfg)
            try:
                win._load_worker_cfg(force=True)
                self.assertFalse(win._cfg_api_key.text())
                self.assertFalse(win._build_current_llm_settings()["api_key"])
                win._save_worker_cfg()
                win._select_backend("rules")
                win._save_worker_cfg()
                self.assertEqual(cfg.read_bytes(), original)
            finally:
                win.close()

    def test_save_and_reload_local_openai_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = InboxStore(db_path=Path(tmp) / "inbox.db")
            cfg_path = Path(tmp) / "auto_worker.json"
            win = DesktopMainWindow(store, worker_config_path=cfg_path)
            try:
                win._load_worker_cfg(force=True)
                win._select_backend("local_openai")
                win._cfg_base_url.setText("http://127.0.0.1:1234/v1")
                win._cfg_api_key.setText("")
                win._provider_models["local_openai"] = ["qwen3-8b"]
                win._populate_model_picker(["qwen3-8b"], "qwen3-8b")
                win._provider_drafts.setdefault("local_openai", {})["model"] = "qwen3-8b"
                with patch("bridge.desktop_todo_app._check_local_http", return_value=False):
                    win._save_worker_cfg()
            finally:
                win.close()

            win2 = DesktopMainWindow(store, worker_config_path=cfg_path)
            try:
                with patch("bridge.desktop_todo_app._check_local_http", return_value=False):
                    win2._switch_tab(1)
                self.assertEqual(win2._selected_backend(), "local_openai")
                self.assertEqual(win2._cfg_base_url.text(), "http://127.0.0.1:1234/v1")
                self.assertEqual(win2._current_model(), "")
                self.assertEqual(win2._provider_drafts["local_openai"]["model"], "qwen3-8b")
                self.assertIn("本地 OpenAI (qwen3-8b)", win2._svc_status_lbl.text())
            finally:
                win2.close()

    def test_llm_connection_test_and_model_fetch_handlers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = InboxStore(db_path=Path(tmp) / "inbox.db")
            cfg_path = Path(tmp) / "auto_worker.json"
            win = DesktopMainWindow(store, worker_config_path=cfg_path)
            try:
                win._load_worker_cfg(force=True)
                win._select_backend("deepseek")
                win._cfg_api_key.setText("key-mock-key")
                win._on_llm_models_finished(
                    {"ok": True, "models": ["deepseek-flash", "deepseek-v4-pro"], "error": ""})
                win._cfg_model.setCurrentIndex(win._cfg_model.findData("deepseek-flash"))

                fake_res = {
                    "ok": True,
                    "latency_ms": 142,
                    "message": "连接 DeepSeek 官方 API 成功",
                    "models": ["deepseek-flash", "deepseek-v4-pro"],
                }
                with patch("bridge.desktop_todo_app.test_llm_connection", return_value=fake_res):
                    win._start_test_llm()
                    self.assertIsNotNone(win._llm_test_thread)
                    win._llm_test_thread.wait(3000)
                    self.app.processEvents()

                self.assertIn("✅ 连接成功（142ms）", win._cfg_msg.text())
                self.assertGreaterEqual(win._cfg_model.findData("deepseek-v4-pro"), 0)

                win._on_llm_test_finished({"ok": False, "latency_ms": 0, "message": "HTTP 401 无效密钥", "models": []})
                self.assertIn("❌ 连接失败", win._cfg_msg.text())
                self.assertIn("401", win._cfg_msg.text())

                win._on_llm_models_finished({"ok": True, "models": ["model-alpha", "model-beta"], "error": ""})
                self.assertIn("2 个可用模型", win._cfg_msg.text())
                idx = win._cfg_model.findData("model-beta")
                self.assertGreater(idx, 0)
                win._cfg_model.setCurrentIndex(idx)
                self.assertEqual(win._current_model(), "model-beta")
            finally:
                win.close()

    @patch("os.environ", {**os.environ, "WECHAT_BRIDGE_DEFAULT_THEME": ""})
    def test_todo_layout_and_theme_switching(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = InboxStore(db_path=Path(tmp) / "inbox.db")
            ctrl = DesktopTodoController(store=store)
            try:
                win = ctrl.main_window
                flt = ctrl.floating_widget
                win.show()
                flt.show()
                self.app.processEvents()

                # Clean 2-tab Pure-Todo Desktop Studio: Tab 0 = Daily To-Dos, Tab 1 = WeChat Sync & AI
                self.assertEqual(win._stack.currentIndex(), 0)
                self.assertEqual(win._stack.count(), 2)
                self.assertEqual(len(win._nav_btns), 2)
                for b in win._nav_btns:
                    self.assertFalse(b.isHidden())

                self.assertEqual(win.current_theme(), "tju")
                self.assertTrue(win._view_buttons["today"].property("active"))
                self.assertFalse(win._nav_btns[0].property("active"))
                self.assertFalse(win._side_sync_btn.isHidden())
                self.assertEqual(win._theme_combo.count(), 7)
                self.assertEqual(
                    [tid for tid, _ in THEME_OPTIONS],
                    ["tju", "obsidian", "porcelain", "aurora", "warm_paper", "qq_midnight", "wecom-indigo"],
                )

                for tid, _label in THEME_OPTIONS:
                    win.set_theme(tid)
                    self.assertEqual(win.current_theme(), tid)
                    self.assertEqual(win._campus_header.isHidden(), tid != "tju")
                    self.assertEqual(win._brand.isHidden(), tid == "tju")
                    self.assertEqual(flt._wordmark.isHidden(), tid != "tju")
                    if tid == "tju":
                        self.assertFalse(flt._wordmark.pixmap().isNull())
                    self.assertTrue(bool(win.styleSheet()))
                    self.assertEqual(flt.styleSheet(), win.styleSheet())
                    self.assertEqual(ctrl.pill_widget._theme_id, tid)
                win.set_theme("tju")
                flt.resize(flt.minimumWidth(), 620)
                flt.set_zoom(flt.ZOOM_MAX)
                for _ in range(3):
                    self.app.processEvents()
                self.assertIn("0/0", flt._sub_lbl.text())
                self.assertLessEqual(flt._sub_lbl.heightForWidth(flt._sub_lbl.width()), flt._sub_lbl.height())
                win.set_theme("obsidian")
            finally:
                ctrl._watch_timer.stop()
                ctrl._auto_patrol_timer.stop()
                ctrl.floating_widget.close()
                ctrl.main_window.close()
                ctrl.pill_widget.close()

    def test_mode_transitions_bidirectional_sync_and_hygiene(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            store = InboxStore(db_path=tmp_dir / "inbox.db")
            state_file = tmp_dir / "widget_ui_state.json"

            ctrl = DesktopTodoController(store=store)
            try:
                win = ctrl.main_window
                flt = ctrl.floating_widget
                pill = ctrl.pill_widget

                # Mode transitions: desktop -> floating -> edge_pill -> floating -> desktop
                ctrl.show_main()
                self.assertTrue(win.isVisible())
                self.assertFalse(pill.isVisible())

                ctrl.show_floating()
                self.assertTrue(flt.isVisible())
                self.assertTrue(bool(flt.windowFlags() & Qt.WindowType.WindowStaysOnTopHint))

                ctrl.show_pill()
                self.assertTrue(pill.isVisible())
                self.assertFalse(flt.isVisible())
                self.assertTrue(bool(pill.windowFlags() & Qt.WindowType.WindowStaysOnTopHint))

                ctrl.show_floating()
                self.assertTrue(flt.isVisible())
                self.assertFalse(pill.isVisible())

                ctrl.show_main()
                self.assertTrue(win.isVisible())

                # Persist theme + zoom + size together without clobbering theme
                win.set_theme("porcelain")
                if flt.focus_mode:
                    flt.toggle_focus()
                flt.resize(520, 720)
                flt.set_zoom(1.1)
                saved = json.loads(state_file.read_text(encoding="utf-8"))
                self.assertEqual(saved["theme"], "porcelain")
                self.assertEqual(saved["width"], 520)
                self.assertEqual(saved["height"], 720)
                self.assertAlmostEqual(saved["zoom"], 1.1, places=2)

                # Bidirectional live sync: add in DesktopMainWindow -> visible in FloatingMiniWidget
                win._m_title.setText("主窗新增实验报告任务")
                win._m_deadline.setText("明天 20:00")
                win._m_prio.setCurrentText("高优")
                win._add_task()
                self.app.processEvents()
                flt_cards = [
                    flt._list_lay.itemAt(i).widget()
                    for i in range(flt._list_lay.count() - 1)
                    if isinstance(flt._list_lay.itemAt(i).widget(), TaskCardWidget)
                ]
                self.assertEqual([c.task.title for c in flt_cards], ["主窗新增实验报告任务"])

                # Add in FloatingMiniWidget -> visible in DesktopMainWindow
                flt._add_input.setText("浮窗新增复习计划")
                flt._add_task()
                self.app.processEvents()
                self.assertEqual(win._kpi_todo_val.text(), "2")
                self.assertIn("2", pill._label.text())

                # Check off first task in FloatingMiniWidget -> moves below pending & updates progress %
                flt._set_filter("all")
                win._set_filter("all")
                first_id = store.list_tasks(include_done=False)[0].id
                flt._on_toggle(first_id, True)
                self.app.processEvents()
                self.assertEqual(win._kpi_todo_val.text(), "1")
                self.assertEqual(win._kpi_done_val.text(), "1")
                self.assertEqual(win._kpi_ratio_lbl.text(), "1 / 2")
                self.assertIn("1/2", flt._sub_lbl.text())

                ordered_flt = [
                    flt._list_lay.itemAt(i).widget().task
                    for i in range(flt._list_lay.count() - 1)
                    if isinstance(flt._list_lay.itemAt(i).widget(), TaskCardWidget)
                ]
                self.assertEqual([t.status for t in ordered_flt], ["todo", "done"])

                # Uncheck, filters, search, sort, clear completed, zero horizontal clipping
                flt._on_toggle(first_id, False)
                self.assertEqual(win._kpi_todo_val.text(), "2")
                flt._on_toggle(first_id, True)
                for key, expected_n in (("todo", 1), ("high", 0), ("done", 1), ("all", 2)):
                    flt._set_filter(key)
                    cnt = sum(
                        1
                        for i in range(flt._list_lay.count() - 1)
                        if isinstance(flt._list_lay.itemAt(i).widget(), TaskCardWidget)
                    )
                    self.assertEqual(cnt, expected_n)

                win._m_search.setText("复习计划")
                win.refresh_view()
                self.assertEqual(
                    sum(
                        1
                        for i in range(win._m_list_lay.count() - 1)
                        if isinstance(win._m_list_lay.itemAt(i).widget(), TaskCardWidget)
                    ),
                    1,
                )
                win._m_search.setText("")
                win._m_sort.setCurrentIndex(1)
                win._m_sort.setCurrentIndex(0)

                for w_px in (380, 480):
                    flt._set_filter("all")
                    flt.resize(w_px, 660)
                    flt.refresh_view()
                    self.app.processEvents()
                    vp = flt._scroll.viewport().width()
                    for i in range(flt._list_lay.count() - 1):
                        card = flt._list_lay.itemAt(i).widget()
                        if isinstance(card, TaskCardWidget):
                            self.assertLessEqual(card.minimumSizeHint().width(), vp)

                flt._clear_done()
                self.assertEqual(win._kpi_done_val.text(), "0")
                self.assertEqual(len(store.list_tasks(include_done=True)), 1)

                # Tray menu check (if tray available): only core Pure-Todo actions exist
                if ctrl.tray is not None and ctrl.tray.contextMenu() is not None:
                    tray_texts = [a.text() for a in ctrl.tray.contextMenu().actions() if a.text()]
                    self.assertEqual(len(tray_texts), 7)
                    self.assertTrue(any("同步微信" in txt for txt in tray_texts))
            finally:
                ctrl._watch_timer.stop()
                ctrl._auto_patrol_timer.stop()
                ctrl.floating_widget.close()
                ctrl.main_window.close()
                ctrl.pill_widget.close()

            # Fresh controller must restore saved theme, size & zoom
            ctrl2 = DesktopTodoController(store=store)
            try:
                self.assertEqual(ctrl2.main_window.current_theme(), "porcelain")
                self.assertEqual(ctrl2.floating_widget._theme_id, "porcelain")
                self.assertEqual(ctrl2.pill_widget._theme_id, "porcelain")
                self.assertEqual(ctrl2.floating_widget.width(), 520)
                self.assertAlmostEqual(ctrl2.floating_widget.get_zoom(), 1.1, places=2)
            finally:
                ctrl2._watch_timer.stop()
                ctrl2._auto_patrol_timer.stop()
                ctrl2.floating_widget.close()
                ctrl2.main_window.close()
                ctrl2.pill_widget.close()

    def test_real_local_http_mock_llm_e2e_and_diagnostics(self) -> None:
        import socket
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        from bridge.auto_todo_worker import run_single_cycle
        from bridge.llm_client import chat_json_completion, list_available_models, test_llm_connection

        state = {"mode": "ok", "hits": 0}

        class MockLLMHandler(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: object) -> None:
                return

            def _send(self, code: int, payload: dict) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                state["hits"] += 1
                if self.path.endswith("/models"):
                    if state["mode"] == "401":
                        self._send(401, {"error": {"message": "invalid api key"}})
                        return
                    self._send(200, {"data": [{"id": "deepseek-flash"}, {"id": "deepseek-v4-pro"}]})
                    return
                self._send(404, {"error": {"message": "not found"}})

            def do_POST(self) -> None:
                state["hits"] += 1
                length = int(self.headers.get("Content-Length", "0"))
                _body = self.rfile.read(length) if length else b"{}"
                mode = state["mode"]
                if mode == "401":
                    self._send(401, {"error": {"message": "Incorrect API key"}})
                    return
                if mode == "402":
                    self._send(402, {"error": {"message": "Insufficient Balance"}})
                    return
                if mode == "404":
                    self._send(404, {"error": {"message": "Model not found"}})
                    return
                content = (
                    '<think>分析群消息：班长要求明晚19点提交信号实验报告</think>'
                    '{"tasks":[{"title":"提交信号与系统实验报告","detail":"教学平台提交PDF",'
                    '"deadline":"明天 19:00","priority":"high"}]}'
                )
                self._send(
                    200,
                    {"id": "chatcmpl-mock", "choices": [{"message": {"role": "assistant", "content": content}}]},
                )

        srv = ThreadingHTTPServer(("127.0.0.1", 0), MockLLMHandler)
        port = srv.server_address[1]
        t_srv = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        t_srv.start()
        base_url = f"http://127.0.0.1:{port}/v1"

        try:
            settings = {
                "backend": "openai_compatible",
                "api_base_url": base_url,
                "api_model": "deepseek-flash",
                "api_key": "key-secret-do-not-leak-9876",
            }
            # 1. GET /v1/models
            m_res = list_available_models(settings, timeout_sec=5.0)
            self.assertTrue(m_res["ok"])
            self.assertEqual(m_res["models"], ["deepseek-flash", "deepseek-v4-pro"])
            self.assertGreaterEqual(state["hits"], 1)

            # 2. test_llm_connection() + chat_json_completion() with <think> strip
            c_res = test_llm_connection(settings, timeout_sec=5.0)
            self.assertTrue(c_res["ok"])
            j_res = chat_json_completion(settings, "sys", "usr")
            self.assertEqual(len(j_res.get("tasks", [])), 1)
            self.assertEqual(j_res["tasks"][0]["title"], "提交信号与系统实验报告")

            # 3. Full AutoTodoWorker run_single_cycle saving into isolated temp SQLite DB
            with tempfile.TemporaryDirectory() as tmp:
                tmp_dir = Path(tmp)
                store = InboxStore(db_path=tmp_dir / "e2e_inbox.db")
                wm = tmp_dir / "wm.json"
                pending = tmp_dir / "pending.json"
                pending.write_text(json.dumps({"999@chatroom": 2000}), encoding="utf-8")
                fake_pull = {
                    "ok": True,
                    "sessions_checked": 1,
                    "sessions_with_new": 1,
                    "total_new_messages": 1,
                    "existing_tasks": [],
                    "new_conversations": [
                        {
                            "talker": "999@chatroom",
                            "name": "课程实验通知群",
                            "is_group": True,
                            "messages": [{"t": "18:30", "sender": "班长", "text": "@所有人 明晚19点前提交信号与系统实验报告"}],
                        }
                    ],
                }
                with patch("bridge.auto_todo_worker._is_wechat_cli_fresh", return_value=(True, True)), patch(
                    "bridge.auto_todo_worker.pull_new_messages_for_review", return_value=fake_pull
                ):
                    cyc = run_single_cycle(settings, store=store, watermarks_path=wm, pending_path=pending)
                self.assertTrue(cyc["ok"])
                self.assertEqual(cyc["added_count"], 1)
                saved_tasks = store.list_tasks(include_done=True)
                self.assertEqual(len(saved_tasks), 1)
                self.assertEqual(saved_tasks[0].title, "提交信号与系统实验报告")

                # 4. GUI save + reload + zero plaintext API key in status bar
                cfg_path = tmp_dir / "auto_worker.json"
                win = DesktopMainWindow(store, worker_config_path=cfg_path)
                try:
                    win._load_worker_cfg(force=True)
                    win._select_backend("openai_compatible")
                    win._cfg_base_url.setText(base_url)
                    win._cfg_api_key.setText("key-secret-do-not-leak-9876")
                    win._on_llm_models_finished(
                        {"ok": True, "models": ["deepseek-flash", "deepseek-v4-pro"], "error": ""})
                    win._cfg_model.setCurrentIndex(win._cfg_model.findData("deepseek-flash"))
                    self.assertEqual(win._cfg_api_key.echoMode(), QLineEdit.EchoMode.Password)
                    win._cfg_key_toggle_btn.click()
                    self.assertEqual(win._cfg_api_key.echoMode(), QLineEdit.EchoMode.Normal)
                    win._cfg_key_toggle_btn.click()
                    self.assertEqual(win._cfg_api_key.echoMode(), QLineEdit.EchoMode.Password)
                    with patch("bridge.desktop_todo_app._check_local_http", return_value=False):
                        win._save_worker_cfg()
                    self.assertNotIn("key-secret-do-not-leak-9876", win._svc_status_lbl.text())
                    self.assertNotIn("key-secret-do-not-leak-9876", win._cfg_msg.text())
                finally:
                    win.close()

            # 5. Error diagnostics: 401, 402, 404, connection refused
            for code, expected_kw in (("401", "401"), ("402", "余额"), ("404", "模型")):
                state["mode"] = code
                err_res = test_llm_connection(settings, timeout_sec=5.0)
                self.assertFalse(err_res["ok"])
                self.assertIn(expected_kw, err_res["message"])

            # Find an unused local port for connection-refused test
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                dead_port = s.getsockname()[1]
            dead_res = test_llm_connection(
                {**settings, "api_base_url": f"http://127.0.0.1:{dead_port}/v1"},
                timeout_sec=2.0,
            )
            self.assertFalse(dead_res["ok"])
            self.assertTrue(any(k in dead_res["message"] for k in ("无法连接", "连接", "失败")))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_v3_hybrid_and_wechat_profiles_and_platform_filtering(self) -> None:
        from bridge.desktop_todo_app import DesktopAppController

        self.assertIs(DesktopAppController, DesktopTodoController)

        with tempfile.TemporaryDirectory() as tmp:
            store = InboxStore(db_path=Path(tmp) / "inbox.db")
            store.add_task(
                title="提交线性代数第五章作业",
                detail="学委群通知周四晚8点前交PDF",
                deadline="明天 20:00",
                priority="high",
                source_title="线代课程通知群",
                source_platform="wechat",
            )
            store.add_task(
                title="填写暑期社会实践申报表",
                detail="QQ 班级群文件已上传模板",
                deadline="后天 18:00",
                priority="normal",
                source_title="QQ · 自动化2605班群",
                source_platform="qq",
            )
            store.add_task(
                title="周五前提交接口联调文档",
                detail="企微项目评审群通知",
                deadline="本周五 18:00",
                priority="high",
                source_title="企微 · 项目评审群",
                source_platform="wecom",
            )
            store.add_task(
                title="去图书馆借阅控制系统教材",
                deadline="本周五",
                priority="normal",
                source_title="手动新建",
                source_platform="manual",
            )

            # Hybrid 3-in-1 profile check
            ctrl = DesktopAppController(store=store, app_mode="hybrid")
            try:
                win = ctrl.main_window
                flt = ctrl.floating_widget
                pill = ctrl.pill_widget

                self.assertIn("微信 + QQ + 企微 待办工作台", win.windowTitle())
                self.assertEqual(flt._title_lbl.text(), "微信 + QQ + 企微 待办")
                self.assertIn("微信+QQ+企微 · 4", pill._label.text())
                self.assertGreaterEqual(win.minimumWidth(), 1090)
                self.assertGreaterEqual(win.minimumHeight(), 660)
                if flt.focus_mode:
                    flt.toggle_focus()
                self.assertGreaterEqual(flt.minimumWidth(), 430)

                win.resize(win.minimumWidth(), win.minimumHeight())
                flt.resize(flt.minimumWidth(), 620)
                win.show()
                flt.show()
                self.app.processEvents()

                self.assertEqual(win._filter, "today")
                win._set_filter("todo")
                # Source platform pill counts
                self.assertEqual(win._m_platform_btns["all"].text(), "全部 (4)")
                self.assertEqual(win._m_platform_btns["wechat"].text(), "微信 (1)")
                self.assertEqual(win._m_platform_btns["qq"].text(), "QQ (1)")
                self.assertEqual(win._m_platform_btns["wecom"].text(), "企微 (1)")
                self.assertEqual(win._m_platform_btns["manual"].text(), "手动 (1)")
                self.assertEqual(flt._platform_btns["qq"].text(), "QQ (1)")
                self.assertEqual(flt._platform_btns["wecom"].text(), "企微 (1)")

                # Filter each platform cleanly in both MainWindow and FloatingMiniWidget
                for plat, expected_badge in (
                    ("wechat", "微信 · 线代"),
                    ("qq", "QQ · 自动化"),
                    ("wecom", "企微 · 项目评审群"),
                    ("manual", "手动"),
                ):
                    win._set_platform_filter(plat)
                    flt._set_platform_filter(plat)
                    self.app.processEvents()

                    m_cards = [
                        win._m_list_lay.itemAt(i).widget()
                        for i in range(win._m_list_lay.count() - 1)
                        if isinstance(win._m_list_lay.itemAt(i).widget(), TaskCardWidget)
                    ]
                    f_cards = [
                        flt._list_lay.itemAt(i).widget()
                        for i in range(flt._list_lay.count() - 1)
                        if isinstance(flt._list_lay.itemAt(i).widget(), TaskCardWidget)
                    ]
                    self.assertEqual(len(m_cards), 1)
                    self.assertEqual(len(f_cards), 1)
                    self.assertEqual(m_cards[0].source_platform, plat)
                    self.assertIn(expected_badge, m_cards[0]._source_badge_lbl.text())
                    self.assertIn(expected_badge, f_cards[0]._source_badge_lbl.text())

                # Reset to all & check zero horizontal overlap on all 5 platform filter buttons & cards
                win._set_platform_filter("all")
                flt._set_platform_filter("all")
                self.app.processEvents()

                for btn_map in (win._m_platform_btns, flt._platform_btns):
                    ordered = [btn_map[k].geometry() for k in ("all", "wechat", "qq", "wecom", "manual")]
                    for a, b in zip(ordered, ordered[1:]):
                        self.assertLessEqual(a.right(), b.left(), f"Platform filter buttons overlap: {a} vs {b}")

                flt_vp = flt._scroll.viewport().width()
                for i in range(flt._list_lay.count() - 1):
                    w = flt._list_lay.itemAt(i).widget()
                    if isinstance(w, TaskCardWidget):
                        self.assertLessEqual(w.minimumSizeHint().width(), flt_vp)

                # Test 5th skin qq_midnight and 6th skin wecom-indigo across all 3 views
                for skin_id in ("qq_midnight", "wecom-indigo"):
                    win.set_theme(skin_id)
                    self.assertEqual(win.current_theme(), skin_id)
                    self.assertEqual(flt._theme_id, skin_id)
                    self.assertEqual(pill._theme_id, skin_id)
            finally:
                ctrl._watch_timer.stop()
                ctrl._auto_patrol_timer.stop()
                ctrl.floating_widget.close()
                ctrl.main_window.close()
                ctrl.pill_widget.close()

            # Classic wechat profile check
            ctrl_wx = DesktopTodoController(store=store, app_mode="wechat")
            try:
                self.assertEqual(ctrl_wx.main_window.windowTitle(), "微信实时待办 · 桌面工作台")
                self.assertEqual(ctrl_wx.floating_widget._title_lbl.text(), "微信实时待办")
                self.assertIn("微信待办 · 4", ctrl_wx.pill_widget._label.text())
            finally:
                ctrl_wx._watch_timer.stop()
                ctrl_wx._auto_patrol_timer.stop()
                ctrl_wx.floating_widget.close()
                ctrl_wx.main_window.close()
                ctrl_wx.pill_widget.close()

            # Standalone WeCom profile check (defaults to 6th skin wecom-indigo + paste ingest)
            with tempfile.TemporaryDirectory() as tmp_wc:
                wc_store = InboxStore(db_path=Path(tmp_wc) / "wecom_only.db")
                ctrl_wc = DesktopTodoController(store=wc_store, app_mode="wecom")
                try:
                    self.assertIn("企业微信实时待办", ctrl_wc.main_window.windowTitle())
                    self.assertEqual(ctrl_wc.floating_widget._title_lbl.text(), "企业微信实时待办")
                    self.assertEqual(ctrl_wc.main_window.current_theme(), "wecom-indigo")
                    self.assertEqual(ctrl_wc.floating_widget._theme_id, "wecom-indigo")
                    self.assertEqual(ctrl_wc.pill_widget._theme_id, "wecom-indigo")

                    paste_res = ctrl_wc.main_window.ingest_wecom_pasted_text(
                        "周总监 2026-12-06 09:30:00\n紧急：今天 18:00 前提交版本发布检查表",
                        chat_name="产品研发组",
                        use_llm=False,
                    )
                    self.assertTrue(paste_res["ok"])
                    self.assertGreaterEqual(paste_res["added_count"], 1)
                    ctrl_wc.main_window._set_filter("todo")
                    self.assertEqual(ctrl_wc.main_window._m_platform_btns["wecom"].text(), "企微 (1)")
                    self.assertIn("企微待办 · 1", ctrl_wc.pill_widget._label.text())
                finally:
                    ctrl_wc._watch_timer.stop()
                    ctrl_wc._auto_patrol_timer.stop()
                    ctrl_wc.floating_widget.close()
                    ctrl_wc.main_window.close()
                    ctrl_wc.pill_widget.close()

    def test_v3_qq_dual_source_config_persistence_detect_test_and_import(self) -> None:
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            store = InboxStore(db_path=tmp_dir / "inbox.db")
            hcfg_path = tmp_dir / "hybrid_sources.json"
            wcfg_path = tmp_dir / "auto_worker.json"

            win = DesktopMainWindow(
                store,
                worker_config_path=wcfg_path,
                hybrid_config_path=hcfg_path,
                app_mode="hybrid",
            )
            try:
                win._switch_tab(1)
                self.assertEqual(win._qq_db_key.echoMode(), QLineEdit.EchoMode.Password)
                win._qq_key_toggle_btn.click()
                self.assertEqual(win._qq_db_key.echoMode(), QLineEdit.EchoMode.Normal)
                win._qq_key_toggle_btn.click()
                self.assertEqual(win._qq_db_key.echoMode(), QLineEdit.EchoMode.Password)

                # Mock detect_qq_nt_dbs
                fake_dbs = [{"path": str(tmp_dir / "nt_msg_plain.db"), "uin": "10086", "size_bytes": 2048000, "is_plaintext": True}]
                with patch("qq_todo.config.detect_qq_nt_dbs", return_value=fake_dbs):
                    win._on_detect_qq_dbs()
                self.assertEqual(win._qq_db_path.text(), str(tmp_dir / "nt_msg_plain.db"))
                self.assertIn("10086", win._qq_cfg_msg.text())

                # Persist QQ source settings
                idx_ob = win._qq_mode_combo.findData("onebot")
                win._qq_mode_combo.setCurrentIndex(idx_ob)
                win._qq_db_key.setText("mock-qq-key-123")
                win._qq_onebot_url.setText("http://127.0.0.1:3099")
                win._qq_onebot_token.setText("mock-ob-tok")
                win._save_hybrid_cfg()

                saved = json.loads(hcfg_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["qq_source_mode"], "onebot")
                self.assertEqual(saved["qq_db_key"], "mock-qq-key-123")
                self.assertEqual(saved["qq_onebot_url"], "http://127.0.0.1:3099")
                self.assertEqual(saved["qq_onebot_token"], "mock-ob-tok")

                # Mock test_qq_source on QThread
                with patch("bridge.desktop_todo_app.test_qq_source", return_value={"ok": True, "source_mode": "onebot", "message": "OneBot 就绪"}):
                    win._start_test_qq_source()
                    self.assertIsNotNone(win._qq_test_thread)
                    win._qq_test_thread.wait(3000)
                    self.app.processEvents()
                self.assertIn("连接正常", win._qq_cfg_msg.text())

                # Import legacy standalone qq_todo SQLite DB
                legacy_qq = tmp_dir / "legacy_qq.db"
                conn = sqlite3.connect(str(legacy_qq))
                conn.execute(
                    "CREATE TABLE tasks (id INTEGER PRIMARY KEY, title TEXT, detail TEXT, priority TEXT, due_text TEXT, source_type TEXT, source_chat TEXT, status TEXT)"
                )
                conn.execute(
                    "INSERT INTO tasks VALUES (1, '旧QQ库实验数据整理', '附表格截图', 'high', '周五', 'qq_local_db', '实验室通知群', 'pending')"
                )
                conn.commit()
                conn.close()

                imported = win.import_qq_store(legacy_qq)
                self.assertEqual(imported, 1)
                qq_tasks = store.list_tasks(source_platform="qq")
                self.assertEqual(len(qq_tasks), 1)
                self.assertEqual(qq_tasks[0].title, "旧QQ库实验数据整理")
            finally:
                win.close()

            # Reload persisted hybrid config
            win2 = DesktopMainWindow(store, worker_config_path=wcfg_path, hybrid_config_path=hcfg_path)
            try:
                self.assertEqual(win2._qq_mode_combo.currentData(), "onebot")
                self.assertEqual(win2._qq_onebot_url.text(), "http://127.0.0.1:3099")
                self.assertEqual(win2._qq_db_key.text(), "mock-qq-key-123")
            finally:
                win2.close()

    def test_v3_github_updater_card_banner_and_offline_guard(self) -> None:
        from bridge.desktop_todo_app import _is_update_check_suppressed

        self.assertTrue(_is_update_check_suppressed())

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            store = InboxStore(db_path=tmp_dir / "inbox.db")
            win = DesktopMainWindow(store, hybrid_config_path=tmp_dir / "hybrid_sources.json")
            try:
                win.show()
                self.app.processEvents()
                self.assertFalse(win._update_banner.isVisible())
                self.assertFalse(win._upd_apply_btn.isEnabled())

                fake_upd = {
                    "ok": True,
                    "has_update": True,
                    "current_version": "3.0.0",
                    "latest_version": "3.1.0",
                    "release_title": "v3.1.0 双源优化版",
                    "release_notes": "- 提升 QQ 群同步速度\n- 优化皮肤对比度",
                    "release_url": "https://github.com/BACKt2049/course-workbench/releases/tag/v3.1.0",
                    "zip_url": "http://127.0.0.1/fake.zip",
                    "install_mode": "zip",
                }
                with patch("bridge.desktop_todo_app.check_for_updates", return_value=fake_upd):
                    win.start_check_updates(silent=False)
                    self.assertIsNotNone(win._update_check_thread)
                    win._update_check_thread.wait(3000)
                    self.app.processEvents()

                self.assertTrue(win._update_banner.isVisible())
                self.assertIn("v3.1.0", win._update_banner_lbl.text())
                self.assertTrue(win._upd_apply_btn.isEnabled())
                self.assertFalse(win._upd_notes_lbl.isHidden())
                with patch("bridge.desktop_todo_app._check_local_http", return_value=False):
                    win._switch_tab(1)
                self.app.processEvents()
                self.assertTrue(win._upd_notes_lbl.isVisible())
                self.assertIn("QQ 群同步速度", win._upd_notes_lbl.text())

                fake_apply = {
                    "ok": True,
                    "mode": "zip",
                    "updated_files_count": 4,
                    "skipped_protected_count": 2,
                    "message": "ZIP 覆盖更新完成：更新 4 个文件。",
                }
                with patch("bridge.desktop_todo_app.apply_update", return_value=fake_apply):
                    win.start_apply_update()
                    self.assertIsNotNone(win._update_apply_thread)
                    win._update_apply_thread.wait(3000)
                    self.app.processEvents()

                self.assertFalse(win._update_banner.isVisible())
                self.assertFalse(win._upd_apply_btn.isEnabled())
                self.assertIn("更新完成", win._upd_status_lbl.text())
            finally:
                win.close()

        # Standalone qq_todo desktop updater smoke check
        from qq_todo.desktop_todo_app import DesktopMainWindow as QQDesktopMainWindow
        from qq_todo.storage import TodoStore

        with tempfile.TemporaryDirectory() as tmp:
            qstore = TodoStore(db_path=Path(tmp) / "qq.db")
            qwin = QQDesktopMainWindow(qstore, state_path=Path(tmp) / "ui.json")
            try:
                self.assertTrue(hasattr(qwin, "_upd_check_btn"))
                self.assertFalse(qwin._upd_apply_btn.isEnabled())
                qwin._on_update_check_finished(
                    {"ok": True, "has_update": True, "current_version": "3.0.0", "latest_version": "3.2.0"}
                )
                self.assertTrue(qwin._upd_apply_btn.isEnabled())
                self.assertIn("v3.2.0", qwin._upd_status_lbl.text())
            finally:
                qwin.close()

    def test_v3_layout_regression_guards_across_themes_banner_and_tab2(self) -> None:
        from PySide6.QtWidgets import QComboBox, QLabel, QSizePolicy, QSpinBox

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            store = InboxStore(db_path=tmp_dir / "layout_guard.db")
            for idx in range(5):
                store.add_task(
                    title=f"课程实验待办 #{idx + 1}：按时提交报告并附源码",
                    detail="群公告提醒截止前上传教学平台，逾期无法补交。",
                    deadline="明天 20:00",
                    priority="high" if idx < 2 else "normal",
                    source_title="自动控制课程群" if idx % 2 == 0 else "QQ · 机器人创新实验室",
                    source_platform="wechat" if idx % 2 == 0 else "qq",
                )
            done_task, _ = store.add_task(
                title="完成英语四级模拟卷听力复盘",
                detail="已整理错词清单并归档。",
                deadline="",
                priority="low",
                source_title="手动新建",
                source_platform="manual",
            )
            store.toggle_task(done_task.id, True)

            ctrl = DesktopTodoController(
                store=store,
                app_mode="hybrid",
                worker_config_path=tmp_dir / "auto_worker.json",
                hybrid_config_path=tmp_dir / "hybrid_sources.json",
            )
            try:
                win = ctrl.main_window
                flt = ctrl.floating_widget

                # Progress ring must display real percentage immediately on first load (1 / 6 => 17%)
                self.assertEqual(round(win._main_ring._pct), round(100 * 1 / 6))
                self.assertEqual(round(flt._ring._pct), round(100 * 1 / 6))

                win.resize(1180, 760)
                win._switch_tab(0)
                win._set_filter("all")
                win._on_update_check_finished(
                    {
                        "ok": True,
                        "has_update": True,
                        "current_version": "3.0.0",
                        "latest_version": "3.1.0",
                        "release_title": "v3.1.0 双源同步增强版",
                        "release_notes": "- 提升双源同步速度\n- 强化布局稳定性",
                        "release_url": "https://github.com/BACKt2049/course-workbench/releases/tag/v3.1.0",
                    },
                    silent=False,
                )
                win.show()
                self.app.processEvents()
                self.assertTrue(win._update_banner.isVisible())

                for theme_id in ("tju", "obsidian", "porcelain", "qq_midnight", "wecom-indigo"):
                    win.set_theme(theme_id)
                    for _ in range(2):
                        self.app.processEvents()
                    self.assertEqual(round(win._main_ring._pct), 17, f"Ring mismatch in {theme_id}")
                    cards = [
                        win._m_list_lay.itemAt(i).widget()
                        for i in range(win._m_list_lay.count() - 1)
                        if isinstance(win._m_list_lay.itemAt(i).widget(), TaskCardWidget)
                    ]
                    self.assertEqual(len(cards), 6)
                    for card in cards:
                        self.assertGreaterEqual(
                            card.height(),
                            80,
                            f"TaskCard squashed in {theme_id}: height={card.height()}",
                        )
                        badge_labels = [
                            lbl
                            for lbl in card.findChildren(QLabel)
                            if lbl.sizePolicy().verticalPolicy() == QSizePolicy.Policy.Fixed
                        ]
                        self.assertGreaterEqual(len(badge_labels), 1)
                        for blbl in badge_labels:
                            self.assertGreaterEqual(
                                blbl.height(),
                                20,
                                f"Badge squashed in {theme_id}: text={blbl.text()!r}, height={blbl.height()}",
                            )

                # Tab 2 Card 1 input widgets must never clip vertically even with top update banner visible
                win.resize(1180, 960)
                with patch("bridge.desktop_todo_app._check_local_http", return_value=True):
                    win._switch_tab(1)
                for _ in range(2):
                    self.app.processEvents()

                card1_inputs = (
                    win._cfg_backend,
                    win._cfg_interval,
                    win._cfg_base_url,
                    win._cfg_model,
                    win._cfg_api_key,
                )
                for widget in card1_inputs:
                    self.assertIsInstance(widget, (QComboBox, QLineEdit, QSpinBox))
                    self.assertGreaterEqual(
                        widget.height(),
                        30,
                        f"Tab 2 Card 1 input clipped: {type(widget).__name__} height={widget.height()}",
                    )
                self.assertGreaterEqual(win._cfg_privacy_lbl.height(), 34)
            finally:
                ctrl._watch_timer.stop()
                ctrl._auto_patrol_timer.stop()
                ctrl.floating_widget.close()
                ctrl.main_window.close()
                ctrl.pill_widget.close()


class TaskCategoryUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def test_native_task_category_controls_and_manager(self):
        from PySide6.QtCore import Signal
        from PySide6.QtWidgets import QWidget

        from bridge import task_categories
        from bridge.task_details import CategoryManagerDialog, TaskDialog

        with tempfile.TemporaryDirectory() as tmp:
            store = InboxStore(Path(tmp) / "inbox.db")
            store.service.create(title="分类测试")
            with store.service.transaction() as db:
                root = task_categories.save_category(db, None, 0, {"name": "课程学习"})
                child = task_categories.save_category(
                    db, None, 0, {"name": "高等数学", "parent_id": root["category_id"]}
                )
            task = store.service.create(title="高数作业")[0]

            class Parent(QWidget):
                data_changed = Signal()

            parent = Parent()
            parent.store = store
            dialog = TaskDialog(parent, task.id)
            dialog.category_parent.setCurrentIndex(dialog.category_parent.findData(root["category_id"]))
            self.assertTrue(dialog.category_child.isEnabled())
            dialog.category_child.setCurrentIndex(dialog.category_child.findData(child["category_id"]))
            dialog.pin.setChecked(True)
            dialog.save()
            saved = store.service.get(task.id)
            self.assertEqual(saved.category_id, child["category_id"])
            self.assertEqual(saved.category_source, "human")
            self.assertEqual(saved.pinned, 1)

            manager = CategoryManagerDialog(parent, store)
            self.assertGreaterEqual(manager.list_lay.count(), 2)
            self.assertTrue(manager.button_ai.isEnabled())
            manager.close()
            dialog.close()
            parent.close()
            self.app.processEvents()

    def test_floating_category_filter_and_ai_new_suggestion_adoption(self):
        from PySide6.QtCore import Signal
        from PySide6.QtWidgets import QLabel, QWidget

        from bridge.task_details import CategoryManagerDialog

        with tempfile.TemporaryDirectory() as tmp:
            store = InboxStore(Path(tmp) / "inbox.db")
            task, _ = store.service.create(title="数学建模竞赛准备", source_platform="wechat")
            with store.service.transaction() as db:
                current = store.service.get(task.id, db)
                store.service.update(db, current, "ai", "classify", {
                    "category_id": "", "category_source": "", "category_confidence": 0.8,
                    "category_suggestion_id": "", "category_suggestion_parent": "科研竞赛",
                    "category_suggestion_child": "数学建模", "category_needs_review": 1,
                })
            state_file = Path(tmp) / "widget.json"
            state_file.write_text(json.dumps({"mode": "list", "width": 680, "height": 860}), encoding="utf-8")
            floating = FloatingMiniWidget(store, state_path=state_file)
            try:
                self.assertIsNotNone(floating._category_filter)
                self.assertIsNotNone(floating._category_manage_btn)
                floating._filter = "todo"
                floating.refresh_view()
                self.app.processEvents()
                labels = [label.text() for label in floating.findChildren(QLabel)]
                self.assertTrue(any("AI 建议 · 科研竞赛 / 数学建模" in text for text in labels))
                self.assertTrue(any("AI 待确认" in text for text in labels))
                item_texts = [floating._category_filter.itemText(i) for i in range(floating._category_filter.count())]
                self.assertEqual(item_texts[:2], ["全部分类", "未分类"])

                class Parent(QWidget):
                    data_changed = Signal()

                parent = Parent()
                parent.store = store
                manager = CategoryManagerDialog(parent, store)
                try:
                    self.assertEqual(len(manager._pending()), 1)
                    manager._adopt(task.task_uuid)
                    adopted = store.service.get(task.id)
                    self.assertEqual(adopted.category_source, "human")
                    self.assertEqual(adopted.category_suggestion_parent, "")
                    self.assertEqual(adopted.category_suggestion_child, "")
                    self.assertFalse(adopted.category_needs_review)
                finally:
                    manager.close()
                    parent.close()
                floating.refresh_view()
                self.app.processEvents()
                item_texts = [floating._category_filter.itemText(i) for i in range(floating._category_filter.count())]
                self.assertIn("科研竞赛", item_texts)
                self.assertTrue(any("数学建模" in text for text in item_texts))
            finally:
                floating.close()
                self.app.processEvents()

    def test_native_task_dialog_adopts_ai_new_category_suggestion(self):
        from PySide6.QtCore import Signal
        from PySide6.QtWidgets import QWidget

        from bridge.task_details import TaskDialog

        with tempfile.TemporaryDirectory() as tmp:
            store = InboxStore(Path(tmp) / "inbox.db")
            task, _ = store.service.create(title="数学建模竞赛", source_platform="wechat")
            with store.service.transaction() as db:
                current = store.service.get(task.id, db)
                store.service.update(db, current, "ai", "classify", {
                    "category_id": "", "category_source": "", "category_confidence": 0.8,
                    "category_suggestion_id": "", "category_suggestion_parent": "科研竞赛",
                    "category_suggestion_child": "数学建模", "category_needs_review": 1,
                })

            class Parent(QWidget):
                data_changed = Signal()

            parent = Parent()
            parent.store = store
            dialog = TaskDialog(parent, task.id)
            try:
                self.assertFalse(dialog.category_use.isHidden())
                self.assertEqual(dialog.category_use.text(), "采用建议并创建分类")
                dialog.category_use.click()
                adopted = store.service.get(task.id)
                self.assertEqual(adopted.category_source, "human")
                self.assertEqual(adopted.category_suggestion_parent, "")
                self.assertFalse(adopted.category_needs_review)
                self.assertEqual(dialog.category_note.text(), "人工分类，已锁定；内置 AI 不会覆盖。")
                with store._connect() as db:
                    names = {row["name"] for row in db.execute("SELECT name FROM task_categories")}
                self.assertEqual(names, {"科研竞赛", "数学建模"})
            finally:
                dialog.close()
                parent.close()
                self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
