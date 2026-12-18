# 右键"使用 PowerShell 以管理员身份运行"执行
# 降低自动化频率以减少 11140 风控暴露（24 号共用出口时尤甚）。
# 只改计划任务触发器与动作路径，不改任何业务数据。
$ErrorActionPreference = 'Continue'
$py = 'D:\software\python\pythonw.exe'
$hub = 'D:\code\AI\multi-ai-hub\hub.py'
$signin = 'D:\code\AI\multi-ai-hub\signin\signin.py'
$dir = 'D:\code\AI\multi-ai-hub'

function Set-DailyTwice($name, $arg, $script, $h1, $m1, $h2, $m2) {
  $t = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
  if (-not $t) { Write-Output "$name : not found"; return }
  $a = New-ScheduledTaskAction -Execute $py -Argument ('"' + $script + '" ' + $arg) -WorkingDirectory $dir
  $tr1 = New-ScheduledTaskTrigger -Daily -At (Get-Date).Date.AddHours($h1).AddMinutes($m1)
  $tr2 = New-ScheduledTaskTrigger -Daily -At (Get-Date).Date.AddHours($h2).AddMinutes($m2)
  Set-ScheduledTask -TaskName $name -Action $a -Trigger @($tr1, $tr2) | Out-Null
  Write-Output "$name : daily twice at ${h1}:${m1} / ${h2}:${m2}"
}

# 签到：每天 1 次（00:10），保留幂等补签兜底；不再每 4 小时全量跑。
Set-DailyTwice 'MultiHubCheckin' 'checkin' $hub 0 10 12 10
# 成长中心轮询：从 6 次/天降到 2 次/天，账号间已有 10-60s 抖动。
Set-DailyTwice 'WorkBuddyGrowthPoll' 'silent-poll' $signin 1 20 13 20
# 自动签到：每天 1 次（00:05），与签到互补，避免重复批量请求。
$t = Get-ScheduledTask -TaskName 'WorkBuddyAutoSignin' -ErrorAction SilentlyContinue
if ($t) {
  $a = New-ScheduledTaskAction -Execute $py -Argument ('"' + $signin + '" silent') -WorkingDirectory $dir
  $tr = New-ScheduledTaskTrigger -Daily -At (Get-Date).Date.AddHours(0).AddMinutes(5)
  Set-ScheduledTask -TaskName 'WorkBuddyAutoSignin' -Action $a -Trigger $tr | Out-Null
  Write-Output 'WorkBuddyAutoSignin : daily at 00:05'
} else { Write-Output 'WorkBuddyAutoSignin : not found' }

Write-Output 'Done. Press Enter to exit.'
Read-Host
