# -*- coding: utf-8 -*-
"""
watchdog.py — '돌았어야 할 시점에 안 돌면' 자동 감지 → 텔레그램 경보.

이 시스템의 #1 약점인 '조용한 실패'(돌아가는 것처럼 보이는데 안 돌아감)를 잡는다.
이번까지 실제로 터진 실패 모드를 그대로 점검 항목으로 만든 것:
  1) 스케줄러 데몬 죽음(상주 루프 누락) → ♥ 하트비트 끊김
  2) 데이터 수집 정지 → stock.db 테이블 정체
  3) 신호 생성 미실행(18:30) → live_signal/kis_signal 오늘 로그 없음
  4) 매매 작업 미실행(09:01) → kis_trader 오늘 로그 없음
  5) 잔고 스냅샷 정지(15:40) → kis/kiwoom 스냅샷 날짜 과거

동작:
  - 평일/시각을 인지해 '지금쯤 됐어야 할 것'만 점검(0건 정상인 날 오탐 방지: 로그 존재 여부로 판정).
  - 문제 발견 시 한 통으로 묶어 텔레그램. 같은 문제는 하루 1회만(스팸 방지).
  - `--daily` 로 하루 1회 실행하면 정상이어도 'OK N/N' 하트비트를 보냄
    → 그게 안 오면 워치독/PC/텔레그램이 죽은 것(침묵 자체가 경보).

실행: python watchdog.py            # 평상시(이상 있을 때만 알림)
      python watchdog.py --daily    # 하루 마감 점검(정상이어도 하트비트 전송)
"""

from __future__ import annotations
import os
from fin_paths import STOCK_DB as _FIN_STOCK_DB   # 절대경로 단일 출처(2026-09-04)
import sys
import json
import glob
import sqlite3
from datetime import datetime, date

# 콘솔/리다이렉트가 cp949 여도 죽지 않게 — PYTHONIOENCODING 미설정 경로
# (대시보드 버튼의 Popen 등)에서 '—' 같은 문자로 UnicodeEncodeError 크래시 방지(2026-07-07).
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

_HERE = os.path.dirname(os.path.abspath(__file__))
_LOGS = os.path.normpath(os.path.join(_HERE, "..", "logs"))
_STATE = os.path.join(_HERE, "db", "watchdog_state.json")
_KIWOOM_DIR = os.path.join(_HERE, "db", "kiwoom")
_STOCK_DB_PATHS = [
    os.path.join(_HERE, "..", "Stock_AI_Project", "data", "stock.db"),
    str(_FIN_STOCK_DB),                       # FIN_ROOT 기반(fin_paths) — 이관 시 자동 추적
]

NOW = datetime.now()
TODAY = NOW.date()
TODAY_STR = TODAY.strftime("%Y%m%d")
IS_WEEKDAY = TODAY.weekday() < 5

# [2026-10-09] KRX 휴장일 반영. 종전엔 '평일=거래일'이라 공휴일마다 오경보가 났다:
#   추석(09-24·25)을 영업일로 세서 '전섹터 지표 7~8영업일 미갱신'(실제론 정상) →
#   사용자가 수동으로 ai_dataset 재실행(10-02). 휴장일엔 매매 bat 이 스킵하므로
#   '오늘 매매 미실행' 판정도 거래일에만 해야 한다. 목록 없으면 빈 집합 = 종전 동작.
try:
    import market_calendar as _mc
    _HOLIDAYS = _mc.load_holidays()
except Exception:
    _HOLIDAYS = set()
IS_TRADING_DAY = IS_WEEKDAY and TODAY_STR not in _HOLIDAYS

# [§148 2026-12-21] 끝낸 모의계좌(retired.py) — 매매·잔고·계좌 거부·만료 점검에서 뺀다(신호 생성 점검은 그대로).
try:
    import retired as _retired
    _RETIRED = set(_retired.RETIRED)
except Exception:
    _RETIRED = set()


# ── 유틸 ──────────────────────────────────────────────────────────────────────
def _after(hhmm: str) -> bool:
    """현재 시각이 hhmm(예 '18:35') 이후인가."""
    h, m = map(int, hhmm.split(":"))
    return NOW >= NOW.replace(hour=h, minute=m, second=0, microsecond=0)


_OUT_LOGS = os.path.join(_HERE, "logs")   # 키움 트레이더 등은 outputs\logs 에 기록


def _ran_today(pattern: str) -> bool:
    """C:\\fin\\logs 와 outputs\\logs 에서 pattern 에 맞는 파일 중
    파일명에 오늘 날짜가 든 게 있나(=오늘 실행됨)."""
    for root in (_LOGS, _OUT_LOGS):
        for f in glob.glob(os.path.join(root, pattern)):
            if TODAY_STR in os.path.basename(f):
                return True
    return False


def _open_db():
    for p in _STOCK_DB_PATHS:
        try:
            if os.path.exists(p):
                return sqlite3.connect(f"file:{p}?mode=ro&immutable=1", uri=True)
        except Exception:
            continue
    return None


def _max_date(con, table, col="date"):
    try:
        r = con.execute(f"SELECT MAX({col}) FROM {table}").fetchone()
        return str(r[0])[:10] if r and r[0] else None
    except Exception:
        return None


def _age_days(datestr):
    if not datestr:
        return 9999
    try:
        fmt = "%Y-%m-%d" if "-" in datestr else "%Y%m%d"
        return (NOW - datetime.strptime(datestr[:10], fmt)).days
    except Exception:
        return 9999


def _age_bdays(datestr):
    """영업일(주말 제외) 기준 나이 — 설·추석 3일 연휴에 달력일 임계(5일)가 초과되어
    매년 정상 상황을 '데이터 정체'로 오경보하던 것 완화(2026-07-12). 공휴일 자체는
    미반영 근사지만 주말 2일 제거만으로 3일 연휴까지 커버. numpy 없으면 달력일 폴백."""
    if not datestr:
        return 9999
    try:
        import numpy as np
        fmt = "%Y-%m-%d" if "-" in datestr else "%Y%m%d"
        d = datetime.strptime(datestr[:10], fmt).date()
        # [2026-10-09] 공휴일도 제외(krx_holidays.txt) — 주말만 빼던 근사가 추석·대체공휴일
        # 주간에 1~2일씩 과대계산해 오경보를 냈다.
        hol = [f"{h[:4]}-{h[4:6]}-{h[6:8]}" for h in _HOLIDAYS]
        return int(np.busday_count(d, TODAY, holidays=hol))
    except Exception:
        return _age_days(datestr)


def _log_contains_today(fname, needle):
    """오늘자 로그 파일(양쪽 로그 루트)에 needle 문자열이 있는가 — 실행 '흔적' 확인용."""
    for root in (_LOGS, _OUT_LOGS):
        p = os.path.join(root, fname)
        if not os.path.exists(p):
            continue
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                if needle in f.read():
                    return True
        except Exception:
            pass
    return False


def _any_log_contains_today(pattern, needle):
    """오늘 날짜가 든 pattern 매칭 로그들(실행별 파일, 예: kis_trader_YYYYMMDD_HHMM.log)
    중 하나라도 needle 을 담고 있는가 — KIS 처럼 실행마다 새 파일을 만드는 잡용."""
    for root in (_LOGS, _OUT_LOGS):
        for p in glob.glob(os.path.join(root, pattern)):
            if TODAY_STR not in os.path.basename(p):
                continue
            try:
                with open(p, encoding="utf-8", errors="replace") as f:
                    if needle in f.read():
                        return True
            except Exception:
                pass
    return False


def _snap_date(fname):
    try:
        d = json.loads(open(os.path.join(_KIWOOM_DIR, fname), encoding="utf-8").read())
        return str(d.get("date", ""))[:10].replace("-", "")
    except Exception:
        return ""


