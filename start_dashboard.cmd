@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Python virtual environment not found. Please follow README.md first.
  pause
  exit /b 1
)
echo Starting DOU PULSE dashboard at http://127.0.0.1:5000 ...
.venv\Scripts\python.exe app.py
pause

