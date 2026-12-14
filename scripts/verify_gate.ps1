<#
.SYNOPSIS
    One-click isolated verification gate for wechat-agent-bridge.
.DESCRIPTION
    Runs static checks, TypeScript checks, and isolated Python runtime tests
    (invariants, full regression, demo, and redacted --detect) without touching
    formal user data directories.
#>
[CmdletBinding()]
param(
    [switch]$Quick,
    [switch]$Bench,
    [switch]$SkipNode,
    [string]$PythonExe = ""
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

try {
    [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
} catch {
    # Non-interactive hosts may not expose a console handle.
}

$RepoRoot = Split-Path -Parent $PSScriptRoot
$Results = New-Object System.Collections.Generic.List[object]

function Resolve-Python {
    param([string]$Explicit)
    if ($Explicit) {
        if (-not (Test-Path $Explicit)) {
            throw "Python executable not found: $Explicit"
        }
        return (Resolve-Path $Explicit).Path
    }
    $venvPy = Join-Path $RepoRoot ".venv\Scripts\python.exe"
    if (Test-Path $venvPy) {
        return $venvPy
    }
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) {
        return $cmd.Source
    }
    throw "No Python executable found (.venv\Scripts\python.exe or python on PATH)."
}

function Resolve-Ruff {
    $venvRuff = Join-Path $RepoRoot ".venv\Scripts\ruff.exe"
    if (Test-Path $venvRuff) {
        return $venvRuff
    }
    $cmd = Get-Command ruff -ErrorAction SilentlyContinue
    if ($cmd) {
        return $cmd.Source
    }
    return $null
}

function Resolve-Npm {
    foreach ($candidate in @("npm.cmd", "npm")) {
        $cmd = Get-Command $candidate -ErrorAction SilentlyContinue
        if ($cmd) {
            return $cmd.Source
        }
    }
    throw "npm executable not found on PATH."
}

function Invoke-GateStep {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][string]$WorkingDir,
        [Parameter(Mandatory = $true)][scriptblock]$Action
    )
    Write-Host ""
    Write-Host "==> [$Name]" -ForegroundColor Cyan
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $ok = $false
    Push-Location $WorkingDir
    try {
        $prevPref = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            $global:LASTEXITCODE = 0
            & $Action
            $code = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $prevPref
        }
        if ($code -ne 0) {
            throw "Step '$Name' failed with exit code $code."
        }
        $ok = $true
    } finally {
        Pop-Location
        $sw.Stop()
        $Results.Add([pscustomobject]@{
            Step    = $Name
            Status  = if ($ok) { "PASS" } else { "FAIL" }
            Seconds = [Math]::Round($sw.Elapsed.TotalSeconds, 2)
        }) | Out-Null
    }
}

$Python = Resolve-Python -Explicit $PythonExe
$Ruff = Resolve-Ruff
$Npm = if (-not $SkipNode) { Resolve-Npm } else { $null }
$WeChatCliDir = Join-Path $RepoRoot "third_party\wechat-cli"

$IsolatedVars = @(
    "QT_QPA_PLATFORM",
    "PYTHONUTF8",
    "WECHAT_BRIDGE_DATA_DIR",
    "QQ_TODO_HOME",
    "WECOM_TODO_HOME",
    "USERPROFILE",
    "HOME",
    "APPDATA",
    "LOCALAPPDATA",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME"
)
$SavedEnv = @{}
$TempRoot = $null
$TotalSw = [System.Diagnostics.Stopwatch]::StartNew()

try {
    # Phase 1: Repository static checks and TypeScript suite (does not touch user runtime DBs)
    Invoke-GateStep -Name "git diff --check" -WorkingDir $RepoRoot -Action {
        & git diff --check
    }

    Invoke-GateStep -Name "ruff check ." -WorkingDir $RepoRoot -Action {
        if ($Ruff) {
            & $Ruff check .
        } else {
            & $Python -m ruff check .
        }
    }

    if (-not $SkipNode -and (Test-Path (Join-Path $WeChatCliDir "package.json"))) {
        if (-not $Quick) {
            Invoke-GateStep -Name "wechat-cli build" -WorkingDir $WeChatCliDir -Action {
                & $Npm run build
            }
        }
        Invoke-GateStep -Name "wechat-cli vitest" -WorkingDir $WeChatCliDir -Action {
            & $Npm test
        }
    }

    # Phase 2: Isolated Python runtime checks
    $TempRoot = (New-Item -ItemType Directory -Path (Join-Path ([IO.Path]::GetTempPath()) ("beiyang-gate-" + [guid]::NewGuid().ToString("N")))).FullName
    foreach ($name in $IsolatedVars) {
        $SavedEnv[$name] = [Environment]::GetEnvironmentVariable($name, "Process")
    }
    $roaming = (New-Item -ItemType Directory -Path (Join-Path $TempRoot "Roaming")).FullName
    $local = (New-Item -ItemType Directory -Path (Join-Path $TempRoot "Local")).FullName
    $xdgConfig = (New-Item -ItemType Directory -Path (Join-Path $TempRoot "xdg-config")).FullName
    $xdgData = (New-Item -ItemType Directory -Path (Join-Path $TempRoot "xdg-data")).FullName

    $env:QT_QPA_PLATFORM = "offscreen"
    $env:PYTHONUTF8 = "1"
    $env:WECHAT_BRIDGE_DATA_DIR = Join-Path $TempRoot "bridge"
    $env:QQ_TODO_HOME = Join-Path $TempRoot "qq"
    $env:WECOM_TODO_HOME = Join-Path $TempRoot "wecom"
    $env:USERPROFILE = $TempRoot
    $env:HOME = $TempRoot
    $env:APPDATA = $roaming
    $env:LOCALAPPDATA = $local
    $env:XDG_CONFIG_HOME = $xdgConfig
    $env:XDG_DATA_HOME = $xdgData

    Invoke-GateStep -Name "engineering invariants" -WorkingDir $RepoRoot -Action {
        & $Python -m unittest tests.test_engineering_invariants -v
    }

    if (-not $Quick) {
        Invoke-GateStep -Name "python full regression" -WorkingDir $RepoRoot -Action {
            & $Python -m unittest discover -s tests -p "test_*.py"
        }
    }

    Invoke-GateStep -Name "readable workspace demo" -WorkingDir $RepoRoot -Action {
        & $Python demo\demo_readable_workspace_bridge.py
    }

    Invoke-GateStep -Name "redacted --detect" -WorkingDir $RepoRoot -Action {
        & $Python run.py --detect
    }

    if ($Bench) {
        Invoke-GateStep -Name "hotpath benchmark" -WorkingDir $RepoRoot -Action {
            & $Python tests\bench_hotpaths.py
        }
    }
} finally {
    foreach ($entry in $SavedEnv.GetEnumerator()) {
        [Environment]::SetEnvironmentVariable($entry.Key, $entry.Value, "Process")
    }
    if ($TempRoot -and (Test-Path $TempRoot)) {
        Remove-Item -LiteralPath $TempRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
    $TotalSw.Stop()
    Write-Host ""
    Write-Host "================ Verification Gate Summary ================" -ForegroundColor Yellow
    $Results | Format-Table -AutoSize
    Write-Host ("Total elapsed: {0}s" -f [Math]::Round($TotalSw.Elapsed.TotalSeconds, 2))
}
