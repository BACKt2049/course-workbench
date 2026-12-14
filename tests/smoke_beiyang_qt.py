"""Headless integration check for the actual run.py hybrid entry point."""

from datetime import date
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch


def run():
    with tempfile.TemporaryDirectory() as tmp:
        os.environ.update(
            QT_QPA_PLATFORM="offscreen",
            QTWEBENGINE_CHROMIUM_FLAGS="--disable-gpu",
            QT_QUICK_BACKEND="software",
            QT_QPA_FONTDIR=str(Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"),
            WECHAT_BRIDGE_DATA_DIR=tmp,
            WECHAT_BRIDGE_NO_UPDATE_CHECK="1",
            QQ_TODO_HOME=tmp + "/qq",
            WECOM_TODO_HOME=tmp + "/wecom",
        )
        import run as launcher
        from bridge import desktop_todo_app as desktop
        from bridge.storage import InboxStore
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication
        import bridge.workbench_cli as cli

        store = InboxStore()
        task, _ = store.service.create(title="活动总结", scheduled_date=date.today().isoformat())
        controller = desktop.DesktopTodoController
        result = []
        out = Path(tmp) / "output/playwright"
        out.mkdir(parents=True, exist_ok=True)

        def create(**kw):
            obj = controller(**kw)
            window = obj.main_window

            def verify():
                web = window._campus_web

                def check(value):
                    if value and not result:
                        result.append("home")
                        window.grab().save(str(out / "embedded.png"))
                        card = obj.floating_widget.findChild(desktop.TaskCardWidget)
                        if not card:
                            print("Missing task card", flush=True)
                            QApplication.quit()
                            return
                        assert len(window._campus_buttons) + len(window._view_buttons)==5
                        assert len(window._desktop_menu.actions())==3
                        obj.floating_widget.close()
                        assert window.isVisible() and not obj.floating_widget.isVisible()
                        obj.show_floating()
                        obj.floating_widget.collapse_to_pill.emit()
                        assert window.isVisible() and obj.pill_widget.isVisible()
                        obj.pill_widget.clicked_expand.emit()
                        assert window.isVisible() and obj.floating_widget.isVisible()
                        window.switch_to_pill.emit()
                        assert not window.isVisible() and obj.pill_widget.isVisible()
                        obj.show_both()
                        store.service.create(title="同步验证", scheduled_date=date.today().isoformat())
                        with patch.object(obj,"tray",None):
                            obj._on_patrol_done({"ok":True,"skipped":False})
                        assert "同步完成" in window._sync_stamp.text()
                    elif value and result==["home"]:
                        result.append("sync")
                        window.show_campus("archive")
                    elif value and result[-1:] == ["sync"]:
                        assert window._view_buttons["tasks"].property("active")
                        result.append("archive")
                        window.show_campus("patrols")
                    elif value and result[-1:] == ["archive"]:
                        assert window._campus_buttons["sources"].property("active")
                        result.append("patrols")
                        window.show_campus("exams")
                    elif value and result[-1:] == ["patrols"]:
                        assert window._campus_buttons["schedule"].property("active")
                        result.append("empty-exams")
                        web.page().runJavaScript("""
                            document.querySelector('#campus [data-cp=newExam]').click();
                            const form = document.querySelector('.cp-pop[open] .cp-exam-form');
                            form.elements.namedItem('title').value = '离屏模拟考试';
                            form.elements.namedItem('date').value = '2027-05-01';
                            form.elements.namedItem('place').value = '示例考场';
                            form.requestSubmit();
                        """)
                    elif value and result[-1:] == ["empty-exams"]:
                        exam, = [t for t in store.list_tasks() if t.kind == "exam"]
                        assert exam.starts_at == "2027-05-01" and exam.title == "离屏模拟考试"
                        result.append("manual-exam")
                        obj.floating_widget.findChild(desktop.TaskCardWidget).handoff.emit(task.task_uuid)
                    elif value and result[-1:] == ["manual-exam"]:
                        result.append("handoff")
                        window.grab().save(str(out / "embedded-handoff.png"))
                        cli.close_web(store.db_path)
                        desktop.show_details(obj.floating_widget, task.task_uuid)
                    elif value and result[-1:] == ["handoff"]:
                        result.append("reconnected-detail")
                        QApplication.quit()

                query = [
                    '!!document.querySelector(".embedded [data-handoff]")',
                    'document.querySelectorAll("#list [data-handoff]").length===2',
                    'document.querySelector("#subnav [aria-current]")?.dataset.view==="archive"',
                    'document.querySelector("#subnav [aria-current]")?.dataset.view==="patrols"',
                    '!!document.querySelector("#campus [data-cp=newExam]") && !document.querySelector("#campus .cp-task")',
                    'document.querySelector("#campus .cp-task")?.innerText.includes("示例考场")',
                    '!!document.querySelector("#newThread")',
                    'location.hash.startsWith("#embedded/task/") && document.querySelector("#drawer")?.open && !document.querySelector("#materials")?.open',
                ][len(result)]
                web.page().runJavaScript(query, check)

            obj.probe = QTimer(window)
            obj.probe.timeout.connect(verify)
            obj.probe.start(900)
            QTimer.singleShot(35000, QApplication.quit)
            return obj

        with (
            patch.object(desktop, "DesktopTodoController", create),
            patch.object(desktop, "ensure_background_wechat_service"),
            patch.object(sys, "argv", ["run.py", "--app", "hybrid", "--mode", "both"]),
        ):
            launcher.main()
        assert store.db_path not in cli._servers
        print(result, flush=True)
        assert result == ["home", "sync", "archive", "patrols", "empty-exams", "manual-exam", "handoff", "reconnected-detail"]


if __name__ == "__main__":
    run()
