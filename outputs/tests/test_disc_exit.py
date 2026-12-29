"""[§179] 본계좌 — 보유 중 '전환청구권 행사·최대주주 변경·결정 철회' 공시 → 다음 거래일 15:21 매도. 저녁 예고·기록·자사주 연장 기록."""
import csv
import json
import os
import sys
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from test_real_account import FakeApi, _item, real_kt  # noqa: E402,F401
from test_trade_plan import TODAY, _real_signals, keep_notifier  # noqa: E402,F401

YDAY = (datetime.now() - timedelta(days=1)).strftime("%Y%m%d")
OLD = (datetime.now() - timedelta(days=10)).strftime("%Y%m%d")


def _dart(tmp, day, rows):
    d = tmp / "db" / "dart" / f"{day[:4]}-{day[4:6]}"
    d.mkdir(parents=True, exist_ok=True)
    with open(d / f"{day}.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["rcept_no", "stock_code", "report_nm", "rcept_dt"])
        for i, (code, nm) in enumerate(rows):
            w.writerow([f"{day}{i:06d}", code, nm, day])


def test_disc_exit_codes_window_and_categories(real_kt):
    kt, RA, tmp = real_kt
    kt._DISC_DAY.clear()
    kt.save_kiwoom_position("111111", 1000, "rsi_vol", OLD, 20, qty=5)
    kt.save_kiwoom_position("222222", 1000, "rsi_vol", OLD, 20, qty=5)
    kt.save_kiwoom_position("333333", 1000, "rsi_vol", YDAY, 20, qty=5)
    _dart(tmp, YDAY, [("111111", "전환청구권행사"), ("222222", "주요사항보고서(유상증자결정)"),
                      ("333333", "최대주주변경")])
    _dart(tmp, TODAY, [("222222", "최대주주변경")])
    pos = {c: {"qty": 5} for c in ("111111", "222222", "333333", "444444")}
    dx = kt._disc_exit_codes(pos)                                   # 어제까지
    assert set(dx) == {"111111"} and dx["111111"][1] == "전환청구권 행사"
    assert "222222" not in dx, "유상증자는 보유 중 매도 유형이 아님(근거 부족)"
    assert "333333" not in dx, "신호일 당일 공시는 보유 중이 아님(매수 전 — §167 영역)"
    dx2 = kt._disc_exit_codes(pos, through=TODAY)                  # 저녁 예고는 오늘까지
    assert set(dx2) == {"111111", "222222"} and dx2["222222"][1] == "최대주주 변경"
    kt.DISC_EXIT_ON = False
    assert kt._disc_exit_codes(pos) == {}
    kt.DISC_EXIT_ON = True


def test_disc_skip_still_only_skip_categories(real_kt):
    kt, RA, tmp = real_kt
    kt._DISC_DAY.clear()
    _dart(tmp, YDAY, [("555555", "최대주주변경"), ("555555", "주요사항보고서(유상증자결정)")])
    h = kt._disc_hits("555555", YDAY)
    assert [x[1] for x in h] == ["유상증자"], "매수 전 거르기는 종전 3유형만"


def test_evening_plan_lists_disclosure_sell(real_kt, keep_notifier, monkeypatch):
    kt, RA, tmp = real_kt
    kt._DISC_DAY.clear()
    kt.MODE, kt.DRY = "live", False
    kt.save_kiwoom_position("444444", 1_000, "high_500d_filt", OLD, 20, qty=5)
    _dart(tmp, TODAY, [("444444", "전환청구권행사")])
    api = FakeApi(pages=[[_item("444444", 5, 1_100, 1_000, name="공시종목")]], deposit=3_000_000, quotes={})
    kt._API_BUNDLE = api
    monkeypatch.setattr(kt, "codes_due_for_exit", lambda today=None: set())
    monkeypatch.setattr(kt, "_next_trading_day", lambda d=None: "20261231")
    _real_signals(tmp, [("111111", "high_500d_filt", 10_000)], TODAY)
    assert kt._run_plan("plan-next") == 0 and api.orders == []
    p = json.load(open(tmp / "db" / "kiwoom_real" / "plan_next.json", encoding="utf-8"))
    assert [r["code"] for r in p["sells"]] == ["444444"] and p["sells"][0]["why"].startswith("공시 매도 — 전환청구권 행사")
    assert p["preflight"]["ok"] is True


def test_cmd_sell_sells_and_records_disc_exit(real_kt, captured_notifications, monkeypatch):
    kt, RA, tmp = real_kt
    kt._DISC_DAY.clear()
    kt.MODE, kt.DRY = "live", False
    kt.save_kiwoom_position("444444", 1_000, "high_500d_filt", OLD, 20, qty=5)
    kt.save_kiwoom_position("666666", 1_000, "high_500d_filt", OLD, 20, qty=3)     # 만기 + 보유 중 자사주 → 기록만
    _dart(tmp, YDAY, [("444444", "결정철회"), ("666666", "주요사항보고서(자기주식취득결정)")])
    api = FakeApi(pages=[[_item("444444", 5, 1_100, 1_000, name="공시종목"), _item("666666", 3, 1_200, 1_000, name="만기종목")]],
                  deposit=0, quotes={})
    kt._API_BUNDLE = api
    monkeypatch.setattr(kt, "codes_due_for_exit", lambda today=None: {"666666"})
    monkeypatch.setattr(kt, "_today_close_map", lambda: {"444444": 1_100, "666666": 1_200})
    kt.cmd_sell()
    assert sorted(kw["stk_cd"] for k, kw in api.orders if k == "sell") == ["444444", "666666"]
    log = list(csv.DictReader(open(tmp / "db" / "kiwoom_real" / "disc_exit.csv", encoding="utf-8-sig")))
    assert [r["code"] for r in log] == ["444444"] and log[0]["category"] == "결정 철회" and log[0]["holding_days"] == "20"
    ext = list(csv.DictReader(open(tmp / "db" / "kiwoom_real" / "ext_shadow.csv", encoding="utf-8-sig")))
    assert [r["code"] for r in ext] == ["666666"] and ext[0]["category"] == "자사주 취득"
    assert any("보유 중 공시로 매도" in m and "444444" in m for m in captured_notifications)
