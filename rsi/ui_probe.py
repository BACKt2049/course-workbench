"""Isolated production UI-RSI probe. Run with python -m rsi.ui_probe for JSON."""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import threading
from typing import Any

from .ui_eval import UiEvalScore, score_workbench_telemetry


ROOT = Path(__file__).resolve().parents[1]
CANARY = "SYNTHETIC_PRIVATE_CANARY"

# Can also be passed to Ego's page.evaluate on the same synthetic fixture.
VIEWPORT_JS = r"""() => {
  const all = (sel, root = document) => [...root.querySelectorAll(sel)];
  const visible = el => !!el?.getClientRects().length && getComputedStyle(el).visibility !== "hidden";
  const above = el => visible(el) && el.getBoundingClientRect().bottom <= innerHeight;
  const controls = all("button,input,select,textarea,a[href],[role=button]").filter(visible);
  const named = el => el.getAttribute("aria-label")?.trim()
    || (el.matches("button,a,[role=button]") && el.textContent.trim())
    || [...(el.labels || [])].some(l => l.textContent.trim())
    || el.getAttribute("aria-labelledby")?.split(/\s+/).some(id => document.getElementById(id)?.textContent.trim());
  const cards = all("#list .row").filter(visible);
  const snapshot = window.__BEIYANG_SNAPSHOT__?.();
  const items = new Map((snapshot?.items || []).map(i => [i.ref, i]));
  const matches = row => {
    const d = row.dataset, item = items.get(d.byRef);
    return /^@T[1-9]\d*$/.test(d.byRef) && item && d.byRevision === String(item.revision)
      && d.byOwnership === item.ownership && d.byLocalOnly === String(item.local_only)
      && row.querySelector(".body")?.dataset.task === item.task_uuid;
  };
  const actionButtons = all("#list button[data-by-action]").filter(visible);
  const required = {
    "[data-task]":"detail", "[data-handoff]":"handoff", "[data-result]":"review",
    "[data-delivery-task]":"confirm_delivery", "[data-decide=accept]":"accept",
    "[data-decide=ignore]":"ignore", "[data-toggle]:not(.done)":"complete", "[data-toggle].done":"restore"
  };
  const actionsComplete = cards.every(row => {
    const item = items.get(row.dataset.byRef);
    const has = key => visible(row.querySelector('[data-by-action="' + key + '"]'));
    if (!item || !has("detail")) return false;
    if (item.decision === "candidate") return has("accept") && has("ignore");
    if (item.status === "review") return has("review") && !has("complete");
    if (item.delivery_status === "pending") return has("confirm_delivery") && !has("complete");
    const handoff = row.querySelector("[data-handoff]");
    return has("complete") && has("handoff") && handoff?.disabled === !item.allowed_actions.includes("handoff");
  }) && Object.entries(required).every(([sel, key]) =>
    all("#list button" + sel).filter(visible).every(b =>
      b.dataset.byAction === key && b.getAttribute("aria-label")?.trim()));
  const local = [...items.values()].filter(i => i.local_only && i.ownership === "human");
  const guarded = local.length > 0 && local.every(item => {
    const row = cards.find(r => r.dataset.byRef === item.ref);
    const handoff = row?.querySelector("[data-handoff]");
    return visible(row?.querySelector(".by-local")) && row.querySelector(".by-local").textContent === "仅本地"
      && visible(handoff) && handoff.disabled && handoff.getAttribute("aria-disabled") === "true"
      && handoff.title === "仅本地来源禁止外部交接";
  });
  const lum = rgb => rgb.match(/\d+/g).slice(0,3).map(n => n/255)
    .map(v => v <= .04045 ? v/12.92 : ((v+.055)/1.055)**2.4)
    .reduce((sum, v, i) => sum+v*[.2126,.7152,.0722][i], 0);
  const contrast = el => {
    let bg = el;
    while (bg.parentElement && getComputedStyle(bg).backgroundColor === "rgba(0, 0, 0, 0)") bg = bg.parentElement;
    const a = lum(getComputedStyle(el).color), b = lum(getComputedStyle(bg).backgroundColor);
    return (Math.max(a,b)+.05)/(Math.min(a,b)+.05);
  };
  const header = document.querySelector(".campus-head"), h1 = document.querySelector("h1");
  const relay = all("#byRelay button").filter(visible);
  const targets = [...actionButtons, ...relay];
  const colors = [...relay, ...all(".by-local,.by-owner,.by-codex:disabled").filter(visible)];
  return {
    overflow_px: Math.max(0, document.documentElement.scrollWidth-innerWidth, document.body.scrollWidth-innerWidth),
    anonymous_controls: controls.filter(e => !named(e)).length,
    semantic_task_cards: cards.filter(matches).length,
    semantic_action_buttons: actionButtons.filter(b => b.getAttribute("aria-label")?.trim()).length,
    actions_complete: actionsComplete && cards.every(matches),
    h1_font_px: h1 && parseFloat(getComputedStyle(h1).fontSize),
    body_font_px: parseFloat(getComputedStyle(document.body).fontSize),
    min_button_height_px: targets.length ? Math.min(...targets.map(e => e.getBoundingClientRect().height)) : 0,
    min_contrast: colors.length ? Math.min(...colors.map(contrast)) : 0,
    has_peiyang_blue: !!header && getComputedStyle(header).backgroundImage.includes("rgb(1, 76, 131)")
      && (visible(header) || visible(document.querySelector("#nav .by-brand"))),
    above_fold_ready: above(h1) && above(document.querySelector("#byOwners")) && above(cards[0]),
    local_only_handoff_disabled: guarded
  };
}"""


