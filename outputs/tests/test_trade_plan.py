# -*- coding: utf-8 -*-
"""[§110 2026-12-09] 매매 예고 — 트레이더 plan 명령(주문·원장·기록·경보 없음)과 trade_plan.py(묶어서 텔레그램)."""
import json
import os
import sys
from datetime import datetime

import pandas as pd
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
OUTPUTS = os.path.dirname(HERE)
sys.path.insert(0, OUTPUTS)
sys.path.insert(0, HERE)

from test_real_account import FakeApi, _item, real_kt  # noqa: E402,F401  (fixture 재사용)

TODAY = datetime.today().strftime("%Y%m%d")


@pytest.fixture
def keep_notifier(monkeypatch):
    """_run_plan 이 notifier 함수를 무음으로 바꾼다(실행이 끝나면 프로세스가 끝나는 전제) — 테스트 뒤 원래대로."""
    import notifier
    for fn in ("safe_send", "safe_send_once", "queue_fill", "flush_fills"):
        if hasattr(notifier, fn):
            monkeypatch.setattr(notifier, fn, getattr(notifier, fn))
    return notifier


def _real_signals(tmp, rows, sig_date):
    d = tmp / "db" / "kiwoom_real"
    d.mkdir(parents=True, exist_ok=True)
    pd.DataFrame([dict(signal_date=sig_date, name="N" + r[0], entry_price_close=r[2], holding_days=20, code=r[0],
                       strategy=r[1]) for r in rows]).to_csv(d / "signals.csv", index=False, encoding="utf-8-sig")
    m = tmp / "macro_data" / "daily"
    m.mkdir(parents=True, exist_ok=True)
    pd.DataFrame([{"code": r[0], "close": r[2], "trading_value": 1e10} for r in rows]) \
        .to_csv(m / f"{sig_date}.csv", index=False, encoding="utf-8-sig")


def test_real_plan_next_never_orders_even_live(real_kt, keep_notifier, captured_notifications):
    kt, RA, tmp = real_kt
    kt.MODE, kt.DRY = "live", False                           # 실주문 모드여도
    _real_signals(tmp, [("111111", "high_500d_filt", 10_000), ("222222", "high_52w_filt", 20_000)], TODAY)
    api = FakeApi(deposit=3_000_000, quotes={"111111": (10_000, 13_000), "222222": (20_000, 26_000)})
    kt._API_BUNDLE = api
    assert kt._run_plan("plan-next") == 0
    assert api.orders == [], "예고는 주문을 하나도 보내지 않는다"
    d = tmp / "db" / "kiwoom_real"
    assert not list(d.glob("orders_*.csv")) and not list(d.glob("inflight_*.csv")) and not list(d.glob("dryrun_*.csv"))
    assert not (d / "kiwoom_positions.csv").exists(), "원장 변경 없음"
    assert not os.path.exists(kt.GATE_LOG), "후보수 게이트 기록도 안 남김"
    p = json.load(open(d / "plan_next.json", encoding="utf-8"))
    assert p["ok"] and p["kind"] == "next" and p["mode"] == "live" and p["real"]
    assert [b["code"] for b in p["buys"]] and all(b["price"] > 0 and b["qty"] >= 1 for b in p["buys"])
    b1 = next(b for b in p["buys"] if b["code"] == "111111")
    assert b1["price"] == 10_060, "[§143·§154] 예고는 신호 종가(오늘 정규장 종가 10,000)가 내일의 전일 종가 → +6호가"
    assert p["info"]["deposit"] == 3_000_000 and p["info"]["avail"] >= 1
    assert captured_notifications == [], "예고 중엔 경보·체결 알림 없음"


