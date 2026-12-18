' 无窗口拉起 multi-ai-hub 网关（hub.py gateway --port 8899）。
' 模式同 start-shim-hidden.vbs：由 wscript 执行，避免控制台窗口与 shell 会话回收。
Option Explicit
Dim sh, fso, py, hub
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

py = "D:\software\python\python.exe"
hub = "D:\code\AI\multi-ai-hub\hub.py"

If fso.FileExists(py) And fso.FileExists(hub) Then
  sh.CurrentDirectory = "D:\code\AI\multi-ai-hub"
  ' 0 = 隐藏窗口，False = 不等待
  sh.Run """" & py & """ """ & hub & """ gateway --port 8899", 0, False
Else
  Dim log
  Set log = fso.OpenTextFile("D:\code\AI\multi-ai-hub\data\gateway-launch-error.log", 8, True)
  log.WriteLine Now & " missing python.exe or hub.py"
  log.Close
End If
