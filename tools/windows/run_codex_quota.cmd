@echo off
chcp 65001 >nul
cd /d "%~dp0..\.."
where py >nul 2>nul
if %errorlevel%==0 (
    py -3 -m collectors.codex_quota_probe
) else (
    python -m collectors.codex_quota_probe
)
echo.
pause
