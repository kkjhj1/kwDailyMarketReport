<#
.SYNOPSIS
  Stage a pulled DR snapshot (dr_backups\<ts>) into an isolated DR_DATA_DIR and run the DR supervisor.

.DESCRIPTION
  1. Verifies dr_backups\<ts>\manifest.json (status COMPLETE + SHA-256) with scripts\dr_backup.py --verify-only.
  2. Copies the snapshot DB files listed in the manifest into the stage dir (default <repo>\dr_stage).
     The stage must not exist yet (never overwrites a stage that may already hold DR writes) unless
     -ReuseStage is given, and it can never be the repo root (repo-root *.sqlite3 / reports untouched).
  3. Exports DR_DATA_DIR, REPORTS_DIR=<stage>\reports and DR_SCHEDULER_MODE (default: external) for children.
  4. Runs scripts\dr_supervisor.py preflight (fencing /healthz probe, manifest, mode), then optionally
     -Task <id> or -Loop. Dry-run unless BOTH -Live and -ConfirmFenced are given.
  5. Optionally starts admin_server.py on a FIXED port (-AdminPort / DR_ADMIN_PORT, no silent fallback)
     with REPORT_BASE_URL aligned to that port unless -ReportBaseUrl is given. Bot polling workers and the
     ops watchdog stay OFF unless -Live -ConfirmFenced.

  Never touches .env, the Oracle VM, or repo-root DB/report files. ASCII-only on purpose
  (Windows PowerShell 5.1 reads BOM-less scripts as ANSI).

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\dr_start.ps1
  powershell -ExecutionPolicy Bypass -File scripts\dr_start.ps1 -Task travel_watches
  powershell -ExecutionPolicy Bypass -File scripts\dr_start.ps1 -StartAdmin -Loop
  powershell -ExecutionPolicy Bypass -File scripts\dr_start.ps1 -Loop -Live -ConfirmFenced -OutageStartKst 2026-12-09T07:40
