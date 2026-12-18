# -*- coding: utf-8 -*-
"""
ai_experiment.py — 개선 AI 를 더 잘 가르칠 방법을 **한 번 실행으로** 나란히 비교한다. (2026-12-08)

무엇을 비교하나 (모두 같은 워크포워드: 해 Y 신호는 Y 1월 1일 전에 청산 끝난 매매로만 학습 → 미래 정보 없음)
  base   지금 개선 AI(같은 전략·같은 **달** 안 수익 순위 + 이익 확률, 전략마다 표본 가중 같게) — 저장된 워크포워드 캐시 사용
  v2     강도 v2(전략별 선형)
  ens    base 와 v2 점수 평균
  day    목표를 같은 전략·같은 **날** 안 순위로 — 점검(최대 3종목·그날 점수 높은 순)과 같은 쓰임새
  recent 최근 해에 더 큰 가중(반감기 HALF_LIFE 년) — 2018년 시장보다 지금 시장에 맞추기
  live   정답(수익률)을 **실제 계좌 규칙**(전략별 보유일 + 손절·익절, 종가 판정 → 다음날 시가)으로 다시 매김 —
         모의·본계좌에서 쓰는 전략만(그 밖의 전략은 원래 정답). 학습표 정답은 '기본 보유일·손절 없음'이라 실제와 다르다.
  combo  day + recent + live 를 함께
  [§117 2026-12-10] 날 단위 — 2~3칸 계좌는 '같은 날 누구'보다 '오늘 살 날인가'가 성적을 정한다(분석 기록 2026-12-10):
  dayfeat  지금 목표 + 날 단위 피처(그날 그 전략 신호 수·그날 전 전략 신호 수, log1p)
  daytgt   목표를 '같은 전략·같은 **해** 안 순위'로(날마다 다른 수익 수준을 배우게) + 날 단위 피처
  [§123 2026-12-11] 전략 컨디션 — 그 전략이 요즘 먹히는 시기인가(신호일 **이전에 끝난** 매매만으로 계산, 미래 안 봄):
  stratmom 지금 목표 + 전략 최근 성적 피처(최근 90·180일 청산 매매 평균 수익·승률·날 단위 평균·건수)
  daymom   지금 목표 + 날 단위 피처 + 전략 최근 성적 피처
  [§137 2026-12-18] sweep  정답을 **합친 계좌 촘촘 탐색이 고른 규칙**(db/combo_exit_reco.json — 전략별 보유일·손절·익절)으로
           다시 매김. live 와 같은 방식, 규칙만 '지금 설정' 대신 '탐색 추천'. 탐색 결과가 없으면 기본 실행에서 빠진다.
평가(세 가지)
  ① 같은 날 상위 2개 효과(%p) — 모든 전략, 원래 정답(엔진 기본 청산). 전체 · 해마다 · 최근 6개월
  ② 같은 날 상위 2개 효과 — **실제 계좌 전략만, 실제 규칙 정답**(라이브에서 실제로 벌 돈에 가장 가까움)
  ③ [§117] **칸 시뮬** — 전략마다 따로, 점수 5 이상(그 전략 학습기간 중간 이상)만 점수순 3칸으로 해마다 굴린 수익
     (전략 평균 연복리 · 해평균 MDD · 해마다 이김). '전부'(점수 무시, 모든 신호)도 기준선으로 같이 보인다.
     실제 계좌에 가장 가까운 잣대 — 같은 날 순위(①②)가 좋아도 ③이 나쁘면 계좌는 못 번다.
판정: base 보다 ①전체 · ①최근 · ②전체가 모두 낫고 해마다 4/6 이상 이기면 '추천'. 아니면 '지금 유지'.
      ③은 따로 판정(연복리가 base 보다 높고 해마다 4/6 이상) — 둘 다 보고 사용자가 정한다.
  → 추천이 나와도 자동으로 바꾸지 않는다(사용자 확인 뒤 ai_model 에 반영).

실행(평일 18:45 뒤·주말 · 약 1~2시간, 대부분 XGBoost 학습):  python ai_experiment.py
  --variants day,live   일부만     --seeds 1   씨앗 1개(빠르게, base 도 같은 조건으로 다시 학습)
결과: db/ai_model/experiment.json(+ experiment_{시각}.json 기록) + 텔레그램 요약 + 화면 표.

[§107 2026-12-08] 위 결과로 ai_model 목표를 '같은 날 순위'로 바꿈 → 이제 base(지금 AI) = 같은 날 순위,
  month = 예전(같은 달 순위), recent·live 는 같은 날 순위 위에 얹어 시험. 기본 실행은 base 와 같은 변형을 뺀다.
  재확인: python ai_experiment.py --seed-base 100 --from 2019 --recent-months 12   (대시보드 [실험 재확인])
"""
import argparse
import json
import os
import sys
import time
from datetime import datetime

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

