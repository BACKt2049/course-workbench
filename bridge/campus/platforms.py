"""Read-only TJU/知到 adapters. Only the platform's own scan-login page authorizes a session."""

import base64
import hashlib
import json
import re
import sys
import time
from urllib.parse import quote, unquote, urlsplit
from pathlib import Path

from . import tju_courses, tju_exams, zhs_progress
from .model import URL, normalize_time, save_material
from .submission import submission
from ._html import to_lines
from ..task_service import digest
from ..task_workspace import inside, file_hash

LOGIN = {
    "tju": "https://sso.tju.edu.cn/cas/login?service=" + quote(URL["tju"], safe=""),
    "zhs": "https://passport.zhihuishu.com/login",
}
PAGES = {
    "courses": "https://classes.tju.edu.cn/eams/courseTableForStd.action",
    "exams": "https://classes.tju.edu.cn/eams/stdExamTable.action",
}
LIST = "https://hike-examstu.zhihuishu.com/zhsathome/homework/findImportantReminderList"
BASE = "https://hiexam-server.zhihuishu.com/zhsathome"
AUTH_HOST = {"tju": "sso.tju.edu.cn", "zhs": "passport.zhihuishu.com"}


class LoginRequired(Exception):
    pass


class CampusError(Exception):
    """Short, safe errors which can be shown without publishing an upstream response."""


def launch(p):
    for kwargs in ({}, {"channel": "msedge"}, {"channel": "chrome"}):
        try:
            if not kwargs and not Path(p.chromium.executable_path).is_file():
                continue
            return p.chromium.launch(headless=True, timeout=15000, **kwargs)
        except Exception:
            continue
    if getattr(sys, "frozen", False):
        raise CampusError("找不到可用浏览器，请确认系统已安装 Microsoft Edge 或 Chrome")
    raise CampusError("找不到浏览器，请安装 Edge 或运行 python -m playwright install chromium")


def authorize(page, site, notify, cancel):
    qr = None
    for attempt in range(2):
        if cancel.is_set():
            raise CampusError("已取消")
        page.goto(LOGIN[site], wait_until="domcontentloaded", timeout=45000)
        if urlsplit(page.url).hostname != AUTH_HOST[site] or not page.url.startswith("https://"):
            raise CampusError("登录入口发生变化，请检查校园网络或平台入口")
        if site == "tju":
            tab = page.locator("#qrcode_login, .block-tab-item:has-text('Scan Code')").first
            selector = "#qrcode img, #qrcode canvas, #qrcode table"
        else:
            tab = page.get_by_text("扫码", exact=True).last
            selector = ".qrcode-box img, .qrcode-box canvas, .qrcode-box table, .qrcode img, img.qrcode, .qr-code img, .el-tabs__content canvas, .el-tabs__content table"
        try:
            page.wait_for_load_state("load", timeout=10000)
        except Exception:
            pass
        for tick in range(24):
            if cancel.is_set():
                raise CampusError("已取消")
            if tick in (0,5,13):
                try:
                    if tab.is_visible() and "active" not in (tab.get_attribute("class") or "").split():
                        tab.click(timeout=1500)
                except Exception:
                    pass
            try:
                for loc in page.locator(selector).all():
                    if loc.evaluate("""e=>{const r=e.getBoundingClientRect();
                        return r.width>=80 && r.height>=80 && Math.abs(r.width-r.height)<20 &&
                        (e.tagName!=='IMG'||e.naturalWidth>=80) &&
                        (e.tagName!=='CANVAS'||e.width>=80)}""",timeout=1200):
                        qr=loc.screenshot(timeout=2500)
                        break
            except Exception:
                pass
            if qr:
                break
            page.wait_for_timeout(550)
        if qr:
            break
    if not qr:
        raise CampusError("未找到平台扫码入口，请检查网络后重新生成")
    notify(
        "scan",
        "请使用" + ("融合门户" if site == "tju" else "知到") + " App 扫码并确认",
        base64.b64encode(qr).decode(),
    )
    end = time.monotonic() + 180
    while time.monotonic() < end:
        if cancel.is_set():
            raise CampusError("已取消")
        page.wait_for_timeout(900)
        target = urlsplit(page.url)
        if target.scheme != "https":
            continue
        if site == "tju" and target.hostname == "classes.tju.edu.cn" and target.path.startswith("/eams/"):
            return
        if site == "zhs" and target.hostname in {
            "onlineweb.zhihuishu.com",
            "www.zhihuishu.com",
            "studyh5.zhihuishu.com",
            "zhihuishu.com",
        }:
            return
    raise LoginRequired("二维码过期，请重新扫码")


