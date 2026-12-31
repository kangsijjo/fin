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
    def fake_flags(codes, dates, fin=None):          # [§185] 종목 000001 은 재무 없음, 000002 는 자본잠식
        c = np.array([str(x) for x in codes])
        return {"재무없음": c == "000001", "자본잠식(부분)": c == "000002"}
    monkeypatch.setattr(RM, "fin_flags", fake_flags)
    ev = {"000003": [(d, "자사주 취득", "x") for d in days[::5]]}          # [§190] 000003 은 자주 자사주 공시
    out = RM.run(rows=rows, slots=3, log=lambda *a: None, placebo_n=5, events=ev)
    V = out["variants"]
    assert {"지금(전부)", "fa 빼기", "fb 빼기", "fc 빼기", "fa 만(3칸)", "fb 만(3칸)", "fc 만(3칸)"} <= set(V)
    assert set(out["fin_verdicts"]) == set(RM.FIN_FILTERS)
    nd = {k: out["fin_verdicts"][k]["n_dropped"] for k in RM.FIN_FILTERS}
    assert nd["재무 없음·자본잠식 거르기"] == nd["재무 없음 거르기"] + nd["자본잠식(부분) 거르기"] > 0
    assert V["지금 + 재무 없음 거르기"]["years"] != V["지금(전부)"]["years"], "뺀 매매만큼 계좌가 달라짐"
    pl = out["fin_verdicts"]["재무 없음 거르기"]["placebo"]
    assert pl["n"] == 5 and pl["p10"] <= pl["mean"] <= pl["p90"] and 0 <= pl["rank_pct"] <= 100
    assert all(v["years"] for v in V.values())
    assert set(out["verdicts"]) == {"fa", "fb", "fc"} and all(v["verdict"] in ("유지", "빼기 검토") for v in out["verdicts"].values())
    bv = out["bonus"]
    assert bv["n_bonus"] > 0 and bv["verdict"] in ("채택 검토", "보류") and bv["placebo"]["n"] == 5
    assert 0 <= bv["placebo"]["rank_pct"] <= 100
    md = RM.report(out)
    assert "| 지금(전부) |" in md and "판정(미리 정함)" in md and "[§185] 재무 거르기" in md and "[§190] 자사주 앞세우기" in md
    out2 = RM.run(rows=rows, slots=3, log=lambda *a: None, placebo_n=3, events=ev, bonus_only=True)
    assert set(out2["variants"]) == {"지금(전부)"} and out2["verdicts"] == {} and out2["fin_verdicts"] == {}
    assert out2["bonus"]["cagr"] == bv["cagr"], "같은 입력이면 같은 결과"


def test_fin_flags_point_in_time(tmp_path):
    """[§185] 진입일까지 접수된 보고서로 — 접수 전엔 재무 없음, 부분잠식 보고서 접수 뒤엔 자본잠식."""
    import fin_trade_check as FT
    from test_fin_check import _fin
    _fin(str(tmp_path))
    fin = FT.load_fin(str(tmp_path))
    fl = RM.fin_flags(["000001", "000001", "000001", "000009"], [20230101, 20240401, 20240601, 20240601], fin)
    assert list(fl["재무없음"]) == [True, False, False, True]
    assert list(fl["자본잠식(부분)"]) == [False, False, True, False]


def test_signal_dates_and_buyback_flags():
    """[§190] 신호일 = 진입 전 거래일, 그날까지 7일 안 자사주 취득 → 앞세움 · 나쁜 공시가 같이 있으면 안 함 · 진입일 당일 공시는 안 봄."""
    e = [20240102, 20240103, 20240105, 20240105]
    assert list(RM.signal_dates(e)) == [20240101, 20240102, 20240103, 20240103]
    ev = {"000001": [("20240102", "자사주 취득", "a")],
          "000002": [("20240102", "자사주 취득", "a"), ("20240102", "유상증자", "b")],
          "000003": [("20240105", "자사주 취득", "a")]}
    f = RM.buyback_flags(["000001", "000002", "000003", "000001"], [20240103, 20240103, 20240105, 20240105], ev)
    assert list(f) == [True, False, False, True]


def test_bonus_moves_candidate_first():
    """[§190] 앞세우기 = 같은 날 점수 맨 앞 → 칸이 하나면 그 종목을 산다."""
    import combo_exit_sweep as CX
    f = (np.array([20240102, 20240102], np.int64), np.array([20240110, 20240110], np.int64),
         np.array(["000001", "000002"], object), np.array([10.0, -5.0]), np.array([5.0, 1.0]))
    orig = CX._fixed_arrays
    try:
        CX._fixed_arrays = lambda data, grids, rows, skip, cur_pick=None: f
        base = RM.run_variant(CX, {}, {}, [{"engine": "x"}], 1, ["x"])
        bon = RM.run_variant(CX, {}, {}, [{"engine": "x"}], 1, ["x"],
                             bonus_mask_fn=lambda c, e: np.array([x == "000002" for x in c]))
    finally:
        CX._fixed_arrays = orig
    assert abs(base[2024][0] - 10.0) < 1e-9 and abs(bon[2024][0] + 5.0) < 1e-9


def test_candidate_check_ranks_against_all_others(monkeypatch):
    """[§198] 후보 더하기·바꾸기 — 본계좌에 없는 모든 전략과 같은 방식으로 비교한 위치."""
    import combo_exit_sweep as CX
    base = {"cagr": 10.0, "mdd": -20.0, "years": {"2021": 10.0, "2022": 10.0}}
    gain = {"cand": 9.0, "o1": -5.0, "o2": 1.0, "o3": 2.0, "o4": -1.0}

    def fake_run_variant(CX_, data, grids, rows, slots, keep, *a, **k):
        g = sum(gain.get(x, 0.0) for x in keep)
        return {2021: (10.0 + g, -20.0, 5), 2022: (10.0 + g, -20.0, 5)}
    monkeypatch.setattr(RM, "run_variant", fake_run_variant)
    rows_all = [{"engine": e} for e in ("ra", "rb", "cand", "o1", "o2", "o3", "o4")]
    data = {(e, 10): None for e in ("ra", "rb", "cand", "o1", "o2", "o3", "o4")}
    out = RM.candidate_check(CX, data, {}, rows_all, 5, ["ra", "rb"], ["cand", "없는전략"], base, log=lambda *a: None)
    c = out["cands"]["cand"]
    assert out["others"] == 5 and c["add"]["rank_pct"] == 100 and c["add"]["verdict"] == "지켜볼 만함"
    assert c["add"]["better_years"] == "2/2" and set(c["swap"]) == {"ra", "rb"} and "없는전략" not in out["cands"]


def test_robust_candidates(tmp_path):
    import json
    p = tmp_path / "r.json"
    p.write_text(json.dumps({"rows": [{"strategy": "a", "p10": 2.0, "real": False}, {"strategy": "b", "p10": -1.0, "real": False},
                                      {"strategy": "c", "p10": 5.0, "real": False}, {"strategy": "d", "p10": 3.0, "real": True}]}),
                 encoding="utf-8")
    assert RM.robust_candidates(str(p)) == ["c", "a"] and RM.robust_candidates(str(tmp_path / "none.json")) == []
