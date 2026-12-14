"""Desktop palette and QSS shared by the studio and the independent QQ app."""

from typing import Any
from . import campus_theme


_QQ_MIDNIGHT = {
    "text": "#f1f5f9",
    "title": "#f8fafc",
    "muted": "#94a3b8",
    "bg": "#070d18",
    "sidebar": "#0b1426",
    "border": "#1d2d4a",
    "shell_bg": "rgba(11, 20, 38, 244)",
    "foot_bg": "rgba(7, 13, 24, 185)",
    "card_done_bg": "rgba(12, 20, 35, 165)",
    "panel_bg": "#0f1a2d",
    "input_bg": "#111f36",
    "input_border": "#263a5c",
    "btn_bg": "#152540",
    "btn_hover": "#1d3254",
    "btn_text": "#e2e8f0",
    "accent": "#0ea5e9",
    "accent_hover": "#38bdf8",
    "accent_text": "#38bdf8",
    "nav_hover": "#14223a",
    "icon_bg": "rgba(30, 48, 77, 165)",
    "icon_hover": "rgba(46, 72, 112, 220)",
}

STUDIO: dict[str, dict[str, str]] = {
    "tju": campus_theme.PALETTE,
    "obsidian": {
        "text": "#f1f5f9",
        "title": "#f8fafc",
        "muted": "#94a3b8",
        "done": "#98abc3",
        "bg": "#070b14",
        "sidebar": "#0c1324",
        "border": "#1e293b",
        "shell_bg": "rgba(12, 19, 36, 242)",
        "shell_border": "rgba(148, 163, 184, 58)",
        "header_bg": "rgba(7, 193, 96, 26)",
        "banner_bg": "rgba(15, 23, 42, 180)",
        "foot_bg": "rgba(7, 11, 20, 160)",
        "card_bg": "rgba(22, 33, 56, 215)",
        "card_hover": "rgba(26, 40, 66, 235)",
        "card_border": "rgba(148, 163, 184, 38)",
        "card_adv_bg": "rgba(34, 30, 52, 230)",
        "card_exp_bg": "rgba(18, 24, 38, 175)",
        "card_done_bg": "rgba(15, 23, 42, 145)",
        "panel_bg": "#0f172a",
        "input_bg": "#131d33",
        "input_border": "#26354d",
        "btn_bg": "#17233b",
        "btn_hover": "#1e2e4d",
        "btn_text": "#e2e8f0",
        "accent": "#07c160",
        "accent_hover": "#10b981",
        "accent_soft": "rgba(7, 193, 96, 42)",
        "accent_border": "rgba(7, 193, 96, 120)",
        "accent_text": "#34d399",
        "nav_hover": "#162238",
        "icon_bg": "rgba(30, 41, 59, 150)",
        "icon_hover": "rgba(51, 65, 85, 210)",
    },
    "porcelain": {
        "text": "#1e293b",
        "title": "#0f172a",
        "muted": "#4c6079",
        "done": "#54677e",
        "bg": "#f4f7fb",
        "sidebar": "#ffffff",
        "border": "#e2e8f0",
        "shell_bg": "rgba(255, 255, 255, 248)",
        "shell_border": "rgba(148, 163, 184, 110)",
        "header_bg": "rgba(16, 185, 129, 24)",
        "banner_bg": "rgba(241, 245, 249, 235)",
        "foot_bg": "rgba(248, 250, 252, 240)",
        "card_bg": "#ffffff",
        "card_hover": "#f8fafc",
        "card_border": "#e2e8f0",
        "card_adv_bg": "#fffbeb",
        "card_exp_bg": "#fff1f2",
        "card_done_bg": "#f8fafc",
        "panel_bg": "#ffffff",
        "input_bg": "#f8fafc",
        "input_border": "#cbd5e1",
        "btn_bg": "#f1f5f9",
        "btn_hover": "#e2e8f0",
        "btn_text": "#1e293b",
        "accent": "#05704f",
        "accent_hover": "#065a41",
        "accent_soft": "rgba(16, 185, 129, 32)",
        "accent_border": "rgba(5, 150, 105, 110)",
        "accent_text": "#065e47",
        "nav_hover": "#f1f5f9",
        "icon_bg": "rgba(226, 232, 240, 190)",
        "icon_hover": "rgba(203, 213, 225, 235)",
    },
    "aurora": {
        "text": "#eef2ff",
        "title": "#ffffff",
        "muted": "#a5b4fc",
        "done": "#b0adfc",
        "bg": "#090717",
        "sidebar": "#110e26",
        "border": "#27204d",
        "shell_bg": "rgba(17, 14, 38, 244)",
        "shell_border": "rgba(129, 140, 248, 80)",
        "header_bg": "rgba(6, 182, 212, 34)",
        "banner_bg": "rgba(23, 19, 52, 210)",
        "foot_bg": "rgba(12, 9, 28, 195)",
        "card_bg": "rgba(28, 23, 62, 222)",
        "card_hover": "rgba(38, 31, 82, 240)",
        "card_border": "rgba(129, 140, 248, 56)",
        "card_adv_bg": "rgba(49, 31, 74, 232)",
        "card_exp_bg": "rgba(39, 18, 46, 200)",
        "card_done_bg": "rgba(20, 17, 44, 165)",
        "panel_bg": "#151130",
        "input_bg": "#1b163d",
        "input_border": "#37306b",
        "btn_bg": "#211b4a",
        "btn_hover": "#2d2563",
        "btn_text": "#e0e7ff",
        "accent": "#06b6d4",
        "accent_hover": "#22d3ee",
        "accent_soft": "rgba(6, 182, 212, 42)",
        "accent_border": "rgba(34, 211, 238, 130)",
        "accent_text": "#67e8f9",
        "nav_hover": "#1d1742",
        "icon_bg": "rgba(49, 46, 129, 145)",
        "icon_hover": "rgba(67, 56, 202, 200)",
    },
    "warm_paper": {
        "text": "#292524",
        "title": "#1c1917",
        "muted": "#615952",
        "done": "#665d55",
        "bg": "#f6f1e7",
        "sidebar": "#fbf8f2",
        "border": "#e7dfd2",
        "shell_bg": "rgba(251, 248, 242, 248)",
        "shell_border": "rgba(168, 162, 158, 115)",
        "header_bg": "rgba(180, 83, 9, 22)",
        "banner_bg": "rgba(245, 239, 228, 238)",
        "foot_bg": "rgba(246, 241, 231, 242)",
        "card_bg": "#fffdf9",
        "card_hover": "#faf6ee",
        "card_border": "#e5dccb",
        "card_adv_bg": "#fef3c7",
        "card_exp_bg": "#ffe4e6",
        "card_done_bg": "#f5f0e6",
        "panel_bg": "#fffdf9",
        "input_bg": "#faf6ee",
        "input_border": "#d6cbb8",
        "btn_bg": "#f1eadc",
        "btn_hover": "#e7decb",
        "btn_text": "#292524",
        "accent": "#256e4a",
        "accent_hover": "#1a5d3c",
        "accent_soft": "rgba(47, 133, 90, 30)",
        "accent_border": "rgba(47, 133, 90, 115)",
        "accent_text": "#276749",
        "nav_hover": "#f1eadc",
        "icon_bg": "rgba(231, 223, 210, 195)",
        "icon_hover": "rgba(214, 203, 184, 235)",
    },
    "qq_midnight": {
        **_QQ_MIDNIGHT,
        "done": "#98abc3",
        "shell_border": "rgba(56, 189, 248, 76)",
        "header_bg": "rgba(18, 183, 245, 32)",
        "banner_bg": "rgba(15, 26, 45, 212)",
        "card_bg": "rgba(16, 28, 50, 224)",
        "card_hover": "rgba(22, 39, 68, 242)",
        "card_border": "rgba(56, 189, 248, 48)",
        "card_adv_bg": "rgba(42, 31, 56, 232)",
        "card_exp_bg": "rgba(38, 20, 38, 196)",
        "accent_soft": "rgba(18, 183, 245, 42)",
        "accent_border": "rgba(56, 189, 248, 132)",
    },
    "wecom-indigo": {
        "text": "#f1f5f9",
        "title": "#f8fafc",
        "muted": "#94a3b8",
        "done": "#98abc3",
        "bg": "#0b1120",
        "sidebar": "#0f172a",
        "border": "#1e3a5f",
        "shell_bg": "rgba(15, 23, 42, 246)",
        "shell_border": "rgba(56, 189, 248, 86)",
        "header_bg": "rgba(37, 99, 235, 38)",
        "banner_bg": "rgba(15, 23, 42, 218)",
        "foot_bg": "rgba(11, 17, 32, 196)",
        "card_bg": "rgba(20, 32, 58, 228)",
        "card_hover": "rgba(27, 45, 82, 242)",
        "card_border": "rgba(37, 99, 235, 72)",
        "card_adv_bg": "rgba(38, 33, 66, 232)",
        "card_exp_bg": "rgba(42, 21, 44, 198)",
        "card_done_bg": "rgba(15, 23, 42, 168)",
        "panel_bg": "#0f172a",
        "input_bg": "#142038",
        "input_border": "#25406b",
        "btn_bg": "#172747",
        "btn_hover": "#1e3461",
        "btn_text": "#dbeafe",
        "accent": "#2563eb",
        "accent_hover": "#1d4ed8",
        "accent_soft": "rgba(37, 99, 235, 52)",
        "accent_border": "rgba(56, 189, 248, 138)",
        "accent_text": "#38bdf8",
        "nav_hover": "#162645",
        "icon_bg": "rgba(30, 58, 95, 170)",
        "icon_hover": "rgba(37, 99, 235, 190)",
    },
}