VARIANTS = ("month", "day", "recent", "live", "combo", "dayfeat", "daytgt", "stratmom", "daymom", "sweep")   # 기본 실행은 이 중 '지금 목표(ai_model.TARGET)와 같은 것'을 뺀다
DAY_FEATS = ("n_sig_eng_l", "n_sig_all_l")   # [§117] 날 단위 피처(라이브에서도 그날 신호 목록으로 바로 셀 수 있는 것만)
SM_FEATS = ("sm_ret90", "sm_win90", "sm_day90", "sm_ret180", "sm_n90_l")   # [§123] 전략 최근 성적(신호일 이전 청산분만)
SM_MIN_N = 5                    # [§123] 창 안 청산 매매가 이보다 적으면 비움(NaN — 모델이 '모름'으로 다룸)
SLOT_N = 3                      # [§117] ③ 칸 시뮬 칸 수(점검 기본 3종목과 같게)
SLOT_CUT = 5.0                  # [§117] ③ 칸 시뮬 매수 기준 — 점수 5 = 그 전략 학습기간 점수의 중간(점수 척도가 같아 공정)
SEED_BASE = 42
HALF_LIFE = 2.0                 # 년 — 최근 가중의 반감기
LIVE_EXIT_MODE = "close"        # 손절·익절: 종가 판정 → 다음날 시가(KIS 모의매매 손절과 같은 보수적 규칙)
# [§134] 시작 허용 시간은 market_calendar.heavy_start_blocked(대시보드와 같은 규칙 — 거래일 09:30~15:00·16:30~18:00·18:45 뒤)


def _log(*a):
    print(f"[{datetime.now():%H:%M:%S}]", *a, flush=True)


# ── 학습 정답 변형 ──────────────────────────────────────────────────────────────

def add_day_rank(T):
    """같은 전략·같은 신호일 안 순위(백분위 − 0.5). 후보 1개뿐인 날은 0(정보 없음)."""
    r = T.groupby(["engine", "date"])["net_pct"].rank(pct=True) - 0.5
    n = T.groupby(["engine", "date"])["net_pct"].transform("size")
    T["y_day"] = np.where(n >= 2, r, 0.0)
    return T


def add_day_feats(T):
    """[§117] 날 단위 피처·목표. n_sig_eng = 그날 그 전략 신호 수, n_sig_all = 그날 학습표 전체(모든 전략) 신호 수
    — 시장이 크게 빠진 날 신호가 몰리고 그 뒤 반등이 커서 '신호 평균'을 끌어올리는 효과(분석 기록 2026-12-10)를 배우게.
    y_yr = 같은 전략·같은 해 안 순위(백분위 − 0.5) — 같은 날 순위(y_day)와 달리 '날마다 다른 수익 수준'을 남긴다."""
    ne = T.groupby(["engine", "date"])["net_pct"].transform("size")
    na = T.groupby("date")["net_pct"].transform("size")
    T["n_sig_eng_l"] = np.log1p(ne.to_numpy(float))
    T["n_sig_all_l"] = np.log1p(na.to_numpy(float))
    T["y_yr"] = T.groupby(["engine", "year"])["net_pct"].rank(pct=True) - 0.5
    return T


def _win_stats(q, ex, val, w, min_n=SM_MIN_N):
    """신호일 q(정수 일) 마다 [q−w, q) 안에 '끝난' 항목(ex = 끝난 날)의 val 평균·건수. 같은 날 끝난 것은 안 본다(보수적)."""
    o = np.argsort(ex, kind="stable")
    ex_s, v_s = ex[o], val[o]
    cs = np.concatenate([[0.0], np.cumsum(v_s)])
    hi = np.searchsorted(ex_s, q, side="left")
    lo = np.searchsorted(ex_s, q - w, side="left")
    n = hi - lo
    with np.errstate(invalid="ignore", divide="ignore"):
        m = (cs[hi] - cs[lo]) / n
    return np.where(n >= min_n, m, np.nan), n


