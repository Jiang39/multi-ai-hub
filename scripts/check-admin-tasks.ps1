$id = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($id)
"IsAdmin=$($principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator))"
Get-ScheduledTask -TaskName MultiHubGateway,MultiHubPanel | ForEach-Object {
    $info = Get-ScheduledTaskInfo -TaskName $_.TaskName
    "{0}: state={1} lastRun={2} lastResult={3}" -f $_.TaskName, $_.State, $info.LastRunTime, $info.LastTaskResult
}