QQ: dict[str, dict[str, Any]] = {
    "qq_midnight": {
        **_QQ_MIDNIGHT,
        "name": "星夜企鹅蓝 · QQ Midnight Blue",
        "short_name": "星夜蓝",
        "is_light": False,
        "done": "#64748b",
        "primary": "#0284c7",
        "primary_hover": "#0369a1",
        "accent_alt": "#38bdf8",
        "accent_soft": "rgba(14, 165, 233, 42)",
        "accent_border": "rgba(56, 189, 248, 130)",
        "shell_border": "rgba(56, 189, 248, 72)",
        "header_bg": "rgba(14, 165, 233, 30)",
        "banner_bg": "rgba(15, 26, 45, 210)",
        "card_bg": "#0f1a2d",
        "card_hover": "#15243e",
        "card_border": "rgba(148, 163, 184, 42)",
        "card_urgent_bg": "rgba(42, 31, 50, 235)",
        "kpi_pending": "#38bdf8",
        "kpi_noise": "#fbbf24",
        "kpi_done": "#34d399",
    },
    "sky_porcelain": {
        "name": "晴空瓷白 · Sky Porcelain",
        "short_name": "晴空白",
        "is_light": True,
        "bg": "#f4f8fd",
        "sidebar": "#ffffff",
        "panel_bg": "#ffffff",
        "border": "#d8e6f5",
        "title": "#0f172a",
        "text": "#1e293b",
        "muted": "#475569",
        "done": "#94a3b8",
        "accent": "#0284c7",
        "accent_hover": "#0369a1",
        "primary": "#0284c7",
        "primary_hover": "#0369a1",
        "accent_alt": "#0ea5e9",
        "accent_soft": "rgba(2, 132, 199, 24)",
        "accent_border": "rgba(2, 132, 199, 120)",
        "accent_text": "#0369a1",
        "shell_bg": "rgba(255, 255, 255, 250)",
        "shell_border": "rgba(2, 132, 199, 95)",
        "header_bg": "rgba(14, 165, 233, 22)",
        "banner_bg": "#edf5fc",
        "foot_bg": "#f4f8fd",
        "card_bg": "#ffffff",
        "card_hover": "#f8fbff",
        "card_border": "#d8e6f5",
        "card_urgent_bg": "#fffbeb",
        "card_done_bg": "#f8fafc",
        "input_bg": "#f8fbff",
        "input_border": "#bfd4ea",
        "btn_bg": "#eaf2fb",
        "btn_hover": "#dce9f8",
        "btn_text": "#0f172a",
        "nav_hover": "#eef5fc",
        "icon_bg": "#e6f0fa",
        "icon_hover": "#d3e4f6",
        "kpi_pending": "#0284c7",
        "kpi_noise": "#b45309",
        "kpi_done": "#047857",
    },
    "cyber_indigo": {
        "name": "赛博霓虹蓝 · Cyber Indigo",
        "short_name": "赛博蓝",
        "is_light": False,
        "bg": "#09091e",
        "sidebar": "#0e0f2c",
        "panel_bg": "#121336",
        "border": "#282a63",
        "title": "#ffffff",
        "text": "#eef2ff",
        "muted": "#a5b4fc",
        "done": "#6366f1",
        "accent": "#06b6d4",
        "accent_hover": "#22d3ee",
        "primary": "#0891b2",
        "primary_hover": "#0e7490",
        "accent_alt": "#818cf8",
        "accent_soft": "rgba(34, 211, 238, 36)",
        "accent_border": "rgba(129, 140, 248, 145)",
        "accent_text": "#22d3ee",
        "shell_bg": "rgba(14, 15, 44, 245)",
        "shell_border": "rgba(129, 140, 248, 95)",
        "header_bg": "rgba(34, 211, 238, 28)",
        "banner_bg": "rgba(18, 19, 54, 220)",
        "foot_bg": "rgba(9, 9, 30, 200)",
        "card_bg": "#121336",
        "card_hover": "#1b1d4d",
        "card_border": "rgba(129, 140, 248, 65)",
        "card_urgent_bg": "rgba(49, 26, 72, 235)",
        "card_done_bg": "rgba(16, 17, 46, 175)",
        "input_bg": "#171842",
        "input_border": "#363980",
        "btn_bg": "#1d1f52",
        "btn_hover": "#282b6e",
        "btn_text": "#e0e7ff",
        "nav_hover": "#1a1c4a",
        "icon_bg": "rgba(49, 46, 129, 165)",
        "icon_hover": "rgba(67, 56, 202, 220)",
        "kpi_pending": "#22d3ee",
        "kpi_noise": "#a78bfa",
        "kpi_done": "#34d399",
    },
    "warm_paper": {
        "name": "暖纸自习 · Warm Paper",
        "short_name": "暖纸",
        "is_light": True,
        "bg": "#faf6ee",
        "sidebar": "#fffdf8",
        "panel_bg": "#fffdf8",
        "border": "#e6dcc8",
        "title": "#1c1917",
        "text": "#292524",
        "muted": "#57534e",
        "done": "#a8a29e",
        "accent": "#2563eb",
        "accent_hover": "#1d4ed8",
        "primary": "#2563eb",
        "primary_hover": "#1d4ed8",
        "accent_alt": "#d97706",
        "accent_soft": "rgba(37, 99, 235, 22)",
        "accent_border": "rgba(37, 99, 235, 110)",
        "accent_text": "#1d4ed8",
        "shell_bg": "rgba(255, 253, 248, 250)",
        "shell_border": "rgba(180, 83, 9, 85)",
        "header_bg": "rgba(217, 119, 6, 20)",
        "banner_bg": "#f3ece0",
        "foot_bg": "#f6f0e4",
        "card_bg": "#fffdf8",
        "card_hover": "#faf4e8",
        "card_border": "#e4d8c3",
        "card_urgent_bg": "#fef3c7",
        "card_done_bg": "#f5efe3",
        "input_bg": "#faf6ee",
        "input_border": "#d6c9b2",
        "btn_bg": "#f0e8d8",
        "btn_hover": "#e5d9c4",
        "btn_text": "#1c1917",
        "nav_hover": "#f2eadb",
        "icon_bg": "#ede4d3",
        "icon_hover": "#dfd3bd",
        "kpi_pending": "#2563eb",
        "kpi_noise": "#b45309",
        "kpi_done": "#047857",
    },
}


