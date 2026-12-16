"""Native focus view. Its one-second clock only reads the in-memory snapshot."""

from sqlite3 import Error as DatabaseError
from uuid import uuid4

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics
from PySide6.QtWidgets import (
    QApplication, QComboBox, QHBoxLayout, QLabel, QLineEdit, QProgressBar,
    QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

from . import timer_engine as engine
from .campus_theme import PALETTE
from .task_api import TaskAPI
from .task_service import Conflict


class _Caption(QLabel):
    def __init__(self, line):
        super().__init__()
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        line.addWidget(self, 1)

    def display(self, text):
        self.setToolTip(text)
        self.setText(self.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, self.width()))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.display(self.toolTip())


class FocusPanel(QWidget):
    changed = Signal()
    layout_changed = Signal()

    def __init__(self, store):
        super().__init__()
        self.api = TaskAPI(store, local=True)
        self.tasks = {}
        self.task = None
        self.current = None
        self.selected = None
        self.running = None
        self.upcoming_routine = None
        self.routines = []
        self.previous = {}
        self.alerted = set()
        self.setObjectName("FocusPanel")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.minutes = 25
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 5, 8, 4)
        root.setSpacing(2)

        def row(layout, spacing=4):
            line = QHBoxLayout()
            line.setSpacing(spacing)
            layout.addLayout(line)
            return line

        def button(line, label, slot=None, tip="", size=0):
            btn = QPushButton(label)
            if slot:
                btn.clicked.connect(slot)
            btn.setToolTip(tip or label)
            btn.setAccessibleName(tip or label)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            if size:
                btn.setFixedSize(size, size)
            else:
                btn.setFixedHeight(24)
                btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            line.addWidget(btn)
            return btn

        def section(height):
            box = QWidget()
            box.setFixedHeight(height)
            root.addWidget(box)
            layout = QVBoxLayout(box)
            layout.setContentsMargins(0, 2, 0, 2)
            layout.setSpacing(2)
            box.hide()
            return box, layout

        top = row(root)
        self.badge = QLabel("⏱")
        self.badge.setFixedSize(32, 32)
        self.badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.badge.setStyleSheet("background:#014c83;color:white;border-radius:10px;font-size:19px")
        self.dot = QLabel(self.badge)
        self.dot.setGeometry(22, 2, 8, 8)
        top.addWidget(self.badge)
        self.title = _Caption(top)
        self.title.setStyleSheet("font-size:14px;font-weight:700")
        self.due_chip = QLabel()
        self.due_chip.setFixedHeight(21)
        top.addWidget(self.due_chip)
        top.addStretch()
        self.pill_btn = button(top, "—", tip="收为悬浮球", size=24)
        self.hide_btn = button(top, "×", tip="隐藏浮窗", size=24)

        controls = row(root)
        self.active = _Caption(controls)
        self.active.setStyleSheet("font-size:12px")
        self.clock = QLabel()
        controls.addWidget(self.clock)
        self.start_btn = button(controls, "▶", self.toggle_timer, "开始专注", 32)
        self.start_btn.setObjectName("FocusStart")
        self.complete_btn = button(controls, "✓", lambda: self.act("complete"), "完成子任务", 28)
        self.drawer_btn = button(controls, "▾", self.toggle_drawer, "快捷工具与窗口控制", 28)
        self.drawer_btn.setCheckable(True)
        self.time_bar, self.done_bar = QProgressBar(), QProgressBar()
        root.addWidget(self.time_bar)

        self.drawer, tools = section(44)
        actions = row(tools, 2)
        self.prev_btn = button(actions, "◀", lambda: self.move_task(-1), "上一任务")
        self.next_btn = button(actions, "▶", lambda: self.move_task(1), "下一任务")
        self.budgets = {n: button(actions, f"{n}m", lambda _, n=n: self.set_budget(n))
                        for n in (5, 25, 45, 60)}
        for n, btn in self.budgets.items():
            btn.setCheckable(True)
            btn.setChecked(n == self.minutes)
        self.workspace_btn = button(actions, "📂", self.open_workspace, "打开工作区")
        self.list_btn = button(actions, "清单", tip="切回清单")
        self.routine_btn = button(actions, "常", self.toggle_routines, "今日日常打卡")
        self.routine_btn.setCheckable(True)
        self.main_btn = button(actions, "主", tip="打开主窗口")
        self.expand = button(actions, "＋子任务", self.toggle_editor, "管理子任务")
        self.expand.setCheckable(True)
        self.message = _Caption(row(tools))
        self.message.setStyleSheet("font-size:11px")
        self.routine_box, rt_layout = section(136)
        rt_entry = row(rt_layout)
        self.routine_input = QLineEdit()
        self.routine_input.setPlaceholderText("快录日常：每天喝2杯水 / 周三14:30开组会 · 回车")
        self.routine_input.returnPressed.connect(self.add_routine)
        rt_entry.addWidget(self.routine_input, 1)
        self.routine_add_btn = button(rt_entry, "添加", self.add_routine, "添加日常")
        self.routine_add_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.routine_add_btn.setFixedWidth(44)
        self.routine_scroll = QScrollArea()
        self.routine_scroll.setWidgetResizable(True)
        self.routine_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self.routine_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.routine_list_host = QWidget()
        self.routine_list_host.setObjectName("RoutineListHost")
        self.routine_list_lay = QVBoxLayout(self.routine_list_host)
        self.routine_list_lay.setContentsMargins(0, 2, 2, 2)
        self.routine_list_lay.setSpacing(4)
        self.routine_scroll.setWidget(self.routine_list_host)
        rt_layout.addWidget(self.routine_scroll, 1)
        self.editor, layout = section(98)
        layout.addWidget(self.done_bar)
        entry = row(layout)
        self.input = QLineEdit()
        self.input.setPlaceholderText("子任务标题 · 回车添加")
        self.input.returnPressed.connect(self.add)
        entry.addWidget(self.input, 1)
        self.add_btn = button(entry, "添加", self.add)
        order = row(layout)
        self.choices = QComboBox()
        self.choices.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.choices.setAccessibleName("选择要排序或删除的子任务")
        order.addWidget(self.choices, 1)
        self.up = button(order, "↑", lambda: self.reorder(-1))
        self.down = button(order, "↓", lambda: self.reorder(1))
        self.delete = button(order, "删除", lambda: self.act("delete", subtask_id=self.choices.currentData()))
        self.choices.currentIndexChanged.connect(self.order_buttons)
        self.apply_palette(PALETTE)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(1000)

    def apply_palette(self, palette):
        self.clock_color = palette["title"]
        light = QColor(palette["panel_bg"]).lightness() > 128
        self.overdue_color = "#a02823" if light else "#ff94a3"
        self.soon_color = "#834500" if light else "#ffcb80"
        self.chip_bg = (palette["accent_soft"] if palette["btn_bg"].lower() == palette["panel_bg"].lower()
                        else palette["btn_bg"])
        accent = palette["accent"]
        ink = "#061728" if QColor(accent).green() >= 160 else "#ffffff"
        self.badge.setStyleSheet(f"background:{accent};color:{ink};border-radius:10px;font-size:19px")
        self.setStyleSheet(f"""
            #FocusPanel {{ background:{palette['panel_bg']}; border-radius:15px; }}
            #RoutineListHost, QScrollArea {{ background:transparent; border:0; }}
            QLabel {{ background:transparent; color:{palette['text']}; }}
            QLineEdit {{ background:{palette['input_bg']}; color:{palette['text']};
                         border:1px solid {palette['input_border']}; border-radius:7px; padding:2px 6px; font-size:11px; }}
            QPushButton {{ padding:0 2px; border:0; border-radius:9px; font-size:11px;
                           background:{self.chip_bg}; color:{palette['btn_text']}; }}
            QPushButton:hover {{ background:{palette['btn_hover']}; }}
            QPushButton:checked, #FocusStart, QPushButton[rtPrimary="true"] {{ background:{accent}; color:{ink}; }}
            #FocusStart {{ border-radius:16px; font-size:15px; }}
            QPushButton:disabled {{ background:{self.chip_bg}; color:{palette['muted']}; }}
        """)
        for bar, color in ((self.time_bar, accent), (self.done_bar, "#15956e")):
            bar.setRange(0, 100)
            bar.setFixedHeight(3)
            bar.setTextVisible(False)
            bar.setStyleSheet(f"""
                QProgressBar {{border:0;background:{palette['accent_soft']};}}
                QProgressBar::chunk {{background:{color};}}
            """)
        self.tick()

    def toggle_drawer(self):
        opened = self.drawer_btn.isChecked()
        self.drawer.setVisible(opened)
        self.drawer_btn.setText("▴" if opened else "▾")
        if not opened:
            self.expand.setChecked(False)
            self.routine_btn.setChecked(False)
            self.editor.setVisible(False)
            self.routine_box.setVisible(False)
            self.expand.setText("＋子任务")
        self.layout_changed.emit()

    def toggle_routines(self):
        opened = self.routine_btn.isChecked()
        if opened:
            if not self.drawer_btn.isChecked():
                self.drawer_btn.setChecked(True)
                self.drawer.setVisible(True)
                self.drawer_btn.setText("▴")
            self.expand.setChecked(False)
            self.editor.setVisible(False)
            self.expand.setText("＋子任务")
            self._render_routines()
        self.routine_box.setVisible(opened)
        self.layout_changed.emit()

    def toggle_editor(self):
        opened = self.expand.isChecked()
        if opened:
            self.routine_btn.setChecked(False)
            self.routine_box.setVisible(False)
        self.editor.setVisible(opened)
        self.expand.setText("－收起" if opened else "＋子任务")
        self.layout_changed.emit()

    def set_budget(self, minutes):
        self.minutes = minutes
        for n, btn in self.budgets.items():
            btn.setChecked(n == minutes)
        self.tick()

    def refresh(self):
        state = self.api.request("GET", "/api/v1/timer/state")
        self.running = state["running"]
        self.upcoming_routine = state.get("upcoming_routine")
        rt_payload = self.api.request("GET", "/api/v1/routines")
        self.routines = rt_payload.get("today_routines", [])
        rt_stats = rt_payload.get("stats") or {}
        rt_total = int(rt_stats.get("today_total") or 0)
        rt_done = int(rt_stats.get("today_done") or 0)
        self.routine_btn.setToolTip(
            f"今日日常打卡 ({rt_done}/{rt_total})" if rt_total else "今日日常打卡（暂无规则，点击添加）"
        )
        self._render_routines()
        self.tasks = {t["task_uuid"]: t for t in state["tasks"]
                      if t["status"] != "done" or t["delivery_status"] == "pending"
                      or t["task_uuid"] == (state["recommended"] or {}).get("task_id")}
        self.recommendation = state["recommended"] or {}
        locked = self.tasks.get(self.selected)
        self.select(self.selected if locked and locked["status"] not in ("done", "cancelled", "ignored") else None)

    def _render_routines(self):
        while self.routine_list_lay.count():
            item = self.routine_list_lay.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        if not self.routines:
            empty = QLabel("今日暂无日常 · 上方输入“每天喝2杯水”回车添加")
            empty.setStyleSheet("font-size:11px;padding:6px 2px;")
            self.routine_list_lay.addWidget(empty)
            self.routine_list_lay.addStretch(1)
            return
        for r in self.routines:
            row_w = QWidget()
            hl = QHBoxLayout(row_w)
            hl.setContentsMargins(2, 1, 2, 1)
            hl.setSpacing(4)
            done = r["today_status"] == "done"
            skipped = r["today_status"] == "skipped"
            multi = int(r["target_count"]) > 1
            prefix = "✓ " if done else "· " if skipped else (r["time_of_day"] + " " if r["time_of_day"] else "")
            cap = _Caption(hl)
            cap.setStyleSheet("font-size:12px;" + ("text-decoration:line-through;" if done else "font-weight:600;"))
            cap.display(prefix + r["title"])
            tip = r["cadence_label"] + (f" · 连胜 {r['streak']} 天" if r["streak"] else "")
            cap.setToolTip(f"{r['title']}（{tip}）")
            if multi:
                cnt = QLabel(f"{r['today_count']}/{r['target_count']}{r['unit']}")
                cnt.setStyleSheet(f"font-size:11px;padding:1px 5px;border-radius:7px;background:{self.chip_bg};")
                hl.addWidget(cnt)
            rid = r["routine_id"]
            if skipped:
                act_btn = QPushButton("恢复")
                act_btn.clicked.connect(lambda _=False, i=rid: self.checkin_routine(i, status="reset"))
            elif done:
                act_btn = QPushButton("已完成")
                act_btn.clicked.connect(lambda _=False, i=rid: self.checkin_routine(i, status="reset"))
            elif multi:
                act_btn = QPushButton("+1")
                act_btn.setProperty("rtPrimary", True)
                act_btn.clicked.connect(lambda _=False, i=rid: self.checkin_routine(i, delta=1))
            else:
                act_btn = QPushButton("打卡")
                act_btn.setProperty("rtPrimary", True)
                act_btn.clicked.connect(lambda _=False, i=rid: self.checkin_routine(i, status="done"))
            act_btn.setFixedHeight(22)
            act_btn.setMinimumWidth(42)
            act_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            hl.addWidget(act_btn)
            self.routine_list_lay.addWidget(row_w)
        self.routine_list_lay.addStretch(1)

    def checkin_routine(self, routine_id, *, delta=None, status=None):
        body = {"expected_revision": 0}
        if status is not None:
            body["status"] = status
        else:
            body["delta"] = 1 if delta is None else delta
        try:
            self.api.request("POST", f"/api/v1/routines/{routine_id}/checkin", body, str(uuid4()))
        except (OSError, DatabaseError, ValueError, KeyError):
            self.message.display("日常打卡失败，请重试")
            return False
        self.refresh()
        self.changed.emit()
        return True

    def add_routine(self):
        text = self.routine_input.text().strip()
        if not text:
            self.message.display("请输入日常名称，如：每天喝2杯水")
            return False
        try:
            self.api.request("POST", "/api/v1/routines", {"expected_revision": 0, "text": text}, str(uuid4()))
        except (OSError, DatabaseError, ValueError, KeyError) as exc:
            self.message.display(str(exc) or "添加日常失败")
            return False
        self.routine_input.clear()
        self.refresh()
        self.changed.emit()
        return True

    def move_task(self, step):
        ids = list(self.tasks)
        if ids and self.task:
            self.select(ids[(ids.index(self.task["task_uuid"]) + step) % len(ids)])

    def select(self, tid):
        self.selected = tid
        tid = tid or self.recommendation.get("task_id") or next(iter(self.tasks), None)
        if self.task and tid != self.task["task_uuid"]:
            self.input.clear()
        self.task = self.tasks.get(tid)
        self.prev_btn.setEnabled(len(self.tasks) > 1)
        self.next_btn.setEnabled(len(self.tasks) > 1)
        self.workspace_btn.setEnabled(bool(self.task))
        editable = bool(self.task and self.task["status"] != "done")
        self.expand.setEnabled(editable)
        self.editor.setEnabled(editable)
        hint = "切换到清单，添加第一条任务"
        if self.task:
            hint = self.recommendation.get("reason", "") if tid == self.recommendation.get("task_id") else "手动选择"
        self.message.display(hint)
        old = self.choices.currentData()
        self.choices.clear()
        for sub in (self.task or {}).get("subtasks", []):
            self.choices.addItem(("✓ " if sub["done"] else "○ ") + sub["title"], sub["subtask_id"])
        self.choices.setCurrentIndex(max(0, self.choices.findData(old)))
        self.order_buttons()
        self.tick()

    def order_buttons(self):
        pos = self.choices.currentIndex()
        self.up.setEnabled(pos > 0)
        self.down.setEnabled(0 <= pos < self.choices.count() - 1)
        self.delete.setEnabled(pos >= 0)

    def reorder(self, step):
        if not self.task:
            return
        ids = [s["subtask_id"] for s in self.task["subtasks"]]
        i = self.choices.currentIndex()
        if i < 0 or not (0 <= i + step < len(ids)):
            return
        ids[i], ids[i + step] = ids[i + step], ids[i]
        self.act("reorder", order=ids)

    def post(self, route, body):
        if not self.task:
            return None
        try:
            return self.api.request("POST", f"/api/v1/tasks/{self.task['task_uuid']}/{route}",
                                    dict(body, expected_revision=self.task["revision"]), str(uuid4()))
        except Conflict:
            self.refresh()
            self.message.display("任务已变化，请核对后重试")
        except (OSError, DatabaseError, ValueError, KeyError):
            self.message.display("操作失败，请检查输入和任务状态")
        if self.drawer.isHidden():
            self.drawer_btn.click()

    def open_workspace(self):
        self.post("workspace", {"open": True})

    def act(self, action, **fields):
        if not self.task:
            return False
        if action in ("start", "quick_start", "pause", "complete") and not self.can_run:
            return False
        if action in ("start", "pause", "complete"):
            if not self.current:
                return False
            fields["subtask_id"] = self.current["subtask_id"]
        if self.post("subtasks", dict(action=action, **fields)):
            self.refresh()
            self.changed.emit()
            return True
        return False

    def add(self):
        if self.input.text().strip() and self.act("add", title=self.input.text(), duration_seconds=self.minutes * 60):
            self.input.clear()

    def toggle_timer(self):
        if not self.current:
            self.act("quick_start", duration_seconds=self.minutes * 60)
            return
        self.act("pause" if self.current["started_at"] else "start")

    @property
    def can_run(self):
        return bool(self.task and self.task.get("decision") == "accepted"
                    and self.task["status"] not in ("candidate", "done", "cancelled", "ignored"))

    def check_crossings(self, values):
        self.alerted.intersection_update(values)
        crossed = {key for key, value in values.items() if self.previous.get(key, 0) > 0 >= value}
        if crossed - self.alerted and QApplication.platformName() != "offscreen":
            QApplication.beep()
        self.alerted.update(key for key, value in values.items() if value <= 0)
        self.previous = values

    def _style_clock(self, text, color):
        # Reserve space for all three controls and the summary even at 360px.
        font = QFont("Consolas")
        font.setBold(True)
        font.setPixelSize(24)
        if QFontMetrics(font).horizontalAdvance(text) > 200:
            font.setPixelSize(20)
            width = QFontMetrics(font).horizontalAdvance(text)
            if width > 200:
                font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 20000 / width)
        if font != self.clock.font():
            self.clock.setFont(font)
        style = f"color:{color}"
        if style != self.clock.styleSheet():
            self.clock.setStyleSheet(style)

    def tick(self):
        now = engine.now_beijing().timestamp()
        task = self.task or {}
        state = engine.evaluate_focus_state(task, task.get("subtasks", []), now)
        remaining = state["remaining_seconds"]
        values = {}
        if self.running:
            sub = self.running
            values[(sub["subtask_id"], sub["started_at"], sub["duration_seconds"])] = engine.subtask_remaining(sub, now)
        if remaining is not None:
            values[(task["task_uuid"], task["deadline"])] = remaining
        self.check_crossings(values)
        routine = getattr(self, "upcoming_routine", None)
        routine_due = engine.parse_timestamp((routine or {}).get("today_due_at"), None)
        routine_left = (routine_due - now) if routine_due is not None else None
        use_routine_clock = bool(routine and routine_left is not None and not self.task)
        if use_routine_clock:
            self.title.display(f"日常 · {routine['title']}")
        else:
            self.title.display(task.get("title", "暂无待办"))
        self.title.setMaximumWidth(self.title.fontMetrics().horizontalAdvance(self.title.toolTip()) + 2)
        self.current = sub = state["active_subtask"]
        running = bool(sub and sub["started_at"])
        timed = running or bool(sub and sub["elapsed_seconds"] > 0)
        due_color = self.overdue_color if state["overdue"] else self.soon_color if state["near_deadline"] else self.clock_color
        chip = "计时中" if running else "已暂停" if timed else "自由专注"
        if remaining is not None:
            chip = "已逾期" if state["overdue"] else "临近截止" if state["near_deadline"] else "自动倒计时"
            if timed:
                chip = ("超时 " if state["overdue"] else "距截止 ") + engine.format_duration(abs(remaining))[:-3]
        elif routine and routine_left is not None and not timed:
            chip = f"日常 {routine['time_of_day']}"
            if routine_left <= 0:
                due_color = self.overdue_color
            elif routine_left <= 900:
                due_color = self.soon_color
        self.due_chip.setText(chip)
        style = f"color:{due_color};background:{self.chip_bg};border-radius:9px;padding:0 5px;font-size:11px"
        if style != self.due_chip.styleSheet():
            self.due_chip.setStyleSheet(style)
        left = engine.subtask_remaining(sub, now) if sub else self.minutes * 60
        progress = 0
        if timed or (remaining is None and not use_routine_clock):
            text = engine.format_duration(abs(left)).removeprefix("00:")
            color = self.overdue_color if left <= 0 else self.clock_color
            if timed:
                progress = 100 - 100 * left / max(1, sub["duration_seconds"])
        elif use_routine_clock:
            left = routine_left
            color = due_color
            text = engine.format_duration(abs(left))
        else:
            left, progress, color = remaining, state["time_progress"], due_color
            text = engine.format_duration(abs(left))
        if left <= 0:
            text = "超时 " + text
        self.clock.setText(text)
        self._style_clock(text, color)
        dot = "#ff6a72" if left <= 0 or state["overdue"] else "#ffbf52" if state["near_deadline"] else "#50f5a3"
        self.dot.setVisible(running or state["near_deadline"] or state["overdue"] or left <= 0)
        style = f"background:{dot};border-radius:4px"
        if style != self.dot.styleSheet():
            self.dot.setStyleSheet(style)
        self.time_bar.setValue(min(100, max(0, int(progress))))
        self.done_bar.setValue(int(100 * state["done"] / max(1, state["total"])))
        self.start_btn.setEnabled(self.can_run)
        self.complete_btn.setEnabled(self.can_run and bool(sub))
        self.complete_btn.setVisible(self.can_run and bool(sub))
        self.start_btn.setText("⏸" if running else "▶")
        tip = "暂停" if running else "开始子任务" if sub else f"立即专注 {self.minutes}m"
        self.start_btn.setAccessibleName(tip)
        self.start_btn.setToolTip(tip)
        if not self.can_run:
            if use_routine_clock:
                label = f"今日日常 · {routine['cadence_label']}（在工作台打卡）"
            else:
                label = "请先接纳任务" if task else "展开快捷栏，切换到清单添加任务"
            if task.get("status") == "done":
                label = "工作已完成，请核对交付状态"
        elif sub:
            index = task["subtasks"].index(sub) + 1
            label = f"{'▶' if running else '○'} {sub['title']} · 子任务 {index}/{state['total']}"
        elif remaining is not None:
            label = f"截止 {task['deadline'][5:16].replace('T', ' ')} · 点击 ▶ 开始 {self.minutes}m 专注"
        elif routine and routine_left is not None:
            label = f"下项日常 {routine['time_of_day']} {routine['title']} · 点击 ▶ 专注 {self.minutes}m"
        else:
            label = f"点击 ▶ 直接进入 {self.minutes} 分钟专注"
        self.active.display(label)
