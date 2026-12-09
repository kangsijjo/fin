@echo off
REM run_trade_plan.bat evening^|preclose - trade preview to Telegram (system doc 110, 2026-12-09).
REM   evening : weekdays 19:00 - tomorrow 09:00 buys/sells per account (after 18:30 signals)
REM   preclose: weekdays 15:10 - today 15:21 sells/aux buys + tomorrow provisional candidates
REM   No orders are ever sent: kiwoom_trader.py / kis_trader.py "plan-next|plan-close" compute only.
REM   trade_plan.py itself skips non-trading days and wrong times (guard), so this file has no date logic.
setlocal EnableExtensions
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"
if not exist "C:\fin\logs" mkdir "C:\fin\logs"
for /f %%I in ('powershell -NoProfile -Command "Get-Date -Format yyyyMMdd"') do set "DT=%%I"
set "LOG=C:\fin\logs\trade_plan_%~1_%DT%.log"
set "PYEXE=.venv\Scripts\python.exe"
if not exist "%PYEXE%" set "PYEXE=python"
"%PYEXE%" -u trade_plan.py %* >> "%LOG%" 2>&1
set "EC=%errorlevel%"
echo [%date% %time%] trade_plan %* EC=%EC% >> "%LOG%"
Forfiles /P "C:\fin\logs" /M trade_plan_*.log /D -30 /C "cmd /c del @file" 2>nul
endlocal & exit /b %EC%
