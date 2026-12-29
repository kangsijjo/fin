# -*- coding: utf-8 -*-
"""[§112 2026-12-09] 본계좌 보유일 × 손절 × 익절 탐색(real_exit_sweep)."""
import json
import os
import sys
from types import SimpleNamespace

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
OUTPUTS = os.path.dirname(HERE)
sys.path.insert(0, OUTPUTS)


def _df(n_codes=6, start="2021-01-04", days=560, seed=0):
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range(start, periods=days).strftime("%Y%m%d")
    rows = []
    for c in range(n_codes):
        px = 10000 * np.exp(np.cumsum(rng.normal(0.0005, 0.03, days)))
        for d, p in zip(dates, px):
            rows.append({"code": f"{c:06d}", "date": d, "open": p * 0.998, "high": p * 1.02, "low": p * 0.98, "close": p})
    return pd.DataFrame(rows)


class FakeEngine:
    """진입은 보유일과 무관(매 3거래일, 종목 돌아가며) · 만기 = 진입 + 보유일."""
    name = "fake"
    holding_days = 7

    def backtest(self, df, costs=None):
        out = []
        codes = sorted(df["code"].unique())
        for i, c in enumerate(codes):
            g = df[df["code"] == c].sort_values("date").reset_index(drop=True)
            for k in range(5 + i, len(g) - 40, 3):
                j = k + self.holding_days
                ep, xp = g.loc[k, "open"], g.loc[j, "close"]
                gross = (xp / ep - 1) * 100
                out.append(SimpleNamespace(entry_date=g.loc[k, "date"], exit_date=g.loc[j, "date"], code=c,
                                           entry_price=ep, gross_pct=gross, net_pct=gross - 0.3))
        return out


def test_grid_includes_current_and_orders():
    import real_exit_sweep as R
    hs, ss, ts = R.grid(8, -12.0, 40.0, holds=[5, 10], stops=[None, -20.0, -5.0], takes=[20.0, None])
    assert hs == [5, 8, 10]
    assert ss == [None, -20.0, -12.0, -5.0], "손절: 없음(가장 느슨) → 빡빡한 순"
    assert ts == [20.0, 40.0, None], "익절: 빡빡한 순 → 없음"


def test_threshold_fail_open():
    import real_exit_sweep as R
    m = R.score_threshold_filter([3.9, 4.0, np.nan, 6.0], 4.0)
    assert m.tolist() == [False, True, True, True]
    assert R.score_threshold_filter([1.0, 2.0], None).all()


def test_neighbors_box():
    import real_exit_sweep as R
    nb = R.neighbors([5, 10, 15], [None, -20.0], [20.0, None])
    assert len(nb[(10, None, 20.0)]) == 3 * 2 * 2
    assert len(nb[(5, None, 20.0)]) == 2 * 2 * 2
    assert (15, -20.0, None) not in nb[(5, None, 20.0)], "두 칸 떨어진 보유일은 이웃 아님"


def test_choose_picks_consistently_better():
    import real_exit_sweep as R
    hs, ss, ts = [5, 10, 15], [None, -20.0], [20.0, None]
    years = ["2021", "2022", "2023", "2024"]
    table = {}
    for h in hs:
        for s in ss:
            for t in ts:
                good = 10 if h == 15 else 0           # 15일 줄이 해마다 낫다
                table[(h, s, t)] = {y: (good + (1 if s is None else 0), -10.0, 30) for y in years}
    c = R.choose(table, hs, ss, ts, (5, None, None), years)
    assert c["status"] == "권장"
    assert c["best"][0] == 15
    assert c["wins"] == "3/3"
    c2 = R.choose(table, hs, ss, ts, (15, None, None), years)
    assert c2["status"] == "지금 유지", "지금 설정이 이미 최고 구간이면 유지"


