@echo off
echo Building CLISessionManager...
pyinstaller --noconfirm --onefile --console --name "clisessionmanager" --icon NONE ^
  --add-data "clisessionmanager\web\static;clisessionmanager\web\static" ^
  --exclude-module tkinter --exclude-module customtkinter --exclude-module rich ^
  clisessionmanager_app.py || exit /b 1
echo.
echo Build complete: dist\clisessionmanager.exe