# ── 점검 항목 ─────────────────────────────────────────────────────────────────
def check_scheduler():
    """스케줄러 데몬 생존 — scheduler.log 마지막 ♥ 하트비트가 15분 이내인가."""
    path = os.path.join(_LOGS, "scheduler.log")
    if not os.path.exists(path):
        return ("scheduler", "스케줄러 데몬", False, "scheduler.log 없음 — 데몬 미가동?")
    last = None
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()[-300:]
        for ln in lines:
            if "alive" in ln and ln.startswith("["):
                try:
                    ts = ln[1:ln.index("]")]
                    last = datetime.strptime(ts.strip()[:19], "%Y-%m-%d %H:%M:%S")
                except Exception:
                    pass
    except Exception as e:
        return ("scheduler", "스케줄러 데몬", False, f"로그 읽기 실패: {e}")
    # 보조 생존신호: scheduler.log 가 최근에 쓰이고 있으면 데몬 활동 중.
    # (scheduler.py 는 단일스레드라 daily_data 같은 긴 수집(06:30~09시 전후) 동안
    #  ♥ 잡이 실행되지 못하고, 뉴스 수집이 수백 줄을 쏟아내 ♥ 가 tail 300줄 밖으로
    #  밀림 → 07:45 점검이 '하트비트 없음' 오탐. 로그 mtime 으로 보완 — 2026-07-02)
    try:
        mtime_min = (NOW - datetime.fromtimestamp(os.path.getmtime(path))).total_seconds() / 60.0
    except Exception:
        mtime_min = 1e9
    if last is None:
        if mtime_min <= 15:
            return ("scheduler", "스케줄러 데몬", True,
                    f"정상(수집 작업 진행 중 — 로그 활동 {max(0, mtime_min):.0f}분 전, ♥는 작업 후 재개)")
        if _scheduler_process_alive():
            return ("scheduler", "스케줄러 데몬", True,
                    "정상(로그 핸들로 생존 확인 — 긴 수집 자식작업 중, 출력은 완료 후 일괄 기록)")
        return ("scheduler", "스케줄러 데몬", False, "하트비트(♥) 기록 없음")
    age_min = (NOW - last).total_seconds() / 60.0
    if age_min > 15:
        if mtime_min <= 15:
            return ("scheduler", "스케줄러 데몬", True,
                    f"정상(수집 작업 진행 중 — 마지막 ♥ {age_min:.0f}분 전이나 로그 활동 {max(0, mtime_min):.0f}분 전)")
        if _scheduler_process_alive():
            return ("scheduler", "스케줄러 데몬", True,
                    f"정상(로그 핸들로 생존 확인 — 마지막 ♥ {age_min:.0f}분 전, 긴 수집 자식작업 중)")
        return ("scheduler", "스케줄러 데몬", False,
                f"응답 없음 — 마지막 ♥ {age_min:.0f}분 전(데몬 죽었을 수 있음). start_scheduler.bat 확인")
    return ("scheduler", "스케줄러 데몬", True, f"정상(♥ {max(0, age_min):.0f}분 전)")


def _scheduler_process_alive():
    """데몬 생존 3차 신호 — scheduler.log 를 배타모드로 열어보고 '잠김'이면 생존.

    배경: 토요일 갭백필처럼 단일 자식작업이 2시간+ 돌면 스케줄러가 자식 출력을 완료 후
    일괄 기록해 로그 mtime 까지 정체 → ♥/mtime 휴리스틱이 둘 다 오탐(2026-07-04 실제 발생).
    프로세스 커맨드라인 조회는 데몬이 관리자 권한(작업스케줄러 Highest)이라 일반 권한에선
    비어 나옴 → 대신 **데몬(start /min ... >> scheduler.log)이 로그 append 핸들을 상시
    보유**한다는 사실을 이용: 배타 열기가 공유위반으로 실패하면 = 데몬 생존.
    ※ 한계: (a) taillog 등 다른 프로세스가 로그를 잡고 있으면 거짓 생존(경보 억제 방향),
      (b) '떠 있으나 교착'은 못 구분 — 둘 다 다음날 데이터 신선도 점검이 결과물 정체로 잡음."""
    try:
        import subprocess
        log_path = os.path.join(_LOGS, "scheduler.log").replace("\\", "/")
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"try{{$f=[IO.File]::Open('{log_path}','Open','ReadWrite','None');"
             f"$f.Close();'FREE'}}catch{{'LOCKED'}}"],
            capture_output=True, text=True, timeout=20,
            encoding="utf-8", errors="replace")
        return "LOCKED" in (r.stdout or "")
    except Exception:
        return False


def check_data():
    """데이터 신선도 — stock.db 8종. (주기별 임계: 일일 5~6, 뉴스 6, 신용 10)"""
    con = _open_db()
    if con is None:
        return [("db_open", "stock.db", False, "DB 열기 실패")]
    out = []
    # (table, col, threshold, busday 기준 여부) — 일일 갱신 테이블은 영업일 기준(연휴 오탐 방지)
    # [2026-08-20] korea_indicators 추가. 강도(score_ic) IC 상위 5개 중 3개
    # (bb_pct_db 10.2% / rsi_db 9.4% / macd_hist_db 7.9% = 합계 27.5% 질량)가
    # 오직 이 테이블에서 나오는데 감시 목록에 빠져 있어, 08-14 이후 정체된 것을
    # 아무도 몰랐다. 이 테이블이 멎으면 강도가 통째로 눌려 매수가 조용히 멈춘다.
    # [2026-08-29] foreign_ratio 추가. 매일 수집(daily_data_job)하는데 감시 목록에
    # 없어, 정체돼도 아무도 몰랐다 — korea_indicators 가 빠져 있던 것(08-20)과 같은 구멍.
    # 수집 작업 8개 중 감시되지 않던 유일한 테이블이었다.
    # [2026-09-13] korea_indicators 임계 5 → 7영업일. 이 테이블만 **주 1회**(일요일 weekly_job)
    # 갱신이라, 일요일에 채우면 최신값이 '전주 금요일'이고 다음 금~토면 이미 5~6영업일이 된다.
    # 그래서 매주 금요일 저녁~토요일에 오경보가 반복됐다(08-22·08-23·08-29·09-12 실측, 전부
    # 다음 일요일 갱신으로 자동 해소). 같은 테이블을 보는 아래 indicator_cov 체크는 임계가 6이라
    # 같은 시각에 '정상'을 냈다 — 두 체크의 기준이 어긋나 있었다. 갱신 하루 지연까지 견디도록 7.
    # [2026-10-22] 기술지표(평일 16:15)·키움 신용/프로그램(평일 17:30)을 **매일** 수집하게 되어 임계를 좁힘:
    # korea_indicators 7 → 3영업일, credit_balance 8 → 4영업일(공표 자체가 1~2일 늦음), program_trading 신설 3영업일.
    # 강도 채점은 3거래일 넘은 값을 버리므로(factor_scorer STALE_TRADING_DAYS) 이보다 오래 멈추면 강도가 조용히 약해진다.
    specs = [("korea_stocks", "date", 5, True), ("supply_demand", "date", 5, True),
             ("korea_indicators", "date", 3, True), ("foreign_ratio", "date", 5, True),
             ("usa_stocks", "date", 6, False), ("macro_indicators", "date", 6, False),
             ("credit_balance", "date", 4, True), ("program_trading", "date", 3, True),
             ("news", "pubDate", 6, False)]
    # [2026-10-09] credit_balance 10달력일 → 8영업일(휴장일 제외). 주 1회(토 08:00) 수집 +
    # 공표 지연(T+2 안팎)이라 토요일 아침 수집 직전엔 정상이어도 8영업일 안팎이 된다.
    # 달력일 기준은 연휴 주간에 이를 넘겨 10-03 07:45 에 오경보(수집은 08:00 정상 완료)
    # → 사용자가 run_credit 수동 실행(55분, 0행 추가). 영업일 기준이면 연휴 길이와 무관.
    # 한 주 수집이 실패하면 다음 주 월요일쯤 9영업일을 넘겨 경보 — 감지력은 유지.
    import fresh_fix as FF                   # [§92] 정체 경고에 '대시보드 어느 버튼' 안내
    for tbl, col, thr, use_bday in specs:
        latest = _max_date(con, tbl, col)
        age = _age_bdays(latest) if use_bday else _age_days(latest)
        unit = "영업일" if use_bday else "일"
        ok = age <= thr
        out.append((f"data_{tbl}", f"데이터 {FF.label(tbl)}", ok,
                    f"{age}{unit} 정체(최신 {latest}) → {FF.hint(tbl)}" if not ok else f"최신 {latest}"))
    con.close()
    return out


# ── 전섹터 지표 커버리지 (2026-09-04 신설) ──────────────────────────────────
# 이 시스템의 감시는 전부 '최신 날짜'만 봤다. 그런데 korea_indicators 는 날짜가
# 최신이어도 **종목 수가 붕괴**할 수 있다 — indicators 를 인자 없이 돌리면
# active_sector 한 섹터만 갱신하고, 전섹터 갱신은 주간(일요일 weekly_job)만 하기
# 때문. 08-30 주간 갱신이 실패하자 마지막 전섹터(full)가 08-28 에 고착됐고, 이후
# 매일 은행 11종목만 갱신됐다. 최신 '날짜'는 계속 바뀌니 check_data 를 통과했다.
#
# 강도(score_ic)는 각 종목의 '≤신호일 최신' rsi/macd/bb 로 폴백하므로
# (factor_scorer.prepare_db_features 의 g[g.date<=date_str].iloc[-1]), full 이
# 묵을수록 폴백값이 오래돼 강도가 조금씩 눌린다. 실측: 5영업일 묵음 → 강도 평균
# -0.35. 폴백 덕에 영향은 작지만, 여러 주 연속 방치는 잡아야 한다.
INDICATOR_FULL_MIN = 500        # 이 이상이면 '전섹터 갱신됨'(한 섹터 최대 169종목)
INDICATOR_STALE_BDAYS = 6       # 마지막 full 이 이보다 오래면 경고(주간 정상주기 5 → 6 통과)


