"""Native Windows Pure-Todo Desktop Studio + Always-On-Top Floating Widget (PySide6).

Provides three seamlessly switchable views backed by the shared ~/.wechat-agent-bridge/inbox.db:
1. FloatingMiniWidget  -- Sleek frameless translucent always-on-top to-do widget (4 skins, 8-way resize, zoom)
2. DesktopMainWindow   -- Clean 2-tab Pure-Todo Studio (Daily To-Dos + WeChat Sync & Multi-LLM Config)
3. FloatingPillWidget  -- Compact draggable edge pill (`微信待办 · N`)

Automatically syncs live every 2.5s with:
- Local read-only WeChat 4.x bridge (`http://127.0.0.1:5200`)
- Multi-backend AI auto_todo_worker (Ollama / LM Studio / DeepSeek API / OpenAI-compatible)
"""

from __future__ import annotations

from .task_details import render_cards, today, show_details, show_category_manager
from .focus_panel import FocusPanel
from uuid import uuid4
from . import campus_theme
from datetime import date, datetime

import argparse
import hashlib
import logging
import os
import sys
from .http_client import local_opener
from . import wechat_db_client
from pathlib import Path
from typing import Any

from PySide6.QtCore import (
    QEventLoop,
    QLockFile,
    QRect,
    QRectF,
    Qt,
    QThread,
    QThreadPool,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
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
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from . import __version__ as APP_VERSION
from bridge import desktop_theme as theme
from bridge.desktop_theme import STUDIO as _THEME_PALETTES
from bridge.floating_widget import (
    FloatingWidgetBase, ProgressRingBase, FloatingPillBase, DesktopControllerBase, TaskCardBase,
    read_ui_state, write_ui_state, DesktopWindowBase, select_button,
)
from .auto_todo_worker import (
    WORKER_CONFIG_PATH,
    is_local_patrol_disabled,
    load_or_create_worker_config,
    run_single_cycle,
    worker_wechat_url,
    wechat_scope,
)
from .config import DATA_DIR, ensure_data_dirs
from .ingestion import WECHAT_PRIORITY_HOURS
from .hybrid_worker import (
    HYBRID_CONFIG_PATH,
    ingest_wecom_text,
    load_or_create_hybrid_config,
    run_hybrid_cycle,
    save_hybrid_config,
    test_qq_source,
    test_wecom_source,
)
from .lead_time import evaluate_task_lead_time, sort_tasks_with_lead_time
from . import model_profiles as profiles
from .model_profiles import PRESETS as LLM_PROVIDER_PRESETS
from .llm_client import (
    list_available_models,
    normalize_deepseek_base_url,
    resolve_llm_settings,
    test_llm_connection,
)
from .storage import InboxStore, TaskItem, normalize_source_platform
from . import win_integration
from .storage_paths import ROOTS, resolve_storage_roots, storage_pointer_path
from .updater import (
    download_and_verify_installer,
    installer_available,
    launch_installer_update,
    REPO_WEB_URL,
    apply_update,
    check_for_updates,
    detect_install_mode,
)

AI_BACKEND_OPTIONS: tuple[tuple[str, str], ...] = (
    ("rules", "内置本地规则（免配置）"),
    ("ollama", "本地部署 · Ollama（离线免费）"),
    ("deepseek", "DeepSeek 官方 API"),
    ("local_openai", "本地部署 · LM Studio / vLLM"),
    ("zhipu", "智谱开放平台 · GLM"),
    ("dashscope", "通义千问 DashScope"),
    ("siliconflow", "硅基流动 SiliconFlow"),
    ("openai_compatible", "OpenAI 兼容 API"),
    ("gateway", "自定义兼容网关"),
    ("swarm", "关闭自动巡检 (手动模式)"),
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WIDGET_UI_STATE_PATH = DATA_DIR / "widget_ui_state.json"

THEME_OPTIONS: tuple[tuple[str, str], ...] = (
    ("tju", "天津大学 · 北洋蓝"),
    ("obsidian", "黑曜翡翠"),
    ("porcelain", "瓷白晨雾"),
    ("aurora", "极光赛博"),
    ("warm_paper", "暖纸自习"),
    ("qq_midnight", "企鹅星蓝"),
    ("wecom-indigo", "企微靛蓝"),
)

QQ_SOURCE_MODE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("auto", "auto · 自动（优先本地只读库，回退 OneBot）"),
    ("local_db", "local_db · 本地只读解码 nt_msg.db"),
    ("onebot", "onebot · 本机 OneBot / NapCat 只读接口"),
)

WECOM_SOURCE_MODE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("auto", "auto · 自动（回调收件箱 + 导出目录 + 本地只读）"),
    ("callback", "callback · 官方回调只读网关 (127.0.0.1:18796)"),
    ("drop", "drop · 导出文件拖拽目录 (wecom_drop/)"),
    ("local_db", "local_db · 本地 WXWork 数据目录只读"),
    ("uia", "uia · 桌面只读 UIA 窗口快照（零管理员）"),
)

PLATFORM_FILTER_OPTIONS: tuple[tuple[str, str], ...] = (
    ("all", "全部"),
    ("wechat", "微信"),
    ("qq", "QQ"),
    ("wecom", "企微"),
    ("manual", "手动"),
    ("course", "课程"),
)

def load_widget_ui_state(state_path: Path = WIDGET_UI_STATE_PATH) -> dict[str, Any]:
    return read_ui_state(state_path)


def save_widget_ui_state(data: dict[str, Any], state_path: Path = WIDGET_UI_STATE_PATH) -> None:
    write_ui_state(data, state_path)


def _normalize_theme_id(theme_id: str | None, *, default: str = "obsidian") -> str:
    tid = str(theme_id or default).strip().lower()
    if tid in ("wecom_indigo", "wecom"):
        tid = "wecom-indigo"
    return tid if tid in _THEME_PALETTES else default


def _is_light_theme(theme_id: str) -> bool:
    return _normalize_theme_id(theme_id) in {"tju", "porcelain", "warm_paper"}


def _get_theme_palette(theme_id: str) -> dict[str, str]:
    return _THEME_PALETTES[_normalize_theme_id(theme_id)]


def build_theme_qss(theme_id: str = "obsidian") -> str:
    p = _get_theme_palette(theme_id)
    on_accent = "#061728" if _normalize_theme_id(theme_id) in ("obsidian", "aurora", "qq_midnight") else "#ffffff"
    check_asset = campus_theme.ASSETS / ("checked.svg" if on_accent == "#ffffff" else "checked-dark.svg")
    assets = campus_theme.ASSETS.as_posix()
    return f"""
QWidget {{
    font-family: "Microsoft YaHei UI", "Segoe UI Variable", "Microsoft YaHei", "PingFang SC", sans-serif;
    color: {p['text']};
}}
QMainWindow, #MainRoot {{ background-color: {p['bg']}; }}
QDialog, QDialog QWidget, QFrame#TaskPanel, QTabWidget::pane,
QTabWidget > QStackedWidget, QScrollArea > QWidget > QWidget {{
    background-color: {p['panel_bg']}; color: {p['text']};
}}
QFrame#TaskPanel {{ border: 0; }}
QDialog QLabel, QDialog QCheckBox {{ color: {p['text']}; background: transparent; }}
{theme.headings(p, 'LogMeta')}
#LogBody {{ color: {p['text']}; background: transparent; }}
{theme.floating(p, 12)}
#TaskCardAdvance {{ background-color: {p['card_adv_bg']}; border: 1px solid rgba(251, 191, 36, 155); border-radius: 12px; }}
#TaskCardExpired {{ background-color: {p['card_exp_bg']}; border: 1px solid rgba(244, 63, 94, 95); border-radius: 12px; }}
{theme.panels(p)}
QTabBar::tab {{ background: {p['btn_bg']}; padding: 9px 16px; color:{p['muted']}; }}
QTabBar::tab:selected {{ background:{p['accent_soft']}; color:{p['accent_text']}; border-bottom:2px solid {p['accent']}; }}
QDialog QLineEdit, QDialog QComboBox, QDialog QSpinBox, QDialog QPlainTextEdit, QDialog QTextBrowser,
QLineEdit, QComboBox, QSpinBox, QPlainTextEdit, QTextBrowser {{
    background-color: {p['input_bg']}; border: 1px solid {p['input_border']};
    border-radius: 9px; padding: 6px 11px; min-height: 22px; color: {p['text']}; font-size: 12.5px;
    selection-background-color: {p['accent']}; selection-color: {on_accent};
    placeholder-text-color: {p['muted']};
}}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus {{ border: 1px solid {p['accent']}; }}
QComboBox::drop-down {{ border: none; width: 24px; }}
QComboBox::down-arrow {{ image: url("{assets}/down.svg"); width: 15px; height: 15px; }}
QSpinBox {{ padding-right: 24px; }}
QSpinBox::up-button, QSpinBox::down-button {{ width: 20px; border: none; background: transparent; }}
QSpinBox::up-button {{ subcontrol-origin: border; subcontrol-position: top right; }}
QSpinBox::down-button {{ subcontrol-origin: border; subcontrol-position: bottom right; }}
QSpinBox::up-arrow {{ image: url("{assets}/up.svg"); width: 14px; height: 14px; }}
QSpinBox::down-arrow {{ image: url("{assets}/down.svg"); width: 14px; height: 14px; }}
{theme.buttons(p, on_accent)}
QPushButton#DesktopTools {{ padding: 5px 10px 5px 5px; }}
QPushButton#DesktopTools::menu-indicator {{ subcontrol-position: right center; right: 4px; }}
QPushButton[primary="true"] {{ background-color: {p['accent']}; border: 1px solid {p['accent_hover']}; color: {on_accent}; }}
QPushButton[primary="true"]:hover {{ background-color: {p['accent_hover']}; color: {on_accent}; }}
QPushButton[primary="true"]:disabled {{ background-color: {p['btn_bg']}; color: {p['muted']}; border-color: {p['border']}; }}
QPushButton[chip="true"] {{
    border-radius: 13px; padding: 4px 11px; font-size: 11.5px; background-color: {p['input_bg']}; color: {p['muted']};
}}
QPushButton[chip="true"]:hover {{ color: {p['title']}; border-color: {p['accent_border']}; }}
QPushButton[chip="true"][active="true"] {{ background-color: {p['accent']}; border-color: {p['accent']}; color: {on_accent}; }}
QPushButton[platChip="true"] {{
    border-radius: 12px; padding: 3px 8px; font-size: 11px; font-weight: 700;
    background-color: {p['input_bg']}; border: 1px solid {p['input_border']}; color: {p['muted']};
}}
QPushButton[platChip="true"]:hover {{ color: {p['title']}; border-color: {p['accent_border']}; }}
QPushButton[platChip="true"][active="true"] {{ background-color: {p['accent']}; border-color: {p['accent']}; color: {on_accent}; }}
QPushButton[platChip="true"][platform="wechat"][active="true"] {{ background-color: #046346; border-color: #057451; color: white; }}
QPushButton[platChip="true"][platform="qq"][active="true"] {{ background-color: #035e91; border-color: #046ba3; color: white; }}
QPushButton[platChip="true"][platform="wecom"][active="true"] {{ background-color: #1d4ed8; border-color: #2563eb; color: white; }}
QPushButton[platChip="true"][platform="manual"][active="true"] {{ background-color: #475569; border-color: #64748b; color: white; }}
QMenu, QToolTip {{ color: {p['text']}; background-color: {p['panel_bg']}; border: 1px solid {p['input_border']}; }}
QMenu::item {{ padding: 7px 14px; }}
QMenu::item:selected {{ background-color: {p['accent']}; color: {on_accent}; }}
#UpdateBanner {{
    background-color: {p['accent_soft']};
    border-bottom: 1px solid {p['accent_border']};
}}
#UpdateBannerText {{
    color: {p['title']}; font-size: 12.5px; font-weight: 700; background: transparent;
}}
{theme.navigation(p)}
QPushButton[iconBtn="true"] {{
    padding: 4px 7px; border-radius: 8px; background-color: {p['icon_bg']};
    border: 1px solid {p['card_border']}; font-size: 12px;
}}
QPushButton[iconBtn="true"]:hover {{ background-color: {p['icon_hover']}; border-color: {p['accent_border']}; }}
QPushButton[danger="true"] {{ background-color: transparent; border: none; color: {p['muted']}; padding: 2px 6px; font-size: 15px; }}
QPushButton[danger="true"]:hover {{ color: #fb7185; background-color: rgba(244, 63, 94, 35); border-radius: 6px; }}
QCheckBox::indicator {{ width: 19px; height: 19px; border-radius: 6px; border: 2px solid {p['input_border']}; background-color: {p['panel_bg']}; }}
QCheckBox::indicator:hover {{ border-color: {p['accent']}; }}
QCheckBox::indicator:checked {{
    background-color: {p['accent']}; border-color: {p['accent']}; image: url("{check_asset.as_posix()}");
}}
{theme.scroll(p, 70)}
""" + (campus_theme.CAMPUS_QSS if _normalize_theme_id(theme_id) == "tju" else "")


OBSIDIAN_QSS = build_theme_qss("obsidian")


def make_app_icon(size: int = 64, *, campus: bool = False) -> QIcon:
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    grad = QLinearGradient(0, 0, size, size)
    grad.setColorAt(0.0, QColor("#3371a4" if campus else "#07c160"))
    grad.setColorAt(0.6, QColor("#014c83" if campus else "#10b981"))
    grad.setColorAt(1.0, QColor("#012e57" if campus else "#06b6d4"))
    path = QPainterPath()
    path.addRoundedRect(QRectF(2, 2, size - 4, size - 4), size * 0.25, size * 0.25)
    p.fillPath(path, grad)
    pen = QPen(QColor("#ffffff"))
    pen.setWidthF(size * 0.11)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.drawLine(int(size * 0.27), int(size * 0.52), int(size * 0.43), int(size * 0.68))
    p.drawLine(int(size * 0.43), int(size * 0.68), int(size * 0.74), int(size * 0.34))
    p.end()
    return QIcon(pix)


