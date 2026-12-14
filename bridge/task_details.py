"""Native task detail and stable card navigation for the studio and floating view."""

from datetime import datetime
from html import escape
import json

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QTextBrowser,
    QVBoxLayout,
)

from .actions import ActionService
from .task_service import uid, today_group
from .task_workspace import ACTIONS


def today(t):
    return bool(today_group(t))


def evidence_html(service, task):
    blocks = []
    for row in service.related(task.id, "evidence"):
        fragment = escape(row["fragment"])
        body = escape(row["body"]).replace(
            fragment, f'<span style="background:#f9dc81;color:#202618">{fragment}</span>', 1
        )
        blocks.append(
            f"<b>{escape(row['name'])} · {escape('我' if row['is_self'] else row['sender'] or '未知发送者')} · {escape(row['sent_at'])}</b>"
            f"<p>{body.replace(chr(10), '<br>')}</p>"
        )
    for row in service.related(task.id, "sources"):
        data = json.loads(row["metadata"])
        if data:
            blocks.append(
                f"<b>{escape(row['provider'])} · {escape(row['conversation'])}</b><br>"
                + "<br>".join(
                    escape(str(data.get(k) or ""))
                    for k in ("title", "detail", "starts_at", "deadline", "url", "attachments") if data.get(k)
                )
            )
    empty = "历史任务缺少消息证据" if task.time_origin == "legacy" else "没有保存原文或快照已过期"
    return "<hr>".join(blocks) or empty


