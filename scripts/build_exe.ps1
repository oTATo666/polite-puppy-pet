#Requires -Version 5.1
<#
.SYNOPSIS
    礼貌小狗 Next · 打包（PyInstaller onedir）+ 发布自验
.DESCRIPTION
    生成 onedir 发布目录 → 剥离禁运内容 → 写入根目录 SHA256SUMS.txt → 压缩为 zip → 调 verify_release.py 自验。
    **绝不打包**：user_data、songs、voices、模型权重、.venv、__pycache__、*.wav/*.mp3（计划书 M6 DoD）。
.PARAMETER OutDir
    产物输出目录，默认 <仓库>\dist\release
.PARAMETER CheckOnly
    只打印将要执行的命令与环境检查结果，不真正打包。
.PARAMETER PythonExe
    用于构建的解释器，默认 <仓库>\.venv\Scripts\python.exe
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\build_exe.ps1 -CheckOnly
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\build_exe.ps1 -OutDir ..\artifacts\build_wip
.NOTES
    本脚本必须以 UTF-8 with BOM + LF 保存（PS 5.1 读无 BOM 的 UTF-8 会按 ANSI 解析）。
    12-07 满 7 夜观察期前仅作本地试运行打包，正式对外发布需观察期判定通过。
#>
[CmdletBinding()]
param(
    [string]$OutDir,
    [string]$PythonExe,
    [switch]$CheckOnly
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$repo = Split-Path -Parent $PSScriptRoot
if (-not $OutDir) { $OutDir = Join-Path $repo 'dist\release' }
if (-not [System.IO.Path]::IsPathRooted($OutDir)) {
    $OutDir = [System.IO.Path]::GetFullPath((Join-Path (Get-Location).Path $OutDir))
}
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

$excludeDirs = @('user_data', 'songs', 'voices', 'models', 'model', '.venv', '__pycache__')
$excludeExts = @('*.wav', '*.mp3', '*.flac', '*.ogg', '*.onnx', '*.pth', '*.pt', '*.safetensors', '*.pyc')
Step ("禁运目录：" + ($excludeDirs -join ', '))
Step ("禁运后缀：" + ($excludeExts -join ', '))

$iconFile = Join-Path $repo 'assets\icons\polite_puppy.ico'
if (-not (Test-Path $iconFile)) { Fail "找不到应用图标：$iconFile" }
$versionFile = Join-Path $repo 'assets\version_info.txt'
if (-not (Test-Path $versionFile)) { Fail "找不到 PE 版本信息文件：$versionFile" }

$pyiArgs = @(
    '-m', 'PyInstaller',
    '--noconfirm', '--clean', '--onedir', '--windowed', '--noupx',
    '--name', 'PolitePuppyNext',
    '--icon', $iconFile,
    '--version-file', $versionFile,
    '--paths', '.',
    '--collect-submodules', 'keyring.backends',
    '--collect-all', 'webview',
    '--collect-submodules', 'pystray',
    '--collect-submodules', 'imap_tools',
    '--collect-submodules', 'pptx',
    '--exclude-module', 'puppy_agent.plugins',
    '--add-data', ((Join-Path $repo 'app\pet_shell\ui') + ';app\pet_shell\ui'),
    '--add-data', ((Join-Path $repo 'app\pet_shell\defaults') + ';app\pet_shell\defaults'),
    '--add-data', ((Join-Path $repo 'app\pet_shell\bundled_skins') + ';app\pet_shell\bundled_skins'),
    '--add-data', ((Join-Path $repo 'assets\icons') + ';assets\icons'),
    '--add-data', ((Join-Path $repo 'app\core\migrations') + ';app\core\migrations'),
    '--add-data', ((Join-Path $repo 'app\assistant\verify_profiles') + ';app\assistant\verify_profiles'),
    '--add-data', ((Join-Path $repo 'legacy_v29') + ';legacy_v29'),
    '--add-data', ((Join-Path $repo 'addons') + ';addons'),
    '--add-data', ((Join-Path $repo 'puppy_agent') + ';puppy_agent'),
    (Join-Path $repo 'app\main.py')
)

if ($CheckOnly) {
    Step '检查完成（-CheckOnly，未执行打包）'
    Step ("正式打包命令：python " + ($pyiArgs -join ' '))
    if (-not $hasPyi) { Write-Host "[build] 正式打包前需先执行：`"$PythonExe`" -m pip install pyinstaller" -ForegroundColor Yellow }
    exit 0
}

if (-not $hasPyi) { Fail "未安装 PyInstaller。请先执行：`"$PythonExe`" -m pip install pyinstaller" }

# ---------- 2. 打包 ----------
$workDir = Join-Path $OutDir '_pyi_work'
$distRoot = Join-Path $OutDir '_pyi_dist'
New-Item -ItemType Directory -Path $OutDir -Force | Out-Null
if (Test-Path $workDir) { Remove-Item -LiteralPath $workDir -Recurse -Force }
if (Test-Path $distRoot) { Remove-Item -LiteralPath $distRoot -Recurse -Force }

Push-Location $repo
try {
    Step '开始 PyInstaller 构建（onedir，输出至外部目录不污染仓库）'
    $fullArgs = $pyiArgs + @('--distpath', $distRoot, '--workpath', $workDir, '--specpath', $workDir)
    & $PythonExe @fullArgs
    if ($LASTEXITCODE -ne 0) { Fail "PyInstaller 退出码 $LASTEXITCODE" }
} finally { Pop-Location }

$distDir = Join-Path $distRoot 'PolitePuppyNext'
if (-not (Test-Path $distDir)) { Fail "未生成产物目录：$distDir" }

# ---------- 3. 打包后双重剥离禁运内容（目录 + 后缀） ----------
foreach ($name in $excludeDirs) {
    Get-ChildItem -Path $distDir -Recurse -Directory -Filter $name -ErrorAction SilentlyContinue |
        ForEach-Object { Step "剥离禁运目录 $($_.FullName)"; Remove-Item -LiteralPath $_.FullName -Recurse -Force }
}
foreach ($pat in $excludeExts) {
    Get-ChildItem -Path $distDir -Recurse -File -Filter $pat -ErrorAction SilentlyContinue |
        ForEach-Object { Step "剥离禁运文件 $($_.FullName)"; Remove-Item -LiteralPath $_.FullName -Force }
}
Get-ChildItem -Path $distDir -Recurse -Directory -Filter '生成' -ErrorAction SilentlyContinue |
    Where-Object { $_.Parent.Name -eq 'legacy_v29' } |
    ForEach-Object { Step "剥离临时生成目录 $($_.FullName)"; Remove-Item -LiteralPath $_.FullName -Recurse -Force }

# ---------- 4. 生成根目录 SHA256SUMS.txt + 拷贝可双击试运行目录 + 压缩 ----------
$sumsInDist = Join-Path $distDir 'SHA256SUMS.txt'
if (Test-Path $sumsInDist) { Remove-Item -LiteralPath $sumsInDist -Force }
$lines = Get-ChildItem -LiteralPath $distDir -Recurse -File | ForEach-Object {
    $rel = $_.FullName.Substring($distDir.Length + 1).Replace('\', '/')
    $h = (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash.ToLower()
    "$h  $rel"
}
[System.IO.File]::WriteAllLines($sumsInDist, $lines, (New-Object System.Text.UTF8Encoding($false)))
$sumsOut = Join-Path $OutDir 'SHA256SUMS.txt'
Copy-Item -LiteralPath $sumsInDist -Destination $sumsOut -Force
Step "校验清单：$sumsOut（$($lines.Count) 项，已同步内置 zip 根目录）"

$trialDir = Join-Path $OutDir 'PolitePuppyNext'
if (Test-Path $trialDir) { Remove-Item -LiteralPath $trialDir -Recurse -Force }
Copy-Item -LiteralPath $distDir -Destination $trialDir -Recurse -Force
Step "本地试运行目录：$trialDir"

$zip = Join-Path $OutDir 'PolitePuppyNext_win64.zip'
if (Test-Path $zip) { Remove-Item -LiteralPath $zip -Force }
Step "压缩到 $zip"
Compress-Archive -Path (Join-Path $distDir '*') -DestinationPath $zip -CompressionLevel Optimal

# 清理中间 _pyi_work / _pyi_dist
Remove-Item -LiteralPath $workDir -Recurse -Force -ErrorAction SilentlyContinue
Remove-Item -LiteralPath $distRoot -Recurse -Force -ErrorAction SilentlyContinue

# ---------- 5. 发布自验 ----------
$verifier = Join-Path $repo 'scripts\verify_release.py'
if (Test-Path $verifier) {
    Step '运行发布自验'
    & $PythonExe $verifier $zip --require-assets
    if ($LASTEXITCODE -ne 0) { Fail '发布自验未通过' }
} else {
    Write-Host "[build] 未找到 verify_release.py，跳过自验" -ForegroundColor Yellow
}

Step "完成：$zip"
