@echo off
rem Build a standalone Windows release: dist\ShutterTester-<version>-win64.zip
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" python -m venv .venv
".venv\Scripts\python.exe" -m pip install -q -r requirements.txt pyinstaller || exit /b 1

".venv\Scripts\pyinstaller.exe" --noconfirm --clean --windowed --name ShutterTester ^
  --collect-data _sounddevice_data --collect-binaries _sounddevice_data ^
  shutter_gui.py || exit /b 1

for /f "tokens=2 delims==\" %%v in ('findstr /b "__version__" shutter_gui.py') do set VER=%%v
set VER=%VER: =%
set VER=%VER:"=%
copy /y README.md dist\ShutterTester\README.md >nul
copy /y LICENSE dist\ShutterTester\LICENSE.txt >nul
powershell -NoProfile -Command "Compress-Archive -Force -Path dist\ShutterTester -DestinationPath dist\ShutterTester-%VER%-win64.zip"
echo Built dist\ShutterTester-%VER%-win64.zip