#>
[CmdletBinding()]
param(
    [string]$SnapshotDir = "",
    [string]$StageDir = "",
    [string]$Python = "python",
    [string]$OutageStartKst = "",
    [string]$Task = "",
    [switch]$Loop,
    [switch]$Live,
    [switch]$ConfirmFenced,
    [switch]$ReuseStage,
    [switch]$StartAdmin,
    [int]$AdminPort = 0,
    [string]$ReportBaseUrl = "",
    [string]$SchedulerMode = "external",
    [string]$OracleHealthzUrl = "http://161.33.196.211:8002/healthz"
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$RepoRoot = Split-Path -Parent $PSScriptRoot
$BackupBase = Join-Path $RepoRoot "dr_backups"

function Fail([string]$msg) {
    Write-Host "[DR-START] FAILED: $msg" -ForegroundColor Red
    exit 1
}

if ($Task -and $Loop) { Fail "use either -Task or -Loop, not both" }
if ($Live -and -not $ConfirmFenced) { Fail "-Live requires -ConfirmFenced (fence the Oracle primary first)" }
if (@("internal", "external", "disabled") -notcontains $SchedulerMode.ToLower()) { Fail "invalid -SchedulerMode '$SchedulerMode'" }

# ---- 1. Snapshot selection + verification -------------------------------------------------------------
if (-not $SnapshotDir) {
    if (-not (Test-Path -LiteralPath $BackupBase -PathType Container)) { Fail "no dr_backups dir: run scripts\dr_pull.ps1 first" }
    $cands = @(Get-ChildItem -LiteralPath $BackupBase -Directory | Where-Object { $_.Name -match '^\d{8}T\d{6}(_\d+)?$' } | Sort-Object Name)
    if ($cands.Count -eq 0) { Fail "no snapshot under $BackupBase" }
    $SnapshotDir = $cands[-1].FullName
}
$SnapshotDir = (Resolve-Path -LiteralPath $SnapshotDir).Path
$Manifest = Join-Path $SnapshotDir "manifest.json"
if (-not (Test-Path -LiteralPath $Manifest -PathType Leaf)) { Fail "manifest.json missing: $Manifest" }

Write-Host "[DR-START] verifying $Manifest"
& $Python (Join-Path $RepoRoot "scripts\dr_backup.py") --verify-only $Manifest
if ($LASTEXITCODE -ne 0) { Fail "manifest verification failed (exit $LASTEXITCODE)" }

# ---- 2. Stage ----------------------------------------------------------------------------------------
if (-not $StageDir) { $StageDir = Join-Path $RepoRoot "dr_stage" }
$StageFull = [System.IO.Path]::GetFullPath($StageDir)
$RootFull = [System.IO.Path]::GetFullPath($RepoRoot)
if ($StageFull.TrimEnd('\') -ieq $RootFull.TrimEnd('\')) { Fail "stage dir must not be the repo root" }

if (Test-Path -LiteralPath $StageFull) {
    if (-not $ReuseStage) { Fail "stage already exists (refusing to overwrite possible DR writes): $StageFull  (use -ReuseStage)" }
    Write-Host "[DR-START] reusing existing stage $StageFull (no copy)"
} else {
    $data = Get-Content -LiteralPath $Manifest -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($data.status -ne "COMPLETE") { Fail "manifest status is not COMPLETE" }
    $tmpStage = "$StageFull.tmp_$PID"
    if (Test-Path -LiteralPath $tmpStage) { Remove-Item -LiteralPath $tmpStage -Recurse -Force }
    New-Item -ItemType Directory -Path $tmpStage -Force | Out-Null
    foreach ($db in @($data.databases)) {
        $name = [string]$db.snapshot_file
        if (-not $name -or ($name -ne [System.IO.Path]::GetFileName($name))) { Fail "bad snapshot_file entry '$name'" }
        Copy-Item -LiteralPath (Join-Path $SnapshotDir $name) -Destination (Join-Path $tmpStage $name)
    }
    Copy-Item -LiteralPath $Manifest -Destination (Join-Path $tmpStage "manifest.snapshot.json")
    New-Item -ItemType Directory -Path (Join-Path $tmpStage "reports") -Force | Out-Null
    Move-Item -LiteralPath $tmpStage -Destination $StageFull
    Write-Host "[DR-START] staged $(@($data.databases).Count) DB(s) into $StageFull"
}

# ---- 3. Child environment ----------------------------------------------------------------------------
$env:DR_DATA_DIR = $StageFull
$env:REPORTS_DIR = Join-Path $StageFull "reports"
$env:DR_SCHEDULER_MODE = $SchedulerMode.ToLower()
$env:PYTHONIOENCODING = "utf-8"
New-Item -ItemType Directory -Path $env:REPORTS_DIR -Force | Out-Null

$supArgs = @((Join-Path $RepoRoot "scripts\dr_supervisor.py"), "--manifest", $Manifest, "--dr-data-dir", $StageFull,
             "--oracle-healthz-url", $OracleHealthzUrl)
if ($OutageStartKst) { $supArgs += @("--outage-start-kst", $OutageStartKst) }
if ($Live) { $supArgs += @("--live", "--confirm-fenced") }

# ---- 4. Preflight ------------------------------------------------------------------------------------
Write-Host "[DR-START] supervisor preflight (live=$([bool]$Live), mode=$($env:DR_SCHEDULER_MODE))"
& $Python @supArgs
if ($LASTEXITCODE -ne 0) { Fail "supervisor preflight blocked (exit $LASTEXITCODE)" }

# ---- 5. Optional admin console on a fixed port -------------------------------------------------------
if ($StartAdmin) {
    if ($AdminPort -le 0) {
        $AdminPort = 8003
        if ($env:DR_ADMIN_PORT) { $AdminPort = [int]$env:DR_ADMIN_PORT }
    }
    $listener = $null
    try {
        $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $AdminPort)
        $listener.Start()
    } catch {
        Fail "DR admin port $AdminPort is busy (fixed port, no fallback)"
    } finally {
        if ($listener) { $listener.Stop() }
    }
    $env:ADMIN_PORT = [string]$AdminPort
    if ($ReportBaseUrl) { $env:REPORT_BASE_URL = $ReportBaseUrl } else { $env:REPORT_BASE_URL = "http://127.0.0.1:$AdminPort" }
    if ($Live) {
        $env:ENABLE_BOT_WORKERS = "true"
    } else {
        $env:ENABLE_BOT_WORKERS = "false"
        $env:ENABLE_OPS_WATCHDOG = "false"
    }
    $adminProc = Start-Process -FilePath $Python -ArgumentList @((Join-Path $RepoRoot "admin_server.py")) -WorkingDirectory $RepoRoot -PassThru -NoNewWindow
    Write-Host "[DR-START] admin_server.py pid=$($adminProc.Id) http://127.0.0.1:$AdminPort (workers=$($env:ENABLE_BOT_WORKERS))"
}

# ---- 6. Task / loop ----------------------------------------------------------------------------------
if ($Task) {
    & $Python @($supArgs + @("--task", $Task))
    exit $LASTEXITCODE
}
if ($Loop) {
    & $Python @($supArgs + @("--loop"))
    exit $LASTEXITCODE
}
Write-Host "[DR-START] OK: stage=$StageFull (preflight only; add -Task <id> or -Loop)" -ForegroundColor Green
exit 0