def _seed(store):
    """No collectors, model, external program, or actual handoff is started."""
    from bridge import ingestion, providers
    from bridge.task_service import now, uid

    service = store.service
    with service.transaction() as db:
        def task(title, **kw):
            return service.create(db=db, title=title, **kw)[0]

        providers.configure(db, "wechat", {"account_key": "fixture", "mode": "all"}, 0)
        sid = ingestion.register(db, "wechat", "fixture", "sample@chatroom", "合成来源")
        ingestion.configure(db, sid, {"model": "local"}, 1)
        ingestion.stage(db, sid, [dict(seq=1, time=now(), text=CANARY, sender="示例", isSelf=False)])
        eid = db.execute("SELECT event_id FROM source_events WHERE source_id=?", (sid,)).fetchone()[0]
        private = task("仅供自己阅读 " + CANARY, detail=CANARY)
        db.execute("INSERT INTO evidence VALUES(?,?,?)", (private.task_uuid, eid, CANARY))
        task("整理实验笔记", source_platform="manual", detail=CANARY)
        task("核对报名表", decision="candidate", source_platform="wechat")
        delivery = task("交付课程报告", requires_delivery=True)
        service.change(delivery.id, "complete", db=db)
        for title, action, status in (("检查设计图", "desktop", "waiting"),
                                      ("整理实验数据", "draft", "running"),
                                      ("验收调研摘要", "draft", "success")):
            t, rid = task(title), uid()
            db.execute(
                """INSERT INTO action_runs(run_id,task_id,input_revision,manifest_hash,action,agent,scope,status,
                   created_at,updated_at,pid) VALUES(?,?,?,'',?,'fixture',?,?,?, ?,0)""",
                (rid, t.task_uuid, t.revision, action, "runs/" + rid, status, now(), now()),
            )
            if status == "success":
                service.update(db, t, "fixture", "result", {"status": "review"}, {"run_id": rid})
        for action in ("complete", "cancel", "ignore"):
            service.change(task("归档样例 " + action).id, action, db=db)


