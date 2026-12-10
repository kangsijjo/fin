# -*- coding: utf-8 -*-
"""[§119 2026-12-10] 갭 필터 검증(gap_check.py)."""
import os
import sys
from types import SimpleNamespace

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
OUTPUTS = os.path.dirname(HERE)
sys.path.insert(0, OUTPUTS)
sys.path.insert(0, HERE)


def test_add_gap_uses_previous_close():
    import gap_check as G
    df = pd.DataFrame({"code": ["000001"] * 3 + ["000002"] * 2, "date": ["20210104", "20210105", "20210106"] * 1 + ["20210104", "20210105"],
                       "close": [100.0, 110.0, 120.0, 50.0, 40.0]})
    trs = [SimpleNamespace(code="000001", entry_date="20210106", entry_price=99.0),     # 전날 종가 110 → −10%
           SimpleNamespace(code="000002", entry_date="20210105", entry_price=55.0),     # 전날 종가 50 → +10%
           SimpleNamespace(code="000001", entry_date="20210104", entry_price=100.0)]    # 전날 없음 → 모름
    g = G.add_gap(trs, df)
    assert round(g[0], 2) == -10.0 and round(g[1], 2) == 10.0 and np.isnan(g[2])


def test_rule_mask():
    import gap_check as G
    g = np.array([-8.0, -3.0, 0.0, 6.0, np.nan])
    assert G.rule_mask(g, -5.0, None).tolist() == [False, True, True, True, True]
    assert G.rule_mask(g, None, 5.0).tolist() == [True, True, True, False, True]
    assert G.rule_mask(g, -5.0, 5.0).tolist() == [False, True, True, False, True], "갭 모름은 통과"


def test_choose_recommends_only_when_consistently_better():
    import gap_check as G
    years = ["2021", "2022", "2023", "2024"]
    t = {name: {y: (0.0, -10.0, 30) for y in years} for name, _lo, _hi in G.RULES}
    t["하락 −5%↓ 제외"] = {y: (8.0, -10.0, 30) for y in years}
    c = G.choose(t, years)
    assert c["status"] == "권장" and c["best"] == "하락 −5%↓ 제외" and c["wins"] == "3/3"
    t2 = {name: {y: (0.0, -10.0, 30) for y in years} for name, _lo, _hi in G.RULES}
    t2["상승 +5%↑ 제외"] = {"2021": (30.0, -10.0, 30), "2022": (-5.0, -10.0, 30), "2023": (-5.0, -10.0, 30), "2024": (-5.0, -10.0, 30)}
    c2 = G.choose(t2, years)
    assert c2["status"] == "필요 없음", "한 해만 좋은 규칙은 해마다 검증에서 떨어진다"


def test_run_one_end_to_end():
    """하락갭 큰 매매가 나쁘게 만든 가짜 시장 — 하락갭 제외 규칙이 더 좋게 나와야 한다."""
    import gap_check as G
    rng = np.random.default_rng(1)
    dates = pd.bdate_range("2020-12-01", periods=900).strftime("%Y%m%d")
    rows = []
    for c in range(12):
        px = 10000.0
        for d in dates:
            o = px * (1 + rng.normal(0, 0.03))
            px = o * (1 + rng.normal(0, 0.02))
            rows.append({"code": f"{c:06d}", "date": d, "open": o, "close": px, "high": max(o, px), "low": min(o, px)})
    df = pd.DataFrame(rows)

    class Eng:
        name, holding_days = "fake", 5

        def backtest(self, df, costs=None):
            out = []
            for c, g in df.groupby("code"):
                g = g.reset_index(drop=True)
                for k in range(1, len(g) - 10, 2):
                    e, x = k + 1, k + self.holding_days
                    gap = g.loc[e, "open"] / g.loc[k, "close"] - 1
                    net = (g.loc[x, "close"] / g.loc[e, "open"] - 1) * 100 + (-6.0 if gap < -0.05 else 0.5)
                    out.append(SimpleNamespace(code=c, entry_date=g.loc[e, "date"], exit_date=g.loc[x, "date"],
                                               entry_price=g.loc[e, "open"], net_pct=net))
            return out
    row = {"engine": "fake", "live": "fake", "slots": 3, "th": 4.0, "hold": 5, "stop": None, "take": None}
    r = G.run_one(Eng(), df, row, lambda trs: np.full(len(trs), 5.0), log=lambda *a: None)
    s = r["summary"]
    assert s["하락 −5%↓ 제외"]["cagr"] > s["없음"]["cagr"]
    assert r["choice"]["best"] in [n for n, lo, hi in G.RULES if lo is not None and lo >= -5]
    assert any(b["bin"].startswith("-100") for b in r["buckets"])
    lines = []
    G.report(r, log=lines.append)
    assert any("결론" in x for x in lines)


def test_dashboard_button():
    src = open(os.path.join(OUTPUTS, "integrated_dashboard_server.py"), encoding="utf-8").read()
    assert '"gap_check": [_VENV_PYTHON, str(BASE / "gap_check.py")]' in src and "runTask('gap_check'" in src
