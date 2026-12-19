@echo off
REM Lance l API du bot (http://127.0.0.1:8010), joignable par n8n via host.docker.internal.
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  echo Environnement absent : py -3.13 -m venv .venv puis .venv\Scripts\pip install -e .
  pause
  exit /b 1
)
.venv\Scripts\python.exe -m forexbot serve