@contextmanager
def _serve(store, *, local=True):
    from bridge.mobile_todo_server import create_mobile_server

    key = secrets.token_urlsafe(32)
    options = {"ui_html_path": ROOT / "bridge/workbench.html"} if local else {}
    server = create_mobile_server(host="127.0.0.1", port=0, store=store, token=key, local=local, **options)
    server.daemon_threads = False
    thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", key
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@contextmanager
def _browser():
    from playwright.sync_api import Error, sync_playwright

    with sync_playwright() as pw:
        executable = os.getenv("PLAYWRIGHT_EXECUTABLE_PATH") or None
        channel = os.getenv("PLAYWRIGHT_CHANNEL") or None
        try:
            browser = pw.chromium.launch(executable_path=executable, headless=True,
                                         channel=None if executable or channel == "bundled" else channel)
        except Error:
            if executable or channel or os.name != "nt":
                raise
            browser = pw.chromium.launch(channel="msedge", headless=True)
        try:
            yield browser
        finally:
            browser.close()


def _page(browser, origin, key, errors):
    page = browser.new_page(viewport={"width": 1440, "height": 900}, service_workers="block")
    page.set_default_timeout(7000)
    page.on("pageerror", lambda _: errors.append("pageerror"))
    page.on("console", lambda msg: errors.append("console") if msg.type == "error" else None)
    page.context.add_cookies([dict(name="wcb_local", value=key, url=origin, httpOnly=True, sameSite="Strict")])

    def local_only(route):
        if route.request.url.startswith(origin + "/"):
            route.continue_()
        else:
            errors.append("non_local_request")
            route.abort()

    page.route("**/*", local_only)
    page.goto(origin + "/#tasks")
    page.locator("#list .row").first.wait_for()
    return page


def _interact(page, origin, initial):
    def backend(path):
        response = page.request.get(origin + "/api/v1/" + path)
        if not response.ok:
            raise RuntimeError(f"Local probe GET failed ({response.status})")
        return response.json()

    def inspector_ok():
        panel = page.locator("#byInspector")
        if not panel.is_visible():
            return False
        try:
            parsed = json.loads(panel.inner_text())
        except ValueError:
            return False
        snap = page.evaluate("window.__BEIYANG_SNAPSHOT__()")
        return parsed == {k: snap.get(k) for k in ("version_seq", "ownership_summary", "rsi_feedback")} and (
            CANARY not in json.dumps(snap) and "items" not in parsed and "detail_preview" not in json.dumps(snap)
        )

    rows = page.locator("#list .row")
    size = rows.count()
    changed = 0
    for owner in ("human_review", "agent_running", "handoff_waiting", "human_delivery"):
        chip = page.locator(f'#byOwners [data-by-owner="{owner}"]')
        expected = initial["ownership_summary"].get(owner)
        chip.click()
        ok = (0 < rows.count() < size and rows.count() == expected
              and chip.locator("b").inner_text() == str(expected)
              and rows.evaluate_all("(rows,k)=>rows.every(r=>r.dataset.byOwnership===k)", owner))
        chip.click()
        changed += int(ok and rows.count() == size)
    accept = page.locator('#list [data-by-action="accept"]').first
    candidate = rows.filter(has=page.locator('[data-by-action="accept"]')).first
    ref = candidate.get_attribute("data-by-ref")
    candidate.locator(".body").click()
    page.locator("#drawer #openMaterials").wait_for()
    drawer = page.locator("#drawer").is_visible() and bool(page.locator("#f-title").input_value())
    page.locator("#close").click()
    page.locator("#drawer").wait_for(state="hidden")

    toggle, panel = page.locator("#byInspectToggle"), page.locator("#byInspector")
    collapsed = panel.is_hidden()
    toggle.click()
    inspected = inspector_ok()
    seq = int(backend("version")["seq"])
    before = backend("rsi/summary")["total_signals"]
    with page.expect_response(lambda r: "/agent/snapshot?" in r.url) as refresh:
        accept.click()
    raw = refresh.value.json()
    accept.wait_for(state="detached")
    current = page.evaluate("window.__BEIYANG_SNAPSHOT__()")
    after = backend("rsi/summary")["total_signals"]
    verified = inspector_ok()
    toggle.click()
    remaining = initial["ownership_summary"]["human_review"] - 1
    return {
        "filter_changed_count": changed if changed == 4 else 0,
        "drawer_opened": drawer,
        "version_seq_bumped": (int(initial["version_seq"]) == seq < int(current["version_seq"])
                               == int(raw["version_seq"]) == int(backend("version")["seq"])),
        "review_count_decremented": (
            remaining == current["ownership_summary"]["human_review"] == raw["ownership_summary"]["human_review"]
            and any(i["ref"] == ref and i["decision"] == "accepted" for i in current["items"])
            and page.locator('[data-by-owner="human_review"] b').inner_text() == str(remaining)
        ),
        "rsi_signals_before": before if initial["rsi_feedback"]["total_signals"] == before else None,
        "rsi_signals_after": after if current["rsi_feedback"]["total_signals"] == after else None,
        "ai_inspector_ok": collapsed and inspected and verified and panel.is_hidden(),
    }


