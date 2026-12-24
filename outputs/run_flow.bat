@echo off
REM run_flow.bat - real-time supply/demand map (2026-12-23, system doc 152). READ-ONLY quotes, no orders.
REM   Task "StockAI\FlowMap": trading days 09:02-15:34 every 2 minutes. flow_map.py skips by itself outside the window.
REM   Kiwoom data key (.env KIWOOM_DATA_APP_KEY, else the real-account key for quotes only).
setlocal EnableExtensions EnableDelayedExpansion
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
set "OUT=C:\fin\outputs"
if not exist "%OUT%\logs" mkdir "%OUT%\logs"
for /f %%I in ('powershell -NoProfile -Command "(Get-Date).ToString('yyyyMMdd')"') do set "TODAY=%%I"
set "LOG=%OUT%\logs\flow_!TODAY!.log"
set "PYEXE=%OUT%\.venv\Scripts\python.exe"
if not exist "%PYEXE%" set "PYEXE=python"
cd /d "%OUT%"
"%PYEXE%" -u flow_map.py >> "!LOG!" 2>&1
set "RC=!ERRORLEVEL!"
if /i not "%1"=="auto" ( echo. & type "!LOG!" & echo. & pause )
endlocal & exit /b %RC%
