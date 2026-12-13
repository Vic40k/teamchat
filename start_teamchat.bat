@echo off
rem Team Chat: starts the server and opens http://127.0.0.1:8765 (the first start opens the setup page).
rem To use a Python of your own, uncomment the next line and put its path.
rem set "TEAMCHAT_PYTHON=C:\Path\To\python.exe"
cd /d "%~dp0"
set "PY="
if defined TEAMCHAT_PYTHON set "PY="%TEAMCHAT_PYTHON%""
if not defined PY (py -3 --version >nul 2>&1 && set "PY=py -3")
if not defined PY (python --version >nul 2>&1 && set "PY=python")
if not defined PY (
  echo Python 3.9+ was not found. Install it from https://www.python.org/downloads/
  echo ^(tick "Add python.exe to PATH"^) and run this file again.
  pause
  exit /b 1
)
%PY% teamchat.py %*
pause
