@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0..\.."
set "DASHBOARD_PYTHON=.venv\Scripts\python.exe"
set "DASHBOARD_EXIT=1"
if not exist "%DASHBOARD_PYTHON%" (
    echo Missing .venv. Install requirements-dashboard.txt before running this file.
    goto :done
)
"%DASHBOARD_PYTHON%" -m collectors.refresh_data
set "DASHBOARD_EXIT=%ERRORLEVEL%"
if %DASHBOARD_EXIT% GEQ 2 goto :done
"%DASHBOARD_PYTHON%" -m dashboard.merge_data
if errorlevel 1 (
    set "DASHBOARD_EXIT=1"
    goto :done
)
"%DASHBOARD_PYTHON%" -m renderer.cli
if errorlevel 1 set "DASHBOARD_EXIT=1"
:done
echo.
pause
exit /b %DASHBOARD_EXIT%
