"""QQ 待办助手 (qq-todo-studio) — Native PySide6 Desktop Studio, Floating Mini-Widget & Edge Pill.

Features:
- 4 synchronized QQ-Blue curated skins (`qq_midnight`, `sky_porcelain`, `cyber_indigo`, `warm_paper`)
- Clean 2-tab Desktop Studio (`📋 日常待办` & `🐧 QQ 同步与 AI`)
- Frameless always-on-top `FloatingMiniWidget` with 8-way resize, 3 size presets, Ctrl+Wheel/±/0 zoom
- Draggable QQ-Blue capsule `FloatingPillWidget` (`● QQ待办 · N`)
- Bidirectional SQLite live refresh + background QThread workers (zero UI freeze)
"""

from __future__ import annotations

import argparse
import copy
import sys
from pathlib import Path
from typing import Any

from PySide6.QtCore import (
    QRect,
    QRectF,
    Qt,
    QThread,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from bridge import desktop_theme as theme
from bridge.desktop_theme import QQ as THEMES
from bridge.floating_widget import (
    FloatingWidgetBase, ProgressRingBase, FloatingPillBase, DesktopControllerBase, TaskCardBase,
    read_ui_state, write_ui_state, DesktopWindowBase, select_button,
)
from .auto_todo_worker import QQAutoTodoWorker
from .config import detect_qq_nt_dbs, get_ui_state_path, load_config, save_config
from .llm_client import LLM_PROVIDER_PRESETS, LLMClient
from .qq_source import QQSourceManager
from .storage import TodoStore

try:
    from bridge import __version__ as _BRIDGE_APP_VERSION
    from bridge.updater import (
        REPO_WEB_URL as _UPDATER_REPO_URL,
        apply_update as _apply_bridge_update,
        check_for_updates as _check_bridge_updates,
        detect_install_mode as _detect_install_mode,
    )

    _UPDATER_AVAILABLE = True
except ImportError:
    _BRIDGE_APP_VERSION = "3.0.0"
    _UPDATER_REPO_URL = ""
    _apply_bridge_update = None
    _check_bridge_updates = None
    _detect_install_mode = None
    _UPDATER_AVAILABLE = False

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ICON_PNG_PATH = PROJECT_ROOT / "assets" / "qq_todo.png"
DEFAULT_THEME_ID = "qq_midnight"

QQ_SOURCE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("local_db", "本地只读解码 nt_msg.db（推荐 · 不登账号）"),
    ("onebot", "本地 OneBot / NapCat 只读监听（实时免密钥）"),
    ("auto", "自动模式（优先本地库）"),
)

AI_PROVIDER_OPTIONS: tuple[tuple[str, str], ...] = (
    ("ollama", "本地部署 · Ollama"),
    ("local_openai", "本地部署 · LM Studio / vLLM"),
    ("deepseek", "DeepSeek 官方 API"),
    ("openai_compatible", "自定义 OpenAI 兼容 API"),
)

THEME_OPTIONS: tuple[tuple[str, str, str], ...] = (
    ("qq_midnight", "星夜企鹅蓝", "星夜蓝"),
    ("sky_porcelain", "晴空瓷白", "晴空白"),
    ("cyber_indigo", "赛博霓虹蓝", "赛博蓝"),
    ("warm_paper", "暖纸自习", "暖纸"),
)

def _normalize_theme_id(theme_id: str | None) -> str:
    tid = str(theme_id or DEFAULT_THEME_ID).strip().lower()
    return tid if tid in THEMES else DEFAULT_THEME_ID


def _get_theme(theme_id: str | None) -> dict[str, Any]:
    return THEMES[_normalize_theme_id(theme_id)]


def _is_light_theme(theme_id: str | None) -> bool:
    return bool(_get_theme(theme_id)["is_light"])


def load_ui_state(state_path: Path | None = None) -> dict[str, Any]:
    path = Path(state_path) if state_path is not None else get_ui_state_path()
    return read_ui_state(path)


def save_ui_state(updates: dict[str, Any], state_path: Path | None = None) -> None:
    path = Path(state_path) if state_path is not None else get_ui_state_path()
    write_ui_state({**load_ui_state(path), **updates}, path)


def build_theme_qss(theme_id: str = DEFAULT_THEME_ID) -> str:
    p = _get_theme(theme_id)
    return f"""
QWidget {{
    font-family: "Segoe UI Variable", "Microsoft YaHei UI", "Microsoft YaHei", "PingFang SC", sans-serif;
    color: {p['text']};
}}
QMainWindow, #MainRoot {{ background-color: {p['bg']}; }}
{theme.headings(p, 'AccentMeta')}
#RibbonBar {{
    background-color: {p['panel_bg']};
    border: 1px solid {p['border']};
    border-radius: 12px;
}}
{theme.floating(p, 11.5)}
#TaskCardUrgent {{ background-color: {p['card_urgent_bg']}; border: 1px solid rgba(245, 158, 11, 155); border-radius: 12px; }}
{theme.panels(p)}
QLineEdit, QComboBox, QSpinBox {{
    background-color: {p['input_bg']}; border: 1px solid {p['input_border']};
    border-radius: 9px; padding: 7px 11px; color: {p['text']}; font-size: 12.5px;
    selection-background-color: {p['accent']}; selection-color: #ffffff;
}}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus {{ border: 1.5px solid {p['accent']}; }}
QComboBox::drop-down {{ border: none; width: 24px; }}
QSpinBox::up-button, QSpinBox::down-button {{ width: 0px; border: none; background: transparent; }}
{theme.buttons(p, '#ffffff')}
QPushButton[primary="true"] {{ background-color: {p['primary']}; border: 1px solid {p['primary_hover']}; color: #ffffff; }}
QPushButton[primary="true"]:hover {{ background-color: {p['primary_hover']}; color: #ffffff; }}
QPushButton[primary="true"]:disabled {{ background-color: {p['border']}; color: {p['muted']}; border-color: {p['border']}; }}
QPushButton[chip="true"] {{
    border-radius: 13px; padding: 4px 11px; font-size: 11.5px;
    background-color: {p['input_bg']}; border: 1px solid {p['input_border']}; color: {p['muted']};
}}
QPushButton[chip="true"]:hover {{ color: {p['title']}; border-color: {p['accent_border']}; }}
QPushButton[chip="true"][active="true"] {{ background-color: {p['primary']}; border-color: {p['primary']}; color: #ffffff; }}
{theme.navigation(p, ' font-weight: 700;')}
QPushButton[iconBtn="true"] {{
    padding: 4px 7px; border-radius: 8px; background-color: {p['icon_bg']};
    border: 1px solid {p['card_border']}; color: {p['btn_text']}; font-size: 12px; font-weight: 700;
}}
QPushButton[iconBtn="true"]:hover {{ background-color: {p['icon_hover']}; border-color: {p['accent_border']}; color: {p['title']}; }}
QPushButton[danger="true"] {{ background-color: transparent; border: none; color: {p['muted']}; padding: 2px 6px; font-size: 15px; }}
QPushButton[danger="true"]:hover {{ color: #fb7185; background-color: rgba(244, 63, 94, 35); border-radius: 6px; }}
QCheckBox {{ color: {p['text']}; spacing: 8px; background: transparent; }}
QCheckBox::indicator {{ width: 19px; height: 19px; border-radius: 9px; border: 2px solid {p['input_border']}; background-color: {p['panel_bg']}; }}
QCheckBox::indicator:hover {{ border-color: {p['accent']}; }}
QCheckBox::indicator:checked {{ background-color: {p['accent']}; border-color: {p['accent']}; }}
{theme.scroll(p, 80)}
"""


