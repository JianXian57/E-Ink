@echo off
chcp 65001 >nul
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (
    py -3 "%~dp0codex_quota_probe.py"
) else (
    python "%~dp0codex_quota_probe.py"
)
echo.
pause
