@echo off
echo Building AntiGravity Chat Manager...
pyinstaller --noconfirm --onefile --windowed --name "AntiGravityChatManager" app.py || exit /b 1
pyinstaller --noconfirm --onefile --console --name "agcm" agcm_cli.py || exit /b 1
echo.
echo Build complete: dist\AntiGravityChatManager.exe (GUI) and dist\agcm.exe (CLI)