def _check_local_http(url: str, timeout: float = 1.8) -> bool:
    opener = local_opener()
    try:
        with opener.open(url, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def ensure_background_wechat_service() -> None:
    try:
        cfg = load_or_create_worker_config()
        if wechat_db_client.native_mode(cfg):
            return
        url, directory = worker_wechat_url(cfg), cfg.get("wechat_cli_dir", "")
        if not directory and url == wechat_db_client.DEFAULT_WECHAT_URL.rstrip("/"):
            with InboxStore()._connect() as db:
                if not any(wechat_scope(db)):
                    return
        wechat_db_client.ensure_wechat_cli_service(base_url=url, cli_dir=directory, detach=True)
        report = wechat_db_client.diagnose_wechat_connection(url, directory, worker_cfg=cfg)
        if report["code"] != "ready":
            logging.warning("微信连接 [%s] %s %s", report["code"], report["detail"], report["action_hint"])
    except (OSError, ValueError, RecursionError) as exc:
        logging.warning("后台服务配置不可用 (%s)", type(exc).__name__)


class ProgressRingWidget(ProgressRingBase):
    min_diameter, max_diameter = 26, 64
    min_stroke, stroke_ratio, track_alpha = 3.0, 0.1, 58
    palette_for = staticmethod(_get_theme_palette)
    normalize_theme = staticmethod(_normalize_theme_id)
    light_theme = staticmethod(_is_light_theme)

    def __init__(self, diameter: int = 38, parent: QWidget | None = None, *, theme_id: str = "obsidian"):
        super().__init__(diameter, parent, str(theme_id or "obsidian").strip().lower())


def _normalize_app_mode(app_mode: str | None = None) -> str:
    raw = str(app_mode or os.environ.get("WECHAT_BRIDGE_APP_MODE") or "hybrid").strip().lower()
    if raw == "wechat":
        return "wechat"
    if raw == "wecom":
        return "wecom"
    return "hybrid"


def _default_theme_for_app_mode(app_mode: str) -> str:
    env_theme = os.environ.get("WECHAT_BRIDGE_DEFAULT_THEME", "").strip()
    if env_theme:
        return _normalize_theme_id(env_theme)
    return "wecom-indigo" if _normalize_app_mode(app_mode) == "wecom" else "tju"


def _is_update_check_suppressed() -> bool:
    if os.environ.get("WECHAT_BRIDGE_NO_UPDATE_CHECK", "").strip() == "1":
        return True
    if os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen":
        return True
    return False


class PatrolWorkerThread(QThread):
    finished_result = Signal(dict)
    progress_update = Signal(str)

    def __init__(
        self,
        force_refresh: bool = False,
        lookback_hours: int = 0,
        parent: QWidget | None = None,
        *,
        app_mode: str = "hybrid",
        store: InboxStore | None = None,
        worker_config_path: Path | None = None,
        hybrid_config_path: Path | None = None,
    ):
        super().__init__(parent)
        self._force_refresh = force_refresh
        self._lookback_hours = lookback_hours
        self._app_mode = _normalize_app_mode(app_mode)
        self._store = store
        self._worker_config_path = worker_config_path
        self._hybrid_config_path = hybrid_config_path

    def run(self) -> None:
        max_seconds = 40.0 if self._force_refresh else 90.0
        max_batches = 12 if self._force_refresh else None
        try:
            cfg = load_or_create_worker_config(config_path=self._worker_config_path)
            if self._app_mode == "hybrid":
                hcfg = load_or_create_hybrid_config(config_path=self._hybrid_config_path)
                res = run_hybrid_cycle(
                    store=self._store,
                    sources=("wechat", "qq", "wecom"),
                    force=self._force_refresh,
                    worker_cfg=cfg,
                    hybrid_cfg=hcfg,
                    lookback_hours=self._lookback_hours,
                    max_seconds=max_seconds,
                    max_batches=max_batches,
                    on_progress=self.progress_update.emit,
                    cancel_check=self.isInterruptionRequested,
                )
            elif self._app_mode == "wecom":
                hcfg = load_or_create_hybrid_config(config_path=self._hybrid_config_path)
                res = run_hybrid_cycle(
                    store=self._store,
                    sources=("wecom",),
                    force=self._force_refresh,
                    worker_cfg=cfg,
                    hybrid_cfg=hcfg,
                    lookback_hours=self._lookback_hours,
                    max_seconds=max_seconds,
                    max_batches=max_batches,
                    on_progress=self.progress_update.emit,
                    cancel_check=self.isInterruptionRequested,
                )
            else:
                res = run_single_cycle(
                    cfg,
                    store=self._store,
                    force_refresh=self._force_refresh,
                    lookback_hours=self._lookback_hours,
                    max_seconds=max_seconds,
                    max_batches=max_batches,
                    on_progress=self.progress_update.emit,
                    cancel_check=self.isInterruptionRequested,
                )
        except Exception as exc:
            res = {"ok": False, "error": type(exc).__name__}
        self.finished_result.emit(res)


class QQSourceTestWorkerThread(QThread):
    finished_result = Signal(dict)

    def __init__(self, hybrid_cfg: dict[str, Any], parent: QWidget | None = None):
        super().__init__(parent)
        self._hybrid_cfg = dict(hybrid_cfg)

    def run(self) -> None:
        try:
            res = test_qq_source(self._hybrid_cfg)
        except Exception as exc:
            res = {"ok": False, "source_mode": self._hybrid_cfg.get("qq_source_mode", "auto"), "message": str(exc)}
        self.finished_result.emit(res)


class WeComSourceTestWorkerThread(QThread):
    finished_result = Signal(dict)

    def __init__(self, hybrid_cfg: dict[str, Any], parent: QWidget | None = None):
        super().__init__(parent)
        self._hybrid_cfg = dict(hybrid_cfg)

    def run(self) -> None:
        try:
            res = test_wecom_source(self._hybrid_cfg)
        except Exception as exc:
            res = {"ok": False, "source_mode": self._hybrid_cfg.get("wecom_source_mode", "auto"), "message": str(exc)}
        self.finished_result.emit(res)


class WeComPasteDialog(QDialog):
    """Cross-platform manual paste & file-import dialog (WeCom / WeChat / QQ / Manual) for instant DDL extraction."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        initial_text: str = "",
        default_platform: str = "wecom",
    ):
        super().__init__(parent)
        self.setWindowTitle("粘贴 / 导入聊天消息提纯（微信 · QQ · 企微）")
        self.resize(580, 420)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        hint = QLabel(
            "无需管理员权限、Windows 与 macOS 通用：直接粘贴微信 / QQ / 企业微信群通知，或导入导出文本文件，使用已配置的引擎提炼。选择云端 AI 时会发送消息正文，本人清单只在本机拆分。"
        )
        hint.setWordWrap(True)
        hint.setObjectName("MutedLabel")
        lay.addWidget(hint)

        plat_row = QHBoxLayout()
        plat_row.addWidget(QLabel("来源平台："))
        self._platform_combo = QComboBox()
        self._platform_combo.addItem("企业微信 (企微)", "wecom")
        self._platform_combo.addItem("微信 (WeChat)", "wechat")
        self._platform_combo.addItem("QQ", "qq")
        self._platform_combo.addItem("手动 / 其他", "manual")
        idx = self._platform_combo.findData(default_platform if default_platform in ("wecom", "wechat", "qq", "manual") else "wecom")
        if idx >= 0:
            self._platform_combo.setCurrentIndex(idx)
        plat_row.addWidget(self._platform_combo)

        plat_row.addWidget(QLabel("来源群名："))
        self._chat_input = QLineEdit()
        self._chat_input.setPlaceholderText("例如：项目评审群 / 班群通知（可留空）")
        default_chat = {"wecom": "企业微信消息", "wechat": "微信群通知", "qq": "QQ 群通知", "manual": "手动导入"}.get(
            self.source_platform(), "企业微信消息"
        )
        self._chat_input.setText(default_chat)
        plat_row.addWidget(self._chat_input, 1)
        lay.addLayout(plat_row)

        tool_row = QHBoxLayout()
        clip_btn = QPushButton("读取剪贴板")
        clip_btn.clicked.connect(self._fill_from_clipboard)
        tool_row.addWidget(clip_btn)

        file_btn = QPushButton("导入聊天文件 (.txt/.json/.csv/.md)")
        file_btn.clicked.connect(self._load_from_file)
        tool_row.addWidget(file_btn)
        tool_row.addStretch(1)
        lay.addLayout(tool_row)

        self._text_edit = QPlainTextEdit()
        self._text_edit.setPlaceholderText(
            "示例：\n王经理 2026-12-06 10:30:00\n@所有人 本周五 18:00 前提交接口文档与联调排期。"
        )
        if initial_text:
            self._text_edit.setPlainText(initial_text)
        lay.addWidget(self._text_edit, 1)
        self.self_list = QCheckBox("这是我写的清单，按条目在本机拆分")
        lay.addWidget(self.self_list)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        cancel_btn = QPushButton("取消")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)

        ok_btn = QPushButton("提纯并加入待办")
        ok_btn.setProperty("primary", True)
        ok_btn.clicked.connect(self.accept)
        btn_row.addWidget(ok_btn)
        lay.addLayout(btn_row)

    def _fill_from_clipboard(self) -> None:
        cb = QApplication.clipboard()
        if cb is not None:
            txt = cb.text().strip()
            if txt:
                self._text_edit.setPlainText(txt)

    def _load_from_file(self) -> None:
        picked, _ = QFileDialog.getOpenFileName(
            self,
            "选择聊天记录文件",
            str(Path.home()),
            "Chat Export (*.txt *.md *.json *.jsonl *.csv);;All Files (*.*)",
        )
        if not picked:
            return
        try:
            p = Path(picked)
            content = p.read_text(encoding="utf-8", errors="replace").strip()
            if content:
                self._text_edit.setPlainText(content)
                if not self._chat_input.text().strip() or self._chat_input.text().strip() in (
                    "企业微信消息",
                    "微信群通知",
                    "QQ 群通知",
                    "手动导入",
                ):
                    self._chat_input.setText(p.stem[:40])
        except (OSError, UnicodeError) as exc:
            logging.warning("读取聊天文件失败 (%s)", type(exc).__name__)

    def source_platform(self) -> str:
        return str(self._platform_combo.currentData() or "wecom")

    def chat_name(self) -> str:
        fallback = {"wecom": "企业微信消息", "wechat": "微信群通知", "qq": "QQ 群通知", "manual": "手动导入"}.get(
            self.source_platform(), "企业微信消息"
        )
        return self._chat_input.text().strip() or fallback

    def raw_text(self) -> str:
        return self._text_edit.toPlainText().strip()


ChatImportDialog = WeComPasteDialog


class UpdateCheckWorkerThread(QThread):
    finished_result = Signal(dict)

    def __init__(self, project_root: Path = PROJECT_ROOT, parent: QWidget | None = None):
        super().__init__(parent)
        self._project_root = Path(project_root)

    def run(self) -> None:
        try:
            res = check_for_updates(project_root=self._project_root)
        except Exception as exc:
            res = {"ok": False, "has_update": False, "current_version": APP_VERSION, "error": str(exc)}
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
        self._update_info = dict(update_info) if isinstance(update_info, dict) else None

    def run(self) -> None:
        try:
            if getattr(sys, "frozen", False):
                res = download_and_verify_installer(self._update_info or {})
            else:
                res = apply_update(self._project_root, update_info=self._update_info)
        except Exception as exc:
            res = {"ok": False, "message": str(exc)}
        self.finished_result.emit(res)


class LLMConnectionTestWorkerThread(QThread):
    finished_result = Signal(dict)

    def __init__(self, settings: dict[str, Any], parent: QWidget | None = None):
        super().__init__(parent)
        self._settings = dict(settings)

    def run(self) -> None:
        try:
            res = test_llm_connection(self._settings)
        except Exception as exc:
            res = {"ok": False, "latency_ms": 0, "message": str(exc), "models": []}
        self.finished_result.emit(res)


class LLMModelListWorkerThread(QThread):
    finished_result = Signal(dict)

    def __init__(self, settings: dict[str, Any], parent: QWidget | None = None):
        super().__init__(parent)
        self._settings = dict(settings)

    def run(self) -> None:
        try:
            res = list_available_models(self._settings)
        except Exception as exc:
            res = {"ok": False, "models": [], "error": str(exc)}
        self.finished_result.emit(res)


class TaskCardWidget(TaskCardBase):
    handoff = Signal(str)
    open_task = Signal(str)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.open_task.emit(self.task.task_uuid)
        else:
            super().keyPressEvent(event)

    def __init__(
        self,
        task: TaskItem,
        *,
        compact: bool = False,
        scale: float = 1.0,
        theme_id: str = "obsidian",
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.task = task
        self._theme_id = str(theme_id or "obsidian").strip().lower()
        is_light = _is_light_theme(self._theme_id)
        s = max(0.82, min(1.45, float(scale)))
        is_done = task.finished
        lt = evaluate_task_lead_time(task)
        is_adv = (not is_done) and bool(lt.get("is_in_advance_window"))
        is_exp = (not is_done) and bool(lt.get("is_expired"))
        if is_done:
            self.setObjectName("TaskCardDone")
        elif is_exp:
            self.setObjectName("TaskCardExpired")
        elif is_adv:
            self.setObjectName("TaskCardAdvance")
        else:
            self.setObjectName("TaskCard")
        root, body = self._card_layout(task.id, is_done, compact, s, enabled=task.delivery_status != "pending")

        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        title_limit = 52 if compact else 96
        title_lbl = QLabel(task.title if len(task.title) <= title_limit else task.title[:title_limit] + "…")
        title_lbl.setTextFormat(Qt.TextFormat.PlainText)
        title_lbl.setCursor(Qt.CursorShape.PointingHandCursor)
        title_lbl.setToolTip("任务详情 · 查看来源、材料和执行结果")
        title_lbl.setAccessibleName(task.title)
        title_lbl.mousePressEvent = lambda event: self.open_task.emit(task.task_uuid)
        title_lbl.setWordWrap(True)
        title_lbl.setMinimumWidth(0)
        title_lbl.setMinimumHeight(max(20, round(22 * s)))
        title_lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        t_font = QFont(self.font())
        t_font.setBold(True)
        t_font.setPointSize(max(8, round((10.0 if not compact else 9.5) * s)))
        t_font.setStrikeOut(is_done)
        title_lbl.setFont(t_font)
        title_lbl.setObjectName("TaskTitleDone" if is_done else "TaskTitle")
        body.addWidget(title_lbl)

        tags = []
        category_label = getattr(task, "_category_label", "")
        category_origin = (
            "AI 建议 · " if getattr(task, "_category_is_suggestion", False) and category_label
            else "AI · " if getattr(task, "category_source", "") == "ai" and category_label
            else ("人工 · " if getattr(task, "category_source", "") == "human" and category_label else "")
        )
        if task.delivery_status == "pending":
            tags.append("待交付")
        if task.initiator and task.initiator!="自己":
            tags.append("发起 · "+task.initiator)
        if task.scheduled_date:
            tags.append("今天计划" if task.scheduled_date==date.today().isoformat() else "计划 "+task.scheduled_date)
        if task.starts_at:
            tags.append("开始 "+task.starts_at)
        if task.decision!="accepted":
            tags.append("待确认" if task.decision=="candidate" else "已忽略")
        if task.status not in ("todo","done"):
            tags.append({"doing":"进行中","review":"待验收","cancelled":"已取消"}.get(task.status,task.status))
        if task.defer_reason:
            tags.append("暂缓 "+task.deferred_until)
        if task.due_precision=="review":
            tags.append("截止时间待核对")
        inline_tags = self._theme_id == "tju" and not compact and bool(tags)
        if not inline_tags and (tags or task.detail):
            detail_lbl = QLabel("  ·  ".join(tags) or task.detail[:90])
            detail_lbl.setTextFormat(Qt.TextFormat.PlainText)
            detail_lbl.setWordWrap(True)
            detail_lbl.setMinimumWidth(0)
            detail_lbl.setMinimumHeight(max(18, round(20 * s)))
            detail_lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
            detail_lbl.setObjectName("TaskDetail")
            detail_lbl.setStyleSheet(f"font-size: {max(10, round(11.5 * s))}px;")
            body.addWidget(detail_lbl)

        time_prefix = "截止 "
        rose_fg, rose_bg = ("#be123c", "rgba(225,29,72,24)") if is_light else ("#fb7185", "rgba(244,63,94,44)")
        amber_fg, amber_bg = ("#85420a", "rgba(217,119,6,28)") if is_light else ("#fcd34d", "rgba(245,158,11,48)")
        amber_soft_fg, amber_soft_bg = ("#92400e", "rgba(217,119,6,24)") if is_light else ("#fbbf24", "rgba(245,158,11,38)")
        today_fg, today_bg = ("#075d46", "rgba(5,150,105,26)") if is_light else ("#34d399", "rgba(16,185,129,48)")

        platform = normalize_source_platform(
            getattr(task, "source_platform", None),
            source_bundle_id=task.source_bundle_id,
            source_title=task.source_title,
        )
        self.source_platform = platform
        src_badge_text, src_fg, src_bg, src_bd = self._format_source_badge(
            platform, task.source_title, is_light=is_light, max_len=max(10, int((15 if compact else 20) / max(1.0, s)))
        )

        if self._theme_id == "tju":
            src_fg, src_bg, src_bd = "#235f94", "#e8f1fb", "#d5e5f5"
            rose_fg, rose_bg = "#a93733", "#fff0ed"
            today_fg, today_bg = "#014c83", "#e9f2fa"
            if platform == "import":
                src_badge_text = "导入 · " + self._clip(task.source_title or "本地材料", 16)

        if is_exp:
            orig_dl = lt.get("deadline_display") or task.deadline
            time_label = f"已截止 · {orig_dl}" if (not compact and orig_dl) else "已截止"
            time_prefix = ""
            due_fg, due_bg = rose_fg, rose_bg
        elif is_adv:
            orig_dl = lt.get("deadline_display") or task.deadline
            d_left = lt.get("days_left")
            if d_left == 0:
                raw_badge = str(lt.get("advance_badge") or "今天截止").replace("🚨", "").replace("⏰", "").strip()
                time_label = (raw_badge or "今天截止") + (" · " + lt["deadline_time"] if lt.get("deadline_time") else "")
                due_fg, due_bg = rose_fg, rose_bg
            elif compact:
                time_label = f"预警·剩{d_left}天"
                due_fg, due_bg = amber_fg, amber_bg
            else:
                time_label = f"剩 {d_left} 天 · {orig_dl[5:] if orig_dl else task.deadline}"
                due_fg, due_bg = amber_fg, amber_bg
            time_prefix = ""
        else:
            time_label = lt.get("deadline_display") or task.deadline
            if lt.get("days_left") == 0:
                due_fg, due_bg = today_fg, today_bg
            else:
                due_fg, due_bg = amber_soft_fg, amber_soft_bg

        self._source_badge_lbl = self._make_pill(
            src_badge_text,
            src_fg,
            src_bg,
            tooltip=task.source_title or src_badge_text,
            scale=s,
            border=src_bd,
        )

        if compact:
            meta_row = QHBoxLayout()
            meta_row.setContentsMargins(0, 2, 0, 0)
            meta_row.setSpacing(5)
            has_meta = False
            due_limit = max(8, int(13 / max(1.0, s)))
            if task.pinned:
                meta_row.addWidget(self._make_pill("置顶", amber_fg, amber_bg, scale=s))
                has_meta = True
            if task.priority == "high":
                meta_row.addWidget(self._make_pill("高优", rose_fg, rose_bg, scale=s))
                has_meta = True
            if time_label:
                due_txt = self._clip(time_label, due_limit)
                meta_row.addWidget(
                    self._make_pill(
                        f"{time_prefix}{due_txt}",
                        due_fg,
                        due_bg,
                        tooltip=lt.get("advance_badge") or task.deadline or lt.get("deadline_display", ""),
                        scale=s,
                    )
                )
                has_meta = True
            if has_meta:
                meta_row.addStretch(1)
                body.addLayout(meta_row)
                src_row = QHBoxLayout()
                src_row.setContentsMargins(0, 1, 0, 0)
                src_row.setSpacing(5)
                src_row.addWidget(self._source_badge_lbl)
                src_row.addStretch(1)
                body.addLayout(src_row)
            else:
                meta_row.addWidget(self._source_badge_lbl)
                meta_row.addStretch(1)
                body.addLayout(meta_row)
        else:
            tags_row = QHBoxLayout()
            tags_row.setContentsMargins(0, 2, 0, 0)
            tags_row.setSpacing(6)
            tags_row.addWidget(self._source_badge_lbl)
            if task.pinned:
                tags_row.addWidget(self._make_pill("置顶", "#8a5410", "#fff1de", scale=s, border="#f0d2a8"))
            if category_label:
                tags_row.addWidget(
                    self._make_pill(
                        category_origin + category_label,
                        "#235f94",
                        "#e8f1fb",
                        tooltip=category_label,
                        scale=s,
                        border="#d5e5f5",
                    )
                )
            if getattr(task, "category_needs_review", 0):
                tags_row.addWidget(self._make_pill("AI 待确认", "#8a5410", "#fff4df", scale=s, border="#f0d28a"))
            if task.priority == "high":
                tags_row.addWidget(self._make_pill("高优", rose_fg, rose_bg, scale=s))
            if time_label:
                due_txt = self._clip(time_label, max(14, int(26 / max(1.0, s))))
                tags_row.addWidget(
                    self._make_pill(
                        f"{time_prefix}{due_txt}",
                        due_fg,
                        due_bg,
                        tooltip=lt.get("advance_badge") or task.deadline or lt.get("deadline_display", ""),
                        scale=s,
                    )
                )
            if inline_tags:
                metadata = QLabel("  ·  ".join(tags))
                metadata.setObjectName("TaskDetail")
                metadata.setTextFormat(Qt.TextFormat.PlainText)
                metadata.setWordWrap(True)
                metadata.setMinimumWidth(0)
                metadata.setStyleSheet("font-size: 12px; background: transparent;")
                tags_row.addWidget(metadata, 1)
            else:
                tags_row.addStretch(1)
            body.addLayout(tags_row)

        root.addLayout(body, 1)

        if task.decision=="accepted" and task.status!="cancelled" and not is_done:
            action = QPushButton("交付" if task.delivery_status=="pending" else "交接")
            action.setToolTip("核对材料、选择 Agent 或查看交付")
            action.setCursor(Qt.CursorShape.PointingHandCursor)
            action.setStyleSheet("padding:3px 6px; font-size:11px;")
            action.clicked.connect(lambda: self.handoff.emit(task.task_uuid))
            root.addWidget(action,0,Qt.AlignmentFlag.AlignVCenter)
        self._delete_button(root, task.id, s, "忽略并归档，可在归档与恢复中找回")

    @classmethod
    def _format_source_badge(
        cls,
        platform: str,
        source_title: str,
        *,
        is_light: bool,
        max_len: int = 18,
    ) -> tuple[str, str, str, str]:
        raw = str(source_title or "").strip()
        if platform == "qq":
            clean = raw
            for prefix in ("QQ · ", "QQ·", "qq · ", "qq·", "QQ:", "QQ "):
                if clean.startswith(prefix):
                    clean = clean[len(prefix) :].strip()
                    break
            label = f"QQ · {cls._clip(clean, max_len)}" if clean else "QQ"
            fg, bg, bd = (
                ("#1d4ed8", "rgba(37, 99, 235, 22)", "rgba(37, 99, 235, 85)")
                if is_light
                else ("#38bdf8", "rgba(18, 183, 245, 36)", "rgba(18, 183, 245, 95)")
            )
            return label, fg, bg, bd
        if platform == "wecom":
            clean = raw
            for prefix in ("企微 · ", "企微·", "企业微信 · ", "企业微信·", "WeCom · ", "wecom · ", "企微:", "企微 "):
                if clean.startswith(prefix):
                    clean = clean[len(prefix) :].strip()
                    break
            label = f"企微 · {cls._clip(clean, max_len)}" if clean else "企微"
            fg, bg, bd = (
                ("#1d49b6", "#dbeafe", "rgba(37, 99, 235, 115)")
                if is_light
                else ("#dbeafe", "rgba(37, 99, 235, 68)", "rgba(56, 189, 248, 125)")
            )
            return label, fg, bg, bd
        if platform == "course":
            return "课程 · " + cls._clip(raw,max_len), ("#92400e" if is_light else "#fcd34d"), "rgba(245,158,11,26)", "#b45309"
        if platform == "manual":
            fg, bg, bd = (
                ("#475569", "rgba(100, 116, 139, 22)", "rgba(100, 116, 139, 75)")
                if is_light
                else ("#cbd5e1", "rgba(148, 163, 184, 34)", "rgba(148, 163, 184, 75)")
            )
            return "手动", fg, bg, bd
        clean = raw
        for prefix in ("微信 · ", "微信·", "微信:", "微信 "):
            if clean.startswith(prefix):
                clean = clean[len(prefix) :].strip()
                break
        label = f"微信 · {cls._clip(clean, max_len)}" if clean else "微信"
        fg, bg, bd = (
            ("#065d49", "rgba(16, 185, 129, 26)", "rgba(5, 150, 105, 85)")
            if is_light
            else ("#34d399", "rgba(16, 185, 129, 40)", "rgba(16, 185, 129, 95)")
        )
        return label, fg, bg, bd


class FloatingPillWidget(FloatingPillBase):
    """Draggable compact floating pill docked at screen edge."""

    def __init__(self, parent: QWidget | None = None, *, app_mode: str = "hybrid"):
        mode = _normalize_app_mode(app_mode)
        width = 224 if mode == "hybrid" else (184 if mode == "wecom" else 172)
        super().__init__(parent, width, "")
        self._app_mode = mode
        self._label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.set_theme(_default_theme_for_app_mode(mode))

    def set_theme(self, theme_id: str) -> None:
        tid = _normalize_theme_id(theme_id, default=_default_theme_for_app_mode(self._app_mode))
        self._theme_id = tid
        pill_styles = {
            "tju": (
                "qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0 #012e57,stop:1 #014c83)",
                "#ceb17b",
                "#ffffff",
            ),
            "obsidian": (
                "qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #07c160, stop:0.65 #10b981, stop:1 #06b6d4)",
                "rgba(255,255,255,85)",
                "#ffffff",
            ),
            "porcelain": (
                "qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #ffffff, stop:1 #ecfdf5)",
                "rgba(5,150,105,155)",
                "#047857",
            ),
            "aurora": (
                "qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #0891b2, stop:0.55 #4f46e5, stop:1 #7c3aed)",
                "rgba(165,180,252,140)",
                "#ffffff",
            ),
            "warm_paper": (
                "qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #fffdf9, stop:1 #ecfdf5)",
                "rgba(47,133,90,155)",
                "#276749",
            ),
            "qq_midnight": (
                "qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #0099ff, stop:0.6 #0ea5e9, stop:1 #0284c7)",
                "rgba(186,230,253,135)",
                "#ffffff",
            ),
            "wecom-indigo": (
                "qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #0f172a, stop:0.55 #2563eb, stop:1 #38bdf8)",
                "rgba(219,234,254,150)",
                "#ffffff",
            ),
        }
        self._style_pill(*pill_styles.get(tid, pill_styles["obsidian"]))

        self.set_todo_count(getattr(self, "_todo_count", 0))

    def set_todo_count(self, count: int) -> None:
        self._todo_count = max(0, int(count))
        if self._app_mode == "hybrid":
            self._label.setText(
                f"● 微信+QQ+企微 · {self._todo_count}" if self._todo_count > 0 else "✓ 微信+QQ+企微 · 0"
            )
        elif self._app_mode == "wecom":
            self._label.setText(
                f"● 企微待办 · {self._todo_count}" if self._todo_count > 0 else "✓ 企微待办 · 0"
            )
        else:
            self._label.setText(f"● 微信待办 · {self._todo_count}" if self._todo_count > 0 else "✓ 待办已清空")


class PasteThread(QThread):
    def __init__(self, owner, dialog):
        super().__init__(owner)
        self.store = owner.store
        self.path = owner._get_worker_config_path()
        self.text, self.platform = dialog.raw_text(), dialog.source_platform()
        self.name, self.listed = dialog.chat_name(), dialog.self_list.isChecked()
        self.result = {}

    def run(self):
        try:
            if self.listed:
                from .extraction import import_list
                added = import_list(self.store, self.text, self.platform, self.name)
                self.result = dict(added_count=len(added), summary=f"内置规则 · 本人清单新增 {len(added)} 项。")
            else:
                self.result = ingest_wecom_text(self.text, store=self.store, chat_name=self.name,
                                                source_platform=self.platform,
                                                worker_cfg=load_or_create_worker_config(self.path))
        except Exception as exc:
            self.result = dict(summary=f"提炼失败，请检查配置和输入（{type(exc).__name__}）")


class _TaskActions:
    def _get_worker_config_path(self):
        return getattr(self, "worker_path", WORKER_CONFIG_PATH)

    def _build_platform_buttons(self, layout):
        self._platform_btns = {}
        for key, label in PLATFORM_FILTER_OPTIONS:
            button = QPushButton(f"{label} (0)")
            button.setProperty("platChip", True)
            button.setProperty("platform", key)
            button.setProperty("active", key == self._platform_filter)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.clicked.connect(lambda _=False, k=key: self._set_platform_filter(k))
            self._platform_btns[key] = button
            layout.addWidget(button)
        layout.addStretch(1)

    def _set_platform_filter(self, platform: str) -> None:
        key = str(platform or "all").strip().lower()
        self._platform_filter = key if key in self._platform_btns else "all"
        select_button(self._platform_btns.items(), self._platform_filter)
        self.refresh_view()

    def _load_task_categories(self):
        from . import task_categories

        try:
            with self.store._connect() as db:
                return task_categories.list_categories(db)
        except Exception:
            return []

    def _attach_category_labels(self, tasks):
        categories = self._load_task_categories()
        by_id = {row["category_id"]: row for row in categories}
        for task in tasks:
            cat = by_id.get(getattr(task, "category_id", ""))
            if not cat:
                suggestion = ""
                suggested = by_id.get(getattr(task, "category_suggestion_id", ""))
                if suggested:
                    parent = by_id.get(suggested.get("parent_id") or "")
                    suggestion = (parent["name"] + " / " if parent else "") + suggested["name"]
                elif getattr(task, "category_suggestion_parent", ""):
                    suggestion = " / ".join(
                        name for name in (task.category_suggestion_parent, task.category_suggestion_child) if name
                    )
                task._category_label = suggestion
                task._category_color = ""
                task._category_parent_id = ""
                task._category_is_suggestion = bool(suggestion)
                continue
            parent = by_id.get(cat.get("parent_id") or "")
            task._category_label = (parent["name"] + " / " if parent else "") + cat["name"]
            task._category_color = cat.get("color", "")
            task._category_parent_id = cat.get("parent_id") or ""
            task._category_is_suggestion = False
        return categories

    def _refresh_category_filter(self, categories):
        combo = getattr(self, "_category_filter", None)
        if combo is None:
            return
        current = combo.currentData() or ""
        combo.blockSignals(True)
        combo.clear()
        combo.addItem("全部分类", "")
        combo.addItem("未分类", "__none__")
        roots = [row for row in categories if not row.get("parent_id")]
        for root in roots:
            combo.addItem(root["name"], root["category_id"])
            for child in categories:
                if child.get("parent_id") == root["category_id"]:
                    combo.addItem("　└ " + child["name"], child["category_id"])
        index = combo.findData(current)
        combo.setCurrentIndex(index if index >= 0 else 0)
        combo.blockSignals(False)

    def _visible_tasks(self, all_tasks):
        categories = self._attach_category_labels(all_tasks)
        self._refresh_category_filter(categories)
        if self._filter == "today":
            status_bucket = [t for t in all_tasks if today(t)]
        elif self._filter == "inbox":
            status_bucket = [t for t in all_tasks if t.status != "done"
                             and (t.decision == "candidate" or t.due_precision == "review")]
        elif self._filter == "archive":
            status_bucket = [t for t in self.store.list_tasks(include_archived=True)
                             if t.decision == "ignored" or t.status == "cancelled" or t.finished]
        elif self._filter == "todo":
            status_bucket = [t for t in all_tasks if not t.finished]
        elif self._filter == "high":
            status_bucket = [t for t in all_tasks if not t.finished and t.priority == "high"]
        elif self._filter == "done":
            status_bucket = [t for t in all_tasks if t.finished]
        else:
            status_bucket = all_tasks

        plat_counts = {"all": len(status_bucket), "wechat": 0, "qq": 0, "wecom": 0, "manual": 0, "course": 0}
        for t in status_bucket:
            plat = normalize_source_platform(
                getattr(t, "source_platform", None),
                source_bundle_id=t.source_bundle_id,
                source_title=t.source_title,
            )
            if plat in plat_counts:
                plat_counts[plat] += 1
        for pkey, plabel in PLATFORM_FILTER_OPTIONS:
            self._platform_btns[pkey].setText(f"{plabel} ({plat_counts.get(pkey, 0)})")

        visible = [t for t in status_bucket if self._platform_filter in ("all", t.source_platform)]
        combo = getattr(self, "_category_filter", None)
        key = combo.currentData() if combo is not None else ""
        if key == "__none__":
            return [t for t in visible if not getattr(t, "category_id", "")]
        if key:
            ids = {key} | {
                row["category_id"] for row in categories if row.get("parent_id") == key
            }
            return [t for t in visible if getattr(t, "category_id", "") in ids]
        return visible

    def _open_wecom_paste_dialog(self) -> None:
        if getattr(self, "_paste_thread", None) is not None:
            return
        cb = QApplication.clipboard()
        clip_txt = cb.text().strip() if cb is not None else ""
        default_plat = "wecom" if self._app_mode == "wecom" else "wechat"
        dlg = WeComPasteDialog(
            self,
            initial_text=clip_txt if len(clip_txt) <= 4000 else "",
            default_platform=default_plat,
        )
        dlg.setStyleSheet(build_theme_qss(self._theme_id))
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.raw_text():
            job = self._paste_thread = PasteThread(self, dlg)
            job.finished.connect(self._paste_finished, Qt.ConnectionType.QueuedConnection)
            QApplication.instance().aboutToQuit.connect(job.wait)
            self._paste_feedback("正在提炼消息…")
            job.start()

    def _paste_feedback(self, text):
        if hasattr(self, "_banner"):
            self._banner.setText(text)
        else:
            self._sync_stamp.setText(text)
            self._wecom_status_lbl.setText(text)

    def _paste_finished(self):
        job, self._paste_thread = self._paste_thread, None
        if job is None:
            return
        app = QApplication.instance()
        if app is not None:
            try:
                app.aboutToQuit.disconnect(job.wait)
            except (RuntimeError, TypeError):
                pass
        job.deleteLater()
        if job.result.get("added_count"):
            self.data_changed.emit()
        self._paste_feedback(job.result.get("summary") or "消息提炼已完成")

    def _clear_done(self) -> None:
        self.store.clear_completed_tasks()
        self.data_changed.emit()

    def _on_toggle(self, task_id: int, done: bool) -> None:
        self.store.toggle_task(task_id, done)
        self.data_changed.emit()

    def _on_delete(self, task_id: int) -> None:
        self.store.delete_task(task_id)
        self.data_changed.emit()


class FloatingMiniWidget(FloatingWidgetBase, _TaskActions):
    """Frameless translucent always-on-top desktop to-do widget with 8-way resize & zoom."""

    DEFAULT_SIZE = (500, 740)
    MIN_SIZE = (430, 440)
    FOCUS_MIN_SIZE = (360, 94)
    FOCUS_COLLAPSED_SIZE = (420, 102)
    FOCUS_DRAWER_HEIGHT = 148
    FOCUS_EDITOR_HEIGHT = 248
    FOCUS_ROUTINE_HEIGHT = 286
    SIZE_PRESETS = ((440, 640, "精巧"), (520, 740, "舒适"), (680, 860, "大窗"))

    switch_to_main = Signal()
    collapse_to_pill = Signal()
    request_patrol = Signal()
    request_rescan = Signal()
    data_changed = Signal()

    def __init__(
        self,
        store: InboxStore,
        parent: QWidget | None = None,
        *,
        state_path: Path | None = None,
        app_mode: str = "hybrid",
    ):
        super().__init__(parent)
        self.store = store
        self._app_mode = _normalize_app_mode(app_mode)
        if state_path is not None:
            self._state_path = state_path
        elif store.db_path.parent != DATA_DIR:
            self._state_path = store.db_path.parent / "widget_ui_state.json"
        else:
            self._state_path = WIDGET_UI_STATE_PATH

        saved = load_widget_ui_state(self._state_path)
        self.focus_mode = saved.get("mode", "focus") == "focus"
        default_theme = _default_theme_for_app_mode(self._app_mode)
        self._theme_id: str = _normalize_theme_id(saved.get("theme"), default=default_theme)
        self._platform_filter = "all"
        title = {"hybrid": "微信 + QQ + 企微 待办", "wecom": "企业微信实时待办"}.get(self._app_mode, "微信实时待办")
        self._build_widget(saved, title, make_app_icon(), ProgressRingWidget(36, theme_id=self._theme_id),
                           (("todo", "待办"), ("high", "高优"), ("all", "全部"), ("done", "已完成")))
        self.focus_panel = FocusPanel(store)
        self.focus_panel.apply_palette(self.palette_for(self._theme_id))
        self._shell.layout().addWidget(self.focus_panel, 1)
        panel = self.focus_panel
        panel.changed.connect(self.data_changed.emit)
        panel.layout_changed.connect(self._fit_focus)
        panel.list_btn.clicked.connect(self.toggle_focus)
        panel.main_btn.clicked.connect(self.switch_to_main.emit)
        panel.pill_btn.clicked.connect(self.collapse_to_pill.emit)
        panel.hide_btn.clicked.connect(self.hide)
        self._list_size = self.width(), self.height()
        width = saved.get("focus_width")
        self._focus_width = self.FOCUS_COLLAPSED_SIZE[0]
        if type(width) is int and self.FOCUS_MIN_SIZE[0] <= width <= self.maximumWidth():
            self._focus_width = width
        self._add_input.setPlaceholderText("明晚8点 交作业 /25m 校对 /检查格式")
        self._apply_mode()
        self._apply_zoom_styles()
        self.focus_panel.refresh()

    def _remember_size(self):
        if self.focus_mode:
            self._focus_width = self.width()
        else:
            self._list_size = self.width(), self.height()

    def _fit_focus(self):
        if not self.focus_mode:
            return
        panel = self.focus_panel
        height = (self.FOCUS_ROUTINE_HEIGHT if not panel.routine_box.isHidden() else
                  self.FOCUS_EDITOR_HEIGHT if not panel.editor.isHidden() else
                  self.FOCUS_DRAWER_HEIGHT if not panel.drawer.isHidden() else self.FOCUS_COLLAPSED_SIZE[1])
        self.resize(self.width(), height)
        if self.isVisible() and self.screen():
            self.ensure_inside_screen(self.screen().availableGeometry(), margin=12)

    def _apply_mode(self):
        self._mode_btn.setText("专注")
        self._header.setVisible(not self.focus_mode)
        self._checklist.setVisible(not self.focus_mode)
        self.focus_panel.setVisible(self.focus_mode)
        if self.focus_mode:
            self.setMinimumSize(*self.FOCUS_MIN_SIZE)
            self.resize(self._focus_width, self.FOCUS_COLLAPSED_SIZE[1])
            self._fit_focus()
        else:
            self.setMinimumSize(*self.MIN_SIZE)
            self.resize(*self._list_size)

    def toggle_focus(self):
        self._remember_size()
        self.focus_mode = not self.focus_mode
        self._apply_mode()
        if self.isVisible() and self.screen():
            self.ensure_inside_screen(self.screen().availableGeometry(), margin=12)
        self.refresh_view()
        self._save_ui_state()

    def focus_task(self, tid):
        self.focus_panel.selected = tid
        if not self.focus_mode:
            self.toggle_focus()
        else:
            self.focus_panel.refresh()

    def restore_saved_position(self, available_geo):
        if self._saved_pos:
            center = QRect(*self._saved_pos, self.width(), self.height()).center()
            screen = QApplication.screenAt(center)
            if screen:
                available_geo = screen.availableGeometry()
        super().restore_saved_position(available_geo)

    palette_for = staticmethod(_get_theme_palette)

    def ensure_inside_screen(self, available_geo: QRect, *, margin: int = 36) -> None:
        self._keep_inside(available_geo, margin)

    def _add_platform_bar(self, shell_lay):
        plat_wrap = QWidget()
        plat_wrap.setObjectName("PlatformBar")
        pl = QHBoxLayout(plat_wrap)
        pl.setContentsMargins(10, 0, 10, 6)
        pl.setSpacing(4)
        self._build_platform_buttons(pl)
        shell_lay.addWidget(plat_wrap)

        # Keep the category filter and AI category manager reachable from the
        # floating window too, not just the main desktop window.
        cat_wrap = QWidget()
        cat_wrap.setObjectName("CategoryBar")
        cl = QHBoxLayout(cat_wrap)
        cl.setContentsMargins(10, 0, 10, 6)
        cl.setSpacing(6)
        cat_lbl = QLabel("分类")
        cat_lbl.setObjectName("MutedLabel")
        cat_lbl.setStyleSheet("font-size: 12px; font-weight: 700;")
        cl.addWidget(cat_lbl)
        self._category_filter = QComboBox()
        self._category_filter.setMinimumWidth(120)
        self._category_filter.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._category_filter.addItem("全部分类", "")
        self._category_filter.currentIndexChanged.connect(lambda _=False: self.refresh_view())
        cl.addWidget(self._category_filter, 1)
        self._category_manage_btn = QPushButton("分类管理")
        self._category_manage_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._category_manage_btn.setToolTip("管理分类，查看并采用 AI 生成的分类建议")
        self._category_manage_btn.clicked.connect(lambda: show_category_manager(self))
        cl.addWidget(self._category_manage_btn)
        shell_lay.addWidget(cat_wrap)

    def _add_scan_buttons(self, foot_lay):
        sync_idle_txt = (
            "三端同步"
            if self._app_mode == "hybrid"
            else ("企微同步" if self._app_mode == "wecom" else "立即巡检")
        )
        self._patrol_btn = QPushButton(sync_idle_txt)
        self._patrol_btn.setProperty("primary", True)
        self._patrol_btn.setToolTip(
            "立即同步微信 + QQ + 企业微信最新消息并提炼待办"
            if self._app_mode == "hybrid"
            else (
                "立即同步企业微信只读源并提炼待办"
                if self._app_mode == "wecom"
                else "立即离线 AI 巡检最新微信消息"
            )
        )
        self._patrol_btn.clicked.connect(self.request_patrol.emit)
        foot_lay.addWidget(self._patrol_btn)

        self._rescan_btn = QPushButton("补扫 3h")
        self._rescan_btn.setToolTip("重新扫描最近 3 小时聊天消息（自动去重，补抓漏掉的约定）")
        self._rescan_btn.clicked.connect(self.request_rescan.emit)
        foot_lay.addWidget(self._rescan_btn)

        self._wecom_paste_btn = QPushButton("粘贴消息提炼")
        self._wecom_paste_btn.setToolTip("粘贴微信、QQ、企微通知或本人清单，提炼待办")
        self._wecom_paste_btn.clicked.connect(self._open_wecom_paste_dialog)
        foot_lay.addWidget(self._wecom_paste_btn)

    def set_theme(self, theme_id: str) -> None:
        tid = _normalize_theme_id(theme_id, default=_default_theme_for_app_mode(self._app_mode))
        self._theme_id = tid
        self._ring.set_theme(tid)
        self.setWindowIcon(make_app_icon(campus=tid == "tju"))
        self._wordmark.setVisible(tid == "tju")
        self.focus_panel.apply_palette(self.palette_for(tid))
        self._title_lbl.setVisible(tid != "tju")
        self._ring.setVisible(tid != "tju")
        qss = build_theme_qss(tid)
        if self.styleSheet() != qss:
            self.setStyleSheet(qss)
        self._apply_zoom_styles()
        self.refresh_view()

    def set_patrol_busy(self, busy: bool) -> None:
        self._patrol_btn.setEnabled(not busy)
        self._rescan_btn.setEnabled(not busy)
        idle_txt = (
            "三端同步"
            if self._app_mode == "hybrid"
            else ("企微同步" if self._app_mode == "wecom" else "立即巡检")
        )
        self._patrol_btn.setText("同步中..." if busy else idle_txt)

    def _add_task(self) -> None:
        title = self._add_input.text().strip()
        if not title:
            return
        try:
            result = self.focus_panel.api.request(
                "POST", "/api/v1/tasks/quick",
                dict(text=title, priority="high" if self._add_high else "normal",
                     source_title="桌面小浮窗", expected_revision=0),
                str(uuid4()),
            )
        except ValueError:
            self._banner.setText("请检查任务标题、子任务名称与时长")
            return
        self._add_input.clear()
        self.focus_panel.selected = result["task"]["task_uuid"]
        self.refresh_view()
        self.data_changed.emit()

    def ingest_wecom_pasted_text(
        self,
        raw_text: str,
        *,
        chat_name: str = "企业微信消息",
        source_platform: str = "wecom",
        use_llm: bool = True,
    ) -> dict[str, Any]:
        res = ingest_wecom_text(
            raw_text,
            store=self.store,
            chat_name=chat_name,
            source_platform=source_platform,
            use_llm=use_llm,
        )
        if res.get("ok") and res.get("summary"):
            self._banner.setText(f"● {res['summary']}")
        if res.get("added_count"):
            self.data_changed.emit()
        return res

    def refresh_view(self, *, snapshot=None) -> None:
        self.focus_panel.refresh()
        all_tasks = snapshot[1] if snapshot else sort_tasks_with_lead_time(self.store.list_tasks(include_done=True))
        logs = self.store.list_sync_logs(limit=1)
        todo_cnt = sum(1 for t in all_tasks if not t.finished)
        done_cnt = sum(1 for t in all_tasks if t.finished)
        high_cnt = sum(1 for t in all_tasks if not t.finished and t.priority == "high")
        total = len(all_tasks)
        pct = (done_cnt / total * 100.0) if total else 0.0

        self._ring.set_percent(pct)
        from .campus.desktop import home
        lesson, _, visible = home(self.store)
        self._lesson.setVisible(visible)
        self._lesson.setToolTip(lesson)
        self._lesson.setText(self._lesson.fontMetrics().elidedText(lesson, Qt.TextElideMode.ElideRight, max(160, self.width()-58)))
        day = date.today().isoformat()
        planned = sum(t.scheduled_date == day and t.status != "done" for t in all_tasks)
        if self._theme_id == "tju":
            self._sub_lbl.setText(f"待办 {todo_cnt} · 今日 {planned} · 完成 {done_cnt}/{total}")
        else:
            self._sub_lbl.setText(f"{todo_cnt} 待办 · 今天计划 {planned} · {done_cnt}/{total} 已完成")
        self._filter_btns["todo"].setText(f"待办 {todo_cnt}")
        self._filter_btns["high"].setText(f"高优 {high_cnt}")
        self._filter_btns["all"].setText(f"全部 {total}")
        self._filter_btns["done"].setText(f"已完成 {done_cnt}")

        visible = self._visible_tasks(all_tasks)

        if logs:
            latest = logs[0]
            self._banner.setText(f"● {latest.agent_name} · {latest.synced_at[5:16]}：{latest.summary}")
        else:
            ready_txt = (
                "● 已就绪 · 微信 + QQ + 企微 三端本地实时同步"
                if self._app_mode == "hybrid"
                else (
                    "● 已就绪 · 企业微信只读待办实时同步（支持粘贴提纯）"
                    if self._app_mode == "wecom"
                    else "● 已就绪 · 本地微信待办实时同步"
                )
            )
            self._banner.setText(ready_txt)

        visible.sort(key=lambda t: not t.pinned)
        render_cards(self,self._list_lay,visible,TaskCardWidget,
                     compact=self.width()<round(620*max(1.0,self._zoom)),scale=self._zoom)


class DesktopMainWindow(DesktopWindowBase, _TaskActions):
    """Pure-Todo native Desktop Studio window (Daily To-Dos + WeChat Sync & Multi-LLM Config)."""

    switch_to_floating = Signal()
    switch_to_pill = Signal()
    request_patrol = Signal()
    request_rescan = Signal()
    data_changed = Signal()
    worker_config_changed = Signal()
    backup_finished = Signal(str, str)
    storage_finished = Signal(str, str)
    theme_changed = Signal(str)

    def __init__(
        self,
        store: InboxStore,
        parent: QWidget | None = None,
        *,
        worker_config_path: Path | None = None,
        hybrid_config_path: Path | None = None,
        state_path: Path | None = None,
        app_mode: str = "hybrid",
    ):
        super().__init__(parent)
        self.store = store
        self._app_mode = _normalize_app_mode(app_mode)
        self._worker_config_path_override = worker_config_path
        if hybrid_config_path is not None:
            self._hybrid_config_path_override: Path | None = Path(hybrid_config_path)
        elif store.db_path.parent != DATA_DIR:
            self._hybrid_config_path_override = store.db_path.parent / "hybrid_sources.json"
        else:
            self._hybrid_config_path_override = None
        if state_path is not None:
            self._state_path = state_path
        elif store.db_path.parent != DATA_DIR:
            self._state_path = store.db_path.parent / "widget_ui_state.json"
        else:
            self._state_path = WIDGET_UI_STATE_PATH
        saved_ui = load_widget_ui_state(self._state_path)
        default_theme = _default_theme_for_app_mode(self._app_mode)
        self._theme_id = _normalize_theme_id(saved_ui.get("theme"), default=default_theme)
        self._provider_drafts: dict[str, dict[str, str]] = {}
        self._provider_models: dict[str, list[str]] = {}
        self._unreadable_keys: set[str] = set()
        self._active_cfg_backend = "rules"
        self._cfg_dirty = False
        self._cfg_loaded_once = False
        self._cfg_syncing = False
        self._hybrid_cfg_loaded_once = False
        self._hybrid_cfg_dirty = False
        self._llm_test_thread: LLMConnectionTestWorkerThread | None = None
        self._llm_models_thread: LLMModelListWorkerThread | None = None
        self._qq_test_thread: QQSourceTestWorkerThread | None = None
        self._wecom_test_thread: WeComSourceTestWorkerThread | None = None
        self._update_check_thread: UpdateCheckWorkerThread | None = None
        self._update_apply_thread: UpdateApplyWorkerThread | None = None
        self._maintenance = False
        self._patrol_busy = False
        self._latest_update_info: dict[str, Any] | None = None
        self._filter = "today"
        self._platform_filter = "all"
        self._sort_mode = "time"
        is_hybrid = self._app_mode == "hybrid"
        is_wecom = self._app_mode == "wecom"
        self.setWindowTitle(
            f"微信 + QQ + 企微 待办工作台 · v{APP_VERSION[:3]}"
            if is_hybrid
            else (
                f"企业微信实时待办 · 桌面工作台 v{APP_VERSION[:3]}"
                if is_wecom
                else "微信实时待办 · 桌面工作台"
            )
        )
        self.setWindowIcon(make_app_icon())
        self.resize(1160, 760)
        self.setMinimumSize(1090, 660)

        root = QWidget()
        root.setObjectName("MainRoot")
        self.setCentralWidget(root)
        frame_lay = QVBoxLayout(root)
        frame_lay.setContentsMargins(0, 0, 0, 0)
        frame_lay.setSpacing(0)
        self._campus_header = campus_theme.CampusHeader()
        frame_lay.addWidget(self._campus_header)
        main_lay = QHBoxLayout()
        frame_lay.addLayout(main_lay, 1)
        main_lay.setContentsMargins(0, 0, 0, 0)
        main_lay.setSpacing(0)

        # Left Sidebar
        sidebar = QFrame()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(228)
        sb_lay = QVBoxLayout(sidebar)
        sb_lay.setContentsMargins(16, 14, 16, 14)
        sb_lay.setSpacing(5)

        self._brand = QWidget()
        brand_row = QHBoxLayout(self._brand)
        brand_row.setContentsMargins(0, 4, 0, 10)
        brand_row.setSpacing(10)
        icon_lbl = QLabel()
        icon_lbl.setPixmap(make_app_icon(36).pixmap(36, 36))
        brand_row.addWidget(icon_lbl)
        b_col = QVBoxLayout()
        b_col.setSpacing(1)
        b_t = QLabel(
            "微信+QQ+企微" if is_hybrid else ("企业微信待办" if is_wecom else "微信待办助手")
        )
        b_t.setObjectName("BrandTitle")
        b_t.setStyleSheet("font-size: 15px; font-weight: 800;")
        b_s = QLabel(
            f"3-IN-1 · v{APP_VERSION}"
            if is_hybrid
            else (f"WECOM · v{APP_VERSION}" if is_wecom else "PURE TODO SYNC")
        )
        b_s.setObjectName("BrandSub")
        b_s.setStyleSheet("font-size: 10px; font-weight: 700; letter-spacing: 0.6px;")
        b_col.addWidget(b_t)
        b_col.addWidget(b_s)
        brand_row.addLayout(b_col, 1)
        sb_lay.addWidget(self._brand)
        self._nav_captions = []
        self._nav_icons = {}
        self._campus_buttons = {}
        self._campus_section = ""
        from .campus.desktop import NAVIGATION
        self._view_buttons = {}
        for key, (text, _) in NAVIGATION.items():
            button = QPushButton(text)
            button.setProperty("nav", True)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            self._nav_icons[button] = campus_theme.nav_icon(key)
            if key in ("today", "tasks"):
                button.clicked.connect(lambda checked=False, k=key: self.select_view("todo" if k=="tasks" else k))
                self._view_buttons[key] = button
            else:
                button.clicked.connect(lambda checked=False, k=key: self.show_campus(k))
                self._campus_buttons[key] = button
            if key != "sources":
                sb_lay.addWidget(button)
                continue
            settings = QHBoxLayout()
            settings.setSpacing(2)
            settings.addWidget(button, 1)
            options = QPushButton("工具")
            options.setObjectName("DesktopTools")
            options.setFixedWidth(60)
            options.setAccessibleName("桌面设置与工具")
            options.setToolTip("同步与 AI 配置、导入课程、浏览器打开")
            options.setCursor(Qt.CursorShape.PointingHandCursor)
            self._desktop_menu = QMenu(options)
            label = "三端同步与 AI" if is_hybrid else ("企微同步与 AI" if is_wecom else "微信同步与 AI")
            self._desktop_menu.addAction(f"系统、更新与数据 · {label}", self._show_settings)
            self._desktop_menu.addAction("导入课程 JSON", self.import_course)
            self._desktop_menu.addAction("浏览器打开", self.web_workbench)
            options.setMenu(self._desktop_menu)
            settings.addWidget(options)
            sb_lay.addLayout(settings)
            self._nav_btns = [self._view_buttons["tasks"], options]
        sb_lay.addStretch(1)

        theme_card = QFrame()
        theme_card.setObjectName("ThemeCard")
        t_lay = QVBoxLayout(theme_card)
        t_lay.setContentsMargins(10, 8, 10, 8)
        t_lay.setSpacing(6)
        self._theme_combo = QComboBox()
        for tid, tlabel in THEME_OPTIONS:
            self._theme_combo.addItem(tlabel, tid)
        t_idx = self._theme_combo.findData(self._theme_id)
        if t_idx >= 0:
            self._theme_combo.setCurrentIndex(t_idx)
        self._theme_combo.setCursor(Qt.CursorShape.PointingHandCursor)
        self._theme_combo.currentIndexChanged.connect(self._on_theme_combo_changed)
        t_lay.addWidget(self._theme_combo)
        sb_lay.addWidget(theme_card)

        logs = self.store.list_sync_logs(limit=1)
        self._sync_stamp = QLabel("尚无同步记录")
        self._sync_stamp.setObjectName("MutedLabel")
        self._sync_stamp.setAlignment(Qt.AlignmentFlag.AlignCenter)
        if logs:
            label = {"error": "同步异常", "partial": "部分同步"}.get(logs[0].status, "上次同步")
            self._sync_stamp.setText(f"{label} {logs[0].synced_at[5:16]}")
        sb_lay.addWidget(self._sync_stamp)
        self._side_sync_btn = QPushButton(
            "立即三端同步" if is_hybrid else ("立即同步企微" if is_wecom else "立即同步微信")
        )
        self._side_sync_btn.setProperty("primary", True)
        self._side_sync_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._side_sync_btn.setToolTip(
            "立即同步本地微信 + QQ + 企业微信最新消息并提取待办"
            if is_hybrid
            else (
                "立即同步企业微信只读源并提取待办"
                if is_wecom
                else "立即读取本地最新微信消息并提取待办"
            )
        )
        self._side_sync_btn.clicked.connect(self.request_patrol.emit)
        sb_lay.addWidget(self._side_sync_btn)

        to_float_btn = QPushButton("切到置顶悬浮窗")
        to_float_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        to_float_btn.clicked.connect(self.switch_to_floating.emit)
        sb_lay.addWidget(to_float_btn)

        to_pill_btn = QPushButton("● 缩成边缘悬浮球")
        to_pill_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        to_pill_btn.clicked.connect(self.switch_to_pill.emit)
        sb_lay.addWidget(to_pill_btn)

        main_lay.addWidget(sidebar)

        # Right Container: Subtle Top Update Banner (hidden by default) + Stacked Pages
        right_col = QVBoxLayout()
        right_col.setContentsMargins(0, 0, 0, 0)
        right_col.setSpacing(0)

        self._update_banner = QFrame()
        self._update_banner.setObjectName("UpdateBanner")
        ub_lay = QHBoxLayout(self._update_banner)
        ub_lay.setContentsMargins(20, 7, 14, 7)
        ub_lay.setSpacing(10)
        self._update_banner_lbl = QLabel("")
        self._update_banner_lbl.setObjectName("UpdateBannerText")
        ub_lay.addWidget(self._update_banner_lbl, 1)
        self._update_banner_btn = QPushButton("点此一键更新")
        self._update_banner_btn.setProperty("primary", True)
        self._update_banner_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._update_banner_btn.clicked.connect(self._on_update_banner_clicked)
        ub_lay.addWidget(self._update_banner_btn)
        self._update_banner_close_btn = QPushButton("×")
        self._update_banner_close_btn.setProperty("danger", True)
        self._update_banner_close_btn.setFixedSize(24, 24)
        self._update_banner_close_btn.setToolTip("暂不提示")
        self._update_banner_close_btn.clicked.connect(self._update_banner.hide)
        ub_lay.addWidget(self._update_banner_close_btn)
        self._update_banner.setVisible(False)
        right_col.addWidget(self._update_banner)

        # Right Stacked Pages (Tab 0: Daily To-Dos, Tab 1: Dual-Source Sync & AI Settings)
        self._stack = QStackedWidget()
        self._stack.addWidget(self._build_todo_page())
        self._stack.addWidget(self._build_ai_page())
        self._stack.setCurrentIndex(0)
        right_col.addWidget(self._stack, 1)
        main_lay.addLayout(right_col, 1)
        self.setStyleSheet(build_theme_qss(self._theme_id))
        self._apply_theme_widgets(self._theme_id)
        self._load_hybrid_cfg(force=True)
        self._maybe_schedule_startup_update_check()

    def current_theme(self) -> str:
        return self._theme_id

    def _on_theme_combo_changed(self, _idx: int = -1) -> None:
        tid = str(self._theme_combo.currentData() or "obsidian").strip().lower()
        self.set_theme(tid)

    def _apply_theme_widgets(self, theme_id: str) -> None:
        is_light = _is_light_theme(theme_id)
        campus = theme_id == "tju"
        self._campus_header.setVisible(campus)
        self._brand.setVisible(not campus)
        self._heading_date.setVisible(campus)
        self._main_patrol_btn.setVisible(False)
        self._m_source_hint.setVisible(not campus)
        self._heading.setText(self._original_heading)
        self.setWindowIcon(make_app_icon(campus=campus))
        for caption in self._nav_captions:
            caption.setVisible(campus)
        for button, icon in self._nav_icons.items():
            button.setIcon(icon if campus else QIcon())
        if hasattr(self, "_main_ring"):
            self._main_ring.set_theme(theme_id)
        if hasattr(self, "_kpi_todo_val"):
            self._kpi_todo_val.setStyleSheet(
                f"color: {'#014c83' if campus else '#0284c7' if is_light else '#38bdf8'}; font-size: 26px; font-weight: 800; background: transparent;"
            )
        if hasattr(self, "_kpi_high_val"):
            self._kpi_high_val.setStyleSheet(
                f"color: {'#ac3731' if campus else '#e11d48' if is_light else '#fb7185'}; font-size: 26px; font-weight: 800; background: transparent;"
            )
        if hasattr(self, "_kpi_done_val"):
            self._kpi_done_val.setStyleSheet(
                f"color: {'#3371a4' if campus else '#059669' if is_light else '#34d399'}; font-size: 26px; font-weight: 800; background: transparent;"
            )
        if hasattr(self, "_cfg_privacy_lbl"):
            self._apply_privacy_banner_style(self._selected_backend())

    def _apply_privacy_banner_style(self, backend_code: str) -> None:
        is_light = _is_light_theme(self._theme_id)
        code = str(backend_code or "").strip().lower()
        if code == "swarm":
            fg = "#475569" if is_light else "#cbd5e1"
            bg = "rgba(100,116,139,22)" if is_light else "rgba(100,116,139,30)"
            bd = "rgba(100,116,139,85)" if is_light else "rgba(148,163,184,70)"
            self._cfg_privacy_lbl.setStyleSheet(
                f"background: {bg}; border: 1px solid {bd}; border-radius: 8px; padding: 8px 12px; color: {fg}; font-size: 12px;"
            )
        elif code in ("rules", "ollama", "local_openai"):
            fg = "#047857" if is_light else "#6ee7b7"
            bg = "rgba(16,185,129,22)" if is_light else "rgba(16,185,129,28)"
            bd = "rgba(5,150,105,110)" if is_light else "rgba(52,211,153,100)"
            self._cfg_privacy_lbl.setStyleSheet(
                f"background: {bg}; border: 1px solid {bd}; border-radius: 8px; padding: 8px 12px; color: {fg}; font-size: 12px; font-weight: 600;"
            )
        else:
            fg = "#0369a1" if is_light else "#7dd3fc"
            bg = "rgba(2,132,199,18)" if is_light else "rgba(56,189,248,24)"
            bd = "rgba(2,132,199,95)" if is_light else "rgba(56,189,248,95)"
            self._cfg_privacy_lbl.setStyleSheet(
                f"background: {bg}; border: 1px solid {bd}; border-radius: 8px; padding: 8px 12px; color: {fg}; font-size: 12px; font-weight: 600;"
            )

    def set_theme(self, theme_id: str, *, persist: bool = True) -> None:
        tid = _normalize_theme_id(theme_id, default=_default_theme_for_app_mode(self._app_mode))
        self._theme_id = tid
        idx = self._theme_combo.findData(tid)
        if idx >= 0 and self._theme_combo.currentIndex() != idx:
            self._theme_combo.blockSignals(True)
            self._theme_combo.setCurrentIndex(idx)
            self._theme_combo.blockSignals(False)
        qss = build_theme_qss(tid)
        self.setStyleSheet(qss)
        self._apply_theme_widgets(tid)
        if persist:
            state = load_widget_ui_state(self._state_path)
            state["theme"] = tid
            save_widget_ui_state(state, self._state_path)
        self.refresh_view()
        self.theme_changed.emit(tid)

    def select_view(self,key):
        if self._theme_id=="tju" and key in ("today","inbox","archive","todo"):
            self.show_campus("tasks" if key=="todo" else key)
            return
        self._switch_tab(0)
        self._set_filter(key)

    def show_campus(self, key):
        from .campus.desktop import show
        return show(self, key)

    def import_course(self):
        from PySide6.QtWidgets import QMessageBox
        from .course import read_export
        path,_ = QFileDialog.getOpenFileName(self,"选择课程工作台 v1 导出","","JSON (*.json)")
        if path:
            try:
                counts = read_export(path,self.store.service)
                self.data_changed.emit()
                self.refresh_view()
                QMessageBox.information(self,"课程同步",f"新增 {counts['added']}，更新 {counts['updated']}，待核对 {counts['review']}")
            except Exception as exc:
                QMessageBox.warning(self,"课程同步失败",str(exc))

    def web_workbench(self):
        from .workbench_cli import open_web
        open_web(self.store)

    def _build_todo_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(24, 16, 24, 14)
        lay.setSpacing(11)

        # Top header
        is_hybrid = self._app_mode == "hybrid"
        is_wecom = self._app_mode == "wecom"
        top = QHBoxLayout()
        h_lbl = QLabel(
            "微信 + QQ + 企微 待办中心"
            if is_hybrid
            else ("企业微信待办同步中心" if is_wecom else "微信待办同步中心")
        )
        h_lbl.setObjectName("PageHeading")
        h_lbl.setStyleSheet("font-size: 21px; font-weight: 800;")
        self._heading = h_lbl
        self._original_heading = h_lbl.text()
        top.addWidget(h_lbl)
        self._heading_date = QLabel()
        self._heading_date.setObjectName("CampusDate")
        top.addSpacing(10)
        top.addWidget(self._heading_date)
        top.addStretch(1)

        reminders = QPushButton("提醒中心")
        reminders.clicked.connect(lambda: self.show_campus("reminders"))
        top.addWidget(reminders)

        self._main_wecom_paste_btn = QPushButton("粘贴消息或本人清单")
        self._main_wecom_paste_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._main_wecom_paste_btn.setToolTip("选择来源并粘贴消息，勾选本人清单可在本地逐条生成任务")
        self._main_wecom_paste_btn.clicked.connect(self._open_wecom_paste_dialog)
        top.addWidget(self._main_wecom_paste_btn)

        self._main_patrol_btn = QPushButton(
            "立即三端同步" if is_hybrid else ("立即同步企微" if is_wecom else "立即同步微信")
        )
        self._main_patrol_btn.setProperty("primary", True)
        self._main_patrol_btn.clicked.connect(self.request_patrol.emit)
        top.addWidget(self._main_patrol_btn)

        self._main_rescan_btn = QPushButton("补扫 3h")
        self._main_rescan_btn.setToolTip("重新扫描最近 3 小时聊天消息（自动去重，补抓漏掉的约定）")
        self._main_rescan_btn.clicked.connect(self.request_rescan.emit)
        top.addWidget(self._main_rescan_btn)

        clear_btn = QPushButton("清理已完成")
        clear_btn.clicked.connect(self._clear_done)
        top.addWidget(clear_btn)
        lay.addLayout(top)

        self._campus_info = QWidget()
        info_row = QHBoxLayout(self._campus_info)
        info_row.setContentsMargins(0, 0, 0, 0)
        info_row.setSpacing(12)
        self._shortcuts = []
        for name, section in (("NextLesson","schedule"),("NextExam","exams")):
            b = QPushButton()
            b.setObjectName(name)
            b.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _=False, key=section: self.show_campus(key))
            info_row.addWidget(b,1)
            self._shortcuts.append(b)
        lay.addWidget(self._campus_info)

        # KPI Cards
        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(12)
        self._kpi_todo_val = self._add_kpi(kpi_row, "待办事项", "0", "#38bdf8")
        self._kpi_high_val = self._add_kpi(kpi_row, "高优紧急", "0", "#fb7185")
        self._kpi_done_val = self._add_kpi(kpi_row, "已完成", "0", "#34d399")

        ring_card = QFrame()
        ring_card.setObjectName("KpiCard")
        rl = QHBoxLayout(ring_card)
        rl.setContentsMargins(16, 12, 16, 12)
        self._main_ring = ProgressRingWidget(50)
        rl.addWidget(self._main_ring)
        r_txt = QVBoxLayout()
        rl1 = QLabel("完成进度")
        rl1.setObjectName("MutedLabel")
        rl1.setStyleSheet("font-size: 12px;")
        self._kpi_ratio_lbl = QLabel("0 / 0")
        self._kpi_ratio_lbl.setObjectName("KpiRatio")
        self._kpi_ratio_lbl.setStyleSheet("font-size: 18px; font-weight: 800;")
        r_txt.addWidget(rl1)
        r_txt.addWidget(self._kpi_ratio_lbl)
        rl.addLayout(r_txt, 1)
        kpi_row.addWidget(ring_card, 1)
        lay.addLayout(kpi_row)

        # Quick add bar
        add_card = QFrame()
        add_card.setObjectName("PanelCard")
        al = QHBoxLayout(add_card)
        al.setContentsMargins(12, 10, 12, 10)
        al.setSpacing(8)
        self._m_title = QLineEdit()
        self._m_title.setPlaceholderText("输入新待办标题，回车添加并与置顶悬浮窗实时同步...")
        self._m_title.returnPressed.connect(self._add_task)
        al.addWidget(self._m_title, 3)

        self._m_deadline = QLineEdit()
        self._m_deadline.setPlaceholderText("截止时间（可选）")
        al.addWidget(self._m_deadline, 1)

        self._m_prio = QComboBox()
        self._m_prio.addItems(["普通", "高优", "低优"])
        al.addWidget(self._m_prio)

        add_btn = QPushButton("+ 添加待办")
        add_btn.setProperty("primary", True)
        add_btn.clicked.connect(self._add_task)
        al.addWidget(add_btn)
        lay.addWidget(add_card)

        # Filter + Search
        bar = QHBoxLayout()
        bar.setSpacing(8)
        self._m_filter_btns: dict[str, QPushButton] = {}
        for k, label in (("todo", "待办"), ("high", "高优"), ("all", "全部"), ("done", "已完成"),
                         ("inbox", "待确认"), ("archive", "归档")):
            b = QPushButton(label)
            b.setProperty("chip", True)
            b.setProperty("active", k == self._filter)
            b.clicked.connect(lambda _=False, key=k: self._set_filter(key))
            self._m_filter_btns[k] = b
            bar.addWidget(b)
        bar.addStretch(1)
        self._m_sort = QComboBox()
        self._m_sort.addItems(["按时间排序", "按优先级排序"])
        self._m_sort.setFixedWidth(132)
        self._m_sort.currentIndexChanged.connect(self._on_sort_changed)
        bar.addWidget(self._m_sort)

        self._m_search = QLineEdit()
        self._m_search.setPlaceholderText("搜索待办关键词或群名...")
        self._m_search.setFixedWidth(210)
        self._search_timer=QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.timeout.connect(lambda: self.refresh_view() if self.store.db_path.exists() else None)
        self._m_search.textChanged.connect(lambda _: self._search_timer.start(100))
        bar.addWidget(self._m_search)
        lay.addLayout(bar)

        # Source Platform Filter Bar (`全部 (N)` | `微信 (N)` | `QQ (N)` | `手动 (N)`)
        plat_bar = QHBoxLayout()
        plat_bar.setContentsMargins(0, 0, 0, 0)
        plat_bar.setSpacing(7)
        plat_lbl = QLabel("来源筛选：")
        plat_lbl.setObjectName("MutedLabel")
        plat_lbl.setStyleSheet("font-size: 12px; font-weight: 700;")
        plat_bar.addWidget(plat_lbl)
        self._build_platform_buttons(plat_bar)
        self._m_platform_btns = self._platform_btns
        self._m_source_hint = QLabel(
            "微信 + QQ + 企微 三端统一聚合 · 独立容错"
            if self._app_mode == "hybrid"
            else ("企业微信只读待办视图（支持粘贴提纯）" if self._app_mode == "wecom" else "本地微信待办单源视图")
        )
        self._m_source_hint.setObjectName("MutedLabel")
        self._m_source_hint.setStyleSheet("font-size: 11.5px;")
        plat_bar.addWidget(self._m_source_hint)
        lay.addLayout(plat_bar)

        cat_bar = QHBoxLayout()
        cat_bar.setContentsMargins(0, 0, 0, 0)
        cat_bar.setSpacing(7)
        cat_lbl = QLabel("分类筛选：")
        cat_lbl.setObjectName("MutedLabel")
        cat_lbl.setStyleSheet("font-size: 12px; font-weight: 700;")
        cat_bar.addWidget(cat_lbl)
        self._category_filter = QComboBox()
        self._category_filter.setMinimumWidth(180)
        self._category_filter.setMaximumWidth(260)
        self._category_filter.addItem("全部分类", "")
        self._category_filter.currentIndexChanged.connect(lambda _=False: self.refresh_view())
        cat_bar.addWidget(self._category_filter)
        self._category_manage_btn = QPushButton("管理分类")
        self._category_manage_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._category_manage_btn.clicked.connect(lambda: show_category_manager(self))
        cat_bar.addWidget(self._category_manage_btn)
        cat_bar.addStretch(1)
        lay.addLayout(cat_bar)

        # Scroll list
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll = scroll
        self._m_list_host = QWidget()
        self._m_list_host.setMinimumWidth(0)
        self._m_list_host.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self._m_list_host.setObjectName("TaskListHost")
        self._m_list_host.setStyleSheet("QWidget#TaskListHost { background: transparent; }")
        self._m_list_lay = QVBoxLayout(self._m_list_host)
        self._m_list_lay.setContentsMargins(0, 2, 6, 8)
        self._m_list_lay.setSpacing(9)
        self._m_list_lay.addStretch(1)
        scroll.setWidget(self._m_list_host)
        lay.addWidget(scroll, 1)
        return page

    def _add_kpi(self, parent_lay: QHBoxLayout, label: str, val: str, color: str) -> QLabel:
        card = QFrame()
        card.setObjectName("KpiCard")
        if label == "高优紧急":
            card.setProperty("type","high")
        cl = QVBoxLayout(card)
        cl.setContentsMargins(16, 12, 16, 12)
        cl.setSpacing(4)
        l1 = QLabel(label)
        l1.setObjectName("MutedLabel")
        l1.setStyleSheet("font-size: 12px;")
        l2 = QLabel(val)
        l2.setStyleSheet(f"color: {color}; font-size: 26px; font-weight: 800; background: transparent;")
        cl.addWidget(l1)
        cl.addWidget(l2)
        parent_lay.addWidget(card, 1)
        return l2

    def _show_settings(self):
        self._refresh_autostart()
        self._switch_tab(1)
        self._ai_page_scroll.verticalScrollBar().setValue(0)

    def _build_ai_page(self) -> QWidget:
        is_hybrid = self._app_mode == "hybrid"
        is_wecom = self._app_mode == "wecom"
        page_scroll = QScrollArea()
        page_scroll.setWidgetResizable(True)
        page_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        page = QWidget()
        page.setObjectName("SyncPage")
        page.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        page.setStyleSheet("QWidget#SyncPage { background: transparent; }")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(24, 18, 24, 20)
        lay.setSpacing(12)

        h = QLabel(
            "三端同步与 AI 模型配置"
            if is_hybrid
            else ("企业微信同步与 AI 模型配置" if is_wecom else "微信同步 & AI 模型配置")
        )
        h.setObjectName("PageHeading")
        h.setStyleSheet("font-size: 20px; font-weight: 800;")
        lay.addWidget(h)
        sub_h = QLabel(
            "微信 4.x + QQNT + 企业微信 三端本地只读同步 · 自由切换 Ollama / LM Studio / DeepSeek / OpenAI 兼容 API · 内置 GitHub 安全更新"
            if is_hybrid
            else (
                "企业微信回调网关 / 导出目录 / 本地只读 / 零权限粘贴提纯 · 自由切换本地模型或云端 API"
                if is_wecom
                else "本地微信只读解码 · 自由切换本地模型 (Ollama / LM Studio) 与 DeepSeek / OpenAI 兼容 API"
            )
        )
        sub_h.setObjectName("MutedLabel")
        sub_h.setStyleSheet("font-size: 12px;")
        sub_h.setWordWrap(True)
        lay.addWidget(sub_h)

        self._updater_card = self._build_updater_card()
        self._updater_card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        lay.addWidget(self._updater_card)

        cfg_card = QFrame()
        cfg_card.setObjectName("PanelCard")
        cfg_card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        cl = QVBoxLayout(cfg_card)
        cl.setContentsMargins(16, 14, 16, 14)
        cl.setSpacing(10)

        ai_sec = QLabel("1. 模型连接与自动巡检")
        ai_sec.setObjectName("BrandTitle")
        ai_sec.setStyleSheet("font-size: 14px; font-weight: 800;")
        cl.addWidget(ai_sec)

        row1 = QHBoxLayout()
        row1.setSpacing(10)
        row1.addWidget(QLabel("推理引擎："))
        self._cfg_backend = QComboBox()
        for code, label in AI_BACKEND_OPTIONS:
            self._cfg_backend.addItem(label, code)
        self._cfg_backend.setMinimumWidth(260)
        self._cfg_backend.setMinimumHeight(34)
        self._cfg_backend.currentIndexChanged.connect(self._on_backend_changed)
        row1.addWidget(self._cfg_backend, 1)

        row1.addWidget(QLabel("巡检间隔(分)："))
        self._cfg_interval = QSpinBox()
        self._cfg_interval.setRange(5, 180)
        self._cfg_interval.setMinimumWidth(86)
        self._cfg_interval.setMinimumHeight(34)
        self._cfg_interval.valueChanged.connect(self._on_cfg_field_edited)
        row1.addWidget(self._cfg_interval)
        cl.addLayout(row1)

        self._cfg_privacy_lbl = QLabel("")
        self._cfg_privacy_lbl.setWordWrap(True)
        self._cfg_privacy_lbl.setMinimumHeight(36)
        self._cfg_privacy_lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        cl.addWidget(self._cfg_privacy_lbl)

        row_url = QHBoxLayout()
        row_url.setSpacing(8)
        url_lbl = QLabel("接口地址：")
        url_lbl.setFixedWidth(74)
        row_url.addWidget(url_lbl)
        self._cfg_base_url = QLineEdit()
        self._cfg_base_url.setMinimumHeight(34)
        self._cfg_base_url.setPlaceholderText("http://127.0.0.1:11434")
        self._cfg_base_url.textChanged.connect(self._on_endpoint_edited)
        row_url.addWidget(self._cfg_base_url, 1)
        cl.addLayout(row_url)

        row_model = QHBoxLayout()
        row_model.setSpacing(8)
        model_lbl = QLabel("模型名称：")
        model_lbl.setFixedWidth(74)
        row_model.addWidget(model_lbl)
        self._cfg_model = QComboBox()
        self._cfg_model.setMinimumHeight(34)
        self._cfg_model.setMinimumWidth(240)
        self._cfg_model.setEditable(False)
        self._cfg_model.setPlaceholderText("请点击「获取模型」")
        self._cfg_model.setToolTip("模型只能从服务商实际返回的模型列表中选择，不能手动填写")
        self._cfg_model.currentIndexChanged.connect(self._on_cfg_model_changed)
        row_model.addWidget(self._cfg_model, 1)

        self._fetch_models_btn = QPushButton("获取模型")
        self._fetch_models_btn.setMinimumHeight(34)
        self._fetch_models_btn.clicked.connect(self._start_fetch_models)
        row_model.addWidget(self._fetch_models_btn)
        cl.addLayout(row_model)

        row_key = QHBoxLayout()
        row_key.setSpacing(8)
        key_lbl = QLabel("API Key：")
        key_lbl.setFixedWidth(74)
        row_key.addWidget(key_lbl)
        self._cfg_api_key = QLineEdit()
        self._cfg_api_key.setMinimumHeight(34)
        self._cfg_api_key.setEchoMode(QLineEdit.EchoMode.Password)
        self._cfg_api_key.textChanged.connect(self._on_endpoint_edited)
        row_key.addWidget(self._cfg_api_key, 1)

        self._cfg_key_toggle_btn = QPushButton("显示")
        self._cfg_key_toggle_btn.setProperty("iconBtn", True)
        self._cfg_key_toggle_btn.setCheckable(True)
        self._cfg_key_toggle_btn.setToolTip("显示 / 隐藏 API Key")
        self._cfg_key_toggle_btn.setFixedWidth(48)
        self._cfg_key_toggle_btn.setMinimumHeight(34)
        self._cfg_key_toggle_btn.clicked.connect(self._toggle_api_key_visibility)
        row_key.addWidget(self._cfg_key_toggle_btn)
        cl.addLayout(row_key)
        self._cfg_target = QLabel()
        self._cfg_target.setWordWrap(True)
        self._cfg_target.setTextFormat(Qt.TextFormat.PlainText)
        cl.addWidget(self._cfg_target)
        self._cfg_base_url.textEdited.connect(self._clear_changed_key)

        row2 = QHBoxLayout()
        row2.setSpacing(8)
        self._cfg_msg = QLabel("提示：修改后点击保存立即生效，支持随时测试连接或立即同步微信待办。")
        self._cfg_msg.setTextFormat(Qt.TextFormat.PlainText)
        self._cfg_msg.setObjectName("MutedLabel")
        self._cfg_msg.setWordWrap(True)
        self._cfg_msg.setStyleSheet("font-size: 12px;")
        row2.addWidget(self._cfg_msg, 1)

        self._test_llm_btn = QPushButton("测试连接")
        self._test_llm_btn.setMinimumHeight(34)
        self._test_llm_btn.clicked.connect(self._start_test_llm)
        row2.addWidget(self._test_llm_btn)

        reset=QPushButton("放弃修改")
        reset.clicked.connect(lambda: self._load_worker_cfg(force=True))
        row2.addWidget(reset)
        save_btn = QPushButton("保存并启用")
        save_btn.setProperty("primary", True)
        save_btn.setMinimumHeight(34)
        save_btn.clicked.connect(self._save_worker_cfg)
        row2.addWidget(save_btn)

        self._ai_run_btn = QPushButton("立即同步一次")
        self._ai_run_btn.setMinimumHeight(34)
        self._ai_run_btn.clicked.connect(self._run_saved_patrol)
        row2.addWidget(self._ai_run_btn)
        cl.addLayout(row2)
        self._svc_status_lbl = QLabel("服务检测中...")
        self._svc_status_lbl.setObjectName("MutedLabel")
        self._svc_status_lbl.setWordWrap(True)
        self._svc_status_lbl.setStyleSheet("font-size: 12px;")
        cl.addWidget(self._svc_status_lbl)
        lay.addWidget(cfg_card)

        self._apply_backend_ui("rules", fill_fields=True)

        # 2. QQ Dual-Source Sync Configuration Card
        self._qq_card = self._build_qq_source_card()
        self._qq_card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        lay.addWidget(self._qq_card)

        log_h = QLabel("最近同步记录")
        log_h.setObjectName("SectionHeading")
        log_h.setStyleSheet("font-size: 13.5px; font-weight: 700;")
        lay.addWidget(log_h)

        self._logs_host = QWidget()
        self._logs_host.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self._logs_host.setStyleSheet("background: transparent;")
        self._logs_lay = QVBoxLayout(self._logs_host)
        self._logs_lay.setContentsMargins(0, 0, 0, 8)
        self._logs_lay.setSpacing(8)
        self._logs_lay.addStretch(1)
        lay.addWidget(self._logs_host)
        lay.addStretch(1)

        page_scroll.setWidget(page)
        self._ai_page_scroll = page_scroll
        return page_scroll

    def _build_qq_source_card(self) -> QFrame:
        card = QFrame()
        card.setObjectName("PanelCard")
        ql = QVBoxLayout(card)
        ql.setContentsMargins(16, 14, 16, 14)
        ql.setSpacing(9)

        hdr = QHBoxLayout()
        hdr.setSpacing(10)
        sec_lbl = QLabel("2. QQ & 企业微信多源同步配置（本地只读 · 独立容错）")
        sec_lbl.setObjectName("BrandTitle")
        sec_lbl.setStyleSheet("font-size: 14px; font-weight: 800;")
        hdr.addWidget(sec_lbl)
        hdr.addStretch(1)

        self._wechat_enabled_chk = QCheckBox("启用微信同步")
        self._wechat_enabled_chk.setChecked(True)
        self._wechat_enabled_chk.setCursor(Qt.CursorShape.PointingHandCursor)
        self._wechat_enabled_chk.stateChanged.connect(self._on_hybrid_field_edited)
        hdr.addWidget(self._wechat_enabled_chk)

        self._qq_enabled_chk = QCheckBox("启用 QQ 同步")
        self._qq_enabled_chk.setChecked(True)
        self._qq_enabled_chk.setCursor(Qt.CursorShape.PointingHandCursor)
        self._qq_enabled_chk.stateChanged.connect(self._on_hybrid_field_edited)
        hdr.addWidget(self._qq_enabled_chk)

        self._wecom_enabled_chk = QCheckBox("启用企微同步")
        self._wecom_enabled_chk.setChecked(True)
        self._wecom_enabled_chk.setCursor(Qt.CursorShape.PointingHandCursor)
        self._wecom_enabled_chk.stateChanged.connect(self._on_hybrid_field_edited)
        hdr.addWidget(self._wecom_enabled_chk)
        ql.addLayout(hdr)

        row_mode = QHBoxLayout()
        row_mode.setSpacing(8)
        m_lbl = QLabel("QQ 模式：")
        m_lbl.setFixedWidth(74)
        row_mode.addWidget(m_lbl)
        self._qq_mode_combo = QComboBox()
        self._qq_mode_combo.setMinimumHeight(34)
        for code, label in QQ_SOURCE_MODE_OPTIONS:
            self._qq_mode_combo.addItem(label, code)
        self._qq_mode_combo.currentIndexChanged.connect(self._on_hybrid_field_edited)
        row_mode.addWidget(self._qq_mode_combo, 1)

        self._qq_detect_btn = QPushButton("自动检测本机 QQ")
        self._qq_detect_btn.setMinimumHeight(34)
        self._qq_detect_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._qq_detect_btn.clicked.connect(self._on_detect_qq_dbs)
        row_mode.addWidget(self._qq_detect_btn)
        ql.addLayout(row_mode)

        row_db = QHBoxLayout()
        row_db.setSpacing(8)
        db_lbl = QLabel("QQ 数据库：")
        db_lbl.setFixedWidth(74)
        row_db.addWidget(db_lbl)
        self._qq_db_path = QLineEdit()
        self._qq_db_path.setMinimumHeight(34)
        self._qq_db_path.setPlaceholderText("自动探测或选择 QQNT nt_msg.db / nt_msg_plain.db")
        self._qq_db_path.textChanged.connect(self._on_hybrid_field_edited)
        row_db.addWidget(self._qq_db_path, 1)

        qq_browse_btn = QPushButton("浏览")
        qq_browse_btn.setMinimumHeight(34)
        qq_browse_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        qq_browse_btn.clicked.connect(self._on_browse_qq_db)
        row_db.addWidget(qq_browse_btn)
        ql.addLayout(row_db)

        row_key = QHBoxLayout()
        row_key.setSpacing(8)
        k_lbl = QLabel("DB Key：")
        k_lbl.setFixedWidth(74)
        row_key.addWidget(k_lbl)
        self._qq_db_key = QLineEdit()
        self._qq_db_key.setMinimumHeight(34)
        self._qq_db_key.setEchoMode(QLineEdit.EchoMode.Password)
        self._qq_db_key.setPlaceholderText("SQLCipher 密钥（明文 nt_msg_plain.db 可留空）")
        self._qq_db_key.textChanged.connect(self._on_hybrid_field_edited)
        row_key.addWidget(self._qq_db_key, 1)

        self._qq_key_toggle_btn = QPushButton("显示")
        self._qq_key_toggle_btn.setProperty("iconBtn", True)
        self._qq_key_toggle_btn.setCheckable(True)
        self._qq_key_toggle_btn.setFixedWidth(48)
        self._qq_key_toggle_btn.setMinimumHeight(34)
        self._qq_key_toggle_btn.clicked.connect(
            lambda: self._toggle_secret_field(self._qq_db_key, self._qq_key_toggle_btn)
        )
        row_key.addWidget(self._qq_key_toggle_btn)
        ql.addLayout(row_key)

        row_ob = QHBoxLayout()
        row_ob.setSpacing(8)
        ob_lbl = QLabel("OneBot：")
        ob_lbl.setFixedWidth(74)
        row_ob.addWidget(ob_lbl)
        self._qq_onebot_url = QLineEdit()
        self._qq_onebot_url.setMinimumHeight(34)
        self._qq_onebot_url.setPlaceholderText("http://127.0.0.1:3000")
        self._qq_onebot_url.textChanged.connect(self._on_hybrid_field_edited)
        row_ob.addWidget(self._qq_onebot_url, 2)

        self._qq_onebot_token = QLineEdit()
        self._qq_onebot_token.setMinimumHeight(34)
        self._qq_onebot_token.setEchoMode(QLineEdit.EchoMode.Password)
        self._qq_onebot_token.setPlaceholderText("OneBot Token（可选）")
        self._qq_onebot_token.textChanged.connect(self._on_hybrid_field_edited)
        row_ob.addWidget(self._qq_onebot_token, 1)

        self._qq_tok_toggle_btn = QPushButton("显示")
        self._qq_tok_toggle_btn.setProperty("iconBtn", True)
        self._qq_tok_toggle_btn.setCheckable(True)
        self._qq_tok_toggle_btn.setFixedWidth(48)
        self._qq_tok_toggle_btn.setMinimumHeight(34)
        self._qq_tok_toggle_btn.clicked.connect(
            lambda: self._toggle_secret_field(self._qq_onebot_token, self._qq_tok_toggle_btn)
        )
        row_ob.addWidget(self._qq_tok_toggle_btn)
        ql.addLayout(row_ob)

        row_act = QHBoxLayout()
        row_act.setSpacing(8)
        self._qq_cfg_msg = QLabel("提示：支持自动检测本机 QQNT 或配置本机 OneBot 只读接口，支持导入旧 QQ 待办库。")
        self._qq_cfg_msg.setObjectName("MutedLabel")
        self._qq_cfg_msg.setWordWrap(True)
        self._qq_cfg_msg.setStyleSheet("font-size: 12px;")
        row_act.addWidget(self._qq_cfg_msg, 1)

        self._qq_test_btn = QPushButton("测试 QQ 连接")
        self._qq_test_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._qq_test_btn.clicked.connect(self._start_test_qq_source)
        row_act.addWidget(self._qq_test_btn)

        self._qq_import_btn = QPushButton("导入旧 QQ 待办库")
        self._qq_import_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._qq_import_btn.clicked.connect(lambda: self.import_qq_store())
        row_act.addWidget(self._qq_import_btn)

        self._qq_save_btn = QPushButton("保存多源配置")
        self._qq_save_btn.setProperty("primary", True)
        self._qq_save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._qq_save_btn.clicked.connect(self._save_hybrid_cfg)
        row_act.addWidget(self._qq_save_btn)
        ql.addLayout(row_act)

        # WeCom (企业微信) read-only source controls
        wecom_div = QLabel("企业微信（WeCom）只读数据源配置：")
        wecom_div.setObjectName("SectionHeading")
        wecom_div.setStyleSheet("font-size: 12.5px; font-weight: 700; margin-top: 4px;")
        ql.addWidget(wecom_div)

        row_wc_mode = QHBoxLayout()
        row_wc_mode.setSpacing(8)
        wm_lbl = QLabel("企微模式：")
        wm_lbl.setFixedWidth(74)
        row_wc_mode.addWidget(wm_lbl)
        self._wecom_mode_combo = QComboBox()
        self._wecom_mode_combo.setMinimumHeight(34)
        for code, label in WECOM_SOURCE_MODE_OPTIONS:
            self._wecom_mode_combo.addItem(label, code)
        self._wecom_mode_combo.currentIndexChanged.connect(self._on_hybrid_field_edited)
        row_wc_mode.addWidget(self._wecom_mode_combo, 1)

        row_wc_mode.addWidget(QLabel("回调端口："))
        self._wecom_port_spin = QSpinBox()
        self._wecom_port_spin.setRange(1024, 65535)
        self._wecom_port_spin.setValue(18796)
        self._wecom_port_spin.setMinimumWidth(92)
        self._wecom_port_spin.setMinimumHeight(34)
        self._wecom_port_spin.valueChanged.connect(self._on_hybrid_field_edited)
        row_wc_mode.addWidget(self._wecom_port_spin)
        ql.addLayout(row_wc_mode)

        row_wc_drop = QHBoxLayout()
        row_wc_drop.setSpacing(8)
        wd_lbl = QLabel("导出目录：")
        wd_lbl.setFixedWidth(74)
        row_wc_drop.addWidget(wd_lbl)
        self._wecom_drop_dir = QLineEdit()
        self._wecom_drop_dir.setMinimumHeight(34)
        self._wecom_drop_dir.setPlaceholderText("留空使用默认 wecom_drop/（可拖入企微 .txt/.json/.jsonl 导出文件）")
        self._wecom_drop_dir.textChanged.connect(self._on_hybrid_field_edited)
        row_wc_drop.addWidget(self._wecom_drop_dir, 1)

        self._wecom_test_btn = QPushButton("检测企微源")
        self._wecom_test_btn.setMinimumHeight(34)
        self._wecom_test_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._wecom_test_btn.clicked.connect(self._start_test_wecom_source)
        row_wc_drop.addWidget(self._wecom_test_btn)

        self._wecom_cfg_paste_btn = QPushButton("粘贴消息提炼")
        self._wecom_cfg_paste_btn.setMinimumHeight(34)
        self._wecom_cfg_paste_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._wecom_cfg_paste_btn.clicked.connect(self._open_wecom_paste_dialog)
        row_wc_drop.addWidget(self._wecom_cfg_paste_btn)
        ql.addLayout(row_wc_drop)

        self._wecom_status_lbl = QLabel(
            "企微状态：支持官方回调网关 (127.0.0.1:18796)、wecom_drop/ 文件导入与零权限粘贴提纯。"
        )
        self._wecom_status_lbl.setObjectName("MutedLabel")
        self._wecom_status_lbl.setWordWrap(True)
        self._wecom_status_lbl.setStyleSheet("font-size: 12px;")
        ql.addWidget(self._wecom_status_lbl)
        return card

    def _build_updater_card(self) -> QFrame:
        card = QFrame()
        card.setObjectName("PanelCard")
        ul = QVBoxLayout(card)
        ul.setContentsMargins(16, 14, 16, 14)
        ul.setSpacing(8)

        mode = detect_install_mode(PROJECT_ROOT)
        installed = getattr(sys, "frozen", False)
        mode_zh = "Windows 安装版" if installed else ("Git 仓库模式" if mode == "git" else "ZIP 绿色包模式")

        top = QHBoxLayout()
        top.setSpacing(10)
        sec_lbl = QLabel("系统、更新与数据")
        sec_lbl.setObjectName("BrandTitle")
        sec_lbl.setStyleSheet("font-size: 14px; font-weight: 800;")
        top.addWidget(sec_lbl)

        self._upd_ver_lbl = QLabel(f"当前版本 v{APP_VERSION} · {mode_zh}")
        self._upd_ver_lbl.setObjectName("BrandSub")
        self._upd_ver_lbl.setStyleSheet("font-size: 12px; font-weight: 700;")
        top.addWidget(self._upd_ver_lbl)
        top.addStretch(1)

        self._upd_auto_chk = QCheckBox("启动时静默检查新版本")
        self._upd_auto_chk.setChecked(True)
        self._upd_auto_chk.setCursor(Qt.CursorShape.PointingHandCursor)
        self._upd_auto_chk.stateChanged.connect(self._on_hybrid_field_edited)
        top.addWidget(self._upd_auto_chk)
        ul.addLayout(top)

        self._upd_status_lbl = QLabel("点击「检查更新」获取 GitHub 最新版本；更新自动保护 .env、数据库与个人配置。")
        self._upd_status_lbl.setObjectName("MutedLabel")
        self._upd_status_lbl.setWordWrap(True)
        self._upd_status_lbl.setStyleSheet("font-size: 12px;")
        ul.addWidget(self._upd_status_lbl)

        self._upd_notes_lbl = QLabel("")
        self._upd_notes_lbl.setObjectName("LogBody")
        for label in (self._upd_status_lbl, self._upd_notes_lbl, self._update_banner_lbl):
            label.setTextFormat(Qt.TextFormat.PlainText)
        self._upd_notes_lbl.setWordWrap(True)
        self._upd_notes_lbl.setStyleSheet("font-size: 12px;")
        self._upd_notes_lbl.setVisible(False)
        ul.addWidget(self._upd_notes_lbl)

        act = QHBoxLayout()
        act.setSpacing(8)
        act.addStretch(1)

        self._upd_web_btn = QPushButton("GitHub 发布页")
        self._upd_web_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._upd_web_btn.clicked.connect(self._open_release_page)
        act.addWidget(self._upd_web_btn)

        self._upd_check_btn = QPushButton("检查更新")
        self._upd_check_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._upd_check_btn.clicked.connect(self.start_check_updates)
        act.addWidget(self._upd_check_btn)

        self._upd_apply_btn = QPushButton("一键安全更新")
        self._upd_apply_btn.setProperty("primary", True)
        self._upd_apply_btn.setEnabled(False)
        self._upd_apply_btn.setToolTip("发现新版本后可一键更新，自动备份旧代码并跳过 .env 与数据库")
        self._upd_apply_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._upd_apply_btn.clicked.connect(self.start_apply_update)
        act.addWidget(self._upd_apply_btn)
        if installed:
            self._upd_status_lbl.setText("检查更新后可下载并校验安装包。覆盖安装与卸载均保留个人数据。")
            self._upd_apply_btn.setText("下载并安装更新")
            self._upd_apply_btn.setToolTip("通过 SHA-256 校验并确认后退出工作台，启动新版安装程序")
            self._upd_apply_btn.hide()
        ul.addLayout(act)
        data = QHBoxLayout()
        location = QLabel(f"当前数据目录：{self.store.db_path.parent}")
        location.setTextFormat(Qt.TextFormat.PlainText)
        location.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        location.setWordWrap(True)
        ul.addWidget(location)
        self._autostart = QCheckBox("开机自动启动")
        self._refresh_autostart()
        self._autostart.clicked.connect(self._set_autostart)
        data.addWidget(self._autostart)
        data.addStretch()
        open_data = QPushButton("打开数据目录")
        open_data.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.store.db_path.parent))))
        data.addWidget(open_data)
        self._backup_btn = QPushButton("备份任务与材料")
        self._backup_btn.clicked.connect(self._backup_personal_data)
        self.backup_finished.connect(self._on_backup_finished)
        data.addWidget(self._backup_btn)
        ul.addLayout(data)
        actions = QHBoxLayout()
        self._migrate_btn = QPushButton("迁移数据目录…")
        self._restore_btn = QPushButton("从备份恢复…")
        self._migrate_btn.clicked.connect(lambda: self._change_storage(False))
        self._restore_btn.clicked.connect(lambda: self._change_storage(True))
        self.storage_finished.connect(self._on_storage_finished)
        diagnostics = QPushButton("导出脱敏诊断")
        diagnostics.clicked.connect(self._export_diagnostics)
        for button in (self._migrate_btn, self._restore_btn, diagnostics):
            actions.addWidget(button)
        ul.addLayout(actions)
        return card

    def _refresh_autostart(self):
        status = win_integration.get_autostart_status()
        self._autostart.setChecked(status["enabled"])
        self._autostart.setEnabled(status["supported"])
        self._autostart.setToolTip(status.get("error", "" if status["supported"] else "当前环境不支持自启"))

    def _set_autostart(self, enabled):
        result = win_integration.set_autostart(enabled)
        self._refresh_autostart()
        if not result["ok"]:
            QMessageBox.warning(self, "设置未保存", result.get("error", "请检查当前用户权限"))

    def _export_diagnostics(self):
        from .task_api import system_status
        from .json_files import write_json
        import sqlite3

        path, _ = QFileDialog.getSaveFileName(self, "导出脱敏诊断", "diagnostics.json", "JSON (*.json)")
        if path:
            try:
                write_json(Path(path), system_status(self.store, diagnostics=True))
            except (OSError, sqlite3.Error):
                QMessageBox.warning(self, "导出失败", "请检查数据状态和文件写入权限。")
            else:
                QMessageBox.information(self, "导出完成", "仅导出版本、状态与计数。")

    def _begin_maintenance(self):
        if self._maintenance:
            return False
        if self._patrol_busy or not self._backup_btn.isEnabled() or any(
            thread and thread.isRunning() for thread in (
                self._update_check_thread, self._update_apply_thread, self._llm_test_thread,
                self._llm_models_thread, self._qq_test_thread, self._wecom_test_thread,
            )
        ):
            QMessageBox.warning(self, "操作进行中", "请等待当前同步、备份或检查结束后重试。")
            return False
        self._maintenance = True
        self._ai_page_scroll.setEnabled(False)
        self._update_banner_btn.setEnabled(False)
        return True

    def _end_maintenance(self):
        self._maintenance = False
        self._ai_page_scroll.setEnabled(True)
        self._update_banner_btn.setEnabled(True)

    def _change_storage(self, restoring):
        from .recovery import migrate_storage, restore_from_backup

        action = "从备份恢复" if restoring else "迁移数据目录"
        backup = None
        if restoring:
            folder = QFileDialog.getExistingDirectory(self, "选择包含 backup.json 的备份目录")
            if not folder:
                return
            backup = Path(folder)
            if not (backup / "backup.json").is_file():
                QMessageBox.warning(self, action, "未找到 backup.json")
                return
        folder = QFileDialog.getExistingDirectory(self, "选择全新的空目录")
        if not folder:
            return
        target = Path(folder)
        install = Path(sys.executable).parent if getattr(sys, "frozen", False) else PROJECT_ROOT
        message = ("仅恢复已备份的任务和材料，需重新配置账号与模型。" if restoring else
                   "将复制任务、材料、登录状态与个人配置，请妥善保护目标目录。")
        if QMessageBox.question(self, action, f"{message}请先停止其他写入。完成后将退出工作台，旧目录保留。\n"
                                f"确认切换到 {target}？") != QMessageBox.StandardButton.Yes:
            return
        if not self._begin_maintenance():
            return
        source = self.store.db_path.parent
        self._upd_status_lbl.setText(f"正在{action}，请勿修改数据或退出…")

        def run():
            try:
                options = dict(pointer_path=storage_pointer_path(), install_dir=install)
                roots = resolve_storage_roots()
                roots["bridge"] = source
                if restoring:
                    restore_from_backup(backup, target, current_roots=roots, **options)
                else:
                    migrate_storage(roots, target, **options)
            except ValueError as exc:
                reason = str(exc)
            except OSError:
                reason = "请检查目标目录权限、可用空间和文件占用。"
            except Exception as exc:
                reason = f"操作异常（{type(exc).__name__}），请检查数据状态。"
            else:
                reason = ""
            self.storage_finished.emit(action, reason)

        QThreadPool.globalInstance().start(run)

    def _on_storage_finished(self, action, problem):
        if problem:
            self._end_maintenance()
            self._upd_status_lbl.setText(f"{action}未完成，原数据目录保留。")
            QMessageBox.warning(self, action, problem)
            return
        note = "旧目录已保留作冷备。请重新启动工作台使新目录生效。"
        if not os.getenv("BEIYANG_LAUNCHER_DEFAULTS") and any(os.getenv(k) for k, _ in ROOTS.values()):
            note += " 检测到自定义环境变量，请先取消目录覆盖设置。"
        QMessageBox.information(self, f"{action}完成", note)
        QApplication.quit()

    def _backup_personal_data(self) -> None:
        from PySide6.QtWidgets import QMessageBox
        from .recovery import backup

        folder = QFileDialog.getExistingDirectory(self, "选择个人备份位置（含任务原文，请妥善保管）")
        if not folder:
            return
        target = Path(folder).resolve() / datetime.now().strftime("北洋工作台备份-%Y%m%d-%H%M%S")
        if getattr(sys, "frozen", False) and target.is_relative_to(Path(sys.executable).resolve().parent):
            QMessageBox.warning(self, "无法备份", "请选择程序安装目录以外的位置。")
            return
        self._migrate_btn.setEnabled(False)
        self._restore_btn.setEnabled(False)
        self._backup_btn.setEnabled(False)
        self._backup_btn.setText("备份中…")
        source = self.store.db_path

        def copy_snapshot():
            import sqlite3

            try:
                backup(source, target)
            except ValueError as exc:
                reason = str(exc)
            except (OSError, sqlite3.Error, RuntimeError):
                reason = "请确认任务已停止，磁盘空间与目录权限正常。"
            else:
                reason = ""
            self.backup_finished.emit(target.name, reason)

        QThreadPool.globalInstance().start(copy_snapshot)

    def _on_backup_finished(self, name, problem):
        from PySide6.QtWidgets import QMessageBox

        self._migrate_btn.setEnabled(True)
        self._restore_btn.setEnabled(True)
        self._backup_btn.setEnabled(True)
        self._backup_btn.setText("备份任务与材料")
        if problem:
            QMessageBox.warning(self, "备份未完成", problem)
        else:
            QMessageBox.information(self, "备份完成", f"已保存到 {name}。请另行保管模型和登录配置。")

    def _get_worker_config_path(self) -> Path:
        return self._worker_config_path_override or WORKER_CONFIG_PATH

    def _selected_backend(self) -> str:
        data = self._cfg_backend.currentData()
        if isinstance(data, str) and data.strip():
            return data.strip().lower()
        txt = self._cfg_backend.currentText().strip().lower()
        return txt or "ollama"

    def _select_backend(self, code: str) -> None:
        target = str(code or "ollama").strip().lower()
        if target in ("disabled", "none"):
            target = "swarm"
        idx = self._cfg_backend.findData(target)
        if idx < 0:
            idx = self._cfg_backend.findText(target)
        if idx >= 0:
            self._cfg_backend.setCurrentIndex(idx)

    def _extract_provider_fields(self, cfg: dict[str, Any], backend: str) -> dict[str, str]:
        code = str(backend or "ollama").strip().lower()
        preset = LLM_PROVIDER_PRESETS.get(code)
        saved_backend = str(cfg.get("backend") or "ollama").strip().lower()
        active = profiles.active_profile(cfg)
        if code != active and code in cfg.get("model_profiles",{}):
            return profiles.unpack(cfg["model_profiles"][code])
        if code == "rules":
            return dict(base_url="", model="local-rules", api_key="")
        if code in ("gateway", "zhipu", "dashscope", "siliconflow"):
            if code == active and saved_backend == "openai_compatible":
                return dict(base_url=cfg.get("api_base_url",""),model=cfg.get("api_model",""),api_key=profiles.read_secret(cfg))
            return dict(base_url=preset["default_url"],model=preset["default_model"],api_key="")
        if code == "ollama":
            return {
                "base_url": str(cfg.get("ollama_url") or preset["default_url"]).strip(),
                "model": str(cfg.get("model") or preset["default_model"]).strip(),
                "api_key": "",
            }
        if code == "deepseek":
            raw_ds_url = normalize_deepseek_base_url(
                str(cfg.get("deepseek_url") or preset["default_url"]).strip())
            return {
                "base_url": raw_ds_url or str(preset["default_url"]),
                "model": str(cfg.get("deepseek_model") or preset["default_model"]).strip(),
                "api_key": profiles.read_secret(cfg, "deepseek_api_key"),
            }
        if code in ("local_openai", "openai_compatible"):
            use_saved = saved_backend == code and active == code
            return {
                "base_url": str((cfg.get("api_base_url") if use_saved else "") or preset["default_url"]).strip(),
                "model": str((cfg.get("api_model") if use_saved else "") or preset["default_model"]).strip(),
                "api_key": profiles.read_secret(cfg) if use_saved else "",
            }
        return {"base_url": "", "model": "", "api_key": ""}

    def _current_model(self) -> str:
        if self._cfg_model.currentIndex() < 0:
            return ""
        return str(self._cfg_model.currentData() or self._cfg_model.currentText() or "").strip()

    def _populate_model_picker(self, models: list[str], current_model: str = "") -> None:
        """Model choices come only from a successful provider model-list request."""
        seen: list[str] = []
        for value in models:
            val = str(value or "").strip()
            if val and val not in seen:
                seen.append(val)
        previous = self._cfg_syncing
        self._cfg_syncing = True
        try:
            self._cfg_model.clear()
            for value in seen:
                self._cfg_model.addItem(value, value)
            if seen:
                preferred = current_model if current_model in seen else seen[0]
                idx = self._cfg_model.findData(preferred)
                if idx >= 0:
                    self._cfg_model.setCurrentIndex(idx)
            else:
                self._cfg_model.setPlaceholderText("请点击「获取模型」")
        finally:
            self._cfg_syncing = previous

    def _apply_backend_ui(self, backend: str, *, fill_fields: bool = True) -> None:
        code = str(backend or "ollama").strip().lower()
        preset = LLM_PROVIDER_PRESETS.get(code)
        is_swarm = code in ("swarm", "disabled", "none")
        self._cfg_syncing = True
        try:
            self._cfg_base_url.setEnabled(not is_swarm and code != "rules")
            self._cfg_model.setEnabled(not is_swarm and code != "rules")
            self._fetch_models_btn.setEnabled(not is_swarm and code != "rules")
            self._test_llm_btn.setEnabled(not is_swarm)
            self._cfg_api_key.setEnabled(not is_swarm and code not in ("ollama", "rules"))
            self._cfg_key_toggle_btn.setEnabled(not is_swarm and code not in ("ollama", "rules"))

            if code == "rules":
                self._cfg_base_url.setPlaceholderText("无需服务地址")
                self._cfg_api_key.setPlaceholderText("无需 API Key")
                self._cfg_privacy_lbl.setText("🔒 " + preset["privacy_hint"])
                self._apply_privacy_banner_style(code)
                self._populate_model_picker(["local-rules"])
            elif is_swarm:
                self._cfg_base_url.setPlaceholderText("Swarm / 手动托管模式无需配置地址")
                self._cfg_model.setPlaceholderText("自动巡检已关闭")
                self._cfg_api_key.setPlaceholderText("无需 API Key")
                self._cfg_privacy_lbl.setText("🤖 自动巡检已关闭（Swarm / 手动模式，仅按需手动触发）")
                self._apply_privacy_banner_style("swarm")
                self._populate_model_picker([])
            else:
                self._cfg_base_url.setPlaceholderText(str(preset["default_url"]) or "填写服务商提供的 HTTP/HTTPS 接口地址")
                self._cfg_model.setPlaceholderText("请点击「获取模型」")
                key_ph = {
                    "ollama": "本地 Ollama 无需填写 API Key",
                    "deepseek": "输入 DeepSeek API Key（官方文档地址 https://api.deepseek.com）",
                    "local_openai": "本地部署一般留空即可（可选）",
                    "openai_compatible": "输入 API Key（仅官方地址可使用 OPENAI_API_KEY）",
                }.get(code, "输入 API Key")
                self._cfg_api_key.setPlaceholderText(key_ph)
                if code in ("ollama", "local_openai"):
                    self._cfg_privacy_lbl.setText(
                        f"🔒 纯本地解码 + 本地模型推理（断网可用 · 0 云端上传） · {preset['privacy_hint']}"
                    )
                else:
                    self._cfg_privacy_lbl.setText(
                        f"☁️ 本地解码聊天，仅向配置的 API 发送精简摘要 · {preset['privacy_hint']}"
                    )
                self._apply_privacy_banner_style(code)

            if fill_fields:
                draft = self._provider_drafts.get(code)
                if draft is None:
                    draft = (
                        {"base_url": "", "model": "", "api_key": ""}
                        if is_swarm
                        else {
                            "base_url": str(preset["default_url"]),
                            "model": "",
                            "api_key": "",
                        }
                    )
                self._cfg_base_url.setText(draft.get("base_url", ""))
                self._cfg_api_key.setText(draft.get("api_key", ""))
                models = self._provider_models.get(code) or []
                if is_swarm:
                    self._populate_model_picker([])
                    self._cfg_model.setPlaceholderText("自动巡检已关闭")
                elif code == "rules":
                    self._populate_model_picker(["local-rules"])
                elif models:
                    self._populate_model_picker(models, draft.get("model", ""))
                else:
                    self._populate_model_picker([])
                    saved_model = str(draft.get("model") or "").strip()
                    if saved_model:
                        self._cfg_model.setPlaceholderText(f"当前保存：{saved_model}；请点击「获取模型」重新验证")
            self._active_cfg_backend = code
            self._cfg_key_toggle_btn.setChecked(False)
            self._toggle_api_key_visibility()
        finally:
            self._cfg_syncing = False

    def _store_current_draft(self, code: str | None = None, *, keep_saved_model: bool = False) -> None:
        code = code or self._selected_backend()
        draft = dict(self._provider_drafts.get(code, {}))
        draft["base_url"] = self._cfg_base_url.text().strip()
        draft["api_key"] = self._cfg_api_key.text().strip()
        model = self._current_model()
        if model:
            draft["model"] = model
        elif not keep_saved_model:
            draft["model"] = ""
        self._provider_drafts[code] = draft

    def _on_cfg_model_changed(self, _index: int = -1) -> None:
        if self._cfg_syncing:
            return
        model = self._current_model()
        if model:
            self._store_current_draft(keep_saved_model=True)
            if not self._provider_drafts[self._selected_backend()].get("model"):
                self._provider_drafts[self._selected_backend()]["model"] = model
        self._cfg_dirty = True
        self._describe_profile()

    def _invalidate_models(self) -> None:
        code = self._selected_backend()
        self._provider_models.pop(code, None)
        self._cfg_syncing = True
        try:
            self._cfg_model.clear()
            self._cfg_model.setPlaceholderText("地址或密钥已变化，请重新点击「获取模型」")
        finally:
            self._cfg_syncing = False

    def _on_endpoint_edited(self, *_args: Any) -> None:
        if self._cfg_syncing:
            return
        code = self._selected_backend()
        self._invalidate_models()
        draft = dict(self._provider_drafts.get(code, {}))
        draft.update(base_url=self._cfg_base_url.text().strip(), api_key=self._cfg_api_key.text().strip(), model="")
        self._provider_drafts[code] = draft
        self._cfg_dirty = True
        self._describe_profile()

    def _clear_changed_key(self, *_args):
        if not self._cfg_syncing and self._cfg_api_key.text():
            self._cfg_api_key.clear()
            self._cfg_msg.setText("地址已修改，请重新填写该服务的密钥。")

    def _run_saved_patrol(self):
        if self._cfg_dirty:
            self._cfg_msg.setText("当前为草稿，请先保存并启用，或放弃修改后使用原配置同步。")
            return
        self.request_patrol.emit()

    def _describe_profile(self):
        code=self._selected_backend()
        url=self._cfg_base_url.text().strip()
        model=self._current_model()
        error=profiles.validate_profile(code,url,model)
        label="草稿 · 尚未启用" if self._cfg_dirty else "已保存"
        if code in profiles.PRESETS:
            label+="　|　"+(error or profiles.target(code,url))
        self._cfg_target.setText(label)
        if self._cfg_dirty:
            self._cfg_msg.setText(error or "测试仅发送示例请求。保存并启用后用于巡检。")
        return error

    def _ready_for_model(self, *, listing=False):
        error=self._describe_profile()
        code=self._selected_backend()
        if not error and code not in ("rules", "swarm", "disabled", "none") and not listing:
            model=self._current_model()
            if not model:
                error="请先点击「获取模型」，并从列表中选择模型（模型只能来自服务商实际返回的列表）。"
            elif model not in (self._provider_models.get(code) or []):
                error="模型必须来自「获取模型」返回的列表，请重新获取并选择。"
        if not error:
            settings=self._build_current_llm_settings()
            if settings.get("requires_api_key") and not settings.get("api_key"):
                error="请填写该服务的 API Key；若已保存密钥，请保留原密钥后再试。"
        if error:
            self._cfg_msg.setText(error)
        return not error

    def _on_cfg_field_edited(self, *_args: Any) -> None:
        if self._cfg_syncing:
            return
        self._store_current_draft(keep_saved_model=True)
        self._cfg_dirty = True
        self._describe_profile()

    def _on_backend_changed(self, _index: int = -1) -> None:
        if self._cfg_syncing:
            return
        old_code = self._active_cfg_backend
        if old_code:
            self._store_current_draft(old_code, keep_saved_model=True)
        new_code = self._selected_backend()
        self._apply_backend_ui(new_code, fill_fields=True)
        self._cfg_dirty = True
        self._describe_profile()

    def _toggle_api_key_visibility(self) -> None:
        show = self._cfg_key_toggle_btn.isChecked()
        self._cfg_api_key.setEchoMode(
            QLineEdit.EchoMode.Normal if show else QLineEdit.EchoMode.Password
        )
        self._cfg_key_toggle_btn.setText("隐藏" if show else "显示")

    def _load_worker_cfg(self, *, force: bool = False) -> dict[str, Any]:
        cfg = load_or_create_worker_config(config_path=self._get_worker_config_path())
        if self._cfg_loaded_once and self._cfg_dirty and not force:
            return cfg
        self._cfg_syncing = True
        try:
            if force:
                self._provider_models.clear()
            active = profiles.active_profile(cfg)
            for code in profiles.PRESETS:
                if force or code not in self._provider_drafts:
                    self._provider_drafts[code] = self._extract_provider_fields(cfg, code)
                    protected = (profiles.key_field(code) + "_protected" in cfg if code == active
                                 else "protected" in cfg.get("model_profiles", {}).get(code, {}))
                    self._unreadable_keys.discard(code)
                    if protected and not self._provider_drafts[code].get("api_key"):
                        self._unreadable_keys.add(code)
            backend_val = str(cfg.get("backend") or "ollama").strip().lower()
            if cfg.get("enabled") is False and backend_val not in ("swarm", "disabled", "none"):
                backend_val = "swarm"
            if backend_val in ("disabled", "none"):
                backend_val = "swarm"
            if active in profiles.PRESETS and profiles.runtime_backend(active)==backend_val:
                backend_val=active
            self._select_backend(backend_val)
            self._apply_backend_ui(backend_val, fill_fields=True)
            self._cfg_interval.setValue(int(cfg.get("interval_minutes", 60)))
            self._cfg_loaded_once = True
            self._cfg_dirty = False
            self._describe_profile()
            if force:
                self._cfg_msg.setText("已重新载入生效配置。")
        finally:
            self._cfg_syncing = False
        return cfg

    def _build_current_llm_settings(self) -> dict[str, Any]:
        backend = self._selected_backend()
        base_url = self._cfg_base_url.text().strip()
        model = self._current_model()
        api_key = self._cfg_api_key.text().strip()
        raw_cfg: dict[str, Any] = {"backend": profiles.runtime_backend(backend)}
        if backend == "ollama":
            raw_cfg["ollama_url"] = base_url
            raw_cfg["model"] = model
        elif backend == "deepseek":
            raw_cfg["deepseek_url"] = base_url
            raw_cfg["deepseek_model"] = model
            raw_cfg["deepseek_api_key"] = api_key
        else:
            raw_cfg["api_base_url"] = base_url
            raw_cfg["api_model"] = model
            raw_cfg["api_key"] = api_key
            raw_cfg["model"] = model
        settings = resolve_llm_settings(raw_cfg)
        if not api_key and backend in self._unreadable_keys:
            settings["api_key"] = ""
        return settings

    def _start_fetch_models(self) -> None:
        if self._llm_models_thread and self._llm_models_thread.isRunning():
            return
        if not self._ready_for_model(listing=True):
            return
        settings = self._build_current_llm_settings()
        self._fetch_models_btn.setEnabled(False)
        self._cfg_msg.setText(f"⏳ 正在从 {settings['base_url']} 获取可用模型列表...")
        self._llm_models_thread = LLMModelListWorkerThread(settings, parent=self)
        self._llm_models_thread.finished_result.connect(self._on_llm_models_finished)
        self._llm_models_thread.start()

    def _on_llm_models_finished(self, res: dict[str, Any]) -> None:
        code = self._selected_backend()
        self._fetch_models_btn.setEnabled(code not in ("rules", "swarm", "disabled", "none"))
        if self.sender() is not None and self.sender()._settings != self._build_current_llm_settings():
            return
        models = [str(m).strip() for m in (res.get("models") or []) if str(m).strip()]
        if res.get("ok") and models:
            self._provider_models[code] = models
            preferred = str(self._provider_drafts.get(code, {}).get("model") or "").strip()
            self._populate_model_picker(models, preferred)
            selected = self._current_model()
            self._provider_drafts.setdefault(code, {})["model"] = selected
            self._cfg_dirty = True
            self._describe_profile()
            if preferred and preferred not in models:
                self._cfg_msg.setText(
                    f"✅ 已获取到 {len(models)} 个可用模型；原模型「{preferred}」不在服务商列表中，"
                    f"已切换为「{selected}」。请核对后保存。"
                )
            else:
                self._cfg_msg.setText(
                    f"✅ 已获取到 {len(models)} 个可用模型，已选择「{selected}」。"
                    "模型只能从列表中选择，不能手动填写。"
                )
        else:
            self._provider_models.pop(code, None)
            self._cfg_syncing = True
            try:
                self._cfg_model.clear()
                self._cfg_model.setPlaceholderText("获取模型失败，请根据下方提示修正后重试")
            finally:
                self._cfg_syncing = False
            err = str(res.get("error") or "未返回可用模型").strip()
            self._cfg_msg.setText(
                f"⚠ 获取模型失败：{err} 已保存的配置未被修改；修正后请重新点击「获取模型」。"
            )

    def _start_test_llm(self) -> None:
        if self._llm_test_thread and self._llm_test_thread.isRunning():
            return
        if not self._ready_for_model():
            return
        settings = self._build_current_llm_settings()
        self._test_llm_btn.setEnabled(False)
        self._cfg_msg.setText(f"⏳ 正在测试连接 {settings['provider_label']} ({settings['model']})...")
        self._llm_test_thread = LLMConnectionTestWorkerThread(settings, parent=self)
        self._llm_test_thread.finished_result.connect(self._on_llm_test_finished)
        self._llm_test_thread.start()

    def _on_llm_test_finished(self, res: dict[str, Any]) -> None:
        self._test_llm_btn.setEnabled(self._selected_backend() not in ("swarm", "disabled", "none"))
        if self.sender() is not None and self.sender()._settings != self._build_current_llm_settings():
            return
        latency = int(res.get("latency_ms") or 0)
        msg = str(res.get("message") or "").strip()
        if res.get("ok"):
            self._cfg_msg.setText(f"✅ 连接成功（{latency}ms）{(' · ' + msg) if msg else ''}")
        else:
            self._cfg_msg.setText(
                f"❌ 连接失败：{msg or '请核对 API Key、接口地址，并重新点击「获取模型」选择可用模型。'}"
            )

    def _save_worker_cfg(self) -> None:
        backend = self._selected_backend()
        enabled = backend not in ("swarm", "disabled", "none")
        if enabled and not self._ready_for_model():
            return
        preset = LLM_PROVIDER_PRESETS.get(backend) or LLM_PROVIDER_PRESETS["ollama"]
        base_url = self._cfg_base_url.text().strip()
        model_in = self._current_model()
        api_key = self._cfg_api_key.text().strip()

        overrides: dict[str, Any] = {
            "active_profile": backend,
            "enabled": enabled,
            "backend": profiles.runtime_backend(backend),
            "interval_minutes": int(self._cfg_interval.value()),
        }
        url_val = base_url or str(preset["default_url"])
        if backend == "deepseek":
            url_val = normalize_deepseek_base_url(url_val)
        model_val = model_in or (str(preset["default_model"]) if backend == "rules" or not enabled else "")
        if backend == "ollama":
            overrides.update(ollama_url=url_val, model=model_val)
        elif backend == "deepseek":
            overrides.update(deepseek_url=url_val, deepseek_model=model_val, deepseek_api_key=api_key)
        elif enabled and backend != "rules":
            overrides.update(api_base_url=url_val, api_model=model_val, api_key=api_key)

        try:
            cfg = load_or_create_worker_config(config_path=self._get_worker_config_path(), overrides=overrides)
        except (ValueError, OSError):
            self._cfg_msg.setText("无法保存，请检查原配置、Windows 账户和密钥。原文件已保留。")
            return
        if enabled:
            self._provider_drafts[backend] = self._extract_provider_fields(cfg, backend)
        self._cfg_dirty = False
        self._describe_profile()
        self._cfg_loaded_once = True
        if is_local_patrol_disabled(cfg):
            self._cfg_msg.setText("✅ 已保存：已切换为手动同步模式（自动定时同步已关闭）。")
        else:
            eff = resolve_llm_settings(cfg)
            self._cfg_msg.setText(
                f"✅ 已保存：引擎={eff['provider_label']}，模型={eff['model']}，间隔={cfg['interval_minutes']} 分钟。"
            )
        self._refresh_service_status(cfg)
        self.worker_config_changed.emit()

    def _refresh_service_status(self, cfg: dict[str, Any] | None = None) -> None:
        active_cfg = cfg if isinstance(cfg, dict) else load_or_create_worker_config(config_path=self._get_worker_config_path())
        wechat = wechat_db_client.diagnose_wechat_connection(
            worker_wechat_url(active_cfg), active_cfg.get("wechat_cli_dir", ""), timeout=0.6, worker_cfg=active_cfg)
        self._svc_status_lbl.setToolTip(wechat["detail"] + " " + wechat["action_hint"])
        if is_local_patrol_disabled(active_cfg):
            patrol_status = "🤖 手动模式（自动同步已关闭）"
        else:
            eff = resolve_llm_settings(active_cfg)
            backend = eff["backend"]
            model_tag = eff["model"]
            qs = int(active_cfg.get("quiet_hours_start", 23))
            qe = int(active_cfg.get("quiet_hours_end", 6))
            if backend == "rules":
                engine_part = "内置规则 · 离线可用"
            elif backend == "ollama":
                state = test_llm_connection(eff, timeout_sec=0.6).get("engine_state")
                label = {"ready": "运行中", "model_missing": "模型缺失"}.get(state, "未启动")
                engine_part = f"本地 Ollama ({model_tag}) · {label}"
            elif backend == "deepseek":
                key_tag = "🔑已配置密钥" if eff.get("api_key") else "⚠未配置密钥"
                if model_tag in ("deepseek-chat", "deepseek-reasoner"):
                    engine_part = f"DeepSeek API ({model_tag}) · ⚠旧模型名，请在设置中重新获取模型"
                else:
                    engine_part = f"DeepSeek API ({model_tag}) · {key_tag}"
            elif backend == "local_openai":
                engine_part = f"本地 OpenAI ({model_tag})"
            else:
                key_tag = "🔑已配置密钥" if eff.get("api_key") else "⚠未配置密钥"
                engine_part = f"自定义 API ({model_tag}) · {key_tag}"
            patrol_status = f"{engine_part} · 静默 {qs:02d}:00–{qe:02d}:00"
        wc_port = int(self._wecom_port_spin.value()) if hasattr(self, "_wecom_port_spin") else 18796
        ok_wecom_cb = _check_local_http(f"http://127.0.0.1:{wc_port}/health", timeout=0.4)
        wechat_text = wechat["title"]
        if wechat.get("code") != "ready":
            short_hint = {
                "wechat_not_running": "请先登录 PC 微信 4.x 后重试",
                "decrypt_failed": "请确认微信已登录且数据目录属于当前账号",
                "account_unknown": "请在配置向导确认微信账号",
                "db_not_decrypted": "请选择明文快照或启用本机微信自动读取",
                "bundled_unavailable": "请重新安装只读组件或改用明文快照",
                "live_query_failed": "请修复安装或改用明文快照",
                "service_offline": "请启动本机只读服务或改用本机微信自动读取",
                "cli_not_found": "请配置本机微信自动读取或明文快照",
                "node_missing": "请重装应用或改用本机微信自动读取",
                "port_occupied": "请检查本机服务端口占用",
            }.get(str(wechat.get("code") or ""), str(wechat.get("action_hint") or ""))
            if short_hint:
                wechat_text = f"{wechat_text}（{short_hint}）"
        self._svc_status_lbl.setText(
            f"当前生效 · {wechat_text}   |   "
            f"企微回调({wc_port}) {'🟢在线' if ok_wecom_cb else '🟡按需/粘贴可用'}   |   {patrol_status}"
        )

    # ── QQ Dual-Source Config & Import Handlers ─────────────────────────────

    def _get_hybrid_config_path(self) -> Path:
        return self._hybrid_config_path_override or HYBRID_CONFIG_PATH

    @staticmethod
    def _toggle_secret_field(line_edit: QLineEdit, btn: QPushButton) -> None:
        show = btn.isChecked()
        line_edit.setEchoMode(QLineEdit.EchoMode.Normal if show else QLineEdit.EchoMode.Password)
        btn.setText("隐藏" if show else "显示")

    def _on_hybrid_field_edited(self, *_args: Any) -> None:
        if self._cfg_syncing:
            return
        self._hybrid_cfg_dirty = True

    def _load_hybrid_cfg(self, *, force: bool = False) -> dict[str, Any]:
        cfg = load_or_create_hybrid_config(config_path=self._get_hybrid_config_path())
        if self._hybrid_cfg_loaded_once and self._hybrid_cfg_dirty and not force:
            return cfg
        self._cfg_syncing = True
        try:
            self._wechat_enabled_chk.setChecked(bool(cfg.get("wechat_enabled", True)))
            self._qq_enabled_chk.setChecked(bool(cfg.get("qq_enabled", True)))
            self._wecom_enabled_chk.setChecked(bool(cfg.get("wecom_enabled", True)))
            mode = str(cfg.get("qq_source_mode") or "auto").strip().lower()
            idx = self._qq_mode_combo.findData(mode)
            if idx >= 0:
                self._qq_mode_combo.setCurrentIndex(idx)
            self._qq_db_path.setText(str(cfg.get("qq_db_path") or ""))
            self._qq_db_key.setText(str(cfg.get("qq_db_key") or ""))
            self._qq_onebot_url.setText(str(cfg.get("qq_onebot_url") or "http://127.0.0.1:3000"))
            self._qq_onebot_token.setText(str(cfg.get("qq_onebot_token") or ""))
            wc_mode = str(cfg.get("wecom_source_mode") or "auto").strip().lower()
            wc_idx = self._wecom_mode_combo.findData(wc_mode)
            if wc_idx >= 0:
                self._wecom_mode_combo.setCurrentIndex(wc_idx)
            self._wecom_port_spin.setValue(int(cfg.get("wecom_callback_port") or 18796))
            self._wecom_drop_dir.setText(str(cfg.get("wecom_drop_dir") or ""))
            self._upd_auto_chk.setChecked(bool(cfg.get("auto_check_updates", True)))
            self._hybrid_cfg_loaded_once = True
            self._hybrid_cfg_dirty = False
        finally:
            self._cfg_syncing = False
        return cfg

    def _collect_hybrid_cfg(self) -> dict[str, Any]:
        base = load_or_create_hybrid_config(config_path=self._get_hybrid_config_path())
        base.update(
            {
                "wechat_enabled": bool(self._wechat_enabled_chk.isChecked()),
                "qq_enabled": bool(self._qq_enabled_chk.isChecked()),
                "wecom_enabled": bool(self._wecom_enabled_chk.isChecked()),
                "qq_source_mode": str(self._qq_mode_combo.currentData() or "auto"),
                "qq_db_path": self._qq_db_path.text().strip(),
                "qq_db_key": self._qq_db_key.text().strip(),
                "qq_onebot_url": self._qq_onebot_url.text().strip() or "http://127.0.0.1:3000",
                "qq_onebot_token": self._qq_onebot_token.text().strip(),
                "wecom_source_mode": str(self._wecom_mode_combo.currentData() or "auto"),
                "wecom_callback_port": int(self._wecom_port_spin.value()),
                "wecom_drop_dir": self._wecom_drop_dir.text().strip(),
                "auto_check_updates": bool(self._upd_auto_chk.isChecked()),
            }
        )
        return base

    def _save_hybrid_cfg(self) -> dict[str, Any]:
        cfg = self._collect_hybrid_cfg()
        save_hybrid_config(cfg, config_path=self._get_hybrid_config_path())
        self._hybrid_cfg_dirty = False
        self._hybrid_cfg_loaded_once = True
        self._qq_cfg_msg.setText(
            f"已保存多源配置：微信={'开启' if cfg['wechat_enabled'] else '关闭'}，"
            f"QQ={'开启' if cfg['qq_enabled'] else '关闭'}（{cfg['qq_source_mode']}），"
            f"企微={'开启' if cfg['wecom_enabled'] else '关闭'}（{cfg['wecom_source_mode']}）。"
        )
        return cfg

    def _on_detect_qq_dbs(self) -> None:
        try:
            from qq_todo.config import detect_qq_nt_dbs

            found = detect_qq_nt_dbs()
        except Exception as exc:
            self._qq_cfg_msg.setText(f"自动检测失败：{exc}")
            return
        if not found:
            self._qq_cfg_msg.setText("未在默认 Documents\\Tencent Files 检测到 QQNT 数据库，可点击「浏览」手动选择。")
            return
        best = found[0]
        self._qq_db_path.setText(str(best.get("path") or ""))
        kind = "明文 SQLite" if best.get("is_plaintext") else "SQLCipher 加密"
        size_mb = float(best.get("size_bytes") or 0) / (1024 * 1024)
        self._qq_cfg_msg.setText(
            f"检测到 {len(found)} 个 QQNT 数据库，已填入 UIN {best.get('uin', '-')}（{kind} · {size_mb:.1f} MB）。"
        )

    def _on_browse_qq_db(self) -> None:
        cur = self._qq_db_path.text().strip()
        start_dir = str(Path(cur).parent) if cur else str(Path.home() / "Documents")
        path, _ = QFileDialog.getOpenFileName(
            self,
            "选择 QQNT 数据库文件 (nt_msg.db / nt_msg_plain.db)",
            start_dir,
            "SQLite Database (*.db);;All Files (*.*)",
        )
        if path:
            self._qq_db_path.setText(path)
            self._qq_cfg_msg.setText(f"已选择 QQ 数据库：{Path(path).name}")

    def _start_test_qq_source(self) -> None:
        if self._qq_test_thread and self._qq_test_thread.isRunning():
            return
        hcfg = self._collect_hybrid_cfg()
        self._qq_test_btn.setEnabled(False)
        self._qq_cfg_msg.setText(f"正在检测 QQ 数据源（模式={hcfg['qq_source_mode']}）...")
        self._qq_test_thread = QQSourceTestWorkerThread(hcfg, parent=self)
        self._qq_test_thread.finished_result.connect(self._on_qq_test_finished)
        self._qq_test_thread.start()

    def _on_qq_test_finished(self, res: dict[str, Any]) -> None:
        self._qq_test_btn.setEnabled(True)
        msg = str(res.get("message") or res.get("error") or "").strip()
        if res.get("ok"):
            self._qq_cfg_msg.setText(f"QQ 数据源连接正常：{msg or '只读校验通过'}")
        else:
            self._qq_cfg_msg.setText(f"QQ 数据源检测失败：{msg or '请检查数据库路径/密钥或 OneBot 服务'}")

    def _start_test_wecom_source(self) -> None:
        if self._wecom_test_thread and self._wecom_test_thread.isRunning():
            return
        hcfg = self._collect_hybrid_cfg()
        self._wecom_test_btn.setEnabled(False)
        self._wecom_status_lbl.setText(f"正在检测企业微信只读源（模式={hcfg['wecom_source_mode']}）...")
        self._wecom_test_thread = WeComSourceTestWorkerThread(hcfg, parent=self)
        self._wecom_test_thread.finished_result.connect(self._on_wecom_test_finished)
        self._wecom_test_thread.start()

    def _on_wecom_test_finished(self, res: dict[str, Any]) -> None:
        self._wecom_test_btn.setEnabled(True)
        msg = str(res.get("message") or res.get("error") or "").strip()
        if res.get("ok"):
            self._wecom_status_lbl.setText(f"企微数据源就绪：{msg or '只读校验通过'}")
        else:
            self._wecom_status_lbl.setText(f"企微数据源提示：{msg or '可直接粘贴企微消息提纯，或启动企微回调只读网关'}")

    def ingest_wecom_pasted_text(
        self,
        raw_text: str,
        *,
        chat_name: str = "企业微信消息",
        source_platform: str = "wecom",
        use_llm: bool = True,
    ) -> dict[str, Any]:
        wcfg = load_or_create_worker_config(config_path=self._get_worker_config_path())
        res = ingest_wecom_text(
            raw_text,
            store=self.store,
            chat_name=chat_name,
            source_platform=source_platform,
            worker_cfg=wcfg,
            use_llm=use_llm,
        )
        if hasattr(self, "_wecom_status_lbl") and res.get("summary"):
            self._wecom_status_lbl.setText(str(res["summary"]))
        if res.get("added_count"):
            self.data_changed.emit()
        return res

    def import_qq_store(self, qq_db_path: Path | None = None) -> int:
        target: Path | None = Path(qq_db_path) if qq_db_path is not None else None
        if target is None:
            default_qq = resolve_storage_roots()["qq"] / "inbox.db"
            if default_qq.is_file():
                target = default_qq
            else:
                picked, _ = QFileDialog.getOpenFileName(
                    self,
                    "选择旧版 QQ 待办数据库 (inbox.db)",
                    str(Path.home()),
                    "SQLite Database (*.db);;All Files (*.*)",
                )
                if not picked:
                    self._qq_cfg_msg.setText("未找到当前 QQ 数据库，已取消导入。")
                    return 0
                target = Path(picked)
        if not target.is_file():
            self._qq_cfg_msg.setText(f"未找到 QQ 待办库文件：{target}")
            return 0
        imported = self.store.import_from_qq_store(target)
        self._qq_cfg_msg.setText(
            f"已从 {target.name} 成功导入 {imported} 条 QQ 待办（重复项已自动去重）。"
            if imported > 0
            else f"已扫描 {target.name}，没有需要新增导入的待办（均已存在或为空）。"
        )
        if imported > 0:
            self.data_changed.emit()
        return imported

    # ── Built-in GitHub Software Updater Handlers ───────────────────────────

    def _maybe_schedule_startup_update_check(self) -> None:
        if _is_update_check_suppressed():
            return
        try:
            hcfg = load_or_create_hybrid_config(config_path=self._get_hybrid_config_path())
            if not hcfg.get("auto_check_updates", True):
                return
        except Exception:
            return
        QTimer.singleShot(3500, lambda: self.start_check_updates(silent=True))

    def start_check_updates(self, *, silent: bool = False) -> None:
        if self._maintenance or (self._update_check_thread and self._update_check_thread.isRunning()):
            return
        self._upd_check_btn.setEnabled(False)
        if not silent:
            self._upd_status_lbl.setText("正在连接 GitHub 检查最新版本...")
        self._update_check_thread = UpdateCheckWorkerThread(project_root=PROJECT_ROOT, parent=self)
        self._update_check_thread.finished_result.connect(
            lambda res, s=silent: self._on_update_check_finished(res, silent=s)
        )
        self._update_check_thread.start()

    def show_update_banner(self, info: dict[str, Any]) -> None:
        latest = str(info.get("latest_version") or "").strip().lstrip("vV")
        title = str(info.get("release_title") or "").strip()
        ver_tag = f"v{latest}" if latest else (title or "最新版")
        self._update_banner_lbl.setText(f"发现新版本 {ver_tag} · 点此一键安全更新（自动保留 .env 与数据库）")
        if getattr(sys, "frozen", False):
            action = "下载并安装更新" if installer_available(info) else "GitHub 发布页"
            self._update_banner_lbl.setText(f"发现新版本 {ver_tag}")
            self._update_banner_btn.setText(action)
        self._update_banner.setVisible(True)

    def _on_update_check_finished(self, info: dict[str, Any], *, silent: bool = False) -> None:
        self._upd_check_btn.setEnabled(True)
        self._upd_apply_btn.setEnabled(False)
        self._update_banner.hide()
        self._upd_notes_lbl.hide()
        installed = getattr(sys, "frozen", False)
        if installed:
            self._upd_apply_btn.hide()
        self._latest_update_info = dict(info) if isinstance(info, dict) else None
        if not isinstance(info, dict) or not info.get("ok"):
            err = str((info or {}).get("error") or "无法连接 GitHub").strip()
            if not silent:
                self._upd_status_lbl.setText(f"检查更新失败：{err}")
            return

        cur = str(info.get("current_version") or APP_VERSION).lstrip("vV")
        lat = str(info.get("latest_version") or cur).lstrip("vV")
        has_upd = bool(info.get("has_update"))
        notes = str(info.get("release_notes") or "").strip()
        if has_upd:
            self._upd_status_lbl.setText(
                f"发现新版本 v{lat}（当前 v{cur}）· {str(info.get('release_title') or '').strip()}"
            )
            if notes:
                preview = "\n".join(notes.splitlines()[:5])
                self._upd_notes_lbl.setText(preview)
                self._upd_notes_lbl.setVisible(True)
            else:
                self._upd_notes_lbl.setVisible(False)
            if installed and not installer_available(info):
                self._upd_status_lbl.setText(f"发现新版本 v{lat}，缺少可验证的安装包，请查看 GitHub 发布页。")
            else:
                self._upd_apply_btn.show()
                self._upd_apply_btn.setEnabled(True)
            self.show_update_banner(info)
        else:
            self._upd_apply_btn.setEnabled(False)
            self._upd_notes_lbl.setVisible(False)
            self._update_banner.setVisible(False)
            if not silent:
                self._upd_status_lbl.setText(f"当前已是最新版本（v{cur}），无需更新。")

    def _on_update_banner_clicked(self) -> None:
        self._show_settings()
        if self._latest_update_info and self._latest_update_info.get("has_update"):
            self.start_apply_update()

    def start_apply_update(self) -> None:
        installed = getattr(sys, "frozen", False)
        if installed and not (self._latest_update_info and self._latest_update_info.get("ok")
                              and self._latest_update_info.get("has_update")
                              and installer_available(self._latest_update_info)):
            self._open_release_page()
            return
        if not self._begin_maintenance():
            return
        self._upd_apply_btn.setEnabled(False)
        self._upd_check_btn.setEnabled(False)
        self._upd_status_lbl.setText(
            "正在下载并校验安装包…" if installed else "正在执行安全更新（自动备份并保护 .env、数据库与用户配置）..."
        )
        self._update_apply_thread = UpdateApplyWorkerThread(
            project_root=PROJECT_ROOT,
            update_info=self._latest_update_info,
            parent=self,
        )
        self._update_apply_thread.finished_result.connect(self._on_update_apply_finished)
        self._update_apply_thread.start()

    def _on_update_apply_finished(self, res: dict[str, Any]) -> None:
        self._upd_check_btn.setEnabled(True)
        if res.get("ok") and getattr(sys, "frozen", False):
            path = Path(res["installer_path"])
            self._upd_apply_btn.setEnabled(True)
            if QMessageBox.question(self, "安装更新", "安装包已通过 SHA-256 校验。现在退出工作台并安装更新？"
                                    ) != QMessageBox.StandardButton.Yes:
                self._end_maintenance()
                self._upd_status_lbl.setText("已取消安装。")
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    self._upd_status_lbl.setText("已取消安装，临时安装包未能清理。")
                return
            # The file may have changed while the confirmation dialog was open.
            from .task_workspace import file_hash
            try:
                if file_hash(path) != (self._latest_update_info or {}).get("installer_sha256", "").lower():
                    path.unlink(missing_ok=True)
                    self._end_maintenance()
                    self._upd_status_lbl.setText("安装包已变化，已阻止安装。")
                    return
            except OSError:
                self._end_maintenance()
                self._upd_status_lbl.setText("无法复核安装包，已阻止安装。")
                return
            res = launch_installer_update(path)
            if res["ok"]:
                QApplication.quit()
                return
        self._end_maintenance()
        ok = bool(res.get("ok"))
        msg = str(res.get("message") or ("更新成功，请重启软件生效。" if ok else "更新失败")).strip()
        if ok:
            self._upd_status_lbl.setText(f"更新完成：{msg}（重启软件即可体验新版本）")
            self._upd_apply_btn.setEnabled(False)
            self._update_banner.setVisible(False)
        else:
            self._upd_status_lbl.setText(f"更新未完成：{msg}")
            if self._latest_update_info and self._latest_update_info.get("has_update"):
                self._upd_apply_btn.setEnabled(True)

    def _open_release_page(self) -> None:
        url = str((self._latest_update_info or {}).get("release_url") or "").strip()
        if not url.startswith(REPO_WEB_URL + "/"):
            url = f"{REPO_WEB_URL}/releases"
        QDesktopServices.openUrl(QUrl(url))

    def set_patrol_busy(self, busy: bool) -> None:
        self._patrol_busy = busy
        is_hybrid = self._app_mode == "hybrid"
        is_wecom = self._app_mode == "wecom"
        self._main_patrol_btn.setEnabled(not busy)
        self._side_sync_btn.setEnabled(not busy)
        self._main_rescan_btn.setEnabled(not busy)
        self._ai_run_btn.setEnabled(not busy)
        idle_side = "立即三端同步" if is_hybrid else ("立即同步企微" if is_wecom else "立即同步微信")
        self._side_sync_btn.setText("同步中..." if busy else idle_side)
        self._main_patrol_btn.setText(
            "三端同步中..."
            if (busy and is_hybrid)
            else ("企微同步中..." if (busy and is_wecom) else ("微信同步中..." if busy else idle_side))
        )
        self._ai_run_btn.setText("同步中..." if busy else "立即同步一次")

    def _on_sort_changed(self, idx: int) -> None:
        self._sort_mode = "time" if idx == 0 else "priority"
        self.refresh_view()

    def _set_filter(self, key: str) -> None:
        self._filter = key
        select_button(self._m_filter_btns.items(), key)
        self.refresh_view()

    def _add_task(self) -> None:
        title = self._m_title.text().strip()
        if not title:
            return
        prio_map = {"高优": "high", "普通": "normal", "低优": "low"}
        self.store.add_task(
            title=title,
            deadline=self._m_deadline.text().strip(),
            priority=prio_map.get(self._m_prio.currentText(), "normal"),
            source_title="桌面软件添加",
            source_platform="manual",
            deduplicate=False,
        )
        self._m_title.clear()
        self._m_deadline.clear()
        self._set_filter("todo")
        self.data_changed.emit()

    def refresh_view(self, *, snapshot=None) -> None:
        if self._theme_id == "tju":
            d = date.today()
            self._heading_date.setText(f"{d.year}年{d.month}月{d.day}日   星期{'一二三四五六日'[d.weekday()]}")
            self._heading.setText({"today":"今天", "inbox":"待确认", "archive":"归档与恢复"}.get(self._filter, "日常待办"))
        from .campus.desktop import home
        self._campus_info.setVisible(self._filter=="today")
        if self._filter=="today":
            for btn, label in zip(self._shortcuts, home(self.store)[:2]):
                btn.setToolTip(label)
                btn.setText(btn.fontMetrics().elidedText(label, Qt.TextElideMode.ElideRight, max(220,(self.width()-350)//2)).replace("&","&&"))
        hero = self._stack.currentIndex()==2 and (self._campus_section=="today" or self._campus_section.startswith(("handoff/", "task/")))
        if self._campus_header.property("heroVisible")!=hero:
            self._campus_header.setProperty("heroVisible",hero)
            self._campus_header.update()
        from .campus.desktop import SECTION_PARENT
        current = "today" if self._filter=="today" else "tasks"
        if self._stack.currentIndex()==2:
            current = SECTION_PARENT.get(self._campus_section, "today")
        elif self._stack.currentIndex()==1:
            current = "sources"
        for key,btn in {**self._campus_buttons, **self._view_buttons}.items():
            selected = key==current
            if btn.property("active")!=selected:
                btn.setProperty("active",selected)
                btn.style().unpolish(btn)
                btn.style().polish(btn)
        if self._stack.currentIndex() == 2:
            # The embedded page owns its own list. Avoid rebuilding the hidden native one.
            return
        if snapshot:
            all_tasks = snapshot[1] if self._sort_mode == "time" else snapshot[0]
        else:
            all_tasks = self.store.list_tasks(include_done=True)
            if self._sort_mode == "time":
                all_tasks = sort_tasks_with_lead_time(all_tasks)
        todo_cnt = sum(1 for t in all_tasks if not t.finished)
        done_cnt = sum(1 for t in all_tasks if t.finished)
        high_cnt = sum(1 for t in all_tasks if not t.finished and t.priority == "high")
        total = len(all_tasks)
        pct = (done_cnt / total * 100.0) if total else 0.0

        self._kpi_todo_val.setText(str(todo_cnt))
        self._kpi_high_val.setText(str(high_cnt))
        self._kpi_done_val.setText(str(done_cnt))
        self._main_ring.set_percent(pct)
        self._kpi_ratio_lbl.setText(f"{done_cnt} / {total}")

        visible = self._visible_tasks(all_tasks)
        kw=self._m_search.text().strip().lower()
        if kw:
            visible = [t for t in visible if kw in (t.title + " " + t.detail + " " + t.source_title).lower()]

        render_cards(self,self._m_list_lay,visible,TaskCardWidget)
        if not visible:
            other = self._filter == "today" and not kw and self._platform_filter == "all" and todo_cnt
            self._empty_tasks_label.setText(
                f"今天暂无安排。另有 {todo_cnt} 项待办，可在「全部任务」中查看。"
                if other else "当前视图没有匹配的任务"
            )
        self._m_list_lay.activate()
        self._m_list_host.adjustSize()
        self._m_list_host.updateGeometry()

        # Refresh AI config, QQ hybrid config & logs if on AI tab (index 1)
        if self._stack.currentIndex() == 1:
            cfg = self._load_worker_cfg()
            self._load_hybrid_cfg()
            self._refresh_service_status(cfg)

            while self._logs_lay.count() > 1:
                item = self._logs_lay.takeAt(0)
                w = item.widget()
                if w is not None:
                    w.hide()
                    w.setParent(None)
                    w.deleteLater()
            for idx, log in enumerate(self.store.list_sync_logs(limit=15)):
                row = QFrame()
                row.setObjectName("PanelCard")
                rl = QVBoxLayout(row)
                rl.setContentsMargins(12, 9, 12, 9)
                rl.setSpacing(3)
                top_l = QLabel(f"{log.synced_at} · {log.agent_name} · 新增 {log.new_tasks_count} 项")
                top_l.setObjectName("LogMeta")
                top_l.setStyleSheet("font-size: 11.5px; font-weight: 700;")
                sum_l = QLabel(log.summary)
                sum_l.setWordWrap(True)
                sum_l.setObjectName("LogBody")
                sum_l.setStyleSheet("font-size: 12.5px;")
                rl.addWidget(top_l)
                rl.addWidget(sum_l)
                self._logs_lay.insertWidget(idx, row)


class SingleInstanceGuard(QLocalServer):
    show_requested = Signal()

    def __init__(self, db_path):
        super().__init__()
        path = Path(db_path).resolve()
        digest = hashlib.sha256(os.fsencode(os.path.normcase(path))).hexdigest()[:24]
        self.name = "BeiyangWorkbench-" + digest
        # Windows can create more than one listener for a named pipe. Serialize startup.
        self.lock = QLockFile(str(path.with_name(self.name + ".lock")))
        self.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self.newConnection.connect(self._receive)

    def acquire(self):
        if not self.lock.tryLock(1500):
            raise OSError("工作台单实例检查未能获取启动锁")
        try:
            client = QLocalSocket()
            client.connectToServer(self.name)
            if client.waitForConnected(350):
                loop = QEventLoop()
                client.bytesWritten.connect(loop.quit)
                QTimer.singleShot(500, loop, loop.quit)
                if client.write(b"SHOW") != 4:
                    raise OSError("工作台已在运行，唤醒请求未送达")
                if client.bytesToWrite():
                    loop.exec()
                if client.bytesToWrite():
                    raise OSError("工作台已在运行，唤醒请求超时")
                client.disconnectFromServer()
                return False
            if os.name != "nt":
                QLocalServer.removeServer(self.name)
            if not self.listen(self.name):
                raise OSError("工作台单实例监听失败")
            return True
        finally:
            self.lock.unlock()

    def _receive(self):
        client = self.nextPendingConnection()
        if client is None:
            return

        def read():
            if client.bytesAvailable() >= 4:
                if bytes(client.read(4)) == b"SHOW":
                    self.show_requested.emit()
                client.disconnectFromServer()

        client.setReadBufferSize(4)
        client.readyRead.connect(read)
        client.disconnected.connect(client.deleteLater)
        QTimer.singleShot(1500, client, client.abort)
        read()


class DesktopTodoController(DesktopControllerBase):
    """Coordinates DesktopMainWindow, FloatingMiniWidget, FloatingPillWidget, tray & live DB watch."""

    def __init__(
        self,
        store: InboxStore | None = None,
        *,
        app_mode: str = "hybrid",
        worker_config_path: Path | None = None,
        hybrid_config_path: Path | None = None,
    ):
        ensure_data_dirs()
        self.app_mode = _normalize_app_mode(app_mode)
        self.store = store or InboxStore()
        self.main_window = DesktopMainWindow(
            self.store,
            worker_config_path=worker_config_path,
            hybrid_config_path=hybrid_config_path,
            app_mode=self.app_mode,
        )
        self.floating_widget = FloatingMiniWidget(self.store, app_mode=self.app_mode)
        self.floating_widget.worker_path = self.main_window._get_worker_config_path()
        self.pill_widget = FloatingPillWidget(app_mode=self.app_mode)
        self._patrol_thread: PatrolWorkerThread | None = None
        self._last_db_sig: tuple[Any, ...] = ()

        # Wire mode switches
        self.floating_widget.switch_to_main.connect(self.show_main)
        self.floating_widget.collapse_to_pill.connect(self._collapse_floating)
        self.main_window.switch_to_floating.connect(self.show_floating)
        self.main_window.switch_to_pill.connect(self.show_pill)
        self.pill_widget.clicked_expand.connect(self.show_floating)

        # Wire shared mutations & AI patrol
        self.floating_widget.data_changed.connect(self.refresh_all)
        self.main_window.data_changed.connect(self.refresh_all)
        self.floating_widget.request_patrol.connect(lambda: self.trigger_patrol(force_refresh=True))
        self.floating_widget.request_rescan.connect(
            lambda: self.trigger_patrol(force_refresh=True, lookback_hours=WECHAT_PRIORITY_HOURS)
        )
        self.main_window.request_patrol.connect(lambda: self.trigger_patrol(force_refresh=True))
        self.main_window.request_rescan.connect(
            lambda: self.trigger_patrol(force_refresh=True, lookback_hours=WECHAT_PRIORITY_HOURS)
        )
        self.main_window.worker_config_changed.connect(self._sync_patrol_timer_interval)
        self.main_window.theme_changed.connect(self._apply_theme)

        # Restore saved floating widget position or place comfortably away from corners/taskbar
        screen = QApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            if self.floating_widget.has_saved_position():
                self.floating_widget.restore_saved_position(geo)
            else:
                self.floating_widget.move(
                    max(geo.left() + 48, geo.right() - self.floating_widget.width() - 72),
                    max(geo.top() + 48, geo.top() + (geo.height() - self.floating_widget.height()) // 2),
                )
                self.floating_widget.ensure_inside_screen(geo, margin=36)
            self.pill_widget.move(
                max(geo.left() + 48, geo.right() - self.pill_widget.width() - 64),
                max(geo.top() + 96, geo.top() + int(geo.height() * 0.22)),
            )

        self._setup_tray()
        self.main_window.open_personal = self.floating_widget.open_personal = self.open_personal
        self.main_window.open_task_detail = self.floating_widget.open_task_detail = self.open_task_detail
        self._shutting_down = False
        self._apply_theme(self.main_window.current_theme())
        self.refresh_all()

        # Live DB watch every 2.5 seconds
        self._watch_timer = QTimer()
        self._watch_timer.setInterval(2500)
        self._watch_timer.timeout.connect(self._watch)
        self._watch_timer.start()
        from .actions import ActionService
        from .handoffs import Monitor
        actions = ActionService(self.store.service)
        actions.recover()
        self._handoff_monitor = Monitor(actions)
        self._clock = QTimer(self.main_window)
        self._clock.timeout.connect(lambda: self._timer_call("提醒刷新", self.clock_tick))
        self._clock.start(30000)
        self._reminder_target = None
        if self.tray:
            self.tray.messageClicked.connect(self.open_reminder)

        # Built-in background AI patrol timer (respects auto_worker.json interval_minutes)
        self._auto_patrol_timer = QTimer()
        self._auto_patrol_timer.timeout.connect(self.trigger_patrol)
        self._sync_patrol_timer_interval()
        QApplication.instance().aboutToQuit.connect(self.shutdown)

    def _watch(self):
        self._timer_call("引擎配置", self._poll_worker_config)
        self._timer_call("数据刷新", self._poll_db_changes)
        self._timer_call("成果监控", self._handoff_monitor.tick)
        self._timer_call("页面保活", self._ensure_embedded_web_alive)

    def _ensure_embedded_web_alive(self):
        from .workbench_cli import is_web_entry_live

        view = getattr(self.main_window, "_campus_web", None)
        if view is None or not hasattr(view, "recovery"):
            return
        recovery = view.recovery
        if recovery.closed or not recovery.address or recovery.retry.isActive():
            return
        if not is_web_entry_live(self.store.db_path):
            recovery.force = True
            recovery.reload()

    def _timer_call(self, label, fn):
        if self._shutting_down:
            return
        try:
            fn()
        except Exception as exc:
            self._last_db_sig = ()
            self.main_window._sync_stamp.setText(f"{label}异常 · {type(exc).__name__}")

    def shutdown(self):
        from .workbench_cli import close_web

        if self._shutting_down:
            return
        self._shutting_down = True
        for timer in (self._watch_timer, self._clock, self._auto_patrol_timer, self.floating_widget.focus_panel.timer):
            timer.stop()
        for thread in (
            self._patrol_thread,
            getattr(self.main_window, "_paste_thread", None),
            getattr(self.floating_widget, "_paste_thread", None),
        ):
            if thread and thread.isRunning():
                thread.requestInterruption()
                if not thread.wait(1200):
                    logging.warning("后台任务尚未结束")
        view = getattr(self.main_window, "_campus_web", None)
        if view is not None:
            del self.main_window._campus_web
            try:
                view.recovery.close()
                view.stop()
                view.close()
                self.main_window._stack.removeWidget(view)
                view.deleteLater()
            except RuntimeError as exc:
                logging.warning("内嵌页面已关闭 %s", type(exc).__name__)
        close_web(self.store.db_path)
        if self.tray:
            self.tray.hide()

    def open_task_detail(self, ref):
        self._initial_campus = False
        self.show_main()
        try:
            return self.main_window.show_campus("task/" + self.store.service.get(ref).task_uuid)
        except (ImportError, RuntimeError, OSError) as exc:
            logging.warning("内嵌详情不可用 %s", type(exc).__name__)
            return False

    def _apply_theme(self, theme_id: str) -> None:
        self.floating_widget.set_theme(theme_id)
        self.pill_widget.set_theme(theme_id)
        if self.tray:
            self.tray.setIcon(self.main_window.windowIcon())

    def _poll_worker_config(self):
        path = self.main_window._get_worker_config_path()
        if not path.is_file():
            return
        st = path.stat()
        sig = (st.st_mtime_ns, st.st_size)
        if sig != self._worker_mtime:
            self._sync_patrol_timer_interval()
            if not self.main_window._cfg_dirty:
                cfg = self.main_window._load_worker_cfg(force=True)
                if self.main_window._stack.currentIndex() == 1:
                    self.main_window._refresh_service_status(cfg)

    def _sync_patrol_timer_interval(self) -> None:
        path = self.main_window._get_worker_config_path()
        cfg = load_or_create_worker_config(path)
        st = path.stat() if path.is_file() else None
        self._worker_mtime = (st.st_mtime_ns, st.st_size) if st else None
        if is_local_patrol_disabled(cfg):
            if self._auto_patrol_timer.isActive():
                self._auto_patrol_timer.stop()
            return
        mins = max(5, int(cfg.get("interval_minutes") or 60))
        self._auto_patrol_timer.setInterval(mins * 60 * 1000)
        if not self._auto_patrol_timer.isActive():
            self._auto_patrol_timer.start()

    def _setup_tray(self) -> None:
        name = {"hybrid": "微信 + QQ + 企微 待办工作台", "wecom": "企业微信实时待办"}.get(
            self.app_mode, "微信实时待办")
        source = {"hybrid": "微信+QQ+企微", "wecom": "企业微信"}.get(self.app_mode, "微信")
        self._install_tray(make_app_icon, name + " · 桌面软件与浮窗", (
            ("同时显示软件与小浮窗", self.show_both), ("显示置顶小浮窗", self.show_floating),
            ("打开完整桌面软件", self.show_main), ("缩为边缘悬浮球", self.show_pill),
            ("居中找回软件与浮窗", self.recenter_windows), None, (f"立即同步{source}待办", self.trigger_patrol),
        ))

    def _db_signature(self) -> tuple[Any, ...]:
        from sqlite3 import Error as DatabaseError

        db_p = self.store.db_path
        wal_p = Path(str(db_p) + "-wal")
        seq = 0
        try:
            with self.store._connect() as conn:
                row = conn.execute("SELECT seq FROM local_version WHERE id=1").fetchone()
                seq = int(row[0]) if row else 0
        except (OSError, DatabaseError):
            seq = 0
        out: list[Any] = [seq]
        for p in (db_p, wal_p):
            st = p.stat() if p.is_file() else None
            out.append(st.st_mtime if st else 0.0)
            out.append(st.st_size if st else 0)
        return tuple(out)

    def open_personal(self,ref):
        self._initial_campus=False
        self.show_main()
        self.main_window.show_campus("handoff/"+ref)

    def open_reminder(self):
        target, self._reminder_target = self._reminder_target, None
        self.show_main()
        if target and target != "reminders":
            show_details(self.main_window, target)
        else:
            self.main_window.show_campus("reminders")

    def clock_tick(self):
        if not self.store.db_path.exists():
            self._clock.stop()
            return
        from datetime import date
        today = date.today()
        if getattr(self, "_retention_checked", None) != today:
            from .ingestion import purge_expired
            with self.store._connect() as db:
                purge_expired(db)
            self._retention_checked = today
        self.refresh_all()
        if not (self.tray and self.tray.isVisible() and self.tray.supportsMessages()):
            return
        engine = self.store.service.reminders
        events = engine.claim_due()
        if not events:
            return
        first = events[0]
        ids = [item["id"] for item in events]
        target = first["task_id"] if len(events) == 1 else None
        # Qt's messageClicked signal carries no id. An outstanding notification
        # with another target makes a subsequent click ambiguous.
        if not target or self._reminder_target not in (None, target):
            target = "reminders"
        title, body = first["label"], first["title"] + " · " + first["suggestion"]
        if len(events) > 1:
            title, body = "提醒中心", f"有 {len(events)} 条提醒，点击集中查看"
        try:
            sent = self.tray.showMessage(title, body) is not False
        except (RuntimeError, OSError):
            sent = False
        if not sent:
            engine.mark_failed(ids, first["lease"])
            return
        self._reminder_target = target
        engine.mark_delivered(ids, first["lease"])

    def refresh_all(self) -> None:
        signature = self._db_signature()
        tasks = self.store.list_tasks(include_done=True)
        snapshot = tasks, sort_tasks_with_lead_time(tasks)
        self.pill_widget.set_todo_count(sum(t.decision == "accepted" and not t.finished for t in tasks))
        self.floating_widget.refresh_view(snapshot=snapshot)
        self.main_window.refresh_view(snapshot=snapshot)
        self._last_db_sig = signature
        if hasattr(self.main_window, "_campus_web"):
            self.main_window._campus_web.page().runJavaScript("window.dispatchEvent(new Event('bridge-sync'))")

    def show_main(self) -> None:
        if getattr(self, "_initial_campus", False):
            self._initial_campus = False
            self.main_window.show_campus("today")
        super().show_main()

    def trigger_patrol(self, force_refresh: bool = False, lookback_hours: int = 0) -> None:
        if self._shutting_down or self._patrol_thread is not None or self.main_window._maintenance:
            return
        t = PatrolWorkerThread(
            force_refresh=force_refresh,
            lookback_hours=lookback_hours,
            app_mode=self.app_mode,
            store=self.store,
            worker_config_path=self.main_window._get_worker_config_path(),
            hybrid_config_path=self.main_window._get_hybrid_config_path(),
        )
        t.finished_result.connect(self._on_patrol_done, Qt.ConnectionType.QueuedConnection)
        t.progress_update.connect(self._on_patrol_progress, Qt.ConnectionType.QueuedConnection)
        t.finished.connect(self._patrol_finished, Qt.ConnectionType.QueuedConnection)
        self._patrol_thread = t
        self._set_patrol_busy(True)
        self._on_patrol_progress("正在启动同步…")
        try:
            t.start()
        except RuntimeError:
            self._patrol_finished()
            raise

    def _on_patrol_progress(self, text: str) -> None:
        if self._shutting_down or not text:
            return
        self.main_window._sync_stamp.setText(text)
        self.floating_widget._banner.setText(f"● {text}")

    def _set_patrol_busy(self, busy):
        self.floating_widget.set_patrol_busy(busy)
        self.main_window.set_patrol_busy(busy)

    def _patrol_finished(self):
        thread, self._patrol_thread = self._patrol_thread, None
        if thread:
            thread.deleteLater()
        self._set_patrol_busy(False)

    def _on_patrol_done(self, res: dict[str, Any]) -> None:
        try:
            if not self._shutting_down:
                self._report_patrol(res)
        except Exception as exc:
            self.main_window._sync_stamp.setText(f"同步刷新异常 · {type(exc).__name__}")
        finally:
            self._set_patrol_busy(False)

    def _report_patrol(self, res):
        window = self.main_window
        partial = res.get("partial") or res.get("partial_failure")
        status = "部分同步" if partial else "同步完成" if res.get("ok") else "同步异常"
        if res.get("skipped"):
            status = "已跳过"
        pending = int(res.get("pending") or (res.get("wechat") or {}).get("pending") or 0)
        suffix = f" · 尚余{pending}条" if pending > 0 and not res.get("skipped") else ""
        window._sync_stamp.setText(f"{status} {datetime.now():%m-%d %H:%M}{suffix}")
        self.refresh_all()
        if self.tray is not None and not self.store.service.reminders.quiet(datetime.now()):
            self._reminder_target = "reminders"
            is_hybrid = self.app_mode == "hybrid"
            is_wecom = self.app_mode == "wecom"
            title = (
                "微信 + QQ + 企微 三端同步"
                if is_hybrid
                else ("企业微信待办同步" if is_wecom else "微信待办同步")
            )
            if res.get("ok"):
                if res.get("summary"):
                    msg = str(res["summary"])
                elif res.get("skipped"):
                    msg = str(res.get("reason") or "自动同步已关闭。")
                else:
                    added = int(res.get("added_count") or 0)
                    completed = int(res.get("completed_count") or 0)
                    parts = []
                    if added:
                        parts.append(f"新增 {added} 条待办")
                    if completed:
                        parts.append(f"自动画勾 {completed} 条已完成")
                    msg = "、".join(parts) + "！" if parts else "本轮同步完成，暂无新增或自动画勾待办。"
                self.tray.showMessage(title, msg, self.main_window.windowIcon(), 3500)
            else:
                self.tray.showMessage(title, str(res.get("error") or "同步失败"), self.main_window.windowIcon(), 4000)


# Backwards-compatible controller alias
DesktopAppController = DesktopTodoController


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="desktop-todo-app")
    parser.add_argument(
        "--app",
        choices=["hybrid", "wechat", "wecom"],
        default=_normalize_app_mode(),
        help="应用形态: hybrid(微信+QQ+企微三端混合待办，默认) / wechat(经典纯微信待办) / wecom(企业微信待办)",
    )
    parser.add_argument(
        "--mode",
        choices=["both", "widget", "window", "desktop", "pill"],
        default="both",
        help="启动形态: both(同时打开桌面软件+小浮窗) / widget(仅置顶小浮窗) / desktop|window(仅完整桌面软件) / pill(边缘悬浮球)",
    )
    parser.add_argument("--no-autostart-backend", action="store_true")
    args = parser.parse_args(argv)

    if not QApplication.instance():
        QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName(
        "微信 + QQ + 企微 待办工作台"
        if args.app == "hybrid"
        else ("企业微信实时待办助手" if args.app == "wecom" else "微信实时待办助手")
    )
    app.setQuitOnLastWindowClosed(False)
    saved_theme = _normalize_theme_id(
        load_widget_ui_state().get("theme"),
        default=_default_theme_for_app_mode(args.app),
    )
    app.setStyleSheet(build_theme_qss(saved_theme))

    store = InboxStore()
    guard = None
    if app.platformName() != "offscreen" and os.getenv("WECHAT_BRIDGE_ALLOW_MULTI_INSTANCE") != "1":
        guard = SingleInstanceGuard(store.db_path)
        if not guard.acquire():
            return 0
        app.aboutToQuit.connect(guard.close)
    if not args.no_autostart_backend and args.app != "wecom":
        ensure_background_wechat_service()
    controller = DesktopTodoController(store=store, app_mode=args.app)
    if guard is not None:
        def wake():
            controller.show_floating()
            if controller.main_window.isMinimized():
                controller.main_window.showNormal()
            controller.show_main()

        guard.show_requested.connect(wake)
    from .campus.connections import sessions
    sessions(controller.store.service).startup()
    if args.app=="hybrid" and saved_theme=="tju":
        if args.mode in ("widget","pill"):
            controller._initial_campus=True
        else:
            controller.main_window.show_campus("today")
    controller.main_window.theme_changed.connect(lambda tid: app.setStyleSheet(build_theme_qss(tid)))
    if args.mode == "widget":
        controller.show_floating()
    elif args.mode in ("window", "desktop"):
        controller.show_main()
    elif args.mode == "pill":
        controller.show_pill()
    else:
        controller.show_both()

    return int(app.exec())


if __name__ == "__main__":
    raise SystemExit(main())
