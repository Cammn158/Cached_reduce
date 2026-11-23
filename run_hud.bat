@echo off
cd /d "%~dp0"
python -m kv_cache_hud --reuse-only %* >nul 2>&1
if %errorlevel% equ 0 exit /b 0
where pythonw >nul 2>&1
if %errorlevel% equ 0 (
    start "" pythonw -m kv_cache_hud %*
    exit /b 0
)
python -m kv_cache_hud %*
