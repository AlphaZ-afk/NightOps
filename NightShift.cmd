@echo off
cd /d "%~dp0"
setlocal
set NEXT_TELEMETRY_DISABLED=1
if not exist out\index.html (
 call npm run build
 if errorlevel 1 exit /b 1
)
echo Open http://127.0.0.1:8472/#workspace
echo Keep this terminal open while using NightOps.
python -B start_workspace.py
if errorlevel 1 pause
