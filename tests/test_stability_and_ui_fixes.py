"""Synthetic loopback, state transition and Qt offscreen regressions."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from email.message import Message
import json
import os
from pathlib import Path
import secrets
import socket
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.request import Request
from uuid import uuid4

from PySide6.QtCore import QPoint, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFrame, QLabel, QWidget

from bridge import desktop_todo_app as desktop, task_details, workbench_cli as web
from bridge import auto_todo_worker, timer_engine, wechat_db_client as cli
from bridge.actions import ActionService
from bridge.campus import desktop as campus
from bridge.http_client import local_opener
from bridge.mobile_todo_server import create_mobile_server
from bridge.storage import InboxStore
from bridge.task_api import TaskAPI
from bridge.wechat_db_client import WeChatCLIService


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "fixture.db"
        self.store = InboxStore(self.path)
        self.addCleanup(web.close_web, self.path)
        self.service = self.store.service
        self.api = TaskAPI(self.store, local=True)


class Servers(Fixture):
    def occupied(self):
        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        return listener.getsockname()[1]

    def test_fallback_health_restart_and_concurrent_reuse(self):
        port = self.occupied()
        web.open_web(self.store, port, embed=True)
        first = web._servers[self.path]
        self.assertNotEqual(first.port, port)
        with local_opener().open(f"http://127.0.0.1:{first.port}/api/health", timeout=2) as reply:
            self.assertEqual(json.load(reply), dict(ok=True, service="local-workbench", port=first.port, pid=os.getpid()))
        with self.assertRaisesRegex(OSError, "同源服务已运行"):
            create_mobile_server(port=first.port, token=secrets.token_urlsafe(), store=self.store, local=True)
        with self.assertRaisesRegex(OSError, "其他程序"):
            create_mobile_server(port=port, token=secrets.token_urlsafe(), store=self.store)
        first.server.shutdown()
        first.server.server_close()
        with ThreadPoolExecutor(4) as pool:
            addresses = list(pool.map(lambda _: web.open_web(self.store, embed=True), range(4)))
        self.assertEqual(len(set(addresses)), 1)
        second = web._servers[self.path]
        self.assertEqual(second.restarts, 1)
        self.assertTrue(web._is_server_alive(second))
        req = Request(addresses[0].split("?")[0] + "api/v1/tasks", headers={"Authorization": "Bearer " + second.token})
        with local_opener().open(req, timeout=2) as reply:
            self.assertTrue(json.load(reply)["ok"])
        web.open_web(self.store, embed=True, force_restart=True)
        self.assertFalse(second.thread.is_alive())
        self.assertEqual(web._servers[self.path].restarts, 2)
        self.assertFalse(second.token == web._servers[self.path].token)

    def test_monitor_recovers_and_throttles_redacted_failures(self):
        stop, monitor = Mock(), Mock()
        stop.wait.side_effect = [False, False, False, True]
        monitor.tick.side_effect = [ValueError("synthetic-private"), OSError("synthetic-private"), None]
        with self.assertLogs(level="WARNING") as output:
            web._watch(monitor, stop)
        self.assertEqual(monitor.tick.call_count, 3)
        self.assertEqual(len(output.output), 1)
        self.assertIn("ValueError", output.output[0])
        self.assertNotIn("synthetic-private", output.output[0])

    def test_broken_client_never_gets_second_response(self):
        with create_mobile_server(port=0, local=True, token=secrets.token_urlsafe(), store=self.store) as server:
            cls = server.RequestHandlerClass
            for error in (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, TimeoutError):
                handler = cls.__new__(cls)
                handler._require_auth = lambda: True
                handler.path, handler.command, handler.headers = "/api/v1/version", "GET", Message()
                handler.send_response = Mock()
                handler.send_header = Mock()
                handler.end_headers = Mock()
                handler.wfile = Mock()
                handler.wfile.write.side_effect = error
                handler._v1()
                handler.send_response.assert_called_once_with(200)
                self.assertTrue(handler.close_connection)
                handler._send_json = Mock(side_effect=error)
                handler._v1()
                handler._send_json.assert_called_once()

    def test_foreign_listener_fast_failure(self):
        service = WeChatCLIService(self.path.parent, self.occupied())
        with (patch.object(service, "is_built", return_value=True),
              patch("bridge.wechat_db_client.subprocess.Popen") as spawn):
            start = time.monotonic()
            ok, reason = service.start()
            self.assertLess(time.monotonic() - start, 2)
            self.assertFalse(ok)
            self.assertIn(f"端口 {service.port} 已被本机其他程序占用", reason)
            spawn.assert_not_called()
        url = f"http://127.0.0.1:{self.occupied()}"
        with (patch.object(desktop, "load_or_create_worker_config", return_value={"wechat_db_url": url}),
              patch.object(cli.subprocess, "Popen") as spawn,
              patch.object(cli, "ensure_wechat_cli_service", wraps=cli.ensure_wechat_cli_service) as ensure):
            desktop.ensure_background_wechat_service()
            ensure.assert_called_once_with(base_url=url, cli_dir="", detach=True)
            self.assertEqual(auto_todo_worker.ensure_wechat_cli_running(url), (False, False))
            ensure.assert_called_with(base_url=url, cli_dir="", wait_ready_sec=8.0, detach=True)
            spawn.assert_not_called()

    def test_wechat_diagnosis_is_read_only_and_redacted(self):
        canary = "canary-owner-token"
        secret = "C:/Users/" + canary + "/wxid_" + canary
        url = "http://localhost:12345"
        route = "/api/v1/providers/wechat/conversations"
        with (patch.object(cli, "WeChatDBClient") as client, patch.object(cli, "port_in_use") as busy,
              patch.object(cli, "resolve_wechat_cli_dir") as resolve,
              patch.object(cli, "find_node_executable") as find_node,
              patch.object(cli, "write_json") as write):
            probe = client.return_value
            probe.is_alive.return_value = False
            self.api.request("GET", "/api/v1/providers")
            client.assert_not_called()
            # Non-loopback URL must fail closed without probing or misreporting cli_not_found.
            resolve.return_value, find_node.return_value, busy.return_value = None, "", False
            non_local = cli.diagnose_wechat_connection("https://example.invalid:5200", secret)
            self.assertEqual(non_local["code"], "port_occupied")
            self.assertNotIn(canary, str(non_local))
            client.assert_not_called()
            for directory, node, occupied, code in (
                (None, "", False, "cli_not_found"), (secret, "", False, "node_missing"),
                (secret, secret, False, "service_offline"), (None, "", True, "port_occupied"),
            ):
                resolve.return_value, find_node.return_value, busy.return_value = directory, node, occupied
                result = cli.diagnose_wechat_connection(url, secret)
                self.assertEqual(result["code"], code)
                self.assertNotIn(canary, str(result))
                self.assertTrue(result["can_import"])
            probe.is_alive.return_value = True
            good = dict(hasData=True, dbCount=1, selfWxid=canary, wechatDbSrcPath=secret)
            for status, code in (({}, "port_occupied"), (dict(good, hasData=False), "db_not_decrypted"),
                                 (dict(good, dbCount=0), "db_not_decrypted"),
                                 (dict(hasData=True, dbCount=1), "account_unknown"), (good, "ready")):
                probe.get_status.return_value = status
                result = cli.diagnose_wechat_connection(url)
                self.assertEqual(result["code"], code)
                self.assertNotIn(canary, str(result))
                if code != "ready":
                    with self.assertRaises(cli.WeChatConnectionError) as caught:
                        self.api.request("GET", route)
                    self.assertEqual(caught.exception.diagnosis["code"], code)
                    self.assertEqual(str(caught.exception), result["detail"])
            probe.get_status.side_effect = ValueError(secret)
            with self.assertRaises(cli.WeChatConnectionError) as caught:
                self.api.request("GET", route)
            self.assertNotIn(canary, str(caught.exception) + str(caught.exception.diagnosis))
            write.assert_not_called()

    def test_cli_resolution_frozen_install_and_damaged_location(self):
        root = self.path.parent
        location = root / "wechat_cli_location.json"
        source = root / "third_party" / "wechat-cli"
        explicit, env, installed = root / "explicit", root / "env", root / "installed"
        for path in (source, explicit, env):
            (path / "dist").mkdir(parents=True)
            (path / "dist/index.js").touch()
        with (patch.dict(os.environ, WECHAT_CLI_DIR=str(env)),
              patch.object(cli, "WECHAT_CLI_LOCATION_PATH", location)):
            self.assertEqual(cli.resolve_wechat_cli_dir(root, configured_dir=str(explicit)), explicit)
            self.assertEqual(cli.resolve_wechat_cli_dir(root, configured_dir=str(installed)), env)
            self.assertFalse(location.exists())
            os.environ["WECHAT_CLI_DIR"] = ""
            self.assertEqual(cli.resolve_wechat_cli_dir(root), source)
            self.assertEqual(json.loads(location.read_text("utf8")), {"cli_dir": str(source.resolve())})
            with patch.object(cli.sys, "frozen", True, create=True):
                self.assertTrue(WeChatCLIService(installed).is_built())
                (source / "dist/index.js").unlink()
                (source / "dist/index.js").mkdir()
                self.assertIsNone(cli.resolve_wechat_cli_dir(installed))
            location.write_text("{broken", encoding="utf8")
            with self.assertLogs(level="WARNING") as logs:
                self.assertEqual(cli.resolve_wechat_cli_dir(root, location_path=location), None)
            self.assertNotIn(str(root), str(logs.output))
            self.assertEqual(location.read_text("utf8"), "{broken")

    def test_service_loopback_only_ready_and_wait(self):
        with (patch.object(cli.WeChatDBClient, "is_alive") as alive,
              patch.object(cli.subprocess, "Popen") as spawn,
              patch.object(cli, "port_in_use", return_value=False)):
            for base in ("http://example.invalid", "http://localhost@other.invalid", "http://127.0.0.1:0",
                         "http://[::1]:65536", "http://127.0.0.1:5200/redirect"):
                self.assertFalse(cli.ensure_wechat_cli_service(base_url=base)[0])
            alive.assert_not_called()
            alive.return_value = True
            self.assertTrue(cli.ensure_wechat_cli_service(base_url="http://localhost:5123")[0])
            spawn.assert_not_called()
            alive.side_effect = [False, True]
            with (patch.object(cli, "find_node_executable", return_value="node"),
                  patch.object(cli, "LOGS_DIR", self.path.parent),
                  patch.object(WeChatCLIService, "is_built", return_value=True)):
                self.assertTrue(cli.ensure_wechat_cli_service(base_url="http://[::1]:5432", wait_ready_sec=1)[0])
            env = spawn.call_args.kwargs["env"]
            self.assertEqual((env["HOST"], env["PORT"]), ("::1", "5432"))

    def test_background_log_appends_and_wecom_conflict(self):
        from wecom_todo.config import WeComConfig
        from wecom_todo.wecom_callback import WeComCallbackServer

        path = self.path.parent
        entry = path / "third_party" / "wechat-cli" / "dist" / "index.js"
        entry.parent.mkdir(parents=True)
        entry.touch()
        log = path / "wechat_cli.log"
        log.write_text("before", encoding="utf8")
        url = "http://127.0.0.1:5212"
        cfg = {"wechat_db_url": url, "wechat_cli_dir": str(entry.parents[1])}
        with (patch.object(desktop, "load_or_create_worker_config", return_value=cfg),
              patch.object(cli, "LOGS_DIR", path), patch.object(cli, "port_in_use", return_value=False),
              patch.object(cli.WeChatDBClient, "is_alive", return_value=False),
              patch.object(cli, "find_node_executable", return_value="node"),
              patch.object(cli.subprocess, "Popen", side_effect=lambda *a, **kw: kw["stdout"].write(" after")) as spawn,
              patch.object(auto_todo_worker, "_is_wechat_cli_fresh", return_value=(True, False))):
            desktop.ensure_background_wechat_service()
            self.assertEqual(auto_todo_worker.ensure_wechat_cli_running(url, 0, cli_dir=cfg["wechat_cli_dir"]), (True, False))
            for call in spawn.call_args_list:
                self.assertEqual(call.kwargs["env"]["PORT"], "5212")
                self.assertEqual(call.kwargs["stderr"], cli.subprocess.STDOUT)
                self.assertEqual(call.args[0], ["node", str(entry), "web"])
        self.assertEqual(log.read_text(encoding="utf8"), "before after after")
        config = WeComConfig(inbox_db_path=str(path / "callback.db"))
        with WeComCallbackServer(config, host="127.0.0.1", port=0) as first:
            with self.assertRaisesRegex(OSError, "同源服务已运行"):
                WeComCallbackServer(config, port=first.port).start()
            with self.assertRaisesRegex(OSError, "其他程序"):
                WeComCallbackServer(config, port=self.occupied()).start()

    def test_sqlite_concurrent_writers(self):
        with self.store._connect() as db:
            self.assertGreaterEqual(db.execute("PRAGMA busy_timeout").fetchone()[0], 15000)
            for key, expected in (("journal_mode", "wal"), ("synchronous", 1), ("foreign_keys", 1), ("user_version", 5)):
                self.assertEqual(db.execute("PRAGMA " + key).fetchone()[0], expected)
            with ThreadPoolExecutor(8) as pool:
                ids = set(pool.map(lambda i: self.service.create(title=f"合成 {i}")[0].id, range(64)))
            self.assertEqual(len(ids), 64)
            self.assertEqual(db.execute("SELECT count(*) FROM tasks").fetchone()[0], 64)


class QuickStart(Fixture):
    def start(self, task, **fields):
        return self.api.request("POST", f"/api/v1/tasks/{task.task_uuid}/subtasks",
                                dict(action="quick_start", expected_revision=task.revision, **fields), str(uuid4()))

    def test_empty_existing_idempotent_review_and_stale_inputs(self):
        task, _ = self.service.create(title="实验报告" * 15)
        first = self.start(task)
        sub, = first["subtasks"]
        self.assertEqual((sub["title"], sub["duration_seconds"]), (task.title[:40], 1500))
        self.assertTrue(sub["started_at"])
        self.assertEqual(first["task"]["status"], "doing")
        repeated = self.start(self.service.get(task.id))
        self.assertEqual(repeated["task"], first["task"])
        self.assertEqual(repeated["subtasks"], first["subtasks"])
        review, _ = self.service.create(title="待验收")
        run = dict(input_revision=review.revision, run_id="synthetic")
        with self.service.transaction() as db:
            review = self.service.update(db, review, "agent", "ready", {"status": "review"}, {"run_id": run["run_id"]})
        started = self.start(review, duration_seconds=300, title="复查")
        self.assertEqual(started["task"]["status"], "review")
        self.assertEqual(started["subtasks"][0]["duration_seconds"], 300)
        again = self.start(self.service.get(task.id))
        self.assertEqual(again["subtasks"][0]["subtask_id"], sub["subtask_id"])
        self.assertEqual(self.service.get(review.id).status, "review")
        with self.store._connect() as db:
            self.assertTrue(ActionService._own_result(db, review, run))
            running = list(db.execute("SELECT task_id FROM task_subtasks WHERE started_at!=''"))
            self.assertEqual([row[0] for row in running], [task.task_uuid])
        edited = self.service.change(review.id, "edit", {"notes": "输入已变化"})
        self.assertEqual(edited.status, "doing")
        with self.store._connect() as db:
            self.assertFalse(ActionService._own_result(db, edited, run))

    def test_first_pending_then_all_done_then_rollback(self):
        saved = self.api.request("POST", "/api/v1/tasks/quick", dict(text="实验 /初稿 /5m 复查", expected_revision=0),
                                 str(uuid4()))
        ref = saved["task"]["task_uuid"]

        def complete(sub):
            self.api.request("POST", f"/api/v1/tasks/{ref}/subtasks",
                             dict(action="complete", expected_revision=self.service.get(ref).revision,
                                  subtask_id=sub["subtask_id"]), str(uuid4()))

        first, second = saved["subtasks"]
        complete(first)
        result = self.start(self.service.get(ref))
        self.assertEqual(len(result["subtasks"]), 2)
        self.assertEqual(result["subtasks"][1]["duration_seconds"], 300)
        self.assertTrue(result["subtasks"][1]["started_at"])
        complete(second)
        restored = self.service.change(ref, "restore")
        third = self.start(restored)["subtasks"][2]
        self.assertEqual((third["duration_seconds"], third["position"]), (1500, 2))
        new, _ = self.service.create(title="原子回滚")
        with patch.object(self.service, "update", side_effect=ValueError), self.assertRaises(ValueError):
            self.start(new)
        state = self.api.request("GET", "/api/v1/timer/state")
        self.assertEqual(state["running"]["subtask_id"], third["subtask_id"])
        self.assertFalse(self.api.request("GET", f"/api/v1/tasks/{new.task_uuid}")["subtasks"])

    def test_guards_mobile_and_invalid_budgets(self):
        for action in ("candidate", "complete", "cancel", "ignore"):
            task, _ = self.service.create(title=action, decision="candidate", requires_delivery=True)
            if action != "candidate":
                task = self.service.change(task.id, action)
            if action == "complete":
                self.assertEqual(task.delivery_status, "pending")
            with self.assertRaises(ValueError):
                self.start(task)
        task, _ = self.service.create(title="安全边界")
        for value in (0, -1, True, 31536001, "1500"):
            with self.assertRaises(ValueError):
                self.start(task, duration_seconds=value)
        with self.assertRaises(PermissionError):
            TaskAPI(self.store).request("POST", f"/api/v1/tasks/{task.task_uuid}/subtasks",
                                        dict(action="quick_start", expected_revision=task.revision), str(uuid4()))
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM task_subtasks").fetchone()[0], 0)


class FakeView(QWidget):
    renderProcessTerminated = Signal(object, int)
    loadFinished = Signal(bool)

    def __init__(self):
        super().__init__()
        self.address = QUrl()
        self.runJavaScript = Mock()
        self.stop = Mock()

    def page(self):
        return self

    def url(self):
        return self.address

    def setUrl(self, address):
        self.address = address


def contrast(fg, bg):
    def luminance(color):
        rgb = color.getRgbF()[:3]
        return sum(weight * (c / 12.92 if c <= .04045 else ((c + .055) / 1.055) ** 2.4)
                   for c, weight in zip(rgb, (.2126, .7152, .0722)))

    low, high = sorted((luminance(fg), luminance(bg)))
    return (high + .05) / (low + .05)


class Desktop(Fixture):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        if cls.app.platformName() != "offscreen":
            raise unittest.SkipTest("requires isolated offscreen gate")

    def test_single_instance(self):
        first, second, other = [desktop.SingleInstanceGuard(path)
                                for path in (self.path, self.path, self.path.with_name("other.db"))]
        for guard in (first, second, other):
            self.addCleanup(guard.close)
        wake = Mock()
        first.show_requested.connect(wake)
        self.assertTrue(first.acquire())
        self.assertTrue(other.acquire())
        self.assertFalse(second.acquire())
        QTest.qWait(100)
        wake.assert_called_once()
        first.close()
        self.assertTrue(second.acquire())

    def test_patrol_exception_missing_result_timer_isolation_and_shutdown(self):
        ctrl = desktop.DesktopTodoController(self.store)
        for window in (ctrl.main_window, ctrl.floating_widget, ctrl.pill_widget):
            self.addCleanup(window.close)
        self.addCleanup(ctrl.shutdown)
        with (patch.object(ctrl, "_poll_db_changes", side_effect=OSError),
              patch.object(ctrl._handoff_monitor, "tick", side_effect=RuntimeError) as monitor):
            ctrl._watch_timer.timeout.emit()
            monitor.assert_called_once()
            self.assertIn("RuntimeError", ctrl.main_window._sync_stamp.text())
        class NoResult(desktop.PatrolWorkerThread):
            def run(self):
                return

        for worker in (desktop.PatrolWorkerThread, NoResult):
            with (patch.object(desktop, "PatrolWorkerThread", worker),
                  patch.object(desktop, "load_or_create_worker_config", side_effect=RuntimeError),
                  patch.object(desktop, "run_hybrid_cycle", side_effect=RuntimeError)):
                ctrl.trigger_patrol()
                self.assertFalse(ctrl.floating_widget._patrol_btn.isEnabled())
                deadline = time.monotonic() + 3
                while ctrl._patrol_thread is not None and time.monotonic() < deadline:
                    self.app.processEvents()
                    time.sleep(.01)
                self.assertIsNone(ctrl._patrol_thread)
                self.assertTrue(ctrl.floating_widget._patrol_btn.isEnabled())
                self.assertTrue(ctrl.main_window._side_sync_btn.isEnabled())
        task, _ = self.service.create(title="统一详情")
        with patch.object(ctrl.main_window, "show_campus", return_value=True) as show:
            for parent in (ctrl.floating_widget, ctrl.main_window):
                task_details.show_details(parent, task.id)
                show.assert_called_with("task/" + task.task_uuid)
        with patch.object(ctrl, "refresh_all", side_effect=OSError):
            ctrl._set_patrol_busy(True)
            ctrl._on_patrol_done({"ok": True})
            self.assertTrue(ctrl.main_window._main_patrol_btn.isEnabled())
        web.open_web(self.store, embed=True)
        ctrl.shutdown()
        ctrl.shutdown()
        for timer in (ctrl._watch_timer, ctrl._clock, ctrl._auto_patrol_timer, ctrl.floating_widget.focus_panel.timer):
            self.assertFalse(timer.isActive())
        self.assertNotIn(self.path, web._servers)

    def test_details_dispatch(self):
        parent = SimpleNamespace(open_task_detail=Mock())
        ref = str(uuid4())
        with patch.object(task_details, "TaskDialog") as dialog:
            task_details.show_details(parent, ref)
            parent.open_task_detail.assert_called_once_with(ref)
            dialog.assert_not_called()
            task_details.show_details(parent, ref, force_native=True)
            dialog.assert_called_once_with(parent, ref)
            plain = SimpleNamespace()
            task_details.show_details(plain, ref)
            dialog.assert_called_with(plain, ref)
            parent.open_task_detail.return_value = False
            task_details.show_details(parent, ref)
            self.assertEqual(dialog.return_value.show.call_count, 3)

    def test_recovery_limits_and_same_port_new_session(self):
        view = FakeView()
        self.addCleanup(view.close)
        window = SimpleNamespace(_campus_web=view, _sync_stamp=QLabel(), _switch_tab=Mock(), store=self.store)
        recovery = view.recovery = campus._Recovery(window, view)
        self.addCleanup(recovery.close)
        section = "task/" + str(uuid4())
        view.renderProcessTerminated.emit(SimpleNamespace(name="NormalTerminationStatus"), 0)
        self.assertFalse(recovery.retry.isActive())
        with patch.object(web, "open_web", return_value="http://127.0.0.1:5209/?k=one") as start:
            campus.show(window, section)
            self.assertEqual(view.url().fragment(), "embedded/" + section)
            view.loadFinished.emit(True)
            campus.show(window, "today")
            view.runJavaScript.assert_called_once()
            start.return_value = "http://127.0.0.1:5209/?k=two"
            campus.show(window, section)
            self.assertEqual(view.url().query(), "k=two")
            view.runJavaScript.assert_called_once()
            for _ in range(2):
                view.loadFinished.emit(False)
                self.assertTrue(recovery.retry.isActive())
                recovery.reload()
                start.assert_called_with(self.store, embed=True, force_restart=True)
            view.loadFinished.emit(False)
            self.assertFalse(recovery.retry.isActive())
            view.loadFinished.emit(True)
            self.assertEqual(recovery.failures, 0)
            for _ in range(3):
                view.renderProcessTerminated.emit(SimpleNamespace(name="CrashedTerminationStatus"), 1)
                self.assertTrue(recovery.retry.isActive())
                recovery.reload()
                start.assert_called_with(self.store, embed=True, force_restart=False)
                view.loadFinished.emit(True)
            view.renderProcessTerminated.emit(SimpleNamespace(name="CrashedTerminationStatus"), 1)
            self.assertFalse(recovery.retry.isActive())
            self.assertIn("恢复失败", window._sync_stamp.text())

    def test_micro_bar_drawer_drag_and_independent_sizes(self):
        self.service.create(title="合成任务")
        path = self.path.with_name("widget_ui_state.json")
        path.write_text('{"mode":"focus","width":510,"height":750}', encoding="utf8")
        widget = desktop.FloatingMiniWidget(self.store)
        self.addCleanup(widget.close)
        widget.move(80, 80)
        widget.show()
        self.app.processEvents()
        panel = widget.focus_panel
        self.assertEqual(widget.size().toTuple(), (420, 102))
        self.assertTrue(widget._header.isHidden() and widget._checklist.isHidden())
        self.assertEqual(widget.minimumSize().toTuple(), (360, 94))
        for handle in (panel.badge, panel.title):
            before = widget.pos()
            pos = handle.rect().center()
            QTest.mousePress(handle, Qt.LeftButton, pos=pos)
            QTest.mouseMove(handle, pos + QPoint(10, 8))
            QTest.mouseRelease(handle, Qt.LeftButton, pos=pos)
            self.assertEqual(widget.pos(), before + QPoint(10, 8))
        widget.resize(380, 102)
        for button, height in ((panel.drawer_btn, 148), (panel.expand, 248), (panel.drawer_btn, 102)):
            button.click()
            self.app.processEvents()
            self.assertEqual(widget.size().toTuple(), (380, height))
        widget.toggle_focus()
        self.assertTrue(widget._header.isVisible() and widget._checklist.isVisible())
        self.assertEqual(widget.minimumSize().toTuple(), (430, 440))
        self.assertEqual(widget.size().toTuple(), (510, 750))
        widget.resize(520, 620)
        widget.toggle_focus()
        saved = json.loads(path.read_text("utf8"))
        self.assertEqual((saved["width"], saved["height"], saved["focus_width"]), (520, 620, 380))
        reopened = desktop.FloatingMiniWidget(self.store)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.size().toTuple(), (380, 102))

    def test_deadline_clock_progress_timer_priority_pause_and_long_text(self):
        now = datetime(2026, 12, 18, 19, tzinfo=timer_engine.BEIJING)
        self.service.create(title="合成任务" * 20, deadline="2026-12-18 20:00",
                            starts_at="2026-12-18 18:00", timezone="Asia/Shanghai")
        with patch.object(timer_engine, "now_beijing", return_value=now) as clock:
            widget = desktop.FloatingMiniWidget(self.store)
            self.addCleanup(widget.close)
            widget.set_theme("tju")
            widget.resize(360, 102)
            widget.show()
            self.app.processEvents()
            panel = widget.focus_panel
            self.assertEqual(panel.clock.text(), "01:00:00")
            self.assertEqual(panel.time_bar.value(), 50)
            self.assertEqual(panel.due_chip.text(), "自动倒计时")
            clock.return_value += timedelta(minutes=30)
            panel.tick()
            self.assertEqual(panel.time_bar.value(), 75)
            panel.act("add", title="合成子任务", duration_seconds=1500)
            self.assertEqual(panel.clock.text(), "00:30:00")
            panel.start_btn.click()
            clock.return_value += timedelta(minutes=1)
            panel.tick()
            self.assertEqual(panel.clock.text(), "24:00")
            self.assertEqual(panel.due_chip.text(), "距截止 00:29")
            self.assertEqual(panel.time_bar.value(), 4)
            panel.start_btn.click()
            clock.return_value += timedelta(minutes=2)
            panel.tick()
            self.assertEqual(panel.clock.text(), "24:00")
            self.assertEqual(panel.due_chip.text(), "距截止 00:27")
            panel.act("add", title="下一步骤")
            panel.complete_btn.click()
            clock.return_value = now + timedelta(days=13, minutes=59, seconds=59)
            panel.tick()
            self.app.processEvents()
            self.assertEqual(panel.clock.text(), "超时 12天 23:59:59")
            self.assertEqual(panel.due_chip.text(), "已逾期")
            self.assertLessEqual(panel.clock.fontMetrics().horizontalAdvance(panel.clock.text()), panel.clock.width())
            self.assertTrue(panel.title.text().endswith("…"))

    def test_recommendation_lock_and_timer_guards(self):
        first, _ = self.service.create(title="手动选择")
        panel = desktop.FocusPanel(self.store)
        self.addCleanup(panel.close)
        panel.refresh()
        self.assertEqual(panel.clock.text(), "25:00")
        panel.budgets[45].click()
        self.assertEqual(panel.clock.text(), "45:00")
        panel.start_btn.click()
        self.assertEqual(panel.running["duration_seconds"], 2700)
        panel.start_btn.click()
        urgent, _ = self.service.create(title="紧急", deadline="2024-01-01 10:00")
        panel.refresh()
        self.assertEqual(panel.task["task_uuid"], urgent.task_uuid)
        panel.select(first.task_uuid)
        panel.refresh()
        self.assertEqual(panel.task["task_uuid"], first.task_uuid)
        self.service.change(first.id, "ignore", expected=panel.task["revision"])
        panel.refresh()
        self.assertIsNone(panel.selected)
        self.assertEqual(panel.task["task_uuid"], urgent.task_uuid)
        with patch.object(panel, "post") as post:
            for decision, status in (("candidate", "todo"), ("accepted", "cancelled"),
                                     ("accepted", "done"), ("ignored", "todo")):
                panel.task.update(decision=decision, status=status)
                panel.tick()
                self.assertFalse(panel.start_btn.isEnabled())
                panel.toggle_timer()
                panel.act("complete")
            post.assert_not_called()

    def test_dark_system_all_themes_and_focus_action(self):
        task, _ = self.service.create(title="合成任务")
        old = self.app.palette()
        self.addCleanup(self.app.setPalette, old)
        dark = QPalette(old)
        for role in (QPalette.Window, QPalette.Base, QPalette.Button):
            dark.setColor(role, QColor("#2b2b2b"))
        dark.setColor(QPalette.WindowText, QColor("#eeeeee"))
        self.app.setPalette(dark)
        widget = desktop.FloatingMiniWidget(self.store)
        dlg = task_details.TaskDialog(widget, task.id)
        paste = desktop.WeComPasteDialog(widget)
        panel = widget.focus_panel
        for window in (widget, dlg, paste):
            self.addCleanup(window.close)
            window.show()
        self.assertEqual(len(desktop.THEME_OPTIONS), 7)
        for theme, *_ in desktop.THEME_OPTIONS:
            with self.subTest(theme=theme):
                widget.set_theme(theme)
                self.app.processEvents()
                pages = dlg.findChildren(QFrame, "TaskPanel")
                self.assertEqual(len(pages), 3)
                for page in pages:
                    self.assertGreaterEqual(contrast(page.palette().windowText().color(), page.palette().window().color()), 4.5)
                for child, parent in ((dlg.pin, dlg.pin.parentWidget()), (paste.self_list, paste),
                                      (paste.findChild(QLabel, "MutedLabel"), paste),
                                      (panel.title, panel), (panel.active, panel),
                                      (panel.clock, panel.clock.parentWidget())):
                    # Sample the painted background, including the translucent floating header.
                    window = parent.window()
                    image = window.grab().toImage()
                    point = parent.rect().center()
                    point.setX(4)
                    bg = image.pixelColor(parent.mapTo(window, point))
                    fg = child.palette().windowText().color()
                    self.assertGreaterEqual(contrast(fg, bg), 4.5, (theme, child.objectName(), fg.name(), bg.name()))
                for field in (dlg.fields["title"], paste._chat_input):
                    self.assertGreaterEqual(contrast(field.palette().text().color(), field.palette().base().color()), 4.5)
                btn = panel.start_btn.palette()
                self.assertGreaterEqual(contrast(btn.buttonText().color(), btn.button().color()), 4.5)
                chip = panel.due_chip.palette()
                self.assertGreaterEqual(contrast(chip.windowText().color(), chip.window().color()), 4.5)
                widget.toggle_focus()
                self.app.processEvents()
                image = widget.grab().toImage()
                bg = image.pixelColor(widget._header.mapTo(widget, QPoint(4, widget._header.height() // 2)))
                self.assertGreaterEqual(contrast(widget._sub_lbl.palette().windowText().color(), bg), 4.5)
                widget.toggle_focus()
        self.assertEqual(panel.start_btn.text(), "▶")
        self.assertIn("25m", panel.start_btn.toolTip())
        panel.start_btn.click()
        self.assertEqual(panel.running["duration_seconds"], 1500)
        self.assertEqual(panel.start_btn.text(), "⏸")

    def test_idle_embedded_web_auto_restarts_killed_server_and_spec_has_qtnetwork(self):
        ctrl = desktop.DesktopTodoController(self.store)
        for window in (ctrl.main_window, ctrl.floating_widget, ctrl.pill_widget):
            self.addCleanup(window.close)
        self.addCleanup(ctrl.shutdown)
        view = FakeView()
        self.addCleanup(view.close)
        ctrl.main_window._campus_web = view
        ctrl.main_window._campus_section = "today"
        recovery = view.recovery = campus._Recovery(ctrl.main_window, view)
        self.addCleanup(recovery.close)
        first_url = web.open_web(self.store, embed=True)
        recovery.navigate(first_url)
        first = web._servers[self.path]
        first.server.shutdown()
        first.server.server_close()
        self.assertFalse(web.is_web_entry_live(self.path))
        ctrl._watch()
        self.assertTrue(web.is_web_entry_live(self.path))
        self.assertNotEqual(view.url().toString(), first_url + "#embedded/today")
        self.assertIn("?k=" + web._servers[self.path].token, view.url().toString())
        spec = (Path(__file__).resolve().parents[1] / "packaging" / "windows" / "Beiyang.spec").read_text(encoding="utf-8")
        self.assertIn("PySide6.QtNetwork", spec)

    def test_sync_keyerror_guard_time_budget_cancel_and_progress(self):
        from bridge import auto_todo_worker as worker, extraction, ingestion, providers

        self.assertEqual(worker._extract_tasks_list({"tasks": []}), [])
        self.assertEqual(worker._extract_tasks_list({"todos": [{"title": "测试"}]}), [{"title": "测试"}])
        self.assertEqual(worker._extract_completed_list({"completed": []}), [])
        self.assertEqual(worker._extract_completed_list({"resolutions": [{"id": 1}]}), [{"id": 1}])
        for bad in ({}, {"unknown": []}, {"tasks": "bad"}, "not-dict"):
            with self.assertRaises(ValueError):
                worker._extract_tasks_list(bad)
            with self.assertRaises(ValueError):
                worker._extract_completed_list(bad)
        self.assertEqual(
            extraction.standalone_candidates(lambda *_a, **_kw: {"tasks": []}, "sys", {}, "p", [], [], "body", None),
            [],
        )

        with self.service.transaction() as db:
            providers.configure(
                db,
                "wechat",
                {
                    "account_key": "acc1",
                    "mode": "selected",
                    "conversations": [
                        {"talker": "chat1", "name": "测试群", "selected": True, "policy": {"batch_size": 2}},
                    ],
                },
                0,
            )
            sid = ingestion.register(db, "wechat", "acc1", "chat1", "测试群")
            for i in range(6):
                ingestion.stage(db, sid, [dict(
                    msg_id=f"m{i}", sender="老师", text=f"请务必在明天18:00前提交作业第{i}份材料",
                    time=f"2026-12-13 10:0{i}:00", is_self=False,
                )])

        progress_msgs = []
        calls = 0

        def fake_invoke(_prompt):
            nonlocal calls
            calls += 1
            return []

        settings = dict(backend="openai_compatible", model="test", base_url="https://example.invalid")
        res1 = extraction.run_queue(
            self.store, {"ok": True, "account_key": "acc1"}, settings, fake_invoke, None,
            budget=10, max_seconds=0.0, on_progress=progress_msgs.append,
        )
        self.assertTrue(res1["budget_stopped"])
        self.assertEqual(res1["processed_batches"], 1)
        self.assertEqual(calls, 1)
        self.assertEqual(res1["pending"], 4)
        self.assertTrue(any("AI 提炼中" in m for m in progress_msgs))

        res_cancel = extraction.run_queue(
            self.store, {"ok": True, "account_key": "acc1"}, settings, fake_invoke, None,
            budget=10, cancel_check=lambda: True,
        )
        self.assertTrue(res_cancel["budget_stopped"])
        self.assertEqual(res_cancel["processed_batches"], 0)
        self.assertEqual(res_cancel["pending"], 4)

        res2 = extraction.run_queue(
            self.store, {"ok": True, "account_key": "acc1"}, settings, fake_invoke, None, budget=10,
        )
        self.assertFalse(res2["budget_stopped"])
        self.assertEqual(res2["pending"], 0)

        ctrl = desktop.DesktopTodoController(self.store)
        for window in (ctrl.main_window, ctrl.floating_widget, ctrl.pill_widget):
            self.addCleanup(window.close)
        self.addCleanup(ctrl.shutdown)
        ctrl._on_patrol_progress("AI 提炼中 · 第 2 批（待处理约 12 条）")
        self.assertIn("第 2 批", ctrl.main_window._sync_stamp.text())
        self.assertIn("第 2 批", ctrl.floating_widget._banner.text())
        ctrl._report_patrol({"ok": True, "pending": 12, "added_count": 1, "completed_count": 0})
        self.assertIn("尚余12条", ctrl.main_window._sync_stamp.text())
