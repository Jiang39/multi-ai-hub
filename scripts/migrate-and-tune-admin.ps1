# 右键"使用 PowerShell 以管理员身份运行"执行
# 一次性完成：项目路径迁移（旧 -> D:\code\AI\multi-ai-hub）+ 计划任务降频。
# 前置：项目目录已复制到 D:\code\AI\multi-ai-hub，且脚本内路径已批量替换。
# 影响：会停止并重新注册 7 个计划任务（短暂中断面板/网关/签到）；不删除任何数据。
$ErrorActionPreference = 'Stop'
$py = 'D:\software\python\pythonw.exe'
$dir = 'D:\code\AI\multi-ai-hub'
$hub = Join-Path $dir 'hub.py'
$signin = Join-Path $dir 'signin\signin.py'
$renew = Join-Path $dir 'scripts\refresh-accounts-external.py'
$wd = Get-Location

function Set-Task($name, $script, $arg, $triggers) {
  $t = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
  if (-not $t) { Write-Output "$name : task missing, skip"; return }
  Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
  $a = New-ScheduledTaskAction -Execute $py -Argument ('"' + $script + '" ' + $arg) -WorkingDirectory $dir
  if ($triggers) { Set-ScheduledTask -TaskName $name -Action $a -Trigger $triggers | Out-Null }
  else { Set-ScheduledTask -TaskName $name -Action $a | Out-Null }
  Write-Output "$name : path updated"
}

# 每日两次触发器（降频）
$d1 = New-ScheduledTaskTrigger -Daily -At (Get-Date).Date.AddHours(0).AddMinutes(10)
$d2 = New-ScheduledTaskTrigger -Daily -At (Get-Date).Date.AddHours(12).AddMinutes(10)
$g1 = New-ScheduledTaskTrigger -Daily -At (Get-Date).Date.AddHours(1).AddMinutes(20)
$g2 = New-ScheduledTaskTrigger -Daily -At (Get-Date).Date.AddHours(13).AddMinutes(20)
$s1 = New-ScheduledTaskTrigger -Daily -At (Get-Date).Date.AddHours(0).AddMinutes(5)

Write-Output '== 1. 停所有相关任务 =='
foreach ($n in @('MultiHubCheckin','MultiHubGateway','MultiHubPanel','MultiHubSync',
                 'WorkBuddyAutoSignin','WorkBuddyGrowthPoll','WorkBuddyTokenRenew')) {
  Stop-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue
  Write-Output "stopped: $n"
}
Start-Sleep -Seconds 2

Write-Output '== 2. 停旧进程（避免旧路径进程占用）=='
Get-CimInstance Win32_Process | Where-Object {
  ($_.Name -eq 'python.exe' -or $_.Name -eq 'pythonw.exe') -and
  ($_.CommandLine -like '*temp2*multi-ai-hub*hub.py*' -or $_.CommandLine -like '*temp2*signin.py*')
} | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue; Write-Output ("killed PID " + $_.ProcessId) }

Write-Output '== 3. 更新 7 个任务路径 + 降频 =='
Set-Task 'MultiHubCheckin'      $hub    'checkin'              @($d1, $d2)
Set-Task 'MultiHubGateway'      $hub    'gateway --port 8899'  $null
Set-Task 'MultiHubPanel'        $hub    'serve --port 8798'    $null
Set-Task 'MultiHubSync'         $hub    'sync'                 $null
Set-Task 'WorkBuddyAutoSignin'  $signin 'silent'               $s1
Set-Task 'WorkBuddyGrowthPoll'  $signin 'silent-poll'          @($g1, $g2)
Set-Task 'WorkBuddyTokenRenew'  $renew  ''                     $null

Write-Output '== 4. 启动服务 =='
foreach ($n in @('MultiHubGateway','MultiHubPanel')) {
  Start-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue
  Write-Output "started: $n"
}
Write-Output '== 完成。验证：访问 http://127.0.0.1:8798/ =='
