# Clawdmeter Windows installer
# Sets up the Python BLE daemon and registers it as a Task Scheduler job
# that starts automatically when you log in.
#
# Run from an elevated ("Run as Administrator") PowerShell prompt:
#   powershell -ExecutionPolicy Bypass -File install-windows.ps1
#
# Requirements:
#   - Windows 10 version 1803 (April 2018 Update) or later
#   - Python 3.10 or later  (https://www.python.org/downloads/)
#   - Bluetooth LE adapter

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ScriptDir   = Split-Path -Parent $MyInvocation.MyCommand.Path
$DaemonDir   = Join-Path $ScriptDir "daemon"
$DaemonPy    = Join-Path $DaemonDir "claude_usage_daemon_windows.py"
$VenvDir     = Join-Path $DaemonDir ".venv"
$TaskName    = "ClaudeUsageDaemon"
$LogDir      = Join-Path $env:APPDATA "claude-usage-monitor"
$LogFile     = Join-Path $LogDir "daemon.log"
$CredFile    = Join-Path $env:USERPROFILE ".claude\.credentials.json"

function Write-Step([string]$msg) {
    Write-Host ""
    Write-Host $msg -ForegroundColor Cyan
}

function Write-OK([string]$msg) {
    Write-Host "  OK  $msg" -ForegroundColor Green
}

function Write-Warn([string]$msg) {
    Write-Host "  WARN  $msg" -ForegroundColor Yellow
}

function Write-Fail([string]$msg) {
    Write-Host "  FAIL  $msg" -ForegroundColor Red
}

Write-Host ""
Write-Host "=== Clawdmeter Windows Install ===" -ForegroundColor White

# ── [1] Check Windows version ──────────────────────────────────────────────────
Write-Step "[1/5] Checking Windows version..."
$build = [System.Environment]::OSVersion.Version.Build
if ($build -lt 17134) {
    Write-Fail "Windows 10 build 17134 (version 1803) or later is required for BLE."
    Write-Fail "Current build: $build"
    exit 1
}
Write-OK "Build $build"

# ── [2] Check Python ───────────────────────────────────────────────────────────
Write-Step "[2/5] Checking Python..."
$python = $null
foreach ($candidate in @("python", "python3", "py")) {
    try {
        $ver = & $candidate --version 2>&1
        if ($ver -match "Python (\d+)\.(\d+)") {
            $major = [int]$Matches[1]; $minor = [int]$Matches[2]
            if ($major -gt 3 -or ($major -eq 3 -and $minor -ge 10)) {
                $python = (Get-Command $candidate).Source
                Write-OK "$ver  ($python)"
                break
            } else {
                Write-Warn "Found $ver but 3.10+ is required"
            }
        }
    } catch { }
}
if (-not $python) {
    Write-Fail "Python 3.10+ not found on PATH."
    Write-Fail "Download from https://www.python.org/downloads/ and re-run."
    exit 1
}

# ── [3] Credentials check ──────────────────────────────────────────────────────
Write-Step "[3/5] Checking Claude credentials..."
if (-not (Test-Path $CredFile)) {
    Write-Warn "$CredFile not found."
    Write-Warn "Sign in via the Claude Code CLI first, then re-run this installer."
    Write-Warn "The daemon will retry on each poll — you can continue for now."
} else {
    Write-OK $CredFile
}

# ── [4] Create virtualenv and install packages ─────────────────────────────────
Write-Step "[4/5] Creating Python virtualenv at daemon\.venv ..."
if (-not (Test-Path $VenvDir)) {
    & $python -m venv $VenvDir
}
$pip    = Join-Path $VenvDir "Scripts\pip.exe"
$PythonBin = Join-Path $VenvDir "Scripts\pythonw.exe"
# pythonw suppresses the console window when launched by Task Scheduler.
# Fall back to python.exe if pythonw is absent (some minimal installs omit it).
if (-not (Test-Path $PythonBin)) {
    $PythonBin = Join-Path $VenvDir "Scripts\python.exe"
}
& $pip install --quiet --upgrade pip
& $pip install --quiet "bleak>=0.22" "httpx>=0.27"
Write-OK "bleak + httpx installed  ($PythonBin)"

# ── [5] Register Task Scheduler job ───────────────────────────────────────────
Write-Step "[5/5] Registering Task Scheduler task '$TaskName'..."
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

# Remove any existing task with the same name (idempotent re-install).
Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue

$action = New-ScheduledTaskAction `
    -Execute $PythonBin `
    -Argument "`"$DaemonPy`" --log-file `"$LogFile`"" `
    -WorkingDirectory $DaemonDir

# Start at logon + 30-second delay to let BLE stack come up.
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$trigger.Delay = "PT30S"

$settings = New-ScheduledTaskSettingsSet `
    -ExecutionTimeLimit (New-TimeSpan -Seconds 0) `
    -MultipleInstances IgnoreNew `
    -RestartCount 5 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -StartWhenAvailable `
    -DontStopIfGoingOnBatteries `
    -AllowStartIfOnBatteries

$principal = New-ScheduledTaskPrincipal `
    -UserId $env:USERNAME `
    -LogonType Interactive `
    -RunLevel Limited

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Principal $principal `
    -Force | Out-Null

Write-OK "Task '$TaskName' registered for user $env:USERNAME"

# ── Done ───────────────────────────────────────────────────────────────────────
Write-Host ""
Write-Host "=== Done ===" -ForegroundColor White
Write-Host ""
Write-Host "The daemon will start automatically on your next login." -ForegroundColor White
Write-Host "To start it immediately without rebooting, run:" -ForegroundColor White
Write-Host "  Start-ScheduledTask -TaskName '$TaskName'" -ForegroundColor Gray
Write-Host ""
Write-Host "Log file: $LogFile" -ForegroundColor White
Write-Host ""
Write-Host "First-time Bluetooth pairing:" -ForegroundColor White
Write-Host "  1. Power on the Clawdmeter device."
Write-Host "  2. Open Settings > Bluetooth & devices."
Write-Host "  3. Click 'Add device' and pair 'Claude Controller'."
Write-Host "  4. The daemon discovers it within ~30 s and begins polling."
Write-Host ""
Write-Host "Useful commands:" -ForegroundColor White
Write-Host "  Get-ScheduledTask -TaskName '$TaskName'          # check status"
Write-Host "  Start-ScheduledTask -TaskName '$TaskName'        # start now"
Write-Host "  Stop-ScheduledTask  -TaskName '$TaskName'        # stop"
Write-Host "  Unregister-ScheduledTask -TaskName '$TaskName'   # uninstall"
Write-Host "  Get-Content `"$LogFile`" -Wait -Tail 40          # live log"
Write-Host ""
