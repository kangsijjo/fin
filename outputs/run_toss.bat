@echo off
REM run_toss.bat - Toss Securities data collector (2026-12-27, system doc 161). READ-ONLY, no orders.
REM   run_toss.bat daily auto  -> StockAI\TossDaily (weekdays 07:30): last 10 days per stock + 90 min of history backfill
REM   run_toss.bat rank auto   -> StockAI\TossRank  (weekdays 15:40): Toss/market rankings (no history offered)
REM   run_toss.bat backfill    -> history backfill to the end (resumable, run once overnight)
setlocal EnableExtensions EnableDelayedExpansion
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
set "OUT=C:\fin\outputs"
if not exist "%OUT%\logs" mkdir "%OUT%\logs"
for /f %%I in ('powershell -NoProfile -Command "(Get-Date).ToString('yyyyMMdd')"') do set "TODAY=%%I"
set "MODE=%1"
if "!MODE!"=="" set "MODE=status"
set "LOG=%OUT%\logs\toss_!MODE!_!TODAY!.log"
set "PYEXE=%OUT%\.venv\Scripts\python.exe"
if not exist "%PYEXE%" set "PYEXE=python"
cd /d "%OUT%"
if /i "!MODE!"=="daily" (
    "%PYEXE%" -u toss_collector.py daily --backfill-minutes 90 >> "!LOG!" 2>&1
) else (
    "%PYEXE%" -u toss_collector.py !MODE! >> "!LOG!" 2>&1
)
set "RC=!ERRORLEVEL!"
if /i not "%2"=="auto" ( echo. & type "!LOG!" & echo. & pause )
endlocal & exit /b %RC%
