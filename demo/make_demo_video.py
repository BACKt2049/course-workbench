"""Run from the checkout with PySide6, Pillow, Playwright and FFmpeg installed."""

import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "output"
BUILD = ROOT / "build"
EDGE = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
MOVIE = OUT / "beiyang-workbench-v4.0.0-demo.mp4"
sys.path.insert(0, str(ROOT))


def isolate(base):
    for key in (
        "USERPROFILE",
        "HOME",
        "APPDATA",
        "LOCALAPPDATA",
        "WECHAT_BRIDGE_DATA_DIR",
        "QQ_TODO_HOME",
        "WECOM_TODO_HOME",
        "TEMP",
        "TMP",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
    ):
        folder = base / key
        folder.mkdir()
        os.environ[key] = str(folder)
    tempfile.tempdir = os.environ["TEMP"]
    os.environ.update(QT_QPA_PLATFORM="offscreen", QT_SCALE_FACTOR="2")


def seed(store):
    from bridge.campus import model
    from bridge.task_service import now

    service = store.service
    today = model.clock().date()
    monday = today - timedelta(days=today.weekday())
    slots = [
        ("08:30", "10:05"),
        ("10:25", "12:00"),
        ("13:30", "15:05"),
        ("15:25", "17:00"),
        ("18:30", "20:05"),
    ]
    names = [
        "数字信号处理",
        "大学物理实验",
        "软件工程",
        "概率论与数理统计",
        "机器学习",
        "微机原理",
        "学术英语",
        "工程伦理",
        "数据结构",
        "科技写作",
    ]
    with service.transaction() as db:
        courses = []
        for i, (day, slot) in enumerate(
            [
                (1, 0),
                (1, 2),
                (1, 4),
                (2, 1),
                (2, 3),
                (3, 0),
                (3, 2),
                (3, 3),
                (4, 1),
                (4, 4),
                (5, 0),
                (5, 2),
                (2, 0),
                (4, 2),
                (5, 3),
            ]
        ):
            a, b = slots[slot]
            courses.append(
                dict(
                    id=str(i),
                    name=names[i % 10],
                    teacher="课程组",
                    weekday=day,
                    room=f"北洋园 {30 + i % 6}楼 A{201 + i}",
                    start=a,
                    end=b,
                    weeks="1-16",
                    parity="每周",
                    src="tju",
                )
            )
        exams = [
            dict(
                courseName=name,
                courseId=str(i),
                time=(today + timedelta(days=5 + 3 * i)).isoformat() + " 14:00",
                type="期末考试",
                place=f"北洋园 33楼 B{201 + i}",
            )
            for i, name in enumerate(names[2:5])
        ]
        model.apply_snapshot(
            service,
            db,
            dict(
                termStart=(monday - timedelta(weeks=13)).isoformat(),
                courses=courses,
                exams=exams,
            ),
            "tju",
            "fixture",
        )
    for i, (title, origin, platform, role) in enumerate(
        [
            ("大学物理实验三报告", "大学物理实验", "course", "student"),
            ("机器学习组会 PPT", "智能感知课题组", "qq", "research"),
            ("软件工程需求评审", "软件工程", "course", "student"),
            ("图书馆学术讲座", "北洋园图书馆", "manual", "life"),
            ("整理消融实验数据", "智能感知课题组", "wechat", "research"),
            ("复习傅里叶变换", "数字信号处理", "course", "student"),
        ]
    ):
        task, _ = service.create(
            title=title,
            source_title=origin,
            source_platform=platform,
            scheduled_date=now()[:10],
            deadline=(datetime.now() + timedelta(hours=i * 3 + 2)).strftime(
                "%Y-%m-%d %H:%M"
            ),
            requires_delivery=i == 0,
        )
        with service.transaction() as db:
            db.execute(
                "INSERT OR IGNORE INTO task_roles VALUES(?,?)", (task.task_uuid, role)
            )
            if i:
                continue
            ref = task.task_uuid
            for j, (provider, name, sender, body, fragment) in enumerate(
                [
                    (
                        "wechat",
                        "微信 · 物理实验班",
                        "课程组",
                        "实验三请提交完整报告，附上原始测量表。",
                        "完整报告",
                    ),
                    (
                        "qq",
                        "QQ · 实验小组",
                        "实验搭档",
                        "数据已核对，请补充误差分析和拟合曲线。",
                        "误差分析",
                    ),
                    (
                        "wechat",
                        "微信 · 课程通知",
                        "助教组",
                        "请在周五前将报告导出为 PDF，上传课程平台。",
                        "导出为 PDF",
                    ),
                ]
            ):
                key = f"sample{j}"
                stamp = (datetime.now() - timedelta(minutes=30 - j * 8)).strftime(
                    "%Y-%m-%d %H:%M:%S"
                )
                db.execute(
                    "INSERT INTO sources(source_id,provider,account_key,talker,name) VALUES(?,?,?,?,?)",
                    (key, provider, "self-import", key, name),
                )
                db.execute(
                    """INSERT INTO source_events(event_id,source_id,external_id,fallback,sent_at,sender,is_self,body,digest,saved_at)
                    VALUES(?,?,?,0,?,?,0,?,?,?)""",
                    (key, key, key, stamp, sender, body, key, stamp),
                )
                db.execute("INSERT INTO evidence VALUES(?,?,?)", (ref, key, fragment))
    return ref


