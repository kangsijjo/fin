# -*- coding: utf-8 -*-
"""[§137 2026-12-18] 합친 계좌 촘촘 탐색(combo_exit_sweep.py) — 빠르게 만든 계산이 기존 규칙(apply_exits·year_sim)과 똑같은지."""
import os
import sys
from types import SimpleNamespace as NS

import numpy as np
import pandas as pd
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
OUTPUTS = os.path.dirname(HERE)
sys.path.insert(0, OUTPUTS)


def _market(seed=0, n_codes=6, n_days=320):
    rng = np.random.default_rng(seed)
    days = [d.strftime("%Y%m%d") for d in pd.bdate_range("2021-01-04", periods=n_days)]
    rows = []
    for c in range(n_codes):
        px = 10_000.0
        for d in days:
            o = px * (1 + rng.normal(0, 0.01))
            cl = o * (1 + rng.normal(0, 0.03))
            rows.append({"code": f"{c:06d}", "date": d, "open": round(o), "high": round(max(o, cl) * 1.01),
                         "low": round(min(o, cl) * 0.99), "close": round(cl)})
            px = cl
    return days, pd.DataFrame(rows)


def _trades(days, df, seed=1, n=300, hold_max=25):
    rng = np.random.default_rng(seed)
    px = {(r.code, r.date): (r.open, r.close) for r in df.itertuples()}
    out = []
    for _ in range(n):
        c = f"{rng.integers(0, 6):06d}"
        i0 = int(rng.integers(0, len(days) - hold_max - 2))
        i1 = i0 + int(rng.integers(1, hold_max))
        ep = px[(c, days[i0])][0]
        g = (px[(c, days[i1])][1] / ep - 1) * 100
        out.append(NS(code=c, entry_date=days[i0], exit_date=days[i1], entry_price=float(ep), gross_pct=g,
                      net_pct=g - 0.33, score=float(rng.integers(0, 10)), exit_reason="hold_exit"))
    return out


def test_vectorized_exits_equal_apply_exits():
    import combo_exit_sweep as CX
    import period_backtest as P
    days, df = _market()
    trs = _trades(days, df)
    panel = P.build_panel(df)
    ss = [None, -30.0, -12.0, -5.0, -1.0]
    ts = [1.0, 4.0, 15.0, 30.0, None]
    hd = CX.HoldData(trs, np.array([t.score for t in trs], float), panel, ss, ts)
    n_hit = 0
    for b, st in enumerate(ss):
        for c, tk in enumerate(ts):
            x, net = hd.outcome(b, c)
            ref = P.apply_exits(trs, panel, st, tk, "close") if (st is not None or tk is not None) else trs
            assert list(x) == [int(t.exit_date) for t in ref], (st, tk)
            assert np.allclose(net, [float(t.net_pct) for t in ref]), (st, tk)
            n_hit += int(sum(int(t.exit_date) != int(o.exit_date) for t, o in zip(ref, trs)))
    assert n_hit > 100, "손절·익절이 실제로 많이 걸리는 자료로 확인"


