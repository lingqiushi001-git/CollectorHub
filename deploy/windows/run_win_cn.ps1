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
    [int]$RetentionDays = 30
)

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$SrcPath = Join-Path $RepoRoot "src"

$env:PYTHONPATH = if ($env:PYTHONPATH) { "$SrcPath;$($env:PYTHONPATH)" } else { $SrcPath }
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

$LocalApp = if ($env:LOCALAPPDATA) { $env:LOCALAPPDATA } else { Join-Path $env:USERPROFILE ".collector-hub" }
$LogDir = Join-Path $LocalApp "collector-hub\logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$Today = Get-Date -Format "yyyy-MM-dd"
$LogFile = Join-Path $LogDir "win-cn_$Today.log"

if ($RetentionDays -gt 0) {
    $Cutoff = (Get-Date).AddDays(-$RetentionDays)
    Get-ChildItem -Path $LogDir -Filter "win-cn_*.log" -File -ErrorAction SilentlyContinue |
        Where-Object { $_.LastWriteTime -lt $Cutoff } |
        Remove-Item -Force -ErrorAction SilentlyContinue
}

$CmdArgs = @("-B", "-m", "hub", "--node", "win-cn")
if ($DeliverableRoot) {
    $CmdArgs += @("--deliverable-root", $DeliverableRoot)
}
$CmdArgs += @("run", "--action", $Action)

"=== [$(Get-Date -Format 'o')] start: win-cn action=$Action ===" | Out-File -FilePath $LogFile -Append -Encoding utf8

Push-Location $RepoRoot
try {
    & $PythonExe @CmdArgs *>> $LogFile
    $ExitCode = $LASTEXITCODE
} finally {
    Pop-Location
}

"=== [$(Get-Date -Format 'o')] exit=$ExitCode ===" | Out-File -FilePath $LogFile -Append -Encoding utf8
exit $ExitCode