def _ind_hint():
    import fresh_fix as FF
    return FF.hint("korea_indicators")      # [§92] 'python -m …' 대신 누를 버튼


def check_indicator_coverage():
    """korea_indicators 전섹터 갱신이 방치되지 않았는가.

    판정: 종목 수 >= FULL_MIN 인 가장 최근 날짜가 STALE_BDAYS 영업일보다 오래면 경고.
    (주간 갱신 정상 주기는 최대 5영업일 → 6 이면 통과, 한 주 통째 놓치면 경고)

    ※ 이 경고는 매수를 정지시키지 않는다(kill_switch 비대상). 강도 왜곡은 임계
      미달 → 매수 스킵이라 '안전한 방향'이고, 폴백이 있어 영향도 작기 때문.
    ※ 이번 사고는 실제로 강도를 -0.35 눌렀지만 그것만으로 매수 0건이 되진 않았다
      (시장 약세로 최대 강도 5.26 < 임계 5.7). 즉 이 점검은 '치명'이 아니라
      '조용한 열화'를 조기에 드러내는 용도다.
    """
    con = _open_db()
    if con is None:
        return []
    try:
        rows = con.execute(
            "SELECT replace(date,'-',''), COUNT(*) FROM korea_indicators "
            "GROUP BY date ORDER BY date DESC LIMIT 15").fetchall()
    except Exception:
        return []
    finally:
        try:
            con.close()
        except Exception:
            pass
    full = [str(d) for d, n in rows if n and n >= INDICATOR_FULL_MIN]
    if not full:
        return [("indicator_cov", "전섹터 지표", False,
                 "korea_indicators 에 전섹터(>=%d종목) 갱신 기록이 최근 15일 내 없음 "
                 "— 복구: 대시보드 %s" % (INDICATOR_FULL_MIN, _ind_hint()))]
    last_full = full[0]
    age = _age_bdays(last_full)
    if age <= INDICATOR_STALE_BDAYS:
        return [("indicator_cov", "전섹터 지표", True, f"최신 전섹터 갱신 {last_full}")]
    return [("indicator_cov", "전섹터 지표", False,
             f"전섹터 지표가 {age}영업일째 미갱신(마지막 full {last_full}) — "
             f"주간 갱신(일요일) 실패 의심. 강도가 오래된 폴백 지표로 계산돼 눌릴 수 "
             f"있음. 복구: 대시보드 {_ind_hint()}")]


def check_holiday_calendar():
    """[2026-10-09] krx_holidays.txt 가 비었거나, 12월인데 다음해 휴장일이 없으면 알림.
    목록이 없으면 휴장일을 거래일로 취급(=종전 동작)할 뿐 매매가 깨지진 않지만,
    휴장일 매매·오경보가 되살아나므로 KRX 공고(매년 12월) 반영을 상기시킨다."""
    if not _HOLIDAYS:
        return [("holiday_cal", "휴장일 달력", False,
                 "krx_holidays.txt 가 없거나 비어 있음 — 공휴일을 거래일로 취급 중")]
    if TODAY.month == 12 and not any(h.startswith(str(TODAY.year + 1)) for h in _HOLIDAYS):
        return [("holiday_cal", "휴장일 달력", False,
                 f"{TODAY.year + 1}년 KRX 휴장일이 krx_holidays.txt 에 없음 — "
                 f"KRX 공고 확인 후 추가 필요(1월 1일부터 공휴일을 거래일로 오판)")]
    return []


def check_signals():
    """신호 생성 — 평일 18:35 이후, 오늘 live_signal/kis_signal 로그가 있나(=작업 실행됨)."""
    out = []
    if IS_TRADING_DAY and _after("18:35"):
        out.append(("sig_kiwoom", "본계좌 신호생성(18:30)", _ran_today("live_signal_*.log"),      # [§157] 이름만
                    "오늘 live_signal 미실행"))
        out.append(("sig_kis", "가상매매 신호·재계산(18:31)", _ran_today("kis_signal_*.log"),
                    "오늘 18:31 작업(run_kis_signal) 미실행"))
    return out


def _recent_trading_dates(days):
    """최근 N 거래일(YYYYMMDD) — 트레이더 실행 로그 kiwoom_YYYYMMDD.log 로 판정.

    주문 CSV 는 '주문이 있는 날'에만 생기므로 그것으로 달력을 잡으면 창이 실제보다
    길어져 둔감해진다. 트레이더 로그는 매 거래일 생성되므로 이쪽이 정확하다.
    """
    # [§148] 키움 모의 트레이더가 멈춘 뒤에도 달력이 이어지게 본계좌 트레이더 로그(real_kiwoom_YYYYMMDD.log)도 함께 본다.
    ds = set()
    for f in glob.glob(os.path.join(_HERE, "logs", "kiwoom_*.log")) + glob.glob(os.path.join(_HERE, "logs", "real_kiwoom_*.log")):
        b = os.path.basename(f)
        d = b[7:15] if b.startswith("kiwoom_") else b[12:20]
        if d.isdigit():
            ds.add(d)
    return sorted(ds)[-days:]


def check_idle_buying(days=5):
    """[2026-08-09 신설] '연속 N거래일 매수 0건'을 잡는다.

    배경: 8월 초 강도 임계 6.0 이 5거래일 중 4일의 매수를 전부 차단해 계좌가 전액
    현금이 됐는데 **경보가 한 건도 없었다**. 반대로 무해한 스냅샷 지연 같은 건 매번
    시끄럽게 알렸다 — 정작 중요한 상태 변화를 놓치는 전형적 감시 공백이었다.
    (임계가 시장에 비해 높거나, 신호 생성이 조용히 죽었거나, 예산이 0 일 때 걸린다.)

    거래일 달력은 '트레이더 실행 로그'(kiwoom_YYYYMMDD.log — 매 거래일 생성)로 잡는다.
    주문 CSV 는 주문이 있는 날에만 생기므로 그것만 세면 창이 실제보다 길어져 둔감해진다.
    """
    out = []
    if not (IS_TRADING_DAY and _after("09:30")) or "kiwoom" in _RETIRED:   # [§148] 키움 모의 주문 기록 기준 점검
        return out
    try:
        # 최근 N 거래일(트레이더가 실제로 돈 날)
        dates = _recent_trading_dates(days)
        if len(dates) < days:
            return out                       # 이력이 짧으면 판정 보류
        bought = 0
        for d in dates:
            p = os.path.join(_KIWOOM_DIR, f"orders_{d}.csv")
            if not os.path.exists(p):
                continue                     # 그날 주문 0건 = 매수도 0건
            try:
                with open(p, encoding="utf-8-sig") as fh:
                    bought += sum(1 for ln in fh if ",buy," in ln)
            except Exception:
                return out                   # 읽기 실패 시 오탐 방지
        out.append(("idle_buying", f"매수 활동(최근 {days}거래일)", bought > 0,
                    f"{dates[0]}~{dates[-1]} 매수 0건 — 강도 임계가 시장 대비 높거나 "
                    f"신호/예산 이상일 수 있음(현금 보유 상태). 의도한 것이면 무시"))
    except Exception:
        pass
    return out


# 주문 원장 '전부 실패' 판정에서 빼는 일시적·주문 단위 거부 문구(계좌는 정상) — check_account_blocked ②
_TRANSIENT_ORDER_MSGS = ("429", "EGW00201", "EGW00215", "초당",
                         "장시작전", "장종료", "장마감",
                         # [2026-12-10] 주문 '가격'이 그날 가격제한폭·호가단위를 벗어난 거부 — 그 주문 하나의 문제.
                         #   12-07 레인보우로보틱스 익절지정가(목표가 > 상한가)가 RC4027 '모의투자 상/하한가 오류'로
                         #   거부된 1건이 '최근 3거래일 전부 실패'로 집계돼 12-09 18:50 정지 스위치가 걸렸고,
                         #   12-10 모의·본계좌 오전 매수가 모두 빠졌다(계좌는 정상).
                         "RC4027", "상/하한가", "상하한가", "호가단위")


