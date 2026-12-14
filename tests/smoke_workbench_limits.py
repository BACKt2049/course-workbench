"""Browser regression for large task sets, slow reads and concurrent edits.

Run with PYTHONPATH set to the checkout and an isolated profile as for smoke_beiyang.py.
"""
import os
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
from threading import Thread

from playwright.sync_api import sync_playwright
from workbench_stress_fixture import seed


def run():
    with TemporaryDirectory() as root:
        os.environ.update(WECHAT_BRIDGE_DATA_DIR=root, QQ_TODO_HOME=root+"/qq", WECOM_TODO_HOME=root+"/wc")
        from bridge.mobile_todo_server import create_mobile_server
        from bridge.storage import InboxStore

        store = InboxStore(Path(root) / "inbox.db")
        seed(store, 2001)
        token = secrets.token_urlsafe(32)
        server = create_mobile_server(host="127.0.0.1", port=0, local=True, store=store,
                                      token=token, ui_html_path=Path("bridge/workbench.html"))
        server_thread = Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        try:
            with sync_playwright() as pw:
                channel = os.environ.get("PLAYWRIGHT_CHANNEL", "msedge")
                browser = pw.chromium.launch(channel=None if channel == "bundled" else channel, headless=True)
                page = browser.new_page(viewport={"width": 1366, "height": 768})
                errors = []
                page.on("pageerror", lambda exc: errors.append(type(exc).__name__))

                def console(msg):
                    if msg.type == "error" and not (msg.text.startswith("Failed to load resource:") and "409" in msg.text):
                        errors.append(msg.type)

                page.on("console", console)
                page.goto(f"http://127.0.0.1:{server.server_port}/?k={token}")
                page.locator("#tasks1").wait_for()
                page.wait_for_function("()=>!polling")
                page.evaluate("()=>{polling=true}")  # invoke the real timer handler deterministically
                assert page.locator("#list .row").count() == 41
                assert page.locator("#tasks1 b").inner_text() == "2003"
                assert page.locator("#list *").count() < 1100
                page.locator(".days [aria-current=date]").click()
                page.locator("#agenda .list-pages").wait_for()
                assert page.locator("#agenda .event").count() == 12
                page.locator("#agenda [data-index='166']").click()
                assert page.locator("#agenda .event").count() == 11
                page.set_viewport_size({"width": 360, "height": 740})
                long_row = page.locator("#tasks2 + .panel .row")
                assert long_row.evaluate("e=>e.offsetHeight") <= 240
                assert page.evaluate("document.documentElement.scrollWidth<=document.documentElement.clientWidth")
                long_row.locator(".body").click()
                page.locator("#f-title").wait_for()
                assert len(page.locator("#f-title").input_value()) == 475
                assert page.locator("#drawer").evaluate("e=>e.scrollWidth<=e.clientWidth")
                page.locator("#close").click()
                page.locator("#drawer").wait_for(state="hidden")

                page.locator("#tasks1 + .panel [data-index='50']").first.click()
                for left in (3, 2, 1):
                    actions = page.locator("#tasks1 + .panel [data-toggle]")
                    assert actions.count() == left
                    target = actions.first.element_handle()
                    target.click()
                    target.wait_for_element_state("hidden")
                assert page.locator("#tasks1 + .panel .row").count() == 40
                assert page.locator("#tasks1 + .panel .list-pages span").first.inner_text() == "50 / 50"
                assert page.locator("#tasks3 + .panel .row").count() == 3

                page.set_viewport_size({"width": 1366, "height": 768})
                page.locator("#toggleFilters").click()
                page.locator("#search").fill("无匹配项")
                page.locator("#resetFilter").click()
                assert page.locator("#tasks1 + .panel .list-pages span").first.inner_text() == "1 / 50"
                page.locator("#search").fill("特殊字符")
                assert page.locator("#list .body strong").count() == 1
                assert page.locator("#list .body strong b").count() == 0
                assert "<b>" in page.locator("#list .body strong").inner_text()
                page.locator("#search").fill("")
                ref = page.locator("#tasks1 + .panel .body").first.get_attribute("data-task")
                original = store.service.get(ref)
                page.locator(f"#list .body[data-task='{ref}']").click()
                page.locator("#f-notes").fill("未提交草稿")
                store.service.change(ref, "edit", {"notes": "其他设备的保存"}, expected=original.revision)
                page.evaluate("()=>pollWorkbench()")
                page.locator("#progress [data-result]").wait_for()
                with page.expect_response(lambda response: response.status == 409):
                    page.locator("[data-action=complete]").click()
                page.locator("#reloadTask").wait_for()
                assert page.locator("#f-notes").input_value() == "未提交草稿"
                assert store.service.get(ref).status == "todo"
                page.locator("#reloadTask").click()
                page.wait_for_function("()=>document.querySelector('#f-notes')?.value==='其他设备的保存'")
                page.locator("#f-notes").fill("已核对的编辑")
                page.locator("[data-action=complete]").evaluate("(b)=>{b.click();b.click()}")
                page.locator("[data-action=restore]").wait_for()
                saved = store.service.get(ref)
                assert (saved.notes, saved.status, saved.revision) == ("已核对的编辑", "done", original.revision+3)
                page.locator("#close").click()
                page.locator("#drawer").wait_for(state="hidden")
                page.wait_for_function("()=>!active && !campus.busy() && !document.hidden")
                # Wait for the drawer's asynchronous close/reload, even if the
                # page previously reached Playwright's networkidle milestone.
                page.evaluate("()=>load()")

                # Hold the first GET until a concurrent PATCH and its refresh both finish.
                success = page.evaluate("""async()=>{
                  const originalFetch=window.fetch;
                  let release, delayed=false;
                  const awaitingRead=new Promise(resolve=>{
                    window.fetch=async(...args)=>{
                      const response=await originalFetch(...args);
                      if(args[0]==='/api/v1/tasks' && args[1].method==='GET' && !delayed){
                        delayed=true;
                        await new Promise(resume=>{release=resume;resolve()});
                      }
                      return response;
                    };
                  });
                  try {
                    const old=pollWorkbench();
                    await Promise.race([awaitingRead, new Promise((_,reject)=>setTimeout(
                      ()=>reject(new Error('poll did not issue a task read')), 10000))]);
                    const t=tasks.find(item=>item.status==='todo' && item.decision==='accepted');
                    await api('tasks/'+t.task_uuid,'PATCH',{expected_revision:t.revision,title:'延迟刷新已核对'});
                    const fresh=load();
                    const independent=await Promise.race([fresh.then(()=>true),new Promise(r=>setTimeout(()=>r(false),5000))]);
                    release();
                    await Promise.all([old,fresh]);
                    return independent && tasks.find(item=>item.task_uuid===t.task_uuid).title==='延迟刷新已核对';
                  }finally{release?.();window.fetch=originalFetch}
                }""")
                assert success
                page.locator("#search").fill("延迟刷新已核对")
                assert page.locator("#list .row").count() == 1
                item = store.service.get(page.locator("#list .body").get_attribute("data-task"))
                store.service.change(item.id,"complete",expected=item.revision)
                with page.expect_response(lambda response: response.status == 409):
                    page.locator("#list .check").click()
                page.locator("#list .done").wait_for()
                assert page.locator("#search").input_value() == "延迟刷新已核对"
                page.locator("#list .done").click()
                page.locator("#list .check:not(.done)").wait_for()
                assert store.service.get(item.id).status == "todo"
                page.wait_for_load_state("networkidle")
                assert not errors, errors
                browser.close()
                print("PASS 2004 tasks, 167 agenda pages, 360px, escaping, empty tail, filters, conflicts, double click, late GET")
        finally:
            server.shutdown()
            server.server_close()
            server_thread.join(timeout=5)


if __name__ == "__main__":
    run()
