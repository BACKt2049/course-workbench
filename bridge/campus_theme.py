"""Tianjin University theme for the native workbench, using the local web assets."""

from pathlib import Path

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFont, QIcon, QLinearGradient, QPainter, QPen, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QWidget

ASSETS = Path(__file__).with_name("tju")
PALETTE = {
    "text": "#172e45",
    "title": "#012e57",
    "muted": "#546c84",
    "done": "#526980",
    "bg": "#f3f6fa",
    "sidebar": "#ffffff",
    "border": "#dce5ef",
    "shell_bg": "#f3f6fa",
    "shell_border": "#bacddf",
    "header_bg": "#014c83",
    "banner_bg": "#e8f1fa",
    "foot_bg": "#ffffff",
    "card_bg": "#ffffff",
    "card_hover": "#f8fbff",
    "card_border": "#d8e3ee",
    "card_adv_bg": "#ffffff",
    "card_exp_bg": "#fff8f7",
    "card_done_bg": "#f9fbfd",
    "panel_bg": "#ffffff",
    "input_bg": "#ffffff",
    "input_border": "#c7d7e6",
    "btn_bg": "#ffffff",
    "btn_hover": "#e7f1fb",
    "btn_text": "#014c83",
    "accent": "#014c83",
    "accent_hover": "#013961",
    "accent_soft": "#e5f0fb",
    "accent_border": "#93b9da",
    "accent_text": "#014c83",
    "nav_hover": "#f0f6fc",
    "icon_bg": "#ffffff",
    "icon_hover": "#e9f4ff",
}

CAMPUS_QSS = """
#KpiCard, #PanelCard, #ThemeCard, #TaskCard, #TaskCardDone, #TaskCardAdvance, #TaskCardExpired {
    border-radius: 8px;
}
#TaskCardAdvance { border: 1px solid #dce5ef; border-left: 3px solid #c99754; }
#TaskCardExpired { border-left: 3px solid #ac3731; }
#KpiCard { border-top: 2px solid #9fbeda; }
#KpiCard[type="high"] { border-top: 2px solid #cc8b78; }
QDialog #TaskSummary { font-size: 13px; color: white; padding: 11px 15px; background: #014c83;
    border-bottom: 2px solid #ceb17b; }
#PageHeading, #SectionHeading { color: #012e57; }
QPushButton, QComboBox, QLineEdit, QPlainTextEdit, QTextBrowser, QSpinBox { border-radius: 6px; }
QPushButton[nav="true"] { border-radius: 5px; padding: 4px 11px; font-weight: 500; color: #405773; font-size: 14px; }
QPushButton[nav="true"][active="true"] { border: 1px solid transparent; border-left: 3px solid #014c83;
    background-color: #e5f0fb; color: #014c83; font-weight: bold; padding-left: 11px; }
QPushButton[chip="true"], QPushButton[platChip="true"] { border-radius: 5px; }
QPushButton[platChip="true"][platform][active="true"] {
    background: #e5f0fb; color: #014c83; border-color: #9bbddd;
}
QPushButton[chip="true"][active="true"] { background-color: #014c83; }
QPushButton:focus, #TaskCard:focus, #TaskCardAdvance:focus, #TaskCardExpired:focus,
#TaskCardDone:focus, QPlainTextEdit:focus { border-color: #3371a4; }
QCheckBox::indicator { border: 1px solid #92acc6; }
#FloatingHeader {
    background: qlineargradient(x1:0,y1:0,x2:1,y2:0, stop:0 #013967,stop:1 #075990);
    border-bottom: 2px solid #ceb17b;
}
#FloatingHeader QPushButton[iconBtn="true"] { background: #175f95; border: 1px solid #5486b2; color: #fff; }
#FloatingHeader QPushButton[iconBtn="true"]:hover { background: #3371a4; }
#Sidebar { background:qlineargradient(x1:0,y1:0,x2:0,y2:1,stop:0 #063e6b,stop:1 #092b4a); }
#Sidebar QScrollArea, #Sidebar QScrollArea > QWidget > QWidget { background:transparent; border:none; }
#Sidebar QPushButton[nav="true"] { color:#f0f6ff; background:transparent; }
#Sidebar QPushButton[nav="true"]:hover { background:#20567e; }
#Sidebar QPushButton[nav="true"][active="true"] { background:#21577e; color:white; border-left:3px solid #eccc8d; }
#Sidebar #MutedLabel, #Sidebar #CampusNavHeading { color:#d3e7fa; background:transparent; }
#CampusNavHeading { color: #607991; font-size: 12px; font-weight: 500; padding-left: 13px; }
#NextLesson { border: 1px solid #d4e4f1; border-left: 3px solid #3371a4; color: #014c83; text-align: left; padding: 9px; }
#NextExam { border: 1px solid #d4e4f1; border-left: 3px solid #bc9354; color: #294968; text-align: left; padding: 9px; }
#CampusDate { color: #587087; font-size: 13px; font-weight: 400; }
"""

