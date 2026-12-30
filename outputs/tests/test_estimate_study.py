# -*- coding: utf-8 -*-
"""[§192] 추정치 지표(시점 규칙) · 네 가지 재료 비교 · 판정."""
import os
import sys

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
import estimate_study as ES  # noqa: E402


def test_est_features_point_in_time():
    pairs = pd.DataFrame({"code": ["000001", "000001", "000001", "000002"],
                          "date": ["20240210", "20240520", "20240101", "20240210"]})
    prelim = pd.DataFrame({"code": ["000001", "000001"], "date": ["20240205", "20240211"],
                           "op_cur": [120.0, 999.0], "op_py": [-40.0, 1.0], "rev_cur": [1100.0, 1.0], "rev_py": [1000.0, 1.0],
                           "scale": [1e6, 1e6]})
    ops = pd.DataFrame({"code": ["000001"] * 4, "date": ["20231010", "20240115", "20240201", "20240211"],
                        "goal": [100.0, 110.0, 130.0, 999.0], "broker": ["A", "A", "B", "A"]})
    px = pd.DataFrame({"code": ["000001", "000001", "000001", "000002"], "date": ["20240210", "20240520", "20240101", "20240210"],
                       "close": [100.0, 100.0, 100.0, 50.0], "market_cap": [1e9, 1e9, 1e9, 1e9]})
    F = ES.est_features(pairs, prelim, ops, px)
    r = F.iloc[0]                                        # 20240210: 02-05 잠정실적만(02-11 은 미래) · (120+40)/40=4 → ±3 자름 · 의견 90일 안 01-15·02-01
    assert abs(r["est_op_yoy"] - 3.0) < 1e-9 and abs(r["est_rev_yoy"] - 0.1) < 1e-9 and r["bin_est_turn_up"] == 1.0
    assert abs(r["est_op_y"] - 120 * 1e6 * 4 / 1e9) < 1e-9
    assert r["est_n_rep"] == np.log1p(2) and abs(r["est_upside"] - (np.median([110, 130]) / 100 - 1)) < 1e-9
    assert abs(r["est_tp_rev"] - np.log(110 / 100)) < 1e-9 and r["bin_est_cover"] == 1.0
    r = F.iloc[1]                                        # 20240520: 02-11 잠정실적(100일 안) · 의견은 90일 지남 · 180일 안이라 덮음
    assert abs(r["est_op_yoy"] - 3.0) < 1e-9 and r["est_n_rep"] == 0 and np.isnan(r["est_upside"]) and r["bin_est_cover"] == 1.0
    r = F.iloc[2]                                        # 20240101: 잠정 없음 · 의견 10-10 만
    assert np.isnan(r["est_op_yoy"]) and r["bin_est_turn_up"] == 0 and r["est_n_rep"] == np.log1p(1)
    assert F.iloc[3]["bin_est_cover"] == 0 and np.isnan(F.iloc[3]["est_op_yoy"])


def test_study_compares_four_arms_and_judge():
    rng = np.random.default_rng(0)
    n = 6000
    yrs = rng.choice([str(y) for y in range(2018, 2027)], n)
    T = pd.DataFrame({"code": [f"{i % 900:06d}" for i in range(n)], "date": [f"{y}0{1 + i % 9}{10 + i % 18}" for i, y in enumerate(yrs)],
                      "year": yrs, "net_pct": rng.normal(0.5, 5, n), "rsi14": rng.normal(50, 10, n)})
    rev = rng.normal(0, 1, n)
    T["net_pct"] += 1.5 * rev                            # 목표가 올린 종목이 낫다
    import fin_score_study as FS
    Fin = pd.DataFrame({c: 0.0 for c in FS.FIN_FEATS}, index=range(n))
    Est = pd.DataFrame({c: np.nan for c in ES.EST_FEATS}, index=range(n))
    Est["est_tp_rev"], Est["bin_est_cover"], Est["bin_est_turn_up"], Est["bin_est_turn_down"] = rev, 1.0, 0.0, 0.0
    R, s = ES.study("e", T, Fin, Est)
    assert s["d_est_base"] > 0 and s["kept"].get("est_tp_rev", 0) > 0 and s["top1_est"] > s["top1_base"]
    assert set(R.columns) >= {"top1_base", "top1_fin", "top1_est", "top1_both", "cover_est", "cover_prelim"}
    BS = pd.DataFrame({"engine": ["a", "a_mkt", "b", "c", "d"], "d_est_base": [0.5, 0.6, 0.4, 0.7, 0.3]})
    assert ES.judge(BS, "d_est_base")["verdict"] == "도움"
    BS["d_est_base"] = [0.5, 0.6, -0.4, 0.7, -0.3]
    assert ES.judge(BS, "d_est_base")["verdict"] == "구별 안 됨"


