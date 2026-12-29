[CmdletBinding()]
param(
    [string]$ShortcutName = 'Orca实时进度监控.lnk',
    [string]$DestinationDir = ''
)

$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
if ([string]::IsNullOrWhiteSpace($DestinationDir)) {
    $DestinationDir = [Environment]::GetFolderPath('Desktop')
}
if ([string]::IsNullOrWhiteSpace($DestinationDir)) {
    throw '无法获取桌面目录。'
}
if (-not (Test-Path -LiteralPath $DestinationDir)) {
    New-Item -ItemType Directory -Path $DestinationDir -Force | Out-Null
}

$pythonw = Join-Path $root '.venv\Scripts\pythonw.exe'
$icon = Join-Path $root 'assets\orca_progress.ico'
if (-not (Test-Path -LiteralPath $pythonw)) {
    throw "未找到 pythonw.exe: $pythonw"
}
if (-not (Test-Path -LiteralPath $icon)) {
    throw "未找到图标文件: $icon"
}

$shortcutPath = Join-Path $DestinationDir $ShortcutName
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($shortcutPath)
$shortcut.TargetPath = $pythonw
$shortcut.Arguments = '-X utf8 -m orca_progress_tray'
$shortcut.WorkingDirectory = $root
$shortcut.IconLocation = "$icon,0"
$shortcut.Description = 'Orca 实时进度监控（0 Token，本地只读；重复双击可唤醒悬浮窗）'
$shortcut.WindowStyle = 1
$shortcut.Save()

$verify = $shell.CreateShortcut($shortcutPath)
Write-Output ("已创建桌面快捷方式: {0}" -f $shortcutPath)
Write-Output ("  TargetPath       = {0}" -f $verify.TargetPath)
Write-Output ("  Arguments        = {0}" -f $verify.Arguments)
Write-Output ("  WorkingDirectory = {0}" -f $verify.WorkingDirectory)
Write-Output ("  IconLocation     = {0}" -f $verify.IconLocation)
Write-Output ("  Description      = {0}" -f $verify.Description)
Write-Output ("  WindowStyle      = {0}" -f $verify.WindowStyle)