def headings(p, meta):
    return f"""#Sidebar {{ background-color: {p['sidebar']}; border-right: 1px solid {p['border']}; }}
#BrandTitle, #PageHeading, #KpiRatio {{ color: {p['title']}; background: transparent; }}
#BrandSub, #{meta} {{ color: {p['accent_text']}; background: transparent; }}
#TaskTitle {{ color: {p['title']}; background: transparent; }}
#TaskTitleDone {{ color: {p['done']}; background: transparent; }}
#TaskDetail, #MutedLabel, #SectionHeading {{ color: {p['muted']}; background: transparent; }}"""


def floating(p, size):
    return f"""#FloatingShell {{
    background-color: {p['shell_bg']};
    border: 1px solid {p['shell_border']};
    border-radius: 18px;
}}
#FloatingHeader {{
    background-color: {p['header_bg']};
    border-top-left-radius: 17px; border-top-right-radius: 17px;
    border-bottom: 1px solid {p['card_border']};
}}
#StatusBanner {{
    background-color: {p['banner_bg']};
    border-bottom: 1px solid {p['card_border']};
    color: {p['muted']}; font-size: {size}px; padding: 6px 12px;
}}
#TaskCard {{ background-color: {p['card_bg']}; border: 1px solid {p['card_border']}; border-radius: 12px; }}
#TaskCard:hover {{ border: 1px solid {p['accent_border']}; background-color: {p['card_hover']}; }}"""


