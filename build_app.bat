@echo off
REM ============================================================================
REM  Biosis Laboratories ERP  --  one-click Windows build
REM  Double-click this file to (re)compile the app into a single .exe.
REM  Output:  dist\Biosis Laboratories.exe
REM ============================================================================
title Biosis Laboratories - Build
cd /d "%~dp0"

echo.
echo ================================================================
echo    Building Biosis Laboratories ERP  (standalone .exe)
echo ================================================================
echo.

REM --- 1) Ensure Python is available -----------------------------------------
where python >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Python was not found on your PATH.
  echo         Install Python 3.10+ from https://www.python.org/downloads/
  echo         and tick "Add python.exe to PATH" during installation.
  echo.
  pause
  exit /b 1
)

REM --- 2) Create a local virtual environment (first run only) -----------------
if not exist ".venv\Scripts\python.exe" (
  echo [1/5] Creating virtual environment (.venv) ...
  python -m venv .venv
  if errorlevel 1 (
    echo [ERROR] Could not create the virtual environment.
    pause
    exit /b 1
  )
)
call ".venv\Scripts\activate.bat"

REM --- 3) Install dependencies + PyInstaller ---------------------------------
echo [2/5] Upgrading pip ...
python -m pip install --upgrade pip
echo.
echo [3/5] Installing application dependencies (requirements.txt) ...
pip install -r requirements.txt
if errorlevel 1 (
  echo [ERROR] Dependency installation failed. Check your internet connection
  echo         for this ONE-TIME build step ^(the built app itself is offline^).
  pause
  exit /b 1
)
echo.
echo [4/5] Installing PyInstaller ...
pip install pyinstaller

REM --- 4) Clean previous build output ----------------------------------------
if exist "build" rmdir /s /q "build"
if exist "dist"  rmdir /s /q "dist"

REM --- Decode the bundled app icon (git carries it as base64 text) ------------
if not exist "assets\biosis.ico" if exist "assets\biosis.ico.b64" (
  echo Decoding application icon ...
  certutil -f -decode "assets\biosis.ico.b64" "assets\biosis.ico" >nul 2>nul
)

REM --- 5) Compile from the reproducible spec ---------------------------------
echo.
echo [5/5] Compiling with PyInstaller (this can take a couple of minutes) ...
echo.
pyinstaller --noconfirm --clean "Biosis_ERP.spec"

echo.
if exist "dist\Biosis Laboratories.exe" (
  echo ================================================================
  echo    BUILD SUCCESSFUL
  echo.
  echo    Your application:
  echo        dist\Biosis Laboratories.exe
  echo.
  echo    IMPORTANT: move the .exe into its OWN empty folder before the
  echo    first launch. The database file "factory_erp.db" is created
  echo    right next to the .exe and must stay with it.
  echo ================================================================
) else (
  echo ================================================================
  echo    BUILD FAILED
  echo    Scroll up to read the PyInstaller error message.
  echo ================================================================
)
echo.
pause
