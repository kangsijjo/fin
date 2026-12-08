# -*- coding: utf-8 -*-
"""
slot_score.py — 점검(백테스트)용 '최대 보유 N종목 · 같은 날 후보는 점수 높은 순' 공통 규칙. (2026-12-08)

사용자 결정(12-08)
  · 모든 점검(기간 백테스트 · 전체 전략 과거 백테스트 · 6/30~ 계좌 재현 · 설정 탐색 · 보유일 탐색)을
    **최대 3종목**(기본값, 화면·명령줄에서 바꿀 수 있음)으로 돌린다 — 3개가 차 있으면 매도로 빌 때까지 새로 안 산다.
  · 같은 날 신호가 빈 칸보다 많으면 **점수 높은 순**으로 끊는다. 점수 = **전략 설정 점수 그대로**(라이브와 같게):
    그 전략을 쓰는 계좌 줄의 점수 방식(본계좌는 전략마다 강도 v2 / 개선 AI / 강도 v1, 모의계좌는 계좌 방식), 아무 계좌도 안 쓰면 강도 v2.
  · 점수는 워크포워드(해 Y 신호는 Y 이전 매매로만 학습한 모델로 채점 — 미래 정보 없음). 점수를 못 매긴 신호는 맨 뒤(그래도 살 수는 있음).
쓰는 곳: period_backtest · strategy_engine(--full) · hold_sweep · setting_sweep(칸 수만 — 이미 점수 순) · universe_replay(칸 수 기본값)
"""
import dataclasses
import os
import sys

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

DEFAULT_SLOTS = 3
UNSCORED = -1.0          # 점수 없는 신호의 순위값(점수 0~10 보다 아래 → 맨 뒤)
KIND_NAME = {"v1": "강도 v1", "v2": "강도 v2", "ai": "개선 AI"}


def norm_slots(v, default=DEFAULT_SLOTS):
    """화면·명령줄 값 → 1~20 정수(비우면 기본 3)."""
    try:
        n = int(v)
    except (TypeError, ValueError):
        return default
    return max(1, min(n, 20))


def score_kinds(engines=None, cfg=None):
    """{엔진: 'v1'|'v2'|'ai'} — 그 엔진을 쓰는 계좌 줄의 점수 방식. 여러 계좌가 다르게 쓰면 AI > v2 > v1 순으로 하나
    (본계좌가 AI 로 정한 전략은 AI 로 점검). 아무 계좌도 안 쓰는 엔진은 v2."""
    rank = {"ai": 3, "v2": 2, "v1": 1}
    out = {}
    try:
        import live_config as LC
        cfg = cfg or LC.load()
        for a in LC.ALL_ACCOUNTS:
            try:
                v = LC.account(a, cfg)
            except Exception:
                continue
            for ln, eng in v["engine"].items():
                k = v["score_by"].get(ln) or v.get("strength_version") or "v2"
                if rank.get(k, 0) > rank.get(out.get(eng), 0):
                    out[eng] = k
    except Exception:
        pass
    if engines is not None:
        return {e: out.get(e, "v2") for e in engines}
    return out


def with_score(t, v):
    """매매 기록에 순위 점수를 붙인 사본(원본은 그대로 — 다른 줄과 공유)."""
    s = float(v) if v is not None and v == v else UNSCORED
    try:
        return dataclasses.replace(t, score=s)
    except Exception:
        import copy
        t2 = copy.copy(t)
        t2.score = s
        return t2


