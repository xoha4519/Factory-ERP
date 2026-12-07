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
5. CUSTOM ICON       -> resolved to an ABSOLUTE path (fixed install path first,
                        then SPECPATH-relative fallbacks so the icon is found even
                        if the project folder is moved). Guarded: a missing icon
                        won't break the build, and the resolved path is printed
                        at build time so you can confirm it was applied.
"""

import os
from PyInstaller.utils.hooks import collect_submodules, collect_all

# --- 1) DATA BUNDLING: offline UI assets -----------------------------------
_bundle_root = os.path.abspath(globals().get("SPECPATH", os.getcwd()))

datas = [
    (os.path.join(_bundle_root, "templates"), "templates"),   # index.html
    (os.path.join(_bundle_root, "static"), "static"),         # vendored Tailwind JS + any other offline assets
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

# --- 5) CUSTOM ICON (absolute path, guarded) -------------------------------
# Point PyInstaller at the icon by ABSOLUTE path so the current working
# directory can never cause it to be silently dropped. The icon ships in
# assets/ (build_app.bat decodes assets/biosis.ico.b64 -> assets/biosis.ico
# before this spec runs), so on the build PC the real file is at
#   C:\Biosis ERP\Factory-ERP-main\assets\biosis.ico
# The candidates are tried in order; the first that exists wins.
_specdir = globals().get("SPECPATH", os.path.abspath(os.getcwd()))
_icon_candidates = [
    r"C:\Biosis ERP\Factory-ERP-main\biosis.ico",             # exact path requested
    r"C:\Biosis ERP\Factory-ERP-main\assets\biosis.ico",      # where biosis.ico actually ships
    os.path.join(_specdir, "assets", "biosis.ico"),           # robust: relative to THIS spec
    os.path.join(_specdir, "biosis.ico"),
]
icon_arg = next((p for p in _icon_candidates if os.path.exists(p)), None)
print("[Biosis_ERP.spec] app icon -> "
      + (icon_arg if icon_arg else "NOT FOUND — building without a custom icon"))


a = Analysis(
    [os.path.join(_bundle_root, "app.py")],
    pathex=[_bundle_root],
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
