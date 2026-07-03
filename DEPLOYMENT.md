# Biosis Laboratories ERP — Windows Deployment Guide (Layer 3)

Compile the fully-offline Biosis Laboratories app into a **single standalone
`.exe`** for Windows 10 Pro using PyInstaller.

The build is driven by two files in the project root:

| File | Purpose |
|------|---------|
| `Biosis_ERP.spec` | The definitive, reproducible build recipe (all flags live here). |
| `build_app.bat`   | One-click script — creates a venv, installs everything, and runs the spec. |

---

## 1. Prerequisites

### On the machine that BUILDS the .exe (one-time internet needed)
- **Windows 10/11 (64-bit)**
- **Python 3.10 – 3.12** from [python.org](https://www.python.org/downloads/) — during install, tick **“Add python.exe to PATH.”**
- Internet access **for the build only**. The finished app is 100% offline.

### On the machine that RUNS the .exe (your dad's factory PC — offline)
- **Windows 10 Pro**
- **Microsoft Edge WebView2 Runtime** — ships with Windows 10/11 by default. If a
  PC is missing it, install the free “Evergreen” runtime **once** from Microsoft
  (`MicrosoftEdgeWebView2Setup.exe`) — a ~2-minute, one-time step. After that,
  no internet is required, ever.

---

## 2. Build it — the one-click way

1. Copy the whole project folder (containing `app.py`, `database.py`,
   `templates/`, `static/`, `assets/`, `requirements.txt`, `Biosis_ERP.spec`,
   `build_app.bat`) onto the build PC.
2. **Double-click `build_app.bat`.**
3. Wait for `BUILD SUCCESSFUL`. Your app is at:

   ```
   dist\Biosis Laboratories.exe
   ```

That’s it. Re-run `build_app.bat` any time you tweak the code — it rebuilds in one click.

---

## 3. Build it — the manual way (optional)

```bat
:: from the project root, inside your virtual environment
pip install -r requirements.txt pyinstaller
pyinstaller --noconfirm --clean "Biosis_ERP.spec"
```

If you ever want the equivalent **without** the spec file, this raw command does the same thing:

```bat
pyinstaller --noconfirm --clean --onefile --noconsole ^
  --name "Biosis Laboratories" ^
  --icon "assets\biosis.ico" ^
  --add-data "templates;templates" ^
  --add-data "static;static" ^
  --collect-submodules uvicorn ^
  --collect-all webview ^
  --hidden-import uvicorn.loops.auto ^
  --hidden-import uvicorn.protocols.http.auto ^
  --hidden-import uvicorn.protocols.websockets.auto ^
  --hidden-import uvicorn.lifespan.on ^
  --hidden-import webview.platforms.winforms ^
  --hidden-import webview.platforms.edgechromium ^
  --hidden-import clr ^
  app.py
```

> On Windows the `--add-data` separator is a **semicolon** (`SRC;DEST`). The spec
> file handles this for you automatically and is the recommended path.

---

## 4. How each requirement is enforced

| Requirement | Where it lives | Detail |
|---|---|---|
| **Data bundling** | spec `datas` | `("templates","templates")` and `("static","static")` are packed into the exe. At runtime `resource_path()` (in `database.py`) loads them from PyInstaller’s `_MEIPASS`, so the offline UI, vendored Tailwind, and templates always resolve. |
| **Hidden imports** | spec `hiddenimports` | `uvicorn.loops.auto`, `uvicorn.protocols.http.auto`, `uvicorn.lifespan.on` (+ `collect_submodules("uvicorn")`) and pywebview’s `winforms` / `edgechromium` backends (+ `collect_all("webview")`, `clr`). No blank window, no import crash. |
| **Silent window** | spec `console=False` | Equivalent to `--noconsole` / `--windowed`. No black command prompt behind the UI. |
| **DB persistence** | `database.py` → `get_application_dir()` | When frozen, the DB path is anchored to `os.path.dirname(sys.executable)` — i.e. **next to the .exe**, never the temporary `_MEIPASS`. On exit, `close_database()` runs a WAL checkpoint, so `factory_erp.db` is always left intact. |
| **Custom icon** | spec `icon="assets/biosis.ico"` | Shipped icon included; guarded so a missing file won’t break the build. See §5 to change it. |

---

## 5. Custom icon — step by step

A ready-made icon (emerald lab flask) is already wired in. Because the Git
transport used here carries text, the icon ships as **`assets/biosis.ico.b64`**
(base64), and `build_app.bat` **auto-decodes it to `assets/biosis.ico`** on the
first build (via the built-in Windows `certutil`). You don't need to do anything.

To use **your own** logo instead:

1. **Get a square image** (PNG/JPG), ideally 256×256 or larger, of your logo.
2. **Convert it to `.ico`** (an `.ico` must contain several sizes). Easiest options:
   - Online: any “PNG to ICO” converter (e.g. icoconvert.com) — choose the
     multi-size / “all sizes” option (16, 32, 48, 64, 128, 256).
   - Or with Python + Pillow:
     ```python
     from PIL import Image
     img = Image.open("my_logo.png").convert("RGBA")
     img.save("assets/biosis.ico",
              sizes=[(16,16),(32,32),(48,48),(64,64),(128,128),(256,256)])
     ```
3. **Replace** `assets\biosis.ico` with your new file (keep the same name), **or**
   point the spec at a new name by editing this line in `Biosis_ERP.spec`:
   ```python
   _icon = os.path.join("assets", "biosis.ico")   # <- change filename here
   ```
4. **Rebuild** (`build_app.bat`).

> Windows caches exe icons aggressively. If the old icon “sticks” after a rebuild,
> rename the exe or clear the icon cache (`ie4uinit.exe -show`) / re-log in.

---

## 6. First run & where the data lives

- The **first launch** creates `factory_erp.db` **in the same folder as the .exe.**
- **Put the exe in its own empty folder before first launch** (e.g.
  `C:\Biosis ERP\Biosis Laboratories.exe`). The database, and its temporary
  `-wal` / `-shm` companions, will live beside it.
- **Back up** = copy `factory_erp.db`. **Move the app** = move the whole folder
  (exe + db together).
- Closing the window (the native **X**) shuts the server down cleanly and
  checkpoints the database — safe every time.

---

## 7. Distributing to the factory PC

1. Copy **`Biosis Laboratories.exe`** to the target PC, into a dedicated folder.
2. Ensure the **Edge WebView2 Runtime** is present (see §1) — usually already there.
3. Double-click to run. No Python, no internet, no install required.

---

## 8. Troubleshooting

| Symptom | Fix |
|---|---|
| **Blank/white window on launch** | Almost always a missing WebView2 Runtime — install it (see §1). If it persists, rebuild; the spec already pins the pywebview backends. |
| **Windows SmartScreen: “Windows protected your PC”** | Expected for an unsigned exe. Click **More info → Run anyway**. (For wide distribution, code-sign the exe.) |
| **Antivirus flags the exe** | A common PyInstaller false-positive. UPX is already disabled in the spec to reduce this. Whitelist the file, or build with `--onedir` (below). |
| **“Failed to execute script app”** | Build once with a console to see the error: temporarily set `console=True` in the spec, rebuild, run from `cmd`, read the traceback. |
| **Slow first launch** | Normal for one-file builds (they unpack to a temp dir on start). For faster starts use a one-folder build: in the spec, PyInstaller’s one-dir layout, or run the raw command without `--onefile`. |
| **Database not saving / resets** | Make sure the exe is in a writable folder (not inside `C:\Program Files`, which is read-only without admin). Keep the exe with its `factory_erp.db`. |

---

*Built with FastAPI + SQLite + pywebview, packaged with PyInstaller. 100% offline.*
