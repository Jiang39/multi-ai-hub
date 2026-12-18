# Right-click "Run with PowerShell 7 (Admin)" to execute
$ErrorActionPreference = 'Continue'
$py = 'D:\software\python\python.exe'
$hub = 'D:\code\AI\multi-ai-hub\hub.py'
$dir = 'D:\code\AI\multi-ai-hub'

# 1. MultiHubSync: every 10 minutes (fast account onboarding)
$n1 = 'MultiHubSync'
$t1 = Get-ScheduledTask -TaskName $n1 -ErrorAction SilentlyContinue
if ($t1) {
  $a = New-ScheduledTaskAction -Execute $py -Argument ('"' + $hub + '" sync') -WorkingDirectory $dir
  $tr = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 10)
  Set-ScheduledTask -TaskName $n1 -Action $a -Trigger $tr | Out-Null
  Write-Output "$n1 : interval -> 10 minutes"
} else { Write-Output "$n1 : not found" }

# 2. MultiHubCheckin: every 4 hours (match legacy multi-point schedule, idempotent)
$n2 = 'MultiHubCheckin'
$t2 = Get-ScheduledTask -TaskName $n2 -ErrorAction SilentlyContinue
if ($t2) {
  $a = New-ScheduledTaskAction -Execute $py -Argument ('"' + $hub + '" checkin') -WorkingDirectory $dir
  $tr = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Hours 4)
  Set-ScheduledTask -TaskName $n2 -Action $a -Trigger $tr | Out-Null
  Write-Output "$n2 : interval -> 4 hours"
} else { Write-Output "$n2 : not found" }

Write-Output "Done. Press Enter to exit."
Read-Host
