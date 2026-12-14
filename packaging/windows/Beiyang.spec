# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files

root = Path(SPECPATH).resolve().parents[1]
# Do not recursively include the checkout, local chat service or a user profile.
datas = [(str(root / "LICENSE"), ".")]
for name in ("workbench.html", "mobile_ui.html", "task_client.js", "personal.sql",
             "workbench_schema.sql", "campus/schema.sql"):
    path = Path("bridge") / name
    datas.append((str(root / path), str(path.parent)))
for asset in (root / "bridge" / "tju").iterdir():
    if asset.suffix in {".js", ".css", ".svg", ".png"}:
        datas.append((str(asset), "bridge/tju"))
datas += collect_data_files("tzdata")
a = Analysis(
    [str(root / "packaging/windows/launcher.py")], pathex=[str(root)],
    binaries=[], datas=datas, hiddenimports=["PySide6.QtWebEngineWidgets", "PySide6.QtWebEngineCore",
                                            "PySide6.QtNetwork", "PySide6.QtSvg", "playwright.sync_api"],
    excludes=["tkinter", "PyQt5", "PyQt6", "pytest", "IPython"],
    noarchive=False,
)
# qtwebengine ships release and debug resources. This is a release build.
# Use Windows' ICU forwarder. An unrelated PATH copy can break QtCore imports.
a.datas = [item for item in a.datas if ".debug." not in item[0].lower()]
a.binaries = [item for item in a.binaries if Path(item[0]).name.lower() not in {"icuuc.dll", "icuin.dll"}
              and not Path(item[0]).name.lower().startswith("icudt")]
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="BeiyangWorkbench",
          console=False, upx=False, icon=str(root / "assets/wechat_todo.ico"))
coll = COLLECT(exe, a.binaries, a.datas, name="BeiyangWorkbench", upx=False)
