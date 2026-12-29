[CmdletBinding()]
param(
    [switch]$SkipTests,
    [switch]$SkipScan
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Missing .venv Python. Create it with: uv venv --python 3.12 .venv'
}
$pytest = Join-Path $root '.venv\Scripts\pytest.exe'

$appName = 'Orca实时进度托盘'
$exeName = "$appName.exe"
$pkgName = 'Orca实时进度托盘_v1.5_Win64绿色版'
$releaseRoot = Join-Path $root 'release'
$pkgDir = Join-Path $releaseRoot $pkgName
$zipPath = Join-Path $releaseRoot ($pkgName + '.zip')
$distRoot = Join-Path $root 'dist'
$specPath = Join-Path $root 'build\orca_progress_tray.spec'
$workPath = Join-Path $root 'build\work'

function Write-TextFile {
    param([string]$Path, [string]$Text, [bool]$Bom)
    $normalized = ($Text -replace "`r`n", "`n") -replace "`r", "`n"
    $normalized = $normalized -replace "`n", "`r`n"
    $enc = New-Object System.Text.UTF8Encoding($Bom)
    [System.IO.File]::WriteAllText($Path, $normalized, $enc)
}

if (-not $SkipTests) {
    Write-Host '[1/6] Running full pytest suite...'
    & $pytest -q
    if ($LASTEXITCODE -ne 0) { throw 'pytest failed; release build aborted.' }
}

Write-Host '[2/6] Building onedir bundle with PyInstaller...'
if (Test-Path -LiteralPath (Join-Path $distRoot $appName)) {
    Remove-Item -LiteralPath (Join-Path $distRoot $appName) -Recurse -Force
}
& $python -m PyInstaller --noconfirm --clean --distpath $distRoot --workpath $workPath $specPath
if ($LASTEXITCODE -ne 0) { throw 'PyInstaller build failed.' }

$builtDir = Join-Path $distRoot $appName
if (-not (Test-Path -LiteralPath (Join-Path $builtDir $exeName) -PathType Leaf)) {
    throw "Built executable missing: $builtDir\$exeName"
}

Write-Host '[3/6] Preparing portable package folder and trimming unused Qt payloads...'
New-Item -ItemType Directory -Force -Path $releaseRoot | Out-Null
# Remove previous release folders/ZIPs (including old v1.x leftovers).
Get-ChildItem -LiteralPath $releaseRoot -Force -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -like 'Orca实时进度托盘_v*' } |
    ForEach-Object { Remove-Item -LiteralPath $_.FullName -Recurse -Force }
New-Item -ItemType Directory -Force -Path $pkgDir | Out-Null
Move-Item -LiteralPath (Join-Path $builtDir $exeName) -Destination (Join-Path $pkgDir $exeName)
Move-Item -LiteralPath (Join-Path $builtDir '_internal') -Destination (Join-Path $pkgDir '_internal')
if (Test-Path -LiteralPath $builtDir) { Remove-Item -LiteralPath $builtDir -Recurse -Force }

$internal = Join-Path $pkgDir '_internal'
$pyside = Join-Path $internal 'PySide6'
$removeRelative = @(
    'opengl32sw.dll',
    'Qt6Pdf.dll',
    'Qt6Network.dll',
    'Qt6Svg.dll',
    'Qt6VirtualKeyboard.dll',
    'plugins\platforms\qdirect2d.dll',
    'plugins\platforms\qminimal.dll',
    'plugins\platforms\qoffscreen.dll',
    'plugins\iconengines\qsvgicon.dll',
    'plugins\platforminputcontexts\qtvirtualkeyboardplugin.dll',
    'plugins\imageformats\qtiff.dll',
    'plugins\imageformats\qjpeg.dll',
    'plugins\imageformats\qwebp.dll',
    'plugins\imageformats\qgif.dll',
    'plugins\imageformats\qicns.dll',
    'plugins\imageformats\qsvg.dll',
    'plugins\imageformats\qpdf.dll',
    'plugins\imageformats\qtga.dll',
    'plugins\imageformats\qwbmp.dll'
)
foreach ($rel in $removeRelative) {
    $target = Join-Path $pyside $rel
    if (Test-Path -LiteralPath $target) { Remove-Item -LiteralPath $target -Force }
}
foreach ($pattern in @('Qt6Quick*.dll', 'Qt6Qml*.dll', 'Qt6OpenGL*.dll')) {
    Get-ChildItem -LiteralPath $pyside -Filter $pattern -File -ErrorAction SilentlyContinue |
        ForEach-Object { Remove-Item -LiteralPath $_.FullName -Force }
}
$translations = Join-Path $pyside 'translations'
if (Test-Path -LiteralPath $translations) {
    Get-ChildItem -LiteralPath $translations -File | Where-Object { $_.Name -notmatch 'zh_CN|zh_TW' } |
        ForEach-Object { Remove-Item -LiteralPath $_.FullName -Force }
}
# Keep OpenSSL / hashlib / unicodedata payloads: the optional HTTPS step-summary
# fallback (ORCA_STEP_SUMMARY=1) needs urllib + ssl + hashlib at runtime.
# Remove now-empty plugin / translation folders.
foreach ($dir in @(
    (Join-Path $pyside 'plugins\imageformats'),
    (Join-Path $pyside 'plugins\iconengines'),
    (Join-Path $pyside 'plugins\platforminputcontexts')
)) {
    if ((Test-Path -LiteralPath $dir) -and -not (Get-ChildItem -LiteralPath $dir -Force)) {
        Remove-Item -LiteralPath $dir -Force
    }
}

