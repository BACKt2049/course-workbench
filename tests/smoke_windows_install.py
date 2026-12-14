"""Windows x64 only. Exercise our installer in a disposable, per-test profile."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time


def run(setup):
    setup = Path(setup).resolve(strict=True)
    assert os.name == "nt" and setup.name.startswith("BeiyangWorkbench-")
    silent = ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"]
    with tempfile.TemporaryDirectory(prefix="by-install-") as temp:
        root = Path(temp).resolve()
        home = root / "模拟用户"
        home.mkdir()
        data = home / ".wechat-agent-bridge"
        env = dict(os.environ, HOME=str(home), USERPROFILE=str(home),
                   APPDATA=str(home / "Roaming"), LOCALAPPDATA=str(home / "Local"),
                   TEMP=temp, TMP=temp, QT_QPA_PLATFORM="offscreen", QT_QUICK_BACKEND="software",
                   QTWEBENGINE_CHROMIUM_FLAGS="--disable-gpu", WECHAT_BRIDGE_NO_UPDATE_CHECK="1")
        for key in ("WECHAT_BRIDGE_DATA_DIR", "WECOM_TODO_HOME", "QQ_TODO_HOME",
                    "WECHAT_BRIDGE_DEFAULT_THEME", "PYTHONPATH", "PYTHONHOME"):
            env.pop(key, None)
        for key in ("APPDATA","LOCALAPPDATA"):
            Path(env[key]).mkdir()

        def execute(args, cwd=root, timeout=180):
            result = subprocess.run(args, cwd=cwd, env=env, timeout=timeout,
                                    creationflags=subprocess.CREATE_NO_WINDOW, capture_output=True)
            assert result.returncode == 0, (Path(args[0]).name, result.returncode)

        def install(target):
            assert target.resolve().is_relative_to(root)
            execute([setup, *silent, "/NOICONS", "/SANDBOX=1", f"/DIR={target}"])
            exe = target / "BeiyangWorkbench.exe"
            assert exe.is_file()
            for relative in ("bridge/workbench.html", "bridge/tju/personal.js", "bridge/tju/workbench.css",
                             "bridge/tju/checked.svg", "bridge/tju/checked-dark.svg", "bridge/tju/up.svg",
                             "bridge/tju/down.svg", "bridge/tju/theme.css", "bridge/tju/mobile.css",
                             "bridge/workbench_schema.sql", "bridge/personal.sql", "bridge/campus/schema.sql",
                             "PySide6/QtWebEngineProcess.exe", "playwright/driver/node.exe"):
                assert (target / "_internal" / relative).is_file(), relative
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
            payload = json.dumps(dict(title=title, expected_revision=0, roles=["student"]))
            execute([exe, "--task-api", "POST", "/api/v1/tasks", "--op-id", title,
                     "--body", payload], cwd=exe.parent, timeout=60)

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
                        capture_output=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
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
        add(exe, "测试任务一")
        check(["测试任务一"])
        desktop(exe)
        print("packaged desktop and Qt WebEngine OK", flush=True)
        settings = (data / "auto_worker.json").read_bytes()
        marker = data / "materials" / "持久化测试.txt"
        marker.parent.mkdir(exist_ok=True)
        marker.write_bytes(b"fixture")
        assert not list(original.glob("*.db*")) and not list(original.glob("*.json"))
        execute([exe, "--backup", root / "backup"])
        execute([exe, "--restore", root / "backup", root / "recovered"])
        check(["测试任务一"], root / "recovered")
        assert (root / "recovered" / "materials" / marker.name).read_bytes() == b"fixture"
        print("verified snapshot and restore OK", flush=True)
        install(original)
        add(exe, "测试任务一")
        check(["测试任务一"])
        assert settings == (data / "auto_worker.json").read_bytes()
        print("in-place reinstall and idempotency OK", flush=True)
        uninstall(original)
        check(["测试任务一"])
        assert marker.read_bytes() == b"fixture"
        moved = root / "安装到另一个位置"
        exe = install(moved)
        add(exe, "测试任务二")
        check(["测试任务一","测试任务二"])
        assert settings == (data / "auto_worker.json").read_bytes()
        assert marker.read_bytes() == b"fixture"
        assert not list(moved.glob("*.db*")) and not list(moved.glob("*.json"))
        exam = dict(title="模拟考试", date="2027-03-15", time="09:30", place="考场甲", seat="18",
                    expected_revision=0)
        for _ in range(2):
            execute([exe, "--task-api", "POST", "/api/v1/campus/exam", "--op-id", "exam-replay",
                     "--body", json.dumps(exam)], cwd=exe.parent)
        with closing(sqlite3.connect((data / "inbox.db").as_uri()+"?mode=ro",uri=True)) as db:
            row = db.execute("""SELECT starts_at,timezone,metadata FROM tasks JOIN task_sources
                                ON task_id=task_uuid WHERE tasks.kind='exam' AND provider='manual-exam'""").fetchone()
            assert row[:2] == ("2027-03-15 09:30", "Asia/Shanghai")
            assert json.loads(row[2]) == {"place": "考场甲", "seat": "18"}
        print("packaged manual exam form, creation and idempotency OK", flush=True)
        uninstall(moved)
        check(["测试任务一","测试任务二","模拟考试"])
        print("uninstall, reinstall to another directory and retention OK", flush=True)


if __name__ == "__main__":
    run(sys.argv[1])
