@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    py -3 -m venv .venv 2>nul || python -m venv .venv
)

".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt pyinstaller

set EXTRA_DATA=
if exist "aria2c.exe" (
    set EXTRA_DATA=--add-binary "aria2c.exe;."
)

".venv\Scripts\pyinstaller.exe" --noconfirm --onefile --windowed --name OneDriveTurbo %EXTRA_DATA% main.py

echo.
echo Ejecutable generado en: dist\OneDriveTurbo.exe
pause
