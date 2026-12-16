"""Shared Qt components for the studio and QQ desktop clients."""

from bridge.json_files import read_object, write_json
from typing import Any

from PySide6.QtCore import QEvent, QPoint, QRect, QRectF, Qt, QVariantAnimation, QEasingCurve, Signal
from PySide6.QtGui import QFont, QLinearGradient, QColor, QPainter, QPen, QAction
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QFrame, QGraphicsDropShadowEffect, QHBoxLayout, QLabel, QLineEdit,
    QMenu, QMainWindow, QPushButton, QScrollArea, QSizePolicy, QSystemTrayIcon, QVBoxLayout, QWidget,
)


def select_button(items, selected):
    for key, button in items:
        active = key == selected
        if button.property("active") != active:
            button.setProperty("active", active)
            button.style().unpolish(button)
            button.style().polish(button)


class DesktopWindowBase(QMainWindow):
    def _switch_tab(self, index: int) -> None:
        self._stack.setCurrentIndex(index)
        select_button(enumerate(self._nav_btns), index)
        self.refresh_view()


class FloatingWidgetBase(QWidget):
    """Subclasses supply their task store, palette and scan controls."""

    RESIZE_MARGIN = 14
    ZOOM_MIN, ZOOM_MAX, ZOOM_STEP = 0.85, 1.40, 0.10

    def _build_widget(self, saved, title, icon, ring, filters, *, qq=False):
        self._qq = qq
        self._zoom: float = max(
            self.ZOOM_MIN,
            min(self.ZOOM_MAX, round(float(saved.get("zoom") or 1.0), 2)),
        )
        init_w = max(self.MIN_SIZE[0], int(saved.get("width") or self.DEFAULT_SIZE[0]))
        init_h = max(self.MIN_SIZE[1], int(saved.get("height") or self.DEFAULT_SIZE[1]))
        self._saved_pos: tuple[int, int] | None = (
            (int(saved["x"]), int(saved["y"]))
            if saved.get("x") is not None and saved.get("y") is not None
            else None
        )

        self._pinned = True
        self._filter = filters[0][0]
        self._add_high = False
        self._drag_offset: QPoint | None = None
        self._resize_edges: str = ""
        self._resize_start_global: QPoint | None = None
        self._resize_start_geo: QRect | None = None

        self.setWindowTitle(title + (" · 置顶小浮窗" if qq else " · 桌面小浮窗"))
        self.setWindowIcon(icon)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setMouseTracking(True)
        self.setMinimumSize(*self.MIN_SIZE)
        self.resize(init_w, init_h)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 10, 10, 10)

        self._shell = QFrame()
        self._shell.setObjectName("FloatingShell")
        self._shell.setMouseTracking(True)
        shadow = QGraphicsDropShadowEffect(self._shell)
        shadow.setBlurRadius(24 if qq else 26)
        shadow.setOffset(0, 7 if qq else 8)
        shadow.setColor(QColor(0, 0, 0, 135 if qq else 150))
        self._shell.setGraphicsEffect(shadow)
        outer.addWidget(self._shell)

        shell_lay = QVBoxLayout(self._shell)
        shell_lay.setContentsMargins(0, 0, 0, 0)
        shell_lay.setSpacing(0)

        # Draggable Header
        self._header = QFrame()
        self._header.setObjectName("FloatingHeader")
        self._header.setMouseTracking(True)
        self._header.setCursor(Qt.CursorShape.OpenHandCursor)
        hl = QHBoxLayout(self._header)
        hl.setContentsMargins(12, 10, 10, 10)
        hl.setSpacing(5 if qq else 6)

        self._ring = ring
        hl.addWidget(self._ring)

        title_col = QVBoxLayout()
        title_col.setSpacing(1)
        self._title_lbl = QLabel(title)
        self._title_lbl.setObjectName("BrandTitle")
        if not qq:
            self._wordmark = QLabel()
            self._wordmark.setAccessibleName("天津大学")
            self._wordmark.setStyleSheet("background: transparent;")
            title_col.addWidget(self._wordmark)
        self._sub_lbl = QLabel("0 待办 · 0/0 已完成" if qq else "0/0 已完成")
        self._sub_lbl.setObjectName("BrandSub")
        self._sub_lbl.setWordWrap(not qq)
        title_col.addWidget(self._title_lbl)
        title_col.addWidget(self._sub_lbl)
        hl.addLayout(title_col, 1)

        def button(label, tip, slot):
            btn = QPushButton(label)
            btn.setProperty("iconBtn", True)
            btn.setToolTip(tip)
            if qq:
                btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(slot)
            hl.addWidget(btn)
            return btn

        if qq:
            self._theme_btn = button(self.palette_for(self._theme_id)["short_name"],
                                     "点击切换 4 套皮肤（与主窗口实时同步）", self._cycle_theme)
        else:
            self._mode_btn = button("清单", "切换专注与清单", self.toggle_focus)
        size_tip = ("切换浮窗尺寸（紧凑 / 标准 / 宽屏），也可拖拽四边/四角自由缩放" if qq else
                    "一键切换浮窗尺寸（精巧 / 舒适 / 大窗），也可直接拖拽四边或四角自由缩放")
        self._size_preset_btn = button("↔", size_tip, self.cycle_size_preset)
        self._pin_btn = button("📌" if qq else "钉", "置顶开/关（当前已置顶）", self._toggle_pin)
        button("主", "打开 QQ 待办主窗口" if qq else "切换到完整桌面软件", self.switch_to_main.emit)
        button("●" if qq else "—", "将小浮窗收为悬浮球", self.collapse_to_pill.emit)
        button("×", "仅隐藏小浮窗", self.hide)
        shell_lay.addWidget(self._header)
        if not qq:
            self._checklist = QWidget()
            shell_lay.addWidget(self._checklist, 1)
            shell_lay = QVBoxLayout(self._checklist)
            shell_lay.setContentsMargins(0, 0, 0, 0)
            shell_lay.setSpacing(0)

        # Status Banner
        self._banner = QLabel("🔒 本地只读模式 · 实时同步 QQ 群待办" if qq else "● 正在读取待办清单...")
        self._banner.setObjectName("StatusBanner")
        self._banner.setWordWrap(True)
        shell_lay.addWidget(self._banner)
        if not qq:
            self._lesson = QLabel()
            self._lesson.setTextFormat(Qt.TextFormat.PlainText)
            self._lesson.setContentsMargins(14, 4, 8, 2)
            self._lesson.setStyleSheet("font-size:12px;")
            self._lesson.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            shell_lay.addWidget(self._lesson)

            # Quick-add bar
        add_wrap = QWidget()
        add_lay = QHBoxLayout(add_wrap)
        add_lay.setContentsMargins(12, 9 if qq else 10, 12, 5 if qq else 6)
        add_lay.setSpacing(6)

        self._add_input = QLineEdit()
        self._add_input.setPlaceholderText("随手记一条待办，回车直接存..." if qq else "快速记一条待办，回车确认...")
        self._add_input.returnPressed.connect(self._add_task)
        add_lay.addWidget(self._add_input, 1)

        self._prio_btn = QPushButton("高优")
        self._prio_btn.setProperty("iconBtn", True)
        self._prio_btn.setToolTip("切换是否标记为高优待办" if qq else "标记为高优待办")
        self._prio_btn.clicked.connect(self._toggle_add_high)
        add_lay.addWidget(self._prio_btn)

        self._add_btn = QPushButton("新建" if qq else "添加")
        if qq:
            self._prio_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._add_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._add_btn.setProperty("primary", True)
        self._add_btn.clicked.connect(self._add_task)
        add_lay.addWidget(self._add_btn)
        shell_lay.addWidget(add_wrap)

        # Filter pills + Zoom controls
        filter_wrap = QWidget()
        fl = QHBoxLayout(filter_wrap)
        fl.setContentsMargins(12, 2, 12, 6)
        fl.setSpacing(5)
        self._filter_btns: dict[str, QPushButton] = {}
        for key, label in filters:
            b = QPushButton(label)
            b.setProperty("chip", True)
            b.setProperty("active", key == self._filter)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _=False, k=key: self._set_filter(k))
            self._filter_btns[key] = b
            fl.addWidget(b)
        fl.addStretch(1)

        self._zoom_out_btn = QPushButton("−")
        self._zoom_out_btn.setToolTip("缩小字体与卡片 (Ctrl + - 或 Ctrl + 滚轮向下)")
        self._zoom_out_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._zoom_out_btn.clicked.connect(lambda: self.step_zoom(-1))
        fl.addWidget(self._zoom_out_btn)

        self._zoom_lbl = QPushButton("100%")
        self._zoom_lbl.setToolTip("当前缩放比例（点击重置为 100%，Ctrl + 0）")
        self._zoom_lbl.setCursor(Qt.CursorShape.PointingHandCursor)
        self._zoom_lbl.clicked.connect(lambda: self.set_zoom(1.0))
        fl.addWidget(self._zoom_lbl)

        self._zoom_in_btn = QPushButton("+")
        self._zoom_in_btn.setToolTip("放大字体与卡片 (Ctrl + + 或 Ctrl + 滚轮向上)")
        self._zoom_in_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._zoom_in_btn.clicked.connect(lambda: self.step_zoom(1))
        fl.addWidget(self._zoom_in_btn)

        shell_lay.addWidget(filter_wrap)

        if not qq:
            self._add_platform_bar(shell_lay)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll = scroll
        self._list_host = QWidget()
        self._list_host.setMinimumWidth(0)
        if qq:
            self._list_host.setStyleSheet("background: transparent;")
        else:
            self._list_host.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
            self._list_host.setObjectName("TaskListHost")
            self._list_host.setStyleSheet("QWidget#TaskListHost { background: transparent; }")
        self._list_lay = QVBoxLayout(self._list_host)
        self._list_lay.setContentsMargins(10, 4, 10, 12)
        self._list_lay.setSpacing(8)
        self._list_lay.addStretch(1)
        scroll.setWidget(self._list_host)
        shell_lay.addWidget(scroll, 1)

        # Bottom action footer + bottom-right resize grip
        foot = QFrame()
        self._foot = foot
        foot.setMouseTracking(True)
        foot_lay = QHBoxLayout(foot)
        pad = 8 if qq else 9
        foot_lay.setContentsMargins(10, pad, 6, pad)
        foot_lay.setSpacing(6)
        self._add_scan_buttons(foot_lay)
        foot_lay.addStretch(1)

        clear_btn = QPushButton("清完成")
        if qq:
            clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        clear_btn.setToolTip("删除所有已勾选完成的待办" if qq else "清理已完成待办")
        clear_btn.clicked.connect(self._clear_done)
        foot_lay.addWidget(clear_btn)

        self._resize_grip = QLabel("⋱" if qq else "◢")
        self._resize_grip.setToolTip("按住拖拽自由缩放浮窗" if qq else "按住拖拽自由放大/缩小浮窗")
        self._resize_grip.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._resize_grip.setFixedSize(18, 22)
        self._resize_grip.setCursor(Qt.CursorShape.SizeFDiagCursor)
        self._resize_grip.setMouseTracking(True)
        foot_lay.addWidget(self._resize_grip)

        shell_lay.addWidget(foot)
        for w_target in (self._shell, self._header, self._foot, self._resize_grip):
            w_target.installEventFilter(self)

    def has_saved_position(self) -> bool:
        return self._saved_pos is not None

    def _keep_inside(self, available_geo, margin) -> None:
        """Keep widget comfortably inside screen bounds so it is never trapped in a corner."""
        safe_m = max(12, min(margin, available_geo.width() // 10, available_geo.height() // 10))
        max_w = max(self.MIN_SIZE[0], available_geo.width() - safe_m * 2)
        max_h = max(self.MIN_SIZE[1], available_geo.height() - safe_m * 2)
        if self.width() > max_w or self.height() > max_h:
            self.resize(min(self.width(), max_w), min(self.height(), max_h))
        min_x = available_geo.left() + safe_m
        min_y = available_geo.top() + safe_m
        max_x = max(min_x, available_geo.right() - self.width() - safe_m)
        max_y = max(min_y, available_geo.bottom() - self.height() - safe_m)
        self.move(
            max(min_x, min(self.x(), max_x)),
            max(min_y, min(self.y(), max_y)),
        )

    def restore_saved_position(self, available_geo: QRect) -> None:
        if self._saved_pos is None:
            return
        sx, sy = self._saved_pos
        self.move(sx, sy)
        self.ensure_inside_screen(available_geo)

    def _save_ui_state(self) -> None:
        state = read_ui_state(self._state_path)
        state.update(x=self.x(), y=self.y(), zoom=round(self._zoom, 2), theme=self._theme_id)
        if self._qq:
            state.update(width=self.width(), height=self.height())
        else:
            self._remember_size()
            state.update(width=self._list_size[0], height=self._list_size[1], focus_width=self._focus_width)
            state["mode"] = "focus" if self.focus_mode else "list"
        write_ui_state(state, self._state_path)

    def _apply_zoom_styles(self) -> None:
        s = self._zoom
        pal = self.palette_for(self._theme_id)
        qq = self._qq
        if qq:
            self.setMinimumWidth(self.MIN_SIZE[0] + max(0, round((s - 1.1) * 80)))
        title_size, sub_size = (14, 11) if qq else (14.5, 11.5)
        self._ring.set_diameter(round(36 * s))
        self._ring.set_theme(self._theme_id)
        if self._theme_id == "tju":
            from . import campus_theme
            self._wordmark.setPixmap(campus_theme.wordmark(round(120 * s)))
        subtitle = "#e1effc" if self._theme_id == "tju" else pal["accent_text"]
        self._title_lbl.setStyleSheet(
            f"font-size: {max(12, round(title_size * s))}px; font-weight: 800; color: {'#ffffff' if self._theme_id == 'tju' else pal['title']}; background: transparent;"
        )
        self._sub_lbl.setStyleSheet(
            f"font-size: {max(10, round(sub_size * s))}px; color: {subtitle}; font-weight: 600; background: transparent;"
        )
        self._banner.setStyleSheet(
            f"background-color: {pal['banner_bg']}; border-bottom: 1px solid {pal['card_border']}; "
            f"color: {pal['muted']}; font-size: {max(10, round(sub_size * s))}px; padding: {max(4, round(6 * s))}px 12px;"
        )
        zoom_pill_qss = (
            f"QPushButton {{ padding: 2px 6px; border-radius: 7px; font-size: 11px; font-weight: 700; "
            f"background-color: {pal['icon_bg']}; border: 1px solid {pal['card_border']}; color: {pal['btn_text']}; }}"
            f"QPushButton:hover {{ border-color: {pal['accent_border']}; color: {pal['title']}; background-color: {pal['icon_hover']}; }}"
        )
        for zb in (self._zoom_out_btn, self._zoom_lbl, self._zoom_in_btn):
            zb.setStyleSheet(zoom_pill_qss)
        self._add_input.setStyleSheet(f"font-size: {max(11, round(12.5 * s))}px; padding: {max(5, round(7 * s))}px {10 if qq else 11}px;")
        self._add_btn.setStyleSheet(f"font-size: {max(11, round(12.0 * s))}px; padding: {max(5, round(6 * s))}px {11 if qq else 12}px;")
        self._foot.setStyleSheet(
            f"QFrame {{ border-top: 1px solid {pal['card_border']}; background-color: {pal['foot_bg']}; "
            f"border-bottom-left-radius: 17px; border-bottom-right-radius: 17px; }} "
            f"QPushButton {{ padding: {max(4, round(5 * s))}px {max(7, round(9 * s)) if qq else max(6, round(8 * s))}px; font-size: {max(10, round(11.5 * s))}px; }}"
        )
        self._resize_grip.setStyleSheet(
            f"color: {pal['muted']}; font-size: 14px; font-weight: 700; background: transparent; border: none;"
        )
        self._zoom_lbl.setText(f"{int(round(s * 100))}%")

    def cycle_size_preset(self) -> None:
        cur_w = self.width()
        next_idx = 0
        for idx, (pw, _ph, _name) in enumerate(self.SIZE_PRESETS):
            if cur_w < pw - 20:
                next_idx = idx
                break
        tw, th, name = self.SIZE_PRESETS[next_idx]
        screen = self.screen() or QApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            tw = min(tw, max(self.MIN_SIZE[0], geo.width() - 24))
            th = min(th, max(self.MIN_SIZE[1], geo.height() - 28))
            old_right = self.x() + self.width()
            new_x = max(geo.left() + 8, min(old_right - tw, geo.right() - tw - 12))
            new_y = max(geo.top() + 8, min(self.y(), geo.bottom() - th - 12))
            self.setGeometry(new_x, new_y, tw, th)
        else:
            self.resize(tw, th)
        tip = "紧凑/标准/宽屏" if self._qq else "尺寸，或直接拖拽四边/四角自由缩放"
        self._size_preset_btn.setToolTip(f"当前档位：{name} ({tw}×{th}) · 点击切换{tip}")
        self._save_ui_state()
        self.refresh_view()

    def get_zoom(self) -> float:
        return self._zoom

    def step_zoom(self, delta_steps: int) -> None:
        self.set_zoom(self._zoom + delta_steps * self.ZOOM_STEP)

    def set_zoom(self, zoom: float) -> None:
        clamped = max(self.ZOOM_MIN, min(self.ZOOM_MAX, round(float(zoom), 2)))
        if abs(clamped - self._zoom) < 0.005:
            self._zoom_lbl.setText(f"{int(round(self._zoom * 100))}%")
            return
        self._zoom = clamped
        self._apply_zoom_styles()
        self._save_ui_state()
        self.refresh_view()

    def _toggle_pin(self) -> None:
        self._pinned = not self._pinned
        flags = Qt.WindowType.FramelessWindowHint
        if self._pinned:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        pos = self.pos()
        self.setWindowFlags(flags)
        self.move(pos)
        self.show()
        self._pin_btn.setStyleSheet(
            "" if self._pinned else "color: #64748b;"
        )
        self._pin_btn.setToolTip("置顶开/关（当前已置顶）" if self._pinned else "置顶开/关（当前未置顶）")

    def _toggle_add_high(self) -> None:
        self._add_high = not self._add_high
        self._prio_btn.setStyleSheet(
            "background-color: rgba(244,63,94,65); border-color: #fb7185; color: #fb7185;" if self._add_high else ""
        )

    def _set_filter(self, key: str) -> None:
        self._filter = key
        select_button(self._filter_btns.items(), key)
        self.refresh_view()

    def _hit_test_edges(self, local_pos: QPoint) -> str:
        m = self.RESIZE_MARGIN
        w, h = self.width(), self.height()
        x, y = local_pos.x(), local_pos.y()
        edges = ""
        if self._qq or not self.focus_mode:
            if y <= m:
                edges += "T"
            elif y >= h - m:
                edges += "B"
        if x <= m:
            edges += "L"
        elif x >= w - m:
            edges += "R"
        return edges

    @staticmethod
    def _cursor_for_edges(edges: str) -> Qt.CursorShape | None:
        if edges in ("TL", "BR"):
            return Qt.CursorShape.SizeFDiagCursor
        if edges in ("TR", "BL"):
            return Qt.CursorShape.SizeBDiagCursor
        if edges in ("L", "R"):
            return Qt.CursorShape.SizeHorCursor
        if edges in ("T", "B"):
            return Qt.CursorShape.SizeVerCursor
        return None

    def _update_hover_cursor(self, local_pos: QPoint) -> None:
        edges = self._hit_test_edges(local_pos)
        cur = self._cursor_for_edges(edges)
        if cur is not None:
            self.setCursor(cur)
        else:
            self.unsetCursor()

    def _begin_resize(self, edges: str, global_pos: QPoint) -> None:
        self._resize_edges = edges
        self._resize_start_global = global_pos
        self._resize_start_geo = QRect(self.geometry())
        self._drag_offset = None
        cur = self._cursor_for_edges(edges)
        if cur is not None:
            self.setCursor(cur)

    def _apply_resize(self, global_pos: QPoint) -> None:
        if not self._resize_edges or self._resize_start_global is None or self._resize_start_geo is None:
            return
        delta = global_pos - self._resize_start_global
        geo = QRect(self._resize_start_geo)
        min_w, min_h = self.minimumWidth(), self.minimumHeight()

        if "R" in self._resize_edges:
            geo.setRight(max(geo.left() + min_w - 1, geo.right() + delta.x()))
        if "B" in self._resize_edges:
            geo.setBottom(max(geo.top() + min_h - 1, geo.bottom() + delta.y()))
        if "L" in self._resize_edges:
            new_left = min(geo.right() - min_w + 1, geo.left() + delta.x())
            geo.setLeft(new_left)
        if "T" in self._resize_edges:
            new_top = min(geo.bottom() - min_h + 1, geo.top() + delta.y())
            geo.setTop(new_top)

        self.setGeometry(geo)

    def eventFilter(self, watched: Any, event: Any) -> bool:
        etype = event.type()
        grip = getattr(self, "_resize_grip", None)
        if grip is not None and watched is grip:
            if etype == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self._begin_resize("BR", event.globalPosition().toPoint())
                return True
            if etype == QEvent.Type.MouseMove and self._resize_edges and (event.buttons() & Qt.MouseButton.LeftButton):
                self._apply_resize(event.globalPosition().toPoint())
                return True
            if etype == QEvent.Type.MouseButtonRelease and self._resize_edges:
                self._resize_edges = ""
                self._resize_start_global = None
                self._resize_start_geo = None
                self._save_ui_state()
                self.refresh_view()
                return True
        elif watched in (self._shell, self._header, self._foot):
            if etype == QEvent.Type.MouseMove:
                local_pos = self.mapFromGlobal(event.globalPosition().toPoint())
                if self._resize_edges and (event.buttons() & Qt.MouseButton.LeftButton):
                    self._apply_resize(event.globalPosition().toPoint())
                    return True
                if not (event.buttons() & Qt.MouseButton.LeftButton):
                    edges = self._hit_test_edges(local_pos)
                    cur = self._cursor_for_edges(edges)
                    if cur is not None:
                        watched.setCursor(cur)
                    elif watched is self._header:
                        watched.setCursor(Qt.CursorShape.OpenHandCursor)
                    else:
                        watched.unsetCursor()
            elif etype == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                local_pos = self.mapFromGlobal(event.globalPosition().toPoint())
                edges = self._hit_test_edges(local_pos)
                if edges:
                    self._begin_resize(edges, event.globalPosition().toPoint())
                    return True
            elif etype == QEvent.Type.MouseButtonRelease and self._resize_edges:
                self._resize_edges = ""
                self._resize_start_global = None
                self._resize_start_geo = None
                self._save_ui_state()
                self.refresh_view()
                return True
        return super().eventFilter(watched, event)

    def mousePressEvent(self, event: Any) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            local_pos = event.position().toPoint()
            edges = self._hit_test_edges(local_pos)
            if edges:
                self._begin_resize(edges, event.globalPosition().toPoint())
                return
            handle = self.focus_panel if not self._qq and self.focus_mode else self._header
            if handle.geometry().contains(self._shell.mapFromParent(local_pos)):
                self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
                self.setCursor(Qt.CursorShape.ClosedHandCursor)

    def mouseMoveEvent(self, event: Any) -> None:
        if self._resize_edges and (event.buttons() & Qt.MouseButton.LeftButton):
            self._apply_resize(event.globalPosition().toPoint())
            return
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            return
        self._update_hover_cursor(event.position().toPoint())

    def mouseReleaseEvent(self, event: Any) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            was_resizing = bool(self._resize_edges)
            changed = bool(self._resize_edges or self._drag_offset is not None)
            self._resize_edges = ""
            self._resize_start_global = None
            self._resize_start_geo = None
            self._drag_offset = None
            self._header.setCursor(Qt.CursorShape.OpenHandCursor)
            self.unsetCursor()
            if changed:
                if not self._qq:
                    screen = QApplication.screenAt(event.globalPosition().toPoint()) or self.screen()
                    if screen:
                        self.ensure_inside_screen(screen.availableGeometry(), margin=12)
                self._save_ui_state()
            if was_resizing:
                self.refresh_view()

    def wheelEvent(self, event: Any) -> None:
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            delta = event.angleDelta().y()
            if delta > 0:
                self.step_zoom(1)
            elif delta < 0:
                self.step_zoom(-1)
            event.accept()
            return
        super().wheelEvent(event)

    def keyPressEvent(self, event: Any) -> None:
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            key = event.key()
            if key in (Qt.Key.Key_Plus, Qt.Key.Key_Equal):
                self.step_zoom(1)
                event.accept()
                return
            if key == Qt.Key.Key_Minus:
                self.step_zoom(-1)
                event.accept()
                return
            if key == Qt.Key.Key_0:
                self.set_zoom(1.0)
                event.accept()
                return
        super().keyPressEvent(event)


def read_ui_state(state_path) -> dict[str, Any]:
    try:
        return read_object(state_path)
    except (OSError, ValueError, RecursionError):
        return {}


def write_ui_state(data, state_path) -> None:
    try:
        write_json(state_path, data, settings=True)
    except (OSError, ValueError, TypeError, RecursionError):
        pass


class ProgressRingBase(QWidget):
    def __init__(self, diameter, parent, theme_id):
        super().__init__(parent)
        self._diameter = diameter
        self._pct: float = 0.0
        self._has_initial_value: bool = False
        self._theme_id = theme_id
        self.setFixedSize(diameter, diameter)
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(420)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._anim.valueChanged.connect(self._on_anim_val)

    def set_theme(self, theme_id: str) -> None:
        tid = self.normalize_theme(theme_id)
        if tid != self._theme_id:
            self._theme_id = tid
            self.update()

    def _on_anim_val(self, val: Any) -> None:
        self._pct = float(val)
        self.update()

    def set_diameter(self, diameter: int) -> None:
        d = max(self.min_diameter, min(self.max_diameter, int(diameter)))
        if d != self._diameter:
            self._diameter = d
            self.setFixedSize(d, d)
            self.update()

    def set_percent(self, pct: float, *, animate: bool | None = None) -> None:
        clamped = max(0.0, min(100.0, float(pct)))
        should_animate = animate if animate is not None else (self._has_initial_value and self.isVisible())
        self._has_initial_value = True
        if (not should_animate) or abs(clamped - self._pct) < 0.2:
            self._anim.stop()
            self._pct = clamped
            self.update()
            return
        self._anim.stop()
        self._anim.setStartValue(self._pct)
        self._anim.setEndValue(clamped)
        self._anim.start()

    def paintEvent(self, _event: Any) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        stroke = max(self.min_stroke, self._diameter * self.stroke_ratio)
        rect = QRectF(stroke, stroke, self._diameter - stroke * 2, self._diameter - stroke * 2)
        pal = self.palette_for(self._theme_id)
        is_light = self.light_theme(self._theme_id)

        track_color = QColor(100, 116, 139, self.track_alpha) if is_light else QColor(148, 163, 184, 52)
        track_pen = QPen(track_color, stroke)
        track_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(track_pen)
        p.drawEllipse(rect)

        if self._pct > 0:
            grad = QLinearGradient(0, 0, self._diameter, self._diameter)
            grad.setColorAt(0.0, QColor(pal["accent"]))
            grad.setColorAt(1.0, QColor(pal.get("accent_alt", pal["accent_hover"] if is_light else "#06b6d4")))
            arc_pen = QPen(grad, stroke)
            arc_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(arc_pen)
            span = int(-round((self._pct / 100.0) * 360 * 16))
            p.drawArc(rect, 90 * 16, span)

        p.setPen(QColor(pal["title"]))
        font = QFont(self.font())
        font.setBold(True)
        font.setPointSize(max(7, int(self._diameter * 0.21)))
        p.setFont(font)
        p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, f"{int(round(self._pct))}%")
        p.end()


class FloatingPillBase(QWidget):
    clicked_expand = Signal()
    edge_padding = 24

    def __init__(self, parent, width, text):
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setFixedSize(width, 46)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._drag_start: QPoint | None = None
        self._moved = False
        self._todo_count = 0
        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 4, 6, 4)

        self._shell = QFrame()
        inner = QHBoxLayout(self._shell)
        inner.setContentsMargins(14, 0, 12, 0)
        inner.setSpacing(8)
        self._label = QLabel(text)
        inner.addWidget(self._label)
        layout.addWidget(self._shell)

    def _style_pill(self, bg, border, fg):
        self._shell.setStyleSheet(
            f"QFrame {{ background: {bg}; border: 1.5px solid {border}; border-radius: 19px; }}"
        )
        self._label.setStyleSheet(
            f"color: {fg}; font-size: 12.5px; font-weight: 700; background: transparent; border: none;"
        )


    def mousePressEvent(self, event: Any) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_start = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            self._moved = False

    def mouseMoveEvent(self, event: Any) -> None:
        if self._drag_start is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            target = event.globalPosition().toPoint() - self._drag_start
            screen = self.screen() or QApplication.primaryScreen()
            if screen is not None:
                geo = screen.availableGeometry()
                pad = self.edge_padding
                max_x = max(geo.left() + pad, geo.right() - self.width() - pad)
                max_y = max(geo.top() + pad, geo.bottom() - self.height() - pad)
                target = QPoint(
                    max(geo.left() + pad, min(target.x(), max_x)),
                    max(geo.top() + pad, min(target.y(), max_y)),
                )
            if (target - self.pos()).manhattanLength() > 4:
                self._moved = True
            self.move(target)

    def mouseReleaseEvent(self, event: Any) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            was_moved = self._moved
            self._drag_start = None
            self._moved = False
            if not was_moved:
                self._expand()

    def _expand(self):
        self.clicked_expand.emit()