def test_real_plan_next_uses_regular_close_not_aftermarket(real_kt, keep_notifier):
    """[§154] 저녁 예고의 '현재가'는 애프터마켓 가격 — 지정가는 신호 종가(오늘 정규장 종가 = 내일 기준가) +6호가로.
    12-22 HD현대마린: 종가 202,000 · 19시 애프터 200,500 → 예고 203,500 이었지만 내일 실제는 205,000."""
    kt, RA, tmp = real_kt
    kt.MODE, kt.DRY = "live", False
    _real_signals(tmp, [("443060", "high_500d_filt", 202_000), ("222222", "high_52w_filt", 10_000)], TODAY)
    api = FakeApi(deposit=3_000_000, quotes={"443060": (200_500, 262_500), "222222": (10_200, 13_000)})
    kt._API_BUNDLE = api
    assert kt._run_plan("plan-next") == 0
    p = json.load(open(tmp / "db" / "kiwoom_real" / "plan_next.json", encoding="utf-8"))
    b = {x["code"]: x for x in p["buys"]}
    assert b["443060"]["price"] == 205_000, "202,000 + 6×500"
    assert "전일 종가 202,000" in b["443060"]["ref"] and "애프터" in b["443060"]["ref"] and "200,500(-0.7%)" in b["443060"]["ref"]
    assert b["222222"]["price"] == 10_060 and "애프터에서 이미 지정가 위" in b["222222"]["ref"]
    assert api.orders == []


def test_real_plan_next_needs_today_signals(real_kt, keep_notifier):
    kt, RA, tmp = real_kt
    _real_signals(tmp, [("111111", "high_500d_filt", 10_000)], "20200102")   # 오늘 신호가 아직 없음
    kt._API_BUNDLE = FakeApi()
    assert kt._run_plan("plan-next") == 0
    p = json.load(open(tmp / "db" / "kiwoom_real" / "plan_next.json", encoding="utf-8"))
    assert p["buys"] == [] and any("아직 없음" in n for n in p["notes"])


def test_real_plan_close_sells_and_aux_buy_no_orders(real_kt, keep_notifier, monkeypatch):
    kt, RA, tmp = real_kt
    kt.MODE, kt.DRY = "live", False
    monkeypatch.setattr(kt, "_went_live_today_after_open", lambda now=None: False)
    kt.save_kiwoom_position("444444", 1_000, "high_500d_filt", "20200102", 20, qty=5)
    kt.save_kiwoom_position("333333", 1_000, "high_500d_filt", "20200102", 20, qty=4)
    api = FakeApi(pages=[[_item("444444", 5, 1_100, 1_000, name="만기종목"), _item("333333", 4, 500, 1_000),
                          _item("999999", 3, 100, 1_000)]],                  # 999999 = 사용자 종목(원장에 없음)
                  quotes={"111111": (10_000, 13_000)})
    kt._API_BUNDLE = api
    monkeypatch.setattr(kt, "codes_due_for_exit", lambda: {"444444"})
    _real_signals(tmp, [("111111", "high_500d_filt", 10_000)], "20200102")
    monkeypatch.setattr(kt, "todays_signals", lambda: [{"code": "111111", "name": "N1", "strategy": "high_500d_filt",
                                                        "entry_price_close": 10_000, "signal_date": "20200102"}])
    monkeypatch.setattr(kt, "_strength_map", lambda sigs: {("111111", "high_500d_filt"): 9.0})
    assert kt._run_plan("plan-close") == 0
    assert api.orders == []
    p = json.load(open(tmp / "db" / "kiwoom_real" / "plan_close.json", encoding="utf-8"))
    sells = {r["code"]: r for r in p["sells"]}
    assert set(sells) <= {"444444", "333333"} and "444444" in sells and sells["444444"]["why"] == "만기"
    assert "999999" not in sells, "사용자 종목은 예고에도 안 나온다"
    assert sells["444444"]["qty"] == 5 and sells["444444"]["pnl_pct"] == 10.0


