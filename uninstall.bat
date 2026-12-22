@echo off
cd /d "%~dp0"
echo This removes Jay's settings, saved email password, startup entry,
echo offline speech model and installed packages from this computer.
echo.
echo Quit Jay first: say "Jay, quit" or right-click its icon and choose Quit.
echo.
choice /m "Uninstall Jay now"
if errorlevel 2 exit /b 0

if not exist .venv\Scripts\python.exe goto files
.venv\Scripts\python jay.py --remove-startup || goto failed
.venv\Scripts\python jay.py --forget-email || goto failed

:files
if exist .venv rmdir /s /q .venv
if exist .venv goto running
if exist "%APPDATA%\Jay" rmdir /s /q "%APPDATA%\Jay"
if exist "%USERPROFILE%\.cache\vosk\vosk-model-small-en-us-0.15" rmdir /s /q "%USERPROFILE%\.cache\vosk\vosk-model-small-en-us-0.15"
echo.
echo Jay is uninstalled. You can now delete this folder.
echo If you made an app password for Jay, delete it in your email account too.
pause
exit /b 0

:running
echo.
echo Some files are still in use. Quit Jay, then run this again.
pause
exit /b 1

:failed
echo.
echo Uninstall stopped. The message above says why.
pause
exit /b 1