def check_account_blocked(days=3):
    """[2026-08-20 신설] '계좌 자체가 주문을 못 받는' 상태를 잡는다.

    실사고: 08-10 부터 KIS 모의계좌가 msg_cd=40910000 '모의투자 주문이 불가한
    계좌입니다' 로 매수·매도를 전부 거부했다. 종목 단위 주문 실패와 같은 모양의
    '[실패] …' 한 줄만 남고 exit 0 이라 열흘간 감지되지 않았고, 그 사이 만기가
    지난 보유 1종목이 청산되지 못한 채 남았다. 매수 0건(idle_buying)만으로는
    '살 게 없어서'와 '살 수가 없어서'를 구분하지 못하므로 별도 감시가 필요하다.

    판정 (2026-09-16 전면 교체 — 문구 목록 → **주문 결과**):
      ① 당일 장전 탐침이 fatal 이면 즉시 이상(가장 신선한 증거)
      ② **주문 원장에서 '시도했는데 전부 실패'를 잡는다** — 문구와 무관
      ③ 보조로 기존 거부 문구 스캔(문구를 알면 더 빨리 잡히므로 남겨둔다)

    ②를 넣은 이유: 종전 판정이 문구 화이트리스트 5개였는데, 09-16 키움이
    'RC5006:모의투자 개인공매도이수전용 계좌입니다' 로 거부하자 **한 개도 걸리지
    않아 워치독이 "정상 16/16"을 찍었다.** 강도 5.76 통과 종목을 못 산 날인데도.
    화이트리스트는 증권사가 새 문구를 쓰는 순간 반드시 뚫린다. 반면 '주문을
    시도했는데 하나도 안 나갔다'는 문구가 무엇이든 성립한다.

    HTTP 429(초당 주문한도)는 실패에서 제외한다 — 계좌 사고가 아니라 일시적
    한도초과이고 재시도 경로가 이미 있다(실측: 06-24 09:01 에 3건 429 → 09:48 재시도 성공).
    """
    out = []
    words = ("주문이 불가한 계좌", "사용할 수 없는 계좌", "해지된 계좌",
             "정지된 계좌", "계좌가 없습니다")

    # [2026-09-19] **해결 선언보다 오래된 증거는 보지 않는다.**
    #   사용자가 원인을 고치고 kill_switch 를 해제하면 그 시점 이전의 실패 기록은
    #   '이미 처리된 사고'다. 그런데 창(최근 3거래일)에 남아 있는 동안은 계속 걸려
    #   해제 → 다음 워치독이 재발동 → 다시 해제가 무한 반복된다(09-20 실측: 09-16
    #   주문 실패와 09-17 탐침 기록이 계좌 교체 후에도 재발동을 일으킬 상태였다).
    #   해제 이후에 생긴 증거만 보면, 진짜로 안 고쳐졌을 땐 그날 새 실패가 즉시 잡힌다.
    #   [2026-12-10] 계좌별 스위치 — 해제 시점도 계좌별(그 계좌·전체 해제 중 늦은 쪽).
    def _since(acct):
        try:
            import kill_switch as _ks
            _on, _st, _ = _ks.status(acct)
            if not _on:
                return str((_st or {}).get("released_at") or "")[:10].replace("-", "")
        except Exception:
            pass
        return ""

    global _BLOCKED_ACCTS
    _BLOCKED_ACCTS = []
    blocked = {}                             # 계좌 → 근거 문구(계좌마다 따로 판정 — §115)

    # [2026-08-21] 1순위 증거는 당일 08:50 탐침 결과다. 로그 스캔만 하면 '가장 최근
    # 주문을 시도한 날'(만기가 없으면 며칠 전)이 근거로 잡혀 경보가 낡아 보인다.
    try:
        with open(os.path.join(_HERE, "db", "preopen_probe_result.json"),
                  encoding="utf-8") as f:
            pr = json.load(f)
        probed = str(pr.get("probed_at", ""))[:10].replace("-", "")
        for k in ("kiwoom", "kis"):
            if k in _RETIRED:
                continue                     # [§148] 끝낸 계좌
            sk = _since(k)
            if pr.get(k, {}).get("fatal") and not (sk and probed and probed < sk):
                blocked[k] = (f"{k} 계좌가 주문을 거부 ({pr.get('probed_at','?')} 장전 탐침 실측) — "
                              f"모의투자 계좌 기간만료/재발급 확인 필요. 매수·매도·만기청산 전부 불가")
    except Exception:
        pass   # 탐침 기록이 없거나 깨졌으면 아래 원장으로 판정

    # ── ② 결과 기반: 최근 days 거래일 주문 원장에서 '전부 실패' 판정 ──────────
    # 계좌 사고가 아닌 '일시적·시간대' 거부는 판정에서 뺀다(그날 계좌는 멀쩡하다):
    #   429/EGW00201/EGW00215·초당 = 초당 주문한도, 장시작전·장종료·장마감 = 거래시간 밖.
    #   [2026-11-20] 11-19 수능일(10:00 지연개장)에 09:00 손절 1건이 '모의투자 장시작전'으로
    #   거부됐는데, 그 1건이 '최근 3거래일 전부 실패'로 집계돼 신규매수 정지가 발동한 실사례.
    #   [2026-12-10] 본계좌 원장(db/kiwoom_real/orders_*.csv, 실주문만)도 본다 — 본계좌는 이제
    #   본계좌 자신의 주문 실패로만 멈춘다.
    for label, acct, folder, pat in (("키움", "kiwoom", _KIWOOM_DIR, "orders_{d}.csv"),
                                     ("KIS", "kis", _KIWOOM_DIR, "kis_orders_{d}.csv"),
                                     ("본계좌", "real", os.path.join(_HERE, "db", "kiwoom_real"), "orders_{d}.csv")):
        if acct in blocked or acct in _RETIRED:
            continue
        since = _since(acct)
        ok_n, bad, unreadable = 0, [], False
        for d in _recent_trading_dates(days):
            if since and d < since:
                continue                     # 해결 선언 이전의 실패는 이미 처리된 사고
            p = os.path.join(folder, pat.format(d=d))
            if not os.path.exists(p):
                continue                     # 그날 주문 0건 — 판정 재료 없음
            try:
                import csv as _csv
                with open(p, encoding="utf-8-sig", newline="") as fh:
                    for r in _csv.DictReader(fh):
                        msg = (r.get("msg") or "")
                        if msg.startswith("[직접]"):
                            continue             # [§138] 사용자의 직접 매매 기록 — 이 프로그램의 주문 성패가 아니다
                        if str(r.get("ok", "")).strip().lower() == "true":
                            ok_n += 1
                        elif not any(t in msg for t in _TRANSIENT_ORDER_MSGS):
                            bad.append(f"{d} {r.get('side','')} {r.get('name','')} — {msg[:90]}")
            except Exception:
                unreadable = True            # 읽기 실패 시 오탐 방지(그 계좌 판정 보류)
                break
        if not unreadable and bad and ok_n == 0:
            blocked[acct] = (f"{label} 최근 {days}거래일 주문 {len(bad)}건이 **전부 실패**"
                             f"(성공 0건) — 계좌 단위 사고 의심. " + " / ".join(bad[:3]) +
                             (" → 본계좌 주문 상태(증권사 앱) 확인 필요" if acct == "real" else
                              " → 모의투자 계좌 기간만료·재발급·계좌성격 변경 확인 필요"))

    # ── ③ 보조: 기존 거부 문구 스캔(알려진 문구면 원장보다 빨리 잡힌다) ───────
    if not blocked:
        recent = sorted(glob.glob(os.path.join(_LOGS, "kis_trader_*.log"))
                        + glob.glob(os.path.join(_LOGS, "kis_stop_*.log"))
                        + glob.glob(os.path.join(_HERE, "logs", "kiwoom_*.log")),
                        key=os.path.getmtime)[-(days * 4):]
        hits = {}
        for p in recent:
            try:
                txt = open(p, encoding="utf-8", errors="replace").read()
            except Exception:
                continue
            if any(w in txt for w in words):
                b = os.path.basename(p)
                hits.setdefault("kis" if b.startswith("kis_") else "kiwoom", []).append(b)
        for acct, fs in hits.items():
            if acct in _RETIRED:
                continue
            blocked[acct] = (f"주문 거부(계좌 단위) 로그 {len(fs)}건: {', '.join(fs[:3])} — "
                             f"모의투자 계좌 기간만료/재발급 확인 필요. 매수·매도·만기청산 전부 불가")

    if blocked:
        _BLOCKED_ACCTS = list(blocked)
        out.append(("account_blocked", "계좌 주문 가능 여부", False, " / ".join(blocked.values())))
    else:
        out.append(("account_blocked", "계좌 주문 가능 여부", True, ""))
    return out


_BLOCKED_ACCTS = []          # 마지막 check_account_blocked 가 '주문 불가'로 본 계좌들 → check_kill_switch


