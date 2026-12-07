# Keeps the MT5 feeder running unattended: starts Docker Desktop if needed, waits for the analyzer,
# runs scripts/mt5_feeder.py and restarts it 30s after it exits for any reason. Output goes to .local\feeder.log.
# Normally started at sign-in by the scheduled task from scripts\install_autostart.ps1; it can also be run by hand.
#
#   powershell -ExecutionPolicy Bypass -File scripts\feeder_service.ps1                    # local stack
#   powershell -ExecutionPolicy Bypass -File scripts\feeder_service.ps1 -Vps               # VPS analyzer via scripts\vps_feeder.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\feeder_service.ps1 -Symbol EURUSDm -Models ict -LogName feeder-eurusd.log
#   powershell -ExecutionPolicy Bypass -File scripts\feeder_service.ps1 -Script chart_feeder.py -Symbol "GBPUSDc,USDJPYc" -LogName feeder-fx.log
#   powershell -ExecutionPolicy Bypass -File scripts\feeder_service.ps1 -Script binance_feeder.py -Symbol "BTCUSDT,ETHUSDT" -LogName feeder-binance.log
# Each symbol runs its own service; give a second one its own -LogName so the two logs do not interleave.
# -Script picks the feeder: mt5_feeder.py (one symbol, signals) or a chart-only feeder (chart_feeder.py for MT5,
# binance_feeder.py for Binance) that takes a comma list in -Symbol and ignores -Models.
param(
    [string]$Symbol = 'XAUUSDm',
    [ValidateSet('mt5_feeder.py', 'chart_feeder.py', 'binance_feeder.py')]
    [string]$Script = 'mt5_feeder.py',
    [string]$Models = 'crt',
    [string]$LogName = 'feeder.log',
    [switch]$Vps
)
$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $PSScriptRoot
$logDir = Join-Path $root '.local'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$log = Join-Path $logDir $LogName
try { $Host.UI.RawUI.WindowTitle = "Zebra feeder: $Symbol" } catch { }

# One service per log: a second copy (e.g. a duplicate scheduled task) would run a second feeder and fight over the log.
$mutex = New-Object System.Threading.Mutex($false, "Local\cambotix-zebra-feeder-$($LogName.ToLowerInvariant())")
try { $owned = $mutex.WaitOne(0) } catch [System.Threading.AbandonedMutexException] { $owned = $true }
if (-not $owned) {
    Write-Host "another feeder service already writes $LogName; exiting"
    exit 0
}

function Write-Log([string]$message) {
    # Also print it, so a feeder started in a terminal by scripts\feeders.ps1 shows its output there.
    Write-Host "$(Get-Date -Format 'HH:mm:ss') $message"
    # A logging failure (file briefly locked by a reader or antivirus) must never stop the feeder.
    try {
        if ((Test-Path $log) -and (Get-Item $log).Length -gt 10MB) { Move-Item -Force $log "$log.1" }
        Add-Content -Path $log -Value "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $message" -Encoding utf8 -ErrorAction Stop
    } catch { }
}

function Get-AnalyzerPort {
    $port = '8010'
    $envFile = Join-Path $root '.env'
    if (Test-Path $envFile) {
        foreach ($line in Get-Content $envFile) {
            if ($line -match '^\s*ANALYZER_PORT\s*=\s*(\d+)') { $port = $Matches[1] }
        }
    }
    $port
}

function Test-Analyzer([string]$port) {
    try { $null -ne (Invoke-RestMethod "http://127.0.0.1:$port/health" -TimeoutSec 5) } catch { $false }
}

function Start-DockerDesktop {
    if (Get-Process 'Docker Desktop' -ErrorAction SilentlyContinue) { return }
    $exe = Join-Path $env:ProgramFiles 'Docker\Docker\Docker Desktop.exe'
    if (Test-Path $exe) {
        Write-Log 'Docker Desktop is not running; starting it'
        Start-Process $exe
    } else {
        Write-Log "Docker Desktop not found at $exe"
    }
}

$port = Get-AnalyzerPort
$feederArgs = if ($Script -eq 'mt5_feeder.py') { @('--symbol', $Symbol, '--models', $Models) } else { @('--symbols', $Symbol) }
$env:PYTHONUNBUFFERED = '1'
$target = if ($Vps) { 'VPS analyzer' } else { "local analyzer 127.0.0.1:$port" }
Write-Log "feeder service started: $Script $Symbol$(if ($Script -eq 'mt5_feeder.py') { ", models $Models" }), $target"

while ($true) {
    if ($Vps) {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $root 'scripts\vps_feeder.ps1') @feederArgs *>&1 |
            ForEach-Object { Write-Log "$_" }
    } else {
        # After a reboot Docker and the containers take a minute or two; containers return on their own (restart: unless-stopped).
        $waited = 0
        while (-not (Test-Analyzer $port)) {
            if ($waited -eq 0) {
                Write-Log "waiting for the analyzer on 127.0.0.1:$port"
                Start-DockerDesktop
            }
            Start-Sleep 10
            $waited += 10
            if ($waited % 600 -eq 0) {
                Write-Log "analyzer still down after $($waited / 60) min; check Docker Desktop, or run: bash scripts/start.sh"
            }
        }
        Write-Log 'analyzer is up; starting feeder'
        & py (Join-Path $root "scripts\$Script") @feederArgs *>&1 | ForEach-Object { Write-Log "$_" }
    }
    Write-Log "feeder exited (code $LASTEXITCODE); restarting in 30s"
    Start-Sleep 30
}
