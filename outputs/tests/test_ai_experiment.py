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

    def fit(T, feats=None, y_col=None, win_col="net_pct", weight_fn=None):
        y_col = y_col or AIM.Y_COLS[AIM.TARGET]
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
    import ai_model as AIM
    monkeypatch.setattr(AIM, "TARGET", "month")      # 실험 당시(지금 AI = 같은 달 순위) 조건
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
    assert X._in_trading_hours(datetime(2026, 12, 8, 9, 10))          # 화요일 09:00 매수 무렵
    assert not X._in_trading_hours(datetime(2026, 12, 8, 10, 0)), "[§134] 낮 빈 시간엔 시작 가능(대시보드와 같게)"
    assert X._in_trading_hours(datetime(2026, 12, 8, 18, 0)), "18:30 신호 생성 전까지 막음"
    assert not X._in_trading_hours(datetime(2026, 12, 8, 19, 0))
    assert not X._in_trading_hours(datetime(2026, 12, 6, 10, 0))      # 토요일


def test_ai_model_fit_target():
    """[§107] 기본 목표 = 같은 날 순위(TARGET) — fit 이 y_col 을 비우면 TARGET 의 열."""
    import ai_model as AIM
    src = open(os.path.join(HERE, "ai_model.py"), encoding="utf-8").read()
    assert 'def fit(T, feats=None, y_col=None, win_col="net_pct", weight_fn=None):' in src
    assert "y_col = y_col or Y_COLS[TARGET]" in src
    assert "y, w = Tt[y_col].to_numpy(float), (weight_fn or _weights)(Tt)" in src
    assert AIM.TARGET == "day" and AIM.Y_COLS == {"day": "y_day", "month": "y_rank"}
    assert "|t{TARGET}|" in src, "목표가 바뀌면 워크포워드 캐시도 새로"


def test_load_tables_day_rank(monkeypatch, tmp_path):
    """학습표에 y_day(같은 전략·같은 날 순위, 후보 1개뿐인 날 0) — 실험의 add_day_rank 와 같은 값."""
    import ai_experiment as X
    import ai_model as AIM
    import strength_model as SM
    T = _T()
    for e in ("a", "b"):
        T[T["engine"] == e].drop(columns=["engine", "ym", "year", "y_rank"]).to_pickle(tmp_path / f"{e}.pkl")
    lone = pd.DataFrame({"code": ["000009"], "date": ["20300101"], "entry_date": ["20300101"], "exit_date": ["20300105"],
                         "net_pct": [5.0], "f1": [0.0]})
    pd.concat([pd.read_pickle(tmp_path / "a.pkl"), lone]).to_pickle(tmp_path / "a.pkl")
    monkeypatch.setattr(SM, "train_path", lambda e: str(tmp_path / f"{e}.pkl"))
    monkeypatch.setattr(AIM, "available_engines", lambda: ["a", "b"])
    L = AIM.load_tables(price=False)
    ref = X.add_day_rank(L.drop(columns=["y_day"]).copy())
    assert np.allclose(L["y_day"].to_numpy(), ref["y_day"].to_numpy())
    assert L.loc[L["date"] == "20300101", "y_day"].iloc[0] == 0.0


def test_specs_follow_target(monkeypatch, tmp_path):
    import ai_experiment as X
    import ai_model as AIM
    monkeypatch.setattr(X, "SWEEP_RECO", str(tmp_path / "none.json"))   # [§141] 실제 PC 의 탐색 결과(db/combo_exit_reco.json) 유무와 무관하게
    monkeypatch.setattr(AIM, "TARGET", "day")
    sp = X.specs()
    assert sp["recent"] == ("y_day", "net_pct", True, ()) and sp["live"][0] == "y_live_day" and sp["month"][0] == "y_rank"
    assert X.default_variants() == ["month", "recent", "live", "combo", "dayfeat", "daytgt", "stratmom", "daymom"], \
        "지금 목표(day)는 base 와 같아서 뺀다"
    assert sp["dayfeat"] == ("y_day", "net_pct", False, X.DAY_FEATS) and sp["daytgt"][0] == "y_yr"   # [§117]
    monkeypatch.setattr(AIM, "TARGET", "month")
    assert X.specs()["recent"][0] == "y_rank" and "day" in X.default_variants()


