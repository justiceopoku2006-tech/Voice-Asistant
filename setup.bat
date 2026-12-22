@echo off
cd /d "%~dp0"
where py >nul 2>nul
if errorlevel 1 (
  echo Python is not installed. Get it from https://www.python.org/downloads/ and run this again.
  pause
  exit /b 1
)
echo Installing Jay. This takes a few minutes the first time.
py -3 -m venv .venv || goto failed
.venv\Scripts\python -m pip install --quiet --upgrade pip
.venv\Scripts\python -m pip install --quiet -r requirements.txt || goto failed
.venv\Scripts\python jay.py --download-model || goto failed

choice /m "Connect your email now"
if not errorlevel 2 .venv\Scripts\python jay.py --setup-email
choice /m "Start Jay whenever you sign in to Windows"
if not errorlevel 2 .venv\Scripts\python jay.py --install-startup

start "" .venv\Scripts\pythonw.exe jay.py
echo.
echo Jay is starting. Wait for "Jay is ready", then say "Jay, what time is it".
pause
exit /b 0

:failed
echo.
echo Setup did not finish. The message above says why.
pause
exit /b 1