def test_real_plan_now_buys_only_no_sells_no_orders(real_kt, keep_notifier, monkeypatch):
    """[§132] 본계좌 신호 재검증의 계산 — 지금 [본계좌 매수]를 누르면 살 종목만(매도 예고 없음 · 오늘 이미 산 종목 제외 · 주문 없음)."""
    kt, RA, tmp = real_kt
    kt.MODE, kt.DRY = "live", False
    kt.save_kiwoom_position("444444", 1_000, "high_500d_filt", "20200102", 20, qty=5)
    api = FakeApi(pages=[[_item("444444", 5, 1_100, 1_000)]], deposit=3_000_000,
                  quotes={"111111": (10_000, 13_000), "222222": (20_000, 26_000)})
    kt._API_BUNDLE = api
    monkeypatch.setattr(kt, "codes_due_for_exit", lambda: {"444444"})          # 만기여도 '지금' 계산엔 매도 없음
    monkeypatch.setattr(kt, "todays_signals", lambda: [
        {"code": c, "name": "N" + c, "strategy": "high_500d_filt", "entry_price_close": px, "signal_date": "20200102"}
        for c, px in (("111111", 10_000), ("222222", 20_000))])
    monkeypatch.setattr(kt, "_strength_map", lambda sigs: {(s["code"], s["strategy"]): 9.0 for s in sigs})
    monkeypatch.setattr(kt, "today_ordered_codes", lambda side=None: {"222222"} if side in (None, "buy") else set())
    assert kt._run_plan("plan-now") == 0
    assert api.orders == [], "재검증은 주문을 하나도 보내지 않는다"
    p = json.load(open(tmp / "db" / "kiwoom_real" / "plan_now.json", encoding="utf-8"))
    assert p["ok"] and p["kind"] == "now" and p["sells"] == []
    assert [b["code"] for b in p["buys"]] == ["111111"], "오늘 이미 산 222222 는 다시 안 삼"
    assert not list((tmp / "db" / "kiwoom_real").glob("orders_*.csv"))
    import trade_plan as TP
    txt = TP.account_block(dict(p, _label="본계좌"), "now")
    assert "지금 [본계좌 매수]를 누르면" in txt and "111111" in txt


def test_real_plan_mode_off(real_kt, keep_notifier):
    kt, RA, tmp = real_kt
    kt.MODE = "off"
    assert kt._run_plan("plan-next") == 0
    p = json.load(open(tmp / "db" / "kiwoom_real" / "plan_next.json", encoding="utf-8"))
    assert any("꺼짐" in n for n in p["notes"]) and p["buys"] == []


def test_kis_plan_next_stop_then_buy_no_orders(tmp_path, monkeypatch, keep_notifier):
    os.environ.setdefault("KIS_MOCK_APP_KEY", "test")
    os.environ.setdefault("KIS_MOCK_APP_SECRET", "test")
    os.environ.setdefault("KIS_MOCK_ACCOUNT", "12345678-01")
    import kis_trader as kx
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(kx, "ORDERS_DIR", str(tmp_path / "orders"))
    monkeypatch.setattr(kx, "KIS_POSITIONS_CSV", str(tmp_path / "kis_positions.csv"))
    calls = []

    class FakeClient:
        last_summary = {"deposit": 1_000_000, "orderable": 1_000_000}

        def get_balance(self, **k):
            return 1_000_000, {"036710": {"qty": 100, "name": "심텍홀딩스"}}

        def order_buy(self, *a, **k):
            calls.append(("buy", a))
            raise AssertionError("예고에서 주문하면 안 됨")

        def order_sell(self, *a, **k):
            calls.append(("sell", a))
            raise AssertionError("예고에서 주문하면 안 됨")
    monkeypatch.setattr(kx, "KISMockClient", FakeClient)
    monkeypatch.setattr(kx, "_today_close_map", lambda: {"036710": 8_500.0})
    monkeypatch.setattr(kx, "codes_due_for_exit", lambda close_map, reasons=("expire", "stop"): {"036710": "stop"})
    monkeypatch.setattr(kx, "STRATEGY_PRIORITY", ["gc_for3d"])
    monkeypatch.setattr(kx, "STRATEGY_MAX_SLOTS", {"gc_for3d": 1})
    monkeypatch.setattr(kx, "SLOT_MODE", "slots")
    monkeypatch.setattr(kx, "get_signal_strategy_map", lambda: {"036710": "gc_for3d"})
    monkeypatch.setattr(kx, "todays_signals", lambda: [{"code": "005930", "name": "삼성전자", "strategy": "gc_for3d",
                                                        "entry_price_close": 50_000, "signal_date": TODAY}])
    monkeypatch.setattr(kx, "_strength_map", lambda sigs: {("005930", "gc_for3d"): 7.0})
    monkeypatch.setattr(kx, "verify_strength", lambda sigs, strength, account=None: (strength, set()))
    monkeypatch.setattr(kx, "_strength_gate", lambda strat, sc: (True, "강도 7.00 ≥ 5"))
    import kill_switch
    monkeypatch.setattr(kill_switch, "buy_blocked", lambda *a, **k: False)
    assert kx._run_plan("plan-next") == 0
    assert calls == []
    p = json.load(open(tmp_path / "db" / "kis" / "plan_next.json", encoding="utf-8"))
    assert [r["code"] for r in p["sells"]] == ["036710"] and p["sells"][0]["why"] == "손절"
    assert [b["code"] for b in p["buys"]] == ["005930"], "손절로 비는 칸(1칸 전략)에 내일 매수 — 칸이 비었다고 본다"
    assert p["info"]["deposit"] > 1_000_000, "손절 매도 대금(추정)도 예산에"
    assert not os.path.exists(tmp_path / "orders"), "주문로그 없음"


