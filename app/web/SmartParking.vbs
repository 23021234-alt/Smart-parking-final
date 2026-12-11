Set fso = CreateObject("Scripting.FileSystemObject")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = dir
sh.Run """C:\Users\Asus\AppData\Local\Programs\Python\Python311\pythonw.exe"" """ & dir & "\desktop_app.py""", 0, False
