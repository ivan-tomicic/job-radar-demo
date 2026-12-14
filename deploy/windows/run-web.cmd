@echo off
rem Keeps the Job Radar dashboard running. The "JobRadarWeb" task (install-web-task.ps1) starts this at boot:
rem   run-web.cmd <path to uv.exe> <host> <port>
rem When the dashboard stops (a crash, or restart-web.ps1 to load new code), it starts again 15 seconds later.
rem `python -m jobradar.cli` instead of the jobradar.exe launcher: a running dashboard then never locks jobradar.exe,
rem which uv has to rewrite whenever the dependencies change (the background job's `uv run` would fail meanwhile).
setlocal
cd /d "%~dp0..\.."
set PYTHONUTF8=1
:loop
rem A dashboard left behind by a stopped task (stopping the task ends this loop, not the Python process) still holds
rem the port: end it first, so this loop's dashboard can start.
powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort %3 -State Listen -ErrorAction SilentlyContinue | ForEach-Object { Get-Process -Id $_.OwningProcess -ErrorAction SilentlyContinue } | Where-Object { $_.Name -eq 'python' } | Stop-Process -Force -ErrorAction SilentlyContinue" >nul 2>&1
>>data\web.log echo [%date% %time%] starting the dashboard on %2:%3
>>data\web.log 2>&1 "%~1" run --quiet python -m jobradar.cli serve --host %2 --port %3 --no-scheduler
>>data\web.log echo [%date% %time%] the dashboard stopped (exit code %errorlevel%), restarting in 15 seconds
ping -n 16 127.0.0.1 >nul
goto loop
