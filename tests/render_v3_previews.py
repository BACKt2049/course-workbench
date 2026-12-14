"""Render 6 crisp offscreen PNG previews of v3.0 WeChat + QQ Hybrid Desktop Studio."""

from __future__ import annotations

import os
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["WECHAT_BRIDGE_NO_UPDATE_CHECK"] = "1"
if os.name == "nt":
    if (win_fonts := Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts").is_dir():
        os.environ.setdefault("QT_QPA_FONTDIR", str(win_fonts))

if str(PROJECT_ROOT := Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import QApplication

from bridge.desktop_todo_app import DesktopTodoController, build_theme_qss
from bridge.storage import InboxStore


def _load_windows_cjk_fonts(app: QApplication) -> str:
    """Register native Windows Microsoft YaHei UI fonts into Qt offscreen font database."""
    win_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    loaded_families: list[str] = []
    for fname in ("msyh.ttc", "msyhbd.ttc", "segoeui.ttf", "segoeuib.ttf", "simhei.ttf"):
        fp = win_fonts / fname
        if fp.is_file():
            fid = QFontDatabase.addApplicationFont(str(fp))
            if fid >= 0:
                loaded_families.extend(QFontDatabase.applicationFontFamilies(fid))
    chosen = "Microsoft YaHei UI"
    for cand in ("Microsoft YaHei UI", "Microsoft YaHei", "SimHei"):
        if cand in loaded_families:
            chosen = cand
            break
    app.setFont(QFont(chosen, 10))
    return chosen


def _seed_demo_store(store: InboxStore) -> None:
    today = date.today()
    tomorrow = today + timedelta(days=1)
    in_3d = today + timedelta(days=3)

    store.add_task(
        title="提交《信号与系统》第三次实验报告（PDF + MATLAB 源码）",
        detail="班长在微信课程群提醒明晚 20:00 前上传教学平台，逾期无法补交。",
        deadline=f"{tomorrow.month}月{tomorrow.day}日 20:00",
        priority="high",
        source_bundle_id="wx:signal_course",
        source_title="自动控制课程群",
        source_platform="wechat",
    )
    store.add_task(
        title="填写暑期社会实践立项申报书并确认团队成员分工",
        detail="QQ 学院实践群已发布最新模板，需队长统一汇总后发给指导老师审核。",
        deadline=f"{in_3d.month}月{in_3d.day}日 18:00",
        priority="high",
        source_bundle_id="qq:987654321",
        source_title="QQ · 智能学院实践答疑群",
        source_platform="qq",
    )
    store.add_task(
        title="下载线性代数第五章真题解析并整理错题本",
        detail="课代表刚在群文件上传 2018-2025 历年月考真题与答案。",
        deadline="本周六 14:00",
        priority="normal",
        source_bundle_id="wx:linalg_group",
        source_title="几何与代数B答疑群",
        source_platform="wechat",
    )
    store.add_task(
        title="核对机器人竞赛实验室门禁名单与安全培训签到",
        detail="QQ 实验室群公告：新成员须完成线上安全题库测试并截图反馈。",
        deadline="本周五 21:00",
        priority="normal",
        source_bundle_id="qq:55667788",
        source_title="QQ · 机器人创新实验室",
        source_platform="qq",
    )
    store.add_task(
        title="去图书馆三层借阅《自动控制原理》习题集",
        detail="顺便归还上周借的电子技术参考书。",
        deadline="今天 21:30",
        priority="normal",
        source_bundle_id="manual",
        source_title="手动新建",
        source_platform="manual",
    )
    done_t, _ = store.add_task(
        title="完成英语四级模拟卷听力复盘",
        detail="已整理错词清单并归档。",
        deadline="",
        priority="low",
        source_bundle_id="manual",
        source_title="手动新建",
        source_platform="manual",
    )
    store.toggle_task(done_t.id, True)

    store.record_sync_log(
        trigger_type="hybrid",
        agent_name="微信+QQ双源同步 (qwen2.5:7b)",
        bundles_scanned=6,
        new_tasks_count=4,
        summary="混合同步完成（微信 +2 | QQ +2），已过滤 38 条水群闲聊，共新增 4 项待办。",
        status="success",
    )


def render_all(out_dir: Path | None = None) -> list[Path]:
    target_dir = Path(out_dir) if out_dir is not None else (PROJECT_ROOT / "qa_previews")
    target_dir.mkdir(parents=True, exist_ok=True)

    app = QApplication.instance() or QApplication([])
    font_family = _load_windows_cjk_fonts(app)
    base_qss = build_theme_qss("obsidian").replace(
        '"Segoe UI Variable", "Microsoft YaHei UI", "Microsoft YaHei", "PingFang SC", sans-serif',
        f'"{font_family}", "Microsoft YaHei", sans-serif',
    )
    app.setStyleSheet(base_qss)

    generated: list[Path] = []
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        store = InboxStore(db_path=tmp_dir / "demo_inbox.db")
        _seed_demo_store(store)

        wcfg_path = tmp_dir / "auto_worker.json"
        hcfg_path = tmp_dir / "hybrid_sources.json"
        ctrl = DesktopTodoController(
            store=store,
            app_mode="hybrid",
            worker_config_path=wcfg_path,
            hybrid_config_path=hcfg_path,
        )
        try:
            win = ctrl.main_window
            flt = ctrl.floating_widget
            pill = ctrl.pill_widget

            def _flush_ui(widget: object, ring: object | None = None) -> None:
                if ring is not None and hasattr(ring, "_anim"):
                    anim = ring._anim
                    anim.stop()
                    end_val = anim.endValue()
                    if end_val is not None:
                        ring._pct = float(end_val)
                        ring.update()
                for _ in range(3):
                    app.processEvents()
                if hasattr(widget, "centralWidget") and widget.centralWidget() is not None:
                    widget.centralWidget().layout().activate()
                elif hasattr(widget, "layout") and widget.layout() is not None:
                    widget.layout().activate()
                app.processEvents()

            # 1. Obsidian Main Window (mixed WeChat + QQ + manual tasks + filter pills)
            win.resize(1180, 760)
            win.set_theme("obsidian")
            win._switch_tab(0)
            win._set_filter("all")
            win.show()
            _flush_ui(win, win._main_ring)
            p1 = target_dir / "v3_hybrid_main_obsidian.png"
            win.grab().save(str(p1))
            generated.append(p1)

            # 2. Porcelain Light Theme Main Window (contrast check)
            win.set_theme("porcelain")
            _flush_ui(win, win._main_ring)
            p2 = target_dir / "v3_hybrid_main_porcelain.png"
            win.grab().save(str(p2))
            generated.append(p2)

            # 3. QQ Midnight 5th Skin Main Window (with subtle top update banner preview!)
            win.set_theme("qq_midnight")
            win._on_update_check_finished(
                {
                    "ok": True,
                    "has_update": True,
                    "current_version": "3.0.0",
                    "latest_version": "3.1.0",
                    "release_title": "v3.1.0 双源同步增强版",
                    "release_notes": "- 微信 + QQ 混合引擎提速 35%\n- 新增 5 套同步皮肤与安全一键更新",
                    "release_url": "https://github.com/shisisishi/wechat-agent-bridge/releases/tag/v3.1.0",
                },
                silent=False,
            )
            _flush_ui(win, win._main_ring)
            p3 = target_dir / "v3_hybrid_main_qqblue.png"
            win.grab().save(str(p3))
            generated.append(p3)

            # 4. Tab 2: WeChat + QQ Dual-Source + AI + GitHub Updater Card
            win.set_theme("obsidian")
            win.resize(1180, 990)
            with patch("bridge.desktop_todo_app._check_local_http", return_value=True):
                win._switch_tab(1)
            win._qq_db_path.setText(r"C:\Users\Demo\Documents\Tencent Files\10086\nt_qq\nt_db\nt_msg_plain.db")
            win._qq_cfg_msg.setText("QQ 数据源连接正常：本地明文 SQLite 只读校验通过（6 个活跃群）。")
            _flush_ui(win, win._main_ring)
            p4 = target_dir / "v3_hybrid_sync_updater.png"
            win.grab().save(str(p4))
            generated.append(p4)

            # 5. Floating Mini-Widget with Filter Pills & Green/Blue Badges
            flt.set_theme("obsidian")
            flt.resize(500, 740)
            flt._set_filter("todo")
            flt.show()
            _flush_ui(flt, flt._ring)
            p5 = target_dir / "v3_hybrid_floating.png"
            flt.grab().save(str(p5))
            generated.append(p5)

            # 6. Compact Edge Pill
            pill.set_theme("qq_midnight")
            pill.set_todo_count(5)
            pill.show()
            _flush_ui(pill)
            p6 = target_dir / "v3_hybrid_pill.png"
            pill.grab().save(str(p6))
            generated.append(p6)
        finally:
            ctrl._watch_timer.stop()
            ctrl._auto_patrol_timer.stop()
            ctrl.floating_widget.close()
            ctrl.main_window.close()
            ctrl.pill_widget.close()

    return generated


if __name__ == "__main__":
    paths = render_all()
    for p in paths:
        print(f"[OK] {p} ({p.stat().st_size} bytes)")