class DesktopControllerBase:
    center_margin, pill_inset = 48, 64

    def _install_tray(self, icon, title, actions):
        self.tray = None
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        tray = QSystemTrayIcon(icon())
        tray.setToolTip(title)
        menu = QMenu()
        for entry in (*actions, None, ("退出", QApplication.quit)):
            if entry is None:
                menu.addSeparator()
            else:
                label, slot = entry
                action = QAction(label, menu)
                action.triggered.connect(slot)
                menu.addAction(action)
        self._tray_menu = menu
        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_click)
        tray.show()
        self.tray = tray

    def _on_tray_click(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            if self.floating_widget.isVisible():
                self.floating_widget.raise_()
                self.floating_widget.activateWindow()
            else:
                self.show_floating()

    def _poll_db_changes(self) -> None:
        # refresh_all publishes the signature only once it has a complete snapshot.
        if self._db_signature() != self._last_db_sig:
            self.refresh_all()

    def recenter_windows(self) -> None:
        """Bring main window, floating widget, and pill back to comfortable, easy-to-click positions."""
        margin = self.center_margin
        screen = QApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            fw = min(self.floating_widget.width(), max(self.floating_widget.MIN_SIZE[0], geo.width() - 96))
            fh = min(self.floating_widget.height(), max(self.floating_widget.MIN_SIZE[1], geo.height() - 96))
            self.floating_widget.resize(fw, fh)
            self.floating_widget.move(
                geo.left() + max(margin, (geo.width() - fw) // 2),
                geo.top() + max(margin, (geo.height() - fh) // 2),
            )
            self.floating_widget._save_ui_state()
            self.pill_widget.move(
                max(geo.left() + margin, geo.right() - self.pill_widget.width() - self.pill_inset),
                max(geo.top() + 2 * margin, geo.top() + int(geo.height() * 0.22)),
            )
            mw, mh = self.main_window.width(), self.main_window.height()
            self.main_window.move(
                geo.left() + max(32, (geo.width() - mw) // 2),
                geo.top() + max(32, (geo.height() - mh) // 2),
            )
        self.show_both()

    def show_floating(self) -> None:
        self.pill_widget.hide()
        screen = QApplication.primaryScreen() if self.floating_widget._qq else self.floating_widget.screen()
        if screen is not None:
            self.floating_widget.ensure_inside_screen(screen.availableGeometry())
        self.floating_widget.refresh_view()
        self.floating_widget.show()
        self.floating_widget.raise_()
        self.floating_widget.activateWindow()

    def show_main(self) -> None:
        self.pill_widget.hide()
        self.main_window.refresh_view()
        self.main_window.show()
        self.main_window.raise_()
        self.main_window.activateWindow()

    def show_both(self) -> None:
        self.pill_widget.hide()
        self.refresh_all()
        self.main_window.show()
        self.floating_widget.show()
        self.floating_widget.raise_()

    def _collapse_floating(self) -> None:
        self.floating_widget.hide()
        self.pill_widget.show()
        self.pill_widget.raise_()

    def show_pill(self) -> None:
        """Switch the entire workbench to pill-only mode."""
        self.main_window.hide()
        self._collapse_floating()

class TaskCardBase(QFrame):
    toggled = Signal(int, bool)
    deleted = Signal(int)

    def _card_layout(self, task_id, is_done, compact, s, *, enabled=True, qq=False):
        self.setMinimumWidth(0)
        if not qq:
            self.setMinimumHeight(max(80, round(82 * s)))
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)

        root = QHBoxLayout(self)
        root.setContentsMargins(
            max(8, round(11 * s)) if qq else max(7, round(10 * s)),
            max(6, round(9 * s)),
            max(6, round(8 * s)),
            max(6, round(9 * s)),
        )
        root.setSpacing(max(7, round(9 * s)) if qq else max(6, round(8 * s)))
        if self._theme_id == "tju" and not compact:
            root.setContentsMargins(15, 9, 11, 9)
            root.setSpacing(11)

        chk = QCheckBox()
        chk.setChecked(is_done)
        chk.setEnabled(enabled)
        chk.setCursor(Qt.CursorShape.PointingHandCursor)
        ind_px = max(16 if qq else 15, round(19 * s))
        rad_px = ind_px // 2 if qq or self._theme_id == "tju" else max(4, round(6 * s))
        chk.setStyleSheet(
            f"QCheckBox::indicator {{ width: {ind_px}px; height: {ind_px}px; border-radius: {rad_px}px; }}"
        )
        chk.toggled.connect(lambda checked: self.toggled.emit(task_id, checked))
        root.addWidget(chk, 0, Qt.AlignmentFlag.AlignTop)

        body = QVBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(max(3, round(4 * s)))

        return root, body

    def _delete_button(self, root, task_id, s, tooltip):
        del_btn = QPushButton("×")
        del_btn.setProperty("danger", True)
        del_sz = max(22, round(24 * s))
        del_btn.setFixedSize(del_sz, del_sz)
        del_btn.setToolTip(tooltip)
        del_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        del_btn.clicked.connect(lambda: self.deleted.emit(task_id))
        root.addWidget(del_btn, 0, Qt.AlignmentFlag.AlignTop)

    @staticmethod
    def _clip(text: str, max_len: int) -> str:
        s = (text or "").strip()
        return s if len(s) <= max_len else s[: max(1, max_len - 1)] + "…"

    @staticmethod
    def _make_pill(
        text: str,
        fg: str,
        bg: str,
        tooltip: str = "",
        scale: float = 1.0,
        border: str | None = "",
    ) -> QLabel:
        lbl = QLabel(text)
        if tooltip and tooltip != text:
            lbl.setToolTip(tooltip)
        fs = max(9, round(10.5 * scale))
        if border is None:
            pv, ph = max(1, round(2 * scale)), max(5, round(7 * scale))
            bd_css = ""
        else:
            pv = max(2, round(2.5 * scale))
            ph = max(6, round(8 * scale))
            bd_css = f"border: 1px solid {border};" if border else ""
            lbl.setMinimumHeight(max(22, round(24 * scale)))
            lbl.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
            lbl.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        lbl.setStyleSheet(
            f"color: {fg}; background-color: {bg}; {bd_css} border-radius: 6px; padding: {pv}px {ph}px; font-size: {fs}px; font-weight: 600;"
        )
        if border is not None:
            lbl.adjustSize()
        return lbl