class TaskDialog(QDialog):
    def __init__(self, parent, ref):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.s = parent.store.service
        self.actions = ActionService(self.s)
        self.t = self.s.get(ref)
        self.resize(740, 700)
        self.setWindowTitle("任务详情")
        root = QVBoxLayout(self)
        self.summary = QLabel()
        self.summary.setObjectName("TaskSummary")
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setWordWrap(True)
        root.addWidget(self.summary)
        tabs = QTabWidget()
        root.addWidget(tabs)
        edit = QFrame()
        tabs.addTab(edit, "任务")
        form = QFormLayout(edit)
        self.fields = {}
        for key, label in (
            ("title", "任务名称"),
            ("detail", "要求"),
            ("notes", "笔记与验收标准"),
            ("owner", "负责人"),
            ("scheduled_date", "计划日期"),
            ("starts_at", "开始时间"),
            ("deadline", "截止"),
        ):
            if key in ("detail", "notes"):
                field = QPlainTextEdit()
                field.setMaximumHeight(76)
            else:
                field = QLineEdit()
                if key in ("scheduled_date", "starts_at"):
                    field.setPlaceholderText("YYYY-MM-DD" if key == "scheduled_date" else "YYYY-MM-DD HH:MM")
            self.fields[key] = field
            form.addRow(label, field)
        self.priority = QComboBox()
        self.priority.addItems(["高", "普通", "低"])
        self.pin = QCheckBox("固定到浮窗顶部")
        form.addRow("优先级", self.priority)
        form.addRow(self.pin)
        buttons = QHBoxLayout()
        self.button(buttons, "保存修改", self.save)
        for label, action in (
            ("接纳", "accept"),
            ("完成", "complete"),
            ("取消任务", "cancel"),
            ("忽略", "ignore"),
            ("恢复", "restore"),
            ("稍后提醒", "snooze"),
        ):
            self.button(buttons, label, lambda a=action: self.change(a))
        form.addRow(buttons)
        self.source = QTextBrowser()
        self.source.setOpenLinks(False)
        tabs.addTab(self.source, "来源与原文")
        execution = QFrame()
        tabs.addTab(execution, "执行与产物")
        layout = QVBoxLayout(execution)
        row = QHBoxLayout()
        self.button(row, "添加附件", self.attach)
        self.button(row, "打开工作区", self.workspace)
        self.mode = QComboBox()
        self.mode.addItems(list(ACTIONS.values()))
        row.addWidget(self.mode)
        self.button(row, "运行 CLI", self.dispatch)
        self.button(row, "选择交接目标", lambda: open_personal(self.parent(), self.t.task_uuid))
        layout.addLayout(row)
        self.report = QPlainTextEdit()
        self.report.setReadOnly(True)
        layout.addWidget(self.report)
        row = QHBoxLayout()
        self.runs = QComboBox()
        row.addWidget(self.runs)
        self.button(row, "取消执行", lambda: self.actions.cancel(self.runs.currentData()))
        self.button(row, "刷新结果", self.reload)
        layout.addLayout(row)
        row = QHBoxLayout()
        self.artifacts = QComboBox()
        row.addWidget(self.artifacts)
        self.button(row, "定位成果", self.locate)
        self.button(row, "验收通过", lambda: self.review(True))
        self.button(row, "退回", lambda: self.review(False))
        layout.addLayout(row)
        self.history = QPlainTextEdit()
        self.history.setReadOnly(True)
        hpage = QFrame()
        hlayout = QVBoxLayout(hpage)
        hlayout.addWidget(self.history)
        self.button(hlayout, "撤销最近一次编辑或状态操作", lambda: self.change("undo"))
        tabs.addTab(hpage, "变更历史")
        for page in (edit, execution, hpage):
            page.setObjectName("TaskPanel")
            page.setAutoFillBackground(True)
        self.feedback = QLabel()
        self.feedback.setTextFormat(Qt.TextFormat.PlainText)
        root.addWidget(self.feedback)
        self.button(root, "重新载入当前版本", self.reload)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.progress)
        self.timer.start(1500)
        self.reload()

    def button(self, row, label, fn):
        b = QPushButton(label)
        b.setAutoDefault(False)
        if label in ("保存修改", "选择交接目标", "验收通过"):
            b.setProperty("primary", True)

        def click():
            try:
                self.feedback.clear()
                fn()
            except Exception as exc:
                self.feedback.setText(f"未完成操作 · {exc}")

        b.clicked.connect(click)
        row.addWidget(b)

    def reload(self):
        self.t = t = self.s.get(self.t.id)
        labels = {
            "todo": "待办",
            "done": "已完成",
            "doing": "进行中",
            "cancelled": "已取消",
            "review": "待验收",
            "candidate": "待确认",
            "accepted": "已接纳",
            "ignored": "已忽略",
            "unknown": "未知",
            "required": "需交付",
            "pending": "待交付",
            "delivered": "已交付",
            "confirmed": "已确认交付",
            "submitted": "已提交",
            "not_submitted": "未提交",
            "graded": "已批改",
            "returned": "退回",
            "withdrawn": "已撤回",
            "message": "消息推断",
            "manual": "手动",
            "user": "人工修改",
            "legacy": "历史数据",
            "minute": "分钟",
            "date": "日期",
            "review_time": "待核对",
        }

        def label(k):
            return labels.get(k, k)

        delivery = f"    ·    {label(t.delivery_status)}" if t.delivery_status != "none" else ""
        platform = f"    ·    平台 {label(t.submission_status)}" if t.source_platform == "course" else ""
        self.summary.setText(
            f"{t.source_title or '本地'}    ·    v{t.revision}    ·    {label(t.decision)} / {label(t.status)}"
            f"{delivery}{platform}    ·    时间依据 {label(t.time_origin)} {label('review_time' if t.due_precision == 'review' else t.due_precision)}"
        )
        for key, w in self.fields.items():
            (w.setText if isinstance(w, QLineEdit) else w.setPlainText)(getattr(t, key))
        self.priority.setCurrentIndex(["high", "normal", "low"].index(t.priority))
        self.pin.setChecked(bool(t.pinned))
        self.source.setHtml(evidence_html(self.s, t))
        self.history.setPlainText(
            "\n\n".join(
                f"v{e['revision']}  {e['created_at']}  {e['actor']} · {e['operation']}\n{e['changes']}"
                for e in self.s.related(t.id, "history")
            )
        )
        self.progress()

    def change(self, action, fields=None):
        self.s.change(self.t.id, action, fields, expected=self.t.revision)
        self.reload()
        self.parent().data_changed.emit()
        self.feedback.setText("已保存")

    def save(self):
        values = {
            k: w.text() if isinstance(w, QLineEdit) else w.toPlainText() for k, w in self.fields.items()
        }
        values.update(
            priority=["high", "normal", "low"][self.priority.currentIndex()], pinned=int(self.pin.isChecked())
        )
        self.change("edit", {k: v for k, v in values.items() if v != getattr(self.t, k)})

    def attach(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择要复制的任务材料")
        if path:
            self.actions.builder.attach(self.t.id, path, self.t.revision)
            self.reload()

    def workspace(self):
        folder, _ = self.actions.builder.export(self.t.id, self.t.revision, open_only=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def dispatch(self):
        self.actions.start(self.t.id, self.t.revision, list(ACTIONS)[self.mode.currentIndex()], uid())
        self.progress()

    def locate(self):
        with self.s.store._connect() as db:
            _, path = self.actions.artifact(self.t.id, self.artifacts.currentData(), db)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent)))

    def review(self, ok):
        self.actions.review(self.t.id, self.t.revision, self.artifacts.currentData(), ok)
        self.reload()
        self.parent().data_changed.emit()

    def progress(self):
        lines = ["附件  " + "、".join(a["name"] for a in self.s.related(self.t.id, "attachments"))]
        selected = self.runs.currentData(), self.artifacts.currentData()
        self.runs.clear()
        self.artifacts.clear()
        for raw in self.s.related(self.t.id, "runs"):
            r = self.actions.get(raw["run_id"])
            self.runs.addItem(f"{r['created_at']} · {r['status']}", r["run_id"])
            lines.append(
                f"{r['created_at']} · {r['action']} · 输入 v{r['input_revision']} · 进程 {r['status']}"
                f" {'输入版本已过期' if r['stale'] else ''}\n{r['progress']} {r['error']}"
            )
        for a in self.s.related(self.t.id, "artifacts"):
            self.artifacts.addItem(f"{a['path'].split('/')[-1]} · {a['decision']}", a["artifact_id"])
            lines.append(f"{a['path']} · {a['verification']} · {a['decision']}")
        for w, prev in zip((self.runs, self.artifacts), selected):
            if prev and w.findData(prev) >= 0:
                w.setCurrentIndex(w.findData(prev))
        text = "\n".join(lines)
        if text != self.report.toPlainText():
            self.report.setPlainText(text)
        if self.s.get(self.t.id).revision != self.t.revision:
            self.feedback.setText("任务已更新，请重新载入后操作。未保存的编辑仍在此页。")


