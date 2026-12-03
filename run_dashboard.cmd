@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "DASHBOARD_PYTHON=python"
if exist ".venv\Scripts\python.exe" set "DASHBOARD_PYTHON=.venv\Scripts\python.exe"
"%DASHBOARD_PYTHON%" merge_data.py
if errorlevel 1 goto done
"%DASHBOARD_PYTHON%" render.py --template dashboard_v1
:done
echo.
pause