def check_ai_pipeline(max_days=9):
    """[2026-08-09 신설] AI 파이프라인이 '실제로 완주한 지' 며칠 됐나.

    배경: 종전엔 락 스킵을 실패로 보고 매번 경보했는데, 정작 중요한 건 '스킵됐다'가
    아니라 **학습이 오랫동안 완주하지 못하고 있다**는 사실이다. 스킵은 정상 상황
    (정기 실행이 수동 실행과 겹침)에서도 나므로 경보로 쓰면 양치기 소년이 된다.
    → 스킵은 조용히 넘기고(run_ai_pipeline.bat, exit 0), 여기서 '완주 이력'만 본다.
    주간 실행(일요일 03:00)이므로 9일이면 한 주를 통째로 건너뛴 것.
    """
    out = []
    try:
        logs = sorted(glob.glob(os.path.join(_LOGS, "ai_pipeline_*.log")))
        last_done = None
        for f in reversed(logs):                 # 최신 로그부터 'DONE' 을 찾는다
            try:
                with open(f, encoding="utf-8", errors="replace") as fh:
                    if "AI pipeline DONE" in fh.read():
                        base = os.path.basename(f)          # ai_pipeline_YYYYMMDD_HHMM.log
                        last_done = base[12:20]
                        break
            except Exception:
                continue
        if not last_done or not last_done.isdigit():
            return out                            # 이력 없음 — 판정 보류(오탐 방지)
        age = (TODAY - date(int(last_done[:4]), int(last_done[4:6]), int(last_done[6:8]))).days
        # [2026-08-29] 문구를 판정에 맞춘다. 종전엔 정상일 때도 "건너뛰어지고
        # 있음"이라고 말했다 — 0일 전 완주인데 경고문이 붙으니 앞뒤가 안 맞고,
        # 알림으로 상태를 판단하는 시스템에서 이런 문구는 신뢰를 갉아먹는다.
        ok = age <= max_days
        note = "정상" if ok else "주간 학습이 건너뛰어지고 있음"
        out.append(("ai_pipeline", "AI 파이프라인 완주", ok,
                    f"마지막 완주 {last_done} ({age}일 전) — {note}"))
    except Exception:
        pass
    return out


# ── 작업 스케줄러 결과 감시 (2026-08-30 신설) ────────────────────────────────
# 종전 감시는 전부 '결과물'을 봤다 — 데이터 최신성·신호·매매·스냅샷.
# 그래서 **결과물이 없는 작업은 감시 자체가 불가능**했다.
# 실제 사고: \KIS_Monthly 가 존재하지도 않는 monthly_xlsx_builder.py 를 실행하도록
# 등록돼 있었고, 2026-06-12 등록 이후 3회 전부 실패(rc=2, 파일 없음)했는데
# 아무도 몰랐다. exit 0 도 아니고 예외도 아니다 — 작업 스케줄러 안에서만 실패한다.
#
# 왜 schtasks /fo csv 가 아니라 Get-ScheduledTask 인가:
#   schtasks 의 CSV 헤더는 **로캘에 따라 번역된다**(한국어 Windows 에선 '마지막 결과',
#   '실행할 작업'). 헤더 이름을 박아두면 PC 를 바꾸거나 언어팩이 달라지는 순간
#   조용히 깨진다 — 감시 코드가 조용히 깨지는 건 감시가 없는 것보다 나쁘다.
#   Get-ScheduledTask 는 속성명이 로캘과 무관하다. (2026-10-28 PC 이관 대비)

# 대상 범위 — 운영 작업 전부. 루트 \KIS_* 11개는 종전에 통째로 감시 밖이었다.
_TASK_SCOPE_PS = r"$_.TaskPath -like '\StockAI\*' -or $_.TaskName -like 'KIS_*'"

# 실패가 아닌 결과 코드. 좁게 잡으면 매일 오탐이 뜨고, 넓게 잡으면 감시가 무의미해진다.
_TASK_OK_RESULTS = {
    0:          "성공",
    267009:     "실행 중",                 # 0x41301
    267011:     "아직 실행된 적 없음",       # 0x41303
    267014:     "사용자가 종료",             # 0x41306
    2147750687: "이미 실행 중(중복 방지)",    # 0x8004131F
    # [2026-10-09] 0x800710E0 '요청 거부' — 트리거가 떴는데 시작이 거부됨. 두 경우뿐이다:
    #  (a) 이전 인스턴스가 아직 실행 중(IgnoreNew) — 상주형 KIS_Tick_Collector 가 부팅 때
    #      AtLogOn+밀린 트리거 2개를 받으며 매번 이 코드 → 10-02 이후 매일 오경보.
    #  (b) 배터리 조건 거부 — fix_task_power.bat / register_tasks.ps1(@pw)로 제거됨.
    # 어느 쪽이든 '실제로 안 돈 매매'는 check_trading/check_signals 가 결과물로 따로 잡는다.
    2147946720: "시작 거부(이미 실행 중)",   # 0x800710E0
}

# 자주 보는 실패 코드는 뜻을 붙여준다(숫자만 보면 아무도 조치하지 않는다).
_TASK_ERR_HINT = {
    1:          "실행 대상이 비정상 종료",
    2:          "실행할 파일을 찾을 수 없음",
    267010:     "작업이 사용 안 함 상태",
    2147943467: "프로세스가 예기치 않게 종료됨",   # 0x8007042B
    2147942402: "지정한 파일을 찾을 수 없음",       # 0x80070002
}


def _on_windows():
    """작업 스케줄러는 윈도우에만 있다. [2026-10-22] 함수로 뺀 이유: 테스트가 이것만 바꿔 끼워 리눅스(작업 환경)에서도
    판정 로직(꺼짐·대상 없음·실패 코드·조회 실패 경보)을 검증할 수 있게(실제 조회 _query_scheduled_tasks 는 그대로 윈도우 전용)."""
    return os.name == "nt"


def _query_scheduled_tasks():
    """작업 스케줄러 상태를 로캘 독립적으로 읽는다. → (목록, 오류메시지)."""
    import json as _json
    import subprocess
    if os.name != "nt":
        return [], None
    ps = (
        "$ErrorActionPreference='Stop';"
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
        "@(Get-ScheduledTask | Where-Object { " + _TASK_SCOPE_PS + " } | ForEach-Object {"
        "  $i = $_ | Get-ScheduledTaskInfo;"
        "  [PSCustomObject]@{"
        "    path   = $_.TaskPath + $_.TaskName;"
        "    core   = [bool]($_.TaskPath -like '\StockAI\*');"
        "    state  = [string]$_.State;"
        "    result = $i.LastTaskResult;"
        "    last   = if ($i.LastRunTime) { $i.LastRunTime.ToString('yyyy-MM-dd HH:mm') } else { '' };"
        "    exec   = (($_.Actions | ForEach-Object { ($_.Execute + ' ' + $_.Arguments).Trim() }) -join ' ;; ')"
        "  }"
        "}) | ConvertTo-Json -Compress -Depth 3"
    )
    # PATH 에 powershell 이 없는 환경(작업 스케줄러 세션·이관 직후 PC)에서
    # FileNotFoundError 로 매일 오탐이 나지 않도록 절대경로를 예비로 둔다.
    root = os.environ.get("SystemRoot", "C:" + chr(92) + "Windows")
    exes = ["powershell",
            os.path.join(root, "System32", "WindowsPowerShell", "v1.0",
                         "powershell.exe")]
    r, last = None, "실행 파일 없음"
    for exe in exes:
        try:
            r = subprocess.run([exe, "-NoProfile", "-NonInteractive", "-Command", ps],
                               capture_output=True, timeout=120)
            break
        except FileNotFoundError:
            continue
        except Exception as e:
            return None, f"{type(e).__name__}: {str(e)[:80]}"
    if r is None:
        return None, f"PowerShell 을 찾지 못했습니다({last})"
    if r.returncode != 0:
        err = r.stderr.decode("utf-8", errors="replace").strip().replace("\n", " ")
        return None, f"rc={r.returncode} {err[:100]}"
    out = r.stdout.decode("utf-8", errors="replace").strip()
    if not out:
        return None, "응답이 비어 있음"
    try:
        data = _json.loads(out)
    except Exception as e:
        return None, f"응답 해석 실패: {str(e)[:80]}"
    return ([data] if isinstance(data, dict) else data), None


def _task_missing_targets(exec_line):
    """실행 명령에서 파일 경로를 뽑아 '없는 것'만 돌려준다.

    인자에 섞인 경로까지 본다 — KIS_Monthly 는 실행 파일이 cmd 였고 정작 없는 건
    인자 쪽 .py 였다. 실행 파일만 보면 바로 그 사고를 놓친다.
    """
    import re as _re
    exts = (".bat", ".cmd", ".py", ".ps1", ".exe")
    # 경로에 올 수 없는 구분 문자들. 정규식에 역슬래시를 한 글자도 쓰지 않는다 —
    # 경로 자체가 역슬래시투성이라 이스케이프가 한 번만 어긋나도 조용히 0건이 된다
    # (실제로 첫 구현이 그렇게 실패했다: 유령 작업을 결과코드로만 잡고 경로로는 못 잡음).
    delims = '"' + "'" + chr(9) + " &|<>;"
    line = exec_line or ""
    # 따옴표로 감싼 경로(공백 포함 가능)를 먼저 떼어낸 뒤, 남은 곳에서 공백 없는 경로를 찾는다
    cands = _re.findall('"([^"]+)"', line)
    cands += _re.findall("[A-Za-z]:[^" + delims + "]+",
                         _re.sub('"[^"]*"', " ", line))
    seen, miss = set(), []
    for p in cands:
        p = p.strip().strip(",")
        low = p.lower()
        if len(p) < 4 or p[1:2] != ":" or not low.endswith(exts) or low in seen:
            continue
        seen.add(low)
        if not os.path.exists(p):
            miss.append(p)
    return miss


