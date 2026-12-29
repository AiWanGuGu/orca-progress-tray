[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$taskName = 'Orca Progress Tray'
$task = Get-ScheduledTask -TaskName $taskName -TaskPath '\' -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $task) {
    & (Join-Path $PSScriptRoot 'install-startup-task.ps1')
    $task = Get-ScheduledTask -TaskName $taskName -TaskPath '\' -ErrorAction SilentlyContinue | Select-Object -First 1
}
if (-not $task) { throw 'Failed to register the Orca Progress Tray scheduled task.' }

if ($task.State -ne 'Running') {
    # Launch detached from the caller's process tree through Task Scheduler.
    Start-ScheduledTask -TaskName $taskName -TaskPath '\'
    Start-Sleep -Milliseconds 900
    $task = Get-ScheduledTask -TaskName $taskName -TaskPath '\' -ErrorAction SilentlyContinue | Select-Object -First 1
}

$pidFile = Join-Path $env:LOCALAPPDATA 'orca-progress-tray\tray.pid'
$trayPid = ''
if (Test-Path -LiteralPath $pidFile) {
    try { $trayPid = (Get-Content -LiteralPath $pidFile -Raw -ErrorAction Stop).Trim() } catch { $trayPid = '' }
}
Write-Output ("Orca Progress Tray task state: {0}; PID: {1}" -f $task.State, $(if ($trayPid) { $trayPid } else { 'pending' }))