Write-Host '[4/6] Generating portable .bat launchers and 使用说明.txt...'
$enableBat = @'
@echo off
setlocal
chcp 65001 >nul
set "TRAY_DIR=%~dp0"
set "QUIET=0"
if /i "%~1"=="/quiet" set "QUIET=1"
powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; $u={param($b)[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($b))}; try { $dir=$env:TRAY_DIR.TrimEnd([char]92); $name=& $u 'T3JjYeWunuaXtui/m+W6puaJmOebmC5leGU='; $exe=Join-Path $dir $name; if(-not (Test-Path -LiteralPath $exe -PathType Leaf)){ throw ((& $u '5pyq5om+5Yiw56iL5bqP5paH5Lu277ya') + $exe) }; $full=(Get-Item -LiteralPath $exe).FullName; $q=[char]34; $val=$q+$full+$q; $key='HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'; Set-ItemProperty -LiteralPath $key -Name 'OrcaProgressTray' -Value $val -Type String -ErrorAction Stop; $now=(Get-ItemPropertyValue -LiteralPath $key -Name 'OrcaProgressTray' -ErrorAction Stop); if($now -ne $val){ throw 'verify failed' }; Write-Host ((& $u '5bey5byA5ZCv5byA5py66Ieq5ZCv77ya') + $val) -ForegroundColor Green; exit 0 } catch { Write-Host ((& $u '5byA5ZCv5byA5py66Ieq5ZCv5aSx6LSl77ya') + $_.Exception.Message) -ForegroundColor Red; exit 1 }"
if errorlevel 1 (
  if "%QUIET%"=="0" pause
  exit /b 1
)
if "%QUIET%"=="0" pause
exit /b 0
'@
$disableBat = @'
@echo off
setlocal
chcp 65001 >nul
set "QUIET=0"
if /i "%~1"=="/quiet" set "QUIET=1"
powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; $u={param($b)[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($b))}; $key='HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'; try { if(Test-Path -LiteralPath $key){ Remove-ItemProperty -LiteralPath $key -Name 'OrcaProgressTray' -ErrorAction SilentlyContinue }; $p=Get-ItemProperty -LiteralPath $key -Name 'OrcaProgressTray' -ErrorAction SilentlyContinue; if($null -ne $p){ throw 'verify failed' }; Write-Host (& $u '5bey5Y+W5raI5byA5py66Ieq5ZCv44CC') -ForegroundColor Green; exit 0 } catch { Write-Host ((& $u '5Y+W5raI5byA5py66Ieq5ZCv5aSx6LSl77ya') + $_.Exception.Message) -ForegroundColor Red; exit 1 }"
if errorlevel 1 (
  if "%QUIET%"=="0" pause
  exit /b 1
)
if "%QUIET%"=="0" pause
exit /b 0
'@
$guide = @'
Orca 实时进度托盘 v1.5 · Win64 绿色便携版 使用说明
====================================================

一、快速上手
1. 解压到任意固定目录（无需安装 Python、无需管理员权限）。
2. 双击 "Orca实时进度托盘.exe" 启动，程序将直接常驻右下角系统托盘并显示极简悬浮进度窗（无黑色控制台窗口）。
3. 如需开机自动启动，可双击 "开启开机自启.bat"（写入当前用户注册表启动项，无需管理员权限）；不需要时双击 "取消开机自启.bat"。
4. 移动程序目录后，请重新运行一次 "开启开机自启.bat"，即可将启动项更新为新路径。

