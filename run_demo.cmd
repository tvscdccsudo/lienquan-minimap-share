@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo .venv not found. Run setup.cmd first.
  exit /b 1
)
".venv\Scripts\python.exe" -X utf8 broadcaster.py --demo %*