def test_load_opinions_and_prelim(tmp_path):
    od = tmp_path / "opinion"
    od.mkdir()
    pd.DataFrame({"stck_bsop_date": ["20240101", "20240101"], "hts_goal_prc": ["100", "0"], "mbcr_name": ["A", "B"],
                  "stck_prdy_clpr": ["90", "90"], "invt_opnn": ["BUY", "BUY"]}).to_csv(od / "000001.csv", index=False, encoding="utf-8-sig")
    O = ES.load_opinions(str(tmp_path))
    assert len(O) == 1 and O.iloc[0]["code"] == "000001" and O.iloc[0]["goal"] == 100
    pd.DataFrame({"code": ["1", "1", "1", "2"], "date": ["20240101", "20240101", "20240201", "20240101"], "rcept_no": ["a", "b", "c", "d"],
                  "kind": ["quarter", "quarter", "month", "quarter"], "ok": [True, True, True, False],
                  "consolidated": [False, True, True, True], "op_cur": [1, 2, 3, 4]}).to_csv(tmp_path / "prelim_parsed.csv", index=False)
    P = ES.load_prelim(str(tmp_path))
    assert len(P) == 1 and P.iloc[0]["code"] == "000001" and P.iloc[0]["op_cur"] == 2, "분기 · 읽힌 것 · 같은 날이면 연결"


def test_run_writes_report(tmp_path):
    import fin_trade_check as FT
    from test_fin_check import _fin
    _fin(str(tmp_path / "fin"))
    rng = np.random.default_rng(1)
    n = 800
    yrs = rng.choice([str(y) for y in range(2019, 2027)], n)
    T = pd.DataFrame({"code": "000001", "date": [f"{y}0601" for y in yrs], "entry_date": [f"{y}0602" for y in yrs],
                      "exit_date": [f"{y}0610" for y in yrs], "year": yrs, "net_pct": rng.normal(0, 3, n), "rsi14": rng.normal(50, 9, n)})
    px = pd.DataFrame({"code": "000001", "date": sorted(set(T["date"])), "close": 100.0, "market_cap": 1e9})
    ops = pd.DataFrame({"code": "000001", "date": ["20230520", "20240520"], "goal": [120.0, 130.0], "broker": "A"})
    pre = pd.DataFrame({"code": "000001", "date": ["20230510"], "op_cur": [5.0], "op_py": [-1.0], "rev_cur": [10.0], "rev_py": [8.0],
                        "scale": [1e6]})
    BS, v = ES.run(tables={"e": T, "e_mkt": T, "f": T}, fin=FT.load_fin(str(tmp_path / "fin")), px=px, prelim=pre, opinions=ops,
                   real={"e"}, out_dir=str(tmp_path / "o"), log=lambda *a: None)
    md = (tmp_path / "o" / "report8.md").read_text(encoding="utf-8")
    assert "추정치만 − 지금" in md and "**e**" in md and len(BS) == 3 and set(v) == {"재무만 − 지금", "추정치만 − 지금", "합침 − 재무만"}
    assert (tmp_path / "o" / "est_score_years.csv").exists()