def _task_recovered(path, last):
    """[§126] 주간 작업이 실패한 뒤 같은 일을 수동으로 다시 돌려 완주했나 → 완주한 실행의 시작 시각('MM-DD HH:MM') 또는 None.
    작업 스케줄러의 '마지막 결과'는 다음 정기 실행(일주일 뒤)까지 실패로 남는다. 그러면 이미 해결된 일로 매일 경보가 떠서
    경보를 무시하는 습관이 생긴다(12-13 03:00 AIPipeline 실패 → 09:36 대시보드 재실행 완주 뒤에도 12-14 경보).
    지금은 AI 파이프라인만 — 완주 표시('AI pipeline DONE')가 있는 로그로 확인할 수 있는 작업."""
    if str(path).split(chr(92))[-1].lower() != "aipipeline" or not last:
        return None
    try:
        t0 = datetime.strptime(str(last), "%Y-%m-%d %H:%M")
    except ValueError:
        return None
    for f in sorted(glob.glob(os.path.join(_LOGS, "ai_pipeline_*.log")), reverse=True):
        try:
            st = datetime.strptime(os.path.basename(f)[12:25], "%Y%m%d_%H%M")
        except ValueError:
            continue
        if st <= t0:                       # 실패한 그 실행(또는 더 이전) — 여기서부터는 볼 필요 없음
            break
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                if "AI pipeline DONE" in fh.read():
                    return st.strftime("%m-%d %H:%M")
        except Exception:
            continue
    return None


def check_scheduled_tasks():
    """작업 스케줄러가 '실제로 무엇을 반환했는가'를 직접 읽는다.

    세 가지를 본다:
      (a) StockAI 폴더의 작업이 '사용 안 함' 으로 꺼져 있는가 — 운영 작업은 전부 켜져 있어야 한다.
          (루트 KIS_* 에는 의도적으로 꺼둔 레거시가 있어 대상에서 뺀다)
      (b) 실행 대상 파일이 실제로 존재하는가 — '등록은 됐는데 실행 대상이 없다' 유형.
      (c) 마지막 결과 코드가 실패인가 — 실행 중/미실행/중복방지는 실패가 아니다.

    조회 자체가 실패하면 **조용히 넘기지 않고 알린다**. 이 점검이 침묵하면
    이 점검을 만든 이유가 그대로 사라지기 때문이다.
    """
    out = []
    if not _on_windows():
        return out
    tasks, err = _query_scheduled_tasks()
    if err:
        return [("sched_tasks", "작업 스케줄러", False,
                 f"작업 목록을 읽지 못했습니다 — {err} (감시 공백 상태)")]
    if not tasks:
        return [("sched_tasks", "작업 스케줄러", False,
                 "등록된 StockAI/KIS 작업이 하나도 없습니다 — 작업이 통째로 사라졌을 수 있습니다")]

    disabled, missing, failed, recovered = [], [], [], []
    for t in tasks:
        path = str(t.get("path", "?"))
        state = str(t.get("state", "")).lower()
        if state == "disabled":
            if t.get("core"):        # StockAI 폴더 = 운영 필수 작업
                disabled.append(path)
            continue                      # 꺼진 작업은 실행되지 않으므로 결과 판정 제외
        for p in _task_missing_targets(t.get("exec", "")):
            missing.append((path, p))
        rc = t.get("result")
        if isinstance(rc, int) and rc not in _TASK_OK_RESULTS:
            hint = _TASK_ERR_HINT.get(rc, "")
            when = t.get("last") or "실행 이력 없음"
            fixed = _task_recovered(path, t.get("last"))
            if fixed:                     # [§126] 실패 뒤 수동 재실행으로 완주 — 경보 아님(정상 줄에 적어 둔다)
                recovered.append(f"{path.split(chr(92))[-1]} {when} 실패 → {fixed} 재실행 완주")
                continue
            failed.append(f"{path} rc={rc}"
                          + (f"({hint})" if hint else "")
                          + f" — 마지막 {when}")

    n = len(tasks)
    if disabled:
        out.append(("sched_disabled", "운영 작업 켜짐", False,
                    "꺼져 있음: " + ", ".join(disabled[:5])
                    + " — 해당 작업은 이제 아예 실행되지 않습니다"))
    if missing:
        out.append(("sched_target", "작업 실행 대상", False,
                    "실행 대상 파일 없음: "
                    + "; ".join(f"{tn} → {fp}" for tn, fp in missing[:4])
                    + " — 이 작업은 매번 실패만 반복합니다(삭제하거나 파일을 만드세요)"))
    if failed:
        out.append(("sched_result", "작업 실행 결과", False,
                    "마지막 실행 실패: " + " / ".join(failed[:4])))
    if not (disabled or missing or failed):
        out.append(("sched_tasks", "작업 스케줄러", True,
                    f"정상(작업 {n}개 — 켜짐 상태·실행 대상·마지막 결과 모두 이상 없음)"
                    + (" · " + " / ".join(recovered) if recovered else "")))
    return out



def check_trading():
    """매매 작업 — 평일 09:10 이후, 오늘 kis/kiwoom 트레이더 로그가 있나.

    [2026-07-07] 키움 추가 — 기존엔 KIS 만 감시해 키움 매매(09:03)가 조용히
    죽어도 못 잡았음. 키움 로그는 outputs\\logs\\kiwoom_YYYYMMDD.log."""
    out = []
    if IS_TRADING_DAY and _after("09:10"):
        if "kis" not in _RETIRED:                   # [§148] 끝낸 모의계좌는 실행 점검 안 함
            out.append(("trade_kis", "KIS 매매(09:01)", _ran_today("kis_trader_*.log"),
                        "오늘 kis_trader 미실행"))
        if "kiwoom" not in _RETIRED:
            out.append(("trade_kiwoom", "키움 매매(09:03)", _ran_today(f"kiwoom_{TODAY_STR}.log"),
                        "오늘 kiwoom_trader 미실행"))
    if IS_TRADING_DAY and _after("15:35") and "kiwoom" not in _RETIRED:
        # [2026-07-12] 로그 '파일 존재'는 09:03 매수 실행이 이미 만족시킴 — 15:21 매도
        # (만기+서킷브레이커, 키움의 유일한 청산 경로)가 죽어도 무경보이던 사각지대.
        # 오후 실행이 남기는 '오후 모드' 마커로 실행 여부를 직접 확인.
        # [2026-07-17] '시작 마커'→'완료 마커' 전환 — KIS PM 이 시작 직후 ReadTimeout 으로
        # 죽었는데 시작 마커가 이미 찍혀 [OK] 로 통과한 실사례. 끝까지 완주해야 찍히는
        # 완료 마커(트레이더가 마지막에 print)로 크래시도 잡는다.
        out.append(("trade_kiwoom_pm", "키움 매도(15:21)",
                    _log_contains_today(f"kiwoom_{TODAY_STR}.log", "오후 모드 완료"),
                    "오늘 15:21 매도(만기/서킷브레이커) 완주 흔적 없음(미실행 또는 도중 크래시)"))
        # [2026-07-17] KIS 만기매도 PM 트리거 감시 — KisTraderPM(15:21, daily-pm) 재등록
        # 확인 후 활성화(재등록 전에 넣으면 매일 오탐이라 보류했던 항목).
        # KIS 로그는 실행별 파일(kis_trader_YYYYMMDD_HHMM.log)이라 글롭 검색.
    if IS_TRADING_DAY and _after("15:35") and "kis" not in _RETIRED:
        out.append(("trade_kis_pm", "KIS 만기매도(15:21)",
                    _any_log_contains_today("kis_trader_*.log", "[daily-pm] 완료"),
                    "오늘 15:21 만기매도(daily-pm) 완주 흔적 없음(미실행 또는 도중 크래시)"))
    # [2026-11-02 §96] 키움 본계좌 — 작업을 등록해 한 번이라도 돈 적이 있고(최근 7일 로그) 모드가 '끔'이 아닐 때만
    # (등록 전엔 매일 '미실행' 오경보가 나지 않게). 로그는 real_kiwoom_YYYYMMDD.log(모의 kiwoom_*.log 와 겹치지 않는 이름).
    if IS_TRADING_DAY and _real_active():
        if _after("09:10"):
            out.append(("trade_real", "본계좌 매매(09:00)", _ran_today(f"real_kiwoom_{TODAY_STR}.log"),
                        "오늘 본계좌 트레이더 미실행"))
        if _after("15:35"):
            out.append(("trade_real_pm", "본계좌 매도(15:21)",
                        _log_contains_today(f"real_kiwoom_{TODAY_STR}.log", "오후 모드 완료"),
                        "오늘 본계좌 15:21 매도(만기·손절) 완주 흔적 없음(미실행 또는 도중 크래시)"))
    return out


