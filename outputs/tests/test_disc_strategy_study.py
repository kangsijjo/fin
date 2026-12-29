"""[§178] 공시로 전 전략 재평가 — 공시 지표 창, 워크포워드 비교, 보유 중 공시 조기 매도·연장, 판정, 보고서."""
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import disc_strategy_study as DS  # noqa: E402
import strength_backtest as SB  # noqa: E402


def test_disc_features_window_signal_day_inclusive():
    P = pd.DataFrame({"code": ["000001", "000001", "000002"], "date": ["20250110", "20250120", "20250110"]})
    ev = pd.DataFrame([{"code": "000001", "date": "20250103", "category": "유상증자"},   # 7일 전 → 포함
                       {"code": "000001", "date": "20250102", "category": "자사주 취득"},  # 8일 전 → 제외
                       {"code": "000002", "date": "20250110", "category": "자사주 취득"},  # 신호일 당일 → 포함
                       {"code": "000002", "date": "20250111", "category": "유상증자"}])    # 신호 뒤 → 제외
    D = DS.disc_features(P, ev)
    assert D.loc[0, "disc_piic"] == 1 and D.loc[0, "disc_buyback"] == 0 and D.loc[0, "disc_bad_n"] == 1
    assert D.loc[1].sum() == 0
    assert D.loc[2, "disc_buyback"] == 1 and D.loc[2, "disc_piic"] == 0 and D.loc[2, "disc_good_n"] == 1


def test_midrank_for_disc_features_only():
    X = pd.DataFrame({"disc_piic": [0.0, 1.0], "rsi14": [0.0, 1.0]})
    ref = {"disc_piic": np.array([0.0] * 97 + [1.0] * 3), "rsi14": np.array([0.0] * 97 + [1.0] * 3)}
    a = SB.score_rows(X, {"disc_piic": -0.1}, ref, 0.4)
    assert abs(a[0] - 5.0) < 0.3 and a[1] < 2.0, "공시 없음은 보통(5) 근처, 공시 있으면 크게 깎임"
    b = SB.score_rows(X, {"rsi14": -0.1}, ref, 0.4)
    assert b[0] > 9.0, "다른 지표는 종전 그대로(왼쪽 순위)"


def _table(n=6000, seed=0, effect=-6.0):
    rng = np.random.default_rng(seed)
    yrs = rng.choice([str(y) for y in range(2018, 2027)], n)
    codes = [f"{i % 1500:06d}" for i in range(n)]
    dates = [f"{y}0{1 + i % 9}15" for i, y in enumerate(yrs)]
    T = pd.DataFrame({"code": codes, "date": dates, "entry_date": dates, "exit_date": dates, "year": yrs,
                      "net_pct": rng.normal(0.5, 5, n), "rsi14": rng.normal(50, 10, n)})
    bad = rng.random(n) < 0.06
    T.loc[bad, "net_pct"] += effect
    ev = pd.DataFrame({"code": T.loc[bad, "code"], "date": T.loc[bad, "date"], "category": "유상증자"})
    return T, ev


def test_buy_study_detects_helpful_disclosure_feature():
    T, ev = _table()
    R, s = DS.buy_study("eng", T, ev)
    assert s["verdict"] == "공시 지표 도움" and "disc_piic" in s["kept"] and s["kept"]["disc_piic"] < 0
    assert s["top_aug"] > s["top_base"] and s["win_years"] >= 4
    T2, ev2 = _table(effect=0.0, seed=2)
    _, s2 = DS.buy_study("eng", T2, ev2)
    assert s2["verdict"] == "차이 없음·나빠짐" or s2.get("d_top", 0) < 0.2, "효과 없으면 도움 판정 어려움"


def _px(codes, n_days=40, path=None):
    ds = [d.strftime("%Y%m%d") for d in pd.bdate_range("2022-12-01", periods=n_days)]
    rows = []
    for c in codes:
        for i, d in enumerate(ds):
            p = (path or {}).get(c, lambda i: 100.0)(i)
            rows.append({"code": c, "date": d, "open": p, "close": p, "market_cap": 1e11})
    return pd.DataFrame(rows), ds


def test_sell_study_early_exit_and_extension():
    px, ds = _px(["000001", "000002"], path={"000001": lambda i: 100.0 - max(0, i - 5) * 2,   # 공시 뒤 하락
                                             "000002": lambda i: 100.0 + i})                  # 계속 상승
    cost = lambda d: 0.0  # noqa: E731
    tr = pd.DataFrame([
        {"strategy": "s", "code": "000001", "entry_date": ds[2], "exit_date": ds[12], "net_pct": (86 / 100 - 1) * 100},
        {"strategy": "s", "code": "000002", "entry_date": ds[2], "exit_date": ds[12], "net_pct": (112 / 102 - 1) * 100},
        {"strategy": "s", "code": "000002", "entry_date": ds[14], "exit_date": ds[20], "net_pct": 99.0}])   # 손절 등 → 제외
    ev = pd.DataFrame([{"code": "000001", "date": ds[4], "category": "유상증자"},
                       {"code": "000002", "date": ds[5], "category": "자사주 취득"},
                       {"code": "000002", "date": ds[16], "category": "자사주 취득"},
                       {"code": "000001", "date": ds[12], "category": "유상증자"}])    # 매도일 당일 → 보유 중 아님
    R = DS.sell_study(tr, ev, DS.price_panel(px), cost)
    e = R[R["kind"] == "조기 매도"]
    assert len(e) == 1 and e.iloc[0]["diff"] > 0, "악재 다음 날 시가에 팔면 나았다"
    ec = R[R["kind"] == "조기 매도(다음날 종가)"]
    assert len(ec) == 1 and 0 < ec.iloc[0]["diff"] <= e.iloc[0]["diff"], "[§179] 다음날 종가 매도 — 시가보다 같거나 덜 피함"
    x = R[R["kind"] == "연장 5일"]
    assert len(x) == 1 and x.iloc[0]["diff"] > 0
    assert R.attrs["n_price_skip"] == 1