def desktop(store, frames):
    from PySide6.QtWidgets import QApplication
    from PySide6.QtTest import QTest
    from PySide6.QtGui import QFontDatabase, QFont
    from PySide6.QtCore import Qt
    from bridge.focus_panel import FocusPanel

    app = QApplication.instance() or QApplication([])

    families = []
    for filename in ("msyh.ttc", "seguisym.ttf", "seguiemj.ttf"):
        fid = QFontDatabase.addApplicationFont("C:/Windows/Fonts/" + filename)
        families.extend(QFontDatabase.applicationFontFamilies(fid))
    assert families, "Missing desktop fonts"
    font = QFont()
    font.setFamilies(families)
    font.setPixelSize(13)
    app.setFont(font)
    panel = FocusPanel(store)
    panel.setWindowFlag(Qt.WindowType.FramelessWindowHint)
    panel.setFixedWidth(540)
    panel.show()
    panel.refresh()

    panel.drawer_btn.click()
    for first, prefix in (("pill", "tick"), ("habit", "open")):
        if first == "habit":
            panel.routine_btn.click()
        panel.adjustSize()
        app.processEvents()
        for i in range(4):
            if i or first == "habit":
                QTest.qWait(1000)
                panel.tick()
            label = first if not i else f"{prefix}{i - 1}"
            if not panel.grab().save(str(frames / f"{label}.png")):
                raise OSError("Desktop capture failed")
    panel.close()


