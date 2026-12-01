@echo off
setlocal EnableExtensions
title Kestrel Trade
cd /d "%~dp0"

rem ---------------------------------------------------------------------------
rem  One-click start for the Kestrel Trade control desk.
rem
rem  Double-click this file. On the first run it prepares a private Python
rem  environment and installs what the bot needs; later runs start immediately.
rem  Nothing is installed system-wide.
rem ---------------------------------------------------------------------------

set "APP_DIR=%CD%"
set "VENV_DIR=%LOCALAPPDATA%\KestrelTrade\venv"
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"
set "STAMP=%VENV_DIR%\requirements.stamp"
set "REQUIREMENTS=%APP_DIR%\requirements.txt"

echo.
echo   Kestrel Trade
echo   -------------
echo.

if not exist "%REQUIREMENTS%" (
    echo   This file must sit next to the rest of the application.
    echo   The file requirements.txt was not found here.
    echo.
    pause
    exit /b 1
)

rem --- find a Python interpreter ---------------------------------------------
set "PY_CMD="
py -3 -c "import sys" >nul 2>nul
if not errorlevel 1 set "PY_CMD=py -3"
if not defined PY_CMD (
    python -c "import sys" >nul 2>nul
    if not errorlevel 1 set "PY_CMD=python"
)

if not defined PY_CMD (
    echo   Python was not found on this computer.
    echo.
    echo   Install Python 3.13 or newer from:
    echo       https://www.python.org/downloads/
    echo   During installation, tick "Add python.exe to PATH".
    echo   Then double-click this file again.
    echo.
    pause
    exit /b 1
)

%PY_CMD% -c "import sys; sys.exit(0 if sys.version_info >= (3, 13) else 1)"
if errorlevel 1 (
    echo   This copy of Python is too old. Version 3.13 or newer is required.
    echo   Install a newer one from https://www.python.org/downloads/
    echo.
    pause
    exit /b 1
)

rem --- prepare the private environment (first run only) ----------------------
if not exist "%VENV_PY%" (
    echo   First run: setting up a private Python environment.
    echo   This takes a minute and only happens once.
    echo.
    %PY_CMD% -m venv "%VENV_DIR%"
    if errorlevel 1 goto :failed
)

rem --- install dependencies when they change --------------------------------
set "NEED_INSTALL=0"
if not exist "%STAMP%" set "NEED_INSTALL=1"
if "%NEED_INSTALL%"=="0" (
    fc /b "%REQUIREMENTS%" "%STAMP%" >nul 2>nul
    if errorlevel 1 set "NEED_INSTALL=1"
)

if "%NEED_INSTALL%"=="1" (
    echo   Installing what the bot needs. This takes a minute the first time.
    echo.
    "%VENV_PY%" -m pip install --disable-pip-version-check --quiet --upgrade pip
    "%VENV_PY%" -m pip install --disable-pip-version-check --quiet -r "%REQUIREMENTS%"
    if errorlevel 1 goto :failed
    copy /y "%REQUIREMENTS%" "%STAMP%" >nul
)

rem --- run ------------------------------------------------------------------
echo   Starting. A browser window should open shortly.
echo   Leave this window open while the bot runs; closing it stops the bot.
echo.
"%VENV_PY%" "%APP_DIR%\main.py"
if errorlevel 1 goto :failed

exit /b 0

:failed
echo.
echo   Something went wrong. The message above explains what.
echo   If you are not sure, copy everything in this window and send it on.
echo.
pause
exit /b 1