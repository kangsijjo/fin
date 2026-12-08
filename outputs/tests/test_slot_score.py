# -*- coding: utf-8 -*-
"""[2026-12-08] 모든 점검 — 최대 3종목(기본) · 같은 날 후보는 전략 설정 점수 높은 순 (slot_score)."""
import json
import os
import sys
from types import SimpleNamespace as NS

import numpy as np
import pandas as pd
import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
LOCAL = {"REMOTE_ADDR": "127.0.0.1"}
ACTION = {"X-Dashboard-Action": "1"}


def _cal(n, start=20240101):
    return [d.strftime("%Y%m%d") for d in pd.bdate_range(str(start), periods=n)]


def test_basics():
    import slot_score as SS
    assert SS.DEFAULT_SLOTS == 3 and SS.norm_slots("") == 3 and SS.norm_slots(0) == 1 and SS.norm_slots(50) == 20
    t = NS(code="A", entry_date="20240102", exit_date="20240110", entry_price=1.0, net_pct=1.0, score=0)
    r = SS.rank_by_score({"e": [t, t]}, {"e": [7.5, np.nan]})["e"]
    assert [x.score for x in r] == [7.5, SS.UNSCORED] and t.score == 0, "원본은 그대로, 점수 없는 신호는 맨 뒤"
    assert SS.describe(3, {"a": "v2", "b": "v2", "c": "ai"}) == "최대 3종목 · 같은 날 점수 높은 순(개선 AI 1개 · 강도 v2 2개)"


def test_score_kinds_follow_account_settings(monkeypatch):
    import live_config as LC
    import slot_score as SS
    views = {"kiwoom": {"engine": {"x": "eng_x"}, "score_by": {"x": "v2"}, "strength_version": "v2"},
             "kiwoom_real": {"engine": {"x": "eng_x", "y": "eng_y"}, "score_by": {"x": "ai", "y": "v2"}}}
    monkeypatch.setattr(LC, "load", lambda: {})
    monkeypatch.setattr(LC, "account", lambda a, cfg=None: views.get(a) or {"engine": {}, "score_by": {}})
    k = SS.score_kinds(["eng_x", "eng_y", "eng_z"])
    assert k == {"eng_x": "ai", "eng_y": "v2", "eng_z": "v2"}, "본계좌가 AI 로 정한 전략은 AI · 안 쓰는 전략은 v2"


def test_period_backtest_base_row_takes_top_scores(monkeypatch, tmp_path):
    import period_backtest as P
    import slot_score as SS
    cal = _cal(140)
    rows = [{"code": c, "date": d, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "change_pct": 0.0,
             "trading_value": 5e9, "volume": 1e5} for d in cal for c in "ABCDE"]
    df = pd.DataFrame(rows)
    nets = {"A": 1.0, "B": 2.0, "C": 3.0, "D": 4.0, "E": 5.0}
    trs = [NS(strategy="fake", entry_date=cal[100], exit_date=cal[110], code=c, entry_price=100.0, net_pct=n,
              gross_pct=n, score=0) for c, n in nets.items()]

    class S:
        name = "fake"
        holding_days = 10

        def backtest(self, d, costs):
            return list(trs)

    monkeypatch.setattr(P, "OUT_DIR", str(tmp_path))
    monkeypatch.setattr(P, "trading_calendar", lambda: cal)
    monkeypatch.setattr(P, "strategies_by_name", lambda: ({"fake": S()}, {}))
    monkeypatch.setattr(P, "aux_coverage", lambda c, d=None, force=False: {})
    monkeypatch.setattr(P, "_notify", lambda t: None)
    monkeypatch.setattr(P, "_spawn_learn", lambda names: None)
    import strategies.daily_loader as DL
    monkeypatch.setattr(DL, "load_macro_daily", lambda *a, **k: df.copy())
    monkeypatch.setattr(SS, "score_kinds", lambda names, cfg=None: {n: "v2" for n in names})
    # 점수는 수익과 거꾸로(A 가 최고점) — 점수 순이면 A·B·C(1·2·3%)를 산다
    monkeypatch.setattr(SS, "score_trades", lambda df, tbe, kinds, **k: (
        {e: np.array([9.0, 8.0, 7.0, 2.0, 1.0]) for e in tbe}, kinds, []))
    import strength_model as SM
    monkeypatch.setattr(SM, "train_path", lambda n: str(tmp_path / "none.pkl"))
    monkeypatch.setattr(SM, "build_train_table", lambda n, df, log=None: pd.DataFrame())
    P.run_job("pbt_20991231_000002", cal[90], cal[-1], ["fake"], False)
    st = json.load(open(P._job_path("pbt_20991231_000002"), encoding="utf-8"))
    r = st["results"][0]
    assert st["params"]["slots"] == 3 and "점수 높은 순" in st["params"]["rank"]
    assert r["slot_n"] == 3 and r["slot_avg"] == 2.0 and r["rank_kind"] == "v2", "점수 상위 3개(A·B·C)만"
    P.run_job("pbt_20991231_000003", cal[90], cal[-1], ["fake"], False, slots=5)
    r5 = json.load(open(P._job_path("pbt_20991231_000003"), encoding="utf-8"))["results"][0]
    assert r5["slot_n"] == 5


