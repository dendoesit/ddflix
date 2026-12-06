' Starts the DDflix light-copy worker hidden (no console window) at logon. One instance only (the worker locks itself).
Set fso = CreateObject("Scripting.FileSystemObject")
here = fso.GetParentFolderName(WScript.ScriptFullName)
pyw = CreateObject("WScript.Shell").ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\Programs\Python\Python39\pythonw.exe"
CreateObject("WScript.Shell").Run """" & pyw & """ """ & here & "\lite_worker.py""", 0, False
