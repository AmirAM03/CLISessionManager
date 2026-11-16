@echo off
echo Building agcm (AntiGravity Chat Manager)...
pyinstaller --noconfirm --onefile --console --name "agcm" --icon NONE ^
  --add-data "agcm\web\static;agcm\web\static" ^
  --exclude-module tkinter --exclude-module customtkinter --exclude-module rich ^
  agcm_app.py || exit /b 1
echo.
echo Build complete: dist\agcm.exe
