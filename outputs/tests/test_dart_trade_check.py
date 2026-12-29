"""[§166] 공시 효과를 우리 매매로 검증 — 매수 전에 보였던 공시만(미래 정보 없음), 비교표, 자사주 후보."""
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import dart_trade_check as TC  # noqa: E402


def _trades():
    rows = []
    for i in range(60):
        bad = i < 30
        rows.append({"strategy": "s1" if i % 2 else "s2", "code": f"{i:06d}", "sig_date": "20250110",
                     "entry_date": "20250113", "net_pct": (-3.0 if bad else 2.0) + (i % 3) * 0.1})
    return pd.DataFrame(rows)


def _events():
    ev = [{"code": f"{i:06d}", "date": "20250108", "category": "유상증자"} for i in range(30)]
    ev += [{"code": "000040", "date": "20250113", "category": "유상증자"},      # 매수일 당일 → 매수 전에 못 봄
           {"code": "000041", "date": "20250102", "category": "유상증자"},      # 신호일 8일 전 → 창 밖
           {"code": "000042", "date": "20250111", "category": "자사주 취득"},   # 토요일(신호 뒤·매수 전) → 포함
           {"code": "000043", "date": "20250110", "category": "정기보고서"}]    # 살펴보지 않는 유형
    return pd.DataFrame(ev)


def test_window_is_before_buy_only():
    tr = TC.tag_trades(_trades(), _events())
    assert tr.loc[:29, "cat_유상증자"].all()
    assert not tr.loc[tr["code"] == "000040", "cat_유상증자"].any()
    assert not tr.loc[tr["code"] == "000041", "cat_유상증자"].any()
    assert tr.loc[tr["code"] == "000042", "cat_자사주 취득"].all()
    assert not tr.loc[tr["code"] == "000043", "any_disc"].any()
    assert int(tr["any_disc"].sum()) == 31


def test_compare_and_per_strategy():
    tr = TC.tag_trades(_trades(), _events())
    c = TC.compare(tr, TC.BAD + TC.GOOD).set_index("유형")
    assert c.loc["유상증자", "n"] == 30 and c.loc["유상증자", "d_mean"] < -4
    assert c.loc["★ 나쁜 공시 묶음(하나라도)", "n"] == 30
    ps = TC.per_strategy(tr).set_index("전략")
    assert set(ps.index) == {"s1", "s2"} and (ps["빼면_전체평균"] > ps["전체평균"]).all()


def test_run_writes_report(tmp_path, monkeypatch):
    monkeypatch.setattr(TC, "real_engines", lambda: {"s1"})
    TC.run(trades=_trades(), events=_events(), ev_ret=pd.DataFrame(columns=["code", "date", "base_date", "rcept_no", "category",
                                                                            "buy15", "ex_buy15", "corp_code"]),
           mcap=pd.DataFrame(columns=["code", "base_date", "market_cap"]), corr_map={}, out_dir=str(tmp_path), log=lambda *a: None)
    md = (tmp_path / "report3.md").read_text(encoding="utf-8")
    assert "## 전 전략 합계" in md and "## 본계좌 전략만 (s1)" in md and "자사주 전략 후보" in md
    assert (tmp_path / "trade_check_all.csv").exists() and (tmp_path / "trade_check_by_strategy.csv").exists()


def test_buyback_summary_costs():
    c = pd.DataFrame({"code": ["000001", "000002"], "date": ["20250102", "20250102"], "base_date": ["20250102", "20250102"],
                      "rcept_no": ["1", "2"], "kind": ["자사주 취득"] * 2, "size_pct": [2.0, 3.0],
                      "buy15": [0.05, -0.01], "ex_buy15": [0.04, -0.02]})
    bs, tot = TC.buyback_summary(c)
    cost = 2 * 0.015 + 2 * 0.05 + 0.15                                   # 2025 매도 왕복 비용(%)
    assert tot["n"] == 2 and abs(tot["mean"] - ((5.0 - cost) + (-1.0 - cost)) / 2) < 1e-6


def test_skip_cats_match_live_filter():
    """[§174] 점검하는 유형 = 본계좌가 실제로 거르는 유형(kiwoom_trader.DISC_SKIP_CATS)."""
    import ast
    import re
    src = open(os.path.join(os.path.dirname(TC.__file__), "kiwoom_trader.py"), encoding="utf-8").read()
    live = ast.literal_eval(re.search(r"^DISC_SKIP_CATS = (\(.*?\))", src, re.M).group(1))
    assert tuple(TC.SKIP_CATS) == tuple(live)


def test_robust_table_split_size_unique():
    """[§174] 앞/뒤 기간·시총 구간 안·나빴던 해·고유 건수 — 같은 (종목·신호일)을 여러 전략이 사면 n_고유는 1건으로."""
    rng = np.random.default_rng(3)
    n = 3000
    tr = pd.DataFrame({"strategy": np.where(np.arange(n) % 2, "s1", "s2"),
                       "code": [f"{i // 2:06d}" for i in range(n)],                    # 두 전략이 같은 종목·같은 날
                       "sig_date": [f"{2018 + (i // 2) % 8}0601" for i in range(n)],
                       "net_pct": rng.normal(0, 1, n)})
    bad = (np.arange(n) // 2) % 5 == 0
    tr.loc[bad, "net_pct"] -= 2.0
    tr["cat_유상증자"] = bad
    tr["cat_결정 철회"] = False
    tr["cat_전환청구권 행사"] = False
    mcap = tr[["code", "sig_date"]].drop_duplicates().rename(columns={"sig_date": "base_date"})
    mcap["market_cap"] = rng.uniform(1, 100, len(mcap))
    rb = TC.robust_table(tr, mcap).set_index("그룹")
    r = rb.loc[TC.SKIP_ALL]
    assert r["n"] == int(bad.sum()) and r["n_고유"] == int(bad.sum()) // 2
    assert r["차이_앞(~2022)"] < -1.5 and r["차이_뒤(2023~)"] < -1.5 and r["차이_시총구간안"] < -1.5
    assert r["나빴던해"] == "8/8"
    assert rb.loc["유상증자", "n"] == r["n"] and rb.loc["결정 철회", "n"] == 0


def test_run_report_has_robust_section(tmp_path, monkeypatch):
    monkeypatch.setattr(TC, "real_engines", lambda: {"s1"})
    TC.run(trades=_trades(), events=_events(), ev_ret=pd.DataFrame(columns=["code", "date", "base_date", "rcept_no", "category",
                                                                            "buy15", "ex_buy15", "corp_code"]),
           mcap=pd.DataFrame(columns=["code", "base_date", "market_cap"]), corr_map={}, out_dir=str(tmp_path), log=lambda *a: None)
    md = (tmp_path / "report3.md").read_text(encoding="utf-8")
    assert "## 점검 — 본계좌가 거르는 공시" in md and TC.SKIP_ALL in md
    assert (tmp_path / "trade_check_robust_all.csv").exists() and (tmp_path / "trade_check_robust_real.csv").exists()
