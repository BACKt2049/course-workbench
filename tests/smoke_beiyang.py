"""Run with python -m tests.smoke_beiyang or from the repo with PYTHONPATH=.
Headless smoke check of the actual local host. Uses only an isolated fixture.
"""

import os
from pathlib import Path
import secrets
import tempfile
import threading
from unittest.mock import patch

from playwright.sync_api import Error, sync_playwright


def check_text_contrast(browser):
    """Check computed colors, including arbitrary light custom role colors."""
    samples = '''<div class="panel task-list">
      <input placeholder="搜索"><button class="primary add-btn">保存</button>
      <div class="days"><button class="out">29</button><button aria-pressed="true">1</button></div>
      <div id="list"><div class="row by-finished task-card done">
      <button class="body task-body"><strong class="task-title">已完成</strong>
      <span class="task-detail">要求</span><span class="by-role" style="--role:#fff800">身份</span></button>
      </div></div><div class="cp-card"><small class="cp-muted">课程</small></div>
      <div class="cp-dates"><button aria-pressed="true">今天</button></div>
      <button class="cp-block tone7"><b>考试</b></button>
      <span class="tag high">优先</span></div>'''
    for sheet, theme in [("workbench","light"), ("mobile","light"), ("mobile","dark")]:
        page = browser.new_page()
        try:
            focus = """<section id="focusHero"><div class="focus-summary">
              <strong>此刻专注</strong><span class="focus-chip">正在计时</span>
              <span class="soon">04:59</span><span class="late">超时</span>
              <div class="focus-clock"><small>距截止</small></div>
              <button>完成子任务</button><button class="primary">暂停</button>
              </div></section><div id="quickPreview"><span>截止</span></div>
              <button class="timer-badge">▶ 00:25:00</button>
              <button class="timer-badge">⏱ 专注</button>
              <span class="due-countdown">01:00:00</span><span class="due-countdown soon">04:50</span>
              <span class="due-countdown late">超时</span><div id="connBanner"><span>重新连接</span></div>
              <div id="timerDetail"><span class="focus-warning">仍待交付</span></div>"""
            markup = samples + (focus if sheet == "workbench" else "")
            page.set_content('<html data-theme="'+theme+'"><body>'+markup+'</body></html>')
            for name in ("theme", sheet, "campus"):
                page.add_style_tag(path=f"bridge/tju/{name}.css")
            checks = page.evaluate("""() => {
                const ctx = document.createElement('canvas').getContext('2d', {willReadFrequently:true});
                const lum = color => {
                    ctx.fillStyle = color;
                    ctx.fillRect(0,0,1,1);
                    return [...ctx.getImageData(0,0,1,1).data].slice(0,3)
                      .map(v=>v/255).map(v=>v<=.04045?v/12.92:((v+.055)/1.055)**2.4)
                      .reduce((sum,v,i)=>sum+v*[.2126,.7152,.0722][i],0);
                };
                return [...document.querySelectorAll('input,button:not(.body),strong,span,small,b')].map(el=>{
                    let p=el;
                    while(p.parentElement && getComputedStyle(p).backgroundColor==='rgba(0, 0, 0, 0)')p=p.parentElement;
                    const a=lum(getComputedStyle(p).backgroundColor);
                    const b=lum(getComputedStyle(el, el.matches('input')?'::placeholder':null).color);
                    return [el.className || el.tagName, (Math.max(a,b)+.05)/(Math.min(a,b)+.05)];
                });
            }""")
            assert min(v for _,v in checks) >= 4.5, (sheet, theme, [x for x in checks if x[1]<4.5])
            print("PASS contrast", sheet, theme, len(checks), round(min(v for _,v in checks),2))
        finally:
            page.close()


