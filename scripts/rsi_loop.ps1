<#
.SYNOPSIS
    Isolated entrypoint for the Beiyang Workbench RSI (Recursive Self-Improvement) CLI.
.DESCRIPTION
    Runs `python -m rsi` with UTF-8 output and headless Qt environment without
    touching formal user runtime databases during frozen evaluation.
#>
[CmdletBinding()]
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$RsiArgs
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

try {
    [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
} catch {
    # Non-interactive hosts may not expose a console handle.
}

$RepoRoot = Split-Path -Parent $PSScriptRoot
$VenvPy = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$Python = if (Test-Path $VenvPy) { $VenvPy } else { (Get-Command python).Source }

if (-not $RsiArgs -or $RsiArgs.Count -eq 0) {
    $RsiArgs = @("eval")
}

$env:QT_QPA_PLATFORM = "offscreen"
$env:PYTHONUTF8 = "1"

Push-Location $RepoRoot
try {
    & $Python -m rsi @RsiArgs
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
