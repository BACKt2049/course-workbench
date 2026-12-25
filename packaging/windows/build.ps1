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
if (!(Test-Path -LiteralPath $Compiler)) { throw "Set -Compiler to the installed Inno Setup 6 ISCC.exe." }
New-Item -ItemType Directory -Path $build -Force | Out-Null
$profileDir = Join-Path $build ("profile-" + [guid]::NewGuid().ToString())
# Never reuse a PYZ produced while the working tree was changing.
$work = Join-Path $profileDir "freeze"
New-Item -ItemType Directory -Path $profileDir | Out-Null
try {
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
    $node = (Resolve-Path ".venv\Lib\site-packages\playwright\driver\node.exe").Path
    $env:NODE_OPTIONS = $env:NODE_PATH = $env:ESBUILD_BINARY_PATH = $null
    $service = Join-Path $build "wechat-cli"
    if (Test-Path -LiteralPath $service) { Remove-Item -LiteralPath $service -Recurse -Force }
    & $node third_party/wechat-cli/workbench/build.mjs "$service\workbench.mjs"
    if ($LASTEXITCODE) { throw "Failed to bundle wechat-cli. Install its locked dev dependencies first." }
    # Only the minimal Koffi runtime needed by the read-only decrypt helper.
    $koffiSource = Join-Path $root "third_party\wechat-cli\node_modules\koffi"
    $koffiTarget = Join-Path $service "node_modules\koffi"
    New-Item -ItemType Directory -Path $koffiTarget -Force | Out-Null
    foreach ($file in @("package.json", "index.cjs", "index.js", "LICENSE.txt")) {
        Copy-Item -LiteralPath (Join-Path $koffiSource $file) -Destination (Join-Path $koffiTarget $file)
    }
    $koffiSrcTarget = Join-Path $koffiTarget "src\koffi"
    New-Item -ItemType Directory -Path $koffiSrcTarget -Force | Out-Null
    Copy-Item -Path (Join-Path $koffiSource "src\koffi\*") -Destination $koffiSrcTarget -Recurse
    $platformSource = Join-Path $root "third_party\wechat-cli\node_modules\@koromix\koffi-win32-x64"
    $platformTarget = Join-Path $service "node_modules\@koromix\koffi-win32-x64"
    New-Item -ItemType Directory -Path (Join-Path $platformTarget "win32_x64") -Force | Out-Null
    foreach ($file in @("package.json", "index.js")) {
        Copy-Item -LiteralPath (Join-Path $platformSource $file) -Destination (Join-Path $platformTarget $file)
    }
    Copy-Item -LiteralPath (Join-Path $platformSource "win32_x64\koffi.node") -Destination (Join-Path $platformTarget "win32_x64\koffi.node")
    $manifest = [ordered]@{}
    Get-ChildItem -LiteralPath $service -Recurse -File | ForEach-Object {
        $relative = $_.FullName.Substring($service.Length + 1).Replace('\', '/')
        $manifest[$relative] = (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
    }
    $manifest | ConvertTo-Json -Depth 3 | Set-Content -LiteralPath (Join-Path $build "wechat-cli-files.json") -Encoding UTF8
    & $py -B -m PyInstaller --noconfirm --distpath $stage --workpath $work packaging/windows/Beiyang.spec
    if ($LASTEXITCODE) { throw "Freezing failed" }

    $payload = Join-Path $stage "BeiyangWorkbench"
    & $py -B packaging/windows/verify_payload.py $payload
    if ($LASTEXITCODE) { throw "Payload privacy, license or native module check failed" }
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
    Get-FileHash -LiteralPath $setup -Algorithm SHA256

} finally {
    # Remove only the unique profile created above, even if freezing or compilation failed.
    $resolved = (Resolve-Path -LiteralPath $profileDir).Path
    if ((Split-Path -Parent $resolved) -ne $build -or (Split-Path -Leaf $resolved) -notmatch '^profile-[0-9a-f-]{36}$') {
        throw "Unexpected build profile location"
    }
    Remove-Item -LiteralPath $resolved -Recurse -Force
}
