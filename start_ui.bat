@echo off
rem Start Alibaba collector console (local web UI at http://127.0.0.1:8765)
cd /d "%~dp0"

set "PY="
if exist "C:\Users\admin\.workbuddy\binaries\python\versions\3.13.12\python.exe" set "PY=C:\Users\admin\.workbuddy\binaries\python\versions\3.13.12\python.exe"
if not defined PY (
  where python >nul 2>nul
  if not errorlevel 1 set "PY=python"
)
if not defined PY (
  echo [ERROR] Python interpreter not found.
  echo Edit this file and set PY to the full path of python.exe.
  pause
  exit /b 1
)

echo Using interpreter: %PY%
echo Opening http://127.0.0.1:8765/ in your browser...
echo Close this window to stop the service. Collected data is NOT affected.
echo.

"%PY%" ui\server.py %*
if errorlevel 1 pause