def _real_active():
    """본계좌 감시 대상인가 — 모드가 '끔'이 아니고 최근 7일 안에 본계좌 실행 로그가 있음."""
    try:
        import real_account as _ra
        if _ra.get_mode() == "off":
            return False
    except Exception:
        pass
    from datetime import timedelta
    days = {(TODAY - timedelta(days=i)).strftime("%Y%m%d") for i in range(1, 8)}
    return any(os.path.exists(os.path.join(r, f"real_kiwoom_{d}.log")) for r in (_LOGS, _OUT_LOGS) for d in days)


def check_snapshots():
    """잔고 스냅샷 — 평일 15:45 이후, KIS/키움 스냅샷 날짜가 오늘인가(=status 갱신됨).

    [2026-07-07] 키움 snapshot.json 추가 — 15:40 run_kis_status.bat 가 키움 status 도
    함께 갱신하므로 같은 시각 기준으로 점검(기존엔 KIS 만 감시)."""
    out = []
    if IS_TRADING_DAY and _after("15:45"):
        if "kis" not in _RETIRED:                   # [§148]
            out.append(("snap_kis", "KIS 잔고 스냅샷(15:40)", _snap_date("kis_snapshot.json") == TODAY_STR,
                        f"오늘 미갱신(최신 {_snap_date('kis_snapshot.json') or '없음'})"))
        if "kiwoom" not in _RETIRED:
            out.append(("snap_kiwoom", "키움 잔고 스냅샷(15:40)", _snap_date("snapshot.json") == TODAY_STR,
                        f"오늘 미갱신(최신 {_snap_date('snapshot.json') or '없음'})"))
    return out



def check_kill_switch(results):
    """[2026-08-27] 3층 안전장치 — 사고 조건이면 신규매수를 실제로 **정지**시킨다.

    종전 watchdog 은 알리기만 했다. 2026-08 에 bat 손상 3일 무실행 / KIS 계좌
    12일 주문불가 / 청산 반복 실패가 전부 '경보는 갔지만 매매는 계속'이었다.
    여기서 다루는 세 조건은 임계 최적화가 필요 없다 — 발생 자체가 사고다.

    results: run_all_checks() 결과. 이미 판정된 항목을 재활용해 이중 판정을 피한다.
    반환: watchdog 리포트에 붙일 (key, label, ok, detail) 리스트.
    """
    out = []
    try:
        import kill_switch as ks
    except Exception as e:
        return [("kill_switch", "정지 스위치", False, f"모듈 로드 실패: {str(e)[:60]}")]

    by = {k: (ok, det) for k, _lbl, ok, det in results}

    # [2026-12-10] 계좌별로 판정·발동한다 — 사고 난 계좌만 멈춘다(종전: 스위치 하나라
    #   키움 모의의 주문 거부 판정으로 본계좌 매수까지 멈춤, 12-10 실사례).
    trips = []                                     # [(계좌, 사유, 상세)]
    # ① 계좌가 주문을 거부 — check_account_blocked 결과 재사용(어느 계좌인지 = _BLOCKED_ACCTS)
    if by.get("account_blocked", (True, ""))[0] is False:
        for acct in (_BLOCKED_ACCTS or ["all"]):
            trips.append((acct, "order_blocked", by["account_blocked"][1][:200]))
    # ② 트레이더 무실행 — 오늘 매매 시각이 지났는데 실행 흔적이 없음
    if by.get("trade_kis", (True, ""))[0] is False and _no_run_days("kis_trader_*.log") >= 2:
        trips.append(("kis", "no_run", f"KIS 트레이더 {_no_run_days('kis_trader_*.log')}거래일 연속 무실행"))
    if by.get("trade_kiwoom", (True, ""))[0] is False and _no_run_days("kiwoom_*.log") >= 2:
        trips.append(("kiwoom", "no_run", f"키움 트레이더 {_no_run_days('kiwoom_*.log')}거래일 연속 무실행"))
    # ③ 청산 실패 반복 — 최근 로그에서 청산 실패 문구가 2일 이상(계좌별)
    ef = _exit_fail_days(by_account=True)
    if isinstance(ef, int):                        # 하위호환(테스트가 정수로 바꿔 끼우는 경우)
        ef = {"all": ef}
    for acct, n in ef.items():
        if n >= 2:
            trips.append((acct, "exit_failed", f"만기/손절 청산 실패가 {n}거래일에서 관측됨"))

    msgs, seen = [], set()
    for acct, reason, detail in trips:
        if acct in seen:
            continue                               # 한 계좌에 사유 여럿이면 첫 사유만(종전 우선순위)
        seen.add(acct)
        if ks.engage(reason, detail, account=acct):
            msgs.append(f"신규매수 정지 발동({ks.ACCOUNTS.get(acct, acct)}) — {detail}")

    on, st, err = ks.status()
    if msgs:
        out.append(("kill_switch", "정지 스위치", False, " / ".join(msgs)))
    elif on:
        lst = ks.engaged_list()
        out.append(("kill_switch", "정지 스위치", False,
                    "정지 중 — " + " · ".join(f"{e.get('account_label', k)}: {e.get('reason_text','?')}"
                                               f"({e.get('engaged_at','?')})" for k, e in lst) +
                    " — 원인 확인 후 kill_switch.py release [계좌]"))
    elif err:
        out.append(("kill_switch", "정지 스위치", False, f"상태 읽기 실패: {err}"))
    else:
        out.append(("kill_switch", "정지 스위치", True, ""))
    return out


def _no_run_days(pattern, look=6):
    """최근 거래일 중 해당 로그가 없는 연속 일수(오늘부터 거슬러)."""
    import re as _re
    days = sorted({_re.search(r"(\d{8})", os.path.basename(p)).group(1)
                   for root in (_LOGS, _OUT_LOGS)
                   for p in glob.glob(os.path.join(root, pattern))
                   if _re.search(r"(\d{8})", os.path.basename(p))})
    if not days:
        return 0
    # 달력 평일 기준으로 거슬러 올라가며 로그 없는 날을 센다
    from datetime import timedelta
    have = set(days)
    n = 0
    d = TODAY
    for _ in range(look):
        if d.weekday() < 5 and d.strftime("%Y%m%d") not in _HOLIDAYS:   # 휴장일 제외(10-09)
            if d.strftime("%Y%m%d") in have:
                break
            n += 1
        d -= timedelta(days=1)
    return n


def _exit_fail_days(look=4, by_account=False):
    """최근 로그에서 '매도(청산) 주문 실패'가 관측된 거래일 수.

    [2026-11-21] 줄 단위로 본다. 종전엔 파일 **어디든** '청산 실패'류와 '매도 오류'가
    함께 있으면 셌는데, 11-21 실측으로 두 가지가 섞여 들어왔다:
      ① 11-20 로그는 실패가 '초당한도'였는데도, 같은 파일에 찍힌 kill_switch 안내문
         (사유에 전날의 '매도 오류' 문구를 인용)을 근거로 셌다 — 경보가 경보를 낳음.
      ② 11-19 는 수능 지연개장('장시작전') 거부, 키움은 매도가 아닌 익절지정가 거부.
    → '이틀 연속 청산 실패'로 정지 스위치가 걸렸다. 계좌·주문 경로는 정상이었다.
    이제 '[실패]'로 시작하고 '매도'가 들어 있으며 일시 거부(_TRANSIENT_ORDER_MSGS)가
    아닌 줄만 센다. (매수 실패 줄에는 '매수'만 들어 있어 섞이지 않는다.)
    """
    import re as _re
    days = set()
    by = {}                                  # [2026-12-10] 계좌별 — real_kiwoom_ = 본계좌, kiwoom_ = 키움 모의
    for root in (_LOGS, _OUT_LOGS):
        for p in sorted(glob.glob(os.path.join(root, "*.log")),
                        key=os.path.getmtime)[-40:]:
            base = os.path.basename(p)
            if not ("kis_trader" in base or "kiwoom_" in base):
                continue
            acct = "kis" if "kis_trader" in base else ("real" if base.startswith("real_kiwoom") else "kiwoom")
            m = _re.search(r"(\d{8})", base)
            if not m:
                continue
            try:
                lines = open(p, encoding="utf-8", errors="replace").read().splitlines()
            except Exception:
                continue
            for line in lines:
                s = line.strip()
                if (s.startswith("[실패]") and "매도" in s
                        and not any(t in s for t in _TRANSIENT_ORDER_MSGS)):
                    days.add(m.group(1))
                    by.setdefault(acct, set()).add(m.group(1))
                    break
    if by_account:
        return {k: len(v) for k, v in by.items()}
    return len(days)


