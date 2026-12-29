# -*- coding: utf-8 -*-
"""[§183] 본계좌 전략 구성 점검 — 합친 계좌에서 한 전략씩 빼기 · 하나만 · 미리 정한 판정."""
import os
import sys
from types import SimpleNamespace as NS

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from test_combo_exit_sweep import _market  # noqa: E402

import real_mix_check as RM  # noqa: E402


def test_judge_rules():
    base = {"cagr": 10.0, "mdd": -20.0, "years": {str(y): 10.0 for y in range(2021, 2027)}}
    better = {"cagr": 12.0, "mdd": -19.0, "years": {str(y): (12.0 if y < 2025 else 9.0) for y in range(2021, 2027)}}
    assert RM.judge(base, better) == ("빼기 검토", "4/6")
    assert RM.judge(base, dict(better, mdd=-25.0))[0] == "유지", "MDD 나빠지면 유지"
    assert RM.judge(base, dict(better, years={str(y): (12.0 if y < 2024 else 9.0) for y in range(2021, 2027)}))[0] == "유지"


def test_run_variants_with_fake_strategies(monkeypatch):
    import combo_exit_sweep as CX
    import real_exit_sweep as RX
    import strategy_engine as SE
    import strategies.daily_loader as DL
    days, df = _market(5, n_codes=6, n_days=700)
    px = {(r.code, r.date): (r.open, r.close) for r in df.itertuples()}

    class Fake:
        def __init__(self, name, off):
            self.name, self.off, self.holding_days = name, off, 10

        def backtest(self, d, costs):
            out = []
            for i in range(self.off, len(days) - self.holding_days - 1, 3):
                c = f"{(i // 3 + self.off) % 6:06d}"
                ep = px[(c, days[i])][0]
                xc = px[(c, days[i + self.holding_days - 1])][1]
                g = (xc / ep - 1) * 100
                out.append(NS(code=c, entry_date=days[i], exit_date=days[i + self.holding_days - 1], entry_price=float(ep),
                              gross_pct=g, net_pct=g - 0.33, exit_reason="hold_exit"))
            return out
    monkeypatch.setattr(SE, "ALL_STRATEGIES", [Fake("fa", 0), Fake("fb", 1), Fake("fc", 2)])
    monkeypatch.setattr(DL, "load_macro_daily", lambda *a, **k: df.copy())
    monkeypatch.setattr(RX, "make_score_fn", lambda eng, kind, d, ctx, log=print:
                        (lambda trs: np.array([float(int(t.code) % 7) for t in trs])))
    rows = [{"engine": n, "live": n, "th": None, "kind": "v2", "hold": 10, "stop": None, "take": None, "slots": 1}
            for n in ("fa", "fb", "fc")]
    out = RM.run(rows=rows, slots=3, log=lambda *a: None)
    V = out["variants"]
    assert set(V) == {"지금(전부)", "fa 빼기", "fb 빼기", "fc 빼기", "fa 만(3칸)", "fb 만(3칸)", "fc 만(3칸)"}
    assert all(v["years"] for v in V.values())
    assert set(out["verdicts"]) == {"fa", "fb", "fc"} and all(v["verdict"] in ("유지", "빼기 검토") for v in out["verdicts"].values())
    md = RM.report(out)
    assert "| 지금(전부) |" in md and "판정(미리 정함)" in md
