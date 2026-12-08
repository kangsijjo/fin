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
평가(두 가지)
  ① 같은 날 상위 2개 효과(%p) — 모든 전략, 원래 정답(엔진 기본 청산). 전체 · 해마다 · 최근 6개월
  ② 같은 날 상위 2개 효과 — **실제 계좌 전략만, 실제 규칙 정답**(라이브에서 실제로 벌 돈에 가장 가까움)
판정: base 보다 ①전체 · ①최근 · ②전체가 모두 낫고 해마다 4/6 이상 이기면 '추천'. 아니면 '지금 유지'.
  → 추천이 나와도 자동으로 바꾸지 않는다(사용자 확인 뒤 ai_model 에 반영).

실행(평일 18:45 뒤·주말 · 약 1~2시간, 대부분 XGBoost 학습):  python ai_experiment.py
  --variants day,live   일부만     --seeds 1   씨앗 1개(빠르게, base 도 같은 조건으로 다시 학습)
결과: db/ai_model/experiment.json + 텔레그램 요약 + 화면 표.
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

VARIANTS = ("day", "recent", "live", "combo")
HALF_LIFE = 2.0                 # 년 — 최근 가중의 반감기
LIVE_EXIT_MODE = "close"        # 손절·익절: 종가 판정 → 다음날 시가(KIS 모의매매 손절과 같은 보수적 규칙)
TRADING_HOURS = ("0830", "1845")   # 장중 + 16:05 일봉 수집·18:30 신호 생성(대시보드 무거운 작업 차단과 같게)


def _log(*a):
    print(f"[{datetime.now():%H:%M:%S}]", *a, flush=True)


# ── 학습 정답 변형 ──────────────────────────────────────────────────────────────

def add_day_rank(T):
    """같은 전략·같은 신호일 안 순위(백분위 − 0.5). 후보 1개뿐인 날은 0(정보 없음)."""
    r = T.groupby(["engine", "date"])["net_pct"].rank(pct=True) - 0.5
    n = T.groupby(["engine", "date"])["net_pct"].transform("size")
    T["y_day"] = np.where(n >= 2, r, 0.0)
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


def add_live(T, lab):
    """T 에 net_live(실제 규칙 정답, 없으면 원래 정답)·y_live(같은 달 순위)·y_live_day(같은 날 순위)·is_live 열."""
    key = list(zip(T["engine"], T["code"].astype(str).str.zfill(6), T["entry_date"].astype(str)))
    v = np.array([lab.get(k, np.nan) for k in key], dtype=float)
    T["is_live"] = ~np.isnan(v)
    T["net_live"] = np.where(T["is_live"], v, T["net_pct"].to_numpy(float))
    T["y_live"] = T.groupby(["engine", "ym"])["net_live"].rank(pct=True) - 0.5
    r = T.groupby(["engine", "date"])["net_live"].rank(pct=True) - 0.5
    n = T.groupby(["engine", "date"])["net_live"].transform("size")
    T["y_live_day"] = np.where(n >= 2, r, 0.0)
    return T


SPECS = {   # 변형 → (회귀 목표 열, 분류 '이익' 열, 최근 가중)
    "day": ("y_day", "net_pct", False),
    "recent": ("y_rank", "net_pct", True),
    "live": ("y_live", "net_live", False),
    "combo": ("y_live_day", "net_live", True),
}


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
        out = te[["engine", "date", "net_pct", "net_live", "is_live"]].copy()
        out["Y"] = Y
        t0 = time.time()
        if retrain_base:
            m, meta = AIM.fit(tr)
        else:
            m, meta = AIM.wf_model(T, Y, sig, log)
        out["base"] = AIM.score_frame(te, m, meta) if m is not None else np.nan
        out["v2"] = np.nan
        for e in te["engine"].unique():
            mm = SM.fit(tr[tr["engine"] == e])
            if mm:
                mk = (te["engine"] == e).to_numpy()
                out.loc[mk, "v2"] = SM.score_frame(te[mk], mm)
        out["ens"] = out[["base", "v2"]].mean(axis=1, skipna=True)
        for v in variants:
            yc, wc, rec = SPECS[v]
            mv, metav = AIM.fit(tr, y_col=yc, win_col=wc, weight_fn=recency_weight_fn() if rec else None)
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


def summarize(P, cols, months=6):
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
        "live": "실제 규칙 정답", "combo": "날+최근+실제"}


def _in_trading_hours(now=None):
    now = now or datetime.now()
    return now.weekday() < 5 and TRADING_HOURS[0] <= now.strftime("%H%M") < TRADING_HOURS[1]