def test_pool_single_strategy_equals_year_sim():
    """다른 전략이 없으면 합친 계좌 = 그 전략 단독 year_sim(해마다, 같은 칸)."""
    import combo_exit_sweep as CX
    import period_backtest as P
    import setting_sweep as SW
    days, df = _market(2)
    trs = _trades(days, df, seed=3, n=500)
    panel = P.build_panel(df)
    hd = CX.HoldData(trs, np.array([t.score for t in trs], float), panel, [None, -7.0], [10.0, None])
    empty = (np.array([], np.int64),) * 2 + (np.array([], object), np.array([], float), np.array([], float))
    for slots in (1, 3):
        pool = CX.Pool(empty, hd, slots)
        for b in range(2):
            for c in range(2):
                x, net = hd.outcome(b, c)
                got = pool.run(x, net)
                D = pd.DataFrame({"entry_date": hd.entry, "exit_date": x, "code": hd.code, "net": net, "score": hd.score,
                                  "Y": hd.entry // 10000})
                for y, g in D.groupby("Y"):
                    ref = SW.year_sim(g, slots=slots)
                    assert np.allclose(got[y][:2], ref[:2]) and got[y][2] == ref[2], (slots, b, c, y)


def test_pool_shares_cash_and_skips_held_code_across_strategies():
    import combo_exit_sweep as CX
    d1, d2, d3 = 20210104, 20210111, 20210118
    other = (np.array([d1, d1]), np.array([d2, d2]), np.array(["A", "B"], object), np.array([10.0, -10.0]),
             np.array([9.0, 1.0]))
    hd = CX.HoldData([], np.array([]), {}, [None], [None])
    hd.n, hd.entry, hd.code, hd.score = 2, np.array([d1, d1]), np.array(["A", "C"], object), np.array([8.0, 5.0])
    hd.base_exit, hd.base_net = np.array([d3, d3]), np.array([20.0, 20.0])
    pool = CX.Pool(other, hd, 2)
    r = pool.run(hd.base_exit, hd.base_net)[2021]
    # 점수순 A(9, 다른 전략) → A(8, 이 전략) 은 이미 보유라 건너뜀 → C(5) · B(1) 는 칸 없음
    assert r[2] == 2 and round(r[0], 4) == round((0.5 * 1.1 + 0.5 * 1.2 - 1) * 100, 4)


def test_smooth_and_choose_prefer_broad_plateau_over_single_spike():
    import combo_exit_sweep as CX
    H, S, T, Y = 11, 11, 11, 4
    RET = np.zeros((H, S, T, Y))
    RET[1, 1, 1, :] = 50.0                    # 한 점만 튐(운)
    RET[3:8, 3:8, 3:8, :] = 12.0              # 넓게 좋은 구간
    MDD = np.zeros_like(RET)
    N = np.full_like(RET, 30)
    ch = CX.choose(RET, MDD, N, [2021, 2022, 2023, 2024], (0, 0, 0))
    assert ch["best"] == (5, 5, 5), "튀는 한 점 대신 넓은 구간 가운데"
    assert ch["status"] == "권장" and ch["wins"] == "3/3"
    N[...] = 5                                # 매매가 모자라면 판정 불가
    assert CX.choose(RET, MDD, N, [2021, 2022], (0, 0, 0))["status"] == "판정 불가"


def test_grid_includes_current_and_full_range():
    import combo_exit_sweep as CX
    hs, ss, ts = CX.grid(30, -12.5, 50.0)
    assert hs[0] == 5 and 25 in hs and 30 in hs and len(hs) == 22
    assert ss[0] is None and -30.0 in ss and -1.0 in ss and -12.5 in ss
    assert ts[-1] is None and 1.0 in ts and 30.0 in ts and 50.0 in ts
    hs, ss, ts = CX.grid(10, None, None)
    assert len(hs) * len(ss) * len(ts) == 21 * 31 * 31


def test_note_and_reco_written(tmp_path, monkeypatch):
    import combo_exit_sweep as CX
    monkeypatch.setattr(CX, "RESULTS_DIR", str(tmp_path / "results"))
    monkeypatch.setattr(CX, "ANALYSIS_DIR", str(tmp_path / "analysis"))
    monkeypatch.setattr(CX, "RECO_PATH", str(tmp_path / "db" / "combo_exit_reco.json"))
    st = {"cagr": 1.0, "mdd": -5.0, "n_year": 30, "years": {"2021": 1.0}}
    res = {"made": "2026-12-18 16:00", "tag": "real", "slots": 4, "from_year": 2021, "years": [2021, 2022],
           "grid": {"holds": "5~25", "stops": "x", "takes": "y", "radius": 2, "win_share": 0.6}, "min": 1.0,
           "rows": [{"engine": "gc_for3d", "live": "gc_for3d", "kind": "v2", "th": 4.0, "status": "권장",
                     "cur": [15, None, None], "cur_stats": st, "best": [12, -8.0, None], "best_stats": st, "wins": "4/5",
                     "oos_pick": 10.0, "oos_cur": 2.0, "top": [{"key": [12, -8.0, None], "smooth": 3.1, "obj": 3.3}],
                     "oos": {"2022": {"pick": [12, -8.0, None], "pick_ret": 5.0, "cur_ret": 1.0}}},
                    {"engine": "rsi_vol", "status": "판정 불가", "why": "매매가 모자란 조합뿐"}],
           "combined": {"cur": st, "final": st, "final_pick": {}, "wf_wins": "3/5", "wf_pick": 9.0, "wf_cur": 1.0,
                        "wf": {"2022": {"pick_ret": 5.0, "cur_ret": 1.0}}}}
    hs = [12, 15]
    tables = {"gc_for3d": (hs, [None, -8.0], [None], [2021], np.ones((2, 2, 1, 1)), np.zeros((2, 2, 1, 1)),
                           np.ones((2, 2, 1, 1)))}
    base, note = CX.save(res, tables, "real")
    txt = open(note, encoding="utf-8").read()
    assert txt.startswith("# 2026-12-18 합친 계좌 촘촘 탐색") and "\n> 요약: 권장 1개" in txt and "손절 -8%" in txt
    import json
    reco = json.load(open(CX.RECO_PATH, encoding="utf-8"))
    assert reco["rules"]["gc_for3d"] == {"holding": 12, "stop": -8.0, "take": None, "status": "권장", "wins": "4/5",
                                         "live": "gc_for3d"}
    import gzip
    assert gzip.open(base + ".csv.gz", "rt", encoding="utf-8-sig").read().splitlines()[1].startswith("gc_for3d,12,,,2021,")


@pytest.mark.parametrize("names", [["x"], []])
def test_needs_two_strategies(names, monkeypatch):
    import combo_exit_sweep as CX
    monkeypatch.setattr(CX, "real_setup", lambda: ([{"engine": "a"}], 3))
    monkeypatch.setattr(CX, "custom_setup", lambda n, s: ([{"engine": "a"}], 3))
    assert CX.main(["--names", ",".join(names)]) == 1


def test_run_end_to_end_with_fake_strategies(monkeypatch, tmp_path):
    """두 가짜 전략 · 보유일 3개만 — 전 과정(백테스트 → 점수 → 격자 → 고르기 → 한꺼번에 확인 → 저장)이 돈다."""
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
                for c in (f"{(i // 3 + self.off) % 6:06d}", f"{(i // 3 + self.off + 2) % 6:06d}"):
                    ep = px[(c, days[i])][0]
                    xc = px[(c, days[i + self.holding_days - 1])][1]
                    g = (xc / ep - 1) * 100
                    out.append(NS(code=c, entry_date=days[i], exit_date=days[i + self.holding_days - 1], entry_price=float(ep),
                                  gross_pct=g, net_pct=g - 0.33, exit_reason="hold_exit"))
            return out
    monkeypatch.setattr(SE, "ALL_STRATEGIES", [Fake("fa", 0), Fake("fb", 1)])
    monkeypatch.setattr(DL, "load_macro_daily", lambda *a, **k: df.copy())
    monkeypatch.setattr(RX, "make_score_fn", lambda eng, kind, d, ctx, log=print:
                        (lambda trs: np.array([float(int(t.code) % 7) for t in trs])))
    monkeypatch.setattr(CX, "STOPS", [None, -10.0, -5.0])
    monkeypatch.setattr(CX, "TAKES", [5.0, 15.0, None])
    rows = [{"engine": "fa", "live": "fa", "th": None, "kind": "v2", "hold": 10, "stop": None, "take": None},
            {"engine": "fb", "live": "fb", "th": 3.0, "kind": "v2", "hold": 10, "stop": None, "take": None}]
    res, tables = CX.run(rows, 3, "custom", holds=[5, 10, 15], log=lambda *a: None)
    assert [r["engine"] for r in res["rows"]] == ["fa", "fb"] and res["years"][0] == 2021
    for r in res["rows"]:
        assert r["status"] in ("권장", "지금 유지", "판정 불가")
        assert r["n_combos"] == 3 * 3 * 3 and r["cur"] == [10, None, None]
    assert "cur" in res["combined"] and "final" in res["combined"]
    monkeypatch.setattr(CX, "RESULTS_DIR", str(tmp_path / "r"))
    monkeypatch.setattr(CX, "ANALYSIS_DIR", str(tmp_path / "a"))
    base, note = CX.save(res, tables, "custom")
    assert os.path.exists(base + ".json") and os.path.exists(note) and not os.path.exists(CX.RECO_PATH + ".x")


def test_dashboard_task_args_and_pipeline(monkeypatch):
    import integrated_dashboard_server as D
    assert D._RUN_TASKS["combo_exit_sweep"][-1].endswith("combo_exit_sweep.py")
    assert "combo_exit_sweep" in D._HEAVY_TASKS and "combo_exit_sweep" in D._AI_GROUP
    monkeypatch.setattr(D, "_heavy_window_block", lambda t, now=None: "")
    monkeypatch.setattr(D, "_trade_window_block", lambda t, now=None: "")
    calls = []

    class P:
        pid = 1

        def poll(self):
            return None
    monkeypatch.setattr(D._sp, "Popen", lambda cmd, **k: calls.append(cmd) or P())
    monkeypatch.setattr(D, "_RUN_PROCS", {})
    c, h = D.app.test_client(), {"X-Dashboard-Action": "1"}
    import strategy_engine as SE
    a, b = [s.name for s in SE.ALL_STRATEGIES][:2]
    assert c.post("/api/run/combo_exit_sweep?names=only_one&slots=3", headers=h).status_code == 400
    assert c.post(f"/api/run/combo_exit_sweep?names={a},nope_x&slots=3", headers=h).status_code == 400, "모르는 전략"
    assert c.post(f"/api/run/combo_exit_sweep?names={a},{b}&slots=99", headers=h).status_code == 400
    d = c.post(f"/api/run/combo_exit_sweep?names={a},{b}&slots=4", headers=h).get_json()
    assert d["ok"] and calls[-1][-4:] == ["--names", f"{a},{b}", "--slots", "4"]
    monkeypatch.setattr(D, "_RUN_PROCS", {})
    assert c.post("/api/run/combo_exit_sweep", headers=h).get_json()["ok"] and calls[-1][-1].endswith("combo_exit_sweep.py"), \
        "인자 없으면 본계좌 설정"
    src = open(os.path.join(OUTPUTS, "integrated_dashboard_server.py"), encoding="utf-8").read()
    assert "runTask('combo_exit_sweep'" in src and "pbtComboSweep()" in src
    rows = D.get_ai_jobs_status()["rows"]
    assert any("합친 계좌 촘촘 탐색" in r["name"] for r in rows)
    bat = open(os.path.join(OUTPUTS, "run_ai_pipeline.bat"), "rb").read().decode("ascii")
    i = bat.index("-u combo_exit_sweep.py")
    assert bat.index("-u real_exit_sweep.py") < i < bat.index("AI pipeline DONE") and "\r\n" in bat
    assert "[WARN] combined-account fine search failed" in bat[i:i + 400], "실패해도 경고만"


def test_dashboard_combo_reco_tooltip(tmp_path, monkeypatch):
    """[§142] 본계좌 설정 — 전략 위 마우스: 합친 계좌 촘촘 탐색 최적 값(combo_exit_reco.json + 원본 결과)."""
    import json as _j
    import sys as _s
    _s.argv = [_s.argv[0]]
    import integrated_dashboard_server as srv
    (tmp_path / "db").mkdir()
    (tmp_path / "results").mkdir()
    full = {"years": [2021, 2026], "rows": [{"engine": "gc_for3d", "cur": [15, None, None],
            "cur_stats": {"cagr": -5.6, "mdd": -33.0, "n_year": 195.8, "years": {}},
            "best_stats": {"cagr": 3.6, "mdd": -34.8, "n_year": 197.2, "years": {}},
            "top": [{"key": [17, -24.0, 10.0]}, {"key": [17, -23.0, 10.0]}]}],
            "combined": {"cur": {"cagr": -5.6, "mdd": -33}, "final": {"cagr": 21.9, "mdd": -23.6}, "wf_wins": "2/5",
                         "wf_pick": -40.5, "wf_cur": -45.3}}
    (tmp_path / "results" / "x.json").write_text(_j.dumps(full), encoding="utf-8")
    (tmp_path / "db" / "combo_exit_reco.json").write_text(_j.dumps({"made": "2026-12-19 12:52", "slots": 5, "source": "x.json",
        "rules": {"gc_for3d": {"holding": 17, "stop": -24.0, "take": 10.0, "status": "권장", "wins": "3/5", "live": "gc_for3d"}}}),
        encoding="utf-8")
    monkeypatch.setattr(srv, "BASE", tmp_path)
    r = srv._combo_reco()
    g = r["rules"]["gc_for3d"]
    assert g["best"] == [17, -24.0, 10.0] and g["cur"] == [15, None, None] and g["best_stats"]["cagr"] == 3.6
    assert len(g["top"]) == 2 and r["combined"]["wf_wins"] == "2/5" and r["slots"] == 5
    (tmp_path / "db" / "combo_exit_reco.json").unlink()
    assert srv._combo_reco() == {}, "탐색 결과 없으면 빈 값(설명 안 보임)"
    assert "function _lcComboTip(" in srv.HTML and "_lcComboBadge(s,e)" in srv.HTML


def test_disc_rules_in_holddata():
    """[§198] 본계좌 공시 규칙 — 매수 전 거르기 · 보유 중 공시 → 다음 거래일 종가(손절이 먼저 닿으면 손절)."""
    import combo_exit_sweep as CX
    import disc_rules as DR
    import period_backtest as P
    days, df = _market(3, n_codes=3, n_days=60)
    panel = P.build_panel(df)
    px = {(r.code, r.date): (r.open, r.close) for r in df.itertuples()}

    def tr(c, i0, i1):
        ep = px[(c, days[i0])][0]
        g = (px[(c, days[i1])][1] / ep - 1) * 100
        return NS(code=c, entry_date=days[i0], exit_date=days[i1], entry_price=float(ep), gross_pct=g, net_pct=g - 0.33)
    trs = [tr("000000", 10, 20), tr("000001", 10, 20), tr("000002", 30, 40)]
    ev = {"000000": [(days[13], "전환청구권 행사", "t")],            # 보유 중 → 14번째 날 종가
          "000002": [(days[28], "유상증자", "t")]}                   # 신호일(29) 전 7일 안 → 안 삼
    R = DR.Rules(ev)
    keep = CX.disc_buy_skip(trs, panel, R)
    assert list(keep) == [True, True, False]
    hd = CX.HoldData([t for t, k in zip(trs, keep) if k], np.zeros(2), panel, [None, -0.01], [None], disc=R)
    x, n = hd.outcome(0, 0)
    ep = px[("000000", days[10])][0]
    assert x[0] == int(days[14]) and abs(n[0] - ((px[("000000", days[14])][1] / ep - 1) * 100 - 0.33)) < 1e-9
    assert x[1] == int(days[20]), "공시 없는 매매는 그대로"
    xs, _ = hd.outcome(1, 0)                                         # 손절 −0.01% — 거의 첫날 닿음 → 손절(다음날 시가)이 먼저
    assert xs[0] <= int(days[14])
    hd0 = CX.HoldData(trs, np.zeros(3), panel, [None], [None])
    assert hd0.outcome(0, 0)[0][0] == int(days[20]), "disc 없으면 종전과 같음"


def test_pool_half_year_periods():
    import combo_exit_sweep as CX
    import period_backtest as P
    days, df = _market(4, n_days=300)
    trs = _trades(days, df, n=120)
    hd = CX.HoldData(trs, np.array([t.score for t in trs], float), P.build_panel(df), [None], [None])
    empty = (np.array([], np.int64), np.array([], np.int64), np.array([], object), np.array([], float), np.array([], float))
    pool = CX.Pool(empty, hd, 3, by="half")
    assert all(k % 10 in (1, 2) and k // 10 in (2021, 2022) for k in pool.years)
    out = pool.run(hd.base_exit, hd.base_net)
    assert set(out) == set(pool.years)