def capture(store, p, frames, ref):
    from bridge.task_api import TaskAPI
    from bridge.handoffs import Monitor
    from bridge.task_workspace import TaskContextBuilder

    loc = p.locator

    def snap(name, delay=330, subject=None):
        p.wait_for_timeout(delay)
        # Show only relative workspace paths, including in the snapshot receipt.
        p.evaluate(r"""() => {
            for (const el of document.querySelectorAll('#workspacePath,#handoffResult .note')) {
                el.textContent=el.textContent.replace(/^.*?workspaces[\\/]/i,'').replaceAll('\\','/');
            }
            const visible = [document.body.innerText, ...Array.from(document.querySelectorAll('input:not([type=password]),textarea'), e=>e.value)].join('\n');
            if (/[A-Z]:[\\/]|\\\\[^\s\\]+\\|\/(?:Users|home)\/|\uFFFD/i.test(visible))
                throw Error('Unredacted path or invalid text');
        }""")
        print(name, flush=True)
        target = loc(subject).first if subject else p
        target.screenshot(
            path=frames / f"{name}.png", animations="disabled", caret="hide"
        )

    def scroll(selector, block="center"):
        loc(selector).first.evaluate(
            "(e,b)=>e.scrollIntoView({block:b,behavior:'instant'})", block
        )

    def go(view):
        p.evaluate("v=>go(v)", view)
        p.wait_for_timeout(500)

    def quick(text):
        return p.evaluate(
            "t=>api('tasks/quick','POST',{text:t,expected_revision:0})", text
        )

    for text in ["每天喝2杯水", "每天 09:00 阅读论文", "每天 20:00 复盘实验"]:
        p.evaluate("text=>api('routines','POST',{expected_revision:0,text})", text)
    created = quick("机器学习组会汇报 /5m 筛选图表 /25m 整理实验结果 /10m 演练")
    p.evaluate(
        """c=>api('tasks/'+c.task.task_uuid+'/subtasks','POST',{action:'start',expected_revision:c.task.revision,subtask_id:c.subtasks[0].subtask_id})""",
        created,
    )
    p.reload()
    hero = loc("#focusHero")

    hero.locator("[data-timer=pause]").wait_for()
    for i in range(4):
        snap(f"today{i}", 850, "#focusHero" if i >= 2 else None)
    hero.locator("[data-timer=complete]").click()
    snap("done", 600, "#focusHero")
    if hero.locator("[data-timer=start]").count():
        hero.locator("[data-timer=start]").click()
    snap("next", subject="#focusHero")
    box = loc("#quickText")
    box.focus()
    line = "周五18:00 交数字信号处理实验报告 #课程 /25m 校对"
    for i, n in enumerate(
        [0, 2, 5, 7, 9, 11, 13, 15, 17, 19, 22, 24, 26, 29, len(line)]
    ):
        box.fill(line[:n])
        snap(f"q{i}", 100 if i < 14 else 420, "#quickBar")
    with p.expect_response("**/api/v1/tasks/quick") as resp:
        box.press("Enter")
    assert resp.value.ok
    loc("#notice").filter(has_text="已创建").wait_for()
    snap("saved", subject="#notice")
    scroll("#list", "start")
    loc("#list").get_by_text("数字信号处理实验报告", exact=False).first.wait_for()
    snap("tasks", 4600, "#list")

    scroll("#routineCard")
    snap("daily", subject="#routineCard")
    loc("#routineCard .rt-row").filter(has_text="阅读论文").locator(
        "[data-rt-act=done]"
    ).click()
    loc("#routineCard [data-rt-act=reset]").first.wait_for()
    snap("checked", subject="#routineCard")
    for i, text in enumerate(["每周三", "每周三 19:00", "每周三 19:00 组会打卡"]):
        loc("#routineCard [data-rt-quick] input").fill(text)
        snap(f"r{i}", subject="#routineCard")
    go("schedule")
    loc("#campus .cp-block").first.wait_for()
    snap("school")
    go("exams")
    snap("exam")
    go("today")
    p.evaluate("ref=>detail(ref)", ref)
    loc("#taskMore > summary").click()
    loc("#materials > summary").click()
    scroll("#materials", "center")
    snap("materials", subject="#materials")
    loc("input[name=file]").first.wait_for(state="attached")
    scroll("#taskMore > section:has(h3)")
    snap("proof", subject="#taskMore > section:has(h3)")
    scroll("#personalFields")
    snap("files", subject="#personalFields")
    loc("#close").click()
    go("today")
    p.evaluate("ref=>detail(ref)", ref)
    loc("#f-target").select_option("folder")
    scroll("#handoff", "start")
    snap("send", subject="#handoff")
    with patch("bridge.handoffs.launch", return_value={"opened": False}) as launch:
        with p.expect_response(lambda r: r.url.endswith("/open")) as response:
            loc("#newThread").click()
        assert response.value.ok
        launch.assert_called_once()
        loc("#copyInstruction").wait_for()
    with store._connect() as db:
        row = db.execute("SELECT * FROM action_runs WHERE action='desktop'").fetchone()
        directory = TaskContextBuilder(store.service).folder(ref, db) / row["scope"]
    (directory / "outputs" / "实验三报告初稿.md").write_text(
        "# 实验三\n\n测量数据与误差分析", encoding="utf8"
    )
    monitor = Monitor(TaskAPI(store, True).actions)
    monitor.scan()
    p.wait_for_timeout(2200)
    monitor.scan()
    assert store.service.get(ref).status == "review"
    loc("#progress [data-result]").first.wait_for(timeout=16000)
    scroll("#progress")
    snap("review", subject="#progress")
    loc("#progress [data-result]").first.click()
    loc("[data-review]").first.wait_for()
    snap("result", subject="#progress")
    loc("#close").click()
    go("workspaces")
    loc("[data-ws-dim=disk]").click()
    loc(".ws-row").first.wait_for()
    snap("work")
    go("sources")
    if loc("#close").is_visible():
        loc("#close").click()
    snap("settings")
    desktop(store, frames)


