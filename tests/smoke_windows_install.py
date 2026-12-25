"""Windows x64 only. Exercise our installer in a disposable, per-test profile."""

from contextlib import closing
from datetime import date, timedelta
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import zstandard


def _seed_native_snapshot(folder):
    group = "lesson@chatroom"
    user = "wxid_clean_sandbox"
    msg_table = "Msg_" + hashlib.md5(group.encode(), usedforsecurity=False).hexdigest()
    (folder / "session").mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(folder / "session" / "session.db")) as db, db:
        db.execute("CREATE TABLE SessionTable(username,sort_timestamp,last_timestamp,is_hidden,summary)")
        db.execute("INSERT INTO SessionTable VALUES(?,10,10,0,'secret-preview')", (group,))
    (folder / "contact").mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(folder / "contact" / "contact.db")) as db, db:
        db.execute("CREATE TABLE contact(username,nick_name,remark,alias,is_self DEFAULT 0)")
        db.executemany(
            "INSERT INTO contact(username,nick_name,remark,alias,is_self) VALUES(?,?,?,?,?)",
            [(group, "合成班级", "", "course", 0), (user, "本人", "", "", 1)],
        )
    (folder / "message").mkdir(parents=True, exist_ok=True)
    ordinary = zstandard.ZstdCompressor().compress("明天下午确认一下食堂鸡排".encode())
    self_list = zstandard.ZstdCompressor().compress("今日任务：\n1. 提交数据库实验报告".encode())
    with closing(sqlite3.connect(folder / "message" / "message_0.db")) as db, db:
        db.execute("CREATE TABLE Name2Id(user_name)")
        db.executemany("INSERT INTO Name2Id VALUES(?)", [("wxid_teacher",), (user,)])
        db.execute(f"""CREATE TABLE {msg_table}(sort_seq,create_time,local_type,message_content,
                   compress_content,status,source,packed_info_data,server_id INTEGER,real_sender_id)""")
        db.executemany(
            f"INSERT INTO {msg_table} VALUES(?,?,1,CAST(? AS TEXT),NULL,?,'',NULL,?,?)",
            [
                (1, int(time.time()) - 3700, ordinary, 0, 9000000, 1),
                (2, int(time.time()) - 3600, self_list, 2, 9000001, 2),
            ],
        )
    return group, user


