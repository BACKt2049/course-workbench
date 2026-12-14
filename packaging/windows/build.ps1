# Run from a fresh PowerShell. Only build/windows and dist are used for output.
param(
    [string]$Compiler = "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
    [string]$PythonExe = ""
)

$ErrorActionPreference = "Stop"
$root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
Set-Location -LiteralPath $root
$py = if ($PythonExe) { (Resolve-Path $PythonExe).Path } else { (Resolve-Path ".venv\Scripts\python.exe").Path }
$pyScripts = Split-Path -Parent $py
$build = Join-Path $root "build\windows"
$tools = Join-Path $build "tools"
$stage = Join-Path $build "app"
$work = Join-Path $build "cache"
if (!(Test-Path -LiteralPath $Compiler)) { throw "Set -Compiler to the installed Inno Setup 6 ISCC.exe." }
New-Item -ItemType Directory -Path $build -Force | Out-Null
$profileDir = Join-Path $build ("profile-" + [guid]::NewGuid().ToString())
New-Item -ItemType Directory -Path $profileDir | Out-Null
$env:USERPROFILE = $env:HOME = $env:TEMP = $env:TMP = $profileDir
$env:APPDATA = Join-Path $profileDir 'Roaming'
$env:LOCALAPPDATA = Join-Path $profileDir 'Local'
New-Item -ItemType Directory -Path $env:APPDATA,$env:LOCALAPPDATA | Out-Null
$env:PSModuleAnalysisCachePath = Join-Path $profileDir 'ModuleAnalysisCache'
$env:WECHAT_BRIDGE_DATA_DIR = Join-Path $profileDir 'bridge'
$env:QQ_TODO_HOME = Join-Path $profileDir 'qq'
$env:WECOM_TODO_HOME = Join-Path $profileDir 'wecom'
$env:QT_QPA_PLATFORM = 'offscreen'
$env:WECHAT_BRIDGE_NO_UPDATE_CHECK = '1'
$env:PYTHONUTF8 = '1'
$env:PYTHONPATH = "$root;$tools"
$env:PYINSTALLER_CONFIG_DIR = $build
$env:PYTHONNOUSERSITE = '1'
if (!(Test-Path -LiteralPath "$tools\PyInstaller\__main__.py")) {
    & $py -B -m pip install --disable-pip-version-check --no-cache-dir --target $tools "pyinstaller==6.22.3"
    if ($LASTEXITCODE) { throw "PyInstaller setup failed" }
}
$language = Join-Path $build 'ChineseSimplified.isl'
if (!(Test-Path -LiteralPath $language)) {
    Invoke-WebRequest -UseBasicParsing -Uri 'https://raw.githubusercontent.com/jrsoftware/issrc/main/Files/Languages/ChineseSimplified.isl' -OutFile $language
}
if ((Get-FileHash -LiteralPath $language).Hash -ne 'E0B0B350E2245F3C5E65586DFE43D574F6E7F06F2261149ABA284954B3FC9A8D') {
    throw "Review the changed Inno Setup language file before updating its checksum."
}
# Keep DLLs from unrelated Python/Conda/Qt installations out of dependency discovery.
$env:Path = "$pyScripts;$env:SystemRoot\System32;$env:SystemRoot;$env:SystemRoot\System32\WindowsPowerShell\v1.0"
& $py -B -m PyInstaller --noconfirm --distpath $stage --workpath $work packaging/windows/Beiyang.spec
if ($LASTEXITCODE) { throw "Freezing failed" }

$payload = Join-Path $stage "BeiyangWorkbench"
$bad = Get-ChildItem -LiteralPath $payload -File -Recurse -Force | Where-Object {
    $_.Name -match '^(\.env.*|all_keys\.json|keys\.json|.*\.(db|db-wal|db-shm|sqlite3?|log|key|pem)|auto_worker\.json|hybrid_sources\.json|wecom_config\.json|ipc_token\.txt|icuuc\.dll)$' -or
    $_.FullName -match '\\(decrypted|workspaces|campus-sessions|backups)\\'
}
if ($bad) { throw "Unexpected private or incompatible runtime files in payload" }
$Version = & $py -B -c "import bridge; print(bridge.__version__)"
if ($LASTEXITCODE -or $Version -notmatch '^(\d+\.\d+\.\d+)(?:\.(\d+))?(?:[-+][A-Za-z0-9.-]+)?$') {
    throw "Invalid bridge version"
}
$VersionInfoVersion = "$($Matches[1]).$([int]$Matches[2])"
& $Compiler /Qp "/DVersion=$Version" "/DVersionInfoVersion=$VersionInfoVersion" packaging/windows/installer.iss
if ($LASTEXITCODE) { throw "Setup compilation failed" }
$filename = "BeiyangWorkbench-$Version-win-x64-Setup.exe"
$setup = Join-Path $root "dist\$filename"
$hash = (Get-FileHash -LiteralPath $setup -Algorithm SHA256).Hash.ToLowerInvariant()
Set-Content -LiteralPath "$setup.sha256" -Value "$hash  $filename" -Encoding Ascii
