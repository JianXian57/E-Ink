@echo off
rem JoyAgent 手动登录引导（首次使用/登录过期时运行一次即可）
chcp 65001 >nul
setlocal
cd /d "%~dp0..\.."

if not exist ".venv\Scripts\python.exe" (
    echo [初始化] 首次运行，创建虚拟环境并安装依赖...
    python -m venv .venv
    if errorlevel 1 goto :err
    ".venv\Scripts\python.exe" -m pip install --upgrade pip
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 goto :err
    ".venv\Scripts\python.exe" -m playwright install chromium
    if errorlevel 1 goto :err
)

".venv\Scripts\python.exe" -m collectors.collect_all --joyagent-login
echo.
pause
exit /b 0

:err
echo [错误] 初始化失败，请检查上方输出。
pause
exit /b 1
