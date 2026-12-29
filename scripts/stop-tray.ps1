[CmdletBinding()]
param()

$ErrorActionPreference = 'Continue'
$logDir = Join-Path $env:LOCALAPPDATA 'orca-progress-tray'
$pidFile = Join-Path $logDir 'tray.pid'
$candidatePids = @()

if (Test-Path -LiteralPath $pidFile) {
    try {
        $raw = (Get-Content -LiteralPath $pidFile -Raw -ErrorAction Stop).Trim()
        $parsed = 0
        if ([int]::TryParse($raw, [ref]$parsed) -and $parsed -gt 0) { $candidatePids += $parsed }
    } catch { }
}

$procs = Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like '*orca_progress_tray*' }
foreach ($p in $procs) {
    $procId = [int]$p.ProcessId
    if ($candidatePids -notcontains $procId) { $candidatePids += $procId }
}

$stopped = @()
foreach ($procId in $candidatePids) {
    $proc = Get-Process -Id $procId -ErrorAction SilentlyContinue
    if ($proc) {
        Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue
        $stopped += $procId
    }
}
if ($stopped.Count -gt 0) {
    Write-Output ("Stopped Orca Progress Tray PID(s): {0}" -f ($stopped -join ', '))
} else {
    Write-Output 'No running Orca Progress Tray process found.'
}
Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
