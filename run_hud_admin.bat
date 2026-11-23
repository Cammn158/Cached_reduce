@echo off
setlocal
cd /d "%~dp0"
python -m kv_cache_hud --reuse-only %* >nul 2>&1
if %errorlevel% equ 0 exit /b 0
net session >nul 2>&1
if %errorlevel% neq 0 (
    set "HUD_DIR=%~dp0"
    set "HUD_ARGS=%*"
    powershell -NoProfile -WindowStyle Hidden -Command "$pyw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source); if (-not $pyw) { $pyw = 'python.exe' }; $argList = ('-m kv_cache_hud ' + $env:HUD_ARGS).Trim(); Start-Process -FilePath $pyw -ArgumentList $argList -WorkingDirectory $env:HUD_DIR -Verb RunAs -WindowStyle Hidden"
    exit /b 0
)
where pythonw >nul 2>&1
if %errorlevel% equ 0 (
    start "" pythonw -m kv_cache_hud %*
    exit /b 0
)
python -m kv_cache_hud %*
