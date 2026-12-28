"""One content-free tray summary per change, independent of desktop receipts."""

from collections import Counter
import os
import sys
import time

from . import unattended
from .json_files import read_object, write_json
from .task_service import digest


def show(message):
    if sys.platform != "win32" or os.environ.get("QT_QPA_PLATFORM") in ("offscreen", "minimal"):
        return False
    # Only the scheduled worker uses this short-lived icon. Do not launch the
    # desktop, start collectors, or claim any of the regular desktop reminders.
    from PySide6.QtCore import QEventLoop, QTimer
    from PySide6.QtWidgets import QApplication, QStyle, QSystemTrayIcon

    app = QApplication.instance() or QApplication([])
    if not QSystemTrayIcon.isSystemTrayAvailable() or not QSystemTrayIcon.supportsMessages():
        return False
    tray = QSystemTrayIcon(app.style().standardIcon(QStyle.StandardPixmap.SP_MessageBoxInformation))
    tray.setToolTip("北洋工作台")
    tray.show()
    loop = QEventLoop()
    tray.messageClicked.connect(loop.quit)
    tray.showMessage("北洋工作台 · 协作动态", message, QSystemTrayIcon.MessageIcon.Information, 6000)
    QTimer.singleShot(8000, loop.quit)
    loop.exec()
    tray.hide()
    return True


def notify(store, feed, outcome, *, send=show):
    if feed["paused"] or unattended.paused(store):
        return "paused"
    path = store.db_path.parent / unattended.CONTROL / "local-notices.json"
    labels = {"blocked":"执行受阻", "expired":"执行中断", "ready":"待验收"}
    events = {digest([e["task_id"], e["revision"], e["kind"]]): e["kind"]
              for e in feed["items"] if e["kind"] in labels and not e["handled"]}
    errors = feed["errors"]
    # Escalate once when the backlog includes a self-sent or direct message.
    level = 2 if errors["direct"] else int(bool(errors["n"]))
    current = int(time.time())
    # Serialize short reservations with concurrent workers. The SQLite store
    # itself is never written and the notification runs outside the lock.
    with store.service.transaction() as db:
        if str(db.execute("SELECT seq FROM local_version WHERE id=1").fetchone()[0]) != feed["version_seq"]:
            return "stale"
        previous = read_object(path)
        if not previous and outcome not in ("ready", "blocked"):
            write_json(path, dict(seen=sorted(events), level=level, at=0))
            return "baseline"
        seen = set(previous.get("seen", ())) & events.keys()
        last = previous.get("at", 0)
        old_level = min(previous.get("level", 0), level)
        pending = Counter(events[key] for key in events.keys() - seen)
        parts = [f"{name} {pending[kind]} 项" for kind, name in labels.items() if pending[kind]]
        if level > old_level:
            parts.append(f"近 3 小时消息处理异常 {errors['n']} 条")
        if not parts or feed["quiet"] or 0 <= current-last < 300:
            state = dict(seen=sorted(seen), level=old_level, at=last)
            if state != previous:
                write_json(path, state)
            if not parts:
                return "idle"
            return "quiet" if feed["quiet"] else "cooldown"
        reservation = dict(seen=sorted(events), level=level, at=current)
        write_json(path, reservation)
    sent = False
    try:
        sent = send("，".join(parts) + "。请打开工作台查看。")
        return "requested" if sent else "unavailable"
    finally:
        if not sent:
            with store.service.transaction():
                if read_object(path) == reservation:
                    write_json(path, dict(seen=sorted(seen), level=old_level, at=current))
