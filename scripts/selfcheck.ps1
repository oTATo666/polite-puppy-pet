#Requires -Version 5.1
<#
.SYNOPSIS
    礼貌小狗 Next · 一键自检（解压后即可运行，无需先装依赖）
.DESCRIPTION
    依次检查：Python 可用性 → --version → --check-config → --nightly --dry-run →
    皮肤包完整性 → 冻结文件哈希 →（可选）pytest 全量。
    全部在临时数据目录内进行，不写正式 user_data，不注册任何计划任务。
.PARAMETER RepoPath
    程序目录（含 app\main.py）。默认自动识别：脚本同级 ..\01_程序，或仓库根 ..\。
.PARAMETER WithTests
    额外跑 pytest 全量（需要环境里已装 pytest；.venv 存在时会自动用它）。
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File 05_安装与说明\selfcheck.ps1
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\selfcheck.ps1 -WithTests
.NOTES
    本脚本必须以 UTF-8 with BOM 保存。PS 5.1 读无 BOM 的 UTF-8 会按 ANSI 解析，
    中文注释会破坏字符串边界并报「字符串缺少终止符」。
#>
[CmdletBinding()]
param(
    [string]$RepoPath,
    [switch]$WithTests
)

$ErrorActionPreference = 'Stop'
$pyArgs = @()
$script:pass = 0
$script:fail = 0
$script:warn = 0

function Write-Line([string]$tag, [string]$text, [string]$color) {
    Write-Host ("[{0}] {1}" -f $tag, $text) -ForegroundColor $color
}
function Ok([string]$t)   { $script:pass++; Write-Line 'PASS' $t 'Green' }
function Bad([string]$t)  { $script:fail++; Write-Line 'FAIL' $t 'Red' }
function Warn([string]$t) { $script:warn++; Write-Line 'WARN' $t 'Yellow' }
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

# ---------- 0. 定位程序目录 ----------
if (-not $RepoPath) {
    $c1 = Join-Path $PSScriptRoot '..\01_程序'
    $c2 = Join-Path $PSScriptRoot '..'
    if (Test-Path (Join-Path $c1 'app\main.py')) { $RepoPath = $c1 }
    elseif (Test-Path (Join-Path $c2 'app\main.py')) { $RepoPath = $c2 }
    else { throw "找不到 app\main.py，请用 -RepoPath 指定程序目录" }
}
$RepoPath = (Resolve-Path -LiteralPath $RepoPath).Path
if (-not (Test-Path (Join-Path $RepoPath 'app\main.py'))) { throw "不是有效的程序目录：$RepoPath" }
Write-Host "程序目录：$RepoPath`n" -ForegroundColor Cyan

# ---------- 1. 找 Python ----------
$venvPy = Join-Path $RepoPath '.venv\Scripts\python.exe'
$pyExe = $null
if (Test-Path $venvPy) {
    $pyExe = $venvPy
    Ok "使用随包 venv：.venv\Scripts\python.exe"
} else {
    $cmd = Get-Command py -ErrorAction SilentlyContinue
    if ($cmd) { $pyExe = $cmd.Source; $pyArgs = @('-3') }
    else {
        $cmd = Get-Command python -ErrorAction SilentlyContinue
        if ($cmd) { $pyExe = $cmd.Source }
    }
    if (-not $pyExe) { Bad '未找到 Python（请安装 3.10+ 或先建 .venv）'; exit 1 }
    Warn "未使用 venv，回退系统 Python：$pyExe（缺少 keyring/winotify 时会自动降级）"
}

function Invoke-Main([string[]]$extra, [string]$dataDir) {
    $argv = @()
    if ($pyArgs) { $argv += $pyArgs }
    $argv += @('-m', 'app.main') + $extra
    $env:POLITE_PUPPY_DATA_DIR = $dataDir
    Push-Location $RepoPath
    try {
        $out = & $pyExe @argv 2>&1
        return @{ Code = $LASTEXITCODE; Text = ($out | Out-String).Trim() }
    } finally {
        Pop-Location
    }
}

$tmp = Join-Path $env:TEMP ("ppn_selfcheck_" + $PID)
New-Item -ItemType Directory -Path $tmp -Force | Out-Null