def check_focus(page, store):
    page.evaluate("()=>go('today')")
    page.keyboard.press("Control+k")
    text = page.locator("#quickText")
    assert text.evaluate("e=>document.activeElement===e")
    text.fill("周五20:00 写 C/C++ 实验 /25m 调试")
    assert page.locator("#quickPreview span").all_text_contents() == [
        "截止 周五 20:00", "子任务 1: 调试 25m",
    ]
    text.fill("周五20:00 物理实验三 /25m 看模板 /45m 写报告")
    assert page.locator("#quickPreview span").all_text_contents() == [
        "截止 周五 20:00", "子任务 1: 看模板 25m", "子任务 2: 写报告 45m",
    ]
    with page.expect_response("**/api/v1/tasks/quick") as response:
        text.press("Enter")
    created = response.value.json()
    ref = created["task"]["task_uuid"]
    assert store.service.get(ref).source_title == "工作台快录"
    assert [s["duration_seconds"] for s in created["subtasks"]] == [1500, 2700]
    hero = page.locator("#focusHero")
    hero.locator("h2").filter(has_text="物理实验三").wait_for()
    assert text.input_value() == ""
    hero.locator("[data-timer=start]").click()
    hero.locator("[data-timer=pause]").wait_for()
    page.wait_for_function("()=>document.querySelector('#focusHero .focus-current [data-seconds]').textContent!=='25:00'")
    hero.locator("[data-timer=pause]").click()
    hero.locator("[data-timer=start]").wait_for()
    assert page.evaluate("async()=>!(await api('timer/state')).running")
    page.evaluate("""()=>Object.defineProperty(window,'documentPictureInPicture',{
        configurable:true,value:undefined}) && true""")
    hero.locator("[data-timer=pip]").click()
    page.locator("#notice").filter(has_text="不支持网页置顶小窗").wait_for()
    page.evaluate("""()=>Object.defineProperty(window,'documentPictureInPicture',{
        configurable:true,value:{requestWindow:async()=>window.open('about:blank')}}) && true""")
    with page.expect_popup() as popup:
        hero.locator("[data-timer=pip]").click()
    pip = popup.value
    pip.set_default_timeout(7000)
    pip.set_viewport_size({"width":392,"height":230})
    pip.locator("[data-timer=next]").click()
    assert hero.locator("h2").inner_text() != "物理实验三"
    pip.locator("[data-timer=prev]").click()
    pip.locator("[data-timer=start]").click()
    hero.locator("[data-timer=pause]").wait_for()
    assert pip.locator("progress").count() == 2
    pip.close()
    assert page.evaluate("async()=>(await api('timer/state')).running.task_id") == ref
    page.locator(f"#list .timer-badge[data-timer-id='{ref}']").click()
    hero.locator("[data-timer=start]").wait_for()
    page.set_viewport_size({"width":390,"height":844})
    assert page.evaluate("()=>document.documentElement.scrollWidth<=innerWidth")
    hero.locator("[data-timer=open]").click()
    panel = page.locator("#timerDetail")
    add = panel.locator("[data-op=add]")
    add.locator("[data-min='5']").click()
    add.locator("[name=name]").fill("排版")
    add.locator("[name=name]").press("Enter")
    row = panel.locator("li").filter(has_text="排版")
    row.locator("[data-timer=edit]").click()
    row.locator("[name=name]").fill("检查格式")
    row.locator("[name=minutes]").fill("10")
    row.locator("[name=minutes]").press("Enter")
    row = panel.locator("li").filter(has_text="检查格式")
    row.locator("[data-timer=up]").click()
    panel.locator("li").nth(1).filter(has_text="检查格式").wait_for()
    row.locator("[draggable]").drag_to(panel.locator("li").first)
    panel.locator("li").first.filter(has_text="检查格式").wait_for()
    assert "10:00" in row.inner_text()
    row.locator("[data-timer=complete]").click()
    row.locator("[data-timer=restore]").wait_for()
    assert panel.evaluate("e=>e.scrollWidth<=e.clientWidth")
    page.locator("#f-notes").fill("保留编辑")
    add.locator("[name=name]").fill("未添加")
    page.evaluate("""async ref=>{
        const {task,subtasks}=await api('tasks/'+ref);
        await api('tasks/'+ref+'/subtasks','POST',{action:'start',
            expected_revision:task.revision,subtask_id:subtasks[1].subtask_id});
        await pollWorkbench();
    }""", ref)
    panel.locator("[data-timer=pause]").wait_for()
    assert page.locator("#f-notes").input_value() == "保留编辑"
    assert add.locator("[name=name]").input_value() == "未添加"
    # Counterexample: saving draft after remote subtask change must surface 409 conflict without losing draft
    with page.expect_response(lambda r: r.request.method == "PATCH") as conflict:
        page.locator("#save").click()
    assert conflict.value.status == 409
    page.locator("#reloadTask").wait_for()
    assert page.locator("#f-notes").input_value() == "保留编辑"
    page.locator("#reloadTask").click()
    page.locator("#reloadTask").wait_for(state="detached")
    assert page.locator("#f-notes").input_value() == ""
    page.locator("#close").click()
    page.locator("#drawer").wait_for(state="hidden")
    # Counterexample: invalid quick capture keeps user text instead of wiping it
    page.set_viewport_size({"width": 1440, "height": 940})
    text.fill("报告 /0m 测试")
    with page.expect_response("**/api/v1/tasks/quick") as bad_quick:
        text.press("Enter")
    assert bad_quick.value.status == 400
    assert text.input_value() == "报告 /0m 测试"
    text.fill("")
    # Counterexample: completing all subtasks on a delivery-required task keeps delivery pending & shows warning
    from bridge.task_service import now

    delivery_task, _ = store.service.create(
        title="需交付实验报告", source_platform="manual", requires_delivery=True, scheduled_date=now()[:10]
    )
    page.locator("#refresh").click()
    page.locator(f"#list .body[data-task='{delivery_task.task_uuid}']").click()
    panel.locator("[data-op=add] [name=name]").fill("写完终稿")
    panel.locator("[data-op=add] [name=name]").press("Enter")
    panel.locator("li").filter(has_text="写完终稿").locator("[data-timer=complete]").click()
    panel.locator(".focus-warning").filter(has_text="仍待实际交付").wait_for()
    after_delivery = store.service.get(delivery_task.id)
    assert after_delivery.status == "done" and after_delivery.delivery_status == "pending" and not after_delivery.finished
    page.locator("#close").click()
    page.locator("#drawer").wait_for(state="hidden")
    print("PASS quick capture, live clock, PiP controls/close/fallback, inline timer, drag, edit, remote sync, drafts & counterexamples")