def pull_school(page):
    parsed = {}
    for key, url in PAGES.items():
        # EAMS loads the timetable by AJAX. Wait for its contents, not unrelated scripts.
        for attempt in range(2):
            try:
                page.goto(url, wait_until="commit", timeout=25000)
                if urlsplit(page.url).hostname == AUTH_HOST["tju"] or "/login" in page.url:
                    raise LoginRequired()
                if urlsplit(page.url).hostname != "classes.tju.edu.cn":
                    break
                if key == "courses":
                    page.locator("#manualArrangeCourseTable td.infoTitle[title]").first.wait_for(
                        state="attached", timeout=20000
                    )
                else:
                    page.get_by_text(re.compile("考试日期|考试时间|考场座位号")).first.wait_for(
                        state="attached", timeout=14000
                    )
                parsed[key] = page.content()
                break
            except LoginRequired:
                raise
            except Exception:
                if urlsplit(page.url).hostname == AUTH_HOST["tju"]:
                    raise LoginRequired()
                if (
                    attempt
                    and urlsplit(page.url).hostname == "classes.tju.edu.cn"
                    and urlsplit(page.url).path == urlsplit(url).path
                ):
                    try:
                        parsed[key] = page.content()
                    except Exception:
                        pass
    exams = tju_exams.parse(parsed.get("exams", ""))
    classes = tju_courses.parse(
        parsed.get("courses", ""), categories=tju_exams.course_list(parsed.get("exams", ""))
    )
    if not classes["items"] and not exams["items"]:
        raise CampusError("未识别到有效课表或考试，已保留上次数据")
    complete = bool(classes["items"]) and not classes["unparsed"]
    missing = not complete or any("学校还没发布" not in e["reason"] for e in exams["unparsed"])
    return "school", dict(
        courses=classes["items"],
        exams=exams["items"],
        complete=complete,
        warnings=int(missing),
    )


def student_id(context):
    # Same account scope as the source workbench. Only access this browser's own login.
    for cookie in context.cookies([URL["zhs"], BASE]):
        if cookie["name"] == "CASLOGC":
            try:
                return str(json.loads(unquote(cookie["value"])).get("uuid") or "")
            except (ValueError, AttributeError):
                continue
    return ""


def zhs_get(context, url, params=None):
    response = context.request.get(
        url,
        params=params or {},
        headers={"Referer": "https://hiexam.zhihuishu.com/", "Origin": "https://hiexam.zhihuishu.com"},
        max_redirects=0,
        timeout=20000,
    )
    try:
        if response.status in (301, 302, 401, 403):
            raise LoginRequired()
        if not response.ok:
            raise CampusError("知到暂时无法读取，请稍后再试")
        obj = response.json()
        if str(obj.get("status")) != "200":
            if re.search("未登录|登录.*(失效|过期)|重新登录", str(obj.get("msg", ""))):
                raise LoginRequired()
            raise CampusError("知到未返回可用数据")
        return obj["rt"]
    finally:
        response.dispose()


def download(ctx, url):
    if url.startswith("//"):
        url = "https:" + url
    link = urlsplit(url)
    if (
        link.scheme != "https"
        or link.hostname not in {"file.zhihuishu.com", "image.zhihuishu.com", "file.tju.edu.cn"}
        or link.username
        or link.port not in (443, None)
    ):
        raise CampusError("附件来源不在课程平台内")
    reply = ctx.request.get(url, max_redirects=0, timeout=35000)
    try:
        if reply.status != 200 or "text/html" in reply.headers.get("content-type", "").lower():
            raise CampusError("附件暂不可用")
        content = reply.body()
        if not content or len(content) > 100 * 1024 * 1024:
            raise CampusError("附件为空或超过 100 MB")
        return content
    finally:
        reply.dispose()


def course_identity(account, raw):
    kind = (
        "exam"
        if str(raw.get("type")) == "2"
        else "quiz"
        if raw.get("typeName") in ("测验", "测试")
        else "homework"
    )
    return dict(
        provider="zhs",
        accountKey=account,
        kind=kind,
        courseId=str(raw.get("courseId") or ""),
        homeworkId=str(raw.get("homeworkId") or raw.get("examId") or raw.get("id") or ""),
    )


def assignment(raw, ref):
    return dict(
        title=str(raw.get("title") or raw.get("homeworkName") or raw.get("examName") or "").strip(),
        courseName=raw.get("courseName") or "知到课程",
        due=normalize_time(raw.get("endTime") or raw.get("deadline") or raw.get("due")),
        sourceRef=ref,
        link=URL["zhs"],
        attachments=[],
        _materials=[],
        **submission(raw),
    )


