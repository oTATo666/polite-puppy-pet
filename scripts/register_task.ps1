#Requires -Version 5.1
<#
.SYNOPSIS
    注册「礼貌小狗 Next」夜间日报计划任务（每日 23:30 + 登录补跑双触发）。
.DESCRIPTION
    程序自身绝不修改系统计划（禁 shell=True 自动改调度）；本脚本由用户手动运行。
    遵循施工方案 §4.1：Interactive 登录令牌（不存密码）、StartWhenAvailable（错过补跑）、
    电池允许启动且不因切换电池停止、IgnoreNew（不叠加实例）、15 分钟执行上限、禁用 WakeToRun。
.PARAMETER ExePath
    可执行文件路径。默认打包后的 PolitePuppyNext.exe；开发期可指向 .venv\Scripts\python.exe。
.PARAMETER Argument
    启动参数，默认 --nightly。开发期用 python 时建议 '-m app.main --nightly'。
.PARAMETER TaskName
    计划任务名称，默认 PolitePuppyNext_Nightly。
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\register_task.ps1
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\register_task.ps1 `
        -ExePath 'E:\ppn_workspace\repo\.venv\Scripts\python.exe' -Argument '-m app.main --nightly'
.NOTES
    本脚本必须以 UTF-8 with BOM 保存。Windows PowerShell 5.1 对无 BOM 的 UTF-8 按 ANSI 解析，
    会使中文注释乱码并报「字符串缺少终止符 / 意外的标记」——这是本脚本唯一的部署陷阱。
#>
[CmdletBinding()]
param(
    [string]$ExePath = (Join-Path $PSScriptRoot '..\PolitePuppyNext.exe'),
    [string]$Argument = '--nightly',
    [string]$TaskName = 'PolitePuppyNext_Nightly'
)

$ErrorActionPreference = 'Stop'

$resolvedExe = (Resolve-Path -LiteralPath $ExePath -ErrorAction SilentlyContinue)
if (-not $resolvedExe) {
    throw "找不到可执行文件：$ExePath。请先打包，或用 -ExePath 指向 .venv\Scripts\python.exe 并配 -Argument '-m app.main --nightly'。"
}
$exeFull = $resolvedExe.Path

# 工作目录：
#   打包 exe  -> exe 所在目录
#   开发期 python.exe（在 .venv\Scripts 下）-> 必须回溯到仓库根，否则 `python -m app.main` 找不到 app 包
$exeName = Split-Path -Leaf $exeFull
$workDir = Split-Path -Parent $exeFull
if ($exeName -ieq 'python.exe' -or $exeName -ieq 'pythonw.exe') {
    $repoRoot = Split-Path -Parent (Split-Path -Parent (Split-Path -Parent $exeFull))
    if (Test-Path (Join-Path $repoRoot 'app\main.py')) {
        $workDir = $repoRoot
    } else {
        throw "检测到 python.exe 但未能回溯到仓库根（缺 app\main.py）：$repoRoot。请改用 -ExePath 指向打包后的 exe。"
    }
}

$action = New-ScheduledTaskAction -Execute $exeFull -Argument $Argument -WorkingDirectory $workDir

$triggerDaily = New-ScheduledTaskTrigger -Daily -At '23:30'
$triggerLogon = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"

$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" `
    -LogonType Interactive -RunLevel Limited

$settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 15) `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries
$settings.WakeToRun = $false

Register-ScheduledTask -TaskName $TaskName `
    -Action $action `
    -Trigger @($triggerDaily, $triggerLogon) `
    -Principal $principal `
    -Settings $settings `
    -Description '礼貌小狗 Next 夜间日报：每日 23:30 生成并本地存档，登录时补跑；邮件可选。' `
    -Force | Out-Null

Write-Host "已注册计划任务：$TaskName"
Write-Host "  触发：每日 23:30 + 用户登录"
Write-Host "  执行：$exeFull $Argument"
Write-Host "  令牌：Interactive（仅登录时运行，不存储密码）"
Write-Host "  电池：允许启动 / 切换电池不停止；错过补跑；15 分钟上限；禁用唤醒。"
Write-Host "卸载请运行 scripts\unregister_task.ps1"