# 以管理员权限重启 8899 网关为隧道模式（通过 gateway_launcher.py 在进程内注入环境变量）。
$ErrorActionPreference = 'Stop'
$old = Get-NetTCPConnection -LocalPort 8899 -State Listen -ErrorAction SilentlyContinue
if ($old) {
    foreach ($procId in ($old.OwningProcess | Select-Object -Unique)) {
        Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue
    }
}
Start-Sleep -Seconds 2

Start-Process -FilePath 'D:\software\python\pythonw.exe' `
    -ArgumentList 'D:\code\AI\multi-ai-hub\scripts\gateway_launcher.py' `
    -WorkingDirectory 'D:\code\AI\multi-ai-hub' -WindowStyle Hidden | Out-Null

# 同步更新计划任务，保证下次登录/触发时也走 launcher（隧道模式）
$taskAction = New-ScheduledTaskAction `
    -Execute 'D:\software\python\pythonw.exe' `
    -Argument '"D:\code\AI\multi-ai-hub\scripts\gateway_launcher.py"' `
    -WorkingDirectory 'D:\code\AI\multi-ai-hub'
Set-ScheduledTask -TaskName MultiHubGateway -Action $taskAction | Out-Null

Start-Sleep -Seconds 4
Get-NetTCPConnection -LocalPort 8899 -State Listen -ErrorAction SilentlyContinue |
    Select-Object LocalAddress, LocalPort, OwningProcess