def test_backup_and_rollback(monkeypatch, tmp_path):
    """[§107] 학습 전 라이브 모델 보관 → 되돌리기(지금 모델도 먼저 보관)."""
    import json as _j
    import ai_model as AIM
    monkeypatch.setattr(AIM, "model_dir", lambda: str(tmp_path))
    monkeypatch.setattr(AIM, "_p", lambda n: str(tmp_path / n))
    monkeypatch.setattr(AIM, "BACKUP_KEEP", 2)

    def put(tag, trained):
        (tmp_path / "model.s0.json").write_text(tag)
        (tmp_path / "model.c0.json").write_text(tag + "c")
        (tmp_path / "meta.json").write_text(_j.dumps({"parts": ["model.s0.json"], "parts_cls": ["model.c0.json"],
                                                      "trained": trained, "target_label": tag}))
    assert AIM.backup_live() is None or True
    put("OLD", "t1")
    d = AIM.backup_live()
    assert open(os.path.join(d, "model.s0.json")).read() == "OLD" and os.path.exists(os.path.join(d, "meta.json"))
    put("NEW", "t2")
    bs = AIM.list_backups()
    assert bs[0]["trained"] == "t1"
    r = AIM.rollback()
    assert r["ok"] and r["restored"] == os.path.basename(d) and r["target"] == "OLD"
    assert (tmp_path / "model.s0.json").read_text() == "OLD" and (tmp_path / "model.c0.json").read_text() == "OLDc"
    assert _j.loads((tmp_path / "meta.json").read_text())["trained"] == "t1"
    names = [b["name"] for b in AIM.list_backups()]
    assert any(n.endswith("_before_rollback") for n in names), "되돌리기 전 모델(NEW)도 보관"
    assert not os.path.exists(tmp_path / "train.lock"), "잠금 해제"
    assert len(names) <= 2, "BACKUP_KEEP 개만"
    assert AIM.rollback("없는이름")["ok"] is False


def test_run_seed_period_options(monkeypatch, tmp_path):
    """[§107] 다른 씨앗·기간: 씨앗이 기본과 다르면 base 도 다시 학습, 비교 시작 해, 앞 해 표본 부족이면 건너뜀."""
    import ai_experiment as X
    import ai_model as AIM
    import live_config as LC
    import strategies.daily_loader as DL
    _stub_models(monkeypatch)
    calls = {"wf": 0}
    monkeypatch.setattr(AIM, "wf_model", lambda *a, **k: calls.__setitem__("wf", calls["wf"] + 1) or (None, {}))
    real_fit = AIM.fit
    monkeypatch.setattr(AIM, "fit", lambda T, **k: (None, "적음") if len(T) < 200 else real_fit(T, **k))
    monkeypatch.setattr(AIM, "model_dir", lambda: str(tmp_path))
    monkeypatch.setattr(AIM, "_p", lambda n: str(tmp_path / n))
    monkeypatch.setattr(AIM, "load_tables", lambda daily=None, **k: _T())
    monkeypatch.setattr(DL, "load_macro_daily", lambda: pd.DataFrame({"code": [5930], "date": [20240102]}))
    monkeypatch.setattr(LC, "ALL_ACCOUNTS", [])
    monkeypatch.setattr(AIM, "SEEDS", (42, 43, 44))
    res = X.run(["month"], log=lambda *a: None, seed_base=100, year_from=2019, recent_months=12)
    assert res["ok"] and res["seeds"] == [100, 101, 102] and calls["wf"] == 0, "씨앗이 다르면 캐시(wf) 대신 다시 학습"
    assert res["years"][0] == 2020, "2019 는 그 전 학습 표본이 없어 건너뜀"
    assert res["recent_months"] == 12 and res["names"]["base"].startswith("지금 AI(")
    assert len([f for f in os.listdir(tmp_path) if f.startswith("experiment_")]) == 1, "기록 파일도 남김"


