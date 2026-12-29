@echo off
REM run_exit_reco.bat - weekly holding x stop x take recommendation for EVERY strategy (2026-12-10, system doc 118).
REM   Saturday 13:00 (after the 02:00 setting search and the 07:00 weekend backfill).
REM   real_exit_sweep.py --all : real-account settings for strategies in use, account defaults for the rest
REM   -> db\exit_reco.json (shown when you pick a strategy on the real-account settings screen). Result only.
REM   Manual: double-click (shows the log and pauses) or dashboard Data+Logs [all-strategy exit reco].
setlocal EnableExtensions EnableDelayedExpansion
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
set "OUT=C:\fin\outputs"
if not exist "C:\fin\logs" mkdir "C:\fin\logs"
for /f %%I in ('powershell -NoProfile -Command "Get-Date -Format yyyyMMdd_HHmm"') do set "DT=%%I"
set "LOG=C:\fin\logs\exit_reco_%DT%.log"
set "PYEXE=%OUT%\.venv\Scripts\python.exe"
if not exist "%PYEXE%" set "PYEXE=python"
cd /d "%OUT%"
echo [%date% %time%] exit reco start >> "%LOG%"
"%PYEXE%" -u real_exit_sweep.py --all >> "%LOG%" 2>&1
set "RC=!ERRORLEVEL!"
echo [%date% %time%] exit reco end rc=!RC! >> "%LOG%"
REM [177] weekly rule scorecard (read-only, no orders) -> db\rule_scorecard + telegram. Does not change RC.
"%PYEXE%" -u rule_scorecard.py --notify >> "%LOG%" 2>&1
Forfiles /P "C:\fin\logs" /M exit_reco_*.log /D -60 /C "cmd /c del @file" 2>nul
if /i not "%1"=="auto" ( echo. & type "%LOG%" & echo. & pause )
endlocal & exit /b %RC%
