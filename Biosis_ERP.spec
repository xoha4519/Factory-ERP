# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller build specification -- Biosis Laboratories ERP
==========================================================
Definitive, reproducible build config for the 100% offline Windows desktop app.

Build with:   pyinstaller --noconfirm --clean Biosis_ERP.spec
(or just double-click build_app.bat)

What this enforces
------------------
1. DATA BUNDLING     -> templates/ and static/ are mapped into the frozen package
                        (loaded at runtime via resource_path() from _MEIPASS).
2. HIDDEN IMPORTS    -> uvicorn's dynamically-chosen components and pywebview's
                        Windows windowing backends are pinned so the app never
                        starts to a blank window or import crash.
3. SILENT WINDOW     -> console=False (equivalent to --noconsole / --windowed).
4. DB PERSISTENCE    -> nothing to do here: get_application_dir() in database.py
                        already anchors factory_erp.db next to the .exe (uses
                        sys.executable, never the temp _MEIPASS), so data survives
                        every run and shutdown.
5. CUSTOM ICON       -> assets/biosis.ico (guarded: a missing icon won't break
                        the build).
"""

import os
from PyInstaller.utils.hooks import collect_submodules, collect_all

# --- 1) DATA BUNDLING: offline UI assets -----------------------------------
datas = [
    ("templates", "templates"),   # index.html
    ("static", "static"),         # vendored Tailwind JS + any other offline assets
]

# --- 2) HIDDEN IMPORTS -----------------------------------------------------
# uvicorn selects these at runtime via importlib, so PyInstaller can't see them
# statically. Pin the explicit ones AND sweep the whole package for safety.
hiddenimports = [
    "uvicorn.loops.auto",
    "uvicorn.loops.asyncio",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.http.httptools_impl",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.protocols.websockets.websockets_impl",
    "uvicorn.lifespan.on",
    "uvicorn.lifespan.off",
]
hiddenimports += collect_submodules("uvicorn")

# Transitive HTTP/WS backends uvicorn imports dynamically.
hiddenimports += ["h11", "httptools", "websockets", "wsproto", "anyio"]

# pywebview: collect ALL platform backends + package data. On Windows the
# default backend is EdgeChromium hosted in a WinForms window (pythonnet / clr).
webview_datas, webview_binaries, webview_hidden = collect_all("webview")
datas += webview_datas
hiddenimports += webview_hidden
hiddenimports += [
    "webview.platforms.winforms",
    "webview.platforms.edgechromium",
    "webview.platforms.mshtml",   # legacy fallback backend
    "clr",                         # pythonnet
    "clr_loader",
]

# Export libraries (pure-Python, usually auto-detected; pinned to be safe).
hiddenimports += ["fpdf", "openpyxl"]

binaries = list(webview_binaries)

# --- 5) CUSTOM ICON (guarded) ----------------------------------------------
_icon = os.path.join("assets", "biosis.ico")
icon_arg = _icon if os.path.exists(_icon) else None


a = Analysis(
    ["app.py"],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)

pyz = PYZ(a.pure)

# --- One-file, windowed executable -----------------------------------------
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="Biosis Laboratories",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,               # UPX compression off -> fewer antivirus false positives
    runtime_tmpdir=None,
    console=False,           # 3) SILENT WINDOW MODE -- no black console window
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=icon_arg,           # 5) custom pharmaceutical icon
)