def test_run_strategy_end_to_end_and_score_cache():
    import real_exit_sweep as R
    df = _df()
    calls = []

    def score_fn(trs):
        calls.append(len(trs))
        return np.array([5.0 if int(str(t.code)) % 2 == 0 else 3.0 for t in trs])   # 홀수 종목은 기준 미달

    hs, ss, ts = R.grid(7, None, None, holds=[5, 10], stops=[None, -10.0], takes=[20.0, None])
    eng = FakeEngine()
    res = R.run_strategy(eng, df, 4.0, 3, score_fn, (7, None, None), hs, ss, ts, log=lambda *a: None)
    assert eng.holding_days == 7, "원래 전략 객체는 그대로"
    assert len(calls) == 1, "같은 진입은 보유일이 달라도 다시 채점하지 않음"
    assert set(res["n_by_hold"]) == {5, 7, 10}
    assert len(res["table"]) == 3 * 2 * 2
    assert res["years"] == ["2021", "2022"]
    # 기준 미달(홀수 종목) 제외 → 짝수 종목만
    assert res["n_by_hold"][7] == sum(1 for t in eng.backtest(df) if int(t.code) % 2 == 0)
    # 손절·익절이 결과를 바꾼다
    a, b = res["table"][(10, None, None)], res["table"][(10, -10.0, 20.0)]
    assert any(a[y][0] != b[y][0] for y in a)
    out = R.summarize_engine("fake", res, hs, ss, ts, (7, None, None), 4.0, 3, "v2")
    assert out["current"]["hold"] == 7 and out["current"]["stats"] is not None
    assert [x["hold"] for x in out["hold_only"]] == [5, 7, 10]
    assert len(out["best_hold_by_exit"]) == 3
    assert out["choice"]["status"] in ("권장", "지금 유지", "판정 불가")
    lines = []
    R.report(out, log=lines.append)
    assert any("보유일만" in x for x in lines) and any("결론" in x for x in lines)


def test_real_rows_reads_real_account(monkeypatch):
    import live_config as LC
    import real_exit_sweep as R
    c = LC.default_config()
    c["accounts"]["kiwoom_real"] = {
        "min_strength": 5.0, "strength_version": "v2", "slot_mode": "slots", "daily_loss_limit": None, "loss_action": "halt",
        "strategies": [
            {"engine": "gc_for3d", "slots": 3, "exempt": False, "stop": None, "take": None, "holding": 15,
             "min_strength": 4.0, "score": "v2"},
            {"engine": "rsi_vol", "slots": 2, "exempt": False, "stop": -20.0, "take": 30.0, "holding": 7,
             "min_strength": 4.0, "score": "v2"}]}
    monkeypatch.setattr(LC, "load", lambda *a, **k: c)
    rows = {r["engine"]: r for r in R.real_rows()}
    assert rows["gc_for3d"]["th"] == 4.0 and rows["gc_for3d"]["slots"] == 3 and rows["gc_for3d"]["hold"] == 15
    assert rows["gc_for3d"]["stop"] is None and rows["gc_for3d"]["kind"] == "v2"
    assert rows["rsi_vol"]["stop"] == -20.0 and rows["rsi_vol"]["take"] == 30.0 and rows["rsi_vol"]["hold"] == 7


def test_dashboard_button():
    src = open(os.path.join(OUTPUTS, "integrated_dashboard_server.py"), encoding="utf-8").read()
    assert '"real_exit_sweep": [_VENV_PYTHON, str(BASE / "real_exit_sweep.py")]' in src
    assert "runTask('real_exit_sweep'" in src


def test_ai_pipeline_runs_it_after_v2_retrain():
    """[§113] 일요일 AI 파이프라인이 강도 v2 재학습(7)·개선 AI(9) 뒤에 돌린다 — 실패해도 파이프라인은 성공(경고만)."""
    bat = open(os.path.join(OUTPUTS, "run_ai_pipeline.bat"), "rb").read().decode("ascii")
    assert "\r\n" in bat, "CRLF 유지"
    i = bat.index('-u real_exit_sweep.py')
    assert i > bat.index("strength_model.py --train") and i > bat.index("ai_model.py --train")
    assert i < bat.index("AI pipeline DONE")
    seg = bat[i:bat.index("[11] done.")]
    assert "[WARN]" in seg and "goto :fail" not in seg, "결과만 내는 단계 — 실패해도 파이프라인을 멈추지 않음"


# ── [§118 2026-12-10] 전체 전략 추천(--all → db/exit_reco.json) ───────────────────────