_KRX_PW_EXPIRED = "패스워드 변경 필요"
_KRX_LOGIN_FAIL = "KRX 로그인 실패"
_KRX_LOGIN_OK = "KRX 로그인 완료"


def check_krx_login(max_age_days=3):
    """[2026-12-07 신설] KRX 로그인 실패(특히 비밀번호 만료)를 원인 그대로 알린다.

    실사고: 12-04(금) 08:30 부터 KRX 가 '패스워드 변경 필요'로 로그인을 막아 그날 15:50 일봉
    수집이 실패했다. 알림은 12-07 아침 '유니버스 1거래일 밀림 — 매수 건너뜀'(결과)만 왔고
    원인은 로그를 열어야 알 수 있어 하루치 매수를 놓쳤다. KRX 는 주기적으로 비밀번호 변경을
    요구하므로 다시 생긴다 → 08:30(krx_)·15:50(paper_) 로그의 로그인 결과를 직접 본다.

    판정: 최근 max_age_days 안의 krx_/paper_ 로그 중 로그인 흔적이 있는 가장 최근 파일에서
      마지막 실패가 마지막 성공보다 뒤면 이상. 고친 뒤 다음 실행이 성공하면 자동으로 해제.
    """
    cands = []
    for root in (_LOGS, _OUT_LOGS):
        for pat in ("krx_*.log", "paper_*.log"):
            cands += glob.glob(os.path.join(root, pat))
    limit = NOW.timestamp() - max_age_days * 86400
    cands = sorted((f for f in set(cands) if os.path.getmtime(f) >= limit),
                   key=os.path.getmtime, reverse=True)
    for f in cands:
        try:
            txt = open(f, encoding="utf-8", errors="replace").read()
        except Exception:
            continue
        i_exp, i_fail, i_ok = (txt.rfind(_KRX_PW_EXPIRED), txt.rfind(_KRX_LOGIN_FAIL),
                               txt.rfind(_KRX_LOGIN_OK))
        if max(i_exp, i_fail, i_ok) < 0:
            continue                               # 로그인 흔적 없는 파일 — 더 예전 것을 본다
        name = os.path.basename(f)
        if i_exp > i_ok:
            return [("krx_login", "KRX 로그인", False,
                     f"KRX 비밀번호 만료(패스워드 변경 필요) — {name}. data.krx.co.kr 에서 변경 후 "
                     f".env 두 곳(outputs·Stock_AI_Project)의 KRX_PW 수정. 그 전까지 일봉 수집 실패 → "
                     f"다음 거래일 매수 건너뜀")]
        if i_fail > i_ok:
            return [("krx_login", "KRX 로그인", False,
                     f"KRX 로그인 실패 — {name}. .env 의 KRX_ID/KRX_PW 또는 KRX 사이트 상태 확인. "
                     f"그 전까지 일봉 수집 실패 → 다음 거래일 매수 건너뜀")]
        break
    return [("krx_login", "KRX 로그인", True, "")]


def check_kis_account_expiry():
    """KIS 모의계좌 3개월 자동 종료 예고(2026-11-25 신설) — kis_account.expiry_alert().

    D-14·7·3·1·0·만료 후, 그리고 신규 매수 중단이 시작되는 날에만 '이상'으로 올린다.
    키에 단계와 만료일이 들어 있어 같은 단계는 하루 한 번만 나간다(watchdog_state).
    상태 파일이 없으면 점검 자체를 생략 — 정지 스위치 판정 대상도 아니다.
    """
    if "kis" in _RETIRED:                          # [§148] KIS 모의를 그만둬 만료 예고도 안 함
        return []
    try:
        import kis_account as _KA
        hit = _KA.expiry_alert()
        if _KA.load() is None:
            return []
    except Exception as e:
        return [("kis_expiry", "KIS 모의계좌 만료", True, f"확인 생략({e})")]
    if hit:
        key, msg = hit
        return [(key, "KIS 모의계좌 만료", False, msg)]
    return [("kis_expiry", "KIS 모의계좌 만료", True, "")]


def run_all_checks():
    results = []
    results.append(check_scheduler())
    results += check_data()
    results += check_krx_login()            # KRX 비밀번호 만료·로그인 실패(2026-12-07 신설)
    results += check_indicator_coverage()   # 전섹터 지표 붕괴(2026-09-04 신설)
    results += check_holiday_calendar()     # 휴장일 목록 누락(2026-10-09 신설)
    results += check_signals()
    results += check_trading()
    results += check_snapshots()
    results += check_idle_buying()     # 연속 매수 0건(2026-08-09 신설)
    results += check_account_blocked() # 계좌 자체 주문불가(2026-08-20 신설)
    results += check_ai_pipeline()     # 주간 학습 완주 이력(2026-08-09 신설)
    results += check_kis_account_expiry()  # KIS 모의 3개월 만료 예고(2026-11-25 신설)
    # 작업 스케줄러가 '무엇을 반환했는가'를 직접 읽는다.
    # 종전 감시는 결과물만 봐서, 결과물이 없는 작업은 감시할 수 없었다.
    # (\KIS_Monthly 가 없는 스크립트를 3개월간 실패 — 2026-08-30 신설)
    results += check_scheduled_tasks()
    # 3층 안전장치 — 위 판정 결과를 받아 '사고'면 신규매수를 실제로 정지시킨다.
    # (알리기만 하던 종전 동작의 공백. 2026-08-27 신설)
    results += check_kill_switch(results)
    return results


# ── 상태(중복 알림 방지) ──────────────────────────────────────────────────────
def _load_state():
    try:
        s = json.loads(open(_STATE, encoding="utf-8").read())
        if s.get("date") == TODAY.isoformat():
            return s
    except Exception:
        pass
    return {"date": TODAY.isoformat(), "alerted": []}


def _save_state(s):
    try:
        os.makedirs(os.path.dirname(_STATE), exist_ok=True)
        with open(_STATE, "w", encoding="utf-8") as f:
            json.dump(s, f, ensure_ascii=False)
    except Exception:
        pass


def main():
    daily = "--daily" in sys.argv
    results = run_all_checks()
    fails = [(k, lbl, det) for (k, lbl, ok, det) in results if not ok]
    n_total, n_ok = len(results), len(results) - len(fails)

    state = _load_state()
    new_fails = [(k, lbl, det) for (k, lbl, det) in fails if k not in state["alerted"]]

    try:
        import notifier
    except Exception as e:
        print(f"[watchdog] notifier 임포트 실패: {e}")
        notifier = None

    msg = None
    if daily:
        # 하루 마감 하트비트 — 정상이어도 보냄(침묵=경보 원리)
        if fails:
            body = "\n".join(f"• {lbl}: {det}" for _, lbl, det in fails)
            msg = f"⚠️ [감시] 마감 점검 — 이상 {len(fails)}건 (정상 {n_ok}/{n_total})\n{body}\n(미해결 항목 점검 요망)"
        else:
            msg = f"✅ [감시] 오늘 점검 정상 ({n_ok}/{n_total} 통과) — {TODAY.isoformat()}"
        # 마감 땐 모든 현재 이상을 alerted 처리
        state["alerted"] = sorted(set(state["alerted"]) | {k for k, _, _ in fails})
    elif new_fails:
        body = "\n".join(f"• {lbl}: {det}" for _, lbl, det in new_fails)
        msg = f"⚠️ [감시] 점검 이상 {len(new_fails)}건 ({NOW.strftime('%m/%d %H:%M')})\n{body}"
        state["alerted"] = sorted(set(state["alerted"]) | {k for k, _, _ in new_fails})

    # 콘솔 출력(수동 점검/로그용)
    print(f"[watchdog] {NOW.strftime('%Y-%m-%d %H:%M')}  정상 {n_ok}/{n_total}"
          + (f", 이상 {len(fails)}건" if fails else ""))
    for k, lbl, ok, det in results:
        # OK 행에 실패 문구(det)를 그대로 찍으면 "[OK] ... 미실행" 같은 모순 출력이
        # 됨(2026-07-17 판독 혼선 실사례) — 정상 행은 '정상'으로만.
        print(f"  [OK] {lbl}: 정상" if ok else f"  [XX] {lbl}: {det}")

    if msg and notifier is not None:
        sent = notifier.safe_send(msg) if hasattr(notifier, "safe_send") else notifier.send(msg)
        print(f"[watchdog] 텔레그램 전송: {sent}")
    elif msg:
        print(f"[watchdog] (notifier 없음) 미전송 메시지:\n{msg}")
    else:
        print("[watchdog] 신규 이상 없음 — 알림 생략")

    _save_state(state)


if __name__ == "__main__":
    main()
