"""Exercise the compiled update against disposable UI fixtures, never a live installation."""

import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.parse import urlparse

from build import BASES, EXE, ROOT, base, upgrade


def run_update(folder, *extra, success=True):
    result = subprocess.run([str(ROOT / "dist" / EXE), "/quiet", "/dir=" + str(folder), *extra],
                            creationflags=subprocess.CREATE_NO_WINDOW, timeout=30)
    assert result.returncode == (0 if success else 1), (extra, result.returncode)


def exercise(version, page_file):
    from rsi import ui_probe
    from tests.test_collaboration import FeedbackTests

    case = FeedbackTests()
    case.setUp()
    try:
        task = case.outcome(False)
        case.s.change(case.s.create(title="验收与交付", requires_delivery=True)[0].id, "complete")
        case.s.change(case.s.create(title="已取消的任务")[0].id, "cancel")
        html = page_file.read_text(encoding="utf-8")
        resources = {"/": html}
        for path in re.findall(r'(?:src|href)="(/[^"]+\.(?:js|css))"', html):
            resources[path] = base(version, "task_client.js" if path == "/task-client.js" else path[1:])
        with ui_probe._serve(case.store) as (origin, key), ui_probe._browser() as browser:
            page = browser.new_page(viewport={"width": 1440, "height": 920})
            page.set_default_timeout(16000)
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("response", lambda r: errors.append(r.status) if r.status >= 400 else None)
            page.context.add_cookies([dict(name="wcb_local", value=key, url=origin, httpOnly=True, sameSite="Strict")])

            def local(route):
                url = route.request.url
                path = urlparse(url).path
                if (not url.startswith(origin+"/") or route.request.method != "GET"
                        or path == "/api/v1/collaboration"):
                    errors.append("unexpected request: "+path)
                    route.abort()
                elif path in resources:
                    mime = "text/html" if path == "/" else "text/css" if path.endswith(".css") else "text/javascript"
                    route.fulfill(body=resources[path], content_type=mime + "; charset=utf-8")
                else:
                    route.continue_()

            page.route("**/*", local)
            page.goto(origin + "/#today")
            page.locator("#feedbackLink").click()
            panel = page.locator("#collaboration")
            panel.wait_for()
            assert "需要补充" in panel.inner_text() and "等待交付" in panel.inner_text()
            assert "已取消的任务" not in panel.inner_text()
            assert "4.1.0" in page.locator(".feedback-summary").inner_text()
            page.locator(f"#collaboration [data-result='{task.task_uuid}']").click()
            page.locator("#runStatus[open]").wait_for()
            page.locator("#close").click()
            page.locator("#nav [data-view=today]").click()
            page.locator("#feedbackLink").wait_for()
            page.locator("#nav [data-view=results]").click()
            page.locator("#subnav [data-view=collaboration]").click()
            panel.wait_for()
            page.set_viewport_size({"width": 420, "height": 860})
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth+2")
            assert not errors, errors
            print(version, "synthetic UI: OK")
    finally:
        case.doCleanups()


def main():
    with tempfile.TemporaryDirectory(prefix="beiyang-verify-") as td:
        folder = Path(td) / "模拟 安装"
        page = folder / "_internal/bridge/workbench.html"
        page.parent.mkdir(parents=True)
        backup = page.with_name(page.name+".before-collaboration-4.1.0")
        sentinel = folder / "retained.txt"
        sentinel.write_bytes(b"untouched")
        for name in ("USERPROFILE", "HOME", "LOCALAPPDATA", "APPDATA", "QQ_TODO_HOME",
                     "WECOM_TODO_HOME", "WECHAT_BRIDGE_DATA_DIR"):
            path = Path(td, name)
            path.mkdir()
            os.environ[name] = str(path)
        sys.path.insert(0, str(ROOT))
        page.write_bytes(b"local edits")
        run_update(folder, success=False)
        assert page.read_bytes() == b"local edits" and not backup.exists()
        for version in BASES:
            original = base(version).encode()
            page.write_bytes(original)
            run_update(folder)
            assert backup.read_bytes() == original
            assert page.read_text(encoding="utf-8") == upgrade(version)
            run_update(folder)
            assert backup.read_bytes() == original
            exercise(version, page)
            run_update(folder, "/rollback")
            assert page.read_bytes() == original
            backup.write_bytes(b"incompatible backup")
            run_update(folder, success=False)
            assert page.read_bytes() == original and backup.read_bytes() == b"incompatible backup"
            backup.unlink()
            assert sentinel.read_bytes() == b"untouched"
            print(version, "upgrade, reapply, rollback, conflict: OK")


if __name__ == "__main__":
    main()
