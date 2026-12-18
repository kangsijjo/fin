# -*- coding: utf-8 -*-
"""
real_signal_check.py — [§132 2026-12-18] 대시보드 [본계좌 신호 재검증]

장중에 본계좌 전략 설정을 바꾼 뒤(§131) 그 설정으로 오늘 매수를 하려면:
  ① 오늘 신호(전 거래일 종가 기준)를 지금 본계좌 설정으로 다시 만든다 — live_signal.py --real-only
     (이미 있는 날짜·종목·전략 신호는 그대로, 새 전략·빠진 신호만 추가. 모의계좌 신호는 안 건드림)
  ② 지금 [본계좌 매수]를 누르면 살 종목을 주문 없이 계산한다 — kiwoom_trader.py plan-now (본계좌 프로필)
     (오늘 이미 산 종목 제외 · 지금 잔고·빈 칸 · 강도/AI 재채점 · 기준 점수 · 주문가능 현금 — 실제 매수와 같은 고르기)
  ③ 결과를 로그와 텔레그램으로 → 확인 뒤 [본계좌 매수]

주문·원장 변경은 없다. 결과: db/kiwoom_real/plan_now.json · logs/run_real_signal_check.log
"""
import json
import os
import subprocess
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

PLAN_PATH = os.path.join(HERE, "db", "kiwoom_real", "plan_now.json")
SIGNAL_TIMEOUT = 900        # 일봉 전체 읽기 + 본계좌 전략 신호(첫 캐시 재생성이면 몇 분)
PLAN_TIMEOUT = 240          # 잔고·시세 조회 + 강도 재확인(trade_plan 과 같음)


def _run(cmd, extra_env=None, timeout=600):
    env = {k: v for k, v in os.environ.items() if k != "KIWOOM_PROFILE"}   # 본계좌 프로필은 필요한 단계에만
    env.update(extra_env or {}, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    try:
        p = subprocess.run(cmd, cwd=HERE, env=env, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout)
        out = (p.stdout or "") + (p.stderr or "")
        rc = p.returncode
    except subprocess.TimeoutExpired:
        out, rc = f"시간 초과({timeout}s)", -1
    print(out.rstrip())
    return rc, out


def _send(text):
    try:
        import notifier
        notifier.safe_send(text)
    except Exception as e:
        print(f"[warn] 텔레그램 전송 실패: {e}")


def main():
    t0 = datetime.now()
    print(f"=== 본계좌 신호 재검증 {t0:%Y-%m-%d %H:%M:%S} ===")
    print("\n[1/2] 지금 본계좌 설정으로 오늘 신호 다시 만들기")
    rc1, out1 = _run([sys.executable, "-u", os.path.join(HERE, "live_signal.py"), "--real-only"], timeout=SIGNAL_TIMEOUT)
    sig_line = next((ln.strip() for ln in out1.splitlines() if ln.strip().startswith("[본계좌] 신호")), "")
    if rc1 != 0 or "생성 실패" in out1 or "모드 '끔'" in out1:
        why = ("본계좌 모드 '꺼짐'" if "모드 '끔'" in out1 else f"신호 생성 실패(rc={rc1})")
        _send(f"🔎 [본계좌 신호 재검증] 중단 — {why}. logs/run_real_signal_check.log 확인")
        return 1

    print("\n[2/2] 지금 [본계좌 매수]를 누르면 살 종목 계산(주문 없음)")
    rc2, _ = _run([sys.executable, "-u", os.path.join(HERE, "kiwoom_trader.py"), "plan-now"],
                  {"KIWOOM_PROFILE": "real"}, timeout=PLAN_TIMEOUT)
    d = None
    try:
        if os.path.exists(PLAN_PATH) and os.path.getmtime(PLAN_PATH) >= t0.timestamp() - 2:
            with open(PLAN_PATH, encoding="utf-8") as f:
                d = json.load(f)
    except Exception as e:
        print(f"[warn] 결과 읽기 실패: {e}")
    if d is None:
        _send(f"🔎 [본계좌 신호 재검증] 신호는 다시 만들었지만 매수 예정 계산 실패(rc={rc2}) — "
              "logs/run_real_signal_check.log 확인")
        return 1

    import trade_plan as TP
    d["_label"] = "💰 키움 본계좌"
    block = TP.account_block(d, "now")
    head = f"🔎 [본계좌 신호 재검증] {datetime.now():%H:%M} — 지금 본계좌 설정 기준"
    tail = ("→ 이대로 사려면 데이터+로그 탭 [본계좌 매수]" if d.get("buys")
            else "→ 지금 [본계좌 매수]를 눌러도 살 종목이 없습니다")
    text = "\n".join(x for x in (head, sig_line, block, tail) if x)
    print("\n" + text)
    _send(text)
    return 0 if d.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