def record(frames):
    from bridge.storage import InboxStore
    from bridge.task_workspace import TaskContextBuilder
    from bridge.mobile_todo_server import create_mobile_server
    from playwright.sync_api import sync_playwright

    store = InboxStore()
    ref = seed(store)

    path = Path(os.environ["TEMP"]) / "实验三原始测量表.csv"
    path.write_bytes(b"x,y\n1,2\n2,4")
    TaskContextBuilder(store.service).attach(ref, path, store.service.get(ref).revision)
    token = secrets.token_urlsafe(25)
    server = create_mobile_server(
        port=0,
        store=store,
        token=token,
        local=True,
        ui_html_path=ROOT / "bridge/workbench.html",
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        browsers = BUILD / "video-tools" / "browsers"
        bundled = any(
            browsers.glob("chromium_headless_shell-*/**/chrome-headless-shell.exe")
        )
        if bundled:
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(browsers)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=None if bundled else str(EDGE))
            p = browser.new_page(
                viewport={"width": 1920, "height": 1080},
                device_scale_factor=1.6,
                locale="zh-CN",
            )
            origin = f"http://127.0.0.1:{server.server_port}/"
            p.route(
                "**/*",
                lambda route: route.continue_()
                if route.request.url.startswith(origin)
                else route.abort(),
            )
            errors = []
            p.on("pageerror", lambda exc: errors.append(type(exc).__name__))
            p.set_default_timeout(15000)
            p.goto(origin + "?k=" + token)
            loc = p.locator("#quickText")
            loc.wait_for()
            capture(store, p, frames, ref)
            browser.close()
            assert not errors, f"Browser errors: {len(errors)}"
    finally:
        server.shutdown()
        server.server_close()


FPS = 30
SIZE = (1920, 1080)
FADE = 11  # Nearest whole-frame dissolve to 0.35 seconds at 30 fps.
# Each entry holds a screenshot for an exact number of frames. Dissolves
# consume the incoming shot's first frames, keeping the cue points fixed.
PROGRAM = [
    ("", [("intro", 135, "")]),
    (
        "01   今日专注",
        [
            *(
                (f"today{i}", 30, "把组会汇报拆成三步，先用五分钟筛选图表")
                for i in range(4)
            ),
            ("done", 45, "完成第一步，进度随之更新"),
            ("next", 45, "接着用 25 分钟整理实验结果"),
        ],
    ),
    (
        "02   快录与日常",
        [
            *(
                (
                    f"q{i}",
                    12 if i == 0 else 43 if i == 14 else 5,
                    "一句话写下任务、截止时间和子任务",
                )
                for i in range(15)
            ),
            ("saved", 39, "按下回车，任务就进了清单"),
            ("tasks", 51, "回到清单，查看刚刚创建的任务"),
            ("daily", 48, "每天要做的事，放在日常打卡里"),
            ("checked", 48, "读完论文，点一下打卡"),
            ("r0", 15, "每周三晚上七点，提醒自己参加组会"),
            ("r1", 15, "每周三晚上七点，提醒自己参加组会"),
            ("r2", 54, "每周三晚上七点，提醒自己参加组会"),
        ],
    ),
    (
        "03   课表与考试",
        [
            ("school", 120, "打开本周课表，查看上课时间和教室"),
            ("exam", 105, "从考试安排出发，单独规划复习任务"),
        ],
    ),
    (
        "04   证据与交付",
        [
            ("proof", 120, "回到微信和 QQ 原文，核对报告要求"),
            ("materials", 96, "勾选相关片段和测量表，限定交接范围"),
            ("files", 99, "工作、验收、交付与平台提交，分别记录"),
        ],
    ),
    (
        "05   工作区与交接",
        [
            ("work", 105, "按身份、日期和任务名，找到实验报告工作区"),
            ("send", 105, "选择交接目标，为这次交接创建独立快照"),
            ("review", 90, "发现报告初稿后，任务进入待验收"),
            ("result", 105, "核对成果，再决定验收或退回"),
            ("settings", 105, "在设置里分别管理消息来源与校园服务"),
        ],
    ),
    (
        "桌面微浮条",
        [
            *(
                (name, 30, "留在桌面，也能看见当前步骤和剩余时间")
                for name in ("pill", "tick0", "tick1", "tick2")
            ),
            *(
                (name, 30, "点开「常」，直接查看和打卡今日日常")
                for name in ("habit", "open0", "open1", "open2")
            ),
        ],
    ),
    ("", [("outro", 150, "")]),
]
KEYS = ("intro", "today1", "r2", "school", "proof", "work", "open1", "outro")