def test_sell_summary_needs_unique_and_all_splits():
    rng = np.random.default_rng(1)
    rows = []
    for i in range(80):
        y = "2021" if i % 2 else "2024"
        rows.append({"strategy": "s", "code": f"{i:06d}", "category": "유상증자", "kind": "조기 매도",
                     "d": f"{y}0601", "year": y, "mcap": rng.uniform(1, 100), "hold": -3.0, "alt": -1.0})
    R = pd.DataFrame(rows)
    R["diff"] = R["alt"] - R["hold"]
    S = DS.sell_summary(R)
    assert S.iloc[0]["판정"] == "규칙 후보" and S.iloc[0]["고유"] == 80 and S.iloc[0]["시총구간이득"] == "5/5"
    S2 = DS.sell_summary(R.iloc[:20].assign(diff=2.0))
    assert S2.iloc[0]["판정"] == "근거 부족", "고유 30건 미만"
    R3 = R.copy()
    R3.loc[R3["year"] == "2024", "diff"] = -1.0
    assert DS.sell_summary(R3).iloc[0]["판정"] == "근거 부족", "뒤 기간에 거꾸로면 후보 아님"


def test_run_writes_report(tmp_path):
    T, ev = _table(n=3000)
    T["exit_date"] = T["date"]
    px, _ = _px(["000001"])
    BS, SS, ST = DS.run(tables={"eng": T}, events=ev, px=px, real={"eng"}, out_dir=str(tmp_path), log=lambda *a: None)
    md = (tmp_path / "report6.md").read_text(encoding="utf-8")
    assert "## ① 매수 점수" in md and "## ② 보유 중 공시" in md and "## ③ 전략별" in md and "**eng**" in md
    for f in ("disc_buy_years.csv", "disc_buy_summary.csv", "disc_sell_summary.csv", "disc_by_strategy.csv"):
        assert (tmp_path / f).exists()


def test_placebo_removes_strategy_wide_late_weakness():
    """[§178 보정] 전략 매매가 공시와 무관하게 다 보유 후반에 빠지면, 공시 뒤 조기 매도 '이득'은 보정 후 0 근처."""
    codes = [f"{i:06d}" for i in range(40)]
    px, ds = _px(codes, path={c: (lambda i: 100.0 - max(0, i - 5) * 2) for c in codes})
    tr = pd.DataFrame([{"strategy": "s", "code": c, "entry_date": ds[2], "exit_date": ds[12],
                        "net_pct": (86 / 100 - 1) * 100} for c in codes])
    ev = pd.DataFrame([{"code": "000000", "date": ds[4], "category": "유상증자"}])
    R = DS.sell_study(tr, ev, DS.price_panel(px), lambda d: 0.0)
    r = R[R["kind"] == "조기 매도"].iloc[0]
    assert r["diff"] > 10 and abs(r["adj"]) < 0.5 and abs(r["placebo"] - r["diff"]) < 0.5


def test_size_check_counts_quintiles():
    rng = np.random.default_rng(4)
    rows = []
    for i in range(100):
        y = "2021" if i % 2 else "2024"
        m = float(i)
        rows.append({"strategy": "s", "code": f"{i:06d}", "category": "유상증자", "kind": "조기 매도", "d": f"{y}0601",
                     "year": y, "mcap": m, "hold": 0.0, "alt": 0.0, "diff": 5.0 if m >= 60 else -0.5})
    S = DS.sell_summary(pd.DataFrame(rows))
    assert S.iloc[0]["보정차이"] > 0 and S.iloc[0]["시총구간이득"] == "2/5" and S.iloc[0]["판정"] == "근거 부족", \
        "큰 종목 2구간만 이득이면 평균이 플러스여도 후보 아님"


def test_sell_only_reuses_buy_summary(tmp_path):
    T, ev = _table(n=3000)
    px, _ = _px(["000001"])
    DS.run(tables={"eng": T}, events=ev, px=px, real=set(), out_dir=str(tmp_path), log=lambda *a: None)
    before = (tmp_path / "disc_buy_summary.csv").read_bytes()
    BS, SS, ST = DS.run(tables={"eng": T}, events=ev, px=px, real=set(), out_dir=str(tmp_path), log=lambda *a: None,
                        sell_only=True)
    assert (tmp_path / "disc_buy_summary.csv").read_bytes() == before and ST.iloc[0]["①판정"] in ("공시 지표 도움", "차이 없음·나빠짐")
