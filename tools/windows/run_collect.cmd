@echo off
rem AI 额度看板 —— 一键采集（首次运行自动创建虚拟环境并安装依赖）
chcp 65001 >nul
setlocal
cd /d "%~dp0..\.."

if not exist ".venv\Scripts\python.exe" (
    echo [初始化] 首次运行，创建虚拟环境并安装依赖（含 Playwright Chromium，需几分钟）...
    python -m venv .venv
    if errorlevel 1 goto :err
    ".venv\Scripts\python.exe" -m pip install --upgrade pip
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 goto :err
    ".venv\Scripts\python.exe" -m playwright install chromium
    if errorlevel 1 goto :err
)

".venv\Scripts\python.exe" -m collectors.collect_all %*
set EXITCODE=%ERRORLEVEL%
echo.
pause
exit /b %EXITCODE%

:err
echo [错误] 初始化失败，请检查上方输出（Python 3.10+ 需已安装）。
pause
exit /b 1