def test_top_per_day_cut_keeps_results_identical():
    """하루 상위 2×칸만 재청산해도(속도) year_sim 결과는 전부 쓴 것과 같아야 한다."""
    import real_exit_sweep as R
    import setting_sweep as SW
    df = _df(n_codes=40, days=700, seed=5)
    eng = FakeEngine()
    rng = np.random.default_rng(3)
    sc = {}

    def fn(trs):
        return np.array([sc.setdefault((t.entry_date, t.code), rng.uniform(3, 8)) for t in trs])
    hs, ss, ts = R.grid(7, None, None, holds=[7], stops=[None], takes=[None])
    res = R.run_strategy(eng, df, 4.0, 2, fn, (7, None, None), hs, ss, ts, log=lambda *a: None)
    trs = [t for t in eng.backtest(df) if str(t.entry_date) >= "20210101"]
    s = np.array([sc[(t.entry_date, t.code)] for t in trs])
    D = pd.DataFrame({"entry_date": [int(t.entry_date) for t in trs], "code": [t.code for t in trs],
                      "Y": [t.entry_date[:4] for t in trs], "score": s,
                      "exit_date": [int(t.exit_date) for t in trs], "net": [t.net_pct for t in trs]})[s >= 4.0]
    assert D.groupby("entry_date").size().max() > 4, "하루 후보가 2×칸보다 많아야 시험이 된다"
    full = {Y: SW.year_sim(g, slots=2) for Y, g in D.groupby("Y")}
    assert res["table"][(7, None, None)] == full
    assert res["n_by_hold"][7] == len(D), "n_by_hold 는 자르기 전 기준 통과 수"
    assert res["dayavg"][(7, None, None)] is not None


def test_all_rows_uses_account_or_defaults(monkeypatch):
    import live_config as LC
    import real_exit_sweep as R
    import strategy_engine as SE
    c = LC.default_config()
    c["accounts"]["kiwoom_real"] = {
        "min_strength": 5.0, "strength_version": "v2", "slot_mode": "slots", "daily_loss_limit": None, "loss_action": "halt",
        "strategies": [{"engine": "rsi_vol", "slots": 2, "exempt": False, "stop": -20.0, "take": None, "holding": 7,
                        "min_strength": 4.0, "score": "v2"}]}
    monkeypatch.setattr(LC, "load", lambda *a, **k: c)
    rows = {r["engine"]: r for r in R.all_rows()}
    assert len(rows) == len(SE.ALL_STRATEGIES), "모든 전략"
    assert rows["rsi_vol"]["in_account"] and rows["rsi_vol"]["slots"] == 2 and rows["rsi_vol"]["th"] == 4.0
    g = rows["gc_for3d"]
    assert not g["in_account"] and g["slots"] == R.DEFAULT_SLOTS and g["th"] == 5.0 and g["hold"] == 15
    assert g["stop"] is None and g["take"] is None


def test_save_reco_merges(tmp_path):
    import real_exit_sweep as R
    p = str(tmp_path / "exit_reco.json")
    summ = {"engine": "gc_for3d", "kind": "v2", "th": 4.0, "slots": 3, "years": ["2021"],
            "current": {"hold": 15, "stop": None, "take": None, "stats": {"cagr": -14.5, "mdd": -32.0, "n_year": 43},
                        "day_avg": -0.22},
            "choice": {"status": "지금 유지", "best": [15, -7.0, 20.0], "best_stats": {"cagr": 1.0, "mdd": -20.0, "n_year": 40},
                       "wins": "2/5", "oos_pick": -66.4, "oos_cur": -64.8, "best_day_avg": 0.1},
            "best_hold_plain": {"key": [20, None, None], "stats": {"cagr": -1.6, "mdd": -30.0}}}
    R.save_reco({"gc_for3d": R.reco_entry(summ, {"live": "gc_for3d", "in_account": True})}, p)
    R.save_reco({"rsi_vol": R.reco_entry(dict(summ, engine="rsi_vol"), {"live": "rsi_vol"})}, p)
    d = json.load(open(p, encoding="utf-8"))
    assert set(d["strategies"]) == {"gc_for3d", "rsi_vol"}, "다른 전략의 지난 결과는 그대로"
    e = d["strategies"]["gc_for3d"]
    assert e["status"] == "지금 유지" and e["best"]["hold"] == 15 and e["best"]["stop"] == -7.0
    assert e["current"]["day_avg"] == -0.22 and e["best_hold_plain"]["hold"] == 20 and e["in_account"]


