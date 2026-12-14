@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "APP_DIR=%~dp0"
powershell -NoProfile -WindowStyle Hidden -Command "$dir = [Regex]::Escape($env:APP_DIR.TrimEnd('\')); Get-CimInstance Win32_Process | Where-Object { ($_.CommandLine -match $dir -or $_.CommandLine -match 'wechat-agent-bridge') -and $_.CommandLine -match '(run\.py|launch_desktop\.pyw|desktop_todo_app)' -and $_.CommandLine -notmatch 'wecom-callback|wecom-gateway' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }" >nul 2>&1
if exist "%~dp0.venv\Scripts\pythonw.exe" (
    start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0run.py" --app hybrid --mode both %*
    exit /b 0
)
if exist "%~dp0.venv\Scripts\python.exe" (
    start "" "%~dp0.venv\Scripts\python.exe" "%~dp0run.py" --app hybrid --mode both %*
    exit /b 0
)
where pythonw >nul 2>&1
if %errorlevel%==0 (
    start "" pythonw "%~dp0run.py" --app hybrid --mode both %*
) else (
    where python >nul 2>&1
    if %errorlevel%==0 (
        start "" python "%~dp0run.py" --app hybrid --mode both %*
    ) else (
        start "" py -3 "%~dp0run.py" --app hybrid --mode both %*
    )
)
