#Requires -Version 5.1
<#
.SYNOPSIS
    礼貌小狗 Next · 打包（PyInstaller onedir）+ 发布自验
.DESCRIPTION
    生成 onedir 发布目录 → 压缩为 zip → 写入 SHA256SUMS.txt → 调 verify_release.py 自验。
    **绝不打包**：user_data、songs、voices、模型权重、.venv、__pycache__（计划书 M6 DoD）。
.PARAMETER OutDir
    产物输出目录，默认 <仓库>\dist\release
.PARAMETER CheckOnly
    只打印将要执行的命令与环境检查结果，不真正打包。
.PARAMETER PythonExe
    用于构建的解释器，默认 <仓库>\.venv\Scripts\python.exe
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\build_exe.ps1 -CheckOnly
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\build_exe.ps1
.NOTES
    本脚本必须以 UTF-8 with BOM 保存（PS 5.1 读无 BOM 的 UTF-8 会按 ANSI 解析）。
    构建会安装 PyInstaller —— **观察期内（连续 7 夜判定前）不要执行**，仅可 -CheckOnly。
#>
[CmdletBinding()]
param(
    [string]$OutDir,
    [string]$PythonExe,
    [switch]$CheckOnly
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
if (-not $OutDir) { $OutDir = Join-Path $repo 'dist\release' }
if (-not $PythonExe) { $PythonExe = Join-Path $repo '.venv\Scripts\python.exe' }

function Step($msg) { Write-Host "[build] $msg" -ForegroundColor Cyan }
function Fail($msg) { Write-Host "[build] 失败：$msg" -ForegroundColor Red; exit 1 }

# ---------- 1. 环境检查 ----------
if (-not (Test-Path $PythonExe)) { Fail "找不到解释器：$PythonExe" }
Step "解释器：$PythonExe"

$ver = & $PythonExe -c "import sys; print('.'.join(map(str, sys.version_info[:3])))"
Step "Python 版本：$ver"

# native 命令写 stderr 时，$ErrorActionPreference='Stop' 会直接中止；探活期间临时放宽
$prevEap = $ErrorActionPreference
$ErrorActionPreference = 'Continue'
$pyi = (& $PythonExe -m PyInstaller --version 2>&1 | Out-String).Trim()
$pyiCode = $LASTEXITCODE
$ErrorActionPreference = $prevEap
$hasPyi = ($pyiCode -eq 0)
if ($hasPyi) { Step "PyInstaller：$pyi" } else { Write-Host "[build] 未安装 PyInstaller" -ForegroundColor Yellow }

$exclude = @('user_data', 'songs', 'voices', 'models', '.venv', '__pycache__')
Step ("禁运目录：" + ($exclude -join ', '))

if ($CheckOnly) {
    Step '检查完成（-CheckOnly，未执行打包）'
    Step "正式打包命令：pyinstaller --noconfirm --clean --onedir --name PolitePuppyNext --paths . app\main.py"
    if (-not $hasPyi) { Write-Host "[build] 正式打包前需先执行：`"$PythonExe`" -m pip install pyinstaller" -ForegroundColor Yellow }
    exit 0
}

if (-not $hasPyi) { Fail "未安装 PyInstaller。请先执行：`"$PythonExe`" -m pip install pyinstaller" }

# ---------- 2. 打包 ----------
Push-Location $repo
try {
    Step '开始 PyInstaller 构建（onedir）'
    & $PythonExe -m PyInstaller --noconfirm --clean --onedir --name PolitePuppyNext --paths . app\main.py
    if ($LASTEXITCODE -ne 0) { Fail "PyInstaller 退出码 $LASTEXITCODE" }
} finally { Pop-Location }

$distDir = Join-Path $repo 'dist\PolitePuppyNext'
if (-not (Test-Path $distDir)) { Fail "未生成产物目录：$distDir" }

# ---------- 3. 打包后剥离禁运内容（双保险） ----------
foreach ($name in $exclude) {
    Get-ChildItem -Path $distDir -Recurse -Directory -Filter $name -ErrorAction SilentlyContinue |
        ForEach-Object { Step "剥离 $($_.FullName)"; Remove-Item -LiteralPath $_.FullName -Recurse -Force }
}

# ---------- 4. 压缩 + 校验清单 ----------
New-Item -ItemType Directory -Path $OutDir -Force | Out-Null
$zip = Join-Path $OutDir 'PolitePuppyNext_win64.zip'
if (Test-Path $zip) { Remove-Item $zip -Force }
Step "压缩到 $zip"
Compress-Archive -Path (Join-Path $distDir '*') -DestinationPath $zip -CompressionLevel Optimal

$sums = Join-Path $OutDir 'SHA256SUMS.txt'
$lines = Get-ChildItem $distDir -Recurse -File | ForEach-Object {
    $rel = $_.FullName.Substring($distDir.Length + 1).Replace('\', '/')
    $h = (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash.ToLower()
    "$h  $rel"
}
$lines | Set-Content -LiteralPath $sums -Encoding UTF8
Step "校验清单：$sums（$($lines.Count) 项）"

# ---------- 5. 自验 ----------
$verifier = Join-Path $repo 'scripts\verify_release.py'
if (Test-Path $verifier) {
    Step '运行发布自验'
    & $PythonExe $verifier $zip
    if ($LASTEXITCODE -ne 0) { Fail '发布自验未通过' }
} else {
    Write-Host "[build] 未找到 verify_release.py，跳过自验" -ForegroundColor Yellow
}

Step "完成：$zip"
