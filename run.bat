@echo off
chcp 65001 >nul
cd /d "%~dp0"

".venv\Scripts\python.exe" -c "import mss, cv2, pydirectinput, winocr" >nul 2>&1
if %errorlevel% equ 0 goto :run_bot

echo [INFO] Virtual environment not found or copied from another PC. Rebuilding .venv...
if exist ".venv" rmdir /s /q ".venv"

set "PY_CMD="
py -3.11 -c "import sys" >nul 2>&1
if %errorlevel% equ 0 set "PY_CMD=py -3.11"

if not defined PY_CMD (
    py -3 -c "import sys" >nul 2>&1
    if %errorlevel% equ 0 set "PY_CMD=py -3"
)

if not defined PY_CMD (
    python -c "import sys" >nul 2>&1
    if %errorlevel% equ 0 set "PY_CMD=python"
)

if not defined PY_CMD (
    echo [ERROR] Python 3 is not installed on this PC!
    echo Download Python 3.11 from https://www.python.org/downloads/
    echo Make sure to check "Add python.exe to PATH" during installation.
    pause
    exit /b 1
)

echo [INFO] Using: %PY_CMD%
%PY_CMD% -m venv .venv
if %errorlevel% neq 0 (
    echo [ERROR] Failed to create virtual environment .venv.
    pause
    exit /b 1
)

echo [INFO] Installing dependencies from requirements.txt...
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if %errorlevel% neq 0 (
    echo [ERROR] Failed to install dependencies.
    pause
    exit /b 1
)

:run_bot
echo [INFO] Waiting 5 seconds before starting... Switch to the game window.
timeout /t 5 /nobreak >nul 2>&1 || ping -n 6 127.0.0.1 >nul
".venv\Scripts\python.exe" bot.py %*
pause
