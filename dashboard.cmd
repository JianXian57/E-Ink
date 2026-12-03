@echo off
setlocal
set "DASHBOARD_MODE="
if "%~1"=="" goto help
if /i "%~1"=="--help" goto help
if /i "%~1"=="/?" goto help
if /i "%~1"=="once" set "DASHBOARD_MODE=--once"
if /i "%~1"=="force" set "DASHBOARD_MODE=--force"
if /i "%~1"=="preview" set "DASHBOARD_MODE=--dry-run"
if /i "%~1"=="status" set "DASHBOARD_MODE=--status"
if not defined DASHBOARD_MODE (
    echo Unknown action. 1>&2
    call :usage
    exit /b 2
)
if not exist "%~dp0.venv\Scripts\python.exe" (
    echo Missing virtual environment. Follow the setup instructions in README.md. 1>&2
    exit /b 1
)
chcp 65001 >nul
"%~dp0.venv\Scripts\python.exe" -X utf8 "%~dp0automation.py" %DASHBOARD_MODE%
exit /b %ERRORLEVEL%

:help
call :usage
exit /b 0

:usage
echo Usage: dashboard.cmd once^|force^|preview^|status
exit /b 0
