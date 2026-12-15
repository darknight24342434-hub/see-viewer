@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
  echo SEE: .venv\Scripts\pythonw.exe not found.
  exit /b 1
)
start "" ".venv\Scripts\pythonw.exe" "run_bridge.py" %*
endlocal
