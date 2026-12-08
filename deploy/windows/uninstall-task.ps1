# Removes the Job Radar scheduled task. Run in PowerShell opened as administrator:
#   powershell -ExecutionPolicy Bypass -File deploy\windows\uninstall-task.ps1
Unregister-ScheduledTask -TaskName "JobRadarTick" -Confirm:$false
Write-Host "Removed scheduled task 'JobRadarTick'."
