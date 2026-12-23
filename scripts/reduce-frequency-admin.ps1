# Run in an elevated PowerShell (right-click -> Run with PowerShell as Administrator).
# Lower automation frequency to reduce rate-limit exposure.
# Only changes scheduled task triggers/actions; no business data is touched.
# Paths are derived from this script's location, so no machine-specific absolute paths.
$ErrorActionPreference = 'Continue'
$dir = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$hub = Join-Path $dir 'hub.py'
$signin = Join-Path $dir 'signin\signin.py'

$pythonCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $pythonCmd) { Write-Output "python not found in PATH"; exit 1 }
$python = $pythonCmd.Source
$pythonw = Join-Path (Split-Path -Parent $python) 'pythonw.exe'
if (-not (Test-Path $pythonw)) { $pythonw = $python }

function Set-DailyTwice($name, $arg, $script, $h1, $m1, $h2, $m2) {
  $t = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
  if (-not $t) { Write-Output "$name : not found"; return }
  $a = New-ScheduledTaskAction -Execute $pythonw -Argument ('"' + $script + '" ' + $arg) -WorkingDirectory $dir
  $tr1 = New-ScheduledTaskTrigger -Daily -At (Get-Date).Date.AddHours($h1).AddMinutes($m1)
  $tr2 = New-ScheduledTaskTrigger -Daily -At (Get-Date).Date.AddHours($h2).AddMinutes($m2)
  Set-ScheduledTask -TaskName $name -Action $a -Trigger @($tr1, $tr2) | Out-Null
  Write-Output "$name : daily twice at ${h1}:${m1} / ${h2}:${m2}"
}

# Checkin: twice daily (00:10), keep idempotent backfill; no longer every 4h.
Set-DailyTwice 'MultiHubCheckin' 'checkin' $hub 0 10 12 10
# Growth poll: down from 6/day to 2/day, accounts already have 10-60s jitter.
Set-DailyTwice 'WorkBuddyGrowthPoll' 'silent-poll' $signin 1 20 13 20
# Auto sign-in: daily at 03:00, matching the 03:00-07:00 spread window.
# NOTE: keep this in sync with spread-signin-window-admin.ps1; both set the same task.
$t = Get-ScheduledTask -TaskName 'WorkBuddyAutoSignin' -ErrorAction SilentlyContinue
if ($t) {
  $a = New-ScheduledTaskAction -Execute $pythonw -Argument ('"' + $signin + '" silent') -WorkingDirectory $dir
  $tr = New-ScheduledTaskTrigger -Daily -At '03:00'
  $s = New-ScheduledTaskSettingsSet -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Hours 4 -Minutes 30)
  Set-ScheduledTask -TaskName 'WorkBuddyAutoSignin' -Action $a -Trigger $tr -Settings $s | Out-Null
  Write-Output 'WorkBuddyAutoSignin : daily at 03:00'
} else { Write-Output 'WorkBuddyAutoSignin : not found' }

Write-Output 'Done. Press Enter to exit.'
Read-Host
