@echo off
setlocal
cd /d "%~dp0..\server\mobot"
if errorlevel 1 (
  echo MOBOT server directory was not found.
  set "MOBOT_EXIT=1"
  goto failed
)

if not defined MOBOT_PYTHON set "MOBOT_PYTHON=%LOCALAPPDATA%\MOBOT\.venv\Scripts\python.exe"
if not exist "%MOBOT_PYTHON%" (
  echo Create the MOBOT virtual environment and install requirements.txt. See README.md.
  set "MOBOT_EXIT=1"
  goto failed
)

powershell.exe -NoProfile -Command "$port=8000; if($env:MOBOT_PORT){$port=[int]$env:MOBOT_PORT}; if(Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue){Write-Host ('Port '+$port+' is already in use. Close the running server before starting MOBOT again.'); exit 10}; exit 0"
if errorlevel 1 (
  set "MOBOT_EXIT=10"
  goto failed
)

"%MOBOT_PYTHON%" -B app.py
set "MOBOT_EXIT=%errorlevel%"
if not "%MOBOT_EXIT%"=="0" goto failed
exit /b 0

:failed
echo.
echo MOBOT did not start. Read the error above. Exit code: %MOBOT_EXIT%
if not defined MOBOT_NO_PAUSE pause
exit /b %MOBOT_EXIT%
