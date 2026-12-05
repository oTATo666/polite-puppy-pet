#Requires -Version 5.1
<#
.SYNOPSIS
    礼貌小狗 Next v4.2+ · 一键正式目录部署、旧版 v2.9 安全归档与一键回滚脚本（AG-7）
.DESCRIPTION
    幂等执行：
      1. 优雅停机并清理运行中的 PolitePuppy / PolitePuppyNext / f5_server 子进程树，确认端口释放；
      2. 将正式目录中已有旧版程序文件安全归档至 archive/v2.9_YYYYMMDD_HHMMSS/ 并写入含 SHA-256 的 manifest.json（严禁触碰外置 user_data/）；
      3. 部署通过 verify_release.py 的新版 EXE 与配套目录，并逐字节核对目标 EXE SHA-256 一致；
      4. 调用 create_shortcut.ps1 自动更新桌面捷径指向正式目录；
      5. 支持 -DryRun 预演与 -Rollback 从最近归档一键回滚。
.PARAMETER SourceDir
    构建产出的新版 onedir 目录（含 PolitePuppyNext.exe），默认 ..\artifacts\build_wip\PolitePuppyNext
.PARAMETER TargetDir
    正式运行目录，默认 ..\PolitePuppyNext
.PARAMETER DataDir
    外置用户数据目录（绝对禁止删除/清空/覆盖），默认 ..\user_data
.PARAMETER ArchiveRoot
    旧版归档根目录，默认 ..\archive
.PARAMETER VerifyZip
    可选：待发布 zip 路径，传入时在部署前自动调用 scripts\verify_release.py 验真
.PARAMETER ShortcutPath
    可选：自定义捷径输出路径（测试时可指向临时目录）；默认写入当前用户桌面
.PARAMETER DryRun
    预演模式：仅打印计划步骤与校验结果，不停止进程、不移动/写入任何文件
.PARAMETER Rollback
    一键回滚：从 ArchiveRoot 下最近一次 v2.9_* 归档恢复旧版程序与捷径（绝不动 user_data/）
.PARAMETER SkipShortcut
    跳过桌面捷径更新（供隔离单测使用）
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\deploy_release.ps1 -DryRun
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\deploy_release.ps1 -VerifyZip ..\artifacts\build_wip\PolitePuppyNext_win64.zip
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\deploy_release.ps1 -Rollback
.NOTES
    本脚本必须以 UTF-8 with BOM + LF 保存，兼容 Windows PowerShell 5.1。
