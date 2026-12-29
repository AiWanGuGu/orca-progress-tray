[CmdletBinding()]
param([switch]$DisableOnly)

$ErrorActionPreference = 'Stop'
$taskName = 'Orca Progress Tray'
$task = Get-ScheduledTask -TaskName $taskName -TaskPath '\' -ErrorAction SilentlyContinue | Select-Object -First 1
if ($task) {
    if ($DisableOnly) {
        Disable-ScheduledTask -TaskName $taskName -TaskPath '\' | Out-Null
        Write-Output 'Orca Progress Tray startup task disabled.'
    } else {
        Unregister-ScheduledTask -TaskName $taskName -TaskPath '\' -Confirm:$false
        Write-Output 'Orca Progress Tray startup task removed.'
    }
} else {
    Write-Output 'Orca Progress Tray startup task not present.'
}
