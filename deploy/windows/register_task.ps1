<#
.SYNOPSIS
注册 collector-hub Windows 国内节点（win-cn）每日定时采集任务（支持错过定时后开机补跑）。

.DESCRIPTION
零硬编码设计：不覆写用户全局 PYTHONPATH，通过局部包装脚本 run_win_cn.ps1 注入运行环境并落盘日志。
#>
param(
    [Parameter(Mandatory = $false)]
    [string]$DeliverableRoot = $env:COLLECTOR_DELIVERABLE_ROOT,

    [Parameter(Mandatory = $false)]
    [string]$SyncTime = $(if ($env:COLLECTOR_SCHEDULE_TIME) { $env:COLLECTOR_SCHEDULE_TIME } else { "09:30" }),

    [Parameter(Mandatory = $false)]
    [string]$TaskName = "collector-hub-win-cn",

    [Parameter(Mandatory = $false)]
    [string]$PythonExe = "python"
)

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$RunnerScript = Join-Path $PSScriptRoot "run_win_cn.ps1"
if (-not (Test-Path $RunnerScript)) {
    throw "未找到运行包装脚本：$RunnerScript"
}

$ResolvedPy = (Get-Command $PythonExe -ErrorAction Stop).Source
if (-not $ResolvedPy) {
    throw "无法解析 Python 可执行文件：$PythonExe"
}

$ArgParts = @(
    "-NoProfile",
    "-ExecutionPolicy", "Bypass",
    "-File", "`"$RunnerScript`"",
    "-PythonExe", "`"$ResolvedPy`""
)
if ($DeliverableRoot) {
    $ArgParts += @("-DeliverableRoot", "`"$DeliverableRoot`"")
}
$Arguments = $ArgParts -join " "

$Action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $Arguments -WorkingDirectory $RepoRoot
$Trigger = New-ScheduledTaskTrigger -Daily -At $SyncTime
$Settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 2)

$Account = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$Principal = New-ScheduledTaskPrincipal -UserId $Account -LogonType Interactive

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Settings $Settings `
    -Principal $Principal `
    -Force | Out-Null

Write-Host "已注册 Windows 任务 '$TaskName'：每日 $SyncTime 通过 run_win_cn.ps1 执行 win-cn（未修改全局 PYTHONPATH，已开启 StartWhenAvailable 开机补跑）。"
Write-Host "Python：$ResolvedPy"
Write-Host "仓库根目录：$RepoRoot"
