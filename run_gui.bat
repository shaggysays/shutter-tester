@echo off
rem Launch the shutter tester GUI (creates the venv on first run)
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
  python -m venv .venv
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt
)
start "" ".venv\Scripts\pythonw.exe" shutter_gui.py
