@echo off
rem Team chat server: opens http://127.0.0.1:8765 in the browser
cd /d "%~dp0"
start "" http://127.0.0.1:8765
"D:\Games\UE_5.8\Engine\Binaries\ThirdParty\Python3\Win64\python.exe" teamchat.py
pause
