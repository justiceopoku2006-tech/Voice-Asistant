@echo off
cd /d "%~dp0"
if not exist .venv\Scripts\pythonw.exe (
  echo Jay is not set up yet. Run setup.bat first.
  pause
  exit /b 1
)
start "" .venv\Scripts\pythonw.exe jay.py
