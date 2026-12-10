@echo off
REM Set up (first run only) and start AWS Cleanup on http://127.0.0.1:8765
cd /d "%~dp0"
if not exist .venv (
  python -m venv .venv
  .venv\Scripts\pip install -q -r requirements.txt
)
.venv\Scripts\python -m app %*
