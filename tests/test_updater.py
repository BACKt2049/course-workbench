"""Unit & integration tests for bridge.updater (real local HTTP mock, real ZIP & real Git)."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

if str(PROJECT_ROOT := Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from bridge.updater import (
    apply_update,
    check_for_updates,
    detect_install_mode,
    is_newer_version,
    is_protected_relpath,
    main as updater_main,
    parse_version,
)


def _make_zip_bytes(entries: dict[str, bytes]) -> tuple[bytes, str]:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
    raw = buf.getvalue()
    return raw, hashlib.sha256(raw).hexdigest().lower()


def _run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )


class _MockGitHubServer:
    def __init__(self) -> None:
        self.release_status = 200
        self.release_payload: dict = {}
        self.commit_status = 200
        self.commit_payload: dict = {}
        self.zip_routes: dict[str, bytes] = {}

        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def _send_json(self, code: int, obj: dict) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/repos/shisisishi/wechat-agent-bridge/releases/latest":
                    self._send_json(owner.release_status, owner.release_payload)
                elif self.path == "/repos/shisisishi/wechat-agent-bridge/commits/main":
                    self._send_json(owner.commit_status, owner.commit_payload)
                elif self.path in owner.zip_routes:
                    raw = owner.zip_routes[self.path]
                    self.send_response(200)
                    self.send_header("Content-Type", "application/zip")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                else:
                    self._send_json(404, {"message": "Not Found"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class UpdaterVersionTests(unittest.TestCase):
    def test_parse_version_and_is_newer(self) -> None:
        self.assertEqual(parse_version("v3.0.0"), (3, 0, 0))
        self.assertEqual(parse_version("3.1.0-beta.1"), (3, 1, 0))
        self.assertEqual(parse_version("2.0.0"), (2, 0, 0))
        self.assertEqual(parse_version(""), (0, 0, 0))

        self.assertTrue(is_newer_version("v3.1.0", "3.0.0"))
        self.assertTrue(is_newer_version("3.1.0-beta.1", "3.0.0"))
        self.assertTrue(is_newer_version("3.1.0-beta.2", "3.1.0-beta.1"))
        self.assertTrue(is_newer_version("3.1.0", "3.1.0-beta.1"))
        self.assertFalse(is_newer_version("3.1.0-beta.1", "3.1.0"))
        self.assertFalse(is_newer_version("v3.0.0", "3.0.0"))
        self.assertFalse(is_newer_version("2.9.9", "3.0.0"))

    def test_protected_relpath_rules(self) -> None:
        for p in (
            ".git/HEAD",
            ".env",
            ".env.local",
            ".venv/pyvenv.cfg",
            "venv/bin/python",
            "node_modules/pkg/index.js",
            "bridge/__pycache__/x.pyc",
            ".update_backup/backup_1/run.py",
            "decrypted/msg.db",
            "inbox.db",
            "inbox.db-wal",
            "inbox.db-shm",
            "config.json",
            "auto_worker.json",
            "widget_ui_state.json",
            "hybrid_sources.json",
            "third_party/wechat-cli/.env",
            "third_party/wechat-cli/decrypted/a.db",
            "third_party/wechat-cli/node_modules/foo/bar.js",
        ):
            self.assertTrue(is_protected_relpath(p), f"Should protect {p}")

        for allowed in (
            "run.py",
            "bridge/updater.py",
            "qq_todo/config.py",
            "requirements.txt",
            "assets/qq_todo.png",
        ):
            self.assertFalse(is_protected_relpath(allowed), f"Should allow {allowed}")


class UpdaterIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mock_gh = _MockGitHubServer()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.mock_gh.close()

    def test_check_for_updates_prefers_zip_asset_and_fallback_404(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(detect_install_mode(root), "zip")

            zip_url = f"{self.mock_gh.base_url}/downloads/release-v3.1.0.zip"
            self.mock_gh.release_status = 200
            self.mock_gh.release_payload = {
                "tag_name": "v3.1.0",
                "name": "v3.1.0 Hybrid Release",
                "body": "- Added QQ sync\n- Added updater",
                "published_at": "2026-12-04T10:00:00Z",
                "html_url": "https://github.com/shisisishi/wechat-agent-bridge/releases/tag/v3.1.0",
                "zipball_url": f"{self.mock_gh.base_url}/downloads/zipball.zip",
                "target_commitish": "abcdef1234567890",
                "assets": [
                    {
                        "name": "wechat-agent-bridge-v3.1.0.zip",
                        "browser_download_url": zip_url,
                        "digest": "sha256:" + "a" * 64,
                    }
                ],
            }

            info = check_for_updates(
                current_version="3.0.0",
                project_root=root,
                api_base_url=self.mock_gh.base_url,
            )
            self.assertTrue(info["ok"], info)
            self.assertTrue(info["has_update"])
            self.assertEqual(info["latest_version"], "3.1.0")
            self.assertEqual(info["zip_url"], zip_url)
            self.assertEqual(info["zip_sha256"], "a" * 64)
            self.assertEqual(info["remote_commit"], "abcdef1")
            self.assertEqual(info["install_mode"], "zip")

            # Fallback to zipball_url when assets list has no .zip
            self.mock_gh.release_payload["assets"] = []
            info2 = check_for_updates(
                current_version="3.1.0",
                project_root=root,
                api_base_url=self.mock_gh.base_url,
            )
            self.assertTrue(info2["ok"])
            self.assertFalse(info2["has_update"])
            self.assertEqual(info2["zip_url"], f"{self.mock_gh.base_url}/downloads/zipball.zip")

            # Fallback to /commits/main when /releases/latest returns 404
            self.mock_gh.release_status = 404
            self.mock_gh.release_payload = {"message": "Not Found"}
            self.mock_gh.commit_status = 200
            self.mock_gh.commit_payload = {
                "sha": "1234567890abcdef1234567890abcdef12345678",
                "html_url": "https://github.com/shisisishi/wechat-agent-bridge/commit/1234567",
                "commit": {
                    "message": "feat: add hybrid sync\n\ndetails",
                    "committer": {"date": "2026-12-04T11:00:00Z"},
                },
            }
            info3 = check_for_updates(
                current_version="3.0.0",
                project_root=root,
                api_base_url=self.mock_gh.base_url,
            )
            self.assertTrue(info3["ok"], info3)
            self.assertEqual(info3["remote_commit"], "1234567")
            self.assertEqual(info3["release_title"], "feat: add hybrid sync")

    def test_zip_update_overlay_backup_sha256_and_protected_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Existing code & requirements
            (root / "bridge").mkdir(parents=True)
            (root / "bridge" / "sample.py").write_text("OLD_CODE = 1\n", encoding="utf-8")
            (root / "requirements.txt").write_text("PySide6>=6.6.0\n", encoding="utf-8")

            # Protected files that MUST NEVER be overwritten
            protected_contents = {
                ".env": "SECRET_TOKEN=keep-me\n",
                ".env.local": "LOCAL_KEY=keep-me\n",
                "inbox.db": "SQLITE_USER_DATA",
                "inbox.db-wal": "WAL_DATA",
                "config.json": '{"user": "keep"}\n',
                "auto_worker.json": '{"backend": "ollama"}\n',
                "widget_ui_state.json": '{"theme": "obsidian"}\n',
                "hybrid_sources.json": '{"qq_enabled": true}\n',
                "third_party/wechat-cli/.env": "WX_KEY=keep\n",
                "third_party/wechat-cli/decrypted/message_0.db": "DECRYPTED_KEEP",
            }
            for rel, content in protected_contents.items():
                p = root / Path(rel)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding="utf-8")

            # Release ZIP with single top-level directory prefix trying to overwrite both normal & protected files
            zip_entries = {
                "wechat-agent-bridge-3.1.0/bridge/sample.py": b"NEW_CODE = 2\n",
                "wechat-agent-bridge-3.1.0/bridge/new_mod.py": b"CREATED = True\n",
                "wechat-agent-bridge-3.1.0/requirements.txt": b"PySide6>=6.6.0\ncryptography>=42.0.0\n",
                "wechat-agent-bridge-3.1.0/.env": b"OVERWRITTEN=BAD\n",
                "wechat-agent-bridge-3.1.0/.env.local": b"OVERWRITTEN=BAD\n",
                "wechat-agent-bridge-3.1.0/inbox.db": b"CORRUPTED",
                "wechat-agent-bridge-3.1.0/config.json": b"{}",
                "wechat-agent-bridge-3.1.0/hybrid_sources.json": b"{}",
                "wechat-agent-bridge-3.1.0/third_party/wechat-cli/.env": b"BAD",
                "wechat-agent-bridge-3.1.0/third_party/wechat-cli/decrypted/message_0.db": b"BAD",
            }
            raw_zip, sha256 = _make_zip_bytes(zip_entries)
            self.mock_gh.zip_routes["/downloads/good-3.1.0.zip"] = raw_zip

            # 1) Wrong SHA-256 must abort cleanly without touching any file
            bad_res = apply_update(
                root,
                update_info={
                    "zip_url": f"{self.mock_gh.base_url}/downloads/good-3.1.0.zip",
                    "zip_sha256": "0" * 64,
                },
                force_zip=True,
            )
            self.assertFalse(bad_res["ok"])
            self.assertIn("SHA-256", bad_res["message"])
            self.assertEqual((root / "bridge" / "sample.py").read_text(encoding="utf-8"), "OLD_CODE = 1\n")

            # 2) Valid SHA-256 updates code, backs up replaced files, skips all protected files
            res = apply_update(
                root,
                update_info={
                    "zip_url": f"{self.mock_gh.base_url}/downloads/good-3.1.0.zip",
                    "zip_sha256": sha256,
                },
                force_zip=True,
                backup=True,
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["mode"], "zip")
            self.assertEqual(res["updated_files_count"], 3)
            self.assertEqual(res["skipped_protected_count"], 7)
            self.assertTrue(res["requirements_changed"])
            self.assertTrue(Path(res["backup_dir"]).is_dir())
            self.assertEqual(
                (Path(res["backup_dir"]) / "bridge" / "sample.py").read_text(encoding="utf-8"),
                "OLD_CODE = 1\n",
            )
            self.assertEqual((root / "bridge" / "sample.py").read_text(encoding="utf-8"), "NEW_CODE = 2\n")
            self.assertEqual((root / "bridge" / "new_mod.py").read_text(encoding="utf-8"), "CREATED = True\n")

            # Every protected file must remain untouched
            for rel, expected in protected_contents.items():
                self.assertEqual((root / Path(rel)).read_text(encoding="utf-8"), expected, rel)

    def test_zip_slip_attacks_are_strictly_blocked(self) -> None:
        attacks = [
            {"pkg/../../evil.txt": b"pwned", "pkg/run.py": b"ok"},
            {"/etc/passwd": b"pwned"},
            {r"C:\Windows\evil.txt": b"pwned"},
        ]
        for idx, entries in enumerate(attacks):
            with tempfile.TemporaryDirectory() as tmp:
                parent = Path(tmp)
                root = parent / "app"
                root.mkdir()
                (root / "run.py").write_text("SAFE\n", encoding="utf-8")

                raw_zip, sha256 = _make_zip_bytes(entries)
                route = f"/downloads/slip_{idx}.zip"
                self.mock_gh.zip_routes[route] = raw_zip

                res = apply_update(
                    root,
                    update_info={"zip_url": f"{self.mock_gh.base_url}{route}", "zip_sha256": sha256},
                    force_zip=True,
                )
                self.assertFalse(res["ok"], f"Attack {idx} should fail")
                self.assertIn("Zip-Slip", res["message"])
                self.assertEqual((root / "run.py").read_text(encoding="utf-8"), "SAFE\n")
                self.assertFalse((parent / "evil.txt").exists())

    def test_git_mode_dirty_protection_and_clean_fast_forward(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            remote = base / "remote.git"
            work = base / "work"
            remote.mkdir()

            _run_git(remote, "init", "--bare", "-b", "main")

            # Import two synthetic snapshots into the temporary bare remote.
            # This fixture needs no working tree, Git identity or commit hooks.
            def snapshot(version, extra=""):
                data = (f"commit refs/heads/main\ncommitter Tester <tester@example.com> {1700000000+version} +0000\n"
                        f"data 2\nv{version}\n")
                if version == 2:
                    data += "from refs/heads/main^0\n"
                for name, body in (("app.py", f"VER = {version}\n"),
                                   ("requirements.txt", "PySide6>=6.6.0\n" + extra)):
                    data += f"M 100644 inline {name}\ndata {len(body)}\n{body}\n"
                subprocess.run(["git", "fast-import", "--quiet"], cwd=remote, input=data.encode(), check=True)

            snapshot(1)

            _run_git(base, "clone", str(remote), str(work))
            self.assertEqual(detect_install_mode(work), "git")

            snapshot(2, "cryptography>=42.0.0\n")

            # Dirty working copy must refuse to overwrite
            (work / "local_notes.txt").write_text("untracked\n", encoding="utf-8")
            dirty_res = apply_update(work)
            self.assertFalse(dirty_res["ok"])
            self.assertTrue(dirty_res["needs_manual_merge"])
            self.assertEqual((work / "app.py").read_text(encoding="utf-8"), "VER = 1\n")

            # Clean working copy pulls fast-forward cleanly
            (work / "local_notes.txt").unlink()
            clean_res = apply_update(work)
            self.assertTrue(clean_res["ok"], clean_res)
            self.assertEqual(clean_res["mode"], "git")
            self.assertTrue(clean_res["requirements_changed"])
            self.assertEqual((work / "app.py").read_text(encoding="utf-8"), "VER = 2\n")

    @patch("bridge.updater._default_current_version", return_value="3.1.1")
    def test_cli_check_and_force_zip_json(self, _version) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_zip, sha256 = _make_zip_bytes({"repo-3.2.0/hello.txt": b"world"})
            self.mock_gh.zip_routes["/downloads/cli-3.2.0.zip"] = raw_zip
            self.mock_gh.release_status = 200
            self.mock_gh.release_payload = {
                "tag_name": "v3.2.0",
                "name": "v3.2.0",
                "body": "CLI test",
                "published_at": "2026-12-04T12:00:00Z",
                "html_url": "https://github.com/shisisishi/wechat-agent-bridge/releases/tag/v3.2.0",
                "assets": [
                    {
                        "name": "bridge-v3.2.0.zip",
                        "browser_download_url": f"{self.mock_gh.base_url}/downloads/cli-3.2.0.zip",
                        "digest": f"sha256:{sha256}",
                    }
                ],
            }

            buf_chk = io.StringIO()
            with contextlib.redirect_stdout(buf_chk):
                rc1 = updater_main(
                    ["--check", "--json", "--project-root", str(root), "--api-base-url", self.mock_gh.base_url]
                )
            self.assertEqual(rc1, 0)
            chk_data = json.loads(buf_chk.getvalue())
            self.assertTrue(chk_data["has_update"])

            buf_upd = io.StringIO()
            with contextlib.redirect_stdout(buf_upd):
                rc2 = updater_main(
                    [
                        "--update",
                        "--force-zip",
                        "--json",
                        "--project-root",
                        str(root),
                        "--api-base-url",
                        self.mock_gh.base_url,
                    ]
                )
            self.assertEqual(rc2, 0)
            upd_data = json.loads(buf_upd.getvalue())
            self.assertTrue(upd_data["ok"])
            self.assertEqual((root / "hello.txt").read_text(encoding="utf-8"), "world")


if __name__ == "__main__":
    unittest.main(verbosity=2)
