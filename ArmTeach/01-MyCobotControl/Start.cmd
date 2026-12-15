@echo off
if not exist "%~dp0app\MyCobotControl.exe" (
  echo Build the app with Setup.ps1 first.
  pause
  exit /b 1
)
start "" "%~dp0app\MyCobotControl.exe"