try {
    # ---------- 2. 版本 ----------
    $r = Invoke-Main @('--version') $tmp
    if ($r.Code -eq 0 -and $r.Text -match 'PolitePuppyNext') { Ok ("--version  " + $r.Text) }
    else { Bad ("--version 退出码 $($r.Code)：$($r.Text)") }

    # ---------- 3. 配置自检 ----------
    $r = Invoke-Main @('--check-config') $tmp
    if ($r.Code -eq 0 -and $r.Text -match 'schema_version=1') { Ok ("--check-config  " + ($r.Text -split "`n")[0]) }
    else { Bad ("--check-config 退出码 $($r.Code)：$($r.Text)") }

    # ---------- 4. 日报干跑 ----------
    $r = Invoke-Main @('--nightly', '--dry-run') $tmp
    if ($r.Code -eq 0 -and $r.Text -match 'dry-run\] OK') {
        Ok ("--nightly --dry-run  " + ($r.Text -split "`n")[0])
        $preview = Join-Path $tmp 'reports'
        if (Test-Path $preview) {
            $f = Get-ChildItem $preview -Filter '*_preview.md' | Select-Object -First 1
            if ($f) { Ok ("日报预览已生成：" + $f.Name + "  " + $f.Length + " B") }
            else { Bad '干跑成功但未找到预览文件' }
        }
    } else { Bad ("--nightly --dry-run 退出码 $($r.Code)：$($r.Text)") }

    # ---------- 5. 皮肤包 ----------
    $skinCandidates = @(
        (Join-Path $RepoPath '..\user_data\skins\chibi_desk_v4'),
        (Join-Path $RepoPath 'user_data\skins\chibi_desk_v4'),
        (Join-Path $RepoPath '..\04_素材\皮肤包_chibi_desk_v4'),
        (Join-Path $RepoPath '04_素材\皮肤包_chibi_desk_v4')
    )
    $pack = $null
    foreach ($cand in $skinCandidates) { if (Test-Path $cand) { $pack = $cand; break } }
    if (Test-Path $pack) {
        $webp = @(Get-ChildItem $pack -Filter '*.webp')
        if ($webp.Count -ge 3) { Ok ("皮肤包存在：$($webp.Count) 个 webp") }
        else { Warn "皮肤包 webp 数量偏少（$($webp.Count)）" }
    } else { Warn '未找到皮肤包 chibi_desk_v4（不影响核心功能）' }

    # ---------- 6. 冻结文件 ----------
    $safety = Join-Path $RepoPath 'puppy_agent\core\safety.py'
    if (Test-Path $safety) {
        $h = Get-Sha256Hex $safety
        if ($h -eq 'f0ab9feaa722dd1e7683cd6a3eec816a6ea57c98cf812443ab1cb12afa152e41') {
            Ok 'safety.py 冻结哈希一致'
        } else { Bad "safety.py 哈希不符：$h（红线：禁止改动）" }
    } else { Warn '未找到 puppy_agent\core\safety.py' }

    # ---------- 7. 可选：测试 ----------
    if ($WithTests) {
        Push-Location $RepoPath
        try {
            # 先探活：缺 pytest 时给 WARN 并正常汇总，不让原生命令异常穿透
            $probe = & $pyExe @($pyArgs + @('-m', 'pytest', '--version')) 2>&1
            if ($LASTEXITCODE -ne 0) {
                Warn ("未安装 pytest（" + (($probe | Out-String).Trim() -split "`n")[0] + "），已跳过测试")
            } else {
                $out = & $pyExe @($pyArgs + @('-m', 'pytest', '-q', 'tests/')) 2>&1
                $code = $LASTEXITCODE
                $tail = ($out | Select-Object -Last 1)
                if ($code -eq 0) { Ok ("pytest  " + $tail) } else { Bad ("pytest 退出码 $code：" + $tail) }
            }
        } catch {
            Warn ("pytest 执行异常：" + $_.Exception.Message)
        } finally { Pop-Location }
    } else {
        Warn '未跑 pytest（加 -WithTests 可跑；需要 pytest 已安装，.venv 内已有）'
    }
}
finally {
    Remove-Item Env:\POLITE_PUPPY_DATA_DIR -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
}

# ---------- 汇总 ----------
Write-Host ""
Write-Host ("结果：PASS {0} / WARN {1} / FAIL {2}" -f $script:pass, $script:warn, $script:fail) -ForegroundColor Cyan
if ($script:fail -gt 0) { exit 1 } else { exit 0 }
