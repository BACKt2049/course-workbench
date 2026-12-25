"""GitHub repository version checker and safe one-click updater (stdlib-only).

Supports both Git clones (`git fetch` + `git pull --ff-only`) and ZIP release overlays
with SHA-256 verification, strict Zip-Slip blocking, automatic backup, and ironclad
protection of user secrets, runtime databases, and local configuration files.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from http.client import HTTPException
from datetime import datetime
from pathlib import Path
from typing import Any

if __package__:
    from .http_client import opener_for_url as _opener_for_url
else:  # Direct invocation of bridge/updater.py.
    from http_client import opener_for_url as _opener_for_url

GITHUB_OWNER = "BACKt2049"
GITHUB_REPO = "course-workbench"
REPO_WEB_URL = f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}"
DEFAULT_API_BASE_URL = "https://api.github.com"

_USER_AGENT = f"{GITHUB_REPO}-updater/4.0"

# Directories / files / globs that MUST NEVER be overwritten or deleted during an update.
PROTECTED_DIR_NAMES = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".update_backup",
        "decrypted",
        "workspaces", "materials", "backups", "bundles", "results", "logs", "output", ".playwright-cli",
    }
)

PROTECTED_FILE_NAMES = frozenset(
    {
        ".env",
        "config.json",
        "auto_worker.json",
        "widget_ui_state.json",
        "hybrid_sources.json",
        "wecom_config.json",
        "mobile_sync.json", "ipc_token.txt", "bridge_runtime.json", "backup.json",
    }
)

PROTECTED_FILE_GLOBS = (
    ".env.*",
    "*.db",
    "*.db-wal",
    "*.db-shm",
    "*.db-journal",
    "*.sqlite",
    "*.sqlite3",
    "*watermarks*.json", "*.key", "*.pem",
)

PROTECTED_REL_PREFIXES = (
    "third_party/wechat-cli/.env",
    "third_party/wechat-cli/decrypted",
    "third_party/wechat-cli/node_modules",
)

_CORE_VER_RE = re.compile(r"^\s*[vV]?(\d+(?:\.\d+)*)")
_PRERELEASE_RE = re.compile(r"^\s*[vV]?\d+(?:\.\d+)*(?:-([0-9A-Za-z.\-]+))?")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def _default_current_version() -> str:
    try:
        from . import __version__

        return str(__version__ or "0.0.0")
    except Exception:
        return "0.0.0"


def _default_project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def parse_version(ver: str) -> tuple[int, ...]:
    """Parse a version tag like `v3.0.0` or `3.1.0-beta.1` into a numeric tuple."""
    raw = str(ver or "").strip()
    if not raw:
        return (0, 0, 0)
    match = _CORE_VER_RE.match(raw)
    if not match:
        nums = re.findall(r"\d+", raw)
        if not nums:
            return (0, 0, 0)
        return tuple(int(n) for n in nums[:4])
    return tuple(int(part) for part in match.group(1).split("."))


def _parse_prerelease(ver: str) -> tuple[tuple[int, int | str], ...]:
    raw = str(ver or "").strip()
    match = _PRERELEASE_RE.match(raw)
    if not match or not match.group(1):
        return ()
    tokens: list[tuple[int, int | str]] = []
    for part in match.group(1).split("."):
        if part.isdigit():
            tokens.append((0, int(part)))
        else:
            tokens.append((1, part.lower()))
    return tuple(tokens)


def is_newer_version(latest: str, current: str) -> bool:
    """Return True if `latest` is strictly newer than `current` (handles v-prefix & prereleases)."""
    lat_core = parse_version(latest)
    cur_core = parse_version(current)
    max_len = max(len(lat_core), len(cur_core), 3)
    lat_pad = lat_core + (0,) * (max_len - len(lat_core))
    cur_pad = cur_core + (0,) * (max_len - len(cur_core))
    if lat_pad != cur_pad:
        return lat_pad > cur_pad

    lat_pre = _parse_prerelease(latest)
    cur_pre = _parse_prerelease(current)
    if not lat_pre and not cur_pre:
        return False
    # Stable release is newer than a prerelease of the same core version
    if not lat_pre and cur_pre:
        return True
    if lat_pre and not cur_pre:
        return False
    return lat_pre > cur_pre


def detect_install_mode(project_root: Path) -> str:
    """Return `'installer'` when frozen, `'git'` if `.git` exists in `project_root`, otherwise `'zip'`."""
    if getattr(sys, "frozen", False):
        return "installer"
    root = Path(project_root)
    return "git" if (root / ".git").exists() else "zip"


def _http_get_json(url: str, timeout: float = 8.0) -> tuple[int, Any, str]:
    """Perform a GET request expecting JSON; returns `(status_code, data, error_message)`."""
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": _USER_AGENT,
        },
        method="GET",
    )
    try:
        opener = _asset_opener(url) if getattr(sys, "frozen", False) else _opener_for_url(url)
        with opener.open(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            body = resp.read().decode("utf-8", errors="replace")
            return status, json.loads(body), ""
    except urllib.error.HTTPError as exc:
        code = int(getattr(exc, "code", 0) or 0)
        try:
            err_body = exc.read().decode("utf-8", errors="replace").strip()[:240]
        except Exception:
            err_body = ""
        return code, None, f"HTTP {code}: {err_body or exc.reason}"
    except Exception as exc:
        return 0, None, str(exc)


def _run_git(project_root: Path, args: list[str], timeout: float = 30.0) -> tuple[int, str, str]:
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(project_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=creation_flags,
        )
        return int(proc.returncode), proc.stdout.strip(), proc.stderr.strip()
    except FileNotFoundError:
        return 127, "", "未找到 git 命令"
    except Exception as exc:
        return 1, "", str(exc)


def _get_local_git_commit(project_root: Path) -> str:
    rc, out, _ = _run_git(project_root, ["rev-parse", "--short", "HEAD"], timeout=8.0)
    return out.strip() if rc == 0 else ""


def _extract_release_zip_asset(release_data: dict[str, Any]) -> tuple[str, str]:
    """Prefer an uploaded `.zip` release asset (and its sha256 digest); fallback to `zipball_url`."""
    assets = release_data.get("assets")
    if isinstance(assets, list):
        for asset in assets:
            if not isinstance(asset, dict):
                continue
            name = str(asset.get("name") or "").strip().lower()
            dl_url = str(asset.get("browser_download_url") or "").strip()
            if dl_url and (name.endswith(".zip") or dl_url.lower().endswith(".zip")):
                digest = str(asset.get("digest") or "").strip()
                sha256 = ""
                if digest.lower().startswith("sha256:"):
                    sha256 = digest.split(":", 1)[1].strip().lower()
                elif re.fullmatch(r"[0-9a-fA-F]{64}", digest):
                    sha256 = digest.lower()
                return dl_url, sha256
    zipball = str(release_data.get("zipball_url") or "").strip()
    return zipball, ""


def _allowed_url(url):
    if not isinstance(url, str) or any(c.isspace() or c == "\\" for c in url):
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
        if not parsed.hostname or parsed.username is not None or parsed.port == 0:
            return False
        return parsed.scheme == "https" or (
            parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost")
        )
    except ValueError:
        return False


class _AssetRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _allowed_url(newurl) or (req.type == "https" and not newurl.startswith("https://")):
            raise ValueError("更新下载地址不安全")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _asset_opener(url):
    if not _allowed_url(url):
        raise ValueError("更新下载地址不安全")
    handlers = [_AssetRedirect()]
    if urllib.parse.urlsplit(url).hostname in {"localhost", "127.0.0.1"}:
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)


def _asset_open(url, timeout):
    return _asset_opener(url).open(urllib.request.Request(url, headers={"User-Agent": _USER_AGENT}), timeout=timeout)


def _installer_asset(data, timeout):
    if not isinstance(data.get("assets"), list):
        return {}
    assets = {a["name"]: a for a in data["assets"] if isinstance(a, dict)
              and isinstance(a.get("name"), str) and _allowed_url(a.get("browser_download_url"))}
    names = [n for n in assets if n.lower().endswith(".exe")]
    if not names:
        return {}
    name = min(names, key=lambda n: "setup" not in n.lower())
    asset = assets[name]
    info = dict(installer_name=name, installer_url=asset["browser_download_url"], installer_sha256="")
    digest = str(asset.get("digest") or "").strip().lower().removeprefix("sha256:")
    if re.fullmatch("[a-f0-9]{64}", digest):
        return dict(info, installer_sha256=digest)
    for side, meta in assets.items():
        dedicated = side.lower() == name.lower() + ".sha256"
        if not dedicated and side.lower() != "sha256sums.txt":
            continue
        try:
            with _asset_open(meta["browser_download_url"], timeout) as response:
                raw = response.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError("校验清单过大")
            for line in raw.decode("utf-8-sig").splitlines():
                parts = line.split(maxsplit=1)
                if not parts or not re.fullmatch("[a-fA-F0-9]{64}", parts[0]):
                    continue
                if (len(parts) == 1 and dedicated) or (len(parts) == 2 and parts[1].removeprefix("*") == name):
                    return dict(info, installer_sha256=parts[0].lower())
            info["installer_error"] = "校验清单没有匹配的安装包"
        except (OSError, ValueError, HTTPException):
            info["installer_error"] = "无法读取安装包校验清单"
    return info


def installer_available(info):
    sha = info.get("installer_sha256")
    return bool(_allowed_url(info.get("installer_url")) and isinstance(sha, str)
                and re.fullmatch("[a-fA-F0-9]{64}", sha))


def download_and_verify_installer(update_info: dict, *, dest_dir: Path | None = None,
                                  timeout: float = 120.0) -> dict:
    if not installer_available(update_info):
        return dict(ok=False, message="安装包地址不安全或缺少有效 SHA-256，请查看 GitHub 发布页。")
    temp = None
    try:
        if dest_dir is not None:
            dest_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        with _asset_open(update_info["installer_url"], timeout) as response, tempfile.NamedTemporaryFile(
            dir=dest_dir, prefix="BeiyangSetup-", suffix=".tmp", delete=False
        ) as output:
            temp = Path(output.name)
            for chunk in iter(lambda: response.read(1024 * 1024), b""):
                output.write(chunk)
                digest.update(chunk)
        if not temp.stat().st_size or digest.hexdigest() != update_info["installer_sha256"].lower():
            return dict(ok=False, message="安装包 SHA-256 校验失败，已阻止安装。")
        path = temp.with_suffix(".exe")
        temp.rename(path)
        return dict(ok=True, installer_path=str(path), sha256=digest.hexdigest())
    except (OSError, ValueError, HTTPException):
        return dict(ok=False, message="安装包下载失败，请检查网络、磁盘空间与权限。")
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def launch_installer_update(installer_path: Path, *, silent: bool = True, popen=None) -> dict:
    path = Path(installer_path)
    if path.suffix.lower() != ".exe" or path.is_symlink() or not path.is_file():
        return dict(ok=False, message="请选择有效的 EXE 安装包")
    args = [str(path.resolve())]
    if silent:
        args.append("/SILENT")
    args.extend(["/CLOSEAPPLICATIONS", "/RESTARTAPPLICATIONS"])
    try:
        (popen or subprocess.Popen)(args, shell=False)
    except OSError:
        return dict(ok=False, message="无法启动安装包，请检查文件权限。")
    return dict(ok=True)


def _normalize_commit_short(value: str) -> str:
    raw = str(value or "").strip()
    if re.fullmatch(r"[0-9a-fA-F]{7,40}", raw):
        return raw[:7].lower()
    return ""


def check_for_updates(
    current_version: str | None = None,
    project_root: Path | None = None,
    timeout: float = 8.0,
    api_base_url: str | None = None,
) -> dict[str, Any]:
    """Check GitHub Releases (falling back to `/commits/main` on 404) for newer versions."""
    root = Path(project_root) if project_root is not None else _default_project_root()
    cur_ver = str(current_version or _default_current_version()).strip()
    install_mode = detect_install_mode(root)
    local_commit = _get_local_git_commit(root) if install_mode == "git" else ""

    api_base = str(api_base_url or DEFAULT_API_BASE_URL).strip().rstrip("/")
    release_endpoint = f"{api_base}/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases/latest"

    base_result: dict[str, Any] = {
        "ok": False,
        "has_update": False,
        "current_version": cur_ver,
        "latest_version": cur_ver,
        "release_title": "",
        "release_notes": "",
        "published_at": "",
        "release_url": f"{REPO_WEB_URL}/releases",
        "installer_url": "",
        "installer_name": "",
        "installer_sha256": "",
        "zip_url": "",
        "zip_sha256": "",
        "install_mode": install_mode,
        "local_commit": local_commit,
        "remote_commit": "",
        "error": "",
    }

    status, data, err = _http_get_json(release_endpoint, timeout=timeout)
    if status == 200 and isinstance(data, dict):
        tag_name = str(data.get("tag_name") or "").strip()
        latest_ver = tag_name[1:] if tag_name.lower().startswith("v") else (tag_name or cur_ver)
        zip_url, zip_sha256 = _extract_release_zip_asset(data)
        remote_commit = _normalize_commit_short(str(data.get("target_commitish") or ""))
        has_update = is_newer_version(latest_ver, cur_ver)

        base_result.update(
            {
                "ok": True,
                "has_update": has_update,
                "latest_version": latest_ver,
                "release_title": str(data.get("name") or tag_name or f"v{latest_ver}").strip(),
                "release_notes": str(data.get("body") or "").strip(),
                "published_at": str(data.get("published_at") or "").strip(),
                "release_url": str(data.get("html_url") or f"{REPO_WEB_URL}/releases").strip(),
                "zip_url": zip_url,
                "zip_sha256": zip_sha256,
                "remote_commit": remote_commit,
                "error": "",
            }
        )
        if install_mode == "installer":
            base_result.update(_installer_asset(data, timeout))
        return base_result

    if status == 404:
        # Repository has no formal GitHub Release yet; fall back to `commits/main`
        commit_endpoint = f"{api_base}/repos/{GITHUB_OWNER}/{GITHUB_REPO}/commits/main"
        c_status, c_data, c_err = _http_get_json(commit_endpoint, timeout=timeout)
        if c_status == 200 and isinstance(c_data, dict):
            remote_sha = str(c_data.get("sha") or "").strip()
            remote_short = _normalize_commit_short(remote_sha)
            commit_obj = c_data.get("commit") if isinstance(c_data.get("commit"), dict) else {}
            full_msg = str(commit_obj.get("message") or "").strip()
            first_line = full_msg.splitlines()[0].strip() if full_msg else f"main@{remote_short}"
            committer = commit_obj.get("committer") if isinstance(commit_obj.get("committer"), dict) else {}
            author = commit_obj.get("author") if isinstance(commit_obj.get("author"), dict) else {}
            published_at = str(committer.get("date") or author.get("date") or "").strip()
            html_url = str(c_data.get("html_url") or f"{REPO_WEB_URL}/commits/main").strip()
            zip_url = str(
                c_data.get("zip_url")
                or f"{REPO_WEB_URL}/archive/refs/heads/main.zip"
            ).strip()

            has_update = False
            if local_commit and remote_short:
                l_low = local_commit.lower()
                r_low = remote_short.lower()
                has_update = not (r_low.startswith(l_low) or l_low.startswith(r_low))

            base_result.update(
                {
                    "ok": True,
                    "has_update": has_update,
                    "latest_version": cur_ver,
                    "release_title": first_line,
                    "release_notes": full_msg,
                    "published_at": published_at,
                    "release_url": html_url,
                    "zip_url": zip_url,
                    "zip_sha256": "",
                    "remote_commit": remote_short,
                    "error": "",
                }
            )
            return base_result

        base_result["error"] = f"检查更新失败（Releases 404，Commits 回退失败）：{c_err or err}"
        return base_result

    base_result["error"] = f"检查更新失败：{err or '无法连接 GitHub API'}"
    return base_result


def is_protected_relpath(rel_path: str) -> bool:
    """Return True if a relative POSIX path matches any protected user/runtime pattern."""
    norm = str(rel_path or "").replace("\\", "/").lstrip("/")
    if not norm:
        return True
    parts = [p for p in norm.split("/") if p and p != "."]
    if not parts:
        return True

    lower_norm = "/".join(parts).lower()
    for prefix in PROTECTED_REL_PREFIXES:
        p_low = prefix.lower()
        if lower_norm == p_low or lower_norm.startswith(p_low + "/"):
            return True

    for part in parts:
        if part.lower() in PROTECTED_DIR_NAMES:
            return True

    base = parts[-1].lower()
    if base in PROTECTED_FILE_NAMES:
        return True
    for pattern in PROTECTED_FILE_GLOBS:
        if fnmatch.fnmatch(base, pattern):
            return True
    return False


def _file_sha256(path: Path) -> str:
    if not path.is_file():
        return ""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def _validate_zip_member_name(name: str) -> list[str]:
    """Validate a single ZIP entry name against Zip-Slip & absolute paths.

    Returns normalized path parts (empty list for root/dir-only `.`) or raises ValueError.
    """
    raw = str(name or "")
    if not raw or "\x00" in raw:
        raise ValueError(f"非法 ZIP 路径：{raw!r}")
    if raw.startswith("/") or raw.startswith("\\") or _WINDOWS_DRIVE_RE.match(raw):
        raise ValueError(f"检测到绝对路径（Zip-Slip 拦截）：{raw}")
    unified = raw.replace("\\", "/")
    parts = [p for p in unified.split("/") if p and p != "."]
    for p in parts:
        if p == ".." or _WINDOWS_DRIVE_RE.match(p):
            raise ValueError(f"检测到目录穿越路径（Zip-Slip 拦截）：{raw}")
    return parts


def _is_zip_symlink(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0o170000
    return mode == stat.S_IFLNK


def _detect_single_root_prefix(member_parts: list[list[str]]) -> str:
    """Detect if all non-empty ZIP members live inside one common top-level directory."""
    non_empty = [parts for parts in member_parts if parts]
    if not non_empty:
        return ""
    first_dir = non_empty[0][0]
    # Must be a directory prefix shared by all members, with at least one nested file
    has_nested = False
    for parts in non_empty:
        if parts[0] != first_dir:
            return ""
        if len(parts) >= 2:
            has_nested = True
    return first_dir if has_nested else ""


def _atomic_write_bytes(target: Path, content: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.upd.tmp")
    try:
        with open(tmp_path, "wb") as fh:
            fh.write(content)
            fh.flush()
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _download_zip_to_temp(zip_url: str, timeout: float = 60.0) -> tuple[Path, str]:
    req = urllib.request.Request(
        zip_url,
        headers={"User-Agent": _USER_AGENT},
        method="GET",
    )
    opener = _opener_for_url(zip_url)
    fd, tmp_name = tempfile.mkstemp(prefix="wab_update_", suffix=".zip")
    os.close(fd)
    tmp_path = Path(tmp_name)
    hasher = hashlib.sha256()
    try:
        with opener.open(req, timeout=timeout) as resp, open(tmp_path, "wb") as out:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                hasher.update(chunk)
                out.write(chunk)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return tmp_path, hasher.hexdigest().lower()


def _apply_git_update(
    project_root: Path,
    *,
    allow_dirty_git: bool = False,
) -> dict[str, Any]:
    rc, status_out, status_err = _run_git(project_root, ["status", "--porcelain"], timeout=15.0)
    if rc != 0:
        return {
            "ok": False,
            "mode": "git",
            "needs_manual_merge": True,
            "updated_files_count": 0,
            "skipped_protected_count": 0,
            "backup_dir": "",
            "requirements_changed": False,
            "message": f"无法检查 Git 工作区状态：{status_err or 'git status 失败'}",
        }

    if status_out.strip() and not allow_dirty_git:
        return {
            "ok": False,
            "mode": "git",
            "needs_manual_merge": True,
            "updated_files_count": 0,
            "skipped_protected_count": 0,
            "backup_dir": "",
            "requirements_changed": False,
            "message": "检测到本地 Git 仓库有未提交改动，已中止自动拉取以保护你的本地修改（请先保存本地修改）。",
        }

    req_before = _file_sha256(project_root / "requirements.txt")
    head_before = _get_local_git_commit(project_root)

    rc_fetch, _, fetch_err = _run_git(project_root, ["fetch", "origin", "main"], timeout=60.0)
    if rc_fetch != 0:
        return {
            "ok": False,
            "mode": "git",
            "needs_manual_merge": False,
            "updated_files_count": 0,
            "skipped_protected_count": 0,
            "backup_dir": "",
            "requirements_changed": False,
            "message": f"git fetch origin main 失败：{fetch_err}",
        }

    rc_pull, pull_out, pull_err = _run_git(
        project_root, ["pull", "--ff-only", "origin", "main"], timeout=60.0
    )
    if rc_pull != 0:
        return {
            "ok": False,
            "mode": "git",
            "needs_manual_merge": True,
            "updated_files_count": 0,
            "skipped_protected_count": 0,
            "backup_dir": "",
            "requirements_changed": False,
            "message": f"无法 fast-forward 合并（存在分叉改动），请手动合并：{pull_err or pull_out}",
        }

    req_after = _file_sha256(project_root / "requirements.txt")
    head_after = _get_local_git_commit(project_root)
    req_changed = req_before != req_after

    changed_count = 0
    if head_before and head_after and head_before != head_after:
        rc_diff, diff_out, _ = _run_git(
            project_root, ["diff", "--name-only", head_before, head_after], timeout=15.0
        )
        if rc_diff == 0:
            changed_count = len([ln for ln in diff_out.splitlines() if ln.strip()])

    msg = (
        f"Git 快进更新完成（{head_before or '?'} -> {head_after or '?'}，更新 {changed_count} 个文件）。"
        if head_before != head_after
        else "本地 Git 仓库已是最新提交，无需更新。"
    )
    if req_changed:
        msg += " 检测到 requirements.txt 已更新，建议执行 pip install -r requirements.txt。"

    return {
        "ok": True,
        "mode": "git",
        "needs_manual_merge": False,
        "updated_files_count": changed_count,
        "skipped_protected_count": 0,
        "backup_dir": "",
        "requirements_changed": req_changed,
        "local_commit": head_after,
        "message": msg,
    }


def rollback_overlay(root: Path, backup_dir: Path):
    """Revert an interrupted installation without removing later local edits."""
    journal = backup_dir / "overlay.json"
    data = json.loads(journal.read_text(encoding="utf-8"))
    for rel, incoming in data["files"].items():
        _validate_zip_member_name(rel)
        target = (root / rel).resolve()
        previous = (backup_dir / rel).resolve()
        if not target.is_relative_to(root) or not previous.is_relative_to(backup_dir) or is_protected_relpath(rel):
            raise ValueError("备份路径无效")
        actual = _file_sha256(target)
        if actual == data["previous"][rel]:
            continue
        if actual != incoming or _file_sha256(previous) != data["previous"][rel]:
            raise ValueError("更新中断后检测到其他修改，请核对备份")
        if previous.is_file():
            _atomic_write_bytes(target, previous.read_bytes())
        else:
            target.unlink()
    journal.rename(backup_dir / "rolled-back.json")


def recover_installation(root: Path):
    backup = root / ".update_backup"
    if backup.is_dir():
        for journal in sorted(backup.glob("backup_*/overlay.json"), reverse=True):
            rollback_overlay(root.resolve(), journal.parent)


def _apply_zip_update(
    project_root: Path,
    update_info: dict[str, Any],
    *,
    backup: bool = True,
    timeout: float = 60.0,
) -> dict[str, Any]:
    root = Path(project_root).resolve()
    zip_url = str(update_info.get("zip_url") or "").strip()
    expected_sha256 = str(update_info.get("zip_sha256") or "").strip().lower()
    if not zip_url:
        return {
            "ok": False,
            "mode": "zip",
            "updated_files_count": 0,
            "skipped_protected_count": 0,
            "backup_dir": "",
            "requirements_changed": False,
            "message": "更新信息中缺少 ZIP 下载地址（zip_url）。",
        }

    if not re.fullmatch("[a-f0-9]{64}", expected_sha256):
        return {"ok": False, "mode": "zip", "message": "更新包缺少可信 SHA-256 摘要，已停止安装。"}
    tmp_zip: Path | None = None
    try:
        tmp_zip, actual_sha256 = _download_zip_to_temp(zip_url, timeout=timeout)
    except Exception as exc:
        return {
            "ok": False,
            "mode": "zip",
            "updated_files_count": 0,
            "skipped_protected_count": 0,
            "backup_dir": "",
            "requirements_changed": False,
            "message": f"下载更新包失败：{exc}",
        }

    try:
        if expected_sha256 and actual_sha256 != expected_sha256:
            return {
                "ok": False,
                "mode": "zip",
                "updated_files_count": 0,
                "skipped_protected_count": 0,
                "backup_dir": "",
                "requirements_changed": False,
                "message": (
                    f"更新包 SHA-256 校验失败，已中止更新（期望 {expected_sha256[:12]}...，"
                    f"实际 {actual_sha256[:12]}...）。"
                ),
            }

        with zipfile.ZipFile(tmp_zip, "r") as zf:
            infos = zf.infolist()
            validated: list[tuple[zipfile.ZipInfo, list[str]]] = []
            # Phase 1: strictly validate ALL members before touching a single file on disk
            for info in infos:
                if _is_zip_symlink(info):
                    return {
                        "ok": False,
                        "mode": "zip",
                        "updated_files_count": 0,
                        "skipped_protected_count": 0,
                        "backup_dir": "",
                        "requirements_changed": False,
                        "message": f"检测到符号链接条目（安全拦截）：{info.filename}",
                    }
                try:
                    parts = _validate_zip_member_name(info.filename)
                except ValueError as exc:
                    return {
                        "ok": False,
                        "mode": "zip",
                        "updated_files_count": 0,
                        "skipped_protected_count": 0,
                        "backup_dir": "",
                        "requirements_changed": False,
                        "message": str(exc),
                    }
                validated.append((info, parts))

            strip_prefix = _detect_single_root_prefix([parts for _, parts in validated])

            # Pre-compute extraction plan and verify every target resolves inside root
            plan: list[tuple[zipfile.ZipInfo, str, Path]] = []
            skipped_protected_count = 0
            for info, parts in validated:
                if info.is_dir():
                    continue
                eff_parts = parts[1:] if (strip_prefix and parts and parts[0] == strip_prefix) else parts
                if not eff_parts:
                    continue
                rel_posix = "/".join(eff_parts)
                if is_protected_relpath(rel_posix):
                    skipped_protected_count += 1
                    continue
                target = (root / Path(*eff_parts)).resolve()
                try:
                    target.relative_to(root)
                except ValueError:
                    return {
                        "ok": False,
                        "mode": "zip",
                        "updated_files_count": 0,
                        "skipped_protected_count": skipped_protected_count,
                        "backup_dir": "",
                        "requirements_changed": False,
                        "message": f"目标路径越界（Zip-Slip 拦截）：{rel_posix}",
                    }
                plan.append((info, rel_posix, target))

            # Phase 2: backup existing files to be overwritten & apply atomic overlay
            req_before = _file_sha256(root / "requirements.txt")
            backup_dir = root / ".update_backup" / datetime.now().strftime("backup_%Y%m%d_%H%M%S_%f")
            backup_created = False
            updated_files_count = 0

            rollback = []
            manifest = {}
            for info, rel_posix, target in plan:
                if target in rollback or target != root / Path(rel_posix):
                    raise ValueError("重复或重定向路径")
                data = zf.read(info)
                if target.suffix == ".py":
                    compile(data, rel_posix, "exec")
                manifest[rel_posix] = hashlib.sha256(data).hexdigest()
                rollback.append(target)
                if target.is_file():
                    old = backup_dir / rel_posix
                    old.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(target, old)
                    backup_created = True
            backup_dir.mkdir(parents=True, exist_ok=True)
            journal = backup_dir / "overlay.json"
            journal.write_text(json.dumps({"sha256":actual_sha256,"files":manifest,
                "previous":{rel:_file_sha256(backup_dir / rel) for rel in manifest}}), encoding="utf-8")
            try:
                for info, rel_posix, target in plan:
                    _atomic_write_bytes(target, zf.read(info))
                    updated_files_count += 1
                    if _file_sha256(target) != manifest[rel_posix]:
                        raise ValueError("文件校验失败")
            except Exception:
                rollback_overlay(root, backup_dir)
                raise
            journal.rename(backup_dir / "installed.json")
            if not backup:
                for rel in manifest:
                    (backup_dir / rel).unlink(missing_ok=True)
                backup_created = False

            req_after = _file_sha256(root / "requirements.txt")
            req_changed = req_before != req_after

            msg = (
                f"ZIP 覆盖更新完成：更新 {updated_files_count} 个文件，"
                f"跳过受保护文件 {skipped_protected_count} 个。"
            )
            if backup_created:
                msg += f" 旧文件已备份至 {backup_dir.name}。"
            if req_changed:
                msg += " 检测到 requirements.txt 已变更，请执行 pip install -r requirements.txt。"

            return {
                "ok": True,
                "mode": "zip",
                "updated_files_count": updated_files_count,
                "skipped_protected_count": skipped_protected_count,
                "backup_dir": str(backup_dir) if backup_created else "",
                "requirements_changed": req_changed,
                "zip_sha256": actual_sha256,
                "message": msg,
            }
    except (OSError,ValueError,SyntaxError,RuntimeError) as exc:
        return {"ok":False,"mode":"zip","updated_files_count":0,"message":f"安装未完成，请核对更新备份（{type(exc).__name__}）"}
    except zipfile.BadZipFile:
        return {
            "ok": False,
            "mode": "zip",
            "updated_files_count": 0,
            "skipped_protected_count": 0,
            "backup_dir": "",
            "requirements_changed": False,
            "message": "下载的更新包不是有效的 ZIP 文件。",
        }
    finally:
        if tmp_zip is not None:
            tmp_zip.unlink(missing_ok=True)


def apply_update(
    project_root: Path,
    update_info: dict[str, Any] | None = None,
    *,
    force_zip: bool = False,
    backup: bool = True,
    allow_dirty_git: bool = False,
    api_base_url: str | None = None,
) -> dict[str, Any]:
    """Safely update `project_root` via Git fast-forward or protected ZIP overlay."""
    if getattr(sys, "frozen", False):
        return {"ok": False, "mode": "installer", "updated_files_count": 0,
                "message": "安装版请退出程序后运行新版安装包，个人数据会保留。"}
    root = Path(project_root).resolve()
    recover_installation(root)
    if force_zip and detect_install_mode(root)=="git":
        return {"ok":False, "mode":"git","needs_manual_merge":True,
                "message":"Git 工作区不会用上游 ZIP 覆盖。请通过配置的 origin 快进更新。"}
    mode = "zip" if force_zip else detect_install_mode(root)

    if mode == "git":
        return _apply_git_update(root, allow_dirty_git=allow_dirty_git)

    info = update_info
    if info is None:
        info = check_for_updates(project_root=root, api_base_url=api_base_url)
        if not info.get("ok"):
            return {
                "ok": False,
                "mode": "zip",
                "updated_files_count": 0,
                "skipped_protected_count": 0,
                "backup_dir": "",
                "requirements_changed": False,
                "message": str(info.get("error") or "检查更新失败，无法获取更新包信息。"),
            }
    return _apply_zip_update(root, info, backup=backup)


def _format_check_human(info: dict[str, Any]) -> str:
    if not info.get("ok"):
        return f"[ERR] 检查更新失败：{info.get('error') or '未知错误'}"
    cur = info.get("current_version", "")
    lat = info.get("latest_version", "")
    mode = info.get("install_mode", "zip")
    lines = [
        f"当前版本：v{cur}  |  安装模式：{mode}",
        f"最新版本：v{lat}  |  发布页：{info.get('release_url', REPO_WEB_URL)}",
    ]
    if info.get("local_commit") or info.get("remote_commit"):
        lines.append(
            f"提交哈希：本地={info.get('local_commit') or '-'}  远端={info.get('remote_commit') or '-'}"
        )
    if info.get("has_update"):
        lines.append(f"状态：发现新版本！{info.get('release_title') or ''}".strip())
        notes = str(info.get("release_notes") or "").strip()
        if notes:
            preview = "\n".join(notes.splitlines()[:8])
            lines.append(f"更新说明：\n{preview}")
    else:
        lines.append("状态：已是最新版本，无需更新。")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(
        prog="wechat-agent-bridge-updater",
        description="检查 GitHub 仓库最新版本并执行安全一键更新",
    )
    parser.add_argument("--check", action="store_true", help="仅检查是否有新版本")
    parser.add_argument("--update", action="store_true", help="拉取并应用最新版本更新")
    parser.add_argument("--force-zip", action="store_true", help="即使为 Git 仓库也强制使用 ZIP 覆盖更新")
    parser.add_argument("--allow-dirty-git", action="store_true", help="允许脏 Git 工作区尝试拉取")
    parser.add_argument("--no-backup", action="store_true", help="ZIP 更新时不创建 .update_backup 备份")
    parser.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 格式输出结果")
    parser.add_argument("--project-root", default="", help="指定项目根目录（默认为当前仓库）")
    parser.add_argument("--api-base-url", default="", help="自定义 GitHub API 地址（用于测试或镜像）")
    args = parser.parse_args(argv)

    root = Path(args.project_root).resolve() if args.project_root else _default_project_root()
    api_base = args.api_base_url.strip() or None

    if args.update:
        res = apply_update(
            root,
            force_zip=args.force_zip,
            backup=not args.no_backup,
            allow_dirty_git=args.allow_dirty_git,
            api_base_url=api_base,
        )
        if args.as_json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            tag = "OK" if res.get("ok") else "ERR"
            print(f"[{tag}] {res.get('message', '')}")
        return 0 if res.get("ok") else 1

    info = check_for_updates(project_root=root, api_base_url=api_base)
    if args.as_json:
        print(json.dumps(info, ensure_ascii=False, indent=2))
    else:
        print(_format_check_human(info))
    return 0 if info.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
