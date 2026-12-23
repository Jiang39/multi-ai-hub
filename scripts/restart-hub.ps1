param()
$ErrorActionPreference = 'Continue'

$dir = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$hub = Join-Path $dir 'hub.py'
$launcher = Join-Path $dir 'scripts\gateway_launcher.py'

# Gateway runs gateway_launcher.py; panel runs hub.py serve.
# Elevated pythonw processes may hide CommandLine, so locate listeners by port.
function Stop-PortOwner([int]$port) {
  $conns = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
  foreach ($c in $conns) {
    $pidToKill = $c.OwningProcess
    if (-not $pidToKill -or $pidToKill -le 0) { continue }
    $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$pidToKill" -ErrorAction SilentlyContinue
    if ($proc -and ($proc.Name -eq 'python.exe' -or $proc.Name -eq 'pythonw.exe')) {
      Stop-Process -Id $pidToKill -Force -ErrorAction SilentlyContinue
      Write-Output ("killed port {0}: {1}" -f $port, $pidToKill)
    }
  }
}

foreach ($n in @('MultiHubGateway','MultiHubPanel')) {
  Stop-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue
  Write-Output ("stopped: " + $n)
}
Stop-PortOwner 8899
Stop-PortOwner 8798

# Fallback: match command line for non-elevated leftovers.
Get-CimInstance Win32_Process | Where-Object {
  ($_.Name -eq 'python.exe' -or $_.Name -eq 'pythonw.exe') -and
  ($_.CommandLine -like "*$hub*" -or $_.CommandLine -like "*$launcher*")
} | ForEach-Object {
  Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
  Write-Output ("killed match: " + $_.ProcessId)
}
Start-Sleep -Seconds 2
foreach ($n in @('MultiHubGateway','MultiHubPanel')) {
  Start-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue
  Write-Output ("started: " + $n)
}
Start-Sleep -Seconds 5
foreach ($p in @(8798,8899)) {
  Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue |
    ForEach-Object { Write-Output ("listening {0}: {1}" -f $p, $_.OwningProcess) }
}
