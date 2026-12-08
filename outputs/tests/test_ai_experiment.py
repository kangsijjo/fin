# -*- coding: utf-8 -*-
"""[2026-12-08] ai_experiment — 학습 방법 비교(같은 날 순위·최근 가중·실제 규칙 정답) 한 번 실행.
XGBoost 없이: 모델 학습·채점은 가짜로 바꾸고, 정답 변형·요약·판정·흐름을 고정한다."""
import os
import sys
from types import SimpleNamespace

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)


def _T(seed=0):
    rng = np.random.default_rng(seed)
    rows = []
    for e in ("a", "b"):
        for Y in range(2019, 2024):
            for m in range(1, 13):
                for dd in (5, 15):
                    d = f"{Y}{m:02d}{dd:02d}"
                    for i in range(5):
                        f1 = rng.normal()
                        net = 3 * f1 + rng.normal(0, 3)
                        rows.append((e, f"{i:06d}", d, d, f"{Y}{m:02d}{dd + 3:02d}", net, f1))
    T = pd.DataFrame(rows, columns=["engine", "code", "date", "entry_date", "exit_date", "net_pct", "f1"])
    T["ym"] = T["entry_date"].str[:6]
    T["year"] = T["entry_date"].str[:4]
    T["y_rank"] = T.groupby(["engine", "ym"])["net_pct"].rank(pct=True) - 0.5
    return T


def test_day_rank_and_live_labels():
    import ai_experiment as X
    T = X.add_day_rank(_T())
    g = T.groupby(["engine", "date"])["y_day"]
    assert (g.max() > 0).all() and (g.min() < 0).all(), "같은 날 안에서 −0.5~0.5 순위"
    one = pd.DataFrame({"engine": ["a"], "date": ["20200101"], "net_pct": [1.0]})
    assert X.add_day_rank(one)["y_day"].iloc[0] == 0.0, "후보 1개뿐인 날은 정보 없음(0)"
    # 실제 규칙 정답: 엔진 a 의 일부만 다시 매김 → 그 행만 is_live, 나머지는 원래 정답
    r0 = T[T["engine"] == "a"].iloc[0]
    lab = {("a", r0["code"], r0["entry_date"]): -9.0}
    X.add_live(T, lab)
    assert int(T["is_live"].sum()) == 1
    hit = T[T["is_live"]].iloc[0]
    assert hit["net_live"] == -9.0 and (T.loc[~T["is_live"], "net_live"] == T.loc[~T["is_live"], "net_pct"]).all()
    for c in ("y_live", "y_live_day"):
        assert T[c].between(-0.5, 0.5).all()


def test_recency_weight():
    import ai_experiment as X
    T = _T()
    w = X.recency_weight_fn(half_life=1.0)(T)
    assert abs(w.mean() - 1) < 1e-9
    w23 = w[(T["year"] == "2023").to_numpy()].mean()
    w22 = w[(T["year"] == "2022").to_numpy()].mean()
    assert abs(w23 / w22 - 2.0) < 1e-6, "반감기 1년 → 한 해 앞은 절반"


def test_live_labels_holding_and_exits(monkeypatch):
    """실제 규칙: 보유일을 계좌 값으로 바꿔 백테스트하고 손절·익절을 apply_exits 로 — (엔진, 종목, 진입일) → 수익률."""
    import ai_experiment as X
    import period_backtest as P
    import strategy_engine as SE
    seen = {}

    class S:
        name, holding_days = "eng_a", 5

        def backtest(self, df, costs):
            seen["hold"] = self.holding_days
            return [SimpleNamespace(code="5930", entry_date="20240102", exit_date="20240105", net_pct=4.0, entry_price=100)]

    monkeypatch.setattr(SE, "ALL_STRATEGIES", [S()])
    monkeypatch.setattr(P, "apply_exits", lambda trs, panel, st, tk, mode: [SimpleNamespace(**dict(vars(trs[0]), net_pct=-3.0))]
                        if (st, tk, mode) == (-3.0, 10.0, "close") else trs)
    daily = pd.DataFrame({"code": ["005930"], "date": ["20240102"], "open": [1.0], "high": [1.0], "low": [1.0], "close": [1.0]})
    lab = X.live_labels(daily, {"eng_a": {"holding": 3, "stop": -3.0, "take": 10.0}, "없는전략": {"holding": 2}},
                        log=lambda *a: None)
    assert seen["hold"] == 3 and S.holding_days == 5, "복사본만 보유일 변경(원본 전략 객체는 그대로)"
    assert lab == {("eng_a", "005930", "20240102"): -3.0}


def test_live_rules_from_config(monkeypatch):
    import ai_experiment as X
    import live_config as LC
    views = {"k": {"engine": {"L1": "eng_a", "L2": "eng_b"}, "holding": {"L1": 3, "L2": 7},
                   "stop": {"L1": -0.03}, "take": {"L1": 0.1}},
             "s": {"engine": {"L9": "eng_a"}, "holding": {"L9": 9}, "stop": {}, "take": {}}}
    monkeypatch.setattr(LC, "ALL_ACCOUNTS", ["k", "s"])
    monkeypatch.setattr(LC, "account", lambda a, cfg=None: views[a])
    r = X.live_rules(cfg={})
    assert r["eng_a"] == {"holding": 3, "stop": -3.0, "take": 10.0, "account": "k"}, "여러 계좌가 쓰면 처음 계좌"
    assert r["eng_b"]["stop"] is None and r["eng_b"]["holding"] == 7