def _collect(directory):
    from bridge.config import INBOX_DB_PATH
    from bridge.storage import InboxStore
    from playwright.sync_api import Error

    database = Path(directory).resolve() / "WECHAT_BRIDGE_DATA_DIR" / "inbox.db"
    if database != INBOX_DB_PATH or database.exists():
        raise RuntimeError("The UI probe requires a fresh isolated database")
    store = InboxStore(database)
    _seed(store)
    errors = []
    result = {"schema": "beiyang-ui-rsi-telemetry-v2"}
    with _serve(store) as (origin, key), _browser() as browser:
        try:
            page = _page(browser, origin, key, errors)
            result["agent_snapshot"] = page.evaluate("window.__BEIYANG_SNAPSHOT__?.()")
            result["snapshot_text_lines"] = len(page.locator("body").aria_snapshot().splitlines())
            for name, width in (("desktop", 1440), ("narrow", 728)):
                page.set_viewport_size({"width": width, "height": 900})
                result[name] = {**page.evaluate(VIEWPORT_JS), "errors": errors.copy()}
                errors.clear()
            result["interaction"] = _interact(page, origin, result["agent_snapshot"])
        except (Error, KeyError, TypeError, ValueError) as exc:
            errors.append(type(exc).__name__)
        if errors:
            result.setdefault("narrow", {}).setdefault("errors", []).extend(errors)
    return result


def _isolated_env(directory):
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1",
               NO_PROXY="localhost,127.0.0.1")
    for name in (
        "USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
        "WECHAT_BRIDGE_DATA_DIR", "QQ_TODO_HOME", "WECOM_TODO_HOME", "TEMP", "TMP", "TMPDIR",
    ):
        path = Path(directory) / name
        path.mkdir()
        env[name] = str(path)
    return env


def collect_telemetry(repo_root: Path | None = None) -> dict[str, Any]:
    """Start a fresh interpreter: bridge.config resolves user paths at import time."""
    with tempfile.TemporaryDirectory(prefix="by-ui-") as directory:
        child = subprocess.run(
            [sys.executable, "-B", "-c",
             "import json, sys; from rsi.ui_probe import _collect; print(json.dumps(_collect(sys.argv[1])))", directory],
            cwd=repo_root or ROOT, env=_isolated_env(directory), capture_output=True, encoding="utf-8", timeout=120,
        )
        if child.returncode:
            raise RuntimeError(f"UI probe process failed ({child.returncode}). Check Playwright and the browser path.")
        return json.loads(child.stdout)


def run_probe(round_label: str = "workbench", *, repo_root: Path | None = None) -> UiEvalScore:
    return score_workbench_telemetry(round_label, collect_telemetry(repo_root))


if __name__ == "__main__":
    telemetry = collect_telemetry()
    score = score_workbench_telemetry("workbench", telemetry)
    print(json.dumps({"telemetry": telemetry, "score": score.to_dict()}, indent=2, ensure_ascii=False))