_NAV_ICONS = {
    "sources": "M5 4h14v6H5zM5 14h14v6H5zM8 7h1m-1 10h1",
    "roles": "M8 8a4 4 0 1 1 8 0 4 4 0 0 1-8 0M4 21a8 8 0 0 1 16 0",
    "schedule": "M3 4h18v16H3zM3 10h18M3 15h18M9 4v16m6-16v16",
    "courses": "M2 9l10-5 10 5-10 5zM6 11v6q6 5 12 0v-6M22 9v7",
    "exams": "M6 5H4v16h16V5h-2M8 3h8v4H8zM8 13l3 3 5-6",
    "platforms": "M3 4h18v13H3zM8 21h8m-4-4v4M7 9h10m-10 4h6",
    "results": "M3 5h7l2 3h9v12H3zM8 14l3 2 5-5",
    "runs": "M6 4l14 8-14 8z",

    "today": "M4 5h16v15H4zM8 3v4m8-4v4M4 10h16m-12 4h3",
    "inbox": "M3 13l3-9h12l3 9v6H3zm0 0h6l2 3h2l2-3h6",
    "tasks": "M9 6h11M9 12h11M9 18h11M3 6l1 1 2-2m-3 7l1 1 2-2m-3 7l1 1 2-2",
    "archive": "M3 4h18v4H3zM5 8v12h14V8m-9 5h4",
    "sync": "M20 10a8.5 8.5 0 0 0-15-3L3 10m0-6v6h6m-5 4a8.5 8.5 0 0 0 15 3l2-3m0 6v-6h-6",
    "course": "M2 9l10-5 10 5-10 5zM6 11v6q6 5 12 0v-6M22 9v7",
    "web": "M3 4h18v13H3zM8 21h8m-4-4v4",
}


def nav_icon(name):
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">
        <path d="{_NAV_ICONS[name]}" fill="none" stroke="#d9eafa" stroke-width="1.7"
         stroke-linecap="round" stroke-linejoin="round"/></svg>"""
    renderer = QSvgRenderer(svg.encode())
    pixmap = QPixmap(36, 36)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    renderer.render(painter)
    painter.end()
    pixmap.setDevicePixelRatio(2)
    return QIcon(pixmap)


def wordmark(width):
    pixmap = QPixmap(str(ASSETS / "wordmark.png")).scaledToWidth(
        width * 2, Qt.TransformationMode.SmoothTransformation
    )
    pixmap.setDevicePixelRatio(2)
    return pixmap


class CampusHeader(QWidget):
    def __init__(self):
        super().__init__()
        self.setAccessibleName("天津大学 · 北洋工作台 · 实事求是")
        self.setFixedHeight(76)
        self._logo = wordmark(171)
        self._roof = QPixmap(str(ASSETS / "campus.png")).scaledToWidth(
            530, Qt.TransformationMode.SmoothTransformation
        )
        self._roof.setDevicePixelRatio(2)

    def paintEvent(self, event):
        painter = QPainter(self)
        w, h = self.width(), self.height()
        gradient = QLinearGradient(0, 0, w, h)
        for stop, color in ((0, "#013967"), (0.46, "#014c83"), (1, "#21669b")):
            gradient.setColorAt(stop, QColor(color))
        painter.fillRect(self.rect(), gradient)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        for x in range(w // 2, w + 60, 11):
            painter.setPen(QPen(QColor(196, 220, 255, int(20 * x / w - 10)), 1))
            painter.drawLine(x, 0, x - 40, h)
        painter.drawPixmap(27, 14, self._logo)
        if not self.property("heroVisible"):
            painter.drawPixmap(w - 265, 2, self._roof)
        painter.fillRect(0, h - 3, w, 3, QColor("#ceb17b"))
        painter.fillRect(226, 16, 1, 41, QColor(255, 255, 255, 110))

        def label(x, y, width, height, value, family, size, spacing, bold=False):
            font = QFont(family)
            font.setPixelSize(size)
            font.setBold(bold)
            font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, spacing)
            painter.setFont(font)
            painter.setPen(QColor("white"))
            painter.drawText(QRectF(x, y, width, height), Qt.AlignmentFlag.AlignVCenter, value)

        label(251, 12, 220, 31, "北洋工作台", "Microsoft YaHei UI", 20, 2, True)
        label(252, 43, 220, 15, "BEIYANG WORKBENCH", "Times New Roman", 10, 1.8)
        label(w - (184 if self.property("heroVisible") else 459), 11, 152, 52, "实事求是", "KaiTi", 22, 8)
        painter.end()
