<#
  Job Radar dashboard for Windows: starts `jobradar serve` at boot (no login needed) and keeps it running, reachable
  from your devices on Tailscale like the *arr apps: http://<this PC's Tailscale name>:8765

  It listens on every network interface, but the firewall rule below only lets in Tailscale addresses, so your LAN
  and the internet can't reach it. The dashboard has no login of its own: anyone on your tailnet can use it.
  Scraping stays with the background job (install-task.ps1); the dashboard doesn't run its own scheduler.

  Run from the repo root, in PowerShell opened as administrator:
    powershell -ExecutionPolicy Bypass -File deploy\windows\install-web-task.ps1
  Log: data\web.log · load new code: deploy\windows\restart-web.ps1 · remove: deploy\windows\uninstall-web-task.ps1

  -Interactive : no administrator needed. Runs while you're logged in (from login on; with automatic login that's
                 right after every restart). Without administrator rights the firewall rule is skipped: Tailscale's
                 own "Tailscale-In" rule already lets tailnet traffic in, and your LAN stays blocked while it's a
                 Public network.
#>
param([int]$Port = 8765, [string]$BindHost = "0.0.0.0", [switch]$Interactive)

$ErrorActionPreference = "Stop"
$repo = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$uv = (Get-Command uv).Source
$runner = Join-Path $PSScriptRoot "run-web.cmd"
New-Item -ItemType Directory -Force -Path (Join-Path $repo "data") | Out-Null

# cmd /c ""...\run-web.cmd" "...\uv.exe" 0.0.0.0 8765"; run-web.cmd restarts the dashboard whenever it exits
$inner = "/c `"`"$runner`" `"$uv`" $BindHost $Port`""
$user = "$env:USERDOMAIN\$env:USERNAME"
if ($Interactive) {
    # conhost --headless: no console window on your desktop
    $action = New-ScheduledTaskAction -Execute "conhost.exe" -Argument "--headless cmd.exe $inner" -WorkingDirectory $repo
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
} else {
    # S4U: runs at boot whether or not you log in (needs administrator to register)
    $action = New-ScheduledTaskAction -Execute "cmd.exe" -Argument $inner -WorkingDirectory $repo
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType S4U -RunLevel Limited
    $trigger = New-ScheduledTaskTrigger -AtStartup
}
# No time limit (it's a server), one copy only, normal priority (see install-task.ps1), retried if the task itself fails
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -Priority 6 -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName "JobRadarWeb" -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
    -Description "Job Radar dashboard on port $Port, reachable over Tailscale" -Force | Out-Null

# Tailscale's address ranges only (IPv4 100.64.0.0/10, IPv6 fd7a:115c:a1e0::/48)
$rule = "Job Radar dashboard (Tailscale)"
try {
    Get-NetFirewallRule -DisplayName $rule -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    New-NetFirewallRule -DisplayName $rule -Direction Inbound -Action Allow -Protocol TCP -LocalPort $Port `
        -RemoteAddress "100.64.0.0/10", "fd7a:115c:a1e0::/48" -Profile Any | Out-Null
} catch {
    if (-not $Interactive) { throw }
    Write-Host "Skipped the firewall rule (needs administrator); Tailscale's own rule lets tailnet traffic in."
}

Start-ScheduledTask -TaskName "JobRadarWeb"
Write-Host "Installed and started 'JobRadarWeb' (port $Port, over Tailscale). Log: $(Join-Path $repo 'data\web.log')"