def test_dashboard_task_button():
    import integrated_dashboard_server as D
    assert D._RUN_TASKS["ai_experiment"][-1].endswith("ai_experiment.py")
    assert "ai_experiment" in D._HEAVY_TASKS and "ai_experiment" in D._AI_GROUP, "장중 차단 + AI 학습과 동시 실행 금지"
    src = open(os.path.join(HERE, "integrated_dashboard_server.py"), encoding="utf-8").read()
    assert "runTask('ai_experiment','AI 학습 실험')" in src
    alt = D._RUN_TASKS["ai_experiment_alt"]
    assert alt[1].endswith("ai_experiment.py") and alt[2:] == ["--seed-base", "100", "--from", "2019", "--recent-months", "12"]
    assert "ai_experiment_alt" in D._HEAVY_TASKS and "ai_experiment_alt" in D._AI_GROUP
    assert "runTask('ai_experiment_alt'" in src


# ── [§117 2026-12-10] 날 단위 변형 · ③ 칸 시뮬 ─────────────────────────────────────

def test_add_day_feats():
    import ai_experiment as X
    T = pd.DataFrame({"engine": ["a", "a", "a", "b"], "date": ["d1", "d1", "d2", "d1"], "year": ["2021"] * 4,
                      "net_pct": [1.0, 3.0, 2.0, -1.0]})
    X.add_day_feats(T)
    assert np.allclose(T["n_sig_eng_l"], np.log1p([2, 2, 1, 1]))
    assert np.allclose(T["n_sig_all_l"], np.log1p([3, 3, 1, 3])), "그날 전 전략 신호 수"
    assert T.loc[1, "y_yr"] > T.loc[2, "y_yr"] > T.loc[0, "y_yr"], "같은 해 안 순위(날이 달라도 비교)"


def test_wf_passes_day_feats_to_fit(monkeypatch):
    import ai_experiment as X
    import ai_model as AIM
    _stub_models(monkeypatch)
    seen = {}
    real = AIM.fit

    def fit(T, feats=None, y_col=None, win_col="net_pct", weight_fn=None):
        seen.setdefault(y_col, feats)
        return real(T, feats=feats, y_col=y_col, win_col=win_col, weight_fn=weight_fn)
    monkeypatch.setattr(AIM, "fit", fit)
    monkeypatch.setattr(AIM, "feature_list", lambda: ["f1"])
    T = X.add_day_feats(X.add_day_rank(_T()))
    X.add_live(T, {})
    X.wf_scores(T, [2021], ["daytgt"], log=lambda *a: None)
    assert seen["y_yr"] == ["f1", "n_sig_eng_l", "n_sig_all_l"]


def test_slot_eval_rewards_good_scores():
    """점수가 수익을 맞히는 열이 칸 시뮬에서 이겨야 하고, 판정도 그쪽을 고른다."""
    import ai_experiment as X
    rng = np.random.default_rng(0)
    rows = []
    for e in ("a", "b"):
        for Y in (2021, 2022, 2023):
            for k in range(120):
                d = 20000000 + Y * 10000 + 100 + k * 2
                for j in range(4):
                    net = rng.normal(0, 5)
                    rows.append({"engine": e, "Y": Y, "date": str(d), "entry_date": str(d), "exit_date": str(d + 5),
                                 "code": f"{e}{j}{k % 7}", "net_pct": net, "is_live": e == "a",
                                 "base": rng.uniform(0, 10), "good": 5 + net / 2})
    P = pd.DataFrame(rows)
    SL = X.slot_eval(P, ["base", "good"])
    assert set(SL) == {"all", "base", "good"}
    assert SL["good"]["cagr"] > SL["base"]["cagr"] and SL["good"]["cagr_live"] is not None
    assert set(SL["good"]["years"]) == {2021, 2022, 2023}
    rows_, best = X.verdict_slots(SL, ["base", "good"])
    assert best == "good" and rows_[0]["years_won"] == "3/3"


# ── [§123 2026-12-11] 전략 컨디션 피처 ─────────────────────────────────────────────

