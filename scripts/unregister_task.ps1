#Requires -Version 5.1
<#
.SYNOPSIS
    卸载「礼貌小狗 Next」夜间日报计划任务。
.DESCRIPTION
    仅删除计划任务，不触碰 user_data 数据目录与凭据。由用户手动运行。
.PARAMETER TaskName
    计划任务名称，默认 PolitePuppyNext_Nightly。
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\unregister_task.ps1
#>
[CmdletBinding()]
param(
    [string]$TaskName = 'PolitePuppyNext_Nightly'
)

$ErrorActionPreference = 'Stop'

$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if (-not $task) {
    Write-Host "计划任务不存在（无需卸载）：$TaskName"
    return
}

Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
Write-Host "已卸载计划任务：$TaskName（user_data 数据与凭据未改动）"