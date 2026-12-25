"""Fail closed before Inno Setup copies the entire frozen directory."""
import hashlib
import json
from pathlib import Path
import re
import stat
import sys


PRIVATE = re.compile(
    r"(?i)(?:^|/)(?:third_party|decrypted|workspaces|materials|campus-sessions|backups|bundles|logs|\.ssh)(?:/|$)"
    r"|(?:^|/)(?:\.env.*|id_(?:rsa|dsa|ecdsa|ed25519).*|ipc_token\.txt|icuuc\.dll)$"
    r"|\.(?:db\d*|sqlite\d*|log|pem|key|p12|pfx|ppk|kdbx|jks|bak|pyc?)(?:[-.].*)?$"
    r"|(?:extract[_-]?keys?|decrypt|convert[_-]?wxgf|key[_-]?extractor|memory[_-]?reader)"
)
# Qt, Playwright and dependency metadata are the only JSON data shipped.
PUBLIC_JSON = re.compile(
    r"_internal/(?:[\w.-]+\.dist-info/sboms/[\w.-]+|PySide6/qml/.+/propertyGroups"
    r"|playwright/driver/package/(?:browsers|package|lib/tools/cli-client/help)"
    r"|wechat-cli/node_modules/(?:koffi|@koromix/koffi-win32-x64)/package)\.json"
)


def check_file(path, relative):
    if (getattr(path.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or PRIVATE.search(relative)
            or (re.search(r"(?i)\.json[l5]?(?:\..*)?$", relative)
                and not PUBLIC_JSON.fullmatch(relative))):
        raise ValueError("Unexpected private or incompatible payload entry")
    if path.is_file():
        with path.open("rb") as stream:
            header = stream.read(4096)
        if header.startswith(b"SQLite format 3\x00") or re.search(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----", header):
            raise ValueError("Database or private key in payload")


def verify_bridge(payload, root):
    from PyInstaller.archive.readers import CArchiveReader

    archive = CArchiveReader(str(payload / "BeiyangWorkbench.exe")).open_embedded_archive("PYZ.pyz")
    required = {"bridge.wechat_cli_reader", "bridge.wechat_sqlite_reader", "bridge.wechat_db_client",
                "bridge.providers", "bridge.ingestion", "bridge.engine_setup", "bridge.storage_paths"}
    if not required.issubset(archive.toc):
        raise ValueError("Incomplete workbench reader package")
    for name in archive.toc:
        if not name.startswith("bridge."):
            continue
        source = root.joinpath(*name.split("."))
        source = source / "__init__.py" if source.is_dir() else source.with_suffix(".py")
        code = archive.extract(name)
        if code != compile(source.read_bytes(), code.co_filename, "exec", dont_inherit=True):
            raise ValueError(f"Stale bundled module: {name}")


def verify(payload):
    import playwright
    import win32crypt
    from zstandard import backend_c

    for path in payload.rglob("*"):
        check_file(path, path.relative_to(payload).as_posix())
    internal = payload / "_internal"
    root = Path(__file__).resolve().parents[2]
    verify_bridge(payload, root)
    service = internal / "wechat-cli"
    manifest = json.loads((root / "build/windows/wechat-cli-files.json").read_text(encoding="utf-8-sig"))
    actual = {}
    for path in service.rglob("*"):
        if path.is_file():
            actual[path.relative_to(service).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    if not manifest or actual != manifest:
        raise ValueError("Unexpected wechat-cli service payload")
    for name in ("node.exe", "LICENSE"):
        source = Path(playwright.__file__).parent / "driver" / name
        if (internal / "playwright/driver" / name).read_bytes() != source.read_bytes():
            raise ValueError("Missing or changed Node runtime or license")
    license_text = (root / "third_party/wechat-cli/LICENSE").read_bytes()
    if (not license_text.startswith(b"MIT License") or
            (internal / "licenses/wechat-cli-mit/LICENSE").read_bytes() != license_text):
        raise ValueError("Missing or changed wechat-cli MIT license")
    for directory, module in (("win32", win32crypt), ("zstandard", backend_c)):
        original = Path(module.__file__)
        binary = internal / directory / original.name
        if original.suffix != ".pyd" or binary.read_bytes() != original.read_bytes():
            raise ValueError(f"Missing or changed {module.__name__} native binary")


if __name__ == "__main__":
    verify(Path(sys.argv[1]))
