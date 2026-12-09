<#
.SYNOPSIS
  Pull the latest COMPLETE DR snapshot from the Oracle VM into local dr_backups\<ts>\ and verify it.

.DESCRIPTION
  Read-only against the server. Uses SSH key auth with StrictHostKeyChecking=yes (host key must already
  be in known_hosts: verified via `ssh-keygen -F <ServerIp>`). Picks the newest snapshot directory whose
  manifest.json has "status": "COMPLETE", copies it with `scp -r` into dr_backups\<ts>\ (never overwrites an
  existing local snapshot, never touches repo-root *.sqlite3), then runs
  `python scripts\dr_backup.py --verify-only dr_backups\<ts>\manifest.json`.

  This file is ASCII-only on purpose (Windows PowerShell 5.1 reads BOM-less scripts as ANSI); the Korean
  key directory name is built from code points.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\dr_pull.ps1
#>
[CmdletBinding()]
param(
    [string]$ServerIp = "161.33.196.211",
    [string]$User = "ubuntu",
    [string]$RemoteDir = "/home/ubuntu/kwDailyMarketReport/backups/dr_snapshots",
    [string]$KeyPath = "",
    [string]$Python = "python"
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$RepoRoot = Split-Path -Parent $PSScriptRoot
$LocalBase = Join-Path $RepoRoot "dr_backups"

if (-not $KeyPath) {
    # <RepoRoot>\(reference-files)\(oracle-server)\ssh-key-2026-11-06.key, Korean dir names via code points
    $RefDir = -join ([char]0xCC38, [char]0xACE0, [char]0xD30C, [char]0xC77C)
    $OciDir = -join ([char]0xC624, [char]0xB77C, [char]0xD074, [char]0xC11C, [char]0xBC84)
    $KeyPath = Join-Path (Join-Path (Join-Path $RepoRoot $RefDir) $OciDir) "ssh-key-2026-11-06.key"
}

function Fail([string]$msg) {
    Write-Host "[DR-PULL] FAILED: $msg" -ForegroundColor Red
    exit 1
}

if (-not (Test-Path -LiteralPath $KeyPath -PathType Leaf)) { Fail "SSH key not found: $KeyPath" }
foreach ($exe in @("ssh", "scp", "ssh-keygen")) {
    if (-not (Get-Command $exe -ErrorAction SilentlyContinue)) { Fail "$exe not found on PATH (install OpenSSH client)" }
}

# Host key must be pinned beforehand (no TOFU).
$known = & ssh-keygen -F $ServerIp 2>$null
if ($LASTEXITCODE -ne 0 -or -not $known) {
    Fail "Host key for $ServerIp is not in known_hosts. Verify the fingerprint out-of-band and add it first (StrictHostKeyChecking=yes)."
}

$SshOpts = @("-i", $KeyPath, "-o", "StrictHostKeyChecking=yes", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20")
$Target = "$User@$ServerIp"

# List snapshot manifests with status COMPLETE (hidden .tmp_* staging dirs are not matched by */).
# No double quotes inside the remote command (PowerShell 5.1 native-arg quoting is unreliable).
$remoteCmd = "cd '$RemoteDir' && grep -lE 'status.: .COMPLETE.' */manifest.json 2>/dev/null || true"
$lines = & ssh @SshOpts $Target $remoteCmd
if ($LASTEXITCODE -ne 0) { Fail "ssh listing failed (exit $LASTEXITCODE)" }

$snapshots = @()
foreach ($line in @($lines)) {
    if (-not $line) { continue }
    $name = ($line.Trim() -split "/")[0]
    if ($name -match '^\d{8}T\d{6}(_\d+)?$') { $snapshots += $name }
}
if ($snapshots.Count -eq 0) { Fail "No COMPLETE snapshot found in ${Target}:$RemoteDir" }
$Latest = @($snapshots | Sort-Object)[-1]
Write-Host "[DR-PULL] latest COMPLETE snapshot: $Latest"

$LocalDir = Join-Path $LocalBase $Latest
if (Test-Path -LiteralPath $LocalDir) { Fail "Local snapshot already exists (refusing to overwrite): $LocalDir" }
New-Item -ItemType Directory -Path $LocalBase -Force | Out-Null

# Copy into a staging dir first, then rename, so a partial copy never looks like a pulled snapshot.
$Staging = Join-Path $LocalBase ".tmp_pull_$Latest"
if (Test-Path -LiteralPath $Staging) { Remove-Item -LiteralPath $Staging -Recurse -Force }
New-Item -ItemType Directory -Path $Staging -Force | Out-Null

& scp @SshOpts -r "${Target}:$RemoteDir/$Latest" $Staging
if ($LASTEXITCODE -ne 0) {
    Remove-Item -LiteralPath $Staging -Recurse -Force -ErrorAction SilentlyContinue
    Fail "scp failed (exit $LASTEXITCODE)"
}
$Pulled = Join-Path $Staging $Latest
if (-not (Test-Path -LiteralPath (Join-Path $Pulled "manifest.json") -PathType Leaf)) {
    Remove-Item -LiteralPath $Staging -Recurse -Force -ErrorAction SilentlyContinue
    Fail "manifest.json missing after copy"
}
Move-Item -LiteralPath $Pulled -Destination $LocalDir
Remove-Item -LiteralPath $Staging -Recurse -Force -ErrorAction SilentlyContinue

$Manifest = Join-Path $LocalDir "manifest.json"
Write-Host "[DR-PULL] verifying $Manifest"
& $Python (Join-Path $RepoRoot "scripts\dr_backup.py") --verify-only $Manifest
if ($LASTEXITCODE -ne 0) { Fail "verify-only failed for $Manifest (snapshot kept for inspection)" }

Write-Host "[DR-PULL] OK: $LocalDir" -ForegroundColor Green
exit 0