def make_app_icon(size: int = 64) -> QIcon:
    if ICON_PNG_PATH.is_file():
        pm = QPixmap(str(ICON_PNG_PATH))
        if not pm.isNull():
            scaled = pm.scaled(size, size, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            return QIcon(scaled)
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    grad = QLinearGradient(0, 0, size, size)
    grad.setColorAt(0.0, QColor("#0099ff"))
    grad.setColorAt(0.65, QColor("#0284c7"))
    grad.setColorAt(1.0, QColor("#0369a1"))
    path = QPainterPath()
    path.addRoundedRect(QRectF(2, 2, size - 4, size - 4), size * 0.25, size * 0.25)
    p.fillPath(path, grad)
    pen = QPen(QColor("#ffffff"))
    pen.setWidthF(size * 0.11)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.drawLine(int(size * 0.28), int(size * 0.53), int(size * 0.44), int(size * 0.68))
    p.drawLine(int(size * 0.44), int(size * 0.68), int(size * 0.74), int(size * 0.35))
    p.end()
    return QIcon(pix)


def _task_get(task: Any, key: str, default: Any = "") -> Any:
    if isinstance(task, dict):
        val = task.get(key, default)
        return default if val is None else val
    val = getattr(task, key, default)
    return default if val is None else val


def _is_done_task(task: Any) -> bool:
    return str(_task_get(task, "status", "pending")).strip().lower() == "done"


def _sort_tasks(tasks: list[Any]) -> list[Any]:
    """Pending tasks sorted by urgency/lead-time/priority at top; completed tasks at bottom."""
    prio_rank = {"high": 0, "medium": 1, "normal": 1, "low": 2}

    def _key(t: Any) -> tuple[Any, ...]:
        done = _is_done_task(t)
        if done:
            return (1, 9, 9, str(_task_get(t, "completed_at", "")), -int(_task_get(t, "id", 0) or 0))
        badge = str(_task_get(t, "lead_badge", "") or "")
        urgent_rank = 0 if any(tok in badge for tok in ("已截止", "今天", "紧急", "过期", "预警", "剩")) else 1
        due_ts_raw = _task_get(t, "due_ts", 0)
        try:
            due_ts = float(due_ts_raw) if due_ts_raw else 9e12
        except (TypeError, ValueError):
            due_ts = 9e12
        prio = prio_rank.get(str(_task_get(t, "priority", "medium")).strip().lower(), 1)
        return (0, urgent_rank, prio, due_ts, -int(_task_get(t, "id", 0) or 0))

    return sorted(tasks, key=_key)


class ProgressRingWidget(ProgressRingBase):
    min_diameter, max_diameter = 28, 96
    min_stroke, stroke_ratio, track_alpha = 3.2, 0.105, 55
    palette_for = staticmethod(_get_theme)
    normalize_theme = staticmethod(_normalize_theme_id)
    light_theme = staticmethod(_is_light_theme)

    def __init__(self, diameter: int = 44, parent: QWidget | None = None, *, theme_id: str = DEFAULT_THEME_ID):
        super().__init__(diameter, parent, _normalize_theme_id(theme_id))


class QQScanWorkerThread(QThread):
    finished_result = Signal(dict)

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        store: TodoStore | None = None,
        lookback_hours: int | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._config = copy.deepcopy(config) if isinstance(config, dict) else None
        self._store = store
        self._lookback_hours = lookback_hours

    def run(self) -> None:
        try:
            cfg = self._config if self._config is not None else load_config()
            worker = QQAutoTodoWorker(config=cfg, store=self._store)
            res = worker.run_once(lookback_hours=self._lookback_hours)
            if not isinstance(res, dict):
                res = {"ok": True, "summary": str(res)}
        except Exception as exc:
            res = {"ok": False, "error": str(exc)}
        self.finished_result.emit(res)


class QQSourceTestWorkerThread(QThread):
    finished_result = Signal(dict)

    def __init__(self, config: dict[str, Any], parent: QWidget | None = None):
        super().__init__(parent)
        self._config = copy.deepcopy(config)

    def run(self) -> None:
        try:
            res = QQSourceManager(self._config).test_source()
            if not isinstance(res, dict):
                res = {"ok": bool(res), "message": str(res)}
        except Exception as exc:
            res = {"ok": False, "message": str(exc), "error": str(exc)}
        self.finished_result.emit(res)


class LLMTestWorkerThread(QThread):
    finished_result = Signal(dict)

    def __init__(self, config: dict[str, Any], parent: QWidget | None = None):
        super().__init__(parent)
        self._config = copy.deepcopy(config)

    def run(self) -> None:
        try:
            res = LLMClient(self._config).test_connection()
            if not isinstance(res, dict):
                res = {"ok": bool(res), "message": str(res)}
        except Exception as exc:
            res = {"ok": False, "latency_ms": 0, "message": str(exc), "models": []}
        self.finished_result.emit(res)


class LLMModelsWorkerThread(QThread):
    finished_result = Signal(dict)

    def __init__(self, config: dict[str, Any], parent: QWidget | None = None):
        super().__init__(parent)
        self._config = copy.deepcopy(config)

    def run(self) -> None:
        try:
            res = LLMClient(self._config).fetch_models()
            if isinstance(res, list):
                res = {"ok": True, "models": res}
            elif not isinstance(res, dict):
                res = {"ok": False, "models": [], "error": str(res)}
        except Exception as exc:
            res = {"ok": False, "models": [], "error": str(exc)}
        self.finished_result.emit(res)


class UpdateCheckWorkerThread(QThread):
    finished_result = Signal(dict)

    def __init__(self, project_root: Path = PROJECT_ROOT, parent: QWidget | None = None):
        super().__init__(parent)
        self._project_root = Path(project_root)

    def run(self) -> None:
        if not _UPDATER_AVAILABLE or _check_bridge_updates is None:
            self.finished_result.emit({"ok": False, "has_update": False, "error": "当前为独立模式，未安装 bridge.updater"})
            return
        try:
            res = _check_bridge_updates(project_root=self._project_root)
        except Exception as exc:
            res = {"ok": False, "has_update": False, "error": str(exc)}
        self.finished_result.emit(res)


class UpdateApplyWorkerThread(QThread):
    finished_result = Signal(dict)

    def __init__(
        self,
        project_root: Path = PROJECT_ROOT,
        update_info: dict[str, Any] | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._project_root = Path(project_root)
        self._update_info = copy.deepcopy(update_info) if isinstance(update_info, dict) else None

    def run(self) -> None:
        if not _UPDATER_AVAILABLE or _apply_bridge_update is None:
            self.finished_result.emit({"ok": False, "message": "当前为独立模式，无法自动更新"})
            return
        try:
            res = _apply_bridge_update(self._project_root, update_info=self._update_info)
        except Exception as exc:
            res = {"ok": False, "message": str(exc)}
        self.finished_result.emit(res)


class TaskCardWidget(TaskCardBase):
    """Interactive to-do card with clickable check-off circle, badges, and delete action."""

    def __init__(
        self,
        task: Any,
        *,
        compact: bool = False,
        scale: float = 1.0,
        theme_id: str = DEFAULT_THEME_ID,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.task = task
        self._theme_id = _normalize_theme_id(theme_id)
        is_light = _is_light_theme(self._theme_id)
        s = max(0.82, min(1.45, float(scale)))

        task_id = int(_task_get(task, "id", 0) or 0)
        title = str(_task_get(task, "title", "") or "")
        detail = str(_task_get(task, "detail", "") or "")
        priority = str(_task_get(task, "priority", "medium") or "medium").strip().lower()
        source_type = str(_task_get(task, "source_type", "manual") or "manual").strip().lower()
        source_chat = str(_task_get(task, "source_chat", "") or "")
        due_text = str(_task_get(task, "due_text", "") or "")
        lead_badge = str(_task_get(task, "lead_badge", "") or "")
        is_done = _is_done_task(task)
        is_urgent = (not is_done) and (
            priority == "high" or any(tok in lead_badge for tok in ("已截止", "今天", "预警", "剩", "紧急"))
        )

        if is_done:
            self.setObjectName("TaskCardDone")
        elif is_urgent and lead_badge:
            self.setObjectName("TaskCardUrgent")
        else:
            self.setObjectName("TaskCard")
        root, body = self._card_layout(task_id, is_done, compact, s, qq=True)

        title_lbl = QLabel(title)
        title_lbl.setWordWrap(True)
        title_lbl.setMinimumWidth(0)
        title_lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        t_font = QFont(self.font())
        t_font.setBold(True)
        t_font.setPointSize(max(8, round((10.0 if not compact else 9.5) * s)))
        t_font.setStrikeOut(is_done)
        title_lbl.setFont(t_font)
        title_lbl.setObjectName("TaskTitleDone" if is_done else "TaskTitle")
        body.addWidget(title_lbl)

        if detail:
            detail_lbl = QLabel(detail)
            detail_lbl.setWordWrap(True)
            detail_lbl.setMinimumWidth(0)
            detail_lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            detail_lbl.setObjectName("TaskDetail")
            detail_lbl.setStyleSheet(f"font-size: {max(10, round(11.5 * s))}px;")
            body.addWidget(detail_lbl)

        rose_fg, rose_bg = ("#be123c", "rgba(225,29,72,22)") if is_light else ("#fb7185", "rgba(244,63,94,44)")
        amber_fg, amber_bg = ("#b45309", "rgba(217,119,6,26)") if is_light else ("#fcd34d", "rgba(245,158,11,46)")
        qq_fg, qq_bg = ("#0369a1", "rgba(2,132,199,22)") if is_light else ("#38bdf8", "rgba(14,165,233,38)")
        man_fg, man_bg = ("#475569", "rgba(100,116,139,20)") if is_light else ("#cbd5e1", "rgba(148,163,184,30)")

        tags_row = QHBoxLayout()
        tags_row.setContentsMargins(0, 2, 0, 0)
        tags_row.setSpacing(5)

        if priority == "high" and not is_done:
            tags_row.addWidget(self._make_pill("高优", rose_fg, rose_bg, scale=s))

        plan = _task_get(task, "scheduled_date", "")
        start = _task_get(task, "starts_at", "")
        time_label = lead_badge or due_text or (f"📅 开始 {start}" if start else f"📅 计划 {plan}" if plan else "")
        if _task_get(task, "decision", "") == "candidate" and not is_done:
            time_label = "待确认"
        full_time_label = time_label
        if compact and "（" in time_label:
            time_label = time_label.split("（", 1)[0].strip() or time_label
        if time_label:
            limit = max(10, int((15 if compact else 26) / max(1.0, s)))
            t_fg, t_bg = (rose_fg, rose_bg) if any(x in time_label for x in ("已截止", "今天", "过期")) else (amber_fg, amber_bg)
            prefix = "" if any(ch in time_label for ch in ("⏰", "🚨", "⛔", "🔥", "📅")) else "⏰ "
            tags_row.addWidget(
                self._make_pill(
                    f"{prefix}{self._clip(time_label, limit)}",
                    t_fg,
                    t_bg,
                    tooltip=full_time_label,
                    scale=s,
                )
            )

        is_qq = source_type.startswith("qq")
        src_display = source_chat or ("QQ 群提炼" if is_qq else "手动新建")
        src_limit = max(9, int((13 if compact else 20) / max(1.0, s)))
        src_prefix = "🐧 " if is_qq else "📝 "
        tags_row.addWidget(
            self._make_pill(
                f"{src_prefix}{self._clip(src_display, src_limit)}",
                qq_fg if is_qq else man_fg,
                qq_bg if is_qq else man_bg,
                tooltip=src_display,
                scale=s,
            )
        )
        tags_row.addStretch(1)
        body.addLayout(tags_row)

        root.addLayout(body, 1)

        self._delete_button(root, task_id, s, "删除待办")

    @staticmethod
    def _make_pill(text: str, fg: str, bg: str, tooltip: str = "", scale: float = 1.0) -> QLabel:
        return TaskCardBase._make_pill(text, fg, bg, tooltip, scale, border=None)


class FloatingPillWidget(FloatingPillBase):
    """Draggable QQ-Blue capsule docked at screen edge (`● QQ待办 · N`)."""

    double_clicked_main = Signal()

    def __init__(self, parent: QWidget | None = None, *, theme_id: str = DEFAULT_THEME_ID):
        super().__init__(parent, 166, "● QQ待办 · 0")
        self.setToolTip("单击展开置顶小浮窗 · 双击打开 QQ 待办主窗口 · 拖拽移动位置")
        self._theme_id = _normalize_theme_id(theme_id)

        self._click_timer = QTimer(self)
        self._click_timer.setSingleShot(True)
        self._click_timer.setInterval(210)
        self._click_timer.timeout.connect(self.clicked_expand.emit)

        self.set_theme(self._theme_id)

    def set_theme(self, theme_id: str) -> None:
        tid = _normalize_theme_id(theme_id)
        self._theme_id = tid
        pill_styles = {
            "qq_midnight": (
                "qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #0099ff, stop:0.6 #0ea5e9, stop:1 #0284c7)",
                "rgba(186,230,253,130)",
                "#ffffff",
            ),
            "sky_porcelain": (
                "qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #ffffff, stop:1 #e0f2fe)",
                "rgba(2,132,199,170)",
                "#0369a1",
            ),
            "cyber_indigo": (
                "qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #06b6d4, stop:0.55 #4f46e5, stop:1 #818cf8)",
                "rgba(165,180,252,165)",
                "#ffffff",
            ),
            "warm_paper": (
                "qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #fffdf8, stop:1 #fef3c7)",
                "rgba(37,99,235,160)",
                "#1d4ed8",
            ),
        }
        self._style_pill(*pill_styles.get(tid, pill_styles[DEFAULT_THEME_ID]))

    def set_todo_count(self, count: int) -> None:
        self._todo_count = max(0, int(count))
        self._label.setText(f"● QQ待办 · {self._todo_count}" if self._todo_count > 0 else "✓ QQ待办 · 0")

    edge_padding = 20

    def _expand(self):
        self._click_timer.start()

    def mouseDoubleClickEvent(self, event: Any) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._click_timer.stop()
            self.double_clicked_main.emit()


class _TaskActions:
    def _snapshot(self):
        return _sort_tasks(self.store.list_tasks(include_done=True)), self.store.get_stats() or {}

    def _clear_done(self) -> None:
        for t in self.store.list_tasks(include_done=True):
            if _is_done_task(t):
                self.store.delete_task(int(_task_get(t, "id", 0) or 0))
        self.data_changed.emit()

    def _on_toggle(self, task_id: int, done: bool) -> None:
        self.store.set_task_status(task_id, "done" if done else "pending")
        self.data_changed.emit()

    def _on_delete(self, task_id: int) -> None:
        self.store.delete_task(task_id)
        self.data_changed.emit()



class FloatingMiniWidget(FloatingWidgetBase, _TaskActions):
    """Frameless translucent always-on-top QQ to-do widget with 8-way resize & font zoom."""

    DEFAULT_SIZE = (480, 690)
    MIN_SIZE = (440, 440)
    SIZE_PRESETS = ((440, 600, "紧凑"), (520, 720, "标准"), (660, 840, "宽屏"))

    switch_to_main = Signal()
    collapse_to_pill = Signal()
    request_scan = Signal()
    data_changed = Signal()
    theme_changed = Signal(str)

    def __init__(
        self,
        store: TodoStore,
        parent: QWidget | None = None,
        *,
        state_path: Path | None = None,
        theme_id: str | None = None,
    ):
        super().__init__(parent)
        self.store = store
        self._state_path = Path(state_path) if state_path is not None else get_ui_state_path()

        saved = load_ui_state(self._state_path)
        self._theme_id = _normalize_theme_id(theme_id or saved.get("theme"))
        self._build_widget(saved, "QQ 待办助手", make_app_icon(), ProgressRingWidget(36, theme_id=self._theme_id),
                           (("all", "全部"), ("pending", "待处理"), ("qq", "QQ群"), ("manual", "手动")), qq=True)
        self.setStyleSheet(build_theme_qss(self._theme_id))
        self._apply_zoom_styles()

    palette_for = staticmethod(_get_theme)

    def ensure_inside_screen(self, available_geo: QRect, *, margin: int = 32) -> None:
        self._keep_inside(available_geo, margin)

    def _add_scan_buttons(self, foot_lay):
        self._scan_btn = QPushButton("⚡ 扫描 QQ")
        self._scan_btn.setProperty("primary", True)
        self._scan_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._scan_btn.setToolTip("立即扫描 QQ 群消息并提炼待办")
        self._scan_btn.clicked.connect(self.request_scan.emit)
        foot_lay.addWidget(self._scan_btn)

    def _cycle_theme(self) -> None:
        ids = [t[0] for t in THEME_OPTIONS]
        idx = (ids.index(self._theme_id) + 1) % len(ids) if self._theme_id in ids else 0
        nxt = ids[idx]
        self.set_theme(nxt)
        self._save_ui_state()
        self.theme_changed.emit(nxt)

    def set_theme(self, theme_id: str) -> None:
        tid = _normalize_theme_id(theme_id)
        self._theme_id = tid
        self._ring.set_theme(tid)
        self._theme_btn.setText(_get_theme(tid)["short_name"])
        qss = build_theme_qss(tid)
        if self.styleSheet() != qss:
            self.setStyleSheet(qss)
        self._apply_zoom_styles()
        self.refresh_view()

    def set_scan_busy(self, busy: bool) -> None:
        self._scan_btn.setEnabled(not busy)
        self._scan_btn.setText("扫描中..." if busy else "⚡ 扫描 QQ")

    def _add_task(self) -> None:
        title = self._add_input.text().strip()
        if not title:
            return
        self._add_input.clear()
        self.store.add_manual_task(
            title=title,
            priority="high" if self._add_high else "medium",
            category="置顶浮窗",
        )
        self.data_changed.emit()

    def refresh_view(self, *, snapshot=None) -> None:
        tasks, stats = snapshot or self._snapshot()
        pending_cnt = int(stats.get("pending", sum(1 for t in tasks if not _is_done_task(t))))
        done_cnt = int(stats.get("done", sum(1 for t in tasks if _is_done_task(t))))
        total = int(stats.get("total", len(tasks)))
        pct = float(stats.get("completion_rate", (done_cnt / total * 100.0) if total else 0.0))

        self._ring.set_percent(pct)
        self._sub_lbl.setText(f"{pending_cnt} 待处理 · {done_cnt}/{total} 已完成")
        self._filter_btns["all"].setText(f"全部 {total}")
        self._filter_btns["pending"].setText(f"待处理 {pending_cnt}")
        qq_cnt = sum(1 for t in tasks if str(_task_get(t, "source_type", "")).startswith("qq"))
        man_cnt = total - qq_cnt
        self._filter_btns["qq"].setText(f"QQ群 {qq_cnt}")
        self._filter_btns["manual"].setText(f"手动 {man_cnt}")

        last_sync = str(stats.get("last_sync_at") or "").strip()
        last_mode = str(stats.get("last_source_mode") or "").strip()
        noise_cnt = int(stats.get("filtered_noise_count") or 0)
        if last_sync:
            mode_txt = "本地库" if "local" in last_mode else ("OneBot" if "onebot" in last_mode else "只读同步")
            self._banner.setText(f"🔒 {mode_txt} · 最近同步 {last_sync[:16]} · 已过滤 {noise_cnt} 条水群")
        else:
            self._banner.setText(f"🔒 本地只读解码不涉账号 · 已过滤 {noise_cnt} 条水群")

        if self._filter == "pending":
            visible = [t for t in tasks if not _is_done_task(t)]
        elif self._filter == "qq":
            visible = [t for t in tasks if str(_task_get(t, "source_type", "")).startswith("qq")]
        elif self._filter == "manual":
            visible = [t for t in tasks if not str(_task_get(t, "source_type", "")).startswith("qq")]
        else:
            visible = tasks

        while self._list_lay.count() > 1:
            item = self._list_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

        if not visible:
            empty = QLabel("当前分类下暂无待办 ✨")
            empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty.setObjectName("MutedLabel")
            empty.setStyleSheet("font-size: 13px; padding: 36px 8px; background: transparent;")
            self._list_lay.insertWidget(0, empty)
            return

        use_compact = self.width() < round(600 * max(1.0, self._zoom))
        for idx, t in enumerate(visible):
            card = TaskCardWidget(t, compact=use_compact, scale=self._zoom, theme_id=self._theme_id)
            card.toggled.connect(self._on_toggle)
            card.deleted.connect(self._on_delete)
            self._list_lay.insertWidget(idx, card)


class DesktopMainWindow(DesktopWindowBase, _TaskActions):
    """Pure 2-tab QQ 待办助手 Desktop Studio (`📋 日常待办` + `🐧 QQ 同步与 AI`)."""

    switch_to_floating = Signal()
    switch_to_pill = Signal()
    request_scan = Signal()
    data_changed = Signal()
    config_saved = Signal(dict)
    theme_changed = Signal(str)

    def __init__(
        self,
        store: TodoStore,
        config: dict[str, Any] | None = None,
        parent: QWidget | None = None,
        *,
        state_path: Path | None = None,
    ):
        super().__init__(parent)
        self.store = store
        self._config: dict[str, Any] = copy.deepcopy(config) if isinstance(config, dict) else load_config()
        self._state_path = Path(state_path) if state_path is not None else get_ui_state_path()

        saved_ui = load_ui_state(self._state_path)
        cfg_theme = (self._config.get("ui") or {}).get("theme") if isinstance(self._config.get("ui"), dict) else None
        self._theme_id = _normalize_theme_id(saved_ui.get("theme") or cfg_theme)

        self._source_filter = "all"
        self._quick_prio = "medium"
        self._cfg_syncing = False
        self._provider_drafts: dict[str, dict[str, str]] = {}
        self._fetched_models: dict[str, list[str]] = {}
        self._active_provider = "ollama"
        self._qq_test_thread: QQSourceTestWorkerThread | None = None
        self._llm_test_thread: LLMTestWorkerThread | None = None
        self._llm_models_thread: LLMModelsWorkerThread | None = None
        self._update_check_thread: UpdateCheckWorkerThread | None = None
        self._update_apply_thread: UpdateApplyWorkerThread | None = None
        self._latest_update_info: dict[str, Any] | None = None

        self.setWindowTitle("QQ 待办助手 · 桌面工作台")
        self.setWindowIcon(make_app_icon())
        self.resize(1160, 740)
        self.setMinimumSize(1090, 640)

        root = QWidget()
        root.setObjectName("MainRoot")
        self.setCentralWidget(root)
        main_lay = QHBoxLayout(root)
        main_lay.setContentsMargins(0, 0, 0, 0)
        main_lay.setSpacing(0)

        # Left Sidebar (Clean 2-tab navigation + 4-skin quick switcher + Floating/Pill launchers)
        sidebar = QFrame()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(226)
        sb_lay = QVBoxLayout(sidebar)
        sb_lay.setContentsMargins(16, 20, 16, 16)
        sb_lay.setSpacing(8)

        brand_row = QHBoxLayout()
        brand_row.setSpacing(10)
        icon_lbl = QLabel()
        icon_lbl.setPixmap(make_app_icon(38).pixmap(38, 38))
        brand_row.addWidget(icon_lbl)
        b_col = QVBoxLayout()
        b_col.setSpacing(2)
        b_t = QLabel("QQ 待办助手")
        b_t.setObjectName("BrandTitle")
        b_t.setStyleSheet("font-size: 16px; font-weight: 800;")
        b_s = QLabel("本地只读 · 不登账号 · 4 套皮肤")
        b_s.setObjectName("BrandSub")
        b_s.setStyleSheet("font-size: 10px; font-weight: 700;")
        b_col.addWidget(b_t)
        b_col.addWidget(b_s)
        brand_row.addLayout(b_col, 1)
        sb_lay.addLayout(brand_row)
        sb_lay.addSpacing(14)

        self._nav_btns: list[QPushButton] = []
        for idx, text in enumerate(("📋  日常待办", "🐧  QQ 同步与 AI")):
            b = QPushButton(text)
            b.setProperty("nav", True)
            b.setProperty("active", idx == 0)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _=False, i=idx: self._switch_tab(i))
            self._nav_btns.append(b)
            sb_lay.addWidget(b)

        sb_lay.addStretch(1)

        # 4-skin quick switcher card
        theme_card = QFrame()
        theme_card.setObjectName("ThemeCard")
        t_lay = QVBoxLayout(theme_card)
        t_lay.setContentsMargins(10, 9, 10, 9)
        t_lay.setSpacing(6)
        t_lbl = QLabel("🎨 4 套 QQ 皮肤")
        t_lbl.setObjectName("MutedLabel")
        t_lbl.setStyleSheet("font-size: 11px; font-weight: 700;")
        t_lay.addWidget(t_lbl)
        self._theme_combo = QComboBox()
        for tid, tname, _short in THEME_OPTIONS:
            self._theme_combo.addItem(tname, tid)
        t_idx = self._theme_combo.findData(self._theme_id)
        if t_idx >= 0:
            self._theme_combo.setCurrentIndex(t_idx)
        self._theme_combo.setCursor(Qt.CursorShape.PointingHandCursor)
        self._theme_combo.currentIndexChanged.connect(self._on_theme_combo_changed)
        t_lay.addWidget(self._theme_combo)
        sb_lay.addWidget(theme_card)

        self._side_scan_btn = QPushButton("⚡ 立即扫描 QQ")
        self._side_scan_btn.setProperty("primary", True)
        self._side_scan_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._side_scan_btn.setToolTip("立即读取本地 QQ 数据源并提炼新待办")
        self._side_scan_btn.clicked.connect(self.request_scan.emit)
        sb_lay.addWidget(self._side_scan_btn)

        to_float_btn = QPushButton("📌 置顶浮窗")
        to_float_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        to_float_btn.clicked.connect(self.switch_to_floating.emit)
        sb_lay.addWidget(to_float_btn)

        to_pill_btn = QPushButton("● 贴边球")
        to_pill_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        to_pill_btn.clicked.connect(self.switch_to_pill.emit)
        sb_lay.addWidget(to_pill_btn)

        main_lay.addWidget(sidebar)

        # Stacked 2-Tab Pages
        self._stack = QStackedWidget()
        self._stack.addWidget(self._build_todo_page())
        self._stack.addWidget(self._build_sync_ai_page())
        self._stack.setCurrentIndex(0)
        main_lay.addWidget(self._stack, 1)

        self._load_config_into_form(self._config)
        self.set_theme(self._theme_id, persist=False)

    def _build_todo_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(12)

        # Top privacy & status ribbon
        ribbon = QFrame()
        ribbon.setObjectName("RibbonBar")
        rb = QHBoxLayout(ribbon)
        rb.setContentsMargins(14, 9, 12, 9)
        rb.setSpacing(8)

        self._ribbon_privacy = QLabel("🔒 本地只读 · 不登账号")
        self._ribbon_privacy.setStyleSheet("font-size: 12px; font-weight: 700; background: transparent;")
        rb.addWidget(self._ribbon_privacy)

        self._sync_pill = QLabel("● 就绪")
        self._sync_pill.setStyleSheet("font-size: 11px; font-weight: 700; padding: 3px 9px; border-radius: 10px;")
        rb.addWidget(self._sync_pill)
        rb.addStretch(1)

        self._ribbon_theme_btns: dict[str, QPushButton] = {}
        for tid, _full, short_name in THEME_OPTIONS:
            tb = QPushButton(short_name)
            tb.setProperty("chip", True)
            tb.setProperty("active", tid == self._theme_id)
            tb.setCursor(Qt.CursorShape.PointingHandCursor)
            tb.clicked.connect(lambda _=False, t=tid: self.set_theme(t))
            self._ribbon_theme_btns[tid] = tb
            rb.addWidget(tb)

        rb_float = QPushButton("📌 置顶浮窗")
        rb_float.setCursor(Qt.CursorShape.PointingHandCursor)
        rb_float.clicked.connect(self.switch_to_floating.emit)
        rb.addWidget(rb_float)

        rb_pill = QPushButton("● 贴边球")
        rb_pill.setCursor(Qt.CursorShape.PointingHandCursor)
        rb_pill.clicked.connect(self.switch_to_pill.emit)
        rb.addWidget(rb_pill)
        lay.addWidget(ribbon)

        # Two-column workspace body
        body = QHBoxLayout()
        body.setSpacing(14)

        # Left stats & status column
        left_col = QVBoxLayout()
        left_col.setSpacing(10)
        left_host = QWidget()
        left_host.setFixedWidth(264)
        left_host.setLayout(left_col)

        ring_card = QFrame()
        ring_card.setObjectName("KpiCard")
        rl = QHBoxLayout(ring_card)
        rl.setContentsMargins(16, 14, 16, 14)
        rl.setSpacing(14)
        self._main_ring = ProgressRingWidget(66, theme_id=self._theme_id)
        rl.addWidget(self._main_ring)
        r_txt = QVBoxLayout()
        r_txt.setSpacing(3)
        rl1 = QLabel("今日完成率")
        rl1.setObjectName("MutedLabel")
        rl1.setStyleSheet("font-size: 12px; font-weight: 700;")
        self._kpi_pct_lbl = QLabel("0%")
        self._kpi_pct_lbl.setObjectName("KpiRatio")
        self._kpi_pct_lbl.setStyleSheet("font-size: 22px; font-weight: 800;")
        self._kpi_ratio_lbl = QLabel("0 / 0 项已完成")
        self._kpi_ratio_lbl.setObjectName("MutedLabel")
        self._kpi_ratio_lbl.setStyleSheet("font-size: 11.5px;")
        r_txt.addWidget(rl1)
        r_txt.addWidget(self._kpi_pct_lbl)
        r_txt.addWidget(self._kpi_ratio_lbl)
        rl.addLayout(r_txt, 1)
        left_col.addWidget(ring_card)

        self._kpi_pending_val = self._make_kpi_card(left_col, "待处理", "0", "当前待办与预警任务")
        self._kpi_noise_val = self._make_kpi_card(left_col, "已过滤水群", "0", "自动屏蔽 +1 / 收到 / 闲聊")
        self._kpi_done_val = self._make_kpi_card(left_col, "今日已完成", "0", "已完成事项自动沉底")

        # Active Theme & Source Mode status card
        status_card = QFrame()
        status_card.setObjectName("PanelCard")
        sc_lay = QVBoxLayout(status_card)
        sc_lay.setContentsMargins(14, 12, 14, 12)
        sc_lay.setSpacing(5)
        sc_h = QLabel("当前工作态")
        sc_h.setObjectName("SectionHeading")
        sc_h.setStyleSheet("font-size: 11.5px; font-weight: 700;")
        self._status_theme_lbl = QLabel("皮肤：星夜企鹅蓝")
        self._status_theme_lbl.setStyleSheet("font-size: 12px; font-weight: 600; background: transparent;")
        self._status_source_lbl = QLabel("数据源：本地只读解码 nt_msg.db")
        self._status_source_lbl.setWordWrap(True)
        self._status_source_lbl.setStyleSheet("font-size: 12px; background: transparent;")
        self._status_ai_lbl = QLabel("AI 引擎：Ollama (qwen2.5:7b)")
        self._status_ai_lbl.setWordWrap(True)
        self._status_ai_lbl.setObjectName("MutedLabel")
        self._status_ai_lbl.setStyleSheet("font-size: 11.5px;")
        go_cfg_btn = QPushButton("🐧 配置 QQ 数据源与 AI →")
        go_cfg_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        go_cfg_btn.clicked.connect(lambda: self._switch_tab(1))
        sc_lay.addWidget(sc_h)
        sc_lay.addWidget(self._status_theme_lbl)
        sc_lay.addWidget(self._status_source_lbl)
        sc_lay.addWidget(self._status_ai_lbl)
        sc_lay.addSpacing(4)
        sc_lay.addWidget(go_cfg_btn)
        left_col.addWidget(status_card)
        left_col.addStretch(1)
        body.addWidget(left_host)

        # Right task workspace column
        right_col = QVBoxLayout()
        right_col.setSpacing(10)

        # Quick-add bar
        add_card = QFrame()
        add_card.setObjectName("PanelCard")
        al = QHBoxLayout(add_card)
        al.setContentsMargins(12, 10, 12, 10)
        al.setSpacing(8)
        self._m_title = QLineEdit()
        self._m_title.setPlaceholderText("随手记一条待办，回车直接存...")
        self._m_title.returnPressed.connect(self._add_task)
        al.addWidget(self._m_title, 3)

        self._m_due = QLineEdit()
        self._m_due.setPlaceholderText("截止时间（可选）")
        self._m_due.returnPressed.connect(self._add_task)
        al.addWidget(self._m_due, 1)

        self._m_prio_pill = QPushButton("优先级：普通")
        self._m_prio_pill.setProperty("chip", True)
        self._m_prio_pill.setCursor(Qt.CursorShape.PointingHandCursor)
        self._m_prio_pill.setToolTip("点击切换优先级：普通 → 高优 → 低优")
        self._m_prio_pill.clicked.connect(self._cycle_quick_priority)
        al.addWidget(self._m_prio_pill)

        add_btn = QPushButton("回车新建")
        add_btn.setProperty("primary", True)
        add_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        add_btn.clicked.connect(self._add_task)
        al.addWidget(add_btn)
        right_col.addWidget(add_card)

        # Source filter pills + Live search + Scan/Clear
        bar = QHBoxLayout()
        bar.setSpacing(7)
        self._source_filter_btns: dict[str, QPushButton] = {}
        for k, label in (("all", "全部"), ("qq", "QQ 群提炼"), ("manual", "手动新建")):
            b = QPushButton(label)
            b.setProperty("chip", True)
            b.setProperty("active", k == self._source_filter)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _=False, key=k: self._set_source_filter(key))
            self._source_filter_btns[k] = b
            bar.addWidget(b)
        bar.addStretch(1)

        self._m_search = QLineEdit()
        self._m_search.setPlaceholderText("搜索待办、群名或备注...")
        self._m_search.setMinimumWidth(110)
        self._m_search.setMaximumWidth(210)
        self._m_search.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._m_search.textChanged.connect(lambda _: self.refresh_view())
        bar.addWidget(self._m_search)

        self._main_scan_btn = QPushButton("⚡ 扫描 QQ")
        self._main_scan_btn.setProperty("primary", True)
        self._main_scan_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._main_scan_btn.clicked.connect(self.request_scan.emit)
        bar.addWidget(self._main_scan_btn)

        clear_btn = QPushButton("清完成")
        clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        clear_btn.clicked.connect(self._clear_done)
        bar.addWidget(clear_btn)
        right_col.addLayout(bar)

        # Scrollable task list
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._m_list_host = QWidget()
        self._m_list_host.setMinimumWidth(0)
        self._m_list_host.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self._m_list_host.setStyleSheet("background: transparent;")
        self._m_list_lay = QVBoxLayout(self._m_list_host)
        self._m_list_lay.setContentsMargins(0, 2, 6, 8)
        self._m_list_lay.setSpacing(9)
        self._m_list_lay.addStretch(1)
        scroll.setWidget(self._m_list_host)
        right_col.addWidget(scroll, 1)

        body.addLayout(right_col, 1)
        lay.addLayout(body, 1)
        return page

    def _make_kpi_card(self, parent_lay: QVBoxLayout, label: str, val: str, sub: str) -> QLabel:
        card = QFrame()
        card.setObjectName("KpiCard")
        cl = QVBoxLayout(card)
        cl.setContentsMargins(15, 11, 15, 11)
        cl.setSpacing(2)
        top_row = QHBoxLayout()
        l1 = QLabel(label)
        l1.setObjectName("MutedLabel")
        l1.setStyleSheet("font-size: 12px; font-weight: 700;")
        l2 = QLabel(val)
        l2.setStyleSheet("font-size: 24px; font-weight: 800; background: transparent;")
        top_row.addWidget(l1)
        top_row.addStretch(1)
        top_row.addWidget(l2)
        sub_l = QLabel(sub)
        sub_l.setObjectName("MutedLabel")
        sub_l.setStyleSheet("font-size: 11px;")
        cl.addLayout(top_row)
        cl.addWidget(sub_l)
        parent_lay.addWidget(card)
        return l2

    def _build_sync_ai_page(self) -> QWidget:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        page = QWidget()
        page.setObjectName("SyncPage")
        page.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        page.setStyleSheet("QWidget#SyncPage { background: transparent; }")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(22, 18, 22, 20)
        lay.setSpacing(14)

        h = QLabel("QQ 双模式同步与 AI 模型引擎")
        h.setObjectName("PageHeading")
        h.setStyleSheet("font-size: 21px; font-weight: 800;")
        lay.addWidget(h)
        sub_h = QLabel("100% 本地只读采集 · 严禁任何发消息或改写操作 · 自由切换本地 Ollama / LM Studio 与 DeepSeek API")
        sub_h.setObjectName("MutedLabel")
        sub_h.setWordWrap(True)
        sub_h.setStyleSheet("font-size: 12.5px;")
        lay.addWidget(sub_h)

        # Section A — QQ 双模式数据源配置
        qq_card = QFrame()
        qq_card.setObjectName("PanelCard")
        ql = QVBoxLayout(qq_card)
        ql.setContentsMargins(18, 15, 18, 15)
        ql.setSpacing(10)

        sec_a = QLabel("🐧 Section A · QQ 双模式数据源配置（100% 本地只读）")
        sec_a.setObjectName("BrandTitle")
        sec_a.setStyleSheet("font-size: 14.5px; font-weight: 800;")
        ql.addWidget(sec_a)

        row_mode = QHBoxLayout()
        row_mode.setSpacing(8)
        m_lbl = QLabel("数据源模式：")
        m_lbl.setFixedWidth(92)
        row_mode.addWidget(m_lbl)
        self._qq_mode_combo = QComboBox()
        for code, label in QQ_SOURCE_OPTIONS:
            self._qq_mode_combo.addItem(label, code)
        self._qq_mode_combo.currentIndexChanged.connect(self._on_qq_mode_changed)
        row_mode.addWidget(self._qq_mode_combo, 1)
        ql.addLayout(row_mode)

        self._qq_privacy_banner = QLabel("")
        self._qq_privacy_banner.setWordWrap(True)
        ql.addWidget(self._qq_privacy_banner)

        # Local DB controls
        self._local_db_box = QWidget()
        self._local_db_box.setObjectName("LocalDbBox")
        self._local_db_box.setStyleSheet("QWidget#LocalDbBox { background: transparent; }")
        ldb_lay = QVBoxLayout(self._local_db_box)
        ldb_lay.setContentsMargins(0, 2, 0, 2)
        ldb_lay.setSpacing(8)

        r_path = QHBoxLayout()
        r_path.setSpacing(8)
        p_lbl = QLabel("数据库路径：")
        p_lbl.setFixedWidth(92)
        r_path.addWidget(p_lbl)
        self._ldb_path = QLineEdit()
        self._ldb_path.setPlaceholderText("nt_msg.db 或 nt_msg_plain.db 路径（可点击右侧自动探测）")
        r_path.addWidget(self._ldb_path, 1)

        detect_btn = QPushButton("🔍 自动探测本机 QQNT")
        detect_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        detect_btn.clicked.connect(self._on_detect_qq_dbs)
        r_path.addWidget(detect_btn)

        browse_btn = QPushButton("📂 浏览")
        browse_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        browse_btn.clicked.connect(self._on_browse_qq_db)
        r_path.addWidget(browse_btn)
        ldb_lay.addLayout(r_path)

        r_key = QHBoxLayout()
        r_key.setSpacing(8)
        k_lbl = QLabel("DB Key：")
        k_lbl.setFixedWidth(92)
        r_key.addWidget(k_lbl)
        self._ldb_key = QLineEdit()
        self._ldb_key.setEchoMode(QLineEdit.EchoMode.Password)
        self._ldb_key.setPlaceholderText("SQLCipher 密钥（明文 nt_msg_plain.db 可留空）")
        r_key.addWidget(self._ldb_key, 1)

        self._ldb_key_eye = QPushButton("显示")
        self._ldb_key_eye.setProperty("iconBtn", True)
        self._ldb_key_eye.setCheckable(True)
        self._ldb_key_eye.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ldb_key_eye.clicked.connect(
            lambda: self._toggle_secret_echo(self._ldb_key, self._ldb_key_eye)
        )
        r_key.addWidget(self._ldb_key_eye)

        self._ldb_private_chk = QCheckBox("含私聊消息")
        self._ldb_private_chk.setCursor(Qt.CursorShape.PointingHandCursor)
        r_key.addWidget(self._ldb_private_chk)
        ldb_lay.addLayout(r_key)
        ql.addWidget(self._local_db_box)

        # OneBot controls
        self._onebot_box = QWidget()
        self._onebot_box.setObjectName("OneBotBox")
        self._onebot_box.setStyleSheet("QWidget#OneBotBox { background: transparent; }")
        ob_lay = QVBoxLayout(self._onebot_box)
        ob_lay.setContentsMargins(0, 2, 0, 2)
        ob_lay.setSpacing(8)

        r_ob_url = QHBoxLayout()
        r_ob_url.setSpacing(8)
        ou_lbl = QLabel("OneBot 地址：")
        ou_lbl.setFixedWidth(92)
        r_ob_url.addWidget(ou_lbl)
        self._ob_url = QLineEdit()
        self._ob_url.setPlaceholderText("http://127.0.0.1:3000")
        r_ob_url.addWidget(self._ob_url, 1)

        r_ob_url.addWidget(QLabel("每群拉取条数："))
        self._ob_limit = QSpinBox()
        self._ob_limit.setRange(5, 200)
        self._ob_limit.setValue(40)
        r_ob_url.addWidget(self._ob_limit)
        ob_lay.addLayout(r_ob_url)

        r_ob_tok = QHBoxLayout()
        r_ob_tok.setSpacing(8)
        ot_lbl = QLabel("Access Token：")
        ot_lbl.setFixedWidth(92)
        r_ob_tok.addWidget(ot_lbl)
        self._ob_token = QLineEdit()
        self._ob_token.setEchoMode(QLineEdit.EchoMode.Password)
        self._ob_token.setPlaceholderText("可选 · 仅用于本机只读鉴权")
        r_ob_tok.addWidget(self._ob_token, 1)

        self._ob_tok_eye = QPushButton("显示")
        self._ob_tok_eye.setProperty("iconBtn", True)
        self._ob_tok_eye.setCheckable(True)
        self._ob_tok_eye.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ob_tok_eye.clicked.connect(
            lambda: self._toggle_secret_echo(self._ob_token, self._ob_tok_eye)
        )
        r_ob_tok.addWidget(self._ob_tok_eye)
        ob_lay.addLayout(r_ob_tok)
        ql.addWidget(self._onebot_box)

        # Section A action row
        r_qq_act = QHBoxLayout()
        r_qq_act.setSpacing(8)
        self._qq_status_msg = QLabel("提示：支持先测试数据源，再一键扫描提炼待办。")
        self._qq_status_msg.setObjectName("MutedLabel")
        self._qq_status_msg.setWordWrap(True)
        self._qq_status_msg.setStyleSheet("font-size: 12px;")
        r_qq_act.addWidget(self._qq_status_msg, 1)

        self._test_qq_btn = QPushButton("🔌 测试 QQ 数据源")
        self._test_qq_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._test_qq_btn.clicked.connect(self._start_test_qq_source)
        r_qq_act.addWidget(self._test_qq_btn)

        self._tab_scan_btn = QPushButton("⚡ 立即扫描提炼待办")
        self._tab_scan_btn.setProperty("primary", True)
        self._tab_scan_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._tab_scan_btn.clicked.connect(self.request_scan.emit)
        r_qq_act.addWidget(self._tab_scan_btn)
        ql.addLayout(r_qq_act)
        lay.addWidget(qq_card)

        # Section B — AI 模型引擎配置
        ai_card = QFrame()
        ai_card.setObjectName("PanelCard")
        al = QVBoxLayout(ai_card)
        al.setContentsMargins(18, 15, 18, 15)
        al.setSpacing(10)

        sec_b = QLabel("🤖 Section B · AI 模型引擎配置（本地模型 / DeepSeek 自由切换）")
        sec_b.setObjectName("BrandTitle")
        sec_b.setStyleSheet("font-size: 14.5px; font-weight: 800;")
        al.addWidget(sec_b)

        r_prov = QHBoxLayout()
        r_prov.setSpacing(8)
        pr_lbl = QLabel("推理引擎：")
        pr_lbl.setFixedWidth(92)
        r_prov.addWidget(pr_lbl)
        self._ai_provider = QComboBox()
        for code, label in AI_PROVIDER_OPTIONS:
            self._ai_provider.addItem(label, code)
        self._ai_provider.currentIndexChanged.connect(self._on_ai_provider_changed)
        r_prov.addWidget(self._ai_provider, 1)
        al.addLayout(r_prov)

        self._ai_privacy_banner = QLabel("")
        self._ai_privacy_banner.setWordWrap(True)
        al.addWidget(self._ai_privacy_banner)

        r_url = QHBoxLayout()
        r_url.setSpacing(8)
        u_lbl = QLabel("接口地址：")
        u_lbl.setFixedWidth(92)
        r_url.addWidget(u_lbl)
        self._ai_base_url = QLineEdit()
        self._ai_base_url.setPlaceholderText("http://127.0.0.1:11434")
        r_url.addWidget(self._ai_base_url, 1)
        al.addLayout(r_url)

        r_mod = QHBoxLayout()
        r_mod.setSpacing(8)
        mo_lbl = QLabel("模型名称：")
        mo_lbl.setFixedWidth(92)
        r_mod.addWidget(mo_lbl)
        self._ai_model = QComboBox()
        self._ai_model.setEditable(False)
        self._ai_model.setPlaceholderText("请点击「获取模型列表」")
        self._ai_model.setMinimumWidth(168)
        self._ai_model.setToolTip("模型只能从服务商实际返回的列表中选择，不能手动填写")
        r_mod.addWidget(self._ai_model, 1)

        self._fetch_models_btn = QPushButton("📋 获取模型列表")
        self._fetch_models_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._fetch_models_btn.clicked.connect(self._start_fetch_models)
        r_mod.addWidget(self._fetch_models_btn)
        al.addLayout(r_mod)

        r_akey = QHBoxLayout()
        r_akey.setSpacing(8)
        ak_lbl = QLabel("API Key：")
        ak_lbl.setFixedWidth(92)
        r_akey.addWidget(ak_lbl)
        self._ai_api_key = QLineEdit()
        self._ai_api_key.setEchoMode(QLineEdit.EchoMode.Password)
        r_akey.addWidget(self._ai_api_key, 1)
        self._ai_base_url.textChanged.connect(self._on_ai_endpoint_changed)
        self._ai_api_key.textChanged.connect(self._on_ai_endpoint_changed)

        self._ai_key_eye = QPushButton("显示")
        self._ai_key_eye.setProperty("iconBtn", True)
        self._ai_key_eye.setCheckable(True)
        self._ai_key_eye.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ai_key_eye.clicked.connect(
            lambda: self._toggle_secret_echo(self._ai_api_key, self._ai_key_eye)
        )
        r_akey.addWidget(self._ai_key_eye)
        al.addLayout(r_akey)

        # Sync cadence & auto-complete controls
        r_sync = QHBoxLayout()
        r_sync.setSpacing(12)
        self._sync_enabled_chk = QCheckBox("开启定时自动扫描")
        self._sync_enabled_chk.setCursor(Qt.CursorShape.PointingHandCursor)
        r_sync.addWidget(self._sync_enabled_chk)

        r_sync.addWidget(QLabel("间隔(分)："))
        self._sync_interval = QSpinBox()
        self._sync_interval.setRange(5, 240)
        self._sync_interval.setValue(15)
        r_sync.addWidget(self._sync_interval)

        r_sync.addWidget(QLabel("回看(小时)："))
        self._sync_lookback = QSpinBox()
        self._sync_lookback.setRange(1, 168)
        self._sync_lookback.setValue(24)
        r_sync.addWidget(self._sync_lookback)

        self._sync_autocomplete_chk = QCheckBox("根据群聊后续自动画勾")
        self._sync_autocomplete_chk.setCursor(Qt.CursorShape.PointingHandCursor)
        r_sync.addWidget(self._sync_autocomplete_chk)
        r_sync.addStretch(1)
        al.addLayout(r_sync)

        r_ai_act = QHBoxLayout()
        r_ai_act.setSpacing(8)
        self._ai_status_msg = QLabel("提示：修改后点击「💾 保存全部配置」立即持久化并生效。")
        self._ai_status_msg.setObjectName("MutedLabel")
        self._ai_status_msg.setWordWrap(True)
        self._ai_status_msg.setStyleSheet("font-size: 12px;")
        r_ai_act.addWidget(self._ai_status_msg, 1)

        self._test_llm_btn = QPushButton("🔌 测试模型连接")
        self._test_llm_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._test_llm_btn.clicked.connect(self._start_test_llm)
        r_ai_act.addWidget(self._test_llm_btn)

        save_btn = QPushButton("💾 保存全部配置")
        save_btn.setProperty("primary", True)
        save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        save_btn.clicked.connect(self._save_all_config)
        r_ai_act.addWidget(save_btn)
        al.addLayout(r_ai_act)
        lay.addWidget(ai_card)

        # Section C — Compact GitHub Software Updater
        upd_card = QFrame()
        upd_card.setObjectName("PanelCard")
        ul = QHBoxLayout(upd_card)
        ul.setContentsMargins(18, 12, 18, 12)
        ul.setSpacing(10)

        upd_info_col = QVBoxLayout()
        upd_info_col.setSpacing(3)
        mode_hint = (
            ("Git 仓库" if _detect_install_mode(PROJECT_ROOT) == "git" else "ZIP 绿色包")
            if (_UPDATER_AVAILABLE and _detect_install_mode is not None)
            else "独立运行"
        )
        upd_title = QLabel(f"Section C · 软件更新（当前 v{_BRIDGE_APP_VERSION} · {mode_hint}）")
        upd_title.setObjectName("BrandTitle")
        upd_title.setStyleSheet("font-size: 13.5px; font-weight: 800;")
        self._upd_status_lbl = QLabel(
            "检查 GitHub 仓库最新版本，安全更新自动保留数据库与个人配置。"
            if _UPDATER_AVAILABLE
            else "独立运行模式：未检测到内置 bridge.updater 模块。"
        )
        self._upd_status_lbl.setObjectName("MutedLabel")
        self._upd_status_lbl.setWordWrap(True)
        self._upd_status_lbl.setStyleSheet("font-size: 12px;")
        upd_info_col.addWidget(upd_title)
        upd_info_col.addWidget(self._upd_status_lbl)
        ul.addLayout(upd_info_col, 1)

        self._upd_check_btn = QPushButton("检查更新")
        self._upd_check_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._upd_check_btn.setEnabled(_UPDATER_AVAILABLE)
        self._upd_check_btn.clicked.connect(self._start_check_updates)
        ul.addWidget(self._upd_check_btn)

        self._upd_apply_btn = QPushButton("一键安全更新")
        self._upd_apply_btn.setProperty("primary", True)
        self._upd_apply_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._upd_apply_btn.setEnabled(False)
        self._upd_apply_btn.clicked.connect(self._start_apply_update)
        ul.addWidget(self._upd_apply_btn)
        lay.addWidget(upd_card)

        lay.addStretch(1)

        scroll.setWidget(page)
        return scroll

    def current_theme(self) -> str:
        return self._theme_id

    def _on_theme_combo_changed(self, _idx: int = -1) -> None:
        tid = str(self._theme_combo.currentData() or DEFAULT_THEME_ID)
        self.set_theme(tid)

    def set_theme(self, theme_id: str, *, persist: bool = True) -> None:
        tid = _normalize_theme_id(theme_id)
        self._theme_id = tid
        idx = self._theme_combo.findData(tid)
        if idx >= 0 and self._theme_combo.currentIndex() != idx:
            self._theme_combo.blockSignals(True)
            self._theme_combo.setCurrentIndex(idx)
            self._theme_combo.blockSignals(False)
        for k, btn in self._ribbon_theme_btns.items():
            btn.setProperty("active", k == tid)
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        self.setStyleSheet(build_theme_qss(tid))
        self._apply_theme_widgets(tid)
        if persist:
            save_ui_state({"theme": tid}, self._state_path)
            ui_cfg = self._config.setdefault("ui", {})
            if isinstance(ui_cfg, dict):
                ui_cfg["theme"] = tid
        self.refresh_view()
        self.theme_changed.emit(tid)

    def _apply_theme_widgets(self, theme_id: str) -> None:
        pal = _get_theme(theme_id)
        is_light = bool(pal["is_light"])
        self._main_ring.set_theme(theme_id)
        self._kpi_pending_val.setStyleSheet(
            f"color: {pal['kpi_pending']}; font-size: 24px; font-weight: 800; background: transparent;"
        )
        self._kpi_noise_val.setStyleSheet(
            f"color: {pal['kpi_noise']}; font-size: 24px; font-weight: 800; background: transparent;"
        )
        self._kpi_done_val.setStyleSheet(
            f"color: {pal['kpi_done']}; font-size: 24px; font-weight: 800; background: transparent;"
        )
        pill_bg = "rgba(2, 132, 199, 22)" if is_light else "rgba(14, 165, 233, 38)"
        pill_fg = "#0369a1" if is_light else "#7dd3fc"
        pill_bd = "rgba(2, 132, 199, 95)" if is_light else "rgba(56, 189, 248, 110)"
        self._sync_pill.setStyleSheet(
            f"color: {pill_fg}; background-color: {pill_bg}; border: 1px solid {pill_bd}; "
            "border-radius: 10px; padding: 3px 9px; font-size: 11px; font-weight: 700;"
        )
        self._ribbon_privacy.setStyleSheet(
            f"color: {pal['title']}; font-size: 12px; font-weight: 700; background: transparent;"
        )
        self._update_qq_privacy_banner()
        self._update_ai_privacy_banner()
        self._refresh_status_card()

    def _update_qq_privacy_banner(self) -> None:
        mode = str(self._qq_mode_combo.currentData() or "local_db")
        is_light = _is_light_theme(self._theme_id)
        if mode == "onebot":
            txt = "⚡ 仅连接本机 127.0.0.1 OneBot 只读接口 · 严禁发消息接口"
            fg = "#b45309" if is_light else "#fcd34d"
            bg = "rgba(217, 119, 6, 20)" if is_light else "rgba(245, 158, 11, 28)"
            bd = "rgba(217, 119, 6, 115)" if is_light else "rgba(251, 191, 36, 110)"
        elif mode == "auto":
            txt = "🔒 自动模式：优先纯本地只读解码 nt_msg.db，未就绪时自动回退本机 OneBot 只读接口 · 零写操作"
            fg = "#0369a1" if is_light else "#7dd3fc"
            bg = "rgba(2, 132, 199, 18)" if is_light else "rgba(14, 165, 233, 28)"
            bd = "rgba(2, 132, 199, 105)" if is_light else "rgba(56, 189, 248, 110)"
        else:
            txt = "🔒 纯本地只读解码 nt_msg.db · 不登 QQ 账号 · 免导历史 · 聊天不出电脑"
            fg = "#047857" if is_light else "#6ee7b7"
            bg = "rgba(5, 150, 105, 18)" if is_light else "rgba(16, 185, 129, 28)"
            bd = "rgba(5, 150, 105, 115)" if is_light else "rgba(52, 211, 153, 110)"
        self._qq_privacy_banner.setText(txt)
        self._qq_privacy_banner.setStyleSheet(
            f"background: {bg}; border: 1px solid {bd}; border-radius: 9px; "
            f"padding: 7px 11px; color: {fg}; font-size: 12px; font-weight: 700;"
        )

    def _update_ai_privacy_banner(self) -> None:
        prov = str(self._ai_provider.currentData() or "ollama")
        preset = LLM_PROVIDER_PRESETS.get(prov) or LLM_PROVIDER_PRESETS["ollama"]
        is_light = _is_light_theme(self._theme_id)
        if prov in ("ollama", "local_openai"):
            txt = f"🔒 纯本地模型推理（断网可用 · 0 云端上传） · {preset['privacy_hint']}"
            fg = "#047857" if is_light else "#6ee7b7"
            bg = "rgba(5, 150, 105, 18)" if is_light else "rgba(16, 185, 129, 28)"
            bd = "rgba(5, 150, 105, 115)" if is_light else "rgba(52, 211, 153, 110)"
        else:
            txt = f"☁️ 本地解码 QQ 消息，仅向配置的云端 API 发送过滤水群后的精华摘要 · {preset['privacy_hint']}"
            fg = "#0369a1" if is_light else "#7dd3fc"
            bg = "rgba(2, 132, 199, 18)" if is_light else "rgba(56, 189, 248, 28)"
            bd = "rgba(2, 132, 199, 105)" if is_light else "rgba(56, 189, 248, 110)"
        self._ai_privacy_banner.setText(txt)
        self._ai_privacy_banner.setStyleSheet(
            f"background: {bg}; border: 1px solid {bd}; border-radius: 9px; "
            f"padding: 7px 11px; color: {fg}; font-size: 12px; font-weight: 700;"
        )

    @staticmethod
    def _toggle_secret_echo(line_edit: QLineEdit, btn: QPushButton) -> None:
        show = btn.isChecked()
        line_edit.setEchoMode(QLineEdit.EchoMode.Normal if show else QLineEdit.EchoMode.Password)
        btn.setText("隐藏" if show else "显示")

    def _on_qq_mode_changed(self, _idx: int = -1) -> None:
        mode = str(self._qq_mode_combo.currentData() or "local_db")
        self._local_db_box.setVisible(mode in ("local_db", "auto"))
        self._onebot_box.setVisible(mode in ("onebot", "auto"))
        self._update_qq_privacy_banner()
        self._refresh_status_card()

    def _current_ai_model(self) -> str:
        if self._ai_model.currentIndex() < 0:
            return ""
        return str(self._ai_model.currentData() or self._ai_model.currentText() or "").strip()

    def _populate_model_picker(self, models: list[str], current_model: str = "") -> None:
        """QQ model choices come only from a successful provider model-list request."""
        seen: list[str] = []
        for m in models:
            val = str(m or "").strip()
            if val and val not in seen:
                seen.append(val)
        previous = self._cfg_syncing
        self._cfg_syncing = True
        try:
            self._ai_model.clear()
            for m in seen:
                self._ai_model.addItem(m, m)
            if seen:
                preferred = current_model if current_model in seen else seen[0]
                idx = self._ai_model.findData(preferred)
                if idx >= 0:
                    self._ai_model.setCurrentIndex(idx)
            else:
                self._ai_model.setPlaceholderText("请点击「获取模型列表」")
        finally:
            self._cfg_syncing = previous

    def _on_ai_endpoint_changed(self, *_args: Any) -> None:
        if self._cfg_syncing:
            return
        prov = str(self._ai_provider.currentData() or "ollama")
        self._fetched_models.pop(prov, None)
        self._cfg_syncing = True
        try:
            self._ai_model.clear()
            self._ai_model.setPlaceholderText("地址或 API Key 已变化，请重新点击「获取模型列表」")
        finally:
            self._cfg_syncing = False

    def _on_ai_provider_changed(self, _idx: int = -1) -> None:
        if self._cfg_syncing:
            return
        if self._active_provider:
            previous = self._provider_drafts.get(self._active_provider, {})
            self._provider_drafts[self._active_provider] = {
                "base_url": self._ai_base_url.text().strip(),
                "model": self._current_ai_model() or str(previous.get("model") or ""),
                "api_key": self._ai_api_key.text().strip(),
            }
        prov = str(self._ai_provider.currentData() or "ollama")
        self._apply_provider_fields(prov)
        self._refresh_status_card()

    def _apply_provider_fields(self, prov: str) -> None:
        preset = LLM_PROVIDER_PRESETS.get(prov) or LLM_PROVIDER_PRESETS["ollama"]
        previous_sync = self._cfg_syncing
        self._cfg_syncing = True
        try:
            draft = self._provider_drafts.get(prov) or {
                "base_url": str(preset["default_url"]),
                "model": "",
                "api_key": "",
            }
            self._ai_base_url.setPlaceholderText(str(preset["default_url"]))
            self._ai_model.setPlaceholderText("请点击「获取模型列表」")
            key_ph = {
                "ollama": "本地 Ollama 无需填写 API Key",
                "local_openai": "本地 LM Studio / vLLM 一般留空即可",
                "deepseek": "输入 DeepSeek API Key（官方地址 https://api.deepseek.com）",
                "openai_compatible": "输入 API Key（留空读 OPENAI_API_KEY）",
            }.get(prov, "输入 API Key")
            self._ai_api_key.setPlaceholderText(key_ph)
            self._ai_api_key.setEnabled(prov != "ollama")
            self._ai_key_eye.setEnabled(prov != "ollama")
            self._ai_base_url.setText(draft.get("base_url", ""))
            self._ai_api_key.setText(draft.get("api_key", ""))
            models = self._fetched_models.get(prov) or []
            if models:
                self._populate_model_picker(models, draft.get("model", ""))
            else:
                self._populate_model_picker([])
                saved = str(draft.get("model") or "").strip()
                if saved:
                    self._ai_model.setPlaceholderText(f"当前保存：{saved}；请点击「获取模型列表」重新验证")
            self._active_provider = prov
            self._update_ai_privacy_banner()
        finally:
            self._cfg_syncing = previous_sync

    def _load_config_into_form(self, cfg: dict[str, Any]) -> None:
        self._cfg_syncing = True
        try:
            self._config = copy.deepcopy(cfg)
            mode = str(cfg.get("qq_source_mode") or "local_db").strip().lower()
            idx = self._qq_mode_combo.findData(mode)
            self._qq_mode_combo.setCurrentIndex(idx if idx >= 0 else 0)

            ldb = cfg.get("local_db") or {}
            self._ldb_path.setText(str(ldb.get("db_path") or ""))
            self._ldb_key.setText(str(ldb.get("db_key") or ""))
            self._ldb_private_chk.setChecked(bool(ldb.get("include_private_chats", False)))

            ob = cfg.get("onebot") or {}
            self._ob_url.setText(str(ob.get("base_url") or "http://127.0.0.1:3000"))
            self._ob_token.setText(str(ob.get("access_token") or ""))
            self._ob_limit.setValue(max(5, min(200, int(ob.get("messages_per_group") or 40))))

            llm = cfg.get("llm") or {}
            prov = str(llm.get("provider") or "ollama").strip().lower()
            if prov not in LLM_PROVIDER_PRESETS:
                prov = "ollama"
            self._provider_drafts[prov] = {
                "base_url": str(llm.get("base_url") or LLM_PROVIDER_PRESETS[prov]["default_url"]),
                "model": str(llm.get("model") or ""),
                "api_key": str(llm.get("api_key") or ""),
            }
            self._fetched_models.clear()
            p_idx = self._ai_provider.findData(prov)
            self._ai_provider.setCurrentIndex(p_idx if p_idx >= 0 else 0)

            sync = cfg.get("sync") or {}
            self._sync_enabled_chk.setChecked(bool(sync.get("enabled", True)))
            self._sync_interval.setValue(max(5, min(240, int(sync.get("interval_minutes") or 15))))
            self._sync_lookback.setValue(max(1, min(168, int(sync.get("lookback_hours") or 24))))
            self._sync_autocomplete_chk.setChecked(bool(sync.get("auto_complete_from_chat", True)))
        finally:
            self._cfg_syncing = False
        self._apply_provider_fields(str(self._ai_provider.currentData() or "ollama"))
        self._on_qq_mode_changed()

    def collect_form_config(self) -> dict[str, Any]:
        cfg = copy.deepcopy(self._config)
        cfg["qq_source_mode"] = str(self._qq_mode_combo.currentData() or "local_db")
        ldb = cfg.setdefault("local_db", {})
        ldb["db_path"] = self._ldb_path.text().strip()
        ldb["db_key"] = self._ldb_key.text().strip()
        ldb["include_private_chats"] = bool(self._ldb_private_chk.isChecked())

        ob = cfg.setdefault("onebot", {})
        ob["base_url"] = self._ob_url.text().strip() or "http://127.0.0.1:3000"
        ob["access_token"] = self._ob_token.text().strip()
        ob["messages_per_group"] = int(self._ob_limit.value())

        prov = str(self._ai_provider.currentData() or "ollama")
        preset = LLM_PROVIDER_PRESETS.get(prov) or LLM_PROVIDER_PRESETS["ollama"]
        llm = cfg.setdefault("llm", {})
        llm["provider"] = prov
        llm["base_url"] = self._ai_base_url.text().strip() or str(preset["default_url"])
        llm["model"] = self._current_ai_model()
        llm["api_key"] = "" if prov == "ollama" else self._ai_api_key.text().strip()

        sync = cfg.setdefault("sync", {})
        sync["enabled"] = bool(self._sync_enabled_chk.isChecked())
        sync["interval_minutes"] = int(self._sync_interval.value())
        sync["lookback_hours"] = int(self._sync_lookback.value())
        sync["auto_complete_from_chat"] = bool(self._sync_autocomplete_chk.isChecked())

        ui = cfg.setdefault("ui", {})
        ui["theme"] = self._theme_id
        return cfg

    def _save_all_config(self) -> None:
        prov = str(self._ai_provider.currentData() or "ollama")
        if not self._current_ai_model() or self._current_ai_model() not in (self._fetched_models.get(prov) or []):
            self._ai_status_msg.setText("请先点击「获取模型列表」，从服务商实际返回的列表中选择模型；不能手动填写模型。")
            return
        cfg = self.collect_form_config()
        save_config(cfg)
        self._config = copy.deepcopy(cfg)
        save_ui_state({"theme": self._theme_id}, self._state_path)
        self._ai_status_msg.setText(
            f"✅ 已保存全部配置：数据源={cfg['qq_source_mode']}，引擎={cfg['llm']['provider']} ({cfg['llm']['model']})。"
        )
        self._refresh_status_card()
        self.config_saved.emit(copy.deepcopy(cfg))

    def _on_detect_qq_dbs(self) -> None:
        found = detect_qq_nt_dbs()
        if not found:
            self._qq_status_msg.setText("⚠ 未在默认 Documents\\Tencent Files 路径探测到 nt_msg.db，可点击「📂 浏览」手动选择。")
            return
        best = found[0]
        self._ldb_path.setText(str(best.get("path") or ""))
        kind = "明文 SQLite" if best.get("is_plaintext") else "SQLCipher 加密"
        size_mb = (int(best.get("size_bytes") or 0)) / (1024 * 1024)
        self._qq_status_msg.setText(
            f"✅ 探测到 {len(found)} 个 QQNT 数据库，已填入 UIN {best.get('uin')}（{kind} · {size_mb:.1f} MB）。"
        )

    def _on_browse_qq_db(self) -> None:
        start_dir = str(Path(self._ldb_path.text().strip()).parent) if self._ldb_path.text().strip() else str(Path.home() / "Documents")
        path, _ = QFileDialog.getOpenFileName(
            self,
            "选择 QQNT 数据库文件 (nt_msg.db / nt_msg_plain.db)",
            start_dir,
            "SQLite Database (*.db);;All Files (*.*)",
        )
        if path:
            self._ldb_path.setText(path)
            self._qq_status_msg.setText(f"📂 已选择数据库：{Path(path).name}")

    def _start_test_qq_source(self) -> None:
        if self._qq_test_thread and self._qq_test_thread.isRunning():
            return
        cfg = self.collect_form_config()
        self._test_qq_btn.setEnabled(False)
        self._qq_status_msg.setText("⏳ 正在只读检测 QQ 数据源...")
        self._qq_test_thread = QQSourceTestWorkerThread(cfg, parent=self)
        self._qq_test_thread.finished_result.connect(self._on_qq_test_finished)
        self._qq_test_thread.start()

    def _on_qq_test_finished(self, res: dict[str, Any]) -> None:
        self._test_qq_btn.setEnabled(True)
        msg = str(res.get("message") or res.get("error") or "").strip()
        if res.get("ok"):
            self._qq_status_msg.setText(f"✅ QQ 数据源连接正常：{msg or '只读校验通过'}")
        else:
            self._qq_status_msg.setText(f"❌ QQ 数据源检测失败：{msg or '请检查数据库路径/密钥或 OneBot 服务'}")

    def _start_fetch_models(self) -> None:
        if self._llm_models_thread and self._llm_models_thread.isRunning():
            return
        cfg = self.collect_form_config()
        self._fetch_models_btn.setEnabled(False)
        self._ai_status_msg.setText(f"⏳ 正在从 {cfg['llm']['base_url']} 拉取模型列表...")
        self._llm_models_thread = LLMModelsWorkerThread(cfg, parent=self)
        self._llm_models_thread.finished_result.connect(self._on_fetch_models_finished)
        self._llm_models_thread.start()

    def _on_fetch_models_finished(self, res: dict[str, Any]) -> None:
        self._fetch_models_btn.setEnabled(True)
        prov = str(self._ai_provider.currentData() or "ollama")
        models = [str(m).strip() for m in (res.get("models") or []) if str(m).strip()]
        if res.get("ok") and models:
            self._fetched_models[prov] = models
            preferred = str(self._provider_drafts.get(prov, {}).get("model") or "").strip()
            self._populate_model_picker(models, preferred)
            selected = self._current_ai_model()
            self._provider_drafts.setdefault(prov, {})["model"] = selected
            if preferred and preferred not in models:
                self._ai_status_msg.setText(
                    f"✅ 已获取到 {len(models)} 个可用模型；原模型「{preferred}」不在列表中，已切换为「{selected}」。请核对后保存。"
                )
            else:
                self._ai_status_msg.setText(
                    f"✅ 已获取到 {len(models)} 个可用模型，已选择「{selected}」。模型只能从列表中选择，不能手动填写。"
                )
        else:
            self._fetched_models.pop(prov, None)
            self._populate_model_picker([])
            err = str(res.get("error") or res.get("message") or "未返回可用模型").strip()
            self._ai_status_msg.setText(
                f"⚠ 获取模型列表失败：{err} 已保存配置未被修改；修正后请重新点击「获取模型列表」。"
            )

    def _start_test_llm(self) -> None:
        if self._llm_test_thread and self._llm_test_thread.isRunning():
            return
        prov = str(self._ai_provider.currentData() or "ollama")
        if not self._current_ai_model() or self._current_ai_model() not in (self._fetched_models.get(prov) or []):
            self._ai_status_msg.setText("请先点击「获取模型列表」，从返回的列表中选择模型后再测试连接。")
            return
        cfg = self.collect_form_config()
        self._test_llm_btn.setEnabled(False)
        self._ai_status_msg.setText(f"⏳ 正在测试模型连接 ({cfg['llm']['provider']} / {cfg['llm']['model']})...")
        self._llm_test_thread = LLMTestWorkerThread(cfg, parent=self)
        self._llm_test_thread.finished_result.connect(self._on_test_llm_finished)
        self._llm_test_thread.start()

    def _on_test_llm_finished(self, res: dict[str, Any]) -> None:
        self._test_llm_btn.setEnabled(True)
        latency = int(res.get("latency_ms") or 0)
        msg = str(res.get("message") or "").strip()
        if res.get("ok"):
            self._ai_status_msg.setText(f"✅ 模型连接成功（{latency}ms）{(' · ' + msg) if msg else ''}")
        else:
            self._ai_status_msg.setText(
                f"❌ 模型连接失败：{msg or '请核对 API Key、接口地址，并重新点击「获取模型列表」选择可用模型。'}"
            )

    def _start_check_updates(self) -> None:
        if not _UPDATER_AVAILABLE:
            self._upd_status_lbl.setText("当前为独立模式，未安装 bridge.updater。")
            return
        if self._update_check_thread and self._update_check_thread.isRunning():
            return
        self._upd_check_btn.setEnabled(False)
        self._upd_status_lbl.setText("正在检查 GitHub 最新版本...")
        self._update_check_thread = UpdateCheckWorkerThread(project_root=PROJECT_ROOT, parent=self)
        self._update_check_thread.finished_result.connect(self._on_update_check_finished)
        self._update_check_thread.start()

    def _on_update_check_finished(self, info: dict[str, Any]) -> None:
        self._upd_check_btn.setEnabled(_UPDATER_AVAILABLE)
        self._latest_update_info = copy.deepcopy(info) if isinstance(info, dict) else None
        if not isinstance(info, dict) or not info.get("ok"):
            err = str((info or {}).get("error") or "无法连接 GitHub").strip()
            self._upd_status_lbl.setText(f"检查更新失败：{err}")
            return
        cur = str(info.get("current_version") or _BRIDGE_APP_VERSION).lstrip("vV")
        lat = str(info.get("latest_version") or cur).lstrip("vV")
        if info.get("has_update"):
            self._upd_status_lbl.setText(f"发现新版本 v{lat}（当前 v{cur}），可点击右侧一键安全更新。")
            self._upd_apply_btn.setEnabled(True)
        else:
            self._upd_status_lbl.setText(f"当前已是最新版本（v{cur}）。")
            self._upd_apply_btn.setEnabled(False)

    def _start_apply_update(self) -> None:
        if not _UPDATER_AVAILABLE:
            return
        if self._update_apply_thread and self._update_apply_thread.isRunning():
            return
        self._upd_apply_btn.setEnabled(False)
        self._upd_check_btn.setEnabled(False)
        self._upd_status_lbl.setText("正在执行安全更新（自动保留数据库与个人配置）...")
        self._update_apply_thread = UpdateApplyWorkerThread(
            project_root=PROJECT_ROOT,
            update_info=self._latest_update_info,
            parent=self,
        )
        self._update_apply_thread.finished_result.connect(self._on_update_apply_finished)
        self._update_apply_thread.start()

    def _on_update_apply_finished(self, res: dict[str, Any]) -> None:
        self._upd_check_btn.setEnabled(_UPDATER_AVAILABLE)
        ok = bool(res.get("ok"))
        msg = str(res.get("message") or ("更新成功，重启后生效。" if ok else "更新失败")).strip()
        self._upd_status_lbl.setText(f"更新完成：{msg}" if ok else f"更新未完成：{msg}")
        if not ok and self._latest_update_info and self._latest_update_info.get("has_update"):
            self._upd_apply_btn.setEnabled(True)

    def set_scan_busy(self, busy: bool) -> None:
        for btn, idle, active in (
            (self._side_scan_btn, "⚡ 立即扫描 QQ", "扫描中..."),
            (self._main_scan_btn, "⚡ 扫描 QQ", "扫描中..."),
            (self._tab_scan_btn, "⚡ 立即扫描提炼待办", "正在扫描提炼..."),
        ):
            btn.setEnabled(not busy)
            btn.setText(active if busy else idle)
        if busy:
            self._sync_pill.setText("⏳ 正在扫描 QQ 群...")

    def _refresh_status_card(self) -> None:
        theme_name = _get_theme(self._theme_id)["name"]
        mode = str(self._qq_mode_combo.currentData() or self._config.get("qq_source_mode") or "local_db")
        mode_map = {
            "local_db": "本地只读解码 nt_msg.db",
            "onebot": "本机 OneBot 只读监听",
            "auto": "自动模式（优先本地库）",
        }
        prov = str(self._ai_provider.currentData() or (self._config.get("llm") or {}).get("provider") or "ollama")
        model = self._current_ai_model() or str((self._config.get("llm") or {}).get("model") or "")
        self._status_theme_lbl.setText(f"当前皮肤：{theme_name.split('·')[0].strip()}")
        self._status_source_lbl.setText(f"QQ 数据源：{mode_map.get(mode, mode)}")
        self._status_ai_lbl.setText(f"AI 模型：{prov} · {model}")

    def _cycle_quick_priority(self) -> None:
        order = (("medium", "优先级：普通"), ("high", "优先级：高优"), ("low", "优先级：低优"))
        cur_idx = next((i for i, (k, _) in enumerate(order) if k == self._quick_prio), 0)
        nxt_k, nxt_lbl = order[(cur_idx + 1) % len(order)]
        self._quick_prio = nxt_k
        self._m_prio_pill.setText(nxt_lbl)
        self._m_prio_pill.setProperty("active", nxt_k == "high")
        self._m_prio_pill.style().unpolish(self._m_prio_pill)
        self._m_prio_pill.style().polish(self._m_prio_pill)

    def _set_source_filter(self, key: str) -> None:
        self._source_filter = key
        select_button(self._source_filter_btns.items(), key)
        self.refresh_view()

    def _add_task(self) -> None:
        title = self._m_title.text().strip()
        if not title:
            return
        self.store.add_manual_task(
            title=title,
            priority=self._quick_prio,
            due_text=self._m_due.text().strip(),
            category="自主计划",
        )
        self._m_title.clear()
        self._m_due.clear()
        self.data_changed.emit()

    def refresh_view(self, *, snapshot=None) -> None:
        tasks, stats = snapshot or self._snapshot()
        pending_cnt = int(stats.get("pending", sum(1 for t in tasks if not _is_done_task(t))))
        done_cnt = int(stats.get("done", sum(1 for t in tasks if _is_done_task(t))))
        total = int(stats.get("total", len(tasks)))
        noise_cnt = int(stats.get("filtered_noise_count") or 0)
        pct = float(stats.get("completion_rate", (done_cnt / total * 100.0) if total else 0.0))

        self._main_ring.set_percent(pct)
        self._kpi_pct_lbl.setText(f"{int(round(pct))}%")
        self._kpi_ratio_lbl.setText(f"{done_cnt} / {total} 项已完成")
        self._kpi_pending_val.setText(str(pending_cnt))
        self._kpi_noise_val.setText(str(noise_cnt))
        self._kpi_done_val.setText(str(done_cnt))

        last_sync = str(stats.get("last_sync_at") or "").strip()
        self._sync_pill.setText(f"● 最近同步 {last_sync[5:16]}" if len(last_sync) >= 16 else "● 本地只读就绪")
        self._refresh_status_card()

        qq_cnt = sum(1 for t in tasks if str(_task_get(t, "source_type", "")).startswith("qq"))
        man_cnt = total - qq_cnt
        self._source_filter_btns["all"].setText(f"全部 {total}")
        self._source_filter_btns["qq"].setText(f"QQ 群提炼 {qq_cnt}")
        self._source_filter_btns["manual"].setText(f"手动新建 {man_cnt}")

        kw = self._m_search.text().strip().lower()
        visible = tasks
        if self._source_filter == "qq":
            visible = [t for t in visible if str(_task_get(t, "source_type", "")).startswith("qq")]
        elif self._source_filter == "manual":
            visible = [t for t in visible if not str(_task_get(t, "source_type", "")).startswith("qq")]
        if kw:
            visible = [
                t
                for t in visible
                if kw in (
                    f"{_task_get(t, 'title', '')} {_task_get(t, 'detail', '')} {_task_get(t, 'source_chat', '')}"
                ).lower()
            ]

        while self._m_list_lay.count() > 1:
            item = self._m_list_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

        if not visible:
            empty = QLabel("当前条件下暂无待办事项，可在上方输入回车新建或点击扫描 QQ 群 ✨")
            empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty.setObjectName("MutedLabel")
            empty.setStyleSheet("font-size: 13.5px; padding: 48px 12px; background: transparent;")
            self._m_list_lay.insertWidget(0, empty)
            return

        for idx, t in enumerate(visible):
            card = TaskCardWidget(t, compact=False, theme_id=self._theme_id)
            card.toggled.connect(self._on_toggle)
            card.deleted.connect(self._on_delete)
            self._m_list_lay.insertWidget(idx, card)


class DesktopAppController(DesktopControllerBase):
    """Coordinates DesktopMainWindow, FloatingMiniWidget, FloatingPillWidget, tray & live SQLite watch."""

    def __init__(
        self,
        mode: str = "both",
        store: TodoStore | None = None,
        config: dict[str, Any] | None = None,
    ):
        self.mode = str(mode or "both").strip().lower()
        self.config: dict[str, Any] = copy.deepcopy(config) if isinstance(config, dict) else load_config()
        self.store = store if store is not None else TodoStore()

        self._state_path = get_ui_state_path()
        saved_theme = _normalize_theme_id(
            load_ui_state(self._state_path).get("theme") or (self.config.get("ui") or {}).get("theme")
        )

        self.main_window = DesktopMainWindow(self.store, config=self.config, state_path=self._state_path)
        self.floating_widget = FloatingMiniWidget(self.store, state_path=self._state_path, theme_id=saved_theme)
        self.pill_widget = FloatingPillWidget(theme_id=saved_theme)
        self._scan_thread: QQScanWorkerThread | None = None
        self._last_db_sig: tuple[Any, ...] = ()

        # Wire navigation & mode switches
        self.floating_widget.switch_to_main.connect(self.show_main)
        self.floating_widget.collapse_to_pill.connect(self._collapse_floating)
        self.main_window.switch_to_floating.connect(self.show_floating)
        self.main_window.switch_to_pill.connect(self.show_pill)
        self.pill_widget.clicked_expand.connect(self.show_floating)
        self.pill_widget.double_clicked_main.connect(self.show_main)

        # Wire shared mutations, scans & 4-skin live sync
        self.floating_widget.data_changed.connect(self.refresh_all)
        self.main_window.data_changed.connect(self.refresh_all)
        self.floating_widget.request_scan.connect(self.trigger_scan)
        self.main_window.request_scan.connect(self.trigger_scan)
        self.main_window.config_saved.connect(self._on_config_saved)
        self.main_window.theme_changed.connect(self._sync_theme_from_main)
        self.floating_widget.theme_changed.connect(self._sync_theme_from_floating)

        # Place floating widget & pill comfortably inside primary screen
        screen = QApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            if self.floating_widget.has_saved_position():
                self.floating_widget.restore_saved_position(geo)
            else:
                self.floating_widget.move(
                    max(geo.left() + 44, geo.right() - self.floating_widget.width() - 64),
                    max(geo.top() + 44, geo.top() + (geo.height() - self.floating_widget.height()) // 2),
                )
                self.floating_widget.ensure_inside_screen(geo, margin=32)
            self.pill_widget.move(
                max(geo.left() + 44, geo.right() - self.pill_widget.width() - 56),
                max(geo.top() + 88, geo.top() + int(geo.height() * 0.22)),
            )

        self._setup_tray()
        self._sync_theme_from_main(self.main_window.current_theme())
        self.refresh_all()

        # Live bidirectional SQLite watch every 2.5 seconds
        self._watch_timer = QTimer()
        self._watch_timer.setInterval(2500)
        self._watch_timer.timeout.connect(self._poll_db_changes)
        self._watch_timer.start()

        # Background auto-scan timer honoring sync.enabled / sync.interval_minutes
        self._auto_scan_timer = QTimer()
        self._auto_scan_timer.timeout.connect(self.trigger_scan)
        self._sync_auto_scan_timer()

    def show_initial_mode(self, mode: str | None = None) -> None:
        m = str(mode or self.mode or "both").strip().lower()
        if m == "widget":
            self.show_floating()
        elif m in ("desktop", "window"):
            self.show_main()
        elif m == "pill":
            self.show_pill()
        else:
            self.show_both()

    def _sync_theme_from_main(self, theme_id: str) -> None:
        tid = _normalize_theme_id(theme_id)
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(build_theme_qss(tid))
        self.floating_widget.set_theme(tid)
        self.pill_widget.set_theme(tid)

    def _sync_theme_from_floating(self, theme_id: str) -> None:
        tid = _normalize_theme_id(theme_id)
        self.main_window.set_theme(tid, persist=True)

    def _on_config_saved(self, new_cfg: dict[str, Any]) -> None:
        self.config = copy.deepcopy(new_cfg)
        self._sync_auto_scan_timer()

    def _sync_auto_scan_timer(self) -> None:
        sync = self.config.get("sync") or {}
        if not bool(sync.get("enabled", True)):
            if self._auto_scan_timer.isActive():
                self._auto_scan_timer.stop()
            return
        mins = max(5, int(sync.get("interval_minutes") or 15))
        self._auto_scan_timer.setInterval(mins * 60 * 1000)
        if not self._auto_scan_timer.isActive():
            self._auto_scan_timer.start()

    def _setup_tray(self) -> None:
        self._install_tray(make_app_icon, "QQ 待办助手 · 本地只读桌面工作台", (
            ("打开 QQ 待办主窗口", self.show_main), ("显示/隐藏置顶小浮窗", self.toggle_floating),
            ("切换贴边悬浮球", self.show_pill), None, ("立即扫描 QQ 群待办", self.trigger_scan),
            ("居中找回窗口", self.recenter_windows),
        ))

    def _db_signature(self) -> tuple[Any, ...]:
        db_p = getattr(self.store, "db_path", None)
        out: list[Any] = []
        if db_p is not None:
            p_obj = Path(db_p)
            for p in (p_obj, Path(str(p_obj) + "-wal")):
                st = p.stat() if p.is_file() else None
                out.append(st.st_mtime if st else 0.0)
                out.append(st.st_size if st else 0)
        else:
            st_dict = self.store.get_stats() or {}
            out.extend([st_dict.get("total", 0), st_dict.get("pending", 0), st_dict.get("done", 0), st_dict.get("last_sync_at", "")])
        return tuple(out)

    def refresh_all(self) -> None:
        self._last_db_sig = self._db_signature()
        snapshot = self.floating_widget._snapshot()
        self.pill_widget.set_todo_count(int(snapshot[1].get("pending") or 0))
        self.floating_widget.refresh_view(snapshot=snapshot)
        self.main_window.refresh_view(snapshot=snapshot)

    center_margin, pill_inset = 44, 56

    def toggle_floating(self) -> None:
        if self.floating_widget.isVisible():
            self.floating_widget.hide()
        else:
            self.show_floating()

    def trigger_scan(self) -> None:
        if self._scan_thread is not None and self._scan_thread.isRunning():
            return
        cfg = self.main_window.collect_form_config()
        self.floating_widget.set_scan_busy(True)
        self.main_window.set_scan_busy(True)
        t = QQScanWorkerThread(config=cfg, store=self.store)
        t.finished_result.connect(self._on_scan_done)
        self._scan_thread = t
        t.start()

    def _on_scan_done(self, res: dict[str, Any]) -> None:
        self.floating_widget.set_scan_busy(False)
        self.main_window.set_scan_busy(False)
        self.refresh_all()
        if res.get("ok"):
            added = int(res.get("added_count") or res.get("created") or 0)
            completed = int(res.get("completed_count") or res.get("auto_completed") or 0)
            filtered = int(res.get("filtered_noise_count") or res.get("noise_filtered") or 0)
            parts = []
            if added:
                parts.append(f"新增 {added} 条 QQ 待办")
            if completed:
                parts.append(f"自动画勾 {completed} 条")
            if filtered:
                parts.append(f"过滤 {filtered} 条水群")
            msg = "、".join(parts) + "！" if parts else str(res.get("message") or "本轮扫描完成，暂无新增待办。")
            self.main_window._qq_status_msg.setText(f"✅ {msg}")
            if self.tray is not None:
                self.tray.showMessage("QQ 待办助手", msg, make_app_icon(), 3500)
        else:
            err = str(res.get("error") or res.get("message") or "扫描失败，请检查 QQ 数据源或 AI 模型配置")
            self.main_window._qq_status_msg.setText(f"❌ {err}")
            if self.tray is not None:
                self.tray.showMessage("QQ 扫描提示", err, make_app_icon(), 4000)


def launch_app(mode: str = "both") -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("QQ 待办助手")
    app.setWindowIcon(make_app_icon())
    app.setQuitOnLastWindowClosed(False)

    cfg = load_config()
    saved_theme = _normalize_theme_id(
        load_ui_state().get("theme") or (cfg.get("ui") or {}).get("theme")
    )
    app.setStyleSheet(build_theme_qss(saved_theme))

    controller = DesktopAppController(mode=mode, config=cfg)
    controller.show_initial_mode(mode)
    return int(app.exec())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="qq-todo-studio")
    parser.add_argument(
        "--mode",
        choices=["both", "desktop", "widget", "pill"],
        default="both",
        help="启动形态: both / desktop / widget / pill",
    )
    args = parser.parse_args(argv)
    return launch_app(mode=args.mode)


if __name__ == "__main__":
    raise SystemExit(main())
