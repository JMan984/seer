@echo off
python -m pip install --upgrade pip
python -m pip install -r requirements.txt pyinstaller
python -m PyInstaller --onefile --noconsole --name seer seer.py
echo.
echo done. exe is at dist\seer.exe
pause
