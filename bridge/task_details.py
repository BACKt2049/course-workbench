"""Native task detail and stable card navigation for the studio and floating view."""

from datetime import datetime
from html import escape
import json

from PySide6.QtCore import Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTabWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from .actions import ActionService
from . import task_categories
from .task_service import uid, today_group
from .task_workspace import ACTIONS


def today(t):
    return bool(today_group(t))


class CategoryClassifyThread(QThread):
    """Run one best-effort AI classification pass without blocking the Qt event loop."""

    done = Signal(object)

    def __init__(self, store, config):
        super().__init__()
        self.store = store
        self.config = config

    def run(self):
        from .category_ai import classify_pending_quiet

        try:
            result = classify_pending_quiet(self.store, self.config, limit=8, retry=True)
        except Exception as exc:  # defensively never kill the worker thread
            result = {"message": "AI 分类暂未完成：" + type(exc).__name__}
        self.done.emit(result)


class CategoryManagerDialog(QDialog):
    """Native two-level category manager with a manual AI classification trigger."""

    def __init__(self, parent, store):
        super().__init__(parent)
        self.store = store
        self._thread = None
        self.setWindowTitle("任务分类")
        self.resize(660, 720)
        root = QVBoxLayout(self)
        intro = QLabel(
            "最多两级。内置 AI 优先归入已有分类；分类树为空或没有合适分类时，会根据消息生成一级/二级分类建议。"
            "采用建议会自动创建分类；人工改过的分类不会被覆盖。"
        )
        intro.setWordWrap(True)
        root.addWidget(intro)
        bars = QHBoxLayout()
        self.button_new_root = QPushButton("新增一级分类")
        self.button_new_root.clicked.connect(lambda: self.add_category())
        bars.addWidget(self.button_new_root)
        self.button_ai = QPushButton("AI 生成分类建议")
        self.button_ai.setToolTip("优先归入已有分类，没有合适分类时根据任务消息提出新分类；待确认建议可一键采用")
        self.button_ai.clicked.connect(self.classify)
        bars.addWidget(self.button_ai)
        bars.addStretch(1)
        root.addLayout(bars)
        self.status = QLabel()
        self.status.setWordWrap(True)
        root.addWidget(self.status)
        self.list_widget = QWidget()
        self.list_lay = QVBoxLayout(self.list_widget)
        self.list_lay.setContentsMargins(0, 0, 0, 0)
        self.list_lay.setSpacing(6)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(self.list_widget)
        root.addWidget(scroll, 1)
        close = QPushButton("关闭")
        close.clicked.connect(self.accept)
        root.addWidget(close, alignment=Qt.AlignmentFlag.AlignRight)
        self.refresh()

    def _categories(self):
        with self.store._connect() as db:
            return task_categories.list_categories(db)

    def _notify(self):
        parent = self.parent()
        if hasattr(parent, "data_changed"):
            parent.data_changed.emit()

    def _row(self, category, child=False):
        row = QFrame()
        line = QHBoxLayout(row)
        line.setContentsMargins(12 if child else 4, 5, 4, 5)
        count = category.get("open_count", 0)
        label = QLabel(f"{category['name']}  ·  {count} 项待办")
        label.setTextFormat(Qt.TextFormat.PlainText)
        line.addWidget(label, 1)
        if not child and not category.get("parent_id"):
            add_child = QPushButton("＋二级")
            add_child.clicked.connect(lambda _=False, cid=category["category_id"]: self.add_category(cid))
            line.addWidget(add_child)
        edit = QPushButton("编辑")
        edit.clicked.connect(lambda _=False, row_data=category: self.edit_category(row_data))
        line.addWidget(edit)
        delete = QPushButton("删除")
        delete.clicked.connect(lambda _=False, row_data=category: self.delete_category(row_data))
        line.addWidget(delete)
        return row

    def _pending(self):
        try:
            return [
                task for task in self.store.list_tasks(include_done=False)
                if getattr(task, "category_needs_review", 0)
            ]
        except Exception:
            return []

    def _note_path(self, task, by_id):
        def label(category_id):
            cat = by_id.get(category_id)
            if not cat:
                return ""
            parent = by_id.get(cat.get("parent_id") or "")
            return (parent["name"] + " / " if parent else "") + cat["name"]

        current = label(task.category_id)
        if current:
            return current
        existing = label(task.category_suggestion_id)
        if existing:
            return existing
        if task.category_suggestion_parent:
            return " / ".join(name for name in (task.category_suggestion_parent, task.category_suggestion_child) if name)
        return "未分类"

    def _review_row(self, task, by_id):
        row = QFrame()
        line = QHBoxLayout(row)
        line.setContentsMargins(4, 4, 4, 4)
        path = self._note_path(task, by_id)
        confidence = int(round((task.category_confidence or 0) * 100))
        prefix = "AI 建议新分类" if not task.category_id and task.category_suggestion_parent else "AI 建议"
        label = QLabel(f"{task.title}  ·  {prefix}：{path}" + (f"（{confidence}%）" if confidence else ""))
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        line.addWidget(label, 1)
        adopt = QPushButton("确认" if task.category_id else "采用建议")
        adopt.clicked.connect(lambda _=False, tid=task.task_uuid: self._adopt(tid))
        line.addWidget(adopt)
        view = QPushButton("查看/调整")
        view.clicked.connect(lambda _=False, tid=task.task_uuid: self._open_task(tid))
        line.addWidget(view)
        return row

    def _adopt(self, task_uuid):
        try:
            with self.store.service.transaction() as db:
                task = self.store.service.get(task_uuid, db)
                if task.category_id and not task.category_suggestion_id and not task.category_suggestion_parent:
                    task = self.store.service.change(
                        task_uuid, "edit", {"category_id": task.category_id},
                        expected=task.revision, db=db, actor="user",
                    )
                else:
                    task = task_categories.adopt_suggestion(self.store.service, db, task, actor="user")
        except Exception as exc:
            QMessageBox.warning(self, "分类建议未采用", str(exc))
            return
        self.status.setText("已采用 AI 建议；新分类已创建并归入该分类")
        self.refresh()
        self._notify()

    def _open_task(self, task_uuid):
        try:
            dialog = TaskDialog(self, task_uuid)
            dialog.exec()
        except Exception as exc:
            QMessageBox.warning(self, "任务未打开", str(exc))
        self.refresh()
        self._notify()

    def refresh(self):
        while self.list_lay.count():
            item = self.list_lay.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        categories = self._categories()
        by_id = {row["category_id"]: row for row in categories}
        pending = self._pending()
        if pending:
            review_title = QLabel(f"AI 分类待确认（{len(pending)}）")
            review_title.setStyleSheet("font-weight: 700;")
            self.list_lay.addWidget(review_title)
            for task in pending[:50]:
                self.list_lay.addWidget(self._review_row(task, by_id))
            if len(pending) > 50:
                more = QLabel(f"还有 {len(pending) - 50} 项待确认建议，请先在列表中处理。")
                more.setWordWrap(True)
                self.list_lay.addWidget(more)
            tree_title = QLabel("分类树")
            tree_title.setStyleSheet("font-weight: 700;")
            self.list_lay.addWidget(tree_title)
        if not categories:
            empty = QLabel("还没有分类。可以点「AI 生成分类建议」自动提出一级/二级分类，也可以手动新增。")
            empty.setWordWrap(True)
            self.list_lay.addWidget(empty)
        for root in categories:
            if root.get("parent_id"):
                continue
            self.list_lay.addWidget(self._row(root))
            for child in categories:
                if child.get("parent_id") == root["category_id"]:
                    self.list_lay.addWidget(self._row(child, child=True))
        self.list_lay.addStretch(1)

    def add_category(self, parent_id=""):
        name, ok = QInputDialog.getText(
            self, "新增二级分类" if parent_id else "新增一级分类", "分类名称："
        )
        if not ok or not name.strip():
            return
        try:
            with self.store.service.transaction() as db:
                task_categories.save_category(
                    db, None, 0, {"name": name.strip(), "parent_id": parent_id, "color": "#2267ab"}
                )
        except Exception as exc:
            QMessageBox.warning(self, "分类未保存", str(exc))
            return
        self.status.setText("分类已创建")
        self.refresh()
        self._notify()

    def edit_category(self, category):
        name, ok = QInputDialog.getText(self, "编辑分类", "分类名称：", text=category["name"])
        if not ok or not name.strip():
            return
        try:
            with self.store.service.transaction() as db:
                task_categories.save_category(db, category["category_id"], category["revision"], {"name": name.strip()})
        except Exception as exc:
            QMessageBox.warning(self, "分类未保存", str(exc))
            return
        self.status.setText("分类已更新")
        self.refresh()
        self._notify()

    def delete_category(self, category):
        answer = QMessageBox.question(
            self, "删除分类", f"删除分类「{category['name']}」？已有任务或子分类引用时会被拒绝。"
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            with self.store.service.transaction() as db:
                task_categories.delete_category(db, category["category_id"], category["revision"])
        except Exception as exc:
            QMessageBox.warning(self, "分类未删除", str(exc))
            return
        self.status.setText("分类已删除")
        self.refresh()
        self._notify()

    def classify(self):
        if self._thread and self._thread.isRunning():
            return
        from .auto_todo_worker import read_worker_config

        self.button_ai.setEnabled(False)
        self.status.setText("AI 正在检查待处理任务，请稍候…")
        self._thread = CategoryClassifyThread(self.store, read_worker_config())
        self._thread.done.connect(self._classified)
        self._thread.start()

    def _classified(self, result):
        self.button_ai.setEnabled(True)
        self.status.setText(str((result or {}).get("message") or "AI 分类完成"))
        self.refresh()
        self._notify()

    def reject(self):
        if self._thread and self._thread.isRunning():
            QMessageBox.information(self, "请稍候", "AI 正在分类，请等待完成后再关闭。")
            return
        super().reject()

    def closeEvent(self, event):
        if self._thread and self._thread.isRunning():
            QMessageBox.information(self, "请稍候", "AI 正在分类，请等待完成后再关闭。")
            event.ignore()
            return
        super().closeEvent(event)


def show_category_manager(parent):
    dialog = CategoryManagerDialog(parent, parent.store)
    dialog.exec()
    if hasattr(parent, "data_changed"):
        parent.data_changed.emit()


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
        self.category_parent = QComboBox()
        self.category_child = QComboBox()
        self.category_note = QLabel()
        self.category_note.setWordWrap(True)
        self._categories = []
        form.addRow("一级分类", self.category_parent)
        form.addRow("二级分类", self.category_child)
        form.addRow("", self.category_note)
        self.category_use = QPushButton("采用 AI 建议")
        self.category_use.setVisible(False)
        self.category_use.clicked.connect(self._adopt_category_suggestion)
        form.addRow("", self.category_use)
        self.category_parent.currentIndexChanged.connect(self._sync_category_child)
        self.pin = QCheckBox("置顶任务")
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

    def _sync_category_child(self, _index=0, selected=""):
        parent_id = self.category_parent.currentData() or ""
        children = [c for c in self._categories if c.get("parent_id") == parent_id and parent_id]
        self.category_child.blockSignals(True)
        self.category_child.clear()
        if not parent_id:
            self.category_child.addItem("请先选择一级分类", "")
            self.category_child.setEnabled(False)
        elif not children:
            self.category_child.addItem("该一级分类下暂无二级分类", "")
            self.category_child.setEnabled(False)
        else:
            self.category_child.addItem("只归到一级分类", "")
            for child in children:
                self.category_child.addItem(child["name"], child["category_id"])
            self.category_child.setEnabled(True)
            if selected:
                index = self.category_child.findData(selected)
                if index >= 0:
                    self.category_child.setCurrentIndex(index)
        self.category_child.blockSignals(False)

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
        with self.s.store._connect() as db:
            self._categories = task_categories.list_categories(db)
        by_id = {row["category_id"]: row for row in self._categories}
        category = by_id.get(t.category_id)
        parent_id = (category.get("parent_id") or category["category_id"]) if category else ""
        child_id = category["category_id"] if category and category.get("parent_id") else ""
        self.category_parent.blockSignals(True)
        self.category_parent.clear()
        self.category_parent.addItem("未分类", "")
        for row in self._categories:
            if not row.get("parent_id"):
                self.category_parent.addItem(row["name"], row["category_id"])
        index = self.category_parent.findData(parent_id)
        self.category_parent.setCurrentIndex(index if index >= 0 else 0)
        self.category_parent.blockSignals(False)
        self._sync_category_child(selected=child_id)
        self.category_note.setText(self._category_note_text(t, by_id))
        pending = bool(t.category_needs_review and (
            t.category_id or t.category_suggestion_id or t.category_suggestion_parent
        ))
        self.category_use.setVisible(pending)
        if pending:
            if t.category_suggestion_parent:
                self.category_use.setText("采用建议并创建分类")
            elif t.category_suggestion_id:
                self.category_use.setText("采用建议")
            else:
                self.category_use.setText("确认当前分类")
        self.source.setHtml(evidence_html(self.s, t))
        self.history.setPlainText(
            "\n\n".join(
                f"v{e['revision']}  {e['created_at']}  {e['actor']} · {e['operation']}\n{e['changes']}"
                for e in self.s.related(t.id, "history")
            )
        )
        self.progress()

    def _category_note_text(self, task, by_id):
        def path(category_id):
            cat = by_id.get(category_id)
            if not cat:
                return ""
            parent = by_id.get(cat.get("parent_id") or "")
            return (parent["name"] + " / " if parent else "") + cat["name"]

        if task.category_id:
            confidence = int(round((task.category_confidence or 0) * 100))
            if task.category_source == "ai":
                return f"AI 自动分类（{confidence}%）；修改并保存后会转为人工分类，AI 不会覆盖。"
            if task.category_source == "human":
                return "人工分类，已锁定；内置 AI 不会覆盖。"
        suggestion = path(task.category_suggestion_id)
        if suggestion:
            return f"AI 建议：{suggestion}；拿不准所以未自动写入，可在上方手动选择。"
        if task.category_suggestion_parent:
            proposed = " / ".join(name for name in (task.category_suggestion_parent, task.category_suggestion_child) if name)
            return f"AI 建议新建分类：{proposed}；请在「分类管理」里采用建议并创建分类。"
        return "未分类；内置 AI 会尝试自动归类，拿不准时会留给你确认。"

    def _adopt_category_suggestion(self):
        try:
            with self.s.transaction() as db:
                task = self.s.get(self.t.id, db)
                if task.category_id and not task.category_suggestion_id and not task.category_suggestion_parent:
                    self.s.change(self.t.id, "edit", {"category_id": task.category_id},
                                  expected=task.revision, db=db, actor="user")
                else:
                    task_categories.adopt_suggestion(self.s, db, task, actor="user")
        except Exception as exc:
            QMessageBox.warning(self, "分类建议未采用", str(exc))
            return
        self.reload()
        self.feedback.setText("已采用分类建议，转为人工分类")
        parent = self.parent()
        if hasattr(parent, "data_changed"):
            parent.data_changed.emit()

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
            priority=["high", "normal", "low"][self.priority.currentIndex()], pinned=int(self.pin.isChecked()),
            category_id=(
                (self.category_child.currentData() if self.category_child.isEnabled() else "")
                or self.category_parent.currentData() or ""
            ),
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
    # Stable: pinned tasks always float to the top without changing the chosen sort.
    visible = sorted(visible, key=lambda task: not bool(getattr(task, "pinned", 0)))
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
