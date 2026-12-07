<#
.SYNOPSIS
注册 collector-hub Windows 国内节点（win-cn）每日定时采集任务（支持错过定时后开机补跑）。

.DESCRIPTION
零硬编码设计：脚本根据自身所在目录自动推导 collector-hub 仓库根目录，
时间窗口与交付根目录通过参数或本机环境变量 / node.local.yaml 注入。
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
$SrcPath = Join-Path $RepoRoot "src"

$ArgParts = @("-B", "-m", "hub", "--node", "win-cn")
if ($DeliverableRoot) {
    $ArgParts += @("--deliverable-root", "`"$DeliverableRoot`"")
}
$ArgParts += @("run", "--action", "sync")
$Arguments = $ArgParts -join " "

$Action = New-ScheduledTaskAction -Execute $PythonExe -Argument $Arguments -WorkingDirectory $RepoRoot
$Trigger = New-ScheduledTaskTrigger -Daily -At $SyncTime
$Settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Hours 2)

$Account = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$Principal = New-ScheduledTaskPrincipal -UserId $Account -LogonType Interactive

# 在工作目录中通过 PYTHONPATH 保证零安装可运行
[Environment]::SetEnvironmentVariable("PYTHONPATH", $SrcPath, "User")
if ($DeliverableRoot) {
    [Environment]::SetEnvironmentVariable("COLLECTOR_DELIVERABLE_ROOT", $DeliverableRoot, "User")
}

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Settings $Settings `
    -Principal $Principal `
    -Force | Out-Null

Write-Host "已注册 Windows 任务 '$TaskName'：每日 $SyncTime 串行执行 win-cn（已开启 StartWhenAvailable 开机补跑）。"
Write-Host "仓库根目录：$RepoRoot"