def score_trades(df, trades_by_engine, kinds=None, log=print, train_tables=None, pan=None):
    """{엔진: [매매]} → ({엔진: 점수 배열(NaN = 못 매김)}, {엔진: 방식}, 경고 목록).
    피처는 한 번에 계산(강도 피처 캐시 사용), 강도 v2 = 전략별 학습표 워크포워드, 개선 AI = 풀링 모델 워크포워드(캐시)."""
    engs = [e for e, ts in trades_by_engine.items() if ts]
    kinds = kinds or score_kinds(engs)
    out, warns = {e: np.full(len(trades_by_engine[e]), np.nan) for e in trades_by_engine}, []
    if not engs:
        return out, kinds, warns
    import strength_backtest as SB
    need_feat = [e for e in engs if kinds.get(e, "v2") in ("v2", "ai")]
    X, pos_of = None, {}
    if need_feat:
        allt, p = [], 0
        for e in need_feat:
            pos_of[e] = (p, p + len(trades_by_engine[e]))
            allt += trades_by_engine[e]
            p += len(trades_by_engine[e])
        log(f"  [점수] 신호 {len(allt):,}건 피처(강도 피처 캐시 사용)…")
        X = SB.trade_features(df, allt, log=log)
    tables = dict(train_tables or {})
    v2e = [e for e in engs if kinds.get(e, "v2") == "v2"]
    if v2e:
        import strength_model as SM
        for e in v2e:
            a, b = pos_of[e]
            T = tables.get(e)
            if T is None and os.path.exists(SM.train_path(e)):
                try:
                    T = pd.read_pickle(SM.train_path(e))
                except Exception:
                    T = None
            if T is None or not len(T):
                warns.append(f"{e}: 강도 v2 학습표 없음 — 점수 없이(거래대금 등 전략 기본 순서) 끊음")
                continue
            yrs = [str(t.entry_date)[:4] for t in trades_by_engine[e]]
            out[e], _ = SM.walk_forward(T, X.iloc[a:b].reset_index(drop=True), yrs)
    aie = [e for e in engs if kinds.get(e) == "ai"]
    if aie:
        try:
            import ai_features as AF
            import ai_model as AIM
            log(f"  [점수] 개선 AI {len(aie)}개 전략 — 가격 피처·학습표 준비(수 분)…")
            if pan is None:
                pan = AF.panel(df)
            XA = AF.attach(X.copy(), pan=pan)
            T_all = AIM.load_tables(extra={k: v for k, v in tables.items() if v is not None and len(v)}, pan=pan)
            for e in aie:
                a, b = pos_of[e]
                yrs = [str(t.entry_date)[:4] for t in trades_by_engine[e]]
                out[e], _ = AIM.walk_forward(T_all, XA.iloc[a:b].reset_index(drop=True), yrs, e)
            del T_all, XA
        except Exception as ex:
            warns.append(f"개선 AI 점수 실패({type(ex).__name__}: {str(ex)[:100]}) — {', '.join(aie)} 은 점수 없이 끊음")
    v1e = [e for e in engs if kinds.get(e) == "v1"]
    for e in v1e:
        try:
            out[e], _ = SB.score_trades(df, trades_by_engine[e], log=log)
        except Exception as ex:
            warns.append(f"{e}: 강도 v1 점수 실패({type(ex).__name__})")
    for e in engs:
        miss = int(np.isnan(np.asarray(out[e], float)).sum())
        if miss and len(out[e]):
            warns.append(f"{e}: 점수 못 매긴 신호 {miss:,}/{len(out[e]):,}건(학습 이전 해 등) — 같은 날 순위에서 맨 뒤")
    return out, kinds, warns


def rank_by_score(trades_by_engine, scores):
    """{엔진: [매매]} + {엔진: 점수} → {엔진: [점수 붙인 매매 사본]}."""
    return {e: [with_score(t, v) for t, v in zip(ts, scores.get(e, [np.nan] * len(ts)))]
            for e, ts in trades_by_engine.items()}


def describe(slots, kinds=None):
    """결과·화면용 한 줄 — '최대 3종목 · 같은 날 점수 높은 순(강도 v2 n개 · 개선 AI m개)'."""
    txt = f"최대 {slots}종목 · 같은 날 점수 높은 순"
    if kinds:
        c = {}
        for k in kinds.values():
            c[k] = c.get(k, 0) + 1
        txt += "(" + " · ".join(f"{KIND_NAME.get(k, k)} {n}개" for k, n in sorted(c.items())) + ")"
    return txt