def test_no_train_table_scores_nan(tmp_path, monkeypatch):
    import real_exit_sweep as R
    import strength_model as SM
    import strength_backtest as SB
    monkeypatch.setattr(SM, "train_path", lambda e: str(tmp_path / "none.pkl"))
    monkeypatch.setattr(SB, "trade_features", lambda df, trs, log=None: pd.DataFrame({"x": range(len(trs))}))
    ctx = {}
    fn = R.make_score_fn("eng_x", "v2", None, ctx)
    out = fn([SimpleNamespace(entry_date="20210104", code="000001")] * 3)
    assert np.isnan(out).all() and "eng_x" in ctx["no_score"], "학습표 없으면 점수 없이(기준 미적용) + 표시"


def test_weekly_task_and_bat():
    bat = open(os.path.join(OUTPUTS, "run_exit_reco.bat"), "rb").read().decode("ascii")
    assert "\r\n" in bat and "-u real_exit_sweep.py --all" in bat
    ps = open(os.path.join(OUTPUTS, "register_tasks.ps1"), encoding="utf-8").read()
    assert 'StockAI\\ExitReco' in ps and "-DaysOfWeek Saturday" in ps and "run_exit_reco.bat" in ps
    src = open(os.path.join(OUTPUTS, "integrated_dashboard_server.py"), encoding="utf-8").read()
    assert '"exit_reco": [_VENV_PYTHON, str(BASE / "real_exit_sweep.py"), "--all"]' in src


def test_live_config_api_carries_exit_reco(tmp_path, monkeypatch):
    import integrated_dashboard_server as D
    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "exit_reco.json").write_text(json.dumps(
        {"updated": "2026-12-12 15:00", "strategies": {"gc_for3d": {"status": "지금 유지"}}}), encoding="utf-8")
    monkeypatch.setattr(D, "BASE", tmp_path)
    r = D._exit_reco()
    assert r["exit_reco"]["gc_for3d"]["status"] == "지금 유지" and r["exit_reco_updated"] == "2026-12-12 15:00"
    monkeypatch.setattr(D, "BASE", tmp_path / "none")
    assert D._exit_reco() == {"exit_reco": {}, "exit_reco_updated": None, "exit_reco_method": None}, "파일 없으면 빈 추천(화면은 '아직 없음')"
    src = open(os.path.join(OUTPUTS, "integrated_dashboard_server.py"), encoding="utf-8").read()
    assert "**_exit_reco()," in src and "${_R?_lcRecoHtml(a,i,s,e):''}" in src and "function lcApplyReco(" in src


# ───────────── [§175] 반기 검증 · 권장 기준 강화 · 방법 자체 승률 ─────────────
def _htab(hs, ss, ts, periods, fn):
    return {(h, s, t): {P: fn(h, s, t, i, P) for i, P in enumerate(periods)} for h in hs for s in ss for t in ts}


_PER = [f"{y}H{k}" for y in range(2021, 2027) for k in (1, 2)]          # 12개 → 검증 11번


def test_period_of():
    import real_exit_sweep as R
    assert R.period_of("20210630") == "2021H1" and R.period_of(20210701) == "2021H2"


def test_choose_half_year_recommends_consistent_winner():
    import real_exit_sweep as R
    hs, ss, ts = [5, 10, 15], [None, -20.0], [20.0, None]
    H = _htab(hs, ss, ts, _PER, lambda h, s, t, i, P: (6.0 if h == 15 else 1.0, -5.0, 10))
    Y = _htab(hs, ss, ts, [str(y) for y in range(2021, 2027)], lambda h, s, t, i, P: (12.0 if h == 15 else 2.0, -8.0, 20))
    c = R.choose(Y, hs, ss, ts, (5, None, None), sorted({k for v in Y.values() for k in v}), H, _PER)
    assert c["status"] == "권장" and c["best"][0] == 15 and c["period"] == "반기"
    assert c["n_tests"] + c["ties"] == 11 and c["oos_pick"] > c["oos_cur"]
    assert c["best_stats"]["cagr"] == 12.0, "성적 표시는 해별 시뮬"


