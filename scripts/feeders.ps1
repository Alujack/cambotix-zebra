# Starts all feeders by hand in one Windows Terminal window, one tab each. Nothing starts them on its own any more
# (the "Cambotix Zebra Feeder*" scheduled tasks are disabled). Close a tab to stop that feeder; close the window to stop all.
#
#   .\feeders            (from the repo root; or: powershell -ExecutionPolicy Bypass -File scripts\feeders.ps1)
#
# Each tab runs scripts\feeder_service.ps1, which also waits for Docker / the analyzer and restarts its feeder if it exits.
# Logs still go to .local\<log>. A feeder that is already running elsewhere just says so and leaves its tab open.
$service = Join-Path $PSScriptRoot 'feeder_service.ps1'

$feeders = @(
    @{ Title = 'Gold CRT';  Args = '-Script mt5_feeder.py -Symbol XAUUSDm -Models crt -LogName feeder.log' }
    @{ Title = 'EURUSD ICT'; Args = '-Script mt5_feeder.py -Symbol EURUSDm -Models ict -LogName feeder-eurusd.log' }
    @{ Title = 'BTC chart'; Args = '-Script mt5_feeder.py -Symbol BTCUSDm -Models none -LogName feeder-btc.log' }
    @{ Title = 'FX majors'; Args = '-Script chart_feeder.py -Symbol GBPUSDm,USDJPYm,AUDUSDm,USDCADm,USDCHFm,NZDUSDm -LogName feeder-fx.log' }
    @{ Title = 'Binance';   Args = '-Script binance_feeder.py -Symbol BTCUSDT,ETHUSDT,SOLUSDT,BNBUSDT,XRPUSDT -LogName feeder-binance.log' }
)

$tabs = foreach ($f in $feeders) {
    "new-tab --title `"$($f.Title)`" --suppressApplicationTitle powershell.exe -NoExit -NoProfile -ExecutionPolicy Bypass -File `"$service`" $($f.Args)"
}

if (Get-Command wt.exe -ErrorAction SilentlyContinue) {
    Start-Process wt.exe -ArgumentList ('-w new ' + ($tabs -join ' ; '))
} else {
    # No Windows Terminal: one PowerShell window per feeder instead.
    foreach ($f in $feeders) {
        Start-Process powershell.exe -ArgumentList "-NoExit -NoProfile -ExecutionPolicy Bypass -File `"$service`" $($f.Args)"
    }
}
Write-Host "started $($feeders.Count) feeders in a new terminal window"
