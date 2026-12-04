#Requires -Version 5.1
<#
.SYNOPSIS
    礼貌小狗 Next · 一键创建桌面捷径（.lnk）
.DESCRIPTION
    使用 WScript.Shell 生成带原版多分辨率图标的「礼貌小狗 Next.lnk」，
    支持自定义 -TargetExe、-DataDir、-OutPath 与 -IconPath。
.PARAMETER TargetExe
    目标可执行文件 PolitePuppyNext.exe 路径；未传时自动探测常见试运行目录。
.PARAMETER DataDir
    可选显式数据目录（写入快捷方式参数 --data-dir "<path>"）。
.PARAMETER OutPath
    输出路径（目录或 .lnk 文件完整路径）；默认写入当前用户桌面。
.PARAMETER IconPath
    图标路径（.ico 或 .exe）；默认优先使用 repo\assets\icons\polite_puppy.ico。
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\create_shortcut.ps1
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\create_shortcut.ps1 -TargetExe ..\artifacts\build_wip\PolitePuppyNext\PolitePuppyNext.exe -DataDir D:\puppy\puppy桌宠\user_data
.NOTES
    本脚本必须以 UTF-8 with BOM + LF 保存，兼容 Windows PowerShell 5.1。
#>
[CmdletBinding()]
param(
    [string]$TargetExe,
    [string]$DataDir,
    [string]$OutPath,
    [string]$IconPath
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot

if (-not $TargetExe) {
    $candidates = @(
        (Join-Path $repo '..\artifacts\build_wip\PolitePuppyNext\PolitePuppyNext.exe'),
        (Join-Path $repo 'dist\release\PolitePuppyNext\PolitePuppyNext.exe')
    )
    foreach ($c in $candidates) {
        if (Test-Path -LiteralPath $c) { $TargetExe = $c; break }
    }
}
if (-not $TargetExe -or -not (Test-Path -LiteralPath $TargetExe)) {
    throw "找不到目标程序 PolitePuppyNext.exe：$TargetExe"
}
$resolvedExe = (Resolve-Path -LiteralPath $TargetExe).Path
$workDir = Split-Path -Parent $resolvedExe

if (-not $IconPath) {
    $defaultIco = Join-Path $repo 'assets\icons\polite_puppy.ico'
    if (Test-Path -LiteralPath $defaultIco) {
        $IconPath = (Resolve-Path -LiteralPath $defaultIco).Path
    } else {
        $IconPath = $resolvedExe
    }
} elseif (Test-Path -LiteralPath $IconPath) {
    $IconPath = (Resolve-Path -LiteralPath $IconPath).Path
}

if (-not $OutPath) {
    $desktop = [Environment]::GetFolderPath('Desktop')
    $lnkPath = Join-Path $desktop '礼貌小狗 Next.lnk'
} elseif ($OutPath.ToLower().EndsWith('.lnk')) {
    $lnkPath = $OutPath
} else {
    New-Item -ItemType Directory -Path $OutPath -Force | Out-Null
    $lnkPath = Join-Path $OutPath '礼貌小狗 Next.lnk'
}

$lnkDir = Split-Path -Parent $lnkPath
if ($lnkDir -and -not (Test-Path -LiteralPath $lnkDir)) {
    New-Item -ItemType Directory -Path $lnkDir -Force | Out-Null
}

$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($lnkPath)
$shortcut.TargetPath = $resolvedExe
$shortcut.WorkingDirectory = $workDir
if ($DataDir) {
    $shortcut.Arguments = ('--data-dir "' + $DataDir + '"')
} else {
    $shortcut.Arguments = ''
}
$shortcut.IconLocation = ($IconPath + ',0')
$shortcut.Description = '礼貌小狗 Next（离线独立桌面助手）'
$shortcut.Save()

Write-Host ("[shortcut] OK path={0} target={1} icon={2}" -f $lnkPath, $resolvedExe, $shortcut.IconLocation) -ForegroundColor Green
