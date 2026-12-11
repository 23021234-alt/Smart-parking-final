@echo off
cd /d "%~dp0"
"C:\Users\Asus\AppData\Local\Programs\Python\Python311\python.exe" "%~dp0desktop_app.py" --make-icon
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ws = New-Object -ComObject WScript.Shell; $desktop = [Environment]::GetFolderPath('Desktop'); $lnk = $ws.CreateShortcut((Join-Path $desktop 'Smart Parking.lnk')); $lnk.TargetPath = 'C:\Users\Asus\AppData\Local\Programs\Python\Python311\pythonw.exe'; $lnk.Arguments = '\"%~dp0desktop_app.py\"'; $lnk.WorkingDirectory = '%~dp0'; $lnk.IconLocation = '%~dp0app\static\app_icon.ico'; $lnk.Description = 'Smart Parking Desktop'; $lnk.Save()"
echo Da tao shortcut "Smart Parking" tren Desktop thanh cong!
pause
