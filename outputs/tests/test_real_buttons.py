# -*- coding: utf-8 -*-
"""[§109 2026-12-09] 데이터+로그 탭 본계좌 수동 버튼(매수·매도·잔고) — 본계좌 프로필·정규장만·자동매매 시간 차단·동시 실행 금지."""
import os
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
OUTPUTS = os.path.dirname(HERE)
sys.path.insert(0, OUTPUTS)


def test_tasks_and_env():
    import integrated_dashboard_server as D
    assert D._RUN_TASKS["real_buy"][1:] == [str(D.BASE / "kiwoom_trader.py"), "buy"]
    assert D._RUN_TASKS["real_sell"][1:] == [str(D.BASE / "kiwoom_trader.py"), "sell"]
    for t in ("real_buy", "real_sell", "real_status"):
        assert D._RUN_ENV[t] == {"KIWOOM_PROFILE": "real"}, "본계좌 프로필로만"
        assert t in D._BROKER_TASKS and t in D._REAL_TASKS
    assert "KIWOOM_PROFILE" not in D._RUN_ENV.get("kiwoom_buy", {}), "모의 버튼엔 본계좌 프로필이 새지 않음"


def test_real_order_hours(monkeypatch):
    import integrated_dashboard_server as D
    import market_calendar
    monkeypatch.setattr(market_calendar, "is_trading_day", lambda d: d.weekday() < 5)
    tue = lambda h, m: datetime(2026, 12, 8, h, m)   # noqa: E731
    assert D._real_order_block("real_buy", tue(10, 0)) == ""
    assert D._real_order_block("real_sell", tue(14, 59)) == ""
    assert "정규장" in D._real_order_block("real_buy", tue(8, 59))
    assert "정규장" in D._real_order_block("real_sell", tue(15, 30))
    assert "정규장" in D._real_order_block("real_buy", datetime(2026, 12, 12, 10, 0)), "토요일"
    assert D._real_order_block("real_status", tue(20, 0)) == "", "잔고 조회는 장 밖에도"
    assert D._trade_window_block("real_buy", tue(9, 10)) and D._trade_window_block("real_sell", tue(15, 21)), \
        "자동매매 시간(08:40~09:25·15:00~15:45)은 막힘"
    assert D._trade_window_block("real_buy", tue(9, 30)) == ""


def test_real_signal_check_task(monkeypatch, tmp_path):
    """[§132] 본계좌 신호 재검증 — 본계좌 작업(동시 실행 금지)·증권사 키 사용(자동매매 시간 차단)·정규장만."""
    import integrated_dashboard_server as D
    import market_calendar
    assert D._RUN_TASKS["real_signal_check"][1:] == [str(D.BASE / "real_signal_check.py")]
    assert "real_signal_check" in D._REAL_TASKS and "real_signal_check" in D._BROKER_TASKS
    assert "real_signal_check" not in D._REAL_ORDER_TASKS, "주문 작업이 아니다"
    monkeypatch.setattr(market_calendar, "is_trading_day", lambda d: d.weekday() < 5)
    tue = lambda h, m: datetime(2026, 12, 8, h, m)   # noqa: E731
    assert D._real_order_block("real_signal_check", tue(13, 50)) == ""
    assert "정규장" in D._real_order_block("real_signal_check", tue(19, 0))
    assert D._trade_window_block("real_signal_check", tue(9, 10)), "09:00 매수와 같은 키"
    assert "real_signal_check" in D.HTML and "본계좌 신호 재검증" in D.HTML