def open_personal(parent, ref):
    if hasattr(parent,"open_personal"):
        parent.open_personal(ref)
    else:
        from .workbench_cli import open_web
        QDesktopServices.openUrl(QUrl(open_web(parent.store,embed=True)+"#handoff/"+ref))


def show_details(parent, ref, *, force_native=False):
    if not force_native and hasattr(parent, "open_task_detail"):
        if parent.open_task_detail(ref) is not False:
            return
    dlg = TaskDialog(parent, ref)
    dlg.show()
    dlg.raise_()


CARD_PAGE_SIZE = 40


def _card_page(parent, layout, items):
    """Only create Qt widgets for the current slice, including in the floating view."""
    search = getattr(parent, "_m_search", None)
    scope = (parent._filter, parent._platform_filter, getattr(parent, "_sort_mode", ""),
             search.text() if search else "")
    if getattr(parent, "_page_scope", None) != scope:
        parent._page_scope = scope
        parent._card_page = 0
        parent._scroll.verticalScrollBar().setValue(0)
    count = max(1, (len(items) + CARD_PAGE_SIZE - 1) // CARD_PAGE_SIZE)
    parent._card_page = min(parent._card_page, count - 1)
    pager = getattr(parent, "_card_pager", None)
    if count == 1:
        if pager:
            layout.removeWidget(pager)
            pager.hide()
        return items, 0
    if pager is None:
        pager = parent._card_pager = QFrame()
        line = QHBoxLayout(pager)
        line.setContentsMargins(0, 2, 0, 2)
        pager.prev = QPushButton("上一页")
        pager.next = QPushButton("下一页")
        pager.page = QSpinBox()
        pager.page.setAccessibleName("当前任务页")
        pager.page.setKeyboardTracking(False)
        for control in (pager.prev, pager.page, pager.next):
            line.addWidget(control)

        def turn(number):
            parent._card_page = number - 1
            parent._scroll.verticalScrollBar().setValue(0)
            parent.refresh_view()

        pager.prev.clicked.connect(pager.page.stepDown)
        pager.next.clicked.connect(pager.page.stepUp)
        pager.page.valueChanged.connect(turn)
    if layout.indexOf(pager) < 0:
        layout.insertWidget(0, pager)
    pager.page.blockSignals(True)
    pager.page.setRange(1, count)
    pager.page.setValue(parent._card_page + 1)
    pager.page.setSuffix(f" / {count}")
    pager.page.blockSignals(False)
    pager.prev.setEnabled(parent._card_page > 0)
    pager.next.setEnabled(parent._card_page < count - 1)
    pager.show()
    start = parent._card_page * CARD_PAGE_SIZE
    return items[start:start + CARD_PAGE_SIZE], 1


def render_cards(parent, layout, visible, card_type, *, compact=False, scale=1.0):
    visible, offset = _card_page(parent, layout, visible)
    bar = parent._scroll.verticalScrollBar()
    position = bar.value()
    cards = getattr(parent, "_task_cards", {})
    current = {}
    minute = datetime.now().strftime("%Y%m%d%H%M")
    for idx, t in enumerate(visible, start=offset):
        key = (
            t.task_uuid,
            t.revision,
            parent._theme_id,
            compact,
            scale,
            minute if t.deadline or t.scheduled_date else "",
        )
        card = cards.pop(key, None)
        if not card:
            card = card_type(t, compact=compact, scale=scale, theme_id=parent._theme_id)

            def mutate(action, task=t):
                from .task_service import Conflict

                try:
                    parent.store.service.change(task.id, action, expected=task.revision)
                except Conflict:
                    QMessageBox.warning(parent, "任务已变化", "已刷新，请核对任务状态后重试。")
                parent.data_changed.emit()

            card.toggled.connect(lambda _, done, fn=mutate: fn("complete" if done else "restore"))
            card.deleted.connect(lambda _, fn=mutate: fn("ignore"))
            card.open_task.connect(lambda ref: show_details(parent, ref))
            card.handoff.connect(lambda ref: open_personal(parent,ref))
            if hasattr(parent, "focus_task") and t.decision == "accepted" and t.status not in ("done", "cancelled", "ignored"):
                focus = QPushButton("⏱")
                focus.setToolTip("进入专注")
                focus.setFixedWidth(28)
                focus.setStyleSheet("padding: 2px; font-size: 15px")
                focus.clicked.connect(lambda _, tid=t.task_uuid: parent.focus_task(tid))
                card.layout().insertWidget(2, focus)
        if layout.indexOf(card) != idx:
            layout.removeWidget(card)
            layout.insertWidget(idx, card)
        current[key] = card
    for old in cards.values():
        layout.removeWidget(old)
        old.hide()
        old.setParent(None)
        old.deleteLater()
    parent._task_cards = current
    empty = getattr(parent, "_empty_tasks_label", None)
    if not visible and empty is None:
        empty = parent._empty_tasks_label = QLabel("当前视图没有匹配的任务")
        empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.insertWidget(0, empty)
    elif visible and empty is not None:
        layout.removeWidget(empty)
        empty.deleteLater()
        parent._empty_tasks_label = None
    layout.activate()
    bar.setValue(position)
