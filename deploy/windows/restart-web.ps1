<#
  Restart the Job Radar dashboard service so it runs the current code, e.g. after a `git pull` (its `uv run` also
  installs changed dependencies). No administrator needed: it asks the dashboard to exit (only allowed from this
  machine), and the service starts it again about 15 seconds later.
    powershell -ExecutionPolicy Bypass -File deploy\windows\restart-web.ps1
#>
param([int]$Port = 8765)

$old = (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1).OwningProcess
if (-not $old) {
    Write-Host "Nothing is listening on port $Port. Start the dashboard with: Start-ScheduledTask -TaskName JobRadarWeb"
    exit 1
}
try {
    Invoke-WebRequest -UseBasicParsing -Method Post -Uri "http://127.0.0.1:$Port/admin/restart" -TimeoutSec 15 | Out-Null
} catch {
    # A dashboard from before /admin/restart existed: restarting the task makes its loop replace the old process.
    Stop-ScheduledTask -TaskName JobRadarWeb -ErrorAction SilentlyContinue
    Start-ScheduledTask -TaskName JobRadarWeb
}
foreach ($i in 1..60) {
    Start-Sleep -Seconds 1
    $now = (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1).OwningProcess
    if ($now -and $now -ne $old) {
        Write-Host "The dashboard restarted with the current code (process $old -> $now)."
        exit 0
    }
}
Write-Host "The dashboard hasn't come back within a minute; see data\web.log."
exit 1