@lru_cache(None)
def font(size, bold=False):
    return ImageFont.truetype(
        "C:/Windows/Fonts/msyh" + ("bd" if bold else "") + ".ttc", size
    )


def label(draw, x, y, text, size, color, bold=False, anchor="mm"):
    face = font(size, bold)
    left, top, right, bottom = draw.textbbox((x, y), text, font=face, anchor=anchor)
    if not (54 <= left < right <= 1866 and 36 <= top < bottom <= 1044):
        raise ValueError("Text outside safe area")
    draw.text((x, y), text, font=face, fill=color, anchor=anchor)


@lru_cache(None)
def background(dark):
    ramp = (
        Image.linear_gradient("L")
        .rotate(55, expand=True)
        .crop((92, 92, 264, 264))
        .resize(SIZE)
    )
    start, end = ("#062c4d", "#0c4b7c") if dark else ("#f6faff", "#ccdfef")
    return ImageOps.colorize(ImageOps.autocontrast(ramp), start, end)


def card(outro):
    im = background(True).copy()
    d = ImageDraw.Draw(im, "RGBA")
    # Fine concentric arcs echo the focus timer without using a logo asset.
    for x, y in [(0, 1080), (1920, 0)]:
        for radius in range(250, 720, 80):
            d.ellipse(
                (x - radius, y - radius, x + radius, y + radius),
                outline=(164, 224, 255, 29),
                width=2,
            )
    d.rounded_rectangle((917, 251, 1003, 259), 4, fill="#79dded")
    if outro:
        label(d, 960, 397, "从课程安排到科研交付", 84, "white", True)
        label(d, 960, 521, "数据留在本地，材料按需交接，成果由你验收", 40, "#def3ff")
        label(
            d,
            960,
            704,
            "MIT 开源 · Windows v4.0.0 一键安装（支持选盘与数据迁移）",
            32,
            "#cde9ff",
        )
        label(d, 960, 792, "github.com/BACKt2049/course-workbench", 38, "#8be8f4", True)
    else:
        label(d, 960, 403, "北洋工作台 · Course Workbench v4.0.0", 76, "white", True)
        label(d, 960, 543, "本地优先 · 只读安全 · 校园与科研任务中枢", 43, "#d5eeff")
        tags = ["微信/QQ/企微三端只读", "天大教务与知到融合", "多 Agent 隔离交接"]
        widths = [round(font(30).getlength(t)) + 84 for t in tags]
        x = (1920 - sum(widths) - 48) // 2
        for text, w in zip(tags, widths):
            d.rounded_rectangle(
                (x, 682, x + w, 764),
                41,
                fill=(255, 255, 255, 20),
                outline=(185, 236, 255, 102),
                width=2,
            )
            label(d, x + w // 2, 721, text, 30, "white")
            x += w + 24
    return im


def panel(canvas, src, center, bounds, pad=0):
    scaled = ImageOps.contain(src, bounds, method=Image.Resampling.LANCZOS)
    if pad:
        scaled = ImageOps.expand(scaled, pad, fill="white")
    w, h = scaled.size
    x, y = center[0] - w // 2, center[1] - h // 2
    if x < 48 or y < 32 or x + w > 1872 or y + h > 938:
        raise ValueError("Panel outside safe area")
    mask = Image.new("L", (w, h))
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1), 22, fill=255)
    shadow = Image.new("L", SIZE)
    shadow.paste(mask, (x, y + 18))
    canvas.paste(
        "#123c63",
        (0, 0, *SIZE),
        shadow.filter(ImageFilter.GaussianBlur(30)).point(lambda v: v * 0.21),
    )
    canvas.paste(scaled, (x, y), mask)


