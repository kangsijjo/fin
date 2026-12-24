"""[§155] 본계좌만 — 신호일 밤 애프터마켓에서 −3% 이상 빠진 신호는 다음날 안 산다(가상 매매는 그대로). 기록·예고·알림."""
import json
import os
import sys

import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from test_real_account import FakeApi, SIG_DATE, _signals, real_kt  # noqa: E402,F401
from test_trade_plan import TODAY, _real_signals, keep_notifier  # noqa: E402,F401


def _am(tmp, day, rows):
    d = tmp / "db" / "aftermarket"
    d.mkdir(parents=True, exist_ok=True)
    pd.DataFrame([{"date": day, "code": c, "name": c, "close_1530": 0, "am_price": 0, "am_chg_pct": v} for c, v in rows]) \
        .to_csv(d / f"am_{day}.csv", index=False, encoding="utf-8-sig")


def test_live_buy_skips_aftermarket_drop_and_records_once(real_kt, captured_notifications):
    kt, RA, tmp = real_kt
    kt.MODE, kt.DRY = "live", False
    kt._AM_CACHE.clear()
    _signals(tmp, [("111111", "high_500d_filt", 10_000), ("222222", "high_52w_filt", 20_000)])
    _am(tmp, SIG_DATE, [("111111", -3.2), ("222222", -2.9)])
    api = FakeApi(deposit=10_000_000, quotes={"111111": (10_000, 13_000), "222222": (20_000, 26_000)})
    kt._API_BUNDLE = api
    kt.cmd_buy()
    bought = [kw["stk_cd"] for side, kw in api.orders if side == "buy"]
    assert bought == ["222222"], "−3.2% 는 빼고, −2.9% 는 산다"
    log = pd.read_csv(tmp / "db" / "kiwoom_real" / "am_skip.csv", dtype={"code": str, "signal_date": str})
    assert list(log["code"]) == ["111111"] and float(log["am_chg_pct"].iloc[0]) == -3.2 and log["signal_date"].iloc[0] == SIG_DATE
    assert any("애프터마켓 급락" in m and "111111" in m for m in captured_notifications)
    kt._record_am_skips([{"code": "111111", "name": "x", "strategy": "s", "close": 1, "am_chg": -3.2, "signal_date": SIG_DATE}])
    assert len(pd.read_csv(tmp / "db" / "kiwoom_real" / "am_skip.csv")) == 1, "같은 날 같은 종목은 한 줄"


def test_no_aftermarket_file_means_no_skip(real_kt):
    kt, RA, tmp = real_kt
    kt.MODE, kt.DRY = "live", False
    kt._AM_CACHE.clear()
    _signals(tmp, [("111111", "high_500d_filt", 10_000)])
    api = FakeApi(deposit=10_000_000, quotes={"111111": (10_000, 13_000)})
    kt._API_BUNDLE = api
    kt.cmd_buy()
    assert [kw["stk_cd"] for side, kw in api.orders if side == "buy"] == ["111111"], "기록이 없으면 빼지 않는다(그대로 매수)"
    assert kt._am_change("111111", SIG_DATE, 10_000)[0] is None


def test_plan_next_shows_and_excludes(real_kt, keep_notifier):
    kt, RA, tmp = real_kt
    kt.MODE, kt.DRY = "live", False
    kt._AM_CACHE.clear()
    _real_signals(tmp, [("111111", "high_500d_filt", 10_000), ("222222", "high_52w_filt", 20_000)], TODAY)
    _am(tmp, TODAY, [("111111", -4.5)])
    api = FakeApi(deposit=3_000_000, quotes={"111111": (9_550, 13_000), "222222": (20_000, 26_000)})
    kt._API_BUNDLE = api
    assert kt._run_plan("plan-next") == 0
    p = json.load(open(tmp / "db" / "kiwoom_real" / "plan_next.json", encoding="utf-8"))
    assert [b["code"] for b in p["buys"]] == ["222222"]
    assert p["am_skip"][0]["code"] == "111111" and p["am_skip"][0]["am_chg"] == -4.5 and p["am_skip"][0]["src"] == "20:10 애프터 기록"
    assert "slot_full" in p, "칸이 차서 못 살 신호도 예고 파일에 실림"
    assert not (tmp / "db" / "kiwoom_real" / "am_skip.csv").exists(), "예고는 기록을 남기지 않는다"
    import trade_plan as TP
    txt = TP.account_block(dict(p, _label="본계좌"), "evening")
    assert "애프터 급락으로 제외" in txt and "-4.5%" in txt and "가상 매매는 그대로" in txt


def test_plan_next_falls_back_to_live_aftermarket_price(real_kt, monkeypatch):
    kt, RA, tmp = real_kt
    kt._AM_CACHE.clear()
    monkeypatch.setattr(kt, "PLAN", "next")

    class _DT:
        @staticmethod
        def now():
            import datetime as _d
            return _d.datetime(2026, 12, 23, 19, 0)
    monkeypatch.setattr(kt, "datetime", _DT)
    v, src = kt._am_change("111111", "20261223", 10_000, {"cur": 9_600})
    assert round(v, 1) == -4.0 and src == "애프터 지금"
    monkeypatch.setattr(kt, "PLAN", None)
    assert kt._am_change("111111", "20261223", 10_000, {"cur": 9_600})[0] is None, "실제 매수는 20:10 기록만 쓴다"


def test_virtual_books_untouched():
    import inspect
    import ai_paper_trader as A
    assert "AM_DROP_SKIP" not in inspect.getsource(A), "강도·AI 가상 매매는 그대로(데이터 쌓기)"
