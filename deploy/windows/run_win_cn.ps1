<#
.SYNOPSIS
Windows 国内节点（win-cn）局部环境运行包装脚本（不污染全局环境变量，自动落盘日志）。
#>
param(
    [Parameter(Mandatory = $false)]
    [string]$DeliverableRoot = $env:COLLECTOR_DELIVERABLE_ROOT,

    [Parameter(Mandatory = $false)]
    [string]$PythonExe = "python",

    [Parameter(Mandatory = $false)]
    [string]$Action = "sync",

    [Parameter(Mandatory = $false)]
    [int]$StaleMinutes = 60,

    [Parameter(Mandatory = $false)]
    [int]$RetentionDays = 30
)

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$SrcPath = Join-Path $RepoRoot "src"

$env:PYTHONPATH = if ($env:PYTHONPATH) { "$SrcPath;$($env:PYTHONPATH)" } else { $SrcPath }
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
try {
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
} catch {}
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$LocalApp = if ($env:LOCALAPPDATA) { $env:LOCALAPPDATA } else { Join-Path $env:USERPROFILE ".collector-hub" }
$LogDir = Join-Path $LocalApp "collector-hub\logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$Today = Get-Date -Format "yyyy-MM-dd"
$SafeActionTag = ($Action -replace '[^A-Za-z0-9_-]', '_')
$LogFile = Join-Path $LogDir "win-cn_${SafeActionTag}_${Today}.log"

if ($RetentionDays -gt 0) {
    $Cutoff = (Get-Date).AddDays(-$RetentionDays)
    Get-ChildItem -Path $LogDir -Filter "win-cn_*.log" -File -ErrorAction SilentlyContinue |
        Where-Object { $_.LastWriteTime -lt $Cutoff } |
        Remove-Item -Force -ErrorAction SilentlyContinue
}

$RunExe = $PythonExe
$RunDir = $RepoRoot
if ($Action -eq "xhs-fallback") {
    $CmdArgs = @("-B", "-m", "hub", "--node", "win-cn")
    if ($DeliverableRoot) {
        $CmdArgs += @("--deliverable-root", $DeliverableRoot)
    }
    $CmdArgs += @("run", "--action", "drain", "--platform", "xhs", "--stale-minutes", "$StaleMinutes")
} else {
    $CmdArgs = @("-B", "-m", "hub", "--node", "win-cn")
    if ($DeliverableRoot) {
        $CmdArgs += @("--deliverable-root", $DeliverableRoot)
    }
    $CmdArgs += @("run", "--action", $Action)
}

"=== [$(Get-Date -Format 'o')] start: win-cn action=$Action ===" | Out-File -FilePath $LogFile -Append -Encoding utf8

$ExitCode = 1
Push-Location $RunDir
$PrevEap = $ErrorActionPreference
try {
    $ErrorActionPreference = "Continue"
    & $RunExe @CmdArgs 2>&1 |
        ForEach-Object { $_.ToString() } |
        Out-File -FilePath $LogFile -Append -Encoding utf8
    $ExitCode = if ($null -ne $LASTEXITCODE) { [int]$LASTEXITCODE } else { 1 }
} finally {
    $ErrorActionPreference = $PrevEap
    Pop-Location
}

"=== [$(Get-Date -Format 'o')] exit=$ExitCode ===" | Out-File -FilePath $LogFile -Append -Encoding utf8
exit $ExitCode