def test_choose_half_year_coin_flip_is_kept():
    """반기마다 번갈아 이기고 지면(동전 던지기) — 점수는 최고여도 '지금 유지' + 이유."""
    import real_exit_sweep as R
    hs, ss, ts = [5, 10, 15], [None], [None]

    def f(h, s, t, i, P):
        if h == 5:
            return (1.0, -5.0, 10)
        return ((3.0 if i % 2 else -0.5) + (0.5 if h == 15 else 0), -5.0, 10)
    H = _htab(hs, ss, ts, _PER, f)
    Y = _htab(hs, ss, ts, ["2021"], lambda h, s, t, i, P: (5.0, -5.0, 20))
    c = R.choose(Y, hs, ss, ts, (5, None, None), ["2021"], H, _PER)
    assert c["status"] == "지금 유지" and "미만" in c["why"]


def test_choose_rejects_losing_best_and_ties_excluded():
    import real_exit_sweep as R
    hs, ss, ts = [5, 10, 15], [None], [None]
    H = _htab(hs, ss, ts, _PER, lambda h, s, t, i, P: (-1.0 if h == 15 else -6.0, -5.0, 10))
    Y = _htab(hs, ss, ts, ["2021", "2022"], lambda h, s, t, i, P: (-3.0 if h == 15 else -12.0, -9.0, 20))
    c = R.choose(Y, hs, ss, ts, (5, None, None), ["2021", "2022"], H, _PER)
    assert c["status"] == "지금 유지" and "손실" in c["why"], "덜 나빠져도 손실 전략이면 권장 아님"
    c2 = R.choose(Y, hs, ss, ts, (15, None, None), ["2021", "2022"], H, _PER)
    assert c2["status"] == "지금 유지" and c2["n_tests"] == 0 and c2["ties"] == 11, "지난 최고 = 지금 설정이면 동점(비교 아님)"


def test_run_strategy_builds_half_year_table():
    import real_exit_sweep as R
    hs, ss, ts = R.grid(7, None, None, holds=[5], stops=[None], takes=[None])
    res = R.run_strategy(FakeEngine(), _df(), None, 3, lambda trs: np.full(len(trs), 5.0), (7, None, None), hs, ss, ts,
                         log=lambda *a: None)
    assert res["periods"] and all("H" in p for p in res["periods"])
    k = (7, None, None)
    assert sum(v[2] for v in res["htable"][k].values()) >= 1 and set(res["htable"]) == set(res["table"])


def test_method_check_and_saved(tmp_path):
    import real_exit_sweep as R
    st = {"a": {"period": "반기", "n_wins": 30, "n_tests": 50}, "b": {"period": "반기", "n_wins": 28, "n_tests": 50},
          "old": {"period": "해", "n_wins": 5, "n_tests": 5}}
    m = R.method_check(st)
    assert m["tests"] == 100 and m["share"] == 58.0 and m["verdict"] == "동전 던지기와 구별 안 됨" and m["strategies"] == 2
    assert R.method_check({"a": {"period": "반기", "n_wins": 80, "n_tests": 100}})["verdict"] == "동전 던지기보다 나음"
    p = str(tmp_path / "r.json")
    R.save_reco({"x": {"period": "반기", "n_wins": 3, "n_tests": 4, "status": "지금 유지"}}, p)
    d = json.load(open(p, encoding="utf-8"))
    assert d["method"]["tests"] == 4 and "반기" in d["rule"]


def test_dashboard_shows_period_and_method(tmp_path, monkeypatch):
    import integrated_dashboard_server as D
    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "exit_reco.json").write_text(json.dumps(
        {"updated": "x", "method": {"share": 52.5}, "strategies": {}}), encoding="utf-8")
    monkeypatch.setattr(D, "BASE", tmp_path)
    assert D._exit_reco()["exit_reco_method"]["share"] == 52.5
    src = open(os.path.join(OUTPUTS, "integrated_dashboard_server.py"), encoding="utf-8").read()
    assert "_lc.exit_reco_method" in src and "${P}마다" in src
