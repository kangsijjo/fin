"""
kis_account.py — KIS 모의계좌 수명 관리 (2026-11-25 신설)

배경
  KIS 모의투자 계좌는 약 3개월마다 자동 종료된다(실측: 2026-08-22 개설 → 11-20 마지막 정상
  거래 → 11-23 08:50 '모의투자 주문이 불가한 계좌'). 11-23 종료 때 보유 3종목이 계좌와 함께
  사라져 손절·만기 매도를 못 했고, 거래 통계에 '끝나지 않은 거래'로 남았다.

하는 일
  ① 개설일을 기록해 예상 만료일 계산 (db/kis_account.json)
  ② 만료 전 freeze_days 동안 KIS **신규 매수만** 중단 → 보유분이 만기·손절로 정상 청산된 뒤
     계좌가 끝나게 한다 (kis_trader.cmd_buy 가 buy_frozen() 을 본다. 매도 경로는 무관)
  ③ watchdog 이 D-14·7·3·1·0 과 매수중단 시작일에 텔레그램 예고 (expiry_alert())
  ④ 재발급 뒤 원장·자산추이·개설일을 한 번에 정리 (renew — kis_renew.ps1 이 호출)

상태 파일 db/kis_account.json
  {"account": "50225154", "opened": "20261125", "term_days": 90, "freeze_days": 35}
  term_days   개설 → 예상 만료(달력일). 08-22 → 11-20(마지막 정상 거래일) = 90일.
  freeze_days 만료 몇 달력일 전부터 신규 매수 중단. 최대 보유 20거래일 ≈ 28달력일 + 여유 7일.
  파일이 없거나 깨지면 **아무것도 막지 않는다**(fail-open) — 수명 관리가 매매를 멈추는 사고 방지.

CLI (C:\\fin\\outputs 에서)
  .venv\\Scripts\\python.exe kis_account.py status
  .venv\\Scripts\\python.exe kis_account.py renew --account 50225154 [--opened 20261125] [--yes]
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import date, datetime, timedelta

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

_HERE = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(_HERE, "db", "kis_account.json")
LEDGER_PATH = os.path.join(_HERE, "db", "kis", "kis_positions.csv")
EQUITY_PATH = os.path.join(_HERE, "db", "kiwoom", "kis_equity_history.csv")
LEDGER_HEADER = "code,entry_px,strategy,signal_date,holding_days"

DEFAULT_TERM_DAYS = 90
DEFAULT_FREEZE_DAYS = 35
ALERT_DAYS = (14, 7, 3, 1, 0)


# ── 상태 ──────────────────────────────────────────────────────────────────────
def load() -> dict | None:
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            d = json.load(f)
        datetime.strptime(str(d["opened"]), "%Y%m%d")      # 형식 검증
        return d
    except Exception:
        return None


def save(d: dict) -> None:
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_PATH)


def _today(today) -> date:
    if today is None:
        return date.today()
    if isinstance(today, str):
        return datetime.strptime(today, "%Y%m%d").date()
    return today


def expiry(d: dict) -> date:
    opened = datetime.strptime(str(d["opened"]), "%Y%m%d").date()
    return opened + timedelta(days=int(d.get("term_days", DEFAULT_TERM_DAYS)))


def days_left(today=None) -> int | None:
    d = load()
    if not d:
        return None
    return (expiry(d) - _today(today)).days


def buy_frozen(today=None) -> tuple[bool, str]:
    """(중단 여부, 사유). 상태 파일이 없으면 (False, '')."""
    d = load()
    if not d:
        return False, ""
    left = (expiry(d) - _today(today)).days
    freeze = int(d.get("freeze_days", DEFAULT_FREEZE_DAYS))
    if left <= freeze:
        return True, (f"KIS 모의계좌 예상 만료 {expiry(d):%Y-%m-%d} (D-{max(left, 0)}) — "
                      f"만료 {freeze}일 전부터 신규 매수 중단, 보유분은 만기·손절로 정리 중")
    return False, ""


def expiry_alert(today=None) -> tuple[str, str] | None:
    """오늘 알릴 일이 있으면 (중복방지 키, 문구). watchdog 이 하루 한 번만 보낸다."""
    d = load()
    if not d:
        return None
    t = _today(today)
    exp = expiry(d)
    left = (exp - t).days
    freeze = int(d.get("freeze_days", DEFAULT_FREEZE_DAYS))
    tail = " → 재발급 후 kis_renew.ps1 실행"
    if left < 0:
        return (f"kis_expiry_over_{exp:%Y%m%d}",
                f"KIS 모의계좌 예상 만료일({exp:%Y-%m-%d})이 지났습니다{tail}")
    if left in ALERT_DAYS:
        return (f"kis_expiry_D{left}_{exp:%Y%m%d}",
                f"KIS 모의계좌 만료 D-{left} ({exp:%Y-%m-%d}, 계좌 {d.get('account', '?')}){tail}")
    if left == freeze:
        return (f"kis_expiry_freeze_{exp:%Y%m%d}",
                f"KIS 신규 매수 중단 시작 — 만료 {exp:%Y-%m-%d}까지 {left}일, 보유분만 정리합니다")
    return None


def _fmt_status(today=None) -> str:
    d = load()
    if not d:
        return "[kis_account] 상태 파일 없음 — 만료 관리 꺼짐(매수 제한 없음)"
    t = _today(today)
    exp = expiry(d)
    frozen, _ = buy_frozen(t)
    freeze_from = exp - timedelta(days=int(d.get("freeze_days", DEFAULT_FREEZE_DAYS)))
    return (f"[kis_account] 계좌 {d.get('account', '?')} · 개설 {d['opened']} · "
            f"예상 만료 {exp:%Y-%m-%d} (D-{(exp - t).days}) · "
            f"매수 중단 시작 {freeze_from:%Y-%m-%d} · 지금 {'매수 중단' if frozen else '정상'}")


# ── 재발급 정리 ───────────────────────────────────────────────────────────────
def renew(account: str, opened: str | None = None, yes: bool = False) -> int:
    """새 모의계좌로 전환된 뒤의 로컬 정리. .env 교체·점검 통과 후에 부른다.

    1) 브로커 잔고 조회 — 새 계좌인데 보유가 있으면 원장을 지우지 않고 멈춘다
    2) 원장 백업 후 비우기
    3) 자산추이에 '새 계좌 시작' 행 추가(실제 예수금)
    4) db/kis_account.json 갱신(term_days·freeze_days 는 이전 값 유지)
    """
    opened = opened or date.today().strftime("%Y%m%d")
    datetime.strptime(opened, "%Y%m%d")
    os.chdir(_HERE)                                   # kis_trader 의 상대경로(.env·db) 기준
    import kis_trader as kt

    print(f"[renew] 새 계좌 {account} / .env 계좌 {kt._CANO}-{kt._ACNT_PRDT_CD}")
    if kt._CANO != str(account)[:8]:
        print("[renew][중단] .env 의 KIS_MOCK_ACCOUNT 가 입력한 계좌와 다릅니다 — .env 먼저 교체하세요")
        return 2

    deposit, positions = kt.KISMockClient().get_balance()
    print(f"[renew] 잔고 조회 OK — 예수금 {deposit:,}원 / 보유 {len(positions)}종목")
    if positions:
        print("[renew][중단] 새 계좌에 보유 종목이 있습니다 — 새 계좌가 아니거나 이미 매매 중입니다. "
              "원장을 지우지 않습니다.")
        return 2

    if not yes:
        if input("원장 비우기·자산추이 구분·개설일 기록을 진행할까요? (y/N) ").strip().lower() != "y":
            print("[renew] 취소")
            return 1

    stamp = datetime.now()
    if os.path.exists(LEDGER_PATH):
        bak = f"{LEDGER_PATH}.bak_{stamp:%Y%m%d_%H%M}"
        shutil.copy2(LEDGER_PATH, bak)
        print(f"[renew] 원장 백업 → {os.path.basename(bak)}")
    os.makedirs(os.path.dirname(LEDGER_PATH), exist_ok=True)
    with open(LEDGER_PATH, "w", encoding="utf-8-sig", newline="") as f:
        f.write(LEDGER_HEADER + "\n")
    print("[renew] 원장 비움")

    os.makedirs(os.path.dirname(EQUITY_PATH), exist_ok=True)
    new_file = not os.path.exists(EQUITY_PATH)
    with open(EQUITY_PATH, "a", newline="", encoding="utf-8-sig") as f:   # kis_trader 와 같은 방식
        if new_file:
            f.write("date,time,deposit,n_positions\n")
        f.write(f"{stamp:%Y%m%d},{stamp:%H:%M},{int(deposit)},0\n")
    print(f"[renew] 자산추이에 새 계좌 시작 행 추가 (예수금 {deposit:,})")

    prev = load() or {}
    save({"account": str(account), "opened": opened,
          "term_days": int(prev.get("term_days", DEFAULT_TERM_DAYS)),
          "freeze_days": int(prev.get("freeze_days", DEFAULT_FREEZE_DAYS))})
    print(_fmt_status())
    return 0


def _cli() -> int:
    ap = argparse.ArgumentParser(description="KIS 모의계좌 수명 관리")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    r = sub.add_parser("renew")
    r.add_argument("--account", required=True)
    r.add_argument("--opened")
    r.add_argument("--yes", action="store_true")
    a = ap.parse_args()
    if a.cmd == "status":
        print(_fmt_status())
        return 0
    return renew(a.account, a.opened, a.yes)


if __name__ == "__main__":
    sys.exit(_cli())
