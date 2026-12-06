@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
set PYTHONUTF8=1

if not exist ".venv\Scripts\python.exe" (
    py -3.12 -m venv .venv
    if errorlevel 1 goto failed
)

if not exist ".venv\dinamo-requirements.txt" goto install
fc /b requirements.txt .venv\dinamo-requirements.txt >nul 2>&1
if not errorlevel 1 goto configured

:install
.venv\Scripts\python.exe -m pip install -r requirements.txt
if errorlevel 1 goto failed
copy /y requirements.txt .venv\dinamo-requirements.txt >nul

:configured
if not "%~1"=="" goto run
if defined TELEGRAM_BOT_TOKEN goto run
if not exist ".env" (
    copy .env.example .env >nul
    echo Paste your BotFather token after TELEGRAM_BOT_TOKEN= and save .env.
    start "" notepad.exe "%CD%\.env"
    pause
)

:run
.venv\Scripts\python.exe main.py %*
if errorlevel 1 goto failed
exit /b 0

:failed
pause
exit /b 1
