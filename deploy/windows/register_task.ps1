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

if ($SyncTime -notmatch '^(?:[01]\d|2[0-3]):[0-5]\d$') {
    throw "SyncTime 格式非法（必须为 HH:mm，24 小时制）：$SyncTime"
}

if ($DeliverableRoot -and -not (Test-Path -LiteralPath $DeliverableRoot -PathType Container)) {
    throw "指定的 DeliverableRoot 目录不存在：$DeliverableRoot"
}

function Test-ValidPythonExe {
    param(
        [string]$Candidate,
        [string[]]$PrefixArgs = @()
    )
    if (-not $Candidate) {
        return $null
    }
    if ($Candidate -match '\\WindowsApps\\python[^\\]*\.exe$') {
        return $null
    }
    $PrevEap = $ErrorActionPreference
    try {
        $ErrorActionPreference = "Continue"
        & $Candidate @PrefixArgs -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)" 2>$null | Out-Null
        if ($LASTEXITCODE -ne 0) {
            return $null
        }
        $RealPath = (& $Candidate @PrefixArgs -c "import sys; print(sys.executable)" 2>$null | Select-Object -First 1)
        if ($LASTEXITCODE -ne 0 -or -not $RealPath) {
            return $null
        }
        $Trimmed = $RealPath.ToString().Trim()
        if ($Trimmed -match '\\WindowsApps\\python[^\\]*\.exe$') {
            return $null
        }
        return $Trimmed
    } catch {
        return $null
    } finally {
        $ErrorActionPreference = $PrevEap
    }
}

$ResolvedPy = $null
if ($PSBoundParameters.ContainsKey('PythonExe')) {
    $CandidatePath = $null
    if (Test-Path -LiteralPath $PythonExe -PathType Leaf) {
        $CandidatePath = (Resolve-Path -LiteralPath $PythonExe).ProviderPath
    } else {
        $Cmd = Get-Command $PythonExe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($Cmd) {
            $CandidatePath = $Cmd.Source
        }
    }
    $ResolvedPy = Test-ValidPythonExe -Candidate $CandidatePath
    if (-not $ResolvedPy) {
        throw "指定的 Python 不可用或低于 3.9（请勿使用 WindowsApps 商店占位符）：$PythonExe"
    }
} else {
    $PyLauncher = Get-Command py -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($PyLauncher) {
        $ResolvedPy = Test-ValidPythonExe -Candidate $PyLauncher.Source -PrefixArgs @("-3")
    }
    if (-not $ResolvedPy) {
        $PyCmds = Get-Command python -All -CommandType Application -ErrorAction SilentlyContinue
        foreach ($Cmd in $PyCmds) {
            $ResolvedPy = Test-ValidPythonExe -Candidate $Cmd.Source
            if ($ResolvedPy) {
                break
            }
        }
    }
    if (-not $ResolvedPy) {
        $VenvCandidates = Get-ChildItem -Path (Join-Path $RepoRoot "collectors\cn") -Filter "python.exe" -Recurse -ErrorAction SilentlyContinue |
            Where-Object { $_.FullName -like "*\.venv\Scripts\python.exe" }
        foreach ($VenvPy in $VenvCandidates) {
            $ResolvedPy = Test-ValidPythonExe -Candidate $VenvPy.FullName
            if ($ResolvedPy) {
                break
            }
        }
    }
    if (-not $ResolvedPy) {
        throw "未找到可用的 Python >= 3.9（已跳过 Microsoft Store 占位符），请安装 python.org 官方版本或通过 -PythonExe 指定路径。"
    }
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
