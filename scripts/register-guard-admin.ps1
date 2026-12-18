$ErrorActionPreference = 'Stop'
$hub = 'D:\code\AI\multi-ai-hub\hub.py'
$dir = 'D:\code\AI\multi-ai-hub'
$py  = 'D:\software\python\pythonw.exe'
if (-not (Test-Path $py)) { throw "pythonw not found: $py" }
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero)
$trig = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
foreach ($spec in @(@('MultiHubPanel','serve --port 8798'), @('MultiHubGateway','gateway --port 8899'))) {
  $name = $spec[0]; $args = $spec[1]
  if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) { Write-Output "$name exists, skipped"; continue }
  $a = New-ScheduledTaskAction -Execute $py -Argument ('"' + $hub + '" ' + $args) -WorkingDirectory $dir
  Register-ScheduledTask -TaskName $name -Action $a -Trigger $trig -Settings $settings -Description "Multi-AI Hub auto-restart: $name" | Out-Null
  Write-Output "$name created"
}
Write-Output 'Done. Verify: python hub.py status --service'