def test_real_signal_check_script(monkeypatch, tmp_path):
    import json
    import real_signal_check as R
    sent, cmds = [], []
    plan = tmp_path / "plan_now.json"
    monkeypatch.setattr(R, "PLAN_PATH", str(plan))
    monkeypatch.setattr(R, "_send", lambda t: sent.append(t))

    def fake_run(cmd, extra_env=None, timeout=600):
        cmds.append((cmd[-1], dict(extra_env or {})))
        if cmd[-1] == "--real-only":
            return 0, "[본계좌] 신호 5건 (새 신호 2건) · rsi_vol 3 / for_high60 2"
        plan.write_text(json.dumps({"ok": True, "real": True, "mode": "live", "kind": "now", "sells": [],
                                    "buys": [{"code": "111111", "name": "가", "strategy": "rsi_vol", "why": "v2 6.1",
                                              "qty": 10, "amount": 1_000_000}],
                                    "info": {"held": 2, "avail": 1, "max_hold": 3, "deposit": 1_000_000, "n_signals": 5}}),
                        encoding="utf-8")
        return 0, ""
    monkeypatch.setattr(R, "_run", fake_run)
    assert R.main() == 0
    assert cmds == [("--real-only", {}), ("plan-now", {"KIWOOM_PROFILE": "real"})], "신호 단계엔 본계좌 프로필 없이"
    assert sent and "새 신호 2건" in sent[0] and "가(111111)" in sent[0] and "[본계좌 매수]" in sent[0]
    # 신호 만들기가 실패하면 예정 계산으로 가지 않는다
    cmds.clear(); sent.clear()
    monkeypatch.setattr(R, "_run", lambda cmd, extra_env=None, timeout=600: (cmds.append(cmd[-1]) or (1, "boom")))
    assert R.main() == 1 and cmds == ["--real-only"] and "중단" in sent[0]


def test_api_run_flow(monkeypatch):
    import integrated_dashboard_server as D
    calls = []

    class P:
        pid = 7

        def __init__(self, running=True):
            self.r = running

        def poll(self):
            return None if self.r else 0
    monkeypatch.setattr(D._sp, "Popen", lambda cmd, **k: calls.append((cmd, k)) or P())
    monkeypatch.setattr(D, "_RUN_PROCS", {})
    h = {"X-Dashboard-Action": "1"}
    c = D.app.test_client()
    monkeypatch.setattr(D, "_real_order_block", lambda t, now=None: "장 밖" if t in D._REAL_ORDER_TASKS else "")
    monkeypatch.setattr(D, "_trade_window_block", lambda t, now=None: "")
    r = c.post("/api/run/real_buy", headers=h)
    assert r.status_code == 423 and not calls, "장 밖이면 안 띄움"
    monkeypatch.setattr(D, "_real_order_block", lambda t, now=None: "")
    d = c.post("/api/run/real_buy", headers=h).get_json()
    assert d["ok"] and calls[0][0][-1] == "buy" and calls[0][1]["env"]["KIWOOM_PROFILE"] == "real"
    d = c.post("/api/run/real_sell", headers=h).get_json()
    assert not d["ok"] and "본계좌 real_buy 실행 중" in d["msg"], "본계좌 작업끼리 동시 실행 금지"
    d = c.post("/api/run/kiwoom_buy", headers=h).get_json()
    assert d["ok"] and "KIWOOM_PROFILE" not in calls[-1][1]["env"], "모의 매수는 본계좌 프로필 없이"


def test_trader_manual_buy_checks_loss_first():
    src = open(os.path.join(OUTPUTS, "kiwoom_trader.py"), encoding="utf-8").read()
    i = src.index('elif cmd == "buy":')
    assert "if REAL:" in src[i:i + 200] and "_real_loss_check()" in src[i:i + 300] and "cmd_buy()" in src[i:i + 320]


def test_dashboard_buttons():
    src = open(os.path.join(OUTPUTS, "integrated_dashboard_server.py"), encoding="utf-8").read()
    for t, lab in (("real_buy", "본계좌 매수"), ("real_sell", "본계좌 매도"), ("real_status", "본계좌 잔고")):
        assert f"realRunTask('{t}','{lab}'" in src
    assert "async function realRunTask(task, label, reloadMs)" in src and "window.confirm(" in src
    assert "if(mode==='off')" in src, "모드 꺼짐이면 보내지 않음"