# ── trade_plan.py ──────────────────────────────────────────────────────────────
def _fake_runner(tmp, plans):
    def run(cmd, env):
        script, arg = os.path.basename(cmd[1]), cmd[2]
        if script == "intraday_preview.py":
            out = cmd[cmd.index("--out") + 1]
            json.dump({"as_of": "2026-12-09", "updated": "2026-12-09 15:00",
                       "accounts": {"kiwoom_real": {"items": [{"code": "000001", "name": "가", "strategy": "rsi_vol",
                                                               "price": 1000}], "counts": {"rsi_vol": 1, "gc_for3d": 0},
                                                     "skipped": []},
                                    "kis": {"items": [], "counts": {}, "skipped": [], "error": "x"}}},
                      open(out, "w", encoding="utf-8"))
            return 0, "ok"
        key = "kiwoom_real" if env.get("KIWOOM_PROFILE") == "real" else ("kis" if script == "kis_trader.py" else "kiwoom")
        folder = {"kiwoom_real": "kiwoom_real", "kiwoom": "kiwoom", "kis": "kis"}[key]
        d = tmp / "db" / folder
        d.mkdir(parents=True, exist_ok=True)
        if key in plans:
            json.dump(plans[key], open(d / f"plan_{'next' if arg == 'plan-next' else 'close'}.json", "w", encoding="utf-8"))
        return (0 if key in plans else 1), "log"
    return run


_ALL_ACCOUNTS = [
    ("kiwoom_real", "💰 키움 본계좌", "kiwoom_trader.py", {"KIWOOM_PROFILE": "real"}, os.path.join("db", "kiwoom_real")),
    ("kiwoom", "🧪 키움 모의(안C)", "kiwoom_trader.py", {}, os.path.join("db", "kiwoom")),
    ("kis", "🧪 KIS 모의(안D)", "kis_trader.py", {}, os.path.join("db", "kis"))]