二、界面与右键菜单
- 左键单击托盘图标：显示 / 隐藏悬浮进度窗。
- 右键单击托盘图标：显示/隐藏悬浮窗 / 窗口置顶 / 立即刷新 / 卡顿自动探活 / 步骤摘要兜底 / 开机自启 / 打开项目日志 / 退出。
- 悬浮窗右上角：立即刷新、置顶图钉、隐藏到托盘；拖动顶部栏可移动窗口并自动记住位置。

三、0 Token 原理与 v1.5 能力
- 纯本地只读刷新 Orca 数据库、progress/*.json 与 Bot 注册表：活跃任务约每 3 秒刷新，空闲自动退避到约 9 秒；数据文件未变化时跳过解析，真实任务存在时至少每 15 秒强制复查一次，确保卡顿/失联/过期清理按时触发，平时 0 AI Token 消耗。
- 动态发现新建 Bot 与后台命令会话（live_work），无需重启托盘即可出现任务卡片；支持单轮独立计时、返工轮次、验收核查态与历史耗时画像，诚实展示实测进度、已用时间与同类耗时参考，不伪造百分比或剩余时间。
- v1.5 当前步骤提取与卡顿提示：从会话日志解析正在执行的工具/命令/模型状态；静默 150 秒提示偏慢、300 秒标记卡住（模型等待 180 秒，长命令白名单阈值放宽 3 倍）。

四、卡顿探活与步骤摘要兜底
- 仅当真实运行中的任务静默超过 10 分钟时才会触发轻量探活；默认开启，可在托盘右键随时关闭。探活前先做 0-Token 本地只读复核；内置 15 分钟冷却、最多 2 次上限与 15 分钟后防失联标红；任务恢复活动后自动重置。
- 步骤摘要兜底默认关闭（0 消耗）：如需启用，需同时设置环境变量 ORCA_STEP_SUMMARY=1 并在右键菜单勾选「步骤摘要兜底」。仅在步骤已卡住且本地信息难以理解时按需调用（单任务 10 分钟、全局 2 分钟冷却、每小时最多 6 次），只说明在做什么/卡在哪，绝不用于百分比或剩余时间。绿色版保留内置 HTTPS 调用能力。

五、隐私与安全
- 纯本地只读运行，不上传任何数据，不修改 Orca 数据库；仅在你主动开启步骤摘要兜底并满足全部条件时才发起网络摘要请求。
- 运行日志与本地配置只保存在 %LOCALAPPDATA%\orca-progress-tray\。

六、卸载方式
1. 先退出托盘（右键菜单「退出」），并运行 "取消开机自启.bat"（或在托盘右键取消勾选「开机自启」）。
2. 直接删除本文件夹即可。
3. 如需清空本地配置与日志，可一并删除 %LOCALAPPDATA%\orca-progress-tray\。
'@
Write-TextFile -Path (Join-Path $pkgDir '开启开机自启.bat') -Text $enableBat -Bom $false
Write-TextFile -Path (Join-Path $pkgDir '取消开机自启.bat') -Text $disableBat -Bom $false
Write-TextFile -Path (Join-Path $pkgDir '使用说明.txt') -Text $guide -Bom $true

Write-Host '[5/6] Scanning package folder for private data / forbidden artifacts...'
& $python (Join-Path $root 'scripts\verify_release.py') $pkgDir
if ($LASTEXITCODE -ne 0) { throw 'Package folder failed safety scan.' }

Write-Host '[6/6] Creating ZIP archive...'
& $python -c @'
import sys, zipfile
from pathlib import Path
src = Path(sys.argv[1]).resolve()
out = Path(sys.argv[2]).resolve()
out.parent.mkdir(parents=True, exist_ok=True)
if out.exists():
    out.unlink()
with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
    for path in sorted(src.rglob('*')):
        if path.is_file():
            arc = (src.name + '/' + path.relative_to(src).as_posix())
            zf.write(path, arc)
print('zip=' + str(out) + ' size=' + str(out.stat().st_size))
'@ $pkgDir $zipPath
if ($LASTEXITCODE -ne 0) { throw 'ZIP creation failed.' }

if (-not $SkipScan) {
    Write-Host '[scan] Verifying final ZIP...'
    & $python (Join-Path $root 'scripts\verify_release.py') $zipPath
    if ($LASTEXITCODE -ne 0) { throw 'Final ZIP failed safety scan.' }
}

$hash = (Get-FileHash -LiteralPath $zipPath -Algorithm SHA256).Hash.ToLowerInvariant()
$size = (Get-Item -LiteralPath $zipPath).Length
Write-Host ("Release ready: {0} ({1:N2} MB / {2} bytes) SHA256={3}" -f $zipPath, ($size / 1MB), $size, $hash)
exit 0