def add_strat_feats(T):
    """[§123] 전략 컨디션 피처 — 각 신호에 '그 전략의, 신호일 이전에 청산이 끝난 매매'만으로:
    sm_ret90/180 = 최근 90/180일 평균 수익(%), sm_win90 = 승률, sm_day90 = 날 단위 평균(그날 신호 평균의 평균 —
    그날 신호가 전부 끝난 날 기준), sm_n90_l = log1p(건수). 실매매에서도 그날 바로 계산할 수 있는 값만 쓴다."""
    def _days(col):
        return pd.to_datetime(T[col].astype(str).str[:8], format="%Y%m%d", errors="coerce").values.astype("datetime64[D]").astype("int64")
    q_all, x_all = _days("date"), _days("exit_date")
    net_all = T["net_pct"].to_numpy(float)
    out = {k: np.full(len(T), np.nan) for k in SM_FEATS}
    for _e, idx in T.groupby("engine").indices.items():
        idx = np.asarray(idx)
        q, x, v = q_all[idx], x_all[idx], net_all[idx]
        ok = ~np.isnan(v) & (x > -10**8)
        xe, ve = x[ok], v[ok]
        if len(xe) == 0:
            continue
        r90, n90 = _win_stats(q, xe, ve, 90)
        out["sm_ret90"][idx] = r90
        out["sm_win90"][idx] = _win_stats(q, xe, (ve > 0).astype(float), 90)[0]
        out["sm_ret180"][idx] = _win_stats(q, xe, ve, 180)[0]
        out["sm_n90_l"][idx] = np.log1p(n90)
        g = pd.DataFrame({"d": q[ok], "x": xe, "v": ve}).groupby("d").agg(x=("x", "max"), v=("v", "mean"))
        out["sm_day90"][idx] = _win_stats(q, g["x"].to_numpy(), g["v"].to_numpy(float), 90, min_n=3)[0]
    for k, v in out.items():
        T[k] = v
    return T


def recency_weight_fn(half_life=HALF_LIFE):
    """전략마다 표본 가중 같게(지금 방식) × 최근 해일수록 크게 — 2^(−(마지막 해 − 그 해)/반감기)."""
    import ai_model as AIM

    def fn(D):
        w = AIM._weights(D)
        yr = pd.to_numeric(D["year"], errors="coerce").to_numpy(float)
        decay = np.power(2.0, -(np.nanmax(yr) - yr) / float(half_life))
        w = w * np.nan_to_num(decay, nan=1.0)
        return w / w.mean()
    return fn


def live_rules(cfg=None):
    """{엔진: {"holding": 일, "stop": %, "take": %}} — 모의·본계좌가 쓰는 전략. 여러 계좌가 쓰면 처음 계좌(키움 → KIS → 본계좌)."""
    import live_config as LC
    cfg = cfg or LC.load()
    out = {}
    for a in LC.ALL_ACCOUNTS:
        try:
            v = LC.account(a, cfg)
        except Exception:
            continue
        for ln, eng in v["engine"].items():
            if eng in out:
                continue
            st, tk = v["stop"].get(ln), v["take"].get(ln)
            out[eng] = {"holding": int(v["holding"].get(ln) or 0) or None,
                        "stop": round(st * 100, 2) if st is not None else None,
                        "take": round(tk * 100, 2) if tk is not None else None, "account": a}
    return out


SWEEP_RECO = os.path.join(HERE, "db", "combo_exit_reco.json")


