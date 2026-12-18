@echo off
cd /d "%~dp0"
echo Open http://127.0.0.1:8472/shift
if exist .env (
 python -m uvicorn server:app --app-dir backend --host 127.0.0.1 --port 8472 --env-file .env
) else (
 python -m uvicorn server:app --app-dir backend --host 127.0.0.1 --port 8472
)