def panels(p):
    return f"""#TaskCardDone {{ background-color: {p['card_done_bg']}; border: 1px solid {p['card_border']}; border-radius: 12px; }}
#KpiCard, #PanelCard, #ThemeCard {{ background-color: {p['panel_bg']}; border: 1px solid {p['border']}; border-radius: 14px; }}
#KpiCard:hover, #PanelCard:hover {{ border: 1px solid {p['accent_border']}; }}"""


def buttons(p, on_accent):
    return f"""QComboBox QAbstractItemView {{
    background-color: {p['panel_bg']}; color: {p['text']};
    border: 1px solid {p['input_border']}; selection-background-color: {p['accent']}; selection-color: {on_accent};
}}
QDialog QPushButton, QPushButton {{
    background-color: {p['btn_bg']}; border: 1px solid {p['input_border']};
    border-radius: 9px; padding: 6px 12px; color: {p['btn_text']}; font-size: 12px; font-weight: 600;
}}
QPushButton:hover {{ background-color: {p['btn_hover']}; border-color: {p['accent_border']}; color: {p['title']}; }}"""


def navigation(p, weight=""):
    return f"""QPushButton[nav="true"] {{
    text-align: left; padding: 10px 14px; border-radius: 10px;
    border: 1px solid transparent; background-color: transparent; color: {p['muted']}; font-size: 13px;{weight}
}}
QPushButton[nav="true"]:hover {{ background-color: {p['nav_hover']}; color: {p['title']}; }}
QPushButton[nav="true"][active="true"] {{
    background-color: {p['accent_soft']}; border: 1px solid {p['accent_border']}; color: {p['accent_text']};
}}"""


def scroll(p, opacity):
    return f"""QScrollArea {{ background: transparent; border: none; }}
QScrollBar:vertical {{ background: transparent; width: 6px; margin: 2px 0; }}
QScrollBar::handle:vertical {{ background: rgba(148, 163, 184, {opacity}); border-radius: 3px; min-height: 28px; }}
QScrollBar::handle:vertical:hover {{ background: {p['accent_border']}; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0px; }}"""