def sweep_rules(path=None):
    """[§137] 합친 계좌 촘촘 탐색이 고른 규칙 → {엔진: {holding, stop, take}} ('권장'이든 '지금 유지'든 그 탐색의 최고 후보). 없으면 {}."""
    try:
        with open(path or SWEEP_RECO, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return {}
    out = {}
    for eng, r in (d.get("rules") or {}).items():
        if r.get("holding"):
            out[eng] = {"holding": int(r["holding"]), "stop": r.get("stop"), "take": r.get("take"), "account": "sweep"}
    return out


def live_labels(daily, rules, log=_log):
    """엔진마다 실제 계좌 규칙으로 다시 백테스트 → {(엔진, code, entry_date): 실제 규칙 수익률(net%)}."""
    import copy
    import period_backtest as P
    import strategy_engine as SE
    smap = {s.name: s for s in SE.ALL_STRATEGIES}
    out = {}
    for eng, r in rules.items():
        if eng not in smap:
            continue
        t0 = time.time()
        s = copy.copy(smap[eng])
        if r.get("holding") and hasattr(s, "holding_days"):
            s.holding_days = int(r["holding"])
        try:
            trs = s.backtest(daily.copy(), SE.DEFAULT_COSTS) or []
            if r.get("stop") is not None or r.get("take") is not None:
                trs = P.apply_exits(trs, P.build_panel(daily, {str(t.code) for t in trs}), r.get("stop"), r.get("take"),
                                    LIVE_EXIT_MODE)
        except Exception as e:
            log(f"  [live] {eng} 실패 — 원래 정답 사용: {type(e).__name__}: {str(e)[:80]}")
            continue
        for t in trs:
            out[(eng, str(t.code).zfill(6), str(t.entry_date))] = float(t.net_pct)
        log(f"  [live] {eng}: 보유 {r.get('holding')}일 · 손절 {r.get('stop')} · 익절 {r.get('take')} → {len(trs):,}건 "
            f"({time.time() - t0:.0f}s)")
    return out


def add_live(T, lab, p="live"):
    """T 에 net_{p}(규칙 정답, 없으면 원래 정답)·y_{p}(같은 달 순위)·y_{p}_day(같은 날 순위)·is_{p} 열. [§137] p='sweep' 도 같은 방식."""
    key = list(zip(T["engine"], T["code"].astype(str).str.zfill(6), T["entry_date"].astype(str)))
    v = np.array([lab.get(k, np.nan) for k in key], dtype=float)
    T[f"is_{p}"] = ~np.isnan(v)
    T[f"net_{p}"] = np.where(T[f"is_{p}"], v, T["net_pct"].to_numpy(float))
    T[f"y_{p}"] = T.groupby(["engine", "ym"])[f"net_{p}"].rank(pct=True) - 0.5
    r = T.groupby(["engine", "date"])[f"net_{p}"].rank(pct=True) - 0.5
    n = T.groupby(["engine", "date"])[f"net_{p}"].transform("size")
    T[f"y_{p}_day"] = np.where(n >= 2, r, 0.0)
    return T


def specs(target=None):
    """변형 → (회귀 목표 열, 분류 '이익' 열, 최근 가중, 더할 피처). [§107] recent·live 는 '지금 목표' 위에 얹어 시험한다
    (목표를 같은 날 순위로 바꾼 뒤엔 recent = 같은 날 순위 + 최근 가중). month·day 는 목표 자체 비교.
    [§117] dayfeat·daytgt 는 날 단위 피처(DAY_FEATS)를 더한다."""
    import ai_model as AIM
    t = target or AIM.TARGET
    return {"month": ("y_rank", "net_pct", False, ()),
            "day": ("y_day", "net_pct", False, ()),
            "recent": (AIM.Y_COLS[t], "net_pct", True, ()),
            "live": ("y_live_day" if t == "day" else "y_live", "net_live", False, ()),
            "combo": ("y_live_day", "net_live", True, ()),
            "dayfeat": (AIM.Y_COLS[t], "net_pct", False, DAY_FEATS),
            "daytgt": ("y_yr", "net_pct", False, DAY_FEATS),
            "stratmom": (AIM.Y_COLS[t], "net_pct", False, SM_FEATS),
            "daymom": (AIM.Y_COLS[t], "net_pct", False, DAY_FEATS + SM_FEATS),
            "sweep": ("y_sweep_day" if t == "day" else "y_sweep", "net_sweep", False, ())}


def default_variants():
    import ai_model as AIM
    return [v for v in VARIANTS if v != AIM.TARGET and (v != "sweep" or sweep_rules())]   # [§137] 탐색 결과 있을 때만


SPECS = {k: None for k in VARIANTS}       # 이름 확인용(내용은 specs())


# ── 워크포워드 점수 ──────────────────────────────────────────────────────────────

def wf_scores(T, years, variants, log=_log, retrain_base=False):
    """해마다 학습 → 그 해 매매 점수. 반환: 해마다 표(engine·date·Y·net_pct·net_live·is_live·base·v2·ens·변형…)."""
    import ai_model as AIM
    import strength_model as SM
    sig = AIM._signature(T)
    parts = []
    for Y in years:
        te = T[T["year"] == str(Y)]
        if te.empty:
            continue
        tr = T[T["exit_date"] < f"{Y}0101"]
        out = te[["engine", "date", "net_pct", "net_live", "is_live", "code", "entry_date", "exit_date"]].copy()
        out["Y"] = Y
        t0 = time.time()
        if retrain_base:
            m, meta = AIM.fit(tr)
        else:
            m, meta = AIM.wf_model(T, Y, sig, log)
        if m is None:                       # 그 해 이전 학습 표본 부족(앞쪽 해) — 비교에서 뺀다
            log(f"  {Y}: 건너뜀 — {meta.get('why') if isinstance(meta, dict) else meta}")
            continue
        out["base"] = AIM.score_frame(te, m, meta)
        out["v2"] = np.nan
        for e in te["engine"].unique():
            mm = SM.fit(tr[tr["engine"] == e])
            if mm:
                mk = (te["engine"] == e).to_numpy()
                out.loc[mk, "v2"] = SM.score_frame(te[mk], mm)
        out["ens"] = out[["base", "v2"]].mean(axis=1, skipna=True)
        SP = specs()
        for v in variants:
            yc, wc, rec, extra = SP[v]
            mv, metav = AIM.fit(tr, feats=(AIM.feature_list() + list(extra)) if extra else None,
                                y_col=yc, win_col=wc, weight_fn=recency_weight_fn() if rec else None)
            out[v] = AIM.score_frame(te, mv, metav) if mv is not None else np.nan
        parts.append(out)
        log(f"  {Y}: 학습 {len(tr):,} / 채점 {len(te):,} ({time.time() - t0:.0f}s)")
    return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()


# ── 요약·판정 ─────────────────────────────────────────────────────────────────

def _summ(D, cols, recent_from=None):
    """_lift_rows 결과(전략·날짜 묶음) → {열: 전체(전략 평균의 평균)}, {열: {해: 값}}, 최근."""
    if D.empty:
        return {}, {}, {}
    eng = D.groupby("engine")[cols].mean()
    yr = D.groupby(["Y", "engine"])[cols].mean().groupby("Y").mean()
    r2 = lambda v: None if v != v else round(float(v), 3)   # noqa: E731
    overall = {c: r2(eng[c].mean()) for c in cols}
    years = {c: {int(y): r2(yr.loc[y, c]) for y in yr.index} for c in cols}
    recent = {}
    if recent_from:
        R = D[D["date"].astype(str).str[:8] >= recent_from]
        if len(R):
            re_ = R.groupby("engine")[cols].mean()
            recent = {c: r2(re_[c].mean()) for c in cols}
            recent["_n_cells"] = int(len(R))
    return overall, years, recent


def summarize(P, cols, months=6):    # months: '최근' 구간 길이(데이터 끝에서)
    import ai_model as AIM
    dmax = str(P["date"].astype(str).max())[:8]
    rfrom = (pd.Timestamp(dmax) - pd.DateOffset(months=months)).strftime("%Y%m%d")
    D1 = AIM._lift_rows(P[["engine", "date", "Y", "net_pct"] + cols], cols)
    o1, y1, r1 = _summ(D1, cols, rfrom)
    L = P[P["is_live"]].copy()
    L["net_pct"] = L["net_live"]
    D2 = AIM._lift_rows(L[["engine", "date", "Y", "net_pct"] + cols], cols) if len(L) else pd.DataFrame()
    o2, y2, r2_ = _summ(D2, cols, rfrom)
    return {"recent_from": rfrom, "to": dmax, "all": {"overall": o1, "years": y1, "recent": r1, "n_cells": int(len(D1))},
            "live": {"overall": o2, "years": y2, "recent": r2_, "n_cells": int(len(D2)),
                     "engines": sorted(P.loc[P["is_live"], "engine"].unique().tolist())}}


def _cagr(rs):
    v = float(np.prod([1 + r / 100 for r in rs])) if rs else 1.0
    return ((v ** (1 / len(rs))) - 1) * 100 if rs else 0.0


def slot_eval(P, cols, slots=SLOT_N, cut=SLOT_CUT):
    """[§117] ③ 칸 시뮬 — 전략·해마다 '점수 ≥ cut' 후보를 점수순 slots 칸으로(setting_sweep.year_sim 규칙: 남은 현금/남은 칸,
    보유 종목 재매수 금지, 엔진 기본 청산). '전부' = 점수 무시 모든 신호(기준선). 반환: 열마다 전략 평균 연복리·MDD·해별 평균."""
    import setting_sweep as SW
    if P.empty:
        return {}
    base = pd.DataFrame({"entry_date": pd.to_numeric(P["entry_date"], errors="coerce").fillna(0).astype(np.int64),
                         "exit_date": pd.to_numeric(P["exit_date"], errors="coerce").fillna(0).astype(np.int64),
                         "code": P["code"].astype(str), "net": P["net_pct"].astype(float),
                         "engine": P["engine"].to_numpy(), "Y": P["Y"].to_numpy(), "is_live": P["is_live"].to_numpy()})
    years = sorted(base["Y"].unique().tolist())
    out = {}
    for c in ["all"] + list(cols):
        sc = np.full(len(P), 5.0) if c == "all" else P[c].to_numpy(float)
        D = base.assign(score=sc)
        D = D[~np.isnan(sc) & (sc >= cut)] if c != "all" else D
        per_eng, yr_rows, mdds, live_c = {}, {y: [] for y in years}, [], []
        for e in base["engine"].unique():
            De = D[D["engine"] == e]
            rs = []
            for y in years:
                g = De[De["Y"] == y]
                r, m, _n = SW.year_sim(g, slots=slots) if len(g) else (0.0, 0.0, 0)
                rs.append(r)
                yr_rows[y].append(r)
                mdds.append(m)
            per_eng[e] = _cagr(rs)
            if bool(base.loc[base["engine"] == e, "is_live"].any()):
                live_c.append(per_eng[e])
        out[c] = {"cagr": round(float(np.mean(list(per_eng.values()))), 2),
                  "cagr_live": round(float(np.mean(live_c)), 2) if live_c else None,
                  "mdd": round(float(np.mean(mdds)), 1),
                  "years": {int(y): round(float(np.mean(v)), 2) for y, v in yr_rows.items()},
                  "pos_share": round(float(np.mean([v > 0 for v in per_eng.values()])) * 100, 0)}
    return out


def verdict_slots(SL, cols, base="base"):
    """③ 판정 — base 보다 전략 평균 연복리가 높고 해마다 4/6 이상 이기면 추천."""
    rows, best = [], None
    if not SL or base not in SL:
        return rows, None
    b = SL[base]
    for c in cols:
        if c == base or c not in SL:
            continue
        yrs = SL[c]["years"]
        win = sum(1 for y, v in yrs.items() if v > b["years"].get(y, 0))
        tot = len(yrs)
        d = SL[c]["cagr"] - b["cagr"]
        ok = d > 0 and tot and win / tot >= 4 / 6
        rows.append({"variant": c, "d_cagr": round(d, 2), "years_won": f"{win}/{tot}", "recommend": bool(ok)})
        if ok and (best is None or d > best["d_cagr"]):
            best = rows[-1]
    return rows, (best["variant"] if best else None)


def verdict(S, cols, base="base"):
    """변형마다 base 대비 — ①전체·①최근·②전체 모두 낫고 해마다 4/6 이상 이기면 추천."""
    A, L = S["all"], S["live"]
    rows, best = [], None
    for c in cols:
        if c == base:
            continue
        yrs = A["years"].get(c, {})
        win = sum(1 for y, v in yrs.items() if v is not None and A["years"][base].get(y) is not None
                  and v > A["years"][base][y])
        tot = sum(1 for y in yrs if A["years"][base].get(y) is not None)
        d_all = (A["overall"].get(c) or 0) - (A["overall"].get(base) or 0)
        d_rec = (A["recent"].get(c) or 0) - (A["recent"].get(base) or 0) if A["recent"] else 0
        d_live = (L["overall"].get(c) or 0) - (L["overall"].get(base) or 0) if L["overall"] else 0
        ok = d_all > 0 and d_rec > 0 and d_live > 0 and tot and win / tot >= 4 / 6
        rows.append({"variant": c, "d_all": round(d_all, 3), "d_recent": round(d_rec, 3), "d_live": round(d_live, 3),
                     "years_won": f"{win}/{tot}", "recommend": bool(ok)})
        if ok and (best is None or d_live > best["d_live"]):
            best = rows[-1]
    return rows, (best["variant"] if best else None)


NAME = {"base": "지금 AI", "v2": "강도 v2", "ens": "v2+AI 평균", "day": "같은 날 순위", "recent": "최근 가중",
        "live": "실제 규칙 정답", "combo": "날+최근+실제", "month": "같은 달 순위(예전)",
        "dayfeat": "날 단위 피처", "daytgt": "날 단위 목표", "stratmom": "전략 컨디션", "daymom": "날 단위+컨디션",
        "sweep": "탐색 추천 규칙 정답",
        "all": "전부(점수 무시)"}


def _in_trading_hours(now=None):
    import market_calendar as MC
    return MC.heavy_start_blocked(now)


def run(variants=None, seeds=None, log=_log, seed_base=SEED_BASE, year_from=None, recent_months=6):
    """[§107] seed_base·seeds: 씨앗을 바꿔 운인지 확인(기본과 다르면 base 도 같은 씨앗으로 다시 학습) /
    year_from: 비교 시작 해(기본 VALIDATE_FROM — 더 앞 해는 학습 표본이 적다) / recent_months: '최근' 구간 길이."""
    import ai_model as AIM
    variants = list(variants or default_variants())
    seed_base = int(seed_base or SEED_BASE)
    custom_seeds = bool(seeds) or seed_base != SEED_BASE
    if custom_seeds:
        AIM.SEEDS = tuple(range(seed_base, seed_base + int(seeds or len(AIM.SEEDS))))
    t0 = time.time()
    if not AIM._acquire():
        return {"ok": False, "why": "다른 AI 학습이 진행 중 — 끝난 뒤 다시"}
    try:
        from strategies.daily_loader import load_macro_daily
        log("[1] 일봉·학습표 읽기(가격 피처 포함)…")
        daily = load_macro_daily()
        daily["date"] = daily["date"].astype(str)
        daily["code"] = daily["code"].astype(str).str.zfill(6)
        T = AIM.load_tables(daily=daily)
        if T.empty:
            return {"ok": False, "why": "학습표 없음(db/strength_v2/*_train.pkl)"}
        log(f"    학습표 {len(T):,}건 · {T['engine'].nunique()}전략")
        add_day_rank(T)
        add_day_feats(T)                   # [§117]
        add_strat_feats(T)                 # [§123]
        rules = live_rules()               # ② 평가(실제 계좌 전략·실제 규칙)에 늘 필요 — live·combo 를 빼도 만든다
        log(f"[2] 실제 계좌 규칙 정답 — {len(rules)}전략")
        lab = live_labels(daily, rules, log=log)
        add_live(T, lab)
        log(f"    실제 규칙으로 다시 매긴 매매 {int(T['is_live'].sum()):,}건")
        if "sweep" in variants:            # [§137] 합친 계좌 촘촘 탐색이 고른 규칙 정답
            srules = sweep_rules()
            log(f"[2b] 탐색 추천 규칙 정답 — {len(srules)}전략 " + ", ".join(
                f"{e} {r['holding']}일/{r['stop']}/{r['take']}" for e, r in srules.items()))
            add_live(T, live_labels(daily, srules, log=log) if srules else {}, p="sweep")
        del daily
        import gc
        gc.collect()
        years = [y for y in range(int(year_from or AIM.VALIDATE_FROM), int(T["year"].max()) + 1)]
        log(f"[3] 워크포워드 {years[0]}~{years[-1]} · 지금 AI 목표 {AIM.TARGET_LABEL[AIM.TARGET]} · 변형 "
            f"{', '.join(NAME[v] for v in variants)} · 씨앗 {list(AIM.SEEDS)}{'(base 도 다시 학습)' if custom_seeds else ''}")
        P = wf_scores(T, years, list(variants), log=log, retrain_base=custom_seeds)
    finally:
        AIM._release()
    cols = ["base", "v2", "ens"] + list(variants)
    if P.empty:
        return {"ok": False, "why": "비교할 해 없음(학습 표본 부족)"}
    S = summarize(P, cols, months=recent_months)
    rows, best = verdict(S, cols)
    log(f"[4] 칸 시뮬({SLOT_N}칸 · 점수 ≥ {SLOT_CUT:g}) — 전략 {P['engine'].nunique()}개 × 해 {P['Y'].nunique()}개")
    SL = slot_eval(P, cols)
    srows, sbest = verdict_slots(SL, cols)
    res = {"ok": True, "made": datetime.now().strftime("%Y-%m-%d %H:%M"), "min": round((time.time() - t0) / 60, 1),
           "variants": list(variants), "names": dict({c: NAME.get(c, c) for c in cols},
                                                     base=f"지금 AI({AIM.TARGET_LABEL[AIM.TARGET]})"),
           "seeds": list(AIM.SEEDS), "years": [int(P["Y"].min()), int(P["Y"].max())], "recent_months": recent_months,
           "target": AIM.TARGET,
           "half_life": HALF_LIFE, "live_exit_mode": LIVE_EXIT_MODE, "summary": S, "vs_base": rows, "best": best,
           "slots": {"n": SLOT_N, "cut": SLOT_CUT, "by": SL, "vs_base": srows, "best": sbest}}
    res["names"]["all"] = NAME["all"]
    for nm in ("experiment.json", f"experiment_{datetime.now():%Y%m%d_%H%M}.json"):   # 최신 + 기록(덮어쓰지 않게)
        with open(os.path.join(AIM.model_dir(), nm), "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=1)
    return res


def report(res, log=print):
    if not res.get("ok"):
        log(f"실패: {res.get('why')}")
        return
    S, N = res["summary"], res["names"]
    cols = [c for c in N if c != "all"]
    log(f"\n{'=' * 92}\n개선 AI 학습 실험 — 같은 날 상위 2개 효과(%p, 클수록 좋음) · {res['min']}분 · {_cond(res)}\n{'=' * 92}")
    log(f"{'방식':<14}{'①전체':>8}{'①최근':>12}{'②실제전략·실제규칙':>18}{'②최근':>8}")
    for c in cols:
        log(f"{N[c]:<14}{_f(S['all']['overall'].get(c)):>8}{_f(S['all']['recent'].get(c)):>12}"
            f"{_f(S['live']['overall'].get(c)):>18}{_f(S['live']['recent'].get(c)):>8}")
    log("\n지금 AI 대비:")
    for r in res["vs_base"]:
        log(f"  {N[r['variant']]:<14} 전체 {r['d_all']:+.2f} · 최근 {r['d_recent']:+.2f} · 실제 {r['d_live']:+.2f} · "
            f"해마다 {r['years_won']} {'→ 추천' if r['recommend'] else ''}")
    log(f"\n결론: {('「' + N[res['best']] + '」 로 바꾸면 나아질 근거가 있음 — 확인 후 반영') if res['best'] else '지금 AI 유지(확실히 나은 방식 없음)'}")
    log(f"② 대상 전략: {', '.join(S['live']['engines'])}")
    SL = res.get("slots") or {}
    if SL.get("by"):
        log(f"\n③ 칸 시뮬({SL['n']}칸 · 점수 ≥ {SL['cut']:g}, 전략마다 따로) — 실제 계좌에 가장 가까운 잣대")
        log(f"{'방식':<14}{'연복리(전략평균)':>16}{'실계좌전략':>11}{'해평균MDD':>10}{'플러스 전략':>10}  해마다")
        for c, v in SL["by"].items():
            log(f"{N.get(c, c):<14}{v['cagr']:>+15.1f}%{_f(v['cagr_live']):>11}{v['mdd']:>9.1f}%{v['pos_share']:>9.0f}%  "
                + " ".join(f"{y}:{r:+.1f}" for y, r in v["years"].items()))
        for r in SL["vs_base"]:
            log(f"  {N[r['variant']]:<14} 연복리 {r['d_cagr']:+.2f}%p · 해마다 {r['years_won']} {'→ 추천' if r['recommend'] else ''}")
        log(f"③ 결론: {('「' + N[SL['best']] + '」 가 칸 시뮬에서 나음 — 확인 후 반영') if SL['best'] else '칸 시뮬로는 지금 AI 보다 확실히 나은 방식 없음'}")


def _cond(res):
    y, sd = res.get("years") or ["?", "?"], res.get("seeds") or []
    return f"{y[0]}~{y[1]}년 · 씨앗 {sd[0] if sd else '?'}~{sd[-1] if sd else '?'} · 최근 {res.get('recent_months', 6)}개월"


def _f(v):
    return "-" if v is None else f"{v:+.2f}"


def main():
    ap = argparse.ArgumentParser(description="개선 AI 학습 방법 비교(한 번 실행)")
    ap.add_argument("--variants", default="", help="쉼표(비우면 지금 목표와 같은 것을 뺀 전부: month,day,recent,live,combo,dayfeat,daytgt,stratmom,daymom)")
    ap.add_argument("--seeds", type=int, default=None, help="씨앗 수(빠르게 = 1, base 도 같은 조건으로 다시 학습)")
    ap.add_argument("--seed-base", type=int, default=SEED_BASE, help="첫 씨앗(기본 42 — 다르면 base 도 그 씨앗으로 다시 학습)")
    ap.add_argument("--from", dest="year_from", type=int, default=None, help="비교 시작 해(기본 ai_model.VALIDATE_FROM=2021)")
    ap.add_argument("--recent-months", type=int, default=6, help="'최근' 구간 길이(개월)")
    ap.add_argument("--force", action="store_true", help="장중에도 실행(권장 안 함)")
    a = ap.parse_args()
    os.chdir(HERE)
    if _in_trading_hours() and not a.force:
        import market_calendar as MC
        print(f"지금은 매수·매도·일봉 수집·신호 생성 시간이라 돌리지 않습니다 — {MC.heavy_hours_text()}(--force 로 강행)")
        return 1
    vs = [v for v in a.variants.split(",") if v in SPECS]
    try:
        res = run(vs or None, seeds=a.seeds, seed_base=a.seed_base, year_from=a.year_from, recent_months=a.recent_months)
    except Exception as e:                      # 잠금은 run 의 finally 가 푼다
        res = {"ok": False, "why": f"{type(e).__name__}: {str(e)[:200]}"}
    report(res)
    try:
        from notifier import safe_send
        if res.get("ok"):
            S, N = res["summary"], res["names"]
            safe_send("🧪 [AI 학습 실험] " + f"{res['min']}분 · {_cond(res)} · 같은 날 상위 2개 효과 %p\n" + "\n".join(
                f"  {N[c]}: 전체 {_f(S['all']['overall'].get(c))} · 최근 {_f(S['all']['recent'].get(c))} · "
                f"실제 {_f(S['live']['overall'].get(c))}" for c in N if c != "all")
                + f"\n결론: {('「' + N[res['best']] + '」 추천 — 확인 후 반영') if res['best'] else '지금 AI 유지'}"
                + ("\n③ 칸 시뮬(3칸·점수≥5) 연복리: " + " · ".join(
                    f"{N.get(c, c)} {v['cagr']:+.1f}%" for c, v in (res.get('slots') or {}).get('by', {}).items())
                   + f"\n③ 결론: {('「' + N[res['slots']['best']] + '」 나음') if (res.get('slots') or {}).get('best') else '지금 AI 유지'}"
                   if (res.get('slots') or {}).get('by') else ""))
        else:
            safe_send(f"🧪 [AI 학습 실험] 실패: {res.get('why')}")
    except Exception:
        pass
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
