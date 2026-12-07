# Starts everything the feeders need, by hand: Docker Desktop, the Zebra containers, then one PowerShell window per
# feeder. Nothing starts them on its own any more (the "Cambotix Zebra Feeder*" scheduled tasks are disabled).
# Close a feeder's window to stop it.
#
#   .\feeders            (from the repo root; or: powershell -ExecutionPolicy Bypass -File scripts\feeders.ps1)
#
# Each window runs scripts\feeder_service.ps1, which waits for the analyzer and restarts its feeder if it exits.
# Logs still go to .local\<log>. A feeder that is already running just says so in its window.
# Windows Terminal (wt.exe) is not used: on this PC it opens the window but never runs the command (2026-12-07).
$root = Split-Path -Parent $PSScriptRoot
$service = Join-Path $PSScriptRoot 'feeder_service.ps1'

# 1. Docker Desktop and the containers (they stay down after a manual stop, which "restart: unless-stopped" respects).
docker info --format '{{.ServerVersion}}' *> $null
if ($LASTEXITCODE -ne 0) {
    $exe = Join-Path $env:ProgramFiles 'Docker\Docker\Docker Desktop.exe'
    if (-not (Get-Process 'Docker Desktop' -ErrorAction SilentlyContinue)) { Write-Host 'starting Docker Desktop'; Start-Process $exe }
    Write-Host -NoNewline 'waiting for Docker'
    for ($i = 0; $i -lt 60; $i++) {
        Start-Sleep 5
        docker info --format '{{.ServerVersion}}' *> $null
        if ($LASTEXITCODE -eq 0) { break }
        Write-Host -NoNewline '.'
    }
    Write-Host ''
}
Write-Host 'starting the Zebra containers (docker compose up -d)'
Push-Location $root
docker compose up -d
$up = $LASTEXITCODE
Pop-Location
if ($up -ne 0) { Write-Host 'docker compose failed; the feeders will wait for the analyzer until it is up' -ForegroundColor Yellow }

# 2. The feeders, one window each.
$feeders = @(
    '-Script mt5_feeder.py -Symbol XAUUSDm -Models crt -LogName feeder.log'
    '-Script mt5_feeder.py -Symbol EURUSDm -Models ict -LogName feeder-eurusd.log'
    '-Script mt5_feeder.py -Symbol BTCUSDm -Models none -LogName feeder-btc.log'
    '-Script chart_feeder.py -Symbol GBPUSDm,USDJPYm,AUDUSDm,USDCADm,USDCHFm,NZDUSDm -LogName feeder-fx.log'
    '-Script binance_feeder.py -Symbol BTCUSDT,ETHUSDT,SOLUSDT,BNBUSDT,XRPUSDT -LogName feeder-binance.log'
)
foreach ($f in $feeders) {
    Start-Process powershell.exe -ArgumentList "-NoExit -NoProfile -ExecutionPolicy Bypass -File `"$service`" $f"
}
Write-Host "opened $($feeders.Count) feeder windows"
