@echo off
title Keyset
cd /d "%~dp0"
echo Starting Keyset...
if not exist ".venv\Scripts\python.exe" (
  echo Setting up for the first time, this takes a minute...
  python -m venv .venv
)
".venv\Scripts\python.exe" -m pip install --quiet --disable-pip-version-check -r requirements.txt
echo.
echo Keyset is running. Your browser will open in a moment.
echo Keep this window open while you use it. Close it to stop Keyset.
echo.
start "" cmd /c "timeout /t 4 /nobreak >nul & start http://127.0.0.1:8000"
".venv\Scripts\python.exe" -m uvicorn app.main:app --port 8000
echo.
echo Keyset stopped. If you saw an error above, copy it to Claude.
pause
