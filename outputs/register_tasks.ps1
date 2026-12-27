# register_tasks.ps1
# Stock AI Task Scheduler Registration

$ErrorActionPreference = 'Stop'

try {
    if (-not (New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        Write-Host "[ERROR] Not Administrator. Right-click register_tasks.bat -> Run as administrator." -ForegroundColor Red
        exit 1
    }

    if (-not (Test-Path "C:\fin\logs")) { New-Item -ItemType Directory -Path "C:\fin\logs" | Out-Null }

    $user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Highest

    # [2026-10-09] Power condition: allow start/continue on battery for EVERY task.
    # Default settings = "start only on AC power". On battery each trigger was refused
    # (LastTaskResult 0x800710E0) and all missed jobs fired in one burst when AC returned
    # (10-09: 07:45/08:50/09:00/09:05/09:15/09:20 jobs all ran at 11:02).
    # Splatted into every New-ScheduledTaskSettingsSet @pw below. Legacy root KIS_* tasks:
    # use fix_task_power.bat (patches existing tasks in place).
    $pw = @{ AllowStartIfOnBatteries = $true; DontStopIfGoingOnBatteries = $true }

    # 1. Data collector scheduler: at logon + daily 06:10 (crash recovery)
    Write-Host "[1/3] Registering data collector scheduler..."
    $a1 = New-ScheduledTaskAction -Execute "C:\fin\outputs\start_scheduler.bat"
    $t1a = New-ScheduledTaskTrigger -AtLogOn
    $t1b = New-ScheduledTaskTrigger -Daily -At "06:10"
    $s1  = New-ScheduledTaskSettingsSet @pw `
               -MultipleInstances IgnoreNew `
               -ExecutionTimeLimit ([TimeSpan]::Zero) `
               -StartWhenAvailable
    Register-ScheduledTask -TaskName "StockAI\Scheduler" `
        -Action $a1 -Trigger $t1a,$t1b -Settings $s1 -Principal $principal -Force | Out-Null
    Write-Host "[OK] StockAI\Scheduler (at logon + daily 06:10)" -ForegroundColor Green

    # 2. Live signal detection: weekdays 18:30, run missed tasks on wake
    Write-Host "[2/3] Registering live signal detection..."
    $a2 = New-ScheduledTaskAction -Execute "C:\fin\outputs\run_live_signal.bat"
    $t2  = New-ScheduledTaskTrigger -Weekly `
               -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At "18:30"
    $s2  = New-ScheduledTaskSettingsSet @pw `
               -StartWhenAvailable `
               -ExecutionTimeLimit (New-TimeSpan -Hours 2)
    Register-ScheduledTask -TaskName "StockAI\LiveSignal" `
        -Action $a2 -Trigger $t2 -Settings $s2 -Principal $principal -Force | Out-Null
    Write-Host "[OK] StockAI\LiveSignal (weekdays 18:30, runs on wake if missed)" -ForegroundColor Green

    # 3. Weekly profit report: Sunday 09:00, run missed tasks on wake
    Write-Host "[3/6] Registering weekly report..."
    $a3 = New-ScheduledTaskAction -Execute "C:\fin\outputs\run_paper_audit.bat"
    $t3  = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Sunday -At "09:00"
    $s3  = New-ScheduledTaskSettingsSet @pw `
               -StartWhenAvailable `
               -ExecutionTimeLimit (New-TimeSpan -Hours 1)
    Register-ScheduledTask -TaskName "StockAI\PaperAudit" `
        -Action $a3 -Trigger $t3 -Settings $s3 -Principal $principal -Force | Out-Null
    Write-Host "[OK] StockAI\PaperAudit (Sunday 09:00, runs on wake if missed)" -ForegroundColor Green

    # 4. KIS live signal: weekdays 18:31 (1 min after kiwoom signal)
    Write-Host "[4/6] Registering KIS live signal..."
    $a4 = New-ScheduledTaskAction -Execute "C:\fin\outputs\run_kis_signal.bat"
    $t4  = New-ScheduledTaskTrigger -Weekly `
               -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At "18:31"
    $s4  = New-ScheduledTaskSettingsSet @pw `
               -StartWhenAvailable `
               -ExecutionTimeLimit (New-TimeSpan -Hours 2)
    Register-ScheduledTask -TaskName "StockAI\KisSignal" `
        -Action $a4 -Trigger $t4 -Settings $s4 -Principal $principal -Force | Out-Null
    Write-Host "[OK] StockAI\KisSignal (weekdays 18:31, runs on wake if missed)" -ForegroundColor Green

    # 5. KIS trader: AM(09:01 stop매도+매수) / PM(15:21 만기매도=마감 동시호가) 분리.
    #    [2026-07-17] 만기 매도를 종가 청산(백테스트 가정)과 정합시키기 위해 PM 트리거
    #    신설 + am/pm 명시 인자(지연복구 가드는 kis_trader.py daily-am/pm 내부).
    Write-Host "[5/6] Registering KIS trader (AM/PM split)..."
    Unregister-ScheduledTask -TaskName "KisTrader" -TaskPath "\StockAI\" -Confirm:$false -ErrorAction SilentlyContinue
    # [2026-07-21] RestartOnFailure: bat 재시도 루프(5분x2)의 OS 레벨 백스톱 —
    # bat 프로세스 자체가 못 뜨거나 강제종료돼 exit!=0 인 경우 스케줄러가 재시작.
    # 매수는 orders CSV 멱등키, 매도는 재계산이라 재실행 안전(설계 확인됨).
    $s5  = New-ScheduledTaskSettingsSet @pw `
               -MultipleInstances IgnoreNew `
               -StartWhenAvailable `
               -RestartCount 2 -RestartInterval (New-TimeSpan -Minutes 5) `
               -ExecutionTimeLimit (New-TimeSpan -Hours 2)
    $a5a = New-ScheduledTaskAction -Execute "C:\fin\outputs\run_kis_trader.bat" -Argument "am"
    # [2026-07-21] 09:01 → 09:00 — 백테스트 진입가 가정은 '다음날 시가'인데 실제 체결은
    # 개장 후라 그만큼 계통 오차가 난다(장 초반 변동성). 실측상 프로세스 시작 후 2~3초에
    # 주문이 나가므로 09:00 트리거면 개장 직후 체결 = 시가에 최대한 근접.
    # (08:50 예열로 토큰·강도가 준비돼 있어 지연 요소 없음. 장전 동시호가 진입은
    #  모의서버 수용 여부 확인 후 별도 검토 — 06:33 실측은 'RC4057 장시작전' 거부였음)
    $t5a = New-ScheduledTaskTrigger -Weekly `
               -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At "09:00"
    # [2026-07-17] AtLogOn 트리거 제거 — 재부팅/절전복귀 로그온마다 매매 로직이 재점화
    # (12:36, 23:21 실사례). '09:01 놓침' 복구는 StartWhenAvailable 이 단독으로 담당하며
    # 정오/장외 가드는 kis_trader.py daily-am 내부에 있음.
    Register-ScheduledTask -TaskName "StockAI\KisTraderAM" `
        -Action $a5a -Trigger $t5a -Settings $s5 -Principal $principal -Force | Out-Null
    $a5c = New-ScheduledTaskAction -Execute "C:\fin\outputs\run_kis_trader.bat" -Argument "pm"
    $t5c = New-ScheduledTaskTrigger -Weekly `
               -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At "15:21"
    Register-ScheduledTask -TaskName "StockAI\KisTraderPM" `
        -Action $a5c -Trigger $t5c -Settings $s5 -Principal $principal -Force | Out-Null
    Write-Host "[OK] StockAI\KisTraderAM(09:01 stop+buy) / KisTraderPM(15:21 expiry)" -ForegroundColor Green

    # 6. Dashboard: at logon (60s delay inside bat)
    Write-Host "[6/6] Registering dashboard..."
    $a6  = New-ScheduledTaskAction -Execute "C:\fin\outputs\run_dashboard.bat"
    $t6  = New-ScheduledTaskTrigger -AtLogOn
    # [2026-07-12] 12h 한도 제거 — start 로 띄운 상주 서버가 잡 오브젝트에 남으면
    # 로그온 12시간 뒤 트리 강제종료로 대시보드가 죽고 재로그온까지 미복구.
    # 상주 데몬 패턴은 Scheduler 작업과 동일하게 무제한이 맞음.
    $s6  = New-ScheduledTaskSettingsSet @pw `
               -MultipleInstances IgnoreNew `
               -ExecutionTimeLimit ([TimeSpan]::Zero)
    Register-ScheduledTask -TaskName "StockAI\Dashboard" `
        -Action $a6 -Trigger $t6 -Settings $s6 -Principal $principal -Force | Out-Null
    Write-Host "[OK] StockAI\Dashboard (at logon, 60s delay)" -ForegroundColor Green

    # 7. KIS balance snapshot refresh: weekdays 15:40 (after market close)
    Write-Host "[7/7] Registering KIS balance refresh..."
    # ※ 인자 'auto' 없으면 bat 이 pause 로 멈춤(수동클릭 시 결과확인용 pause) → 예약은 반드시 "auto".
    $a7  = New-ScheduledTaskAction -Execute "C:\fin\outputs\run_kis_status.bat" -Argument "auto"
    $t7  = New-ScheduledTaskTrigger -Weekly `
               -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At "15:40"
    $s7  = New-ScheduledTaskSettingsSet @pw `
               -StartWhenAvailable `
               -ExecutionTimeLimit (New-TimeSpan -Minutes 30)
    Register-ScheduledTask -TaskName "StockAI\KisBalance" `
        -Action $a7 -Trigger $t7 -Settings $s7 -Principal $principal -Force | Out-Null
    Write-Host "[OK] StockAI\KisBalance (weekdays 15:40, runs on wake if missed)" -ForegroundColor Green

    # 8. KIS intraday stop-loss check: weekdays, every 15 min 09:05~15:20 (bat 내부 장중 가드)
    Write-Host "[8/8] Registering KIS intraday stop-loss check..."
    $a8 = New-ScheduledTaskAction -Execute "C:\fin\outputs\run_kis_stopcheck.bat"
    $t8 = New-ScheduledTaskTrigger -Daily -At "09:05"
    # 15분 간격 반복(6시간15분 동안) 부착 — Once 트리거의 Repetition 을 복사
    $rep = (New-ScheduledTaskTrigger -Once -At "09:05" `
                -RepetitionInterval (New-TimeSpan -Minutes 15) `
                -RepetitionDuration (New-TimeSpan -Hours 6 -Minutes 15)).Repetition
    $t8.Repetition = $rep
    $s8 = New-ScheduledTaskSettingsSet @pw `
              -MultipleInstances IgnoreNew `
              -StartWhenAvailable `
              -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
    Register-ScheduledTask -TaskName "StockAI\KisStopCheck" `
        -Action $a8 -Trigger $t8 -Settings $s8 -Principal $principal -Force | Out-Null
    Write-Host "[OK] StockAI\KisStopCheck (weekdays, every 15min 09:05-15:20)" -ForegroundColor Green

    # 9. Kiwoom trader (안C): weekdays 09:03 매수 + 15:21 매도 — 트리거별 별도 작업.
    #    [2026-07-12] 단일 작업+시계분기였을 때 StartWhenAvailable 지연복구가 정오를
    #    넘기면 09:03 '매수' 트리거가 매도 경로로 실행되던 문제 → am/pm 인자를 명시
    #    전달하는 2개 작업으로 분리(파이썬 쪽 지연복구 가드와 세트).
    #    ※ 인자 'auto' 없으면 bat 이 pause 로 멈춤 → 반드시 -Argument.
    Write-Host "[9/9] Registering Kiwoom trader (AM/PM split)..."
    Unregister-ScheduledTask -TaskName "KiwoomTrader" -TaskPath "\StockAI\" -Confirm:$false -ErrorAction SilentlyContinue
    $s9  = New-ScheduledTaskSettingsSet @pw `
               -MultipleInstances IgnoreNew `
               -StartWhenAvailable `
               -RestartCount 2 -RestartInterval (New-TimeSpan -Minutes 5) `
               -ExecutionTimeLimit (New-TimeSpan -Hours 2)
    $a9a = New-ScheduledTaskAction -Execute "C:\fin\outputs\run_kiwoom.bat" -Argument "auto am"
    # [2026-07-21] 09:03 → 09:00 (KIS 와 동일 사유 — 시가 근접). 브로커가 달라 API 경합 없음.
    $t9a = New-ScheduledTaskTrigger -Weekly `
               -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At "09:00"
    Register-ScheduledTask -TaskName "StockAI\KiwoomTraderAM" `
        -Action $a9a -Trigger $t9a -Settings $s9 -Principal $principal -Force | Out-Null
    $a9b = New-ScheduledTaskAction -Execute "C:\fin\outputs\run_kiwoom.bat" -Argument "auto pm"
    $t9b = New-ScheduledTaskTrigger -Weekly `
               -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At "15:21"
    Register-ScheduledTask -TaskName "StockAI\KiwoomTraderPM" `
        -Action $a9b -Trigger $t9b -Settings $s9 -Principal $principal -Force | Out-Null
    Write-Host "[OK] StockAI\KiwoomTraderAM(09:03 buy) + KiwoomTraderPM(15:21 sell)" -ForegroundColor Green

    # 10. 장중 생산기(시황 2x6 그리드 + 잠정 예비후보): weekdays, 15분마다 09:15~15:00
    #     (15:15/15:30 런 제거 → 15:21 키움 매도와 시황(키움) 호출 충돌 차단)
    Write-Host "[10/10] Registering intraday producer (grid+preview)..."
    $a10 = New-ScheduledTaskAction -Execute "C:\fin\outputs\run_intraday_preview.bat"
    $t10 = New-ScheduledTaskTrigger -Daily -At "09:15"
    $rep10 = (New-ScheduledTaskTrigger -Once -At "09:15" `
                  -RepetitionInterval (New-TimeSpan -Minutes 15) `
                  -RepetitionDuration (New-TimeSpan -Hours 5 -Minutes 45)).Repetition
    $t10.Repetition = $rep10
    $s10 = New-ScheduledTaskSettingsSet @pw `
               -MultipleInstances IgnoreNew `
               -StartWhenAvailable `
               -ExecutionTimeLimit (New-TimeSpan -Minutes 14)
    Register-ScheduledTask -TaskName "StockAI\IntradayPreview" `
        -Action $a10 -Trigger $t10 -Settings $s10 -Principal $principal -Force | Out-Null
    Write-Host "[OK] StockAI\IntradayPreview (weekdays, every 15min 09:15-15:00)" -ForegroundColor Green

    # 11. Weekly AI pipeline (light, gated): Sunday 03:00 - collect -> dataset -> train (Optuna)
    Write-Host "[11/11] Registering weekly AI pipeline..."
    $a11 = New-ScheduledTaskAction -Execute "C:\fin\outputs\run_ai_pipeline.bat" -Argument "auto"
    $t11 = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Sunday -At "03:00"
    $s11 = New-ScheduledTaskSettingsSet @pw `
               -StartWhenAvailable `
               -ExecutionTimeLimit (New-TimeSpan -Hours 3)
    Register-ScheduledTask -TaskName "StockAI\AIPipeline" `
        -Action $a11 -Trigger $t11 -Settings $s11 -Principal $principal -Force | Out-Null
    Write-Host "[OK] StockAI\AIPipeline (Sunday 03:00, gated: collect->dataset->train)" -ForegroundColor Green

    # 11-b. Pre-market warmup (08:50): verify strength records (recompute if missing)
    #       + warm API tokens so 09:01/09:03 traders fire immediately.
    #       Balance is deliberately NOT pre-fetched (must follow the morning sells).
    Write-Host "[11b] Registering pre-market warmup (08:50)..."
    $a11b = New-ScheduledTaskAction -Execute "C:\fin\outputs\run_pretrade_warmup.bat"
    $t11b = New-ScheduledTaskTrigger -Weekly `
                -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At "08:50"
    $s11b = New-ScheduledTaskSettingsSet @pw -MultipleInstances IgnoreNew -StartWhenAvailable `
                -ExecutionTimeLimit (New-TimeSpan -Minutes 8)
    Register-ScheduledTask -TaskName "StockAI\PretradeWarmup" `
        -Action $a11b -Trigger $t11b -Settings $s11b -Principal $principal -Force | Out-Null
    Write-Host "[OK] StockAI\PretradeWarmup (08:50 weekdays, strength+token prewarm)" -ForegroundColor Green

    # 12. Watchdog (silent-failure detector -> Telegram): problems-only at 07:45/09:20/18:50
    Write-Host "[12/13] Registering watchdog (3x daily checks)..."
    $a12  = New-ScheduledTaskAction -Execute "C:\fin\outputs\run_watchdog.bat"
    $t12a = New-ScheduledTaskTrigger -Daily -At "07:45"
    $t12b = New-ScheduledTaskTrigger -Daily -At "09:20"
    $t12c = New-ScheduledTaskTrigger -Daily -At "18:50"
    $s12  = New-ScheduledTaskSettingsSet @pw -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
    Register-ScheduledTask -TaskName "StockAI\Watchdog" `
        -Action $a12 -Trigger $t12a,$t12b,$t12c -Settings $s12 -Principal $principal -Force | Out-Null
    Write-Host "[OK] StockAI\Watchdog (07:45/09:20/18:50, alert on problems)" -ForegroundColor Green

    # 13. Watchdog daily heartbeat: 23:00 --daily (정상이어도 전송 → 침묵=경보)
    Write-Host "[13/13] Registering watchdog daily heartbeat..."
    $a13 = New-ScheduledTaskAction -Execute "C:\fin\outputs\run_watchdog.bat" -Argument "--daily"
    $t13 = New-ScheduledTaskTrigger -Daily -At "23:00"
    $s13 = New-ScheduledTaskSettingsSet @pw -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
    Register-ScheduledTask -TaskName "StockAI\WatchdogDaily" `
        -Action $a13 -Trigger $t13 -Settings $s13 -Principal $principal -Force | Out-Null
    Write-Host "[OK] StockAI\WatchdogDaily (daily 23:00 heartbeat)" -ForegroundColor Green

    # 14. After-market collector (시간외 단일가 등락률 → stock.db): weekdays 18:10 (16:00~18:00 종료 후)
    Write-Host "[14/14] Registering after-market collector..."
    $a14 = New-ScheduledTaskAction -Execute "C:\fin\outputs\run_after_market.bat"
    $t14 = New-ScheduledTaskTrigger -Weekly `
               -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At "18:10"
    $s14 = New-ScheduledTaskSettingsSet @pw `
               -StartWhenAvailable `
               -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
    Register-ScheduledTask -TaskName "StockAI\AfterMarket" `
        -Action $a14 -Trigger $t14 -Settings $s14 -Principal $principal -Force | Out-Null
    Write-Host "[OK] StockAI\AfterMarket (weekdays 18:10, 시간외 등락률 -> stock.db)" -ForegroundColor Green

    # 15. Stale-universe recovery (2026-10-30, system doc 81): weekdays 13:00, every 30 min until 14:00.
    #     Acts only if this morning's buy was skipped for a lagging universe (db\stale_skip.json):
    #     collect missing days -> regenerate signals -> buy before 15:00.
    Write-Host "[15/15] Registering stale-universe recovery..."
    $a15 = New-ScheduledTaskAction -Execute "C:\fin\outputs\run_stale_recover.bat"
    $t15 = New-ScheduledTaskTrigger -Weekly `
               -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At "13:00"
    $rep15 = (New-ScheduledTaskTrigger -Once -At "13:00" `
                  -RepetitionInterval (New-TimeSpan -Minutes 30) `
                  -RepetitionDuration (New-TimeSpan -Hours 1 -Minutes 1)).Repetition
    $t15.Repetition = $rep15
    $s15 = New-ScheduledTaskSettingsSet @pw `
               -MultipleInstances IgnoreNew `
               -StartWhenAvailable `
               -ExecutionTimeLimit (New-TimeSpan -Hours 2)
    Register-ScheduledTask -TaskName "StockAI\StaleRecover" `
        -Action $a15 -Trigger $t15 -Settings $s15 -Principal $principal -Force | Out-Null
    Write-Host "[OK] StockAI\StaleRecover (weekdays 13:00/13:30/14:00, only after a stale-universe skip)" -ForegroundColor Green

    # 16. Weekly fine setting search (2026-10-30, system doc 88): Saturday 02:00 (market closed).
    #     strength x stop x take grid -> best regions refined (0.1 / 1%p / 2%p) + yearly walk-forward check.
    Write-Host "[16/16] Registering weekly setting search (Saturday)..."
    $a16 = New-ScheduledTaskAction -Execute "C:\fin\outputs\run_setting_sweep.bat" -Argument "auto"
    $t16 = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Saturday -At "02:00"
    $s16 = New-ScheduledTaskSettingsSet @pw `
               -MultipleInstances IgnoreNew `
               -StartWhenAvailable `
               -ExecutionTimeLimit (New-TimeSpan -Hours 12)
    Register-ScheduledTask -TaskName "StockAI\SettingSweep" `
        -Action $a16 -Trigger $t16 -Settings $s16 -Principal $principal -Force | Out-Null
    Write-Host "[OK] StockAI\SettingSweep (Saturday 02:00, fine strength/stop/take search)" -ForegroundColor Green

    # 17. Kiwoom REAL account (2026-11-02, system doc 96): weekdays 09:00 buy / 15:21 sell / 15:40 status.
    #     Real orders ONLY when the user switched mode to "live" on the dashboard (double confirm).
    #     Default = dryrun (computes everything, logs would-be orders, sends nothing).
    #     Separate process + separate lock from the mock trader -> both run at 09:00 without waiting.
    Write-Host "[17/17] Registering Kiwoom REAL account (AM/PM/Status)..."
    $s17 = New-ScheduledTaskSettingsSet @pw `
               -MultipleInstances IgnoreNew `
               -StartWhenAvailable `
               -RestartCount 2 -RestartInterval (New-TimeSpan -Minutes 5) `
               -ExecutionTimeLimit (New-TimeSpan -Hours 2)
    $a17a = New-ScheduledTaskAction -Execute "C:\fin\outputs\run_kiwoom_real.bat" -Argument "auto am"
    $t17a = New-ScheduledTaskTrigger -Weekly `
                -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At "09:00"
    Register-ScheduledTask -TaskName "StockAI\KiwoomRealAM" `
        -Action $a17a -Trigger $t17a -Settings $s17 -Principal $principal -Force | Out-Null
    $a17b = New-ScheduledTaskAction -Execute "C:\fin\outputs\run_kiwoom_real.bat" -Argument "auto pm"
    $t17b = New-ScheduledTaskTrigger -Weekly `
                -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At "15:21"
    Register-ScheduledTask -TaskName "StockAI\KiwoomRealPM" `
        -Action $a17b -Trigger $t17b -Settings $s17 -Principal $principal -Force | Out-Null
    $a17c = New-ScheduledTaskAction -Execute "C:\fin\outputs\run_kiwoom_real.bat" -Argument "auto status"
    $t17c = New-ScheduledTaskTrigger -Weekly `
                -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At "15:40"
    Register-ScheduledTask -TaskName "StockAI\KiwoomRealStatus" `
        -Action $a17c -Trigger $t17c -Settings $s17 -Principal $principal -Force | Out-Null
    Write-Host "[OK] StockAI\KiwoomRealAM(09:00) / KiwoomRealPM(15:21) / KiwoomRealStatus(15:40) - dryrun until you switch to live" -ForegroundColor Green

    # 18. Trade preview to Telegram (2026-12-09, system doc 110) - computes only, never orders.
    #     TradePlanPreclose weekdays 15:10: today's 15:21 sells/aux buys (all 3 accounts) + tomorrow provisional candidates.
    #     TradePlanEvening  weekdays 20:30: tomorrow 09:00 buys, after the 18:30 signals AND the 20:00 after-market close
    #                       (system doc 154: was 19:00 - the after-market runs until 20:00, so its final price is shown).
    #     trade_plan.py skips holidays / wrong times itself (a late StartWhenAvailable run after 15:17 is skipped).
    Write-Host "[18/18] Registering trade preview (15:10 / 20:30)..."
    $s18 = New-ScheduledTaskSettingsSet @pw `
               -MultipleInstances IgnoreNew `
               -StartWhenAvailable `
               -ExecutionTimeLimit (New-TimeSpan -Minutes 30)
    $a18a = New-ScheduledTaskAction -Execute "C:\fin\outputs\run_trade_plan.bat" -Argument "preclose"
    $t18a = New-ScheduledTaskTrigger -Weekly `
                -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At "15:10"
    Register-ScheduledTask -TaskName "StockAI\TradePlanPreclose" `
        -Action $a18a -Trigger $t18a -Settings $s18 -Principal $principal -Force | Out-Null
    $a18b = New-ScheduledTaskAction -Execute "C:\fin\outputs\run_trade_plan.bat" -Argument "evening"
    $t18b = New-ScheduledTaskTrigger -Weekly `
                -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At "20:30"
    Register-ScheduledTask -TaskName "StockAI\TradePlanEvening" `
        -Action $a18b -Trigger $t18b -Settings $s18 -Principal $principal -Force | Out-Null
    Write-Host "[OK] StockAI\TradePlanPreclose(15:10) / TradePlanEvening(20:30) - Telegram trade preview" -ForegroundColor Green

    # 19. Weekly holding x stop x take recommendation for every strategy (2026-12-10, system doc 118) - result only.
    #     Saturday 13:00 (after the 02:00 setting search and the 07:00 weekend backfill), a few hours.
    #     -> db\exit_reco.json, shown when a strategy is picked on the real-account settings screen.
    Write-Host "[19/19] Registering weekly all-strategy exit recommendation (Saturday 13:00)..."
    $a19 = New-ScheduledTaskAction -Execute "C:\fin\outputs\run_exit_reco.bat" -Argument "auto"
    $t19 = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Saturday -At "13:00"
    $s19 = New-ScheduledTaskSettingsSet @pw `
               -MultipleInstances IgnoreNew `
               -StartWhenAvailable `
               -ExecutionTimeLimit (New-TimeSpan -Hours 10)
    Register-ScheduledTask -TaskName "StockAI\ExitReco" `
        -Action $a19 -Trigger $t19 -Settings $s19 -Principal $principal -Force | Out-Null
    Write-Host "[OK] StockAI\ExitReco (Saturday 13:00, holding/stop/take recommendation for every strategy)" -ForegroundColor Green

    # 20. After-market price log (2026-12-10, system doc 120) - weekdays 20:10, read-only quotes of today's signal stocks.
    #     Data for future AI learning only (not used in trading yet).
    Write-Host "[20/20] Registering after-market price log (weekdays 20:10)..."
    $a20 = New-ScheduledTaskAction -Execute "C:\fin\outputs\run_aftermarket_log.bat" -Argument "auto"
    $t20 = New-ScheduledTaskTrigger -Weekly `
               -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At "20:10"
    $s20 = New-ScheduledTaskSettingsSet @pw `
               -MultipleInstances IgnoreNew `
               -StartWhenAvailable `
               -ExecutionTimeLimit (New-TimeSpan -Minutes 30)
    Register-ScheduledTask -TaskName "StockAI\AftermarketLog" `
        -Action $a20 -Trigger $t20 -Settings $s20 -Principal $principal -Force | Out-Null
    Write-Host "[OK] StockAI\AftermarketLog (weekdays 20:10, after-market prices for AI data)" -ForegroundColor Green

    # 21. Kiwoom REAL intraday watch (2026-12-21, system doc 145) - weekdays 09:05-15:35 every 5 minutes, READ-ONLY.
    #     Balance snapshot for the dashboard, actual fill prices, direct sells / buy cancels, take-profit fills -> Telegram.
    #     Never places orders. kiwoom_trader.py skips by itself outside the window, at 15:19-15:25 (PM run) and when
    #     another real-account run holds the lock. No StartWhenAvailable (no catch-up runs).
    Write-Host "[21/21] Registering Kiwoom REAL intraday watch (every 5 min 09:05-15:35, read-only)..."
    $a21 = New-ScheduledTaskAction -Execute "C:\fin\outputs\run_kiwoom_real.bat" -Argument "auto watch"
    $t21 = New-ScheduledTaskTrigger -Weekly `
               -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At "09:05"
    $t21.Repetition = (New-ScheduledTaskTrigger -Once -At "09:05" `
               -RepetitionInterval (New-TimeSpan -Minutes 5) `
               -RepetitionDuration (New-TimeSpan -Hours 6 -Minutes 31)).Repetition
    $s21 = New-ScheduledTaskSettingsSet @pw `
               -MultipleInstances IgnoreNew `
               -ExecutionTimeLimit (New-TimeSpan -Minutes 4)
    Register-ScheduledTask -TaskName "StockAI\KiwoomRealWatch" `
        -Action $a21 -Trigger $t21 -Settings $s21 -Principal $principal -Force | Out-Null
    Write-Host "[OK] StockAI\KiwoomRealWatch (weekdays 09:05-15:35 every 5 min, read-only)" -ForegroundColor Green

    # 22. Retired mock accounts (2026-12-21, system doc 148): Kiwoom mock (an-C) expired, KIS mock (an-D) stopped too.
    #     Their trading / balance / stop-check / pre-open warmup tasks are removed. Signal tasks (LiveSignal 18:30,
    #     KisSignal 18:31) stay: strength logs (AI data) and the strength/AI virtual books run inside them.
    #     The traders also exit by themselves (retired.py), so a task left over does nothing.
    Write-Host "[22/22] Removing retired mock-account tasks (system doc 148)..."
    foreach ($t in @("KisTraderAM", "KisTraderPM", "KisBalance", "KisStopCheck", "KiwoomTraderAM", "KiwoomTraderPM", "PretradeWarmup")) {
        Unregister-ScheduledTask -TaskName $t -TaskPath "\StockAI\" -Confirm:$false -ErrorAction SilentlyContinue
    }
    Write-Host "[OK] removed: KisTraderAM/PM, KisBalance, KisStopCheck, KiwoomTraderAM/PM, PretradeWarmup" -ForegroundColor Green

    # 23. Real-time supply/demand map (2026-12-23, system doc 152) - trading days 09:02-15:34 every 2 minutes, READ-ONLY.
    #     Kiwoom data key: intraday foreign/institution (provisional), program trading, sector flows, holdings charts.
    #     Holdings under heavy foreign+institution selling -> Telegram (once a day per stock and level). Never places orders.
    #     flow_map.py exits by itself outside the window and on KRX holidays. No StartWhenAvailable.
    Write-Host "[23] Registering real-time supply/demand map (every 2 min 09:02-15:34, read-only)..."
    $a23 = New-ScheduledTaskAction -Execute "C:\fin\outputs\run_flow.bat" -Argument "auto"
    $t23 = New-ScheduledTaskTrigger -Weekly `
               -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At "09:02"
    $t23.Repetition = (New-ScheduledTaskTrigger -Once -At "09:02" `
               -RepetitionInterval (New-TimeSpan -Minutes 2) `
               -RepetitionDuration (New-TimeSpan -Hours 6 -Minutes 33)).Repetition
    $s23 = New-ScheduledTaskSettingsSet @pw `
               -MultipleInstances IgnoreNew `
               -ExecutionTimeLimit (New-TimeSpan -Minutes 3)
    Register-ScheduledTask -TaskName "StockAI\FlowMap" `
        -Action $a23 -Trigger $t23 -Settings $s23 -Principal $principal -Force | Out-Null
    Write-Host "[OK] StockAI\FlowMap (weekdays 09:02-15:34 every 2 min, read-only)" -ForegroundColor Green

    # 24-25. Toss Securities data collector (2026-12-27, system doc 161) - READ-ONLY, never places orders.
    #     TossDaily 07:30: per-stock investor trading (foreign/institution 7-way/CFD) last 10 days (CFD posts T+1 dawn) + 90 min history backfill.
    #     TossRank  15:40: Toss-user / market rankings snapshot (the API offers no history). Skips KRX holidays by itself.
    Write-Host "[24] Registering Toss collector (07:30 daily update, 15:40 rankings, read-only)..."
    $a24 = New-ScheduledTaskAction -Execute "C:\fin\outputs\run_toss.bat" -Argument "daily auto"
    $t24 = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At "07:30"
    $s24 = New-ScheduledTaskSettingsSet @pw -MultipleInstances IgnoreNew -StartWhenAvailable `
               -ExecutionTimeLimit (New-TimeSpan -Hours 2)
    Register-ScheduledTask -TaskName "StockAI\TossDaily" `
        -Action $a24 -Trigger $t24 -Settings $s24 -Principal $principal -Force | Out-Null
    $a25 = New-ScheduledTaskAction -Execute "C:\fin\outputs\run_toss.bat" -Argument "rank auto"
    $t25 = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At "15:40"
    $s25 = New-ScheduledTaskSettingsSet @pw -MultipleInstances IgnoreNew `
               -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
    Register-ScheduledTask -TaskName "StockAI\TossRank" `
        -Action $a25 -Trigger $t25 -Settings $s25 -Principal $principal -Force | Out-Null
    Write-Host "[OK] StockAI\TossDaily (weekdays 07:30) / StockAI\TossRank (weekdays 15:40), read-only" -ForegroundColor Green

    Write-Host ""
    Write-Host "=== Registered Tasks ===" -ForegroundColor Cyan
    Get-ScheduledTask -TaskPath "\StockAI\" | Format-Table TaskName, State -AutoSize
    Write-Host "Logs: C:\fin\logs\" -ForegroundColor Cyan

} catch {
    Write-Host "[ERROR] $($_.Exception.Message)" -ForegroundColor Red
    exit 1
}
