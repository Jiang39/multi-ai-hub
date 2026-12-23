# Run in an elevated PowerShell (Run as Administrator).
# Daily sign-in: trigger at 03:00, execution limit 4h30m.
# The sign-in script itself spreads each account to a random slot within 03:00-07:00.
# Paths are derived from this script's location, so no machine-specific absolute paths.
$ErrorActionPreference = 'Stop'
$dir = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$signin = Join-Path $dir 'signin\signin.py'
if (-not (Test-Path $signin)) { Write-Output ("signin.py not found: " + $signin); exit 1 }

$pythonCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $pythonCmd) { Write-Output "python not found in PATH"; exit 1 }
$python = $pythonCmd.Source
$pythonw = Join-Path (Split-Path -Parent $python) 'pythonw.exe'
if (-not (Test-Path $pythonw)) { $pythonw = $python }

$n = 'WorkBuddyAutoSignin'
$t = Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue
if (-not $t) { Write-Output "$n : task not found"; exit 1 }

$a = New-ScheduledTaskAction -Execute $pythonw -Argument ('"' + $signin + '" silent') -WorkingDirectory $dir
$tr = New-ScheduledTaskTrigger -Daily -At '03:00'
$s = New-ScheduledTaskSettingsSet -StartWhenAvailable `
  -ExecutionTimeLimit (New-TimeSpan -Hours 4 -Minutes 30) `
  -RestartCount 1 -RestartInterval (New-TimeSpan -Minutes 5)
Set-ScheduledTask -TaskName $n -Action $a -Trigger $tr -Settings $s | Out-Null

$t2 = Get-ScheduledTask -TaskName $n
Write-Output ("$n : trigger=" + $t2.Triggers[0].StartBoundary + " limit=" + $t2.Settings.ExecutionTimeLimit)
Write-Output 'Done.'
