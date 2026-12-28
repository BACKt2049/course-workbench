# Register the local queue worker for the current signed-in Windows user only.
[CmdletBinding()]
param(
    [Parameter(Mandatory=$true)][string]$DataDir,
    [Parameter(Mandatory=$true)][string]$CodexExe
)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$python = (Resolve-Path -LiteralPath (Join-Path $root ".venv\Scripts\pythonw.exe")).Path
$entry = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "beiyang_background.py")).Path
$data = (Resolve-Path -LiteralPath $DataDir).Path.TrimEnd('\')
$codex = (Resolve-Path -LiteralPath $CodexExe).Path
if (!(Test-Path -LiteralPath (Join-Path $data "inbox.db") -PathType Leaf)) {
    throw "Choose an existing workbench store."
}
if ((Split-Path -Leaf $codex) -ne "codex.exe" -or !(Test-Path -LiteralPath $codex -PathType Leaf)) {
    throw "Select the native Codex CLI executable."
}
$name = "BeiyangWorkbench-AutoDraft"
$arguments = '-I -B "{0}" once --data-dir "{1}" --codex "{2}"' -f $entry,$data,$codex
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$registered = Get-ScheduledTask -TaskName $name -TaskPath '\' -ErrorAction SilentlyContinue
if ($registered) {
    if ($registered.Actions.Count -ne 1 -or $registered.Actions[0].Execute -ne $python -or
        $registered.Actions[0].Arguments -ne $arguments) {
        throw "A different scheduled task already uses this name."
    }
    return $registered
}
$action = New-ScheduledTaskAction -Execute $python -Argument $arguments -WorkingDirectory $root
$triggers = @(
    New-ScheduledTaskTrigger -AtLogOn -User $user
    New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(10) -RepetitionInterval (New-TimeSpan -Minutes 10)
)
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 12) -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName $name -Action $action -Trigger $triggers -Principal $principal -Settings $settings -Description "Beiyang Workbench. Draft explicitly delegated tasks only. Maximum three starts per Beijing day."
