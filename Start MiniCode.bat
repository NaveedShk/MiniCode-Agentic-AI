@echo off
title MiniCode server (close this window to stop MiniCode)
cd /d "%~dp0"

rem --- Already running? Then just open the browser. ---
powershell -NoProfile -Command "try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 http://127.0.0.1:8765/api/info | Out-Null; exit 0 } catch { exit 1 }"
if %errorlevel%==0 (
    start "" "http://127.0.0.1:8765/"
    exit /b
)

rem --- Python available? ---
where python >nul 2>nul
if errorlevel 1 (
    echo Python was not found. Install Python 3.11+ from https://www.python.org and tick "Add to PATH".
    pause
    exit /b 1
)

rem --- MiniCode starts on its welcome screen: open a project or a saved session in the browser ---

echo Starting MiniCode... your browser will open automatically.
echo Keep this window open while you use MiniCode. Close it to stop MiniCode.
echo.
set PYTHONIOENCODING=utf-8
python -m minicode --web
if errorlevel 1 (
    echo.
    echo MiniCode stopped with an error - see the message above.
    pause
)