def check_recovery_and_focus(page, store):
    from datetime import timedelta
    from bridge.timer_engine import now_beijing

    due = (now_beijing() + timedelta(minutes=4)).strftime("%Y-%m-%d %H:%M:%S")
    task, _ = store.service.create(title="限时阅读", deadline=due, timezone="Asia/Shanghai")
    ref = task.task_uuid
    for view in ("today", "tasks"):
        page.evaluate("view=>go(view)", view)
        assert page.locator("#focusHero").is_visible()
        assert page.locator("#focusHero.focus-compact").count() == int(view == "tasks")
    page.locator("#search").fill("限时阅读")
    chip = page.locator(f".due-countdown[data-timer-id='{ref}'].soon")
    chip.wait_for()
    first = chip.inner_text()
    page.wait_for_function("first=>document.querySelector('.due-countdown').textContent!==first", arg=first)
    page.locator(f"#list [data-timer-id='{ref}'][data-timer=quick_start]").click()
    page.locator(f"#focusHero [data-timer-id='{ref}'] [data-timer=pause]").wait_for()
    assert page.locator("#focusHero h2").inner_text() == task.title
    running = page.evaluate("async()=>(await api('timer/state')).running")
    assert running["task_id"] == ref and running["duration_seconds"] == 1500
    page.locator(f"#list [data-timer-id='{ref}'][data-timer=pause]").click()
    page.locator(f"#list [data-timer-id='{ref}'][data-timer=start]").wait_for()
    empty, _ = store.service.create(title="专注卡测试")
    page.evaluate("ref=>{focusUI.prefer(ref);return load()}", empty.task_uuid)
    page.locator("#focusHero [data-timer=quick_start]").click()
    page.locator("#focusHero [data-timer=pause]").wait_for()
    assert page.evaluate("async()=>(await api('timer/state')).running.task_id") == empty.task_uuid
    for prefix in ("task/", "embedded/task/"):
        page.goto(page.url.split("#")[0] + "#" + prefix + ref)
        page.reload()
        page.locator("#drawer").wait_for()
        assert page.locator("#f-title").input_value() == task.title
        assert not page.locator("#materials").evaluate("e=>e.open")
        page.locator("#close").click()
        page.locator("#drawer").wait_for(state="hidden")
    # Simulate a failed fetch without generating a browser-level network console error.
    page.evaluate("""() => {
      window.originalFetch = window.fetch;
      window.delays = [];
      const schedule = window.setTimeout;
      window.setTimeout = (fn,ms,...args) => {
        if (fn === reconnect) delays.push(ms);
        return schedule(fn,ms,...args);
      };
      window.attempts = 0;
      window.fetch = (url, opts) => {
        if (url.endsWith('/version')) {
          attempts++;
          return Promise.reject(new TypeError('offline'));
        }
        return originalFetch(url,opts);
      };
      return pollWorkbench();
    }""")
    page.locator("#connBanner").wait_for()
    page.evaluate("async()=>{for(let i=0;i<8;i++)await pollWorkbench()}")
    assert page.evaluate("attempts") == 1 and not page.locator("#notice").inner_text()
    page.evaluate("""() => {
      window.fetch = (url,opts) => url.endsWith('/version') ?
          Promise.resolve(new Response('{}',{status:401})) : originalFetch(url,opts);
      document.querySelector('#reconnect').click();
    }""")
    page.locator("#connBanner").filter(has_text="会话已刷新").wait_for()
    assert not page.locator("#notice").inner_text()
    page.locator("#reconnect").click()
    page.wait_for_function("()=>delays.length===3")
    assert page.evaluate("delays") == [2500, 5000, 10000]
    page.evaluate("()=>{window.fetch=originalFetch}")
    with page.expect_response("**/api/v1/tasks", timeout=15000):
        page.locator("#connBanner").wait_for(state="hidden", timeout=15000)
    assert page.evaluate("failures===0")
    print("PASS both heroes, live due, quick start 1500s, task routes, offline/401 backoff and full recovery")


def check_routine_preview(page):
    page.evaluate("()=>go('today')")
    field = page.locator("#routineCard [data-rt-quick] input")
    chips = page.locator("#routineCard .rt-preview span")
    for text, expected in (
        ("每天喝2杯水", ["每天", "时间不限", "2杯", "不弹通知"]),
        ("每周三 14:30 开组会", ["每周三", "14:30", "1次", "提前 15 分钟提醒"]),
        ("工作日 22:00 复盘", ["工作日", "22:00", "1次", "提前 15 分钟提醒"]),
        ("每周一三五跑步", ["每周一、三、五", "时间不限", "1次", "不弹通知"]),
    ):
        field.fill(text)
        assert chips.all_text_contents() == expected
    page.evaluate("()=>load()")
    assert field.input_value() == text and chips.count() == 4
    page.evaluate("()=>go('routines')")
    manager = page.locator("#list [data-rt-quick] input")
    manager.fill("每天")
    with page.expect_response("**/api/v1/routines") as failure:
        manager.press("Enter")
    assert failure.value.status == 400
    page.locator("#notice").filter(has_text="请核对").wait_for()
    assert manager.input_value() == "每天"
    manager.fill("每天喝2杯水")
    manager.press("Enter")
    page.locator("#list .rt-row").filter(has_text="喝2杯水").wait_for()
    assert not manager.input_value() and not page.locator("#list .rt-preview span").count()
    print("PASS Routine previews, refresh, rejected draft and successful reset")


