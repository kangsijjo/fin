"""KIS 모의 — 지정 종목 1개 전량 시장가 매도 (수동 정리용, 2026-11-18).

원장에 전략·신호일이 없어 손절·만기 자동매도가 안 되는 '판정불가' 보유를 정리할 때 쓴다.

사용 (C:\\fin\\outputs 에서):
    .venv\\Scripts\\python.exe sell_one_kis.py 151860          # 수량 확인 후 y 입력
    .venv\\Scripts\\python.exe sell_one_kis.py 151860 --yes    # 확인 없이 (예약 작업용)

안전장치
  · 평일 09:00~15:20 에만 주문 (장 밖이면 중단)
  · kis_trader 와 같은 락 사용 — 정규 매매와 동시에 주문하지 않음
  · 오늘 이미 같은 종목 매도 주문 기록이 있으면 중단 (이중 주문 방지)
  · 수량은 브로커 잔고에서 직접 읽어 전량 매도
  · 주문 기록(db/kiwoom/kis_orders_YYYYMMDD.csv)·원장 정리·텔레그램 알림은 정규 매도와 같은 방식
"""
import os
import sys
from datetime import datetime

os.chdir(os.path.dirname(os.path.abspath(__file__)))   # .env·db 상대경로 기준
import kis_trader as kt  # noqa: E402


def _notify(msg):
    try:
        import notifier
        notifier.safe_send(msg)
    except Exception:
        pass


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args:
        print(__doc__)
        return 2
    code = args[0].zfill(6)
    auto = "--yes" in sys.argv

    now = datetime.now()
    if not (now.weekday() < 5 and (9, 0) <= (now.hour, now.minute) < (15, 20)):
        print(f"[중단] 평일 09:00~15:20 에만 주문합니다 (지금 {now:%a %H:%M})")
        return 2

    with kt.kis_lock(timeout=120):
        if code in kt.today_ordered_codes("sell"):
            print(f"[중단] 오늘 이미 {code} 매도 주문 기록이 있습니다 — 이중 주문 방지")
            return 0

        client = kt.KISMockClient()
        _, positions = client.get_balance()
        p = positions.get(code)
        if not p:
            print(f"[안내] {code} 보유 없음 — 원장에서만 정리")
            kt.remove_kis_position(code)
            return 0

        qty, name = int(p["qty"]), p["name"]
        if not auto:
            ans = input(f"{code} {name} {qty}주 시장가 매도할까요? (y/N) ").strip().lower()
            if ans != "y":
                print("[취소]")
                return 1

        row = {"time": datetime.now().strftime("%H:%M:%S"), "side": "sell",
               "code": code, "name": name, "strategy": "",
               "qty": qty, "price": 0, "order_type": "시장가(VTTC0801U)",
               "reason": "manual(판정불가 정리)"}
        try:
            ono = client.order_sell(code, qty)
        except Exception as e:
            kt.log_order({**row, "ok": False, "order_no": "", "msg": str(e)[:200]})
            print(f"[실패] {code} {name}: {e}")
            _notify(f"⚠ [KIS 수동매도] {name}({code}) {qty}주 실패: {str(e)[:120]}")
            return 1

        kt.log_order({**row, "ok": True, "order_no": ono, "msg": ""})
        kt.remove_kis_position(code)
        print(f"[매도주문] {code} {name} {qty}주 시장가 → 주문번호 {ono}")
        _notify(f"✅ [KIS 수동매도] {name}({code}) {qty}주 시장가 주문 접수 (주문번호 {ono})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