def test_trade_plan_evening_message(tmp_path, monkeypatch):
    import trade_plan as TP
    monkeypatch.setattr(TP, "ACCOUNTS", _ALL_ACCOUNTS)          # [§148] 여러 계좌 예고 로직 자체를 시험(모의 종료와 무관하게)
    monkeypatch.setattr(TP, "HERE", str(tmp_path))
    monkeypatch.setattr(TP, "OUT_DIR", str(tmp_path / "db" / "trade_plan"))
    monkeypatch.setattr(TP, "LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(TP, "guard", lambda kind, now=None: "")
    plans = {"kiwoom_real": {"ok": True, "real": True, "mode": "live", "account": "kiwoom_real",
                             "info": {"held": 2, "avail": 3, "deposit": 4_969_434, "max_hold": 5, "n_signals": 6},
                             "buys": [{"code": "111111", "name": "가나", "strategy": "gc_for3d", "why": "AI 점수 7.21 ≥ 5",
                                       "qty": 160, "price": 10_200, "amount": 1_632_000}],
                             "sells": [], "notes": [], "short": [{"code": "2", "name": "B", "why": "잔액"}]},
             "kis": {"ok": True, "account": "kis", "info": {"slots": {"gc_for3d": "1/1"}, "deposit": 1, "avail": 1},
                     "sells": [{"code": "036710", "name": "심텍홀딩스", "qty": 100, "why": "손절", "pnl_pct": -15.0}],
                     "buys": [], "notes": ["n"]}}
    sent = []
    rc = TP.main(["evening"], runner=_fake_runner(tmp_path, plans), send=sent.append)
    assert rc == 1, "키움 모의 계산 실패가 있으면 1"
    txt = "\n".join(sent)
    assert "아침 매매 예고" in txt and "💰 키움 본계좌 [실주문]" in txt and "보유 2/5 · 빈 칸 3" in txt
    assert "1. 가나(111111) · gc_for3d · AI 점수 7.21 ≥ 5 · 160주 약 1,632,000원" in txt
    assert "09:00 지정가 · 전일 종가+6호가까지만" in txt and "잔액 부족으로 못 삼" in txt
    assert "🔴 매도 1건 (09:01 시가)" in txt and "심텍홀딩스(036710) 100주 — 손절 (-15.0%)" in txt
    assert "🧪 키움 모의(안C)" in txt and "예고 계산 실패" in txt
    saved = json.load(open(tmp_path / "db" / "trade_plan" / f"evening_{TODAY}.json", encoding="utf-8"))
    assert set(saved["plans"]) == {"kiwoom_real", "kiwoom", "kis"}


def test_trade_plan_preclose_two_messages(tmp_path, monkeypatch):
    import trade_plan as TP
    monkeypatch.setattr(TP, "ACCOUNTS", _ALL_ACCOUNTS)
    monkeypatch.setattr(TP, "ACCT_LABEL", {k: lab for k, lab, *_ in _ALL_ACCOUNTS})
    monkeypatch.setattr(TP, "HERE", str(tmp_path))
    monkeypatch.setattr(TP, "OUT_DIR", str(tmp_path / "db" / "trade_plan"))
    monkeypatch.setattr(TP, "LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(TP, "guard", lambda kind, now=None: "")
    ok = {"ok": True, "buys": [], "sells": [{"code": "1", "name": "A", "qty": 5, "why": "만기", "pnl_pct": 3.2}]}
    sent = []
    rc = TP.main(["preclose"], runner=_fake_runner(tmp_path, {"kiwoom_real": dict(ok, real=True, mode="dryrun"),
                                                               "kiwoom": ok, "kis": ok}), send=sent.append)
    assert rc == 0 and len(sent) == 2, "① 15:21 예정을 먼저, ② 예비 후보를 끝나는 대로 따로"
    assert "오늘 15:21 매매 예고" in sent[0] and "15:21 마감 동시호가" in sent[0] and "[드라이런]" in sent[0]
    assert "내일 살 예비 후보" in sent[1] and "가(000001) rsi_vol" in sent[1] and "rsi_vol 1 · gc_for3d 0" in sent[1]
    assert "계산 실패: x" in sent[1]


def test_guard_and_split():
    import trade_plan as TP
    tue = lambda h, m: datetime(2026, 12, 8, h, m)   # noqa: E731
    TP_trading = TP._trading_day
    try:
        TP._trading_day = lambda d: d.weekday() < 5
        assert TP.guard("evening", tue(19, 0)) == "" and "16:00" in TP.guard("evening", tue(12, 0))
        assert TP.guard("preclose", tue(15, 10)) == "" and "15:17" in TP.guard("preclose", tue(15, 18))
        assert "거래일" in TP.guard("evening", datetime(2026, 12, 12, 19, 0))
        assert TP.next_trading_day(datetime(2026, 12, 11, 19, 0)).weekday() == 0, "금요일 저녁 → 월요일"
    finally:
        TP._trading_day = TP_trading
    sent = []
    TP.send_blocks(["a" * 2000, "b" * 2000, "c" * 100], send=sent.append)
    assert len(sent) == 2 and all(len(m) <= 4000 for m in sent), "4000자 제한 — 블록 단위로 나눔"


def test_preview_items_helper():
    import intraday_preview as IP
    g = [("rsi_vol", [{"code": "5930", "name": "삼성", "entry_price_close": 70000}])]
    assert IP._items(g) == [{"code": "005930", "name": "삼성", "strategy": "rsi_vol", "price": 70000}]


def test_scheduler_and_dashboard_wiring():
    src = open(os.path.join(OUTPUTS, "register_tasks.ps1"), encoding="utf-8").read()
    assert 'StockAI\\TradePlanPreclose' in src and '-At "15:10"' in src and 'StockAI\\TradePlanEvening' in src
    assert '-At "20:30"' in src and 'TradePlanEvening(20:30)' in src, "[§154] 저녁 예고는 애프터마켓 마감 뒤 20:30"
    assert '-Argument "preclose"' in src and '-Argument "evening"' in src
    bat = open(os.path.join(OUTPUTS, "run_trade_plan.bat"), encoding="utf-8").read()
    assert "trade_plan.py %*" in bat and "endlocal & exit /b %EC%" in bat
    import integrated_dashboard_server as D
    assert D._RUN_TASKS["trade_plan_evening"][-2:] == [str(D.BASE / "trade_plan.py"), "evening"]
    assert D._RUN_TASKS["trade_plan_preclose"][-1] == "preclose"
    srv = open(os.path.join(OUTPUTS, "integrated_dashboard_server.py"), encoding="utf-8").read()
    assert "runTask('trade_plan_evening'" in srv and "runTask('trade_plan_preclose'" in srv


def test_real_plan_next_lists_tomorrows_expiry_sells(real_kt, keep_notifier, monkeypatch):
    """[§173] 본계좌 저녁 예고에 '내일 15:21 만기 매도'가 나온다(매도일 전날 텔레그램) — 주문·원장 변경 없음."""
    kt, RA, tmp = real_kt
    kt.MODE, kt.DRY = "live", False
    kt.save_kiwoom_position("444444", 1_000, "high_500d_filt", "20200102", 20, qty=5)
    kt.save_kiwoom_position("333333", 1_000, "high_500d_filt", "20200102", 20, qty=4)
    api = FakeApi(pages=[[_item("444444", 5, 1_100, 1_000, name="내일만기"), _item("333333", 4, 900, 1_000),
                          _item("999999", 3, 100, 1_000)]], deposit=3_000_000, quotes={"111111": (10_000, 13_000)})
    kt._API_BUNDLE = api
    asked = []
    monkeypatch.setattr(kt, "codes_due_for_exit", lambda today=None: (asked.append(today) or {"444444", "999999"}))
    monkeypatch.setattr(kt, "_next_trading_day", lambda d=None: "20261229")
    _real_signals(tmp, [("111111", "high_500d_filt", 10_000)], TODAY)
    assert kt._run_plan("plan-next") == 0
    assert api.orders == [] and asked == ["20261229"]
    p = json.load(open(tmp / "db" / "kiwoom_real" / "plan_next.json", encoding="utf-8"))
    assert [r["code"] for r in p["sells"]] == ["444444"], "사용자 종목·내일 만기 아닌 종목은 안 나온다"
    assert p["sells"][0]["why"].startswith("만기 — 12/29 15:21") and p["sells"][0]["qty"] == 5
    import trade_plan as TP
    txt = TP.account_block(dict(p, _label="본계좌"), "evening")
    assert "🔴 매도 1건 (내일 15:21 마감 동시호가" in txt and "내일만기(444444)" in txt


def test_next_trading_day_skips_weekend_and_holiday(monkeypatch):
    import kiwoom_trader as K
    import market_calendar as MC
    from datetime import date
    monkeypatch.setattr(MC, "is_trading_day", lambda d=None, holidays=None: d.weekday() < 5 and d != date(2026, 12, 31))
    assert K._next_trading_day(date(2026, 12, 30)) == "20270101"                   # 12/31 휴장
    assert K._next_trading_day(date(2026, 12, 26)) == "20261228"
