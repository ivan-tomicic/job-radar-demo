<#
  Job Radar background job for Windows (Task Scheduler): runs `uv run jobradar tick` every 20 minutes,
  catches up after sleep, runs on battery, never starts a second copy while one is running.

  Run from the repo root, in PowerShell opened as administrator (registering the hidden mode, or replacing an
  existing task, needs it):   powershell -ExecutionPolicy Bypass -File deploy\windows\install-task.ps1
  Output goes to data\tick.log.

  -Interactive : run only while you're logged in (use this if the log shows Claude login errors; the default
                 "S4U" mode runs hidden even when you're logged out, but can't use secrets stored per login session).
#>
param([int]$Minutes = 20, [switch]$Interactive)

$ErrorActionPreference = "Stop"
$repo = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$uv = (Get-Command uv).Source
$data = Join-Path $repo "data"
New-Item -ItemType Directory -Force -Path $data | Out-Null
$log = Join-Path $data "tick.log"

# cmd /c "set PYTHONUTF8=1&& "uv.exe" run --quiet jobradar tick >> "...\data\tick.log" 2>&1"
# PYTHONUTF8=1: Python writes the log in UTF-8 (the default ANSI code page can't encode č, ć, đ).
$inner = "/c `"set PYTHONUTF8=1&& `"$uv`" run --quiet jobradar tick >> `"$log`" 2>&1`""
if ($Interactive) {
    # conhost --headless keeps the console window from flashing up every 20 minutes
    $action = New-ScheduledTaskAction -Execute "conhost.exe" -Argument "--headless cmd.exe $inner" -WorkingDirectory $repo
    $principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
} else {
    $action = New-ScheduledTaskAction -Execute "cmd.exe" -Argument $inner -WorkingDirectory $repo
    $principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType S4U -RunLevel Limited
}
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes $Minutes)
# -Priority 6 = normal. At Task Scheduler's default (7) Windows treats the task as background work: with RAM nearly full,
# a tick took many minutes and the Claude CLI missed its 60 s startup window ("Control request timeout: initialize").
# Under the same memory pressure, priority 6 ran `jobradar doctor` in ~20 s, like a normal terminal.
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 2) -Priority 6

Register-ScheduledTask -TaskName "JobRadarTick" -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
    -Description "Job Radar: scrape job sources, rate matches with Claude, email alerts (every $Minutes min)" -Force | Out-Null
Write-Host "Installed scheduled task 'JobRadarTick' (every $Minutes min). Log: $log"