def caption(im, chapter, line):
    d = ImageDraw.Draw(im, "RGBA")
    tag = round(font(29, True).getlength(chapter)) + 62
    w = tag + round(font(34).getlength(line)) + 84
    x = 960 - w // 2
    d.rounded_rectangle((x, 947, x + w, 1033), 43, fill=(4, 37, 65, 240))
    d.rounded_rectangle((x + 10, 957, x + tag + 10, 1023), 33, fill="#125885")
    label(d, x + 10 + tag // 2, 988, chapter, 29, "#d2fbff", True)
    label(d, x + tag + 43, 988, line, 34, "white", anchor="lm")


# These are editorial callouts outside the unmodified controls.
DETAILS = {
    "proof": ("来源证据", "三条原文，逐项核对", "完整报告   /   误差分析   /   PDF"),
    "materials": ("交接材料", "只带上选中的内容", "三段原文与一份测量表"),
    "files": (
        "独立状态",
        "交付需要单独确认",
        "工作完成   /   成果验收\n实际交付   /   平台提交",
    ),
    "send": ("多 Agent 交接", "每次交接，独立快照", "本次演示选择本地文件夹"),
    "review": ("成果回收", "初稿已生成", "检测到文件后，等待人工验收"),
    "result": ("人工验收", "决定权在你", "验收通过与实际交付分别记录"),
}


def render(frames, name, chapter, line):
    if not chapter:
        return card(name == "outro")
    im = background(False).copy()
    with Image.open(frames / f"{name}.png") as pic:
        src = pic.convert("RGB")
    d = ImageDraw.Draw(im)
    if name in DETAILS:
        eyebrow, title, body = DETAILS[name]
        label(d, 136, 347, eyebrow, 32, "#126593", True, "lm")
        label(d, 136, 452, title, 56, "#062c4d", True, "lm")
        for i, row in enumerate(body.splitlines()):
            label(d, 136, 556 + 58 * i, row, 32, "#395e78", anchor="lm")
        panel(im, src, (1320, 486), (890, 780), 38)
    elif name in ("today2", "today3", "done", "next"):
        label(d, 960, 156, "此刻专注", 50, "#062c4d", True)
        panel(im, src, (960, 522), (1450, 640), 16)
    elif name == "tasks":
        label(d, 960, 96, "任务清单", 50, "#062c4d", True)
        panel(im, src, (960, 538), (1420, 728), 24)
    elif chapter == "桌面微浮条":
        label(d, 960, 119, "桌面微浮条", 50, "#062c4d", True)
        # Anchor the top edge when the drawer unfolds.
        panel(im, src, (960, 301 + round(src.height * 600 / src.width)), (1200, 650), 8)
    elif name.startswith("q") or name == "saved":
        label(d, 960, 256, "快速记录", 58, "#062c4d", True)
        label(d, 960, 350, "Ctrl + K", 32, "#126593", True)
        if name == "saved":
            with Image.open(frames / "q14.png") as entered:
                panel(im, entered.convert("RGB"), (960, 563), (1450, 350), 32)
            panel(im, src, (960, 778), (860, 90))
        else:
            panel(
                im,
                src,
                (960, 492 + round(src.height * 725 / src.width)),
                (1450, 350),
                32,
            )
    elif name in ("daily", "checked", "r0", "r1", "r2"):
        label(d, 960, 105, "日常打卡", 50, "#062c4d", True)
        panel(im, src, (960, 540), (1420, 686), 12)
    elif name == "work":
        # Use the populated area of the 1920 CSS-pixel workspace view.
        src = src.crop(tuple(round(v * src.width / 1920) for v in (348, 0, 1812, 516)))
        label(d, 960, 119, "文件与工作区", 50, "#062c4d", True)
        panel(im, src, (960, 524), (1720, 740))
    else:
        if name in ("today0", "today1"):
            # End above the calendar legend, which only starts at the fold.
            src = src.crop((0, 0, src.width, round(src.height * 1071 / 1080)))
        panel(im, src, (960, 480), (1584, 892))
    caption(im, chapter, line)
    return im


def compose(frames, ffmpeg):
    # Encode holds as timed PNGs so long static shots need no duplicated raw frames.
    playlist = frames / "shots.ffconcat"
    entries = ["ffconcat version 1.0"]
    cues = {}
    position = 0

    def hold(im, count):
        nonlocal position
        filename = f"frame{position:05}.png"
        im.save(frames / filename, compress_level=1)
        entries.extend(
            [
                f"file {filename}",
                f"option framerate {FPS}",
                f"duration {count / FPS:.9f}",
            ]
        )
        position += count

    last = Image.new("RGB", SIZE)
    for chapter, shots in PROGRAM:
        print(f"{position / FPS:05.2f}  {chapter or shots[0][0]}", flush=True)
        for i, (name, count, line) in enumerate(shots):
            if name in KEYS:
                cues[name] = (position + count // 2) / FPS
            current = render(frames, name, chapter, line)
            dissolve = FADE if not i or name in ("today2", "daily", "settings") else 0
            for j in range(dissolve):
                u = (j + 1) / (dissolve + 1)
                hold(Image.blend(last, current, u * u * (3 - 2 * u)), 1)
            if name == "outro":
                hold(current, count - dissolve - 21)
                black = Image.new("RGB", SIZE)
                for j in range(21):
                    hold(Image.blend(current, black, (j + 1) / 21), 1)
            else:
                hold(current, count - dissolve)
            last = current
    playlist.write_text("\n".join(entries) + "\n", encoding="ascii")
    movie = frames / MOVIE.name
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(playlist),
            "-vf",
            f"fps={FPS},scale=out_color_matrix=bt709:out_range=tv,"
            "format=yuv420p,setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709",
            "-c:v",
            "libx264",
            "-crf",
            "18",
            "-preset",
            "medium",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(movie),
        ],
        check=True,
    )

    # Decode the entire stream and fail before publishing a short/invalid render.
    result = subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-xerror",
            "-i",
            str(movie),
            "-progress",
            "pipe:1",
            "-f",
            "null",
            "-",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    decoded = dict(row.split("=", 1) for row in result.stdout.splitlines())
    if int(decoded["frame"]) != position:
        raise RuntimeError(f"Expected {position} frames, decoded {decoded['frame']}")
    keys = OUT / "demo_keyframes"
    keys.mkdir(parents=True, exist_ok=True)
    stills = []
    for i, name in enumerate(KEYS, 1):
        still = frames / f"{i:02}_{name}.png"
        subprocess.run(
            [
                ffmpeg,
                "-v",
                "error",
                "-ss",
                str(cues[name]),
                "-i",
                str(movie),
                "-frames:v",
                "1",
                "-update",
                "1",
                str(still),
            ],
            check=True,
        )
        with Image.open(still) as image:
            assert image.size == SIZE
            image.verify()
        stills.append(still)
    movie.replace(MOVIE)
    for still in stills:
        still.replace(keys / still.name)
    print(f"{position} frames, {position / FPS:.2f} s, {MOVIE.stat().st_size} bytes")


def main():
    BUILD.mkdir(exist_ok=True)
    temp = tempfile.TemporaryDirectory(prefix="video-", dir=BUILD)
    try:
        frames = Path(temp.name)
        isolate(frames)
        sys.path.insert(0, str(BUILD / "video-tools"))
        import imageio_ffmpeg

        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        record(frames)
        compose(frames, ffmpeg)
    finally:
        # On Windows a file scanner can briefly hold a just-encoded frame open.
        for attempt in range(7):
            try:
                temp.cleanup()
                break
            except PermissionError as exc:
                if getattr(exc, "winerror", None) != 32 or attempt == 6:
                    raise
                time.sleep(0.1 * 2**attempt)


if __name__ == "__main__":
    main()
