@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist "%~dp0.venv\Scripts\pythonw.exe" (
    echo 请先创建 .venv 并安装 requirements.txt 中的依赖。
    pause
    exit /b 1
)
powershell.exe -NoProfile -Command "$ErrorActionPreference='Stop'; $apps=Get-CimInstance Win32_Process -Filter \"Name='python.exe' OR Name='pythonw.exe'\"; if ($apps | Where-Object { $_.CommandLine -match '(run\.py.*--app\s+(hybrid|wechat|wecom)|run\.py.*--web\b|bridge\.(desktop_todo_app|hourly_todo_runner|mobile_todo_server|auto_todo_worker)|launch_desktop\.pyw)' }) { exit 2 }"
if errorlevel 1 (
    echo 检测到已有工作台或后台服务，或无法确认运行状态。请先从托盘退出旧版并停止独立巡检和手机服务，再双击本文件。
    pause
    exit /b 1
)
start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0run.py" --app hybrid --mode both
