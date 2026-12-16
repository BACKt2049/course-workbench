"""Desktop entry to the same authenticated application as the local web page."""

from datetime import date
import json
from uuid import UUID
from .model import summary

NAVIGATION = {
    "today": ("今天", ("today", "reminders")),
    "tasks": ("全部任务", ("tasks", "inbox", "archive")),
    "schedule": ("课表与考试", ("schedule", "courses", "exams")),
    "results": ("AI 助手", ("results", "runs")),
    "sources": ("设置与来源", ("sources", "platforms", "roles", "patrols")),
}
SECTION_PARENT = {k: root for root, (_, tabs) in NAVIGATION.items() for k in tabs}
SECTIONS = tuple(SECTION_PARENT)


def home(store):
    with store._connect() as db:
        data = summary(db)
    following, exam = data["next"], data["exam"]
    lesson = (
        "我的课表　设置学期 · 添加课程"
        if not data["hasSlots"]
        else "我的课表　近期暂无课程"
        if data["termStart"]
        else "我的课表　请设置开学日期"
    )
    upcoming = "考试安排　近期暂无考试"
    if following:
        day = (
            "今天"
            if following["day"] == data["today"] == date.today().isoformat()
            else following["day"][5:].replace("-", "/")
        )
        lesson = (
            f"下节课（北京）　{day} {following['start']}　{following['name']}　{following['room']}".strip()
        )
    elif data["current"]:
        lesson = "正在上课　" + data["current"]["name"]
    if exam:
        days = (date.fromisoformat(exam["at"][:10]) - date.fromisoformat(data["today"])).days
        prefix = "今天" if not days else f"{days} 天后"
        upcoming = f"考试（北京）　{prefix}　{exam['title']} {exam['at'][5:16]}"
    return lesson, upcoming, bool(following or data["current"])


def _valid_section(key):
    if key in SECTIONS:
        return True
    if not key.startswith(("handoff/", "task/")):
        return False
    ref = key.split("/", 1)[1]
    try:
        return str(UUID(ref)) == ref
    except ValueError:
        return False


class _Recovery:
    def __init__(self, window, view):
        from PySide6.QtCore import QTimer

        self.window = window
        self.view = view
        self.address = None
        self.failures = self.crashes = 0
        self.retry = QTimer(view, singleShot=True)
        self.retry.timeout.connect(self.reload)
        self.stable = QTimer(view, singleShot=True)
        self.stable.timeout.connect(self.reset_crashes)
        self.force = False
        self.closed = False
        self.ready = False
        view.page().renderProcessTerminated.connect(self.terminated)
        view.loadFinished.connect(self.loaded)

    def reset_crashes(self):
        self.crashes = 0

    def close(self):
        self.closed = True
        self.retry.stop()
        self.stable.stop()

    def navigate(self, address):
        from PySide6.QtCore import QUrl

        self.retry.stop()
        self.stable.stop()
        self.address = address
        self.ready = False
        self.view.setUrl(QUrl(address + "#embedded/" + self.window._campus_section))

    def reload(self):
        from ..workbench_cli import open_web

        if self.closed:
            return
        try:
            self.navigate(open_web(self.window.store, embed=True, force_restart=self.force))
        except OSError:
            self.loaded(False)

    def schedule(self, delays, attempt, force):
        self.stable.stop()
        self.ready = False
        self.retry.stop()
        if attempt > len(delays):
            self.window._sync_stamp.setText("页面恢复失败，请重新打开工作台")
            return
        self.force = force
        self.retry.start(delays[attempt - 1])

    def terminated(self, status, code):
        if self.closed or status.name == "NormalTerminationStatus":
            return
        self.crashes += 1
        self.schedule((400, 1200, 2500), self.crashes, False)

    def loaded(self, ok):
        if self.closed or self.retry.isActive():
            return
        if ok:
            self.failures = 0
            self.ready = True
            # A renderer that crashes immediately after each load is still unhealthy.
            self.stable.start(10000)
        elif self.crashes <= 3 and self.view.url().host() in ("", "127.0.0.1"):
            self.failures += 1
            self.schedule((400, 1200), self.failures, True)


def show(window, section):
    if not _valid_section(section):
        raise KeyError(section)
    from ..workbench_cli import open_web

    address = open_web(window.store, embed=True)
    try:
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        from PySide6.QtWebEngineWidgets import QWebEngineView
        from PySide6.QtWebEngineCore import QWebEngineProfile, QWebEnginePage
    except (ImportError, RuntimeError):
        if section.startswith("task/"):
            return False
        import webbrowser

        return webbrowser.open(address + "#" + section)
    if not hasattr(window, "_campus_web"):
        view = QWebEngineView(window._stack)
        profile = QWebEngineProfile(view)
        page = QWebEnginePage(profile, profile)
        view.setPage(page)
        view.recovery = _Recovery(window, view)

        def external(request):
            url = request.requestedUrl()
            if url.scheme() == "https" and url.host() in {"classes.tju.edu.cn", "onlineweb.zhihuishu.com"}:
                QDesktopServices.openUrl(url)

        page.newWindowRequested.connect(external)

        def update(url):
            key = url.fragment().removeprefix("embedded/")
            if _valid_section(key) and window._campus_section != key:
                window._campus_section = key
                window.refresh_view()

        view.urlChanged.connect(update)
        window._stack.addWidget(view)
        window._campus_web = view
    window._campus_section = section
    window._switch_tab(2)
    view = window._campus_web
    current = view.url()
    if (view.recovery.ready and address == view.recovery.address and current.host() == "127.0.0.1"
            and current.port() == QUrl(address).port() and current.fragment().startswith("embedded/")):
        view.page().runJavaScript(
            "window.dispatchEvent(new CustomEvent('bridge-route',{detail:" + json.dumps(section) + "}))"
        )
    else:
        view.recovery.failures = 0
        view.recovery.reset_crashes()
        view.recovery.navigate(address)
    return True
