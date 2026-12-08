# Removes the Job Radar dashboard task and its firewall rule. Run in PowerShell opened as administrator:
#   powershell -ExecutionPolicy Bypass -File deploy\windows\uninstall-web-task.ps1
param([int]$Port = 8765)

Stop-ScheduledTask -TaskName "JobRadarWeb" -ErrorAction SilentlyContinue
Unregister-ScheduledTask -TaskName "JobRadarWeb" -Confirm:$false -ErrorAction SilentlyContinue
Get-NetFirewallRule -DisplayName "Job Radar dashboard (Tailscale)" -ErrorAction SilentlyContinue | Remove-NetFirewallRule
# Ending the task ends its cmd loop; the dashboard process itself may outlive it
$listener = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
if ($listener) { Stop-Process -Id $listener.OwningProcess -Force }
Write-Host "Removed the 'JobRadarWeb' task and its firewall rule."