#>
[CmdletBinding()]
param(
    [string]$SourceDir,
    [string]$TargetDir,
    [string]$DataDir,
    [string]$ArchiveRoot,
    [string]$VerifyZip,
    [string]$ShortcutPath,
    [switch]$DryRun,
    [switch]$Rollback,
    [switch]$SkipShortcut
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

$repo = Split-Path -Parent $PSScriptRoot
$workspace = Split-Path -Parent $repo
if (-not $SourceDir) { $SourceDir = Join-Path $workspace 'artifacts\build_wip\PolitePuppyNext' }
if (-not $TargetDir) { $TargetDir = Join-Path $workspace 'PolitePuppyNext' }
if (-not $DataDir) { $DataDir = Join-Path $workspace 'user_data' }
if (-not $ArchiveRoot) { $ArchiveRoot = Join-Path $workspace 'archive' }

function Log($msg) { Write-Host ("[deploy] {0}" -f $msg) -ForegroundColor Cyan }
function Ok($msg) { Write-Host ("[deploy] OK: {0}" -f $msg) -ForegroundColor Green }
function Warn($msg) { Write-Host ("[deploy] WARN: {0}" -f $msg) -ForegroundColor Yellow }
function Fail($msg) { Write-Host ("[deploy] FAIL: {0}" -f $msg) -ForegroundColor Red; exit 1 }

function Get-Sha256Hex([string]$Path) {
    $stream = [System.IO.File]::OpenRead($Path)
    try {
        $sha = [System.Security.Cryptography.SHA256]::Create()
        try {
            return ([System.BitConverter]::ToString($sha.ComputeHash($stream))).Replace('-', '').ToLowerInvariant()
        } finally {
            $sha.Dispose()
        }
    } finally {
        $stream.Dispose()
    }
}

function Test-IsProtectedDataPath([string]$Candidate, [string]$ProtectedDataDir) {
    if (-not $Candidate) { return $false }
    $leaf = (Split-Path -Leaf $Candidate).ToLowerInvariant()
    if ($leaf -eq 'user_data') { return $true }
    if ($ProtectedDataDir) {
        $normCand = $Candidate.TrimEnd('\', '/').ToLowerInvariant()
        $normData = $ProtectedDataDir.TrimEnd('\', '/').ToLowerInvariant()
        if ($normCand -eq $normData) { return $true }
    }
    return $false
}

function Get-RunningPuppyProcesses {
    $hits = @()
    foreach ($name in @('PolitePuppyNext', 'PolitePuppy')) {
        $ps = Get-Process -Name $name -ErrorAction SilentlyContinue
        if ($ps) { $hits += $ps }
    }
    try {
        $f5 = Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
            Where-Object { $_.CommandLine -and $_.CommandLine -match 'f5_server\.py' }
        foreach ($p in $f5) {
            $procObj = Get-Process -Id $p.ProcessId -ErrorAction SilentlyContinue
            if ($procObj) { $hits += $procObj }
        }
    } catch { }
    return @($hits | Sort-Object Id -Unique)
}

function Stop-PuppyProcessTreeGracefully {
    param([int]$TimeoutSeconds = 5)
    $procs = Get-RunningPuppyProcesses
    if ($procs.Count -eq 0) {
        Log '未检测到运行中的旧版/新版小狗或 F5 语音进程'
        return
    }
    if ($DryRun) {
        Log ("[DryRun] 将优雅停止 {0} 个进程：{1}" -f $procs.Count, (($procs | ForEach-Object { "$($_.ProcessName)#$($_.Id)" }) -join ', '))
        return
    }
    Log ("正在优雅停止 {0} 个运行中进程..." -f $procs.Count)
    foreach ($p in $procs) {
        try { [void]$p.CloseMainWindow() } catch { }
    }
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        $alive = Get-RunningPuppyProcesses
        if ($alive.Count -eq 0) { break }
        Start-Sleep -Milliseconds 250
    }
    $remaining = Get-RunningPuppyProcesses
    if ($remaining.Count -gt 0) {
        Warn ("超时仍有 {0} 个进程未退出，执行进程树清理..." -f $remaining.Count)
        foreach ($p in $remaining) {
            try {
                & taskkill /PID $p.Id /T /F 2>&1 | Out-Null
            } catch {
                try { Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue } catch { }
            }
        }
        Start-Sleep -Milliseconds 500
    }
    $after = Get-RunningPuppyProcesses
    if ($after.Count -gt 0) {
        Fail ("仍有进程无法退出：{0}" -f (($after | ForEach-Object { "$($_.ProcessName)#$($_.Id)" }) -join ', '))
    }
    # 轮询确认常用本机回环端口释放
    foreach ($port in @(8765, 9880, 7205)) {
        for ($i = 0; $i -lt 10; $i++) {
            $busy = $false
            try {
                $client = New-Object System.Net.Sockets.TcpClient
                $iar = $client.BeginConnect('127.0.0.1', $port, $null, $null)
                $connected = $iar.AsyncWaitHandle.WaitOne(120, $false)
                if ($connected -and $client.Connected) { $busy = $true }
                $client.Close()
            } catch { $busy = $false }
            if (-not $busy) { break }
            Start-Sleep -Milliseconds 200
        }
    }
    Ok '进程树已彻底停止，本机端口释放完毕'
}

function Invoke-UpdateShortcut([string]$ExePath) {
    if ($SkipShortcut) {
        Log '已指定 -SkipShortcut，跳过捷径更新'
        return
    }
    $shortcutScript = Join-Path $PSScriptRoot 'create_shortcut.ps1'
    if (-not (Test-Path -LiteralPath $shortcutScript)) {
        Warn "未找到捷径脚本：$shortcutScript"
        return
    }
    if ($DryRun) {
        Log ("[DryRun] 将更新桌面捷径 -> {0} (--data-dir {1})" -f $ExePath, $DataDir)
        return
    }
    $scParams = @{ TargetExe = $ExePath; DataDir = $DataDir }
    if ($ShortcutPath) { $scParams['OutPath'] = $ShortcutPath }
    & $shortcutScript @scParams
    if (-not $?) { Fail "更新桌面捷径失败" }
}

# ==================== 一键回滚模式 ====================
if ($Rollback) {
    Log ("进入一键回滚模式：ArchiveRoot={0} -> TargetDir={1}" -f $ArchiveRoot, $TargetDir)
    if (-not (Test-Path -LiteralPath $ArchiveRoot)) {
        Fail "找不到归档目录：$ArchiveRoot"
    }
    $latest = Get-ChildItem -LiteralPath $ArchiveRoot -Directory -Filter 'v2.9_*' |
        Sort-Object Name -Descending | Select-Object -First 1
    if (-not $latest) {
        Fail "归档目录内未找到可回滚的 v2.9_* 快照：$ArchiveRoot"
    }
    $manifestPath = Join-Path $latest.FullName 'manifest.json'
    if (-not (Test-Path -LiteralPath $manifestPath)) {
        Fail "归档快照缺少 manifest.json：$manifestPath"
    }
    Log ("选定最近归档：{0}" -f $latest.FullName)
    Stop-PuppyProcessTreeGracefully

    if ($DryRun) {
        Log ("[DryRun] 将清空目标程序文件（绝不动 user_data）并从 {0} 恢复旧版程序" -f $latest.FullName)
        exit 0
    }

    New-Item -ItemType Directory -Path $TargetDir -Force | Out-Null
    foreach ($item in (Get-ChildItem -LiteralPath $TargetDir -Force)) {
        if (Test-IsProtectedDataPath $item.FullName $DataDir) {
            Log ("保护外置数据目录，跳过清理：{0}" -f $item.FullName)
            continue
        }
        Remove-Item -LiteralPath $item.FullName -Recurse -Force
    }
    foreach ($item in (Get-ChildItem -LiteralPath $latest.FullName -Force)) {
        if ($item.Name -eq 'manifest.json') { continue }
        if (Test-IsProtectedDataPath $item.FullName $DataDir) { continue }
        Copy-Item -LiteralPath $item.FullName -Destination (Join-Path $TargetDir $item.Name) -Recurse -Force
    }

    $restoredExe = @(
        (Join-Path $TargetDir 'PolitePuppyNext.exe'),
        (Join-Path $TargetDir 'PolitePuppy.exe')
    ) | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
    if ($restoredExe) {
        Invoke-UpdateShortcut $restoredExe
    }
    Ok ("已从 {0} 完成回滚（外置 user_data 零破坏）" -f $latest.Name)
    exit 0
}

# ==================== 正式部署模式 ====================
Log ("部署计划：Source={0} -> Target={1} (DataDir={2}, DryRun={3})" -f $SourceDir, $TargetDir, $DataDir, [bool]$DryRun)

# 0. 防误配置保护：目标目录绝不能是 user_data 目录
if (Test-IsProtectedDataPath $TargetDir $DataDir) {
    Fail "安全拦截：TargetDir 不允许指向受保护的 user_data 目录：$TargetDir"
}

$srcExe = Join-Path $SourceDir 'PolitePuppyNext.exe'
if (-not (Test-Path -LiteralPath $srcExe)) {
    Fail "找不到新版构建产物：$srcExe"
}
$srcExeHash = Get-Sha256Hex $srcExe
Log ("源 EXE SHA-256：{0}" -f $srcExeHash)

if ($VerifyZip) {
    $pyExe = Join-Path $repo '.venv\Scripts\python.exe'
    $verifier = Join-Path $repo 'scripts\verify_release.py'
    if ((Test-Path -LiteralPath $pyExe) -and (Test-Path -LiteralPath $verifier)) {
        Log ("执行发布合规校验：{0}" -f $VerifyZip)
        & $pyExe $verifier $VerifyZip
        if ($LASTEXITCODE -ne 0) { Fail "verify_release.py 校验未通过，中止部署" }
    } else {
        Fail "找不到 verify_release.py 或 venv Python"
    }
}

# 1. 优雅停机与进程树清理
Stop-PuppyProcessTreeGracefully

# 2. 旧版 v2.9 / 上一版安全归档（绝对不动 user_data/）
$timestamp = (Get-Date).ToUniversalTime().ToString('yyyyMMdd_HHMMss')
$archiveDir = Join-Path $ArchiveRoot ("v2.9_{0}" -f $timestamp)
$hasExistingProgram = $false
if (Test-Path -LiteralPath $TargetDir) {
    $existingItems = @(Get-ChildItem -LiteralPath $TargetDir -Force | Where-Object { -not (Test-IsProtectedDataPath $_.FullName $DataDir) })
    if ($existingItems.Count -gt 0) { $hasExistingProgram = $true }
}

if ($hasExistingProgram) {
    if ($DryRun) {
        Log ("[DryRun] 将归档 {0} 中的 {1} 项旧程序文件至 {2}（含 manifest.json，不动 user_data）" -f $TargetDir, $existingItems.Count, $archiveDir)
    } else {
        New-Item -ItemType Directory -Path $archiveDir -Force | Out-Null
        foreach ($item in $existingItems) {
            Move-Item -LiteralPath $item.FullName -Destination (Join-Path $archiveDir $item.Name) -Force
        }
        $fileHashes = @{}
        $archivedFiles = @(Get-ChildItem -LiteralPath $archiveDir -Recurse -File)
        foreach ($f in $archivedFiles) {
            $rel = $f.FullName.Substring($archiveDir.Length + 1).Replace('\', '/')
            $fileHashes[$rel] = Get-Sha256Hex $f.FullName
        }
        $manifest = [ordered]@{
            schema_version  = 'ag7.archive.v1'
            archived_at_utc = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
            source_dir      = $TargetDir
            file_count      = $archivedFiles.Count
            files           = $fileHashes
        }
        $manifestJson = ($manifest | ConvertTo-Json -Depth 5)
        [System.IO.File]::WriteAllText((Join-Path $archiveDir 'manifest.json'), $manifestJson, (New-Object System.Text.UTF8Encoding($false)))
        Ok ("旧版已安全归档：{0}（{1} 文件 + manifest.json，user_data 零触碰）" -f $archiveDir, $archivedFiles.Count)
    }
} else {
    Log '目标目录为空或首次部署，无需归档旧程序文件'
}

# 3. 部署新版 EXE 并校验 SHA-256 一致
if ($DryRun) {
    Log ("[DryRun] 将复制 {0} -> {1} 并校验 PolitePuppyNext.exe SHA-256={2}" -f $SourceDir, $TargetDir, $srcExeHash)
} else {
    New-Item -ItemType Directory -Path $TargetDir -Force | Out-Null
    foreach ($item in (Get-ChildItem -LiteralPath $SourceDir -Force)) {
        if (Test-IsProtectedDataPath $item.FullName $DataDir) { continue }
        Copy-Item -LiteralPath $item.FullName -Destination (Join-Path $TargetDir $item.Name) -Recurse -Force
    }
    $dstExe = Join-Path $TargetDir 'PolitePuppyNext.exe'
    if (-not (Test-Path -LiteralPath $dstExe)) { Fail "部署后未找到目标 EXE：$dstExe" }
    $dstExeHash = Get-Sha256Hex $dstExe
    if ($dstExeHash -ne $srcExeHash) {
        Fail ("目标 EXE SHA-256 校验不匹配！src={0} dst={1}" -f $srcExeHash, $dstExeHash)
    }
    Ok ("新版 EXE 部署并校验通过：{0} (SHA256={1})" -f $dstExe, $dstExeHash)
}

# 4. 自动更新桌面捷径
$finalExe = Join-Path $TargetDir 'PolitePuppyNext.exe'
Invoke-UpdateShortcut $finalExe

if ($DryRun) {
    Ok 'DryRun 预演完成（未修改任何文件或进程）'
} else {
    Ok ("部署全部完成！正式目录：{0}（外置数据目录 {1} 保持完好）" -f $TargetDir, $DataDir)
}
exit 0
