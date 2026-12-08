@echo off
setlocal EnableExtensions DisableDelayedExpansion
title Biosis Laboratories - Build
set "RESULT=1"
pushd "%~dp0" || goto :bad_directory

echo.
echo ================================================================
echo    Building Biosis Laboratories ERP - standalone .exe
echo ================================================================
echo.

set "PYTHON=.venv\Scripts\python.exe"
if exist "%PYTHON%" goto :install
where python >nul 2>nul
if errorlevel 1 goto :no_python
echo [1/4] Creating virtual environment ...
python -m venv .venv
if errorlevel 1 goto :venv_failed

:install
echo [2/4] Installing dependencies and PyInstaller ...
"%PYTHON%" -m pip install -r requirements.txt "pyinstaller>=6,<7"
if errorlevel 1 goto :install_failed

if exist "assets\biosis.ico" goto :close_app
if not exist "assets\biosis.ico.b64" goto :close_app
certutil -f -decode "assets\biosis.ico.b64" "assets\biosis.ico" >nul 2>nul
if errorlevel 1 goto :icon_failed

:close_app
echo [3/4] Closing any running Biosis ERP windows ...
rem Close both legacy and current process names normally so pending SQLite work can finish.
rem Do not force-kill or remove dist: it may contain the live database and its backups.
powershell.exe -NoLogo -NoProfile -NonInteractive -Command "$ErrorActionPreference = 'Stop'; $apps = @(Get-Process -Name 'Biosis_ERP','Biosis Laboratories' -ErrorAction SilentlyContinue); foreach ($p in $apps) { if (-not $p.HasExited -and $p.MainWindowHandle -ne 0) { [void]$p.CloseMainWindow() } }; foreach ($p in $apps) { if (-not $p.HasExited -and -not $p.WaitForExit(15000)) { throw ('Please close ' + $p.ProcessName + ' manually and retry.') } }"
if errorlevel 1 goto :close_failed

echo [4/4] Compiling with PyInstaller ...
"%PYTHON%" -m PyInstaller --noconfirm --clean "Biosis_ERP.spec"
if errorlevel 1 goto :build_failed
if not exist "dist\Biosis Laboratories.exe" goto :build_failed

echo.
echo BUILD SUCCESSFUL: dist\Biosis Laboratories.exe
echo Replace only the program file when upgrading. Keep your database and backups.
set "RESULT=0"
goto :done

:no_python
echo [ERROR] Python was not found on PATH. Install Python 3.10 or newer and retry.
goto :done
:venv_failed
echo [ERROR] Could not create the virtual environment.
goto :done
:install_failed
echo [ERROR] Could not install build dependencies. See pip output above.
goto :done
:icon_failed
echo [ERROR] Could not decode the bundled icon. See the assets folder.
goto :done
:close_failed
echo [ERROR] Could not close a running ERP instance safely. Close it normally and retry.
goto :done
:build_failed
echo [ERROR] Build failed or the executable is missing. See PyInstaller output above.
goto :done
:bad_directory
echo [ERROR] Cannot enter the build script directory.
goto :finish
:done
popd
:finish
if /I not "%~1"=="/nopause" pause
exit /b %RESULT%
