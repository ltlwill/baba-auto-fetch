' Start the Alibaba collector console in the background (no console window).
' Double-click this file to start. Output goes to logs\ui_server.log
' To stop: click "Stop Service" in the web UI, or double-click stop_ui.bat
' Arguments are passed through to ui\server.py, e.g. --no-browser / --port 8766
' --quiet suppresses the message box (used by the logon auto-start task)
Option Explicit

Dim sh, fso, base, args, cmd, i, quiet
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

base = fso.GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = base

args = ""
quiet = False
For i = 0 To WScript.Arguments.Count - 1
  If LCase(WScript.Arguments(i)) = "--quiet" Then
    quiet = True
  Else
    args = args & " " & WScript.Arguments(i)
  End If
Next

' 0 = hidden window, False = do not wait
cmd = "cmd /c ""start_ui.bat" & args & " > logs\ui_server.log 2>&1"""
sh.Run cmd, 0, False

If Not quiet Then
  WScript.Echo "Collector console started in background: http://127.0.0.1:8765/"
  WScript.Echo "Log file: logs\ui_server.log"
  WScript.Echo "To stop: click the Stop Service button in the UI, or run stop_ui.bat"
End If