def test_strat_feats_no_lookahead_and_window():
    """신호일 이전에 '끝난' 매매만 — 같은 날 끝난 것·미래 것은 안 본다. 90일 창 밖은 뺀다."""
    import ai_experiment as X
    rows = []
    # 엔진 a: 2021-01-04~ 매일 신호, 5일 뒤 청산, 수익 = +1(1월) / −1(2월 이후)
    for i, d in enumerate(pd.bdate_range("2021-01-04", periods=120)):
        x = d + pd.Timedelta(days=5)
        rows.append({"engine": "a", "date": d.strftime("%Y%m%d"), "exit_date": x.strftime("%Y%m%d"),
                     "net_pct": 1.0 if d.month == 1 else -1.0})
    rows.append({"engine": "b", "date": "20210301", "exit_date": "20210305", "net_pct": 50.0})   # 다른 전략은 안 섞임
    T = X.add_strat_feats(pd.DataFrame(rows))
    a = T[T.engine == "a"].reset_index(drop=True)
    assert np.isnan(a.loc[0, "sm_ret90"]), "처음엔 끝난 매매가 없어 비움"
    j = a.index[a.date == "20210201"][0]
    assert a.loc[j, "sm_ret90"] == 1.0 and a.loc[j, "sm_win90"] == 1.0, "2/1 엔 1월 청산분(+1)만"
    k = a.index[a.date == "20210601"][0]
    assert a.loc[k, "sm_ret90"] == -1.0, "6/1 의 90일 창엔 2월 이후(−1)만 — 1월은 창 밖"
    assert -1.0 < a.loc[k, "sm_ret180"] < 0, "180일 창엔 1월(+1)도 일부"
    assert not np.isnan(a.loc[k, "sm_day90"]) and a.loc[k, "sm_n90_l"] > 0
    # 같은 날 청산은 안 봄: 2021-01-11 신호 시점에 끝난 건 1/4~1/5 신호(1/9·1/10 청산)뿐 → 5건 미만이라 비움
    m = a.index[a.date == "20210111"][0]
    assert np.isnan(a.loc[m, "sm_ret90"])
    assert np.isnan(T[T.engine == "b"]["sm_ret90"]).all()


def test_specs_strat_variants():
    import ai_experiment as X
    sp = X.specs("day")
    assert sp["stratmom"][3] == X.SM_FEATS and sp["daymom"][3] == X.DAY_FEATS + X.SM_FEATS
    src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "integrated_dashboard_server.py"),
               encoding="utf-8").read()
    assert '"--variants", "dayfeat,daytgt,stratmom,daymom"' in src


def test_sweep_variant_uses_combo_reco(monkeypatch, tmp_path):
    """[§137] 'sweep' = 합친 계좌 촘촘 탐색이 고른 규칙으로 정답을 다시 매긴 변형 — 탐색 결과가 있을 때만 기본 실행에 든다."""
    import json as _json
    import ai_experiment as X
    import ai_model as AIM
    import live_config as LC
    import strategies.daily_loader as DL
    p = tmp_path / "combo_exit_reco.json"
    monkeypatch.setattr(X, "SWEEP_RECO", str(p))
    monkeypatch.setattr(AIM, "TARGET", "day")
    assert "sweep" not in X.default_variants() and X.sweep_rules() == {}
    p.write_text(_json.dumps({"rules": {"gc_for3d": {"holding": 12, "stop": -8.0, "take": None, "status": "권장"},
                                        "bad": {"holding": None}}}), encoding="utf-8")
    assert X.sweep_rules() == {"gc_for3d": {"holding": 12, "stop": -8.0, "take": None, "account": "sweep"}}
    assert X.default_variants()[-1] == "sweep" and X.specs()["sweep"] == ("y_sweep_day", "net_sweep", False, ())
    seen = {}
    _stub_models(monkeypatch)
    monkeypatch.setattr(AIM, "model_dir", lambda: str(tmp_path))
    monkeypatch.setattr(AIM, "_p", lambda n: str(tmp_path / n))
    monkeypatch.setattr(AIM, "load_tables", lambda daily=None, **k: _T())
    monkeypatch.setattr(DL, "load_macro_daily", lambda: pd.DataFrame({"code": [5930], "date": [20240102]}))
    monkeypatch.setattr(LC, "ALL_ACCOUNTS", [])
    monkeypatch.setattr(AIM, "VALIDATE_FROM", 2021)
    monkeypatch.setattr(X, "live_labels", lambda daily, rules, log=None: seen.setdefault("rules", []).append(rules) or {})
    res = X.run(["sweep"], log=lambda *a: None)
    assert res["ok"] and res["names"]["sweep"] == "탐색 추천 규칙 정답"
    assert any(r.get("gc_for3d", {}).get("holding") == 12 for r in seen["rules"]), "탐색이 고른 규칙으로 정답을 다시 매김"