def run(setup):
    setup = Path(setup).resolve(strict=True)
    assert os.name == "nt" and setup.name.startswith("BeiyangWorkbench-")
    silent = ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"]
    with tempfile.TemporaryDirectory(prefix="by-install-") as temp:
        root = Path(temp).resolve()
        home = root / "模拟用户"
        home.mkdir()
        data = home / ".wechat-agent-bridge"
        sys_root = os.environ.get("SystemRoot", r"C:\Windows")
        # Strip Node.js, Ollama, repo tools and dev PATH entries to simulate a fresh Windows PC.
        clean_path = f"{sys_root}\\System32;{sys_root};{sys_root}\\System32\\WindowsPowerShell\\v1.0"
        system = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "PROGRAMDATA",
                  "PROGRAMFILES", "PROGRAMFILES(X86)", "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS")
                  if k in os.environ}
        env = dict(system, PATH=clean_path, HOME=str(home), USERPROFILE=str(home),
                   APPDATA=str(home / "Roaming"), LOCALAPPDATA=str(home / "Local"),
                   TEMP=temp, TMP=temp, QT_QPA_PLATFORM="offscreen", QT_QUICK_BACKEND="software",
                   PSModuleAnalysisCachePath=str(root / "ModuleAnalysisCache"),
                   QTWEBENGINE_CHROMIUM_FLAGS="--disable-gpu", WECHAT_BRIDGE_NO_UPDATE_CHECK="1",
                   WECHAT_BRIDGE_DISABLE_AUTO_WECHAT="1")
        for key in ("APPDATA", "LOCALAPPDATA"):
            Path(env[key]).mkdir()

        def execute(args, cwd=root, timeout=180):
            result = subprocess.run(args, cwd=cwd, env=env, timeout=timeout,
                                    creationflags=subprocess.CREATE_NO_WINDOW, capture_output=True)
            assert result.returncode == 0, (
                Path(args[0]).name, result.returncode,
                result.stdout.decode("utf-8", "replace")[-400:],
                result.stderr.decode("utf-8", "replace")[-400:],
            )
            return result.stdout.decode("utf-8", "replace")

        def api(exe, method, route, body=None, op_id=""):
            args = [exe, "--task-api", method, route]
            if op_id:
                args += ["--op-id", op_id]
            if body is not None:
                args += ["--body", json.dumps(body, ensure_ascii=False)]
            return json.loads(execute(args, cwd=exe.parent, timeout=60))

        def install(target):
            assert target.resolve().is_relative_to(root)
            execute([setup, *silent, "/NOICONS", "/SANDBOX=1", f"/DIR={target}"])
            exe = target / "BeiyangWorkbench.exe"
            assert exe.is_file()
            for relative in ("bridge/workbench.html", "bridge/tju/personal.js", "bridge/tju/workbench.css",
                             "bridge/tju/checked.svg", "bridge/tju/checked-dark.svg", "bridge/tju/up.svg",
                             "bridge/tju/down.svg", "bridge/tju/theme.css", "bridge/tju/mobile.css",
                             "bridge/workbench_schema.sql", "bridge/personal.sql", "bridge/campus/schema.sql",
                             "licenses/wechat-cli-mit/LICENSE", "wechat-cli/workbench.mjs",
                             "wechat-cli/prepare.mjs", "wechat-cli/node_modules/koffi/index.js",
                             "wechat-cli/node_modules/@koromix/koffi-win32-x64/win32_x64/koffi.node",
                             "playwright/driver/LICENSE",
                             "PySide6/QtWebEngineProcess.exe", "playwright/driver/node.exe"):
                assert (target / "_internal" / relative).is_file(), relative
            forbidden = [p.name for p in target.rglob("*") if p.is_file() and (
                p.name.lower().startswith(("extract_key", "decrypt_db", "decrypt_image", "wechat_cli_location"))
                or p.name.lower() in {".env", "all_keys.json", "keys.json", "auto_worker.json"}
            )]
            assert not forbidden, forbidden
            campus = target / "_internal" / "bridge/tju/campus.js"
            assert "添加考试" in campus.read_text(encoding="utf-8")
            assert "showUnscheduled" in campus.with_name("personal.js").read_text(encoding="utf-8")
            return exe

        def uninstall(target):
            uninstaller = target / "unins000.exe"
            assert uninstaller.resolve().is_relative_to(root)
            execute([uninstaller, *silent])
            # Inno delegates the final removal to a temporary helper. Wait for
            # that process to release its file before removing the test profile.
            deadline = time.monotonic() + 30
            for helper in root.glob("iu-*.tmp/_unins.tmp"):
                while True:
                    try:
                        # An unlocked copy may remain on disk until reboot.
                        with helper.open("r+b"):
                            break
                    except FileNotFoundError:
                        break
                    except PermissionError:
                        if time.monotonic() > deadline:
                            raise AssertionError("Uninstaller helper did not exit")
                        time.sleep(0.25)
            assert not (target / "BeiyangWorkbench.exe").exists()

        def add(exe, title):
            payload = dict(title=title, expected_revision=0, roles=["student"])
            api(exe, "POST", "/api/v1/tasks", payload, op_id=title)

        def check(expected, folder=data):
            with closing(sqlite3.connect((folder / "inbox.db").as_uri()+"?mode=ro",uri=True)) as db:
                assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
                assert [r[0] for r in db.execute("SELECT title FROM tasks ORDER BY id")] == expected
                assert db.execute("SELECT count(*) FROM task_roles").fetchone()[0] == len(expected)

        def desktop(exe):
            # Limit all process checks and termination to our own isolated instance.
            p = subprocess.Popen([exe, "--no-autostart-backend"], cwd=exe.parent, env=env,
                                 creationflags=subprocess.CREATE_NO_WINDOW,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                for _ in range(25):
                    time.sleep(1)
                    assert p.poll() is None, ("desktop exited early", p.returncode)
                    if not (data / "auto_worker.json").is_file():
                        continue
                    probe = subprocess.run(
                        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                         f"if (Get-CimInstance Win32_Process -Filter \"ParentProcessId = {p.pid} AND Name = 'QtWebEngineProcess.exe'\") {{ exit 0 }} else {{ exit 1 }}"],
                        env=env, cwd=root, capture_output=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
                    if probe.returncode == 0:
                        time.sleep(2)
                        assert p.poll() is None
                        return
                raise AssertionError("Qt WebEngine did not start")
            finally:
                if p.poll() is None:
                    p.terminate()
                p.wait(timeout=15)
                time.sleep(1)

        original = root / "程序 A"
        exe = install(original)
        print("initial installation OK", flush=True)
        # Clean machine setup status before any tasks exist: default rules, no Ollama/Node required.
        setup_state = api(exe, "GET", "/api/v1/setup/status")
        assert setup_state["backend"] == "rules" and setup_state["engine_state"] == "offline_ready", setup_state
        assert setup_state["wechat_source"]["builtin_reader_ready"] is True
        assert setup_state["wechat_source"]["bundled_cli_available"] is True
        assert setup_state["wechat_source"]["live_reader_available"] is True
        assert setup_state["needs_onboarding"] is True
        print("clean-sandbox setup/status (rules default) OK", flush=True)

        desktop(exe)
        fresh_cfg = json.loads((data / "auto_worker.json").read_text(encoding="utf-8"))
        assert fresh_cfg["backend"] == "rules", fresh_cfg
        print("packaged desktop, Qt WebEngine and rules default config OK", flush=True)

        # Verify offline WeChat paste preview & commit inside the frozen EXE.
        pasted_text = "请在明天18:00前提交实验报告"
        preview = api(exe, "POST", "/api/v1/imports/paste/preview", dict(
            raw_text=pasted_text, source_platform="wechat", engine="rules", expected_revision=0))
        assert preview["engine_used"] == "rules" and len(preview["items"]) == 1, preview
        committed = api(exe, "POST", "/api/v1/imports/paste/commit", dict(
            raw_text=pasted_text, source_platform="wechat", engine="rules", expected_revision=0,
            items=preview["items"], source_revision=preview["source_revision"],
            source_id=preview["source_id"], input_hash=preview["input_hash"]), op_id="clean-paste-1")
        assert committed["added_count"] == 1, committed
        pasted_title = committed["added_tasks"][0]["title"]
        print("packaged offline paste preview & commit OK", flush=True)

        # Verify built-in Python native WeChat SQLite + Zstd reader & DPAPI profile storage inside the frozen EXE.
        snapshot = root / "synthetic_wx_snapshot"
        group, _ = _seed_native_snapshot(snapshot)
        def sync():
            return json.loads(execute([exe, "--sync-wechat-once"], cwd=exe.parent, timeout=60))

        first_cli = api(exe, "POST", "/api/v1/setup/wechat-source",
                        dict(reader_mode="bundled", wechat_data_dir=str(snapshot)))
        assert first_cli["wechat_diagnosis"]["code"] == "ready"
        assert sync()["skip_code"] == "no_scope"
        tested = api(exe, "POST", "/api/v1/setup/test-wechat",
                     dict(reader_mode="native", wechat_data_dir=str(snapshot)))
        assert tested["wechat_diagnosis"]["code"] == "ready" and tested["wechat_diagnosis"]["db_count"] == 3, tested
        saved_wx = api(exe, "POST", "/api/v1/setup/wechat-source",
                       dict(reader_mode="native", wechat_data_dir=str(snapshot)))
        assert saved_wx["saved"] is True and saved_wx["wechat_diagnosis"]["reader_mode"] == "native"
        convs = api(exe, "GET", "/api/v1/providers/wechat/conversations")
        assert convs["diagnosis"]["code"] == "ready_empty_selection", convs
        assert any(c["talker"] == group and c["name"] == "合成班级" and not c["enabled"]
                   for c in convs["conversations"]), convs

        assert sync()["skip_code"] == "no_scope"
        today = date.today()
        api(exe, "POST", "/api/v1/providers/wechat/selection", dict(
            account_key=convs["account_key"], expected_revision=convs["revision"], mode="selected",
            conversations=[dict(talker=group, name="合成班级", chat_type="group", selected=True,
                                history=[(today - timedelta(days=6)).isoformat(), today.isoformat()])]),
            op_id="clean-selection")
        pulled = sync()
        assert pulled == dict(ok=True, sessions_checked=1, saved=2, added_count=1), pulled
        repeated = sync()
        assert repeated["ok"] and repeated["saved"] == repeated["added_count"] == 0, repeated
        with closing(sqlite3.connect((data / "inbox.db").as_uri()+"?mode=ro", uri=True)) as db:
            (native_title,) = db.execute("""
                SELECT DISTINCT t.title FROM tasks t JOIN evidence e ON t.task_uuid=e.task_id
                JOIN source_events m USING(event_id) JOIN sources s USING(source_id)
                WHERE s.provider='wechat' AND s.account_key=? AND s.talker=? AND t.decision='candidate'
                AND m.body LIKE '%数据库实验报告%'""", (convs["account_key"], group)).fetchone()
            assert "数据库实验报告" in native_title and native_title != pasted_title
            assert db.execute("SELECT count(*) FROM tasks").fetchone()[0] == 2
        print("packaged authorized native SQLite + Zstd + rules candidate and replay OK", flush=True)
        detect_out = execute([exe, "--detect"], cwd=exe.parent, timeout=60)
        assert "内置微信只读引擎" in detect_out and "模拟用户" not in detect_out and str(root) not in detect_out
        # Require a new event from the installed service, not just an existing cached task.
        saved = api(exe, "POST", "/api/v1/setup/wechat-source", dict(reader_mode="bundled"))
        report = saved["wechat_diagnosis"]
        assert report["reader_mode"] == "bundled" and report["has_cli"] and report["has_node"], report
        directory = api(exe, "GET", "/api/v1/providers/wechat/conversations")
        assert directory["account_key"] == convs["account_key"] and "secret-preview" not in str(directory)
        assert any(c["name"] == "合成班级" and c["enabled"] for c in directory["conversations"])
        new_body = zstandard.ZstdCompressor().compress("今日任务：\n1. 上传体育课报名表".encode())
        with closing(sqlite3.connect(snapshot / "message/message_0.db")) as db, db:
            name = "Msg_" + hashlib.md5(group.encode(), usedforsecurity=False).hexdigest()
            # The one-off history request has expired. A late arrival before selection
            # must be ignored while the new notification after selection is processed.
            db.execute(f"INSERT INTO {name} VALUES(3,?,1,CAST(? AS TEXT),NULL,0,'',NULL,9000002,1)",
                       (int(time.time()) - 1800, b"outside-scope"))
            db.execute(f"INSERT INTO {name} VALUES(4,?,1,CAST(? AS TEXT),NULL,2,'',NULL,9000003,2)",
                       (int(time.time()), new_body))
        pulled = sync()
        assert pulled == dict(ok=True, sessions_checked=1, saved=1, added_count=1), pulled
        repeated = sync()
        assert repeated["ok"] and repeated["saved"] == repeated["added_count"] == 0, repeated
        with closing(sqlite3.connect((data / "inbox.db").as_uri()+"?mode=ro", uri=True)) as db:
            (cli_title,) = db.execute("SELECT title FROM tasks WHERE title LIKE '%体育课报名表%'").fetchone()
            assert not db.execute("SELECT 1 FROM source_events WHERE body='outside-scope'").fetchone()
        print("packaged wechat-cli directory, incremental Zstd task and replay OK", flush=True)
        # Exercise win32crypt DPAPI packing inside frozen EXE, then switch back to offline rules.
        api(exe, "POST", "/api/v1/setup/engine", dict(
            backend="openai_compatible", base_url="https://open.bigmodel.cn/api/paas/v4",
            model="glm-4.5-air", api_key="synthetic-test-key"))
        def protected_config():
            raw = (data / "auto_worker.json").read_text(encoding="utf-8")
            assert "synthetic-test-key" not in raw
            cfg = json.loads(raw)
            assert cfg["api_key"] == cfg["deepseek_api_key"] == ""
            return cfg

        assert protected_config()["api_key_protected"]
        status = api(exe, "GET", "/api/v1/setup/status")
        assert status["has_api_key"] is True and status["api_key_masked"] == "synth***ey"
        assert "synthetic-test-key" not in json.dumps(status)
        api(exe, "POST", "/api/v1/setup/engine", dict(backend="rules", dismiss_onboarding=True))
        saved_cfg = protected_config()
        assert saved_cfg["backend"] == "rules" and saved_cfg["model_profiles"]["zhipu"].get("protected")
        assert not {"api_key_protected", "deepseek_api_key_protected"} & saved_cfg.keys()
        print("packaged redacted --detect and active + inactive DPAPI OK", flush=True)

        add(exe, "测试任务一")
        expected_titles = [pasted_title, native_title, cli_title, "测试任务一"]
        with closing(sqlite3.connect((data / "inbox.db").as_uri()+"?mode=ro", uri=True)) as db:
            assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
            assert [r[0] for r in db.execute("SELECT title FROM tasks ORDER BY id")] == expected_titles
        settings = (data / "auto_worker.json").read_bytes()
        marker = data / "materials" / "持久化测试.txt"
        marker.parent.mkdir(exist_ok=True)
        marker.write_bytes(b"fixture")
        assert not list(original.glob("*.db*")) and not list(original.glob("*.json"))
        execute([exe, "--backup", root / "backup"])
        execute([exe, "--restore", root / "backup", root / "recovered"])
        with closing(sqlite3.connect((root / "recovered" / "inbox.db").as_uri()+"?mode=ro", uri=True)) as db:
            assert [r[0] for r in db.execute("SELECT title FROM tasks ORDER BY id")] == expected_titles
        assert (root / "recovered" / "materials" / marker.name).read_bytes() == b"fixture"
        print("verified snapshot and restore OK", flush=True)
        install(original)
        add(exe, "测试任务一")
        assert settings == (data / "auto_worker.json").read_bytes()
        print("in-place reinstall and idempotency OK", flush=True)
        uninstall(original)
        assert marker.read_bytes() == b"fixture"
        moved = root / "安装到另一个位置"
        exe = install(moved)
        assert api(exe, "GET", "/api/v1/setup/status")["wechat_diagnosis"]["code"] == "ready"
        add(exe, "测试任务二")
        expected_titles.append("测试任务二")
        with closing(sqlite3.connect((data / "inbox.db").as_uri()+"?mode=ro", uri=True)) as db:
            assert [r[0] for r in db.execute("SELECT title FROM tasks ORDER BY id")] == expected_titles
        assert settings == (data / "auto_worker.json").read_bytes()
        assert marker.read_bytes() == b"fixture"
        assert not list(moved.glob("*.db*")) and not list(moved.glob("*.json"))
        exam = dict(title="模拟考试", date="2027-03-15", time="09:30", place="考场甲", seat="18",
                    expected_revision=0)
        for _ in range(2):
            api(exe, "POST", "/api/v1/campus/exam", exam, op_id="exam-replay")
        with closing(sqlite3.connect((data / "inbox.db").as_uri()+"?mode=ro",uri=True)) as db:
            row = db.execute("""SELECT starts_at,timezone,metadata FROM tasks JOIN task_sources
                                ON task_id=task_uuid WHERE tasks.kind='exam' AND provider='manual-exam'""").fetchone()
            assert row[:2] == ("2027-03-15 09:30", "Asia/Shanghai")
            assert json.loads(row[2]) == {"place": "考场甲", "seat": "18"}
        print("packaged manual exam form, creation and idempotency OK", flush=True)
        uninstall(moved)
        expected_titles.append("模拟考试")
        with closing(sqlite3.connect((data / "inbox.db").as_uri()+"?mode=ro", uri=True)) as db:
            assert [r[0] for r in db.execute("SELECT title FROM tasks ORDER BY id")] == expected_titles
        print("uninstall, reinstall to another directory and retention OK", flush=True)


if __name__ == "__main__":
    run(sys.argv[1])
