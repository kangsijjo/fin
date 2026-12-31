# -*- coding: utf-8 -*-
"""[§197] 전 전략 혼자서도 꾸준한가 — 판정 · 무작위 종목 가짜 장부."""
import os
import sys

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import strategy_robust as SR  # noqa: E402


def test_steady_rule():
    base = {"n_years": 6, "pos_years": 4, "early": 1.0, "late": 0.5, "p10": 0.1}
    assert SR.steady(base)
    for k, v in (("pos_years", 3), ("early", -0.1), ("late", -1.0), ("p10", -0.1), ("n_years", 4)):
        assert not SR.steady(dict(base, **{k: v}))


def test_random_pick_net_same_dates():
    dates = ["20240102", "20240103", "20240104"]
    O = pd.DataFrame({"A": [100.0, 100, 100], "B": [50.0, np.nan, 50]}, index=dates)
    C = pd.DataFrame({"A": [110.0, 120, 130], "B": [55.0, 60, np.nan]}, index=dates)
    rng = np.random.default_rng(0)
    r = SR.random_pick_net(np.array([20240102, 20240103, 20240105]), np.array([20240104, 20240104, 20240106]), (O, C),
                           lambda d: 0.3, rng)
    assert abs(r[0] - 29.7) < 1e-9, "B 는 청산일 가격 없음 → A(130/100)만 가능"
    assert abs(r[1] - 29.7) < 1e-9 and np.isnan(r[2])


def _tables(seed=0):
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2019-01-02", "2026-12-28").strftime("%Y%m%d").tolist()
    out = {}
    for name, edge in (("good", 1.5), ("flat", 0.0), ("good_mkt", 1.5)):
        n = 2500
        di = rng.integers(0, len(dates) - 10, n)
        T = pd.DataFrame({"code": [f"{i % 40:06d}" for i in range(n)], "date": [dates[i] for i in di],
                          "entry_date": [dates[i + 1] for i in di], "exit_date": [dates[i + 6] for i in di],
                          "net_pct": rng.normal(edge, 3, n), "rsi14": rng.normal(50, 9, n)})
        T["year"] = T["entry_date"].str[:4]
        out[name] = T
    O = pd.DataFrame(100.0, index=dates, columns=[f"{i:06d}" for i in range(40)])
    C = pd.DataFrame(100.0 * (1 + rng.normal(0, 0.03, O.shape)), index=dates, columns=O.columns)
    return out, (O, C)


def test_run_report(tmp_path):
    tables, panel = _tables()
    out = SR.run(tables=tables, real={"good"}, perturb=6, fake_n=4, out_dir=str(tmp_path), log=lambda *a: None,
                 panel=panel, cost_fn=lambda d: 0.2)
    assert set(out["steady"]) == {"good", "good_mkt"} and out["n"] == 3
    assert out["fake"]["max"] <= 1 and out["verdict"].startswith("진짜 통과가")
    g = [r for r in out["rows"] if r["strategy"] == "good"][0]
    assert g["vs_fake"] > 0 and g["real"]
    md = (tmp_path / "report.md").read_text(encoding="utf-8")
    assert "**good**" in md and "가짜 대비" in md and (tmp_path / "years.csv").exists()