def run(variants=VARIANTS, seeds=None, log=_log):
    import ai_model as AIM
    if seeds:
        AIM.SEEDS = tuple(range(42, 42 + int(seeds)))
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
        rules = live_rules()               # ② 평가(실제 계좌 전략·실제 규칙)에 늘 필요 — live·combo 를 빼도 만든다
        log(f"[2] 실제 계좌 규칙 정답 — {len(rules)}전략")
        lab = live_labels(daily, rules, log=log)
        add_live(T, lab)
        log(f"    실제 규칙으로 다시 매긴 매매 {int(T['is_live'].sum()):,}건")
        del daily
        import gc
        gc.collect()
        years = [y for y in range(AIM.VALIDATE_FROM, int(T["year"].max()) + 1)]
        log(f"[3] 워크포워드 {years[0]}~{years[-1]} · 변형 {', '.join(NAME[v] for v in variants)}"
            f"{' · 씨앗 ' + str(seeds) + '개(base 도 다시 학습)' if seeds else ''}")
        P = wf_scores(T, years, list(variants), log=log, retrain_base=bool(seeds))
    finally:
        AIM._release()
    cols = ["base", "v2", "ens"] + list(variants)
    S = summarize(P, cols)
    rows, best = verdict(S, cols)
    res = {"ok": True, "made": datetime.now().strftime("%Y-%m-%d %H:%M"), "min": round((time.time() - t0) / 60, 1),
           "variants": list(variants), "names": {c: NAME.get(c, c) for c in cols}, "seeds": seeds or len(AIM.SEEDS),
           "half_life": HALF_LIFE, "live_exit_mode": LIVE_EXIT_MODE, "summary": S, "vs_base": rows, "best": best}
    with open(os.path.join(AIM.model_dir(), "experiment.json"), "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    return res


def report(res, log=print):
    if not res.get("ok"):
        log(f"실패: {res.get('why')}")
        return
    S, N = res["summary"], res["names"]
    cols = list(N)
    log(f"\n{'=' * 92}\n개선 AI 학습 실험 — 같은 날 상위 2개 효과(%p, 클수록 좋음) · {res['min']}분\n{'=' * 92}")
    log(f"{'방식':<14}{'①전체':>8}{'①최근6개월':>12}{'②실제전략·실제규칙':>18}{'②최근':>8}")
    for c in cols:
        log(f"{N[c]:<14}{_f(S['all']['overall'].get(c)):>8}{_f(S['all']['recent'].get(c)):>12}"
            f"{_f(S['live']['overall'].get(c)):>18}{_f(S['live']['recent'].get(c)):>8}")
    log("\n지금 AI 대비:")
    for r in res["vs_base"]:
        log(f"  {N[r['variant']]:<14} 전체 {r['d_all']:+.2f} · 최근 {r['d_recent']:+.2f} · 실제 {r['d_live']:+.2f} · "
            f"해마다 {r['years_won']} {'→ 추천' if r['recommend'] else ''}")
    log(f"\n결론: {('「' + N[res['best']] + '」 로 바꾸면 나아질 근거가 있음 — 확인 후 반영') if res['best'] else '지금 AI 유지(확실히 나은 방식 없음)'}")
    log(f"② 대상 전략: {', '.join(S['live']['engines'])}")


def _f(v):
    return "-" if v is None else f"{v:+.2f}"


def main():
    ap = argparse.ArgumentParser(description="개선 AI 학습 방법 비교(한 번 실행)")
    ap.add_argument("--variants", default=",".join(VARIANTS))
    ap.add_argument("--seeds", type=int, default=None, help="씨앗 수(빠르게 = 1, base 도 같은 조건으로 다시 학습)")
    ap.add_argument("--force", action="store_true", help="장중에도 실행(권장 안 함)")
    a = ap.parse_args()
    os.chdir(HERE)
    if _in_trading_hours() and not a.force:
        print("평일 08:30~18:45 엔 돌리지 않습니다(장중·일봉 수집·신호 생성과 겹침) — 18:45 뒤에 실행하세요(--force 로 강행)")
        return 1
    vs = [v for v in a.variants.split(",") if v in SPECS]
    try:
        res = run(vs or list(VARIANTS), seeds=a.seeds)
    except Exception as e:                      # 잠금은 run 의 finally 가 푼다
        res = {"ok": False, "why": f"{type(e).__name__}: {str(e)[:200]}"}
    report(res)
    try:
        from notifier import safe_send
        if res.get("ok"):
            S, N = res["summary"], res["names"]
            safe_send("🧪 [AI 학습 실험] " + f"{res['min']}분 · 같은 날 상위 2개 효과 %p\n" + "\n".join(
                f"  {N[c]}: 전체 {_f(S['all']['overall'].get(c))} · 최근 {_f(S['all']['recent'].get(c))} · "
                f"실제 {_f(S['live']['overall'].get(c))}" for c in N)
                + f"\n결론: {('「' + N[res['best']] + '」 추천 — 확인 후 반영') if res['best'] else '지금 AI 유지'}")
        else:
            safe_send(f"🧪 [AI 학습 실험] 실패: {res.get('why')}")
    except Exception:
        pass
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
