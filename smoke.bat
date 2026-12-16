@echo off
cd /d %~dp0
set SEER_SMOKE=1
python seer.py > smoke.log 2>&1
if %errorlevel%==0 (echo PY_CLEAN >> smoke.log) else (echo PY_FAIL >> smoke.log)
if exist dist\seer.exe (dist\seer.exe > exelog.txt 2>&1
if %errorlevel%==0 (echo EXE_CLEAN >> exelog.txt) else (echo EXE_FAIL >> exelog.txt))
