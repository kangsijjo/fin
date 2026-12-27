"""[§167] 본계좌만 — 매수 전 '유상증자·결정 철회·전환청구권 행사' 공시가 난 신호는 안 산다(가상 매매는 그대로). 창·기록·예고·알림."""
import csv
import json
import os
import sys
from datetime import datetime, timedelta

import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from test_real_account import FakeApi, SIG_DATE, _signals, real_kt  # noqa: E402,F401
from test_trade_plan import TODAY, _real_signals, keep_notifier  # noqa: E402,F401


def _dart(tmp, day, rows, base="dart"):
    d = tmp / "db" / base / f"{day[:4]}-{day[4:6]}"
    d.mkdir(parents=True, exist_ok=True)
    with open(d / f"{day}.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["corp_code", "corp_name", "stock_code", "corp_cls", "report_nm", "rcept_no", "flr_nm", "rcept_dt", "rm"])
        for i, (code, nm) in enumerate(rows):
            w.writerow(["1", code, code, "K", nm, f"{day}{base[:1]}{i:05d}", "x", day, ""])


def _shift(day, n):
    return (datetime.strptime(day, "%Y%m%d") + timedelta(days=n)).strftime("%Y%m%d")


def test_live_buy_skips_bad_disclosure_and_records_once(real_kt, captured_notifications):
    kt, RA, tmp = real_kt
    kt.MODE, kt.DRY = "live", False
    kt._DISC_DAY.clear()
    _signals(tmp, [("111111", "high_500d_filt", 10_000), ("222222", "high_52w_filt", 20_000),
                   ("333333", "high_52w_filt", 30_000)])
    _dart(tmp, _shift(SIG_DATE, -3), [("111111", "주요사항보고서(유상증자결정)"),
                                      ("222222", "[기재정정]주요사항보고서(유상증자결정)"),      # 정정 → 안 뺌
                                      ("333333", "유상증자결정(자회사의 주요경영사항)")])         # 자회사 → 안 뺌
    _dart(tmp, _shift(SIG_DATE, -1), [("222222", "단일판매ㆍ공급계약체결")], base="dart_hist")    # 다른 유형 → 안 뺌
    api = FakeApi(deposit=10_000_000, quotes={"111111": (10_000, 13_000), "222222": (20_000, 26_000), "333333": (30_000, 39_000)})
    kt._API_BUNDLE = api
    kt.cmd_buy()
    bought = sorted(kw["stk_cd"] for side, kw in api.orders if side == "buy")
    assert bought == ["222222", "333333"], "원공시 유상증자만 뺀다"
    log = pd.read_csv(tmp / "db" / "kiwoom_real" / "disc_skip.csv", dtype=str)
    assert list(log["code"]) == ["111111"] and log["categories"].iloc[0] == "유상증자" and log["signal_date"].iloc[0] == SIG_DATE
    assert any("매수 전 공시" in m and "111111" in m for m in captured_notifications)
    kt._record_disc_skips([{"code": "111111", "name": "x", "strategy": "s", "close": 1, "cats": ["유상증자"],
                            "dates": [SIG_DATE], "titles": ["t"], "signal_date": SIG_DATE}])
    assert len(pd.read_csv(tmp / "db" / "kiwoom_real" / "disc_skip.csv")) == 1, "같은 날 같은 종목은 한 줄"


def test_window_edges(real_kt):
    kt, RA, tmp = real_kt
    kt._DISC_DAY.clear()
    sig = "20261222"
    _dart(tmp, "20261214", [("111111", "전환청구권행사")])                 # 신호일 8일 전 → 창 밖
    _dart(tmp, "20261215", [("222222", "전환청구권행사")])                 # 7일 전 → 창 안
    _dart(tmp, "20261223", [("333333", "기타주요경영사항(제3자배정유상증자결정철회)")])   # 매수일(23일) 당일 → 안 봄
    now = datetime(2026, 12, 23, 9, 0)
    assert kt._disc_hits("111111", sig, now) == []
    assert [c for _, c, _ in kt._disc_hits("222222", sig, now)] == ["전환청구권 행사"]
    assert kt._disc_hits("333333", sig, now) == []
    later = datetime(2026, 12, 24, 9, 0)                                     # 하루 늦게 사면 23일 공시도 매수 전에 보인 것
    assert [c for _, c, _ in kt._disc_hits("333333", sig, later)] == ["결정 철회"]


def test_no_files_means_no_skip(real_kt):
    kt, RA, tmp = real_kt
    kt.MODE, kt.DRY = "live", False
    kt._DISC_DAY.clear()
    _signals(tmp, [("111111", "high_500d_filt", 10_000)])
    api = FakeApi(deposit=10_000_000, quotes={"111111": (10_000, 13_000)})
    kt._API_BUNDLE = api
    kt.cmd_buy()
    assert [kw["stk_cd"] for side, kw in api.orders if side == "buy"] == ["111111"]
    assert not (tmp / "db" / "kiwoom_real" / "disc_skip.csv").exists()


def test_plan_next_shows_and_excludes_including_today(real_kt, keep_notifier):
    kt, RA, tmp = real_kt
    kt.MODE, kt.DRY = "live", False
    kt._DISC_DAY.clear()
    _real_signals(tmp, [("111111", "high_500d_filt", 10_000), ("222222", "high_52w_filt", 20_000)], TODAY)
    _dart(tmp, TODAY, [("111111", "전환청구권행사")])                       # 저녁 예고는 오늘(신호일) 공시까지 본다
    api = FakeApi(deposit=3_000_000, quotes={"111111": (10_000, 13_000), "222222": (20_000, 26_000)})
    kt._API_BUNDLE = api
    assert kt._run_plan("plan-next") == 0
    p = json.load(open(tmp / "db" / "kiwoom_real" / "plan_next.json", encoding="utf-8"))
    assert [b["code"] for b in p["buys"]] == ["222222"]
    assert p["disc_skip"][0]["code"] == "111111" and p["disc_skip"][0]["cats"] == ["전환청구권 행사"]
    assert not (tmp / "db" / "kiwoom_real" / "disc_skip.csv").exists(), "예고는 기록을 남기지 않는다"
    import trade_plan as TP
    txt = TP.account_block(dict(p, _label="본계좌"), "evening")
    assert "공시로 제외" in txt and "전환청구권 행사" in txt and "가상 매매는 그대로" in txt


def test_virtual_books_untouched():
    import inspect
    import ai_paper_trader as A
    assert "DISC_SKIP" not in inspect.getsource(A), "강도·AI 가상 매매는 그대로(데이터 쌓기)"