def run():
    with tempfile.TemporaryDirectory() as temp:
        os.environ.update(
            WECHAT_BRIDGE_DATA_DIR=temp, QQ_TODO_HOME=temp + "/qq", WECOM_TODO_HOME=temp + "/wecom"
        )
        from bridge.storage import InboxStore
        from bridge.mobile_todo_server import create_mobile_server
        from bridge.task_service import now

        store = InboxStore()
        from bridge.campus import model
        from datetime import timedelta

        today = model.clock().date()
        monday = today - timedelta(days=today.weekday())
        with store.service.transaction() as db:
            lessons = [
                dict(
                    id=str(i),
                    name=name,
                    teacher="示例教师",
                    weekday=today.isoweekday(),
                    room=room,
                    start=start,
                    end=end,
                    weeks="1-16",
                    parity="每周",
                    src="tju",
                )
                for i, (name, start, end, room) in enumerate(
                    [
                        ("数据结构", "10:25", "12:00", "计算机楼 305"),
                        ("工程制图", "13:30", "15:05", "北洋园 A202"),
                    ]
                )
            ]
            model.apply_snapshot(
                store.service,
                db,
                dict(
                    termStart=(monday - timedelta(weeks=14)).isoformat(),
                    courses=lessons,
                    exams=[
                        dict(
                            courseName="离散数学",
                            courseId="201",
                            time=(today + timedelta(days=8)).isoformat() + " 15:00",
                            type="期末考试",
                            place="B203",
                        )
                    ],
                ),
                "tju",
                "fixture",
            )
        done, _ = store.service.create(
            title="核对期末考试时间", source_platform="manual", source_title="个人计划"
        )
        store.service.change(done.id, "complete")
        for name, origin, platform, roles in [
            ("完成学友导师活动总结", "学友导师群", "wechat", ["mentor"]),
            ("提交软件工程实验报告", "软件工程", "course", ["student"]),
            ("整理创新竞赛答辩材料", "项目组", "qq", ["research"]),
            ("预约图书馆研讨室", "手动新建", "manual", ["life"]),
        ]:
            task, _ = store.service.create(
                title=name,
                source_title=origin,
                source_platform=platform,
                scheduled_date=now()[:10],
                initiator="王老师" if platform == "wechat" else "",
                requires_delivery=platform == "wechat",
            )
            with store.service.transaction() as db:
                db.executemany(
                    "INSERT OR IGNORE INTO task_roles VALUES(?,?)", [(task.task_uuid, r) for r in roles]
                )
        token = secrets.token_urlsafe(25)
        server = create_mobile_server(
            port=0, store=store, token=token, local=True, ui_html_path=Path("bridge/workbench.html")
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        out = Path(temp) / "output/playwright"
        out.mkdir(exist_ok=True, parents=True)
        try:
            with sync_playwright() as pw, patch("bridge.wechat_db_client.WeChatDBClient") as client:
                client.return_value.get_status.return_value = {"selfWxid": "fixture", "workbenchVersion": 4}
                client.return_value.list_sessions.return_value = [
                    {"username": "x@chatroom", "nickname": "导师群"},
                    {"username": "y", "nickname": "同学"},
                ]
                channel = os.getenv("PLAYWRIGHT_CHANNEL")
                executable = os.getenv("PLAYWRIGHT_EXECUTABLE_PATH") or None
                try:
                    browser = pw.chromium.launch(
                        channel=None if (executable or channel == "bundled") else channel,
                        executable_path=executable,
                        headless=True,
                    )
                except Error:
                    if executable or channel or os.name != "nt":
                        raise
                    browser = pw.chromium.launch(channel="msedge", headless=True)
                check_text_contrast(browser)
                page = browser.new_page(viewport={"width": 1440, "height": 940})
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                network_conflicts=[]
                def capture_console(message):
                    if message.type!="error":
                        return
                    if message.text.startswith("Failed to load resource:") and ("409" in message.text or "400" in message.text):
                        network_conflicts.append(409 if "409" in message.text else 400)
                    else:
                        errors.append(message.type)
                page.on("console",capture_console)
                page.set_default_timeout(7000)
                try:
                    reference = Path("demo/北洋工作台体验版.html")
                    if reference.is_file():
                        page.goto(reference.resolve().as_uri())
                        page.screenshot(path=out / "reference.png")
                    page.goto(f"http://127.0.0.1:{server.server_port}/?k={token}")
                    page.locator("[data-handoff]").first.wait_for()
                    assert page.locator(".by-lesson").count() == 2
                    assert "离散数学" in page.locator("#campusHome").inner_text()
                    page.screenshot(path=out / "today.png")
                    page.locator("[data-state=done]").click()
                    assert page.locator("#list .row").count() == 1
                    page.locator("[data-state=pending]").click()
                    assert page.locator("#list .row").count() == 4
                    page.locator("[data-state=all]").click()
                    page.locator("#list .row").filter(has_text="预约图书馆研讨室").locator(
                        "[data-handoff]"
                    ).click()
                    page.locator("#newThread").wait_for()
                    assert "预约图书馆研讨室" in page.locator("#workspacePath").inner_text()
                    assert page.locator("#f-target option").count() == 9
                    page.locator("#f-target").select_option("clipboard")
                    assert page.locator("#newThread").inner_text() == "复制交接指令"
                    assert page.locator("#nav button").count() == 5
                    assert not page.locator("#taskMore").evaluate("e=>e.open")
                    assert not page.locator("#cli").evaluate("e=>e.open")
                    assert page.locator("#f-scheduled_date").get_attribute("type") == "date"
                    assert page.locator("#clock-starts_at").get_attribute("type") == "time"
                    from datetime import date
                    for i, offset in [(1,1), (2,4-date.today().weekday()), (3,None), (0,0)]:
                        page.locator(f"[data-date='{i}']").click()
                        expected = "" if offset is None else (date.today()+timedelta(days=offset)).isoformat()
                        assert page.locator("#f-scheduled_date").input_value() == expected
                    page.locator("#taskMore > summary").click()
                    page.locator("#toggleDelivery").click()
                    page.locator("#confirmDelivery").wait_for()
                    page.locator("#close").click()
                    page.locator("#toggleFilters").click()
                    page.locator("#roleFilter").select_option("mentor")
                    assert page.locator("[data-handoff]").count() == 1
                    with (patch("bridge.win_integration.get_autostart_status",
                                return_value={"enabled": False, "supported": True}),
                          patch("bridge.win_integration.set_autostart",
                                return_value={"ok": True, "enabled": True}) as save):
                        page.locator("#nav [data-view=sources]").click()
                        page.locator("#systemVersion").filter(has_text="本机个人目录").wait_for()
                        with page.expect_response("**/api/v1/system/autostart"):
                            page.locator("#systemAutostart").check()
                        save.assert_called_once_with(True)
                        assert page.locator("#systemAutostart").is_checked()
                    page.locator("#systemDiagnostics").click()
                    page.locator("#detail pre").filter(has_text="database_version").wait_for()
                    page.locator("#close").click()
                    with patch("bridge.updater.check_for_updates", return_value={"ok": False, "error": "timeout"}):
                        page.locator("#systemUpdate").click()
                        page.locator("#systemResult").filter(has_text="检查更新失败").wait_for()
                    with patch("bridge.updater.check_for_updates", return_value={"ok": True, "has_update": False}):
                        page.locator("#systemUpdate").click()
                        page.locator("#systemResult").filter(has_text="已是最新版本").wait_for()
                    page.locator("[data-provider=wechat]").click()
                    page.locator("#directory input").first.check()
                    assert page.locator("#presets button").count()==3
                    assert not page.locator("#advancedScope").evaluate("e=>e.open")
                    page.locator("[data-preset=focus]").click()
                    page.locator("#applyScope").click()
                    page.locator("#drawer").wait_for(state="hidden")
                    with store._connect() as db:
                        assert db.execute("SELECT count(*) FROM selection").fetchone()[0] == 1
                    page.locator("#list [data-source]").first.wait_for()
                    page.locator("#list [data-provider=wechat]").wait_for()
                    page.locator("#list [data-source]").first.click()
                    page.locator("#savePolicy").wait_for()
                    assert page.locator("#f-priority").input_value()=="focus"
                    assert not page.locator("#advancedPolicy").evaluate("e=>e.open")
                    for preset in ("paused","normal"):
                        page.locator(f"[data-preset={preset}]").click()
                        with page.expect_response(lambda r:r.request.method=="PATCH") as saved:
                            page.locator("#savePolicy").click()
                        assert saved.value.ok
                        page.locator("#notice").filter(has_text="规则已保存").wait_for()
                        assert page.locator("#f-collection").input_value()==("on" if preset=="normal" else "paused")
                        assert page.locator("#f-priority").input_value()==("normal" if preset=="normal" else "focus")
                    page.locator("#close").click()
                    page.screenshot(path=out / "providers.png")
                    from bridge import ingestion

                    with store.service.transaction() as db:
                        sid = db.execute("SELECT source_id FROM selection").fetchone()[0]
                        ingestion.stage(
                            db,
                            sid,
                            [
                                dict(
                                    serverId="9007199254740999",
                                    content="请提交一份总结",
                                    sender="王老师",
                                    isSelf=False,
                                    time=now(),
                                )
                            ],
                        )
                    page.locator("#nav [data-view=today]").click()
                    page.locator("#roleFilter").select_option("mentor")
                    page.locator("[data-handoff]").first.click()
                    page.locator("#taskMore > summary").click()
                    page.locator("#linkEvidence summary").click()
                    page.locator("#f-sourceId").select_option(sid)
                    page.locator("#f-messageId").select_option(index=1)
                    page.locator("#confirmLink").click()
                    page.locator("input[name=evidence]").wait_for(state="attached")
                    page.locator("#materials > summary").click()
                    page.locator("#f-detail").fill("自动保存材料要求")
                    assert page.locator("input[name=evidence]").first.is_checked()
                    page.locator("#upload").set_input_files(
                        {"name": "活动模板.txt", "mimeType": "text/plain", "buffer": b"demo"}
                    )
                    page.locator("input[name=file]").wait_for()
                    page.locator("#handoff").evaluate("e=>e.scrollIntoView({block:'start'})")
                    page.screenshot(path=out / "handoff.png")
                    assert "完成学友导师活动总结" in page.locator(".by-requirements").inner_text()
                    page.locator("#f-notes").fill("自动保存的验收要求")
                    page.locator("#taskMore > summary").click()
                    page.locator("input[name=identity][value=life]").check()
                    page.locator("#f-primary").select_option("mentor")
                    # Exercise the target selector and local POST without opening an external app.
                    page.locator("#f-target").select_option("folder")
                    with patch("bridge.handoffs.launch", return_value={"opened": False}) as launch:
                        with page.expect_response(lambda r: r.url.endswith("/open")) as opened:
                            page.locator("#newThread").click()
                        assert opened.value.ok
                        launch.assert_called_once()
                        page.locator("#copyInstruction").wait_for()
                    with store._connect() as db:
                        row = db.execute("SELECT * FROM action_runs WHERE action='desktop'").fetchone()
                        assert row["status"] == "waiting" and row["agent"] == "folder"
                        updated=store.service.get(row["task_id"])
                        assert updated.revision==row["input_revision"]
                        assert (updated.notes,updated.detail)==("自动保存的验收要求","自动保存材料要求")
                        assert db.execute("SELECT count(*) FROM task_roles WHERE task_id=?",(updated.task_uuid,)).fetchone()[0]==2
                        from bridge.task_workspace import TaskContextBuilder
                        directory = TaskContextBuilder(store.service).folder(row["task_id"], db) / row["scope"]
                        assert next((directory / "attachments").glob("*.txt")).read_bytes() == b"demo"
                        assert "请提交一份总结" in (directory / "context/evidence.json").read_text(
                            encoding="utf8"
                        )
                    page.locator("#close").click()
                    page.locator("#nav [data-view=sources]").click()
                    page.locator("#subnav [data-view=roles]").click()
                    page.locator("#addRole").click()
                    page.locator("#f-name").fill("学生会")
                    page.locator("#saveRole").click()
                    page.get_by_text("学生会", exact=True).last.wait_for()
                    page.locator("#nav [data-view=schedule]").click()
                    page.locator("#campus .cp-foot").wait_for()
                    assert "离散数学" in page.locator("#campus").inner_text()
                    page.screenshot(path=out / "schedule.png")
                    page.locator("#nav [data-view=today]").click()
                    page.locator("[data-handoff]").first.wait_for()
                    page.set_viewport_size({"width": 390, "height": 844})
                    page.screenshot(path=out / "narrow.png")
                    assert page.locator("body").evaluate("b=>b.scrollWidth<=b.clientWidth")
                    # Exercise real filesystem registration and both views of the same delivery.
                    from bridge import extraction
                    from bridge.task_api import TaskAPI
                    from bridge.handoffs import Monitor

                    page.set_viewport_size({"width": 1440, "height": 940})
                    page.locator("[data-handoff]").first.click()
                    page.locator("#newThread").wait_for()
                    (directory / "outputs" / "summary.md").write_text("# Summary", encoding="utf8")
                    monitor = Monitor(TaskAPI(store, True).actions)
                    monitor.scan()
                    assert not store.service.related(row["task_id"], "artifacts")
                    page.wait_for_timeout(2100)
                    monitor.scan()
                    assert store.service.get(row["task_id"]).status == "review"
                    page.locator("#progress [data-result]").wait_for(timeout=16000)
                    assert not page.locator("#progress [data-review]").count()
                    page.locator("#progress [data-result]").click()
                    page.locator("#progress [data-accept=yes]").wait_for()
                    page.locator("#close").click()
                    page.locator("#nav [data-view=results]").click()
                    page.locator("#list [data-result]").first.click()
                    page.locator("#progress [data-accept=yes]").click()
                    page.locator("#personalFields .tag").filter(has_text="待交付").wait_for()
                    page.locator("#close").click()
                    page.locator("#nav [data-view=today]").click()
                    pending = page.locator("#list [data-delivery-task]")
                    pending.wait_for()
                    assert pending.get_attribute("data-delivery-task") == row["task_id"]
                    assert store.service.get(row["task_id"]).delivery_status == "pending"
                    with store.service.transaction() as db:
                        account = db.execute(
                            "SELECT account_key FROM sources WHERE source_id=?", (sid,)
                        ).fetchone()[0]
                        ingestion.stage(
                            db,
                            sid,
                            [
                                dict(
                                    serverId="9007199254741001",
                                    replyId="9007199254740999",
                                    content="已提交",
                                    isSelf=True,
                                    sender="我",
                                    time=now(),
                                )
                            ],
                        )
                    result = extraction.run_queue(
                        store,
                        {"account_key": account},
                        {"backend": "ollama", "model": "fixture", "base_url": "http://localhost"},
                        lambda _: [],
                        None,
                    )
                    assert not result["llm_errors"], result["llm_errors"]
                    assert store.service.get(row["task_id"]).delivery_status == "delivered"
                    page.locator("#refresh").click()
                    done = page.locator('#list [data-task="' + row["task_id"] + '"].body')
                    done.wait_for()
                    done.click()
                    page.locator("#taskMore > summary").click()
                    undo = page.locator("#personalFields [data-decision=undo]")
                    undo.wait_for()
                    assert "已提交" in page.locator("#personalFields .note").first.inner_text()
                    page.locator("#personalFields").evaluate("e=>e.scrollIntoView({block:'start'})")
                    page.screenshot(path=out / "delivery.png")
                    undo.click()
                    page.locator("#confirmDelivery").wait_for()
                    assert store.service.get(row["task_id"]).delivery_status == "pending"
                    page.locator("#close").click()
                    pending.click()
                    page.locator("#confirmDelivery").wait_for()
                    page.locator("#close").click()
                    for site in ("tju", "zhs"):
                        page.locator("#nav [data-view=sources]").click()
                        page.locator(f"#list [data-site={site}]").click()
                        login = page.locator(f"#campus [data-campus-site={site}] [data-cp=login]")
                        login.wait_for()
                        assert login.inner_text() == "扫码登录"
                        assert login.evaluate("b=>document.activeElement===b")
                    page.locator("#nav [data-view=sources]").click()
                    page.locator("#zhihu").click()
                    page.locator("#f-title").fill("整理阅读资料")
                    page.locator("#f-url").fill("https://www.zhihu.com/question/1")
                    page.locator("#f-excerpt").fill("学习笔记样例")
                    page.locator("#f-notes").fill("写成读书卡片")
                    page.locator("#articleFile").set_input_files(
                        {"name": "摘记.txt", "mimeType": "text/plain", "buffer": b"sample"}
                    )
                    page.locator("#saveArticle").click()
                    page.locator("#newThread").wait_for()
                    assert page.locator("#f-title").input_value() == "整理阅读资料"
                    page.locator("#materials > summary").click()
                    assert "写成读书卡片" in page.locator(".by-requirements").inner_text()
                    assert page.locator("#handoff input[name=file]").is_checked()
                    page.locator("#close").click()
                    page.locator("#drawer").wait_for(state="hidden")
                    for root, tabs in {
                        "today":["today"],"tasks":["tasks","inbox","archive"],
                        "schedule":["schedule","courses","exams"],"results":["results","runs"],
                        "sources":["sources","platforms","roles","patrols"],
                    }.items():
                        for tab in tabs:
                            page.evaluate("key=>location.hash=key",tab)
                            page.locator(f"#nav [data-view={root}][aria-current]").wait_for()
                            if len(tabs)>1:
                                page.locator(f"#subnav [data-view={tab}][aria-current]").wait_for()
                    page.evaluate("ref=>location.hash='handoff/'+ref",task.task_uuid)
                    page.locator("#newThread").wait_for()
                    assert page.locator("#f-title").input_value()==task.title
                    assert page.locator("#nav [data-view=today]").get_attribute("aria-current")=="page"
                    page.locator("#materials[open]").wait_for()
                    assert page.locator("#materials").evaluate("e=>e.open")
                    page.locator("#close").click()
                    page.locator("#nav [data-view=today]").click()
                    page.locator("#roleFilter").select_option("")
                    for action in ("accept","ignore"):
                        candidate,_=store.service.create(title="临时待确认",decision="candidate")
                        page.locator("#refresh").click()
                        target=page.locator(f"[data-ref='{candidate.task_uuid}'][data-decide={action}]")
                        target.wait_for()
                        assert page.locator("#list .group").count() <= 4
                        target.click()
                        target.wait_for(state="detached")
                        assert store.service.get(candidate.id).decision==("accepted" if action=="accept" else "ignored")
                    page.locator(f".body[data-task='{task.task_uuid}']").click()
                    page.locator("#f-notes").fill("自动保存完成")
                    page.locator("#taskMore > summary").click()
                    page.locator("input[name=identity][value=student]").check()
                    page.locator("[data-action=complete]").click()
                    page.locator("#attention").filter(has_text="待交付").wait_for()
                    assert page.locator("#taskMore").evaluate("e=>e.open")
                    saved=store.service.get(task.task_uuid)
                    assert saved.status=="done" and saved.delivery_status=="pending" and saved.notes=="自动保存完成"
                    with store._connect() as db:
                        assert db.execute("SELECT count(*) FROM task_roles WHERE task_id=?",(task.task_uuid,)).fetchone()[0]==2
                    page.locator("#close").click()
                    page.locator("#drawer").wait_for(state="hidden")
                    page.wait_for_function("()=>!active && !polling")
                    # Inspect the same timer callback without relying on wall-clock alignment.
                    page.evaluate("()=>{polling=true;window.beforePoll=document.querySelector('#list .row')}")
                    requests=[]
                    def capture(req):
                        if req.url.endswith("/api/v1/tasks"):
                            requests.append(req.method)
                    page.on("request",capture)
                    page.evaluate("()=>pollWorkbench()")
                    assert page.evaluate("()=>window.beforePoll===document.querySelector('#list .row')")
                    assert requests==[], requests
                    requests.clear()
                    fresh=store.service.create(title="轮询测试",scheduled_date=now()[:10])[0]
                    page.evaluate("()=>pollWorkbench()")
                    assert requests==["GET"], requests
                    page.remove_listener("request",capture)
                    page.evaluate("()=>{polling=false}")
                    page.locator(f".body[data-task='{fresh.task_uuid}']").click()
                    # Simulate input arriving while the first save request is in flight.
                    path = "**/api/v1/tasks/" + fresh.task_uuid
                    patches = []
                    def edit_while_saving(route):
                        if route.request.method == "PATCH":
                            patches.append(route.request.post_data_json["notes"])
                            if len(patches) == 1:
                                page.locator("#f-notes").fill("保存期间的编辑")
                        route.continue_()
                    page.route(path, edit_while_saving)
                    page.locator("#f-notes").fill("先保存的备注")
                    page.locator("#save").click()
                    page.wait_for_function("()=>!document.querySelector('#save').disabled")
                    page.unroute(path, edit_while_saving)
                    assert patches == ["先保存的备注", "保存期间的编辑"]
                    assert store.service.get(fresh.id).notes == "保存期间的编辑"
                    page.locator("#f-notes").fill("冲突时保留的草稿")
                    store.service.change(fresh.id,"edit",{"notes":"其他客户端更新"})
                    assert not network_conflicts
                    with page.expect_response(lambda r:r.request.method=="PATCH") as conflict:
                        page.locator("[data-action=complete]").click()
                    assert conflict.value.status==409
                    page.locator("#reloadTask").wait_for()
                    assert page.locator("#f-notes").input_value()=="冲突时保留的草稿"
                    assert store.service.get(fresh.id).status=="todo"
                    page.locator("#reloadTask").click()
                    page.wait_for_function("()=>document.querySelector('#f-notes').value==='其他客户端更新'")
                    page.locator("#close").click()
                    page.locator("#drawer").wait_for(state="hidden")
                    page.wait_for_load_state("networkidle")
                    assert len(network_conflicts)<=1
                    # Three teaching-office sittings plus one independently maintained exam.
                    sessions = [
                        dict(courseName="离散数学", courseId="201", type="期末考试", place="B203",
                             time=(today + timedelta(days=n)).isoformat()+" 15:00") for n in (8,9,10)
                    ]
                    def sync_exams():
                        with store.service.transaction() as db:
                            model.apply_snapshot(store.service, db, {"exams": sessions}, "tju", "fixture")
                    sync_exams()
                    page.evaluate("()=>go('today')")
                    assert "共 3 场" in page.locator("#campusHome .cp-exam").inner_text()
                    page.locator("#campusHome .cp-exam").click()
                    page.locator("[data-cp=newExam]").wait_for()
                    assert page.locator("#campus .cp-task").count() == 3
                    page.evaluate("()=>go('platforms')")
                    page.locator("#campus [data-campus-site=tju] [data-cp=exams]").click()
                    page.set_viewport_size({"width":360,"height":740})
                    page.locator("#campus [data-cp=newExam]").click()
                    form = page.locator(".cp-pop[open] form[data-save=exam]")
                    assert form.evaluate("f=>!f.checkValidity()")
                    assert page.locator(".cp-pop[open]").evaluate("e=>e.scrollWidth<=e.clientWidth")
                    for name, value in dict(title="期末 <自测>", date=today.isoformat(), course="数据结构",
                                            place="东区 A101", seat="07", notes="复查用具").items():
                        form.locator(f"[name={name}]").fill(value)
                    form.locator("button").evaluate("b=>{b.click();b.click()}")
                    manual = page.locator("#campus .cp-task").filter(has_text="期末 <自测>")
                    manual.wait_for()
                    assert "时间待定" in manual.inner_text() and "座位 07" in manual.inner_text()
                    assert page.locator("#campus .cp-task").count() == 4
                    manual.locator("[data-cp=editExam]").click()
                    assert form.locator("[name=notes]").input_value()=="复查用具"
                    form.locator("[name=time]").fill("14:30")
                    form.locator("[name=place]").fill("新教室")
                    form.locator("button").click()
                    manual.filter(has_text="新教室").wait_for()
                    sync_exams()
                    page.reload()
                    manual.wait_for()
                    assert "14:30" in manual.inner_text() and "新教室" in manual.inner_text()
                    assert "教务 3 场" in page.locator("#campus .cp-bar").inner_text()
                    assert "手动 1 场" in page.locator("#campus .cp-bar").inner_text()
                    assert page.locator("#campus .cp-task").count()==4
                    page.set_viewport_size({"width":1440,"height":940})
                    page.evaluate("()=>go('schedule')")
                    page.locator("[data-cp=now]").click()
                    page.locator("#campus .cp-block").filter(has_text="期末 <自测>").first.wait_for()
                    page.locator("#campus [data-cp=newExam]").click()
                    page.locator(".cp-pop[open] [data-cp=close]").click()
                    assert not form.is_visible()
                    exam_ref = manual.locator("[data-cp=editExam]").get_attribute("data-value")
                    store.service.change(exam_ref, "cancel", expected=store.service.get(exam_ref).revision)
                    page.evaluate("()=>go('exams')")
                    assert page.locator("#campus .cp-task").count() == 3
                    page.locator("#campus [data-cp=archive]").click()
                    page.locator("#list .row").filter(has_text="期末 <自测>").wait_for()
                    store.service.change(exam_ref, "restore", expected=store.service.get(exam_ref).revision)
                    page.evaluate("()=>go('exams')")
                    manual.wait_for()
                    assert not page.locator("#campus [data-cp=archive]").count()
                    print("PASS 3 synced exams, 1 manual, date-only, edit, resync, timetable and narrow layout")
                    undated, _ = store.service.create(title="未排期模拟事项")
                    page.evaluate("()=>go('today')")
                    page.locator("#showUnscheduled").click()
                    page.locator(f"#list .body[data-task='{undated.task_uuid}']").wait_for()
                    print("PASS today links to unscheduled tasks")
                    check_focus(page, store)
                    check_recovery_and_focus(page, store)
                    check_routine_preview(page)
                    assert not errors, errors
                    print("PASS 0 JS errors, 0 unexpected console errors, expected HTTP negatives", network_conflicts)
                    print(
                        "PASS task, selection, evidence, upload, handoff, identity, schedule, narrow layout, artifact review, delivery, undo, campus login navigation, article import, presets, hash routes, dates, autosave, polling, conflict"
                    )
                except Exception:
                    print("JS errors", len(errors))
                    page.screenshot(path=out / "error.png")
                    raise
                finally:
                    browser.close()
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    run()
