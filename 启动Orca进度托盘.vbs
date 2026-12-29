Option Explicit
Dim shell, files, folder, script, command, quote
Set shell = CreateObject("WScript.Shell")
Set files = CreateObject("Scripting.FileSystemObject")
folder = files.GetParentFolderName(WScript.ScriptFullName)
script = files.BuildPath(folder, "scripts\start-tray.ps1")
If Not files.FileExists(script) Then
    MsgBox "Missing scripts\start-tray.ps1. Please keep the project folder intact.", vbExclamation, "Orca Progress Tray"
    WScript.Quit 1
End If
quote = Chr(34)
command = "powershell.exe -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File " & quote & script & quote
shell.Run command, 0, False
