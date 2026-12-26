@echo off
setlocal
cd /d "%~dp0"
set "PY=python"
where py >nul 2>nul
if not errorlevel 1 set "PY=py -3"
if not exist ".venv\Scripts\python.exe" (
  echo [1/2] Creating virtual environment .venv ...
  %PY% -m venv .venv
  if errorlevel 1 goto :fail
)
echo [2/2] Installing dependencies ...
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto :fail
echo.
echo Setup complete. Next: run_server.cmd, then run_demo.cmd in another window.
exit /b 0
:fail
echo Setup failed. Make sure Python 3.10+ is installed and on PATH.
exit /b 1
