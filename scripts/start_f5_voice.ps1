#Requires -Version 5.1
<#
.SYNOPSIS
    礼貌小狗 Next · 按需启动本机 F5-TTS 实时克隆语音服务（仅绑 127.0.0.1）
.DESCRIPTION
    调用本机已有的 WorkBuddy\voice-clone-env（绝不修改/安装任何套件），
    启动 legacy_v29\tools\f5_server.py，加载外置 user_data\voices\ 下的小狗参考音 ref.wav。
.PARAMETER Port
    监听端口，默认 9880（严格仅绑定 127.0.0.1）。
.PARAMETER VoicesDir
    外置音色根目录，默认自动定位 ..\user_data\voices。
.PARAMETER PythonExe
    F5 克隆环境 Python 路径；默认按 F5_PYTHON > $HOME\WorkBuddy\voice-clone-env\Scripts\python.exe 探测。
.PARAMETER CheckOnly
    仅校验 Python 环境、f5_server.py 与外置 ref.wav 是否就绪，不拉起常驻进程。
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\start_f5_voice.ps1 -CheckOnly
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\start_f5_voice.ps1 -Port 9880
.NOTES
    本脚本必须以 UTF-8 with BOM + LF 保存，兼容 Windows PowerShell 5.1。
#>
[CmdletBinding()]
param(
    [int]$Port = 9880,
    [string]$VoicesDir,
    [string]$PythonExe,
    [switch]$CheckOnly
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot

if (-not $PythonExe) {
    if ($env:F5_PYTHON -and (Test-Path -LiteralPath $env:F5_PYTHON)) {
        $PythonExe = $env:F5_PYTHON
    } else {
        $cand = Join-Path $env:USERPROFILE 'WorkBuddy\voice-clone-env\Scripts\python.exe'
        if (Test-Path -LiteralPath $cand) { $PythonExe = $cand }
    }
}
if (-not $PythonExe -or -not (Test-Path -LiteralPath $PythonExe)) {
    throw "找不到 F5 克隆环境 Python（请设置 F5_PYTHON 或检查 WorkBuddy\voice-clone-env）"
}

$serverScript = Join-Path $repo 'legacy_v29\tools\f5_server.py'
if (-not (Test-Path -LiteralPath $serverScript)) {
    throw "找不到 F5 服务端脚本：$serverScript"
}

if (-not $VoicesDir) {
    $candV = Join-Path $repo '..\user_data\voices'
    if (Test-Path -LiteralPath $candV) {
        $VoicesDir = (Resolve-Path -LiteralPath $candV).Path
    } else {
        $VoicesDir = Join-Path $env:LOCALAPPDATA 'PolitePuppyNext\voices'
    }
}

$activeJson = Join-Path $VoicesDir 'active.json'
$refWav = Join-Path $VoicesDir 'profiles\小狗\ref.wav'
Write-Host ("[f5] Python : {0}" -f $PythonExe) -ForegroundColor Cyan
Write-Host ("[f5] Server : {0}" -f $serverScript) -ForegroundColor Cyan
Write-Host ("[f5] Voices : {0} (active.json={1}, ref.wav={2})" -f $VoicesDir, (Test-Path -LiteralPath $activeJson), (Test-Path -LiteralPath $refWav)) -ForegroundColor Cyan
Write-Host ("[f5] Listen : http://127.0.0.1:{0}" -f $Port) -ForegroundColor Cyan

if ($CheckOnly) {
    Write-Host "[f5] CheckOnly 通过（未拉起常驻进程）" -ForegroundColor Green
    exit 0
}

$env:PUPPY_VOICES_DIR = $VoicesDir
$env:VOICE_TTS_URL = ("http://127.0.0.1:{0}/v1/audio/speech" -f $Port)
& $PythonExe $serverScript --host 127.0.0.1 --port $Port --voices-dir $VoicesDir
exit $LASTEXITCODE