def pull_zhs(page, ctx, service, notify, cancel):
    page.goto(URL["zhs"], wait_until="domcontentloaded", timeout=40000)
    try:
        page.get_by_text("身份切换", exact=True).first.click(timeout=3000)
        page.get_by_text("学生", exact=True).last.click(timeout=3000)
    except Exception:
        pass
    if urlsplit(page.url).hostname != "onlineweb.zhihuishu.com":
        raise LoginRequired()
    user = student_id(ctx)
    if not user:
        raise LoginRequired()
    account = hashlib.sha256(("zhs:" + user).encode()).hexdigest()[:24]
    try:
        page.get_by_text(re.compile(r"进度\s*[:：]")).first.wait_for(timeout=8000)
    except Exception:
        pass
    progress = zhs_progress.parse(page.content())["items"]
    raw = zhs_get(ctx, LIST)
    if not isinstance(raw, list):
        raise CampusError("作业列表结构发生变化，已保留旧数据")
    items = {}
    for x in raw:
        ref = course_identity(account, x)
        items[digest(ref) if ref["courseId"] and ref["homeworkId"] else digest(x)] = (x, ref)
    with service.store._connect() as db:
        for old in db.execute(
            """SELECT a.*,t.title,t.source_title,t.deadline FROM task_sources a JOIN tasks t ON a.task_id=t.task_uuid
              WHERE provider='zhs' AND account_key=? AND a.kind!='exam' AND t.decision!='ignored'""",
            (account,),
        ):
            ref = dict(
                provider="zhs",
                accountKey=account,
                kind=old["kind"],
                courseId=old["conversation"],
                homeworkId=old["external_id"],
            )
            items.setdefault(
                digest(ref),
                (
                    dict(
                        title=old["title"],
                        courseName=old["source_title"],
                        due=old["deadline"],
                        historical=True,
                    ),
                    ref,
                ),
            )
        known = {
            (r[0], r[1]): r[2] for r in db.execute("SELECT task_id,remote_id,digest FROM course_materials")
        }
    result = []
    warnings = int(not progress)
    root = service.store.db_path.parent
    for i, (x, ref) in enumerate(items.values()):
        if cancel.is_set():
            raise CampusError("已取消")
        notify("sync", f"正在读取作业与附件 {i + 1}/{len(items)}")
        row = {}
        try:
            row = assignment(x, ref)
            hw, cid = ref["homeworkId"], ref["courseId"]
            if hw and cid and ref["kind"] != "exam":
                params = {"homeworkId": hw, "uuid": user}
                info = zhs_get(ctx, BASE + "/homeworkUserDir/Info", dict(params, courseId=cid))
                row["title"] = info.get("title") or row["title"]
                if info.get("endTime"):
                    row["due"] = normalize_time(info["endTime"])
                evidence = submission(info)
                if evidence["submissionStatus"] != "unknown":
                    row.update(evidence)
                row["content"] = "\n".join(to_lines(info.get("content") or ""))[:60000]
                full = zhs_get(ctx, BASE + "/homeworkDir/homeworkDirGet2", params)
                body = "\n".join(to_lines(full.get("content") or ""))[:60000]
                if len(body) > len(row["content"]):
                    row["content"] = body
                with service.store._connect() as db:
                    prior = service.lookup(db, ("zhs", account, cid, ref["kind"], hw))
                for f in full.get("fileList") or []:
                    name = f.get("fileTitle") or f.get("fileName") or f.get("name") or "附件"
                    ext = str(f.get("suffixTypeName") or f.get("fileType") or "").lower().strip(".")
                    if re.fullmatch("[a-z0-9]{1,8}", ext) and not str(name).lower().endswith("." + ext):
                        name = str(name) + "." + ext
                    row["attachments"].append({"name": name})
                    remote = str(f.get("fileId") or f.get("id") or "")
                    existing = known.get((prior["task_id"], remote)) if prior and remote else None
                    if existing:
                        blob = inside(root, "materials/" + existing)
                        if blob.is_file() and file_hash(blob) == existing:
                            continue
                    try:
                        row["_materials"].append(
                            save_material(
                                root, name, download(ctx, f.get("fileUrl") or f.get("url") or ""), remote
                            )
                        )
                    except Exception:
                        warnings += 1
        except LoginRequired:
            raise
        except Exception:
            warnings += 1
            if x.get("historical") and not row.get("content"):
                continue
        if row.get("title"):
            result.append(row)
    return account, dict(ddl=result, progress=progress, warnings=warnings)


def fetch(site, service, state, notify, cancel):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise CampusError("请安装 requirements.txt 中的 Playwright 依赖") from exc
    with sync_playwright() as p:
        browser = launch(p)
        try:
            context = browser.new_context(
                storage_state=state,
                locale="zh-CN",
                timezone_id="Asia/Shanghai",
                viewport={"width": 1440, "height": 900},
                accept_downloads=False,
            )
            page = context.new_page()
            if not state:
                authorize(page, site, notify, cancel)
            notify("sync", "正在同步课程数据")
            account, items = (
                pull_school(page) if site == "tju" else pull_zhs(page, context, service, notify, cancel)
            )
            return account, items, context.storage_state()
        finally:
            browser.close()