def _stub_models(monkeypatch):
    """가짜 모델: 점수 = f1 × (목표 열이 같은 날/실제면 더 정확하게 쓴 것처럼) — 흐름·판정만 본다."""
    import ai_model as AIM
    import strength_model as SM

    def fit(T, feats=None, y_col="y_rank", win_col="net_pct", weight_fn=None):
        if weight_fn is not None:
            weight_fn(T)
        return SimpleNamespace(k=y_col), {"k": y_col}

    def score_frame(D, m, meta, engine=None):
        noise = np.random.default_rng(len(D)).normal(0, 1 if meta["k"] in ("y_day", "y_live_day") else 3, len(D))
        return D["f1"].to_numpy(float) + noise

    monkeypatch.setattr(AIM, "fit", fit)
    monkeypatch.setattr(AIM, "score_frame", score_frame)
    monkeypatch.setattr(AIM, "wf_model", lambda T, Y, sig=None, log=None: fit(T))
    monkeypatch.setattr(AIM, "_signature", lambda T: "x")
    monkeypatch.setattr(SM, "fit", lambda T: {"ok": 1} if len(T) else None)
    monkeypatch.setattr(SM, "score_frame", lambda D, m: np.random.default_rng(1).normal(0, 1, len(D)))


def test_wf_summary_verdict(monkeypatch):
    import ai_experiment as X
    _stub_models(monkeypatch)
    T = X.add_day_rank(_T())
    X.add_live(T, {(e, c, d): n for e, c, d, n in T[T["engine"] == "a"][["engine", "code", "entry_date", "net_pct"]]
                   .itertuples(index=False)})
    P = X.wf_scores(T, [2021, 2022, 2023], ["day", "recent"], log=lambda *a: None)
    assert set(P["Y"]) == {2021, 2022, 2023} and {"base", "v2", "ens", "day", "recent"} <= set(P.columns)
    cols = ["base", "v2", "ens", "day", "recent"]
    S = X.summarize(P, cols)
    assert S["live"]["engines"] == ["a"] and S["all"]["n_cells"] > 0 and S["all"]["recent"]["_n_cells"] > 0
    assert set(S["all"]["years"]["day"]) == {2021, 2022, 2023}
    rows, best = X.verdict(S, cols)
    by = {r["variant"]: r for r in rows}
    assert by["day"]["d_all"] > 0 and by["day"]["recommend"] and best == "day", "덜 시끄러운 점수(같은 날 목표)가 이겨야"
    assert not by["v2"]["recommend"], "무작위 점수는 추천 안 함"


def test_run_writes_json_and_lock(monkeypatch, tmp_path):
    import ai_experiment as X
    import ai_model as AIM
    import live_config as LC
    import strategies.daily_loader as DL
    _stub_models(monkeypatch)
    monkeypatch.setattr(AIM, "model_dir", lambda: str(tmp_path))
    monkeypatch.setattr(AIM, "_p", lambda n: str(tmp_path / n))
    monkeypatch.setattr(AIM, "load_tables", lambda daily=None, **k: _T())
    monkeypatch.setattr(DL, "load_macro_daily", lambda: pd.DataFrame({"code": [5930], "date": [20240102]}))
    monkeypatch.setattr(LC, "ALL_ACCOUNTS", [])
    monkeypatch.setattr(AIM, "VALIDATE_FROM", 2021)
    res = X.run(["day"], log=lambda *a: None)
    assert res["ok"] and os.path.exists(tmp_path / "experiment.json")
    assert not os.path.exists(tmp_path / "train.lock"), "끝나면 잠금 해제"
    assert res["names"]["day"] == "같은 날 순위" and "vs_base" in res
    out = []
    X.report(res, log=out.append)
    assert any("결론" in s for s in out)
    # 잠금이 있으면 돌지 않는다
    (tmp_path / "train.lock").write_text("x")
    assert X.run(["day"], log=lambda *a: None)["ok"] is False


def test_trading_hours_guard():
    import ai_experiment as X
    from datetime import datetime
    assert X._in_trading_hours(datetime(2026, 12, 8, 10, 0))          # 화요일 장중
    assert X._in_trading_hours(datetime(2026, 12, 8, 18, 0)), "18:30 신호 생성 전까지 막음"
    assert not X._in_trading_hours(datetime(2026, 12, 8, 19, 0))
    assert not X._in_trading_hours(datetime(2026, 12, 6, 10, 0))      # 토요일


def test_ai_model_fit_defaults_unchanged():
    src = open(os.path.join(HERE, "ai_model.py"), encoding="utf-8").read()
    assert 'def fit(T, feats=None, y_col="y_rank", win_col="net_pct", weight_fn=None):' in src
    assert "y, w = Tt[y_col].to_numpy(float), (weight_fn or _weights)(Tt)" in src


def test_dashboard_task_button():
    import integrated_dashboard_server as D
    assert D._RUN_TASKS["ai_experiment"][-1].endswith("ai_experiment.py")
    assert "ai_experiment" in D._HEAVY_TASKS and "ai_experiment" in D._AI_GROUP, "장중 차단 + AI 학습과 동시 실행 금지"
    src = open(os.path.join(HERE, "integrated_dashboard_server.py"), encoding="utf-8").read()
    assert "runTask('ai_experiment','AI 학습 실험')" in src
