param()
$ErrorActionPreference = 'Continue'
foreach ($n in @('MultiHubGateway','MultiHubPanel')) {
  Stop-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue
  Write-Output ("stopped: " + $n)
}
Get-CimInstance Win32_Process | Where-Object { ($_.Name -eq 'python.exe' -or $_.Name -eq 'pythonw.exe') -and ($_.CommandLine -like '*multi-ai-hub*hub.py*') } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue; Write-Output ("killed: " + $_.ProcessId) }
Start-Sleep -Seconds 2
foreach ($n in @('MultiHubGateway','MultiHubPanel')) {
  Start-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue
  Write-Output ("started: " + $n)
}
Start-Sleep -Seconds 5
Get-CimInstance Win32_Process | Where-Object { ($_.Name -eq 'python.exe' -or $_.Name -eq 'pythonw.exe') -and ($_.CommandLine -like '*multi-ai-hub*hub.py*') } | ForEach-Object { Write-Output ("PID " + $_.ProcessId + ": " + $_.CommandLine) }