def test_replay_cap_ranks_across_strategies_by_score():
    import universe_replay as UR
    cal = ["20260630", "20260701", "20260702"]
    px = {d: {c: (1000.0, 1000.0, 1000.0) for c in ("000001", "000002")} for d in cal}
    v = {"priority": ["a", "b"], "engine": {"a": "ea", "b": "eb"}, "slots": {"a": 2, "b": 2}, "stop": {}, "take": {},
         "holding": {"a": 2, "b": 2}, "strength_version": "v2", "min_strength": 0.0, "min_ai": 5.0,
         "score_by": {"a": "v2", "b": "v2"}, "min_strength_by": {"a": 0.0, "b": 0.0}, "exempt": set()}
    sigs = {"ea": {"by": {"20260630": [("000001", 9e9)]}, "trades": []},
            "eb": {"by": {"20260630": [("000002", 1e9)]}, "trades": []}}
    sc = {"v2": {("ea", "000001", "20260630"): 3.0, ("eb", "000002", "20260630"): 8.0}}
    tr, _ = UR.simulate(v, sigs, px, cal, {"fee_pct": 0, "slip_pct": 0, "tax_pct": 0}, 10_000_000, {}, "acc",
                        mode="account", scores=sc, max_hold=1)
    assert [t["전략"] for t in tr] == ["b"], "칸이 하나면 우선순위가 낮아도 점수가 높은 b"


def test_full_and_hold_sweep_use_slots_and_scores(monkeypatch):
    import capital_simulator as CS
    import hold_sweep as HS
    import slot_score as SS
    import strategy_engine as SE
    seen = []

    def sim(trades, max_concurrent=10, **k):
        seen.append((max_concurrent, [t.score for t in trades]))
        return {"cagr_pct": 1.0, "real_mdd_pct": -1.0, "taken_n": 1, "taken_avg_net": 1.0, "total_ret_pct": 1.0}
    monkeypatch.setattr(CS, "simulate_capital", sim)
    monkeypatch.setattr(CS, "build_price_lookup", lambda d: ({}, None))
    monkeypatch.setattr(SS, "score_kinds", lambda names, cfg=None: {n: "v2" for n in names})
    monkeypatch.setattr(SS, "score_trades", lambda df, tbe, kinds, **k: ({e: np.array([6.5] * len(t)) for e, t in tbe.items()},
                                                                       kinds, []))
    from strategies.base import StrategyTrade
    t = StrategyTrade(strategy="f", code="000001", entry_date="20240102", entry_price=1.0, exit_date="20240105",
                         exit_price=1.0, holding_days=3, gross_pct=1.0, cost_pct=0.3, net_pct=0.7)

    class F:
        name = "f"
        holding_days = 3

        def backtest(self, d, c):
            return [t]
    df = pd.DataFrame({"code": ["000001"], "date": ["20240102"]})
    out = SE.run_full([F()], df, log=lambda *a, **k: None)
    assert seen[0] == (3, [6.5]) and out.iloc[0]["slots"] == 3 and out.iloc[0]["rank_kind"] == "v2"
    seen.clear()
    rows, _ = HS.sweep(F(), [3], df, ["20240102"], "20230101", SE.DEFAULT_COSTS, log=lambda *a: None, slots=4)
    assert seen[0] == (4, [6.5]) and rows[0]["slots"] == 4


def test_setting_sweep_default_three_slots():
    import setting_sweep as S
    assert S.SLOTS == 3
    import inspect
    assert inspect.signature(S.year_sim).parameters["slots"].default is None, "기본 = SLOTS(3)"


def test_pbt_api_passes_slots(monkeypatch):
    import integrated_dashboard_server as dash
    calls = []

    class FakeProc:
        pid = 1

        def poll(self):
            return None
    monkeypatch.setattr(dash._sp, "Popen", lambda cmd, **kw: calls.append(cmd) or FakeProc())
    monkeypatch.setattr(dash, "_PBT_PROC", {"proc": None, "job": None})
    body = {"start": "20240101", "end": "20241231", "names": ["rsi_reversal"]}
    with dash.app.test_client() as c:
        assert c.post("/api/pbt/run", json={**body, "slots": "0"}, environ_base=LOCAL, headers=ACTION).status_code == 400
        assert c.post("/api/pbt/run", json=body, environ_base=LOCAL, headers=ACTION).get_json()["ok"]
    cmd = calls[0]
    assert cmd[cmd.index("--slots") + 1] == "3", "비우면 기본 3"
