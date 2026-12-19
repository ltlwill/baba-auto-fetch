@echo off
rem Stop the collector console service (does NOT delete any data)
cd /d "%~dp0"

powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Where-Object { $_.CommandLine -match 'ui[\\/]server\.py' } | ForEach-Object { Write-Output ('Stopping PID ' + $_.ProcessId + ' : ' + $_.CommandLine); Stop-Process -Id $_.ProcessId -Force }"

echo.
echo Done. If nothing was printed above, the service was not running.
echo Note: a running collection task is a separate process and is NOT killed.
echo To stop a task too, use the Stop button in the web UI before stopping the service.
pause
