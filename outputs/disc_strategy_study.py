# -*- coding: utf-8 -*-
"""
disc_strategy_study.py — [§178] 공시로 전 전략 재평가: ① 매수 점수(강도 v2 + 공시 지표) ② 보유 중 공시 → 조기 매도·보유 연장 ③ 전략별 표.
주문 없음 · 읽기만 · 연구용(결과를 보고 본계좌 적용을 따로 정한다). 판정 기준은 아래 상수로 미리 정함(2026-12-29).

  python disc_strategy_study.py            # → db/dart_study/report6.md · disc_buy_*.csv · disc_sell_*.csv · disc_by_strategy.csv
  python disc_strategy_study.py --force    # 무거운 작업 시간 제한(§134) 무시
  python disc_strategy_study.py --sell-only   # ②③만 다시(①은 지난 disc_buy_summary.csv 재사용)

① 매수 점수 — 전략마다 강도 v2 학습표(db/strength_v2/<엔진>_train.pkl: 엔진 백테스트 매매 + 신호일 지표)에 공시 지표를 더한다.
   공시 지표 = 신호일까지 7일(달력, [신호일−7, 신호일]) 안 그 유형 원공시 유무(DISC_CATS, 0/1) + 나쁜·좋은 묶음 건수.
     (신호는 18:30 — 그날 공시까지 보인다. 자회사 공시·정정 제외 = §165·§167 과 같은 공시 표)
   워크포워드: 해 Y(2021~) 매매를 'Y 이전 해만으로' ⒜ 지금 v2 지표 ⒝ v2 + 공시 지표로 학습한 점수로 채점 → 해마다
     · 점수와 수익의 순위상관(IC) · 점수 상위 30% 매매 평균 수익. ⒝가 ⒜보다 나은 해 수.
   v2 의 방향 안정성 필터(해마다 같은 방향 2/3↑)·축소(n/(n+1000))가 그대로 걸러서, 공시 지표가 몇 점인지는 학습이 정한다.
   판정(미리 정함): 상위 30% 평균이 나아진 해 ≥ BUY_WIN_SHARE(2/3) 이고 전체 평균 차이 > 0 → '공시 지표 도움'.
② 보유 중 공시 — 매수일 ~ 매도일 전날 사이 처음 난 그 유형 공시(날짜 d):
   나쁜 유형(SELL_CATS): '다음 거래일 시가에 바로 매도' vs '원래대로 보유' (비용 같게).
   좋은 유형(EXT_CATS): '원래 매도일에서 EXT_DAYS 거래일 더 보유' vs '원래대로'.
   가격 = 일봉(매수일 시가 진입 · 매도일 종가) — 엔진 수익과 0.5%p 넘게 다른 매매(손절 등 다른 청산)는 뺀다.
   점검: 앞(~2022)/뒤(2023~) · 시총 5분위 안 · 고유 (종목·공시일) 건수(여러 전략이 같은 종목을 들고 있으면 n 이 부푼다).
   판정(미리 정함): 고유 ≥ MIN_UNIQUE · 앞·뒤·시총 구간 안 모두 같은 방향(이득) → '규칙 후보'. 아니면 '근거 부족'.
③ 전략별 — ①의 ⒜/⒝ 비교 + ②의 규칙 후보를 그 전략 매매에 썼을 때 매매당 평균 변화.
주의: 41개 유형 × 58개 전략이라 우연히 좋아 보이는 칸이 생긴다 — 위 판정을 통과한 것만 후보, 적용 전 실전 채점(§177)에 넣는다.
"""
import glob
import os
import sys
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

OUT_DIR = os.path.join(HERE, "db", "dart_study")
TRAIN_GLOB = os.path.join(HERE, "db", "strength_v2", "*_train.pkl")
LOOK = 7
DISC_CATS = ["유상증자", "전환청구권 행사", "결정 철회", "전환사채 발행", "최대주주 변경",
             "자사주 취득", "공급계약 체결", "잠정실적", "현금배당"]
BAD_SET = ["유상증자", "전환청구권 행사", "결정 철회", "전환사채 발행", "신주인수권부사채 발행", "최대주주 변경"]
GOOD_SET = ["자사주 취득", "자사주 소각", "공급계약 체결", "현금배당"]
SELL_CATS = ["유상증자", "전환청구권 행사", "전환사채 발행", "신주인수권부사채 발행", "최대주주 변경", "결정 철회"]
EXT_CATS = ["자사주 취득", "공급계약 체결", "잠정실적", "현금배당"]
EXT_DAYS = (5, 10)
FROM_YEAR = "2021"
TOP_SHARE = 0.30
BUY_WIN_SHARE = 2 / 3
MIN_UNIQUE = 30
SPLIT_YEAR = "2023"
PRICE_TOL = 0.5


def feat_name(cat):
    return "disc_" + {"유상증자": "piic", "전환청구권 행사": "cv_exer", "결정 철회": "withdraw", "전환사채 발행": "cb",
                      "최대주주 변경": "owner_chg", "자사주 취득": "buyback", "공급계약 체결": "supply",
                      "잠정실적": "prelim", "현금배당": "dividend"}.get(cat, cat)


DISC_FEATS = [feat_name(c) for c in DISC_CATS] + ["disc_bad_n", "disc_good_n"]


# ───────────── 공시 지표 ─────────────
def _keys(codes_idx, codes, d):
    return codes_idx.get_indexer(codes).astype(np.int64) * 1_000_000 + d.astype("datetime64[D]").astype(np.int64)


def disc_features(pairs, events, look=LOOK):
    """pairs(code, date=신호일 YYYYMMDD) → 같은 순서 DataFrame[DISC_FEATS]. 창 = [신호일−look, 신호일](달력일)."""
    P = pairs.reset_index(drop=True)
    n = len(P)
    out = pd.DataFrame(0.0, index=range(n), columns=DISC_FEATS)
    if not n or events is None or not len(events):
        return out
    sd = pd.to_datetime(P["date"].astype(str), format="%Y%m%d", errors="coerce").values.astype("datetime64[D]")
    ok = ~np.isnat(sd)
    codes = pd.Index(sorted(set(P["code"].astype(str)) | set(events["code"].astype(str))))
    cid = codes.get_indexer(P["code"].astype(str)).astype(np.int64)
    ln = np.where(ok, look + 1, 0)
    rep = np.repeat(np.arange(n), ln)
    off = np.arange(len(rep)) - np.repeat(np.cumsum(ln) - ln, ln)
    lo = (sd - np.timedelta64(look, "D")).astype(np.int64)
    key = cid[rep] * 1_000_000 + (lo[rep] + off)
    ed = pd.to_datetime(events["date"].astype(str), format="%Y%m%d", errors="coerce").values.astype("datetime64[D]")
    ek = codes.get_indexer(events["code"].astype(str)).astype(np.int64) * 1_000_000 + ed.astype(np.int64)
    cat = events["category"].to_numpy()

    def hit(c):
        k = np.unique(ek[(cat == c) & ~np.isnat(ed)])
        h = np.zeros(n, bool)
        if len(k) and len(key):
            h[rep[np.isin(key, k)]] = True
        return h
    cache = {}
    for c in set(DISC_CATS) | set(BAD_SET) | set(GOOD_SET):
        cache[c] = hit(c)
    for c in DISC_CATS:
        out[feat_name(c)] = cache[c].astype(float)
    out["disc_bad_n"] = np.sum([cache[c] for c in BAD_SET], axis=0).astype(float)
    out["disc_good_n"] = np.sum([cache[c] for c in GOOD_SET], axis=0).astype(float)
    out.loc[~ok, :] = np.nan
    return out


# ───────────── ① 매수 점수 ─────────────
def _top_mean(score, y, share=TOP_SHARE):
    m = ~np.isnan(score)
    if m.sum() < 20:
        return float(np.mean(y)) if len(y) else np.nan          # 점수가 없으면 고르기 없음 = 전체 평균
    s, yy = score[m], y[m]
    k = max(1, int(round(len(s) * share)))
    idx = np.argsort(-s, kind="stable")[:k]
    return float(np.mean(yy[idx]))


def _ic(score, y):
    from scipy.stats import spearmanr
    m = ~np.isnan(score)
    if m.sum() < 30 or np.nanstd(score[m]) == 0:
        return 0.0                                               # 점수가 없거나 모두 같으면 순위 정보 없음
    r, _ = spearmanr(score[m], y[m])
    return float(r) if r == r else np.nan


def buy_study(engine, T, events, log=print):
    """한 전략 → (해별 표, 요약). T = 학습표(code·date·year·net_pct·v2 지표)."""
    import strength_model as SM
    T = T[T["net_pct"].notna()].reset_index(drop=True)
    D = disc_features(T[["code", "date"]].astype(str), events)
    T = pd.concat([T, D], axis=1)
    base = SM._feats()[0]
    aug = base + DISC_FEATS
    y = T["net_pct"].to_numpy(float)
    rows = []
    for Y in sorted(T["year"].astype(str).unique()):
        if Y < FROM_YEAR:
            continue
        tr, te = T[T["year"].astype(str) < Y], T["year"].astype(str) == Y
        if te.sum() < 30:
            continue
        mb, ma = SM.fit(tr, base), SM.fit(tr, aug)
        if not mb or not ma:
            continue
        sb, sa = SM.score_frame(T[te], mb), SM.score_frame(T[te], ma)
        yy = y[te.to_numpy()]
        rows.append({"engine": engine, "year": Y, "n": int(te.sum()), "n_disc_feat": sum(1 for f in ma["ic"] if f.startswith("disc_")),
                     "ic_base": _ic(sb, yy), "ic_aug": _ic(sa, yy), "top_base": _top_mean(sb, yy), "top_aug": _top_mean(sa, yy),
                     "all": float(np.mean(yy))})
    R = pd.DataFrame(rows)
    full = SM.fit(T, aug)
    kept = {f: round(v, 4) for f, v in (full or {}).get("ic", {}).items() if f.startswith("disc_")}
    if not len(R):
        return R, {"engine": engine, "years": 0, "verdict": "표본 부족", "kept": kept}
    d = (R["top_aug"] - R["top_base"]).dropna()
    win = int((d > 0).sum())
    s = {"engine": engine, "years": int(len(d)), "win_years": win, "d_top": round(float(d.mean()), 3) if len(d) else np.nan,
         "ic_base": round(float(R["ic_base"].mean()), 4), "ic_aug": round(float(R["ic_aug"].mean()), 4),
         "top_base": round(float(R["top_base"].mean()), 3), "top_aug": round(float(R["top_aug"].mean()), 3),
         "all": round(float(R["all"].mean()), 3), "kept": kept}
    s["verdict"] = ("공시 지표 도움" if len(d) and win / len(d) >= BUY_WIN_SHARE and d.mean() > 0
                    else "차이 없음·나빠짐")
    return R, s


# ───────────── ② 보유 중 공시 ─────────────
def price_panel(px):
    O = px.pivot_table(index="date", columns="code", values="open", aggfunc="last").sort_index()
    C = px.pivot_table(index="date", columns="code", values="close", aggfunc="last").reindex(O.index)
    M = (px.pivot_table(index="date", columns="code", values="market_cap", aggfunc="last").reindex(O.index)
         if "market_cap" in px.columns else None)
    return O, C, M


def first_disc_during(trades, events, cats):
    """매매(code·entry_date·exit_date) × 유형 → 매수일 ≤ d < 매도일 인 첫 공시일 d. 행: (trade_idx, cat, d)."""
    out = []
    ev = events[events["category"].isin(cats)][["code", "date", "category"]].drop_duplicates()
    if not len(ev) or not len(trades):
        return pd.DataFrame(columns=["tid", "category", "d"])
    t = trades[["code", "entry_date", "exit_date"]].reset_index().rename(columns={"index": "tid"})
    m = t.merge(ev, on="code", how="inner")
    m = m[(m["date"] >= m["entry_date"]) & (m["date"] < m["exit_date"])]
    if not len(m):
        return pd.DataFrame(columns=["tid", "category", "d"])
    m = m.sort_values("date").drop_duplicates(["tid", "category"])
    out = m.rename(columns={"date": "d"})[["tid", "category", "d"]]
    return out.reset_index(drop=True)


MAX_OFF = 60


def placebo(T, skip_tids, Ov, Cv, di, col, cost_d):
    """[§178 보정] 공시 없던 매매(같은 전략)로 '아무 날이나 조기 매도'·'아무 매매나 연장'한 평균 차이.
    → ({전략: {매수 후 거래일 수: 평균 차이}}, {전략: {K: 평균 차이}}). 전략 자체가 보유 후반에 약하면 조기 매도가
    공시와 무관하게 이득으로 보이므로(연장도 마찬가지), 공시 효과 = 차이 − 이 값."""
    C0 = T.drop(index=[i for i in skip_tids if i in T.index])
    if not len(C0):
        return {}, {}, {}
    ie = C0["entry_date"].map(di).to_numpy(float)
    ix = C0["exit_date"].map(di).to_numpy(float)
    j = C0["code"].astype(str).map(col).to_numpy(float)
    ok = ~(np.isnan(ie) | np.isnan(ix) | np.isnan(j))
    C0, ie, ix, j = C0[ok], ie[ok].astype(int), ix[ok].astype(int), j[ok].astype(int)
    o_in, c_out = Ov[ie, j], Cv[ix, j]
    with np.errstate(invalid="ignore", divide="ignore"):
        hold = (c_out / o_in - 1) * 100 - cost_d[ix]
    good = (o_in > 0) & (c_out > 0) & (np.abs(hold - C0["net_pct"].to_numpy(float)) <= PRICE_TOL)
    st = C0["strategy"].to_numpy()
    E, EC, X = {}, {}, {}
    n = len(Ov)
    for s in np.unique(st[good]):
        m = good & (st == s)
        a, b, jj, hh, oi = ie[m], ix[m], j[m], hold[m], o_in[m]
        E[s], EC[s] = {}, {}
        for off in range(1, MAX_OFF + 1):
            k = a + off
            v = k < b
            if v.sum() < 30:
                if off > 1 and not v.any():
                    break
                continue
            with np.errstate(invalid="ignore", divide="ignore"):
                alt = (Ov[k[v], jj[v]] / oi[v] - 1) * 100 - cost_d[k[v]]
                altc = (Cv[k[v], jj[v]] / oi[v] - 1) * 100 - cost_d[k[v]]
            for tab, a2 in ((E, alt), (EC, altc)):
                d = a2 - hh[v]
                d = d[np.isfinite(d)]
                if len(d) >= 30:
                    tab[s][off] = float(d.mean())
        X[s] = {}
        for K in EXT_DAYS:
            v = b + K < n
            with np.errstate(invalid="ignore", divide="ignore"):
                alt = (Cv[np.minimum(b + K, n - 1), jj] / oi - 1) * 100 - cost_d[np.minimum(b + K, n - 1)]
            d = (alt - hh)[v]
            d = d[np.isfinite(d)]
            if len(d) >= 30:
                X[s][K] = float(d.mean())
    return E, X, EC


def _near(tab, off):
    if not tab:
        return np.nan
    ks = [k for k in tab if k <= off]
    return tab[max(ks)] if ks else tab[min(tab)]


def sell_study(trades, events, px_panel, cost_fn):
    """→ 행마다 (전략·종목·유형·공시일·해·시총) + diff(%p): 나쁜 유형 = 조기 매도 − 보유, 좋은 유형 = 연장 K일 − 보유.
    [§178 보정] placebo = 같은 전략의 공시 없던 매매로 같은 걸 했을 때 평균 차이, adj = diff − placebo(판정에 쓰는 값)."""
    O, C, M = px_panel
    dates = O.index.to_numpy().astype(str)
    di = {d: i for i, d in enumerate(dates)}
    col = {c: j for j, c in enumerate(O.columns)}
    Ov, Cv = O.to_numpy(float), C.to_numpy(float)
    Mv = M.to_numpy(float) if M is not None else None
    T = trades.reset_index(drop=True)
    hits = first_disc_during(T, events, list(set(SELL_CATS) | set(EXT_CATS)))
    cost_d = np.array([cost_fn(d) for d in dates], float)
    PE, PX, PC = placebo(T, set(hits["tid"].astype(int)) if len(hits) else set(), Ov, Cv, di, col, cost_d)
    rows, n_tol = [], 0
    for h in hits.itertuples(index=False):
        t = T.iloc[int(h.tid)]
        j = col.get(str(t["code"]))
        ie, ix = di.get(str(t["entry_date"])), di.get(str(t["exit_date"]))
        if j is None or ie is None or ix is None:
            continue
        o_in, c_out = Ov[ie, j], Cv[ix, j]
        if not (o_in > 0 and c_out > 0):
            continue
        hold = (c_out / o_in - 1) * 100 - cost_fn(dates[ix])
        if abs(hold - float(t["net_pct"])) > PRICE_TOL:
            n_tol += 1
            continue                                            # 손절 등 다른 청산 — 같은 잣대로 못 비교
        k = int(np.searchsorted(dates, str(h.d), side="right"))  # 공시 다음 거래일
        mc = Mv[min(k, len(dates) - 1), j] if Mv is not None else np.nan
        base = {"strategy": t["strategy"], "code": t["code"], "category": h.category, "d": str(h.d),
                "year": str(h.d)[:4], "mcap": mc, "hold": round(hold, 3)}
        if h.category in SELL_CATS and k < ix:
            o_k = Ov[k, j]
            if o_k > 0:
                rows.append({**base, "kind": "조기 매도", "alt": round((o_k / o_in - 1) * 100 - cost_d[k], 3),
                             "placebo": _near(PE.get(t["strategy"]), k - ie)})
            c_k = Cv[k, j]                                       # [§179] 본계좌 매도 경로(다음 거래일 15:21 마감 동시호가 ≈ 종가)
            if c_k > 0:
                rows.append({**base, "kind": "조기 매도(다음날 종가)", "alt": round((c_k / o_in - 1) * 100 - cost_d[k], 3),
                             "placebo": _near(PC.get(t["strategy"]), k - ie)})
        if h.category in EXT_CATS:
            for K in EXT_DAYS:
                if ix + K < len(dates) and Cv[ix + K, j] > 0:
                    rows.append({**base, "kind": f"연장 {K}일",
                                 "alt": round((Cv[ix + K, j] / o_in - 1) * 100 - cost_d[ix + K], 3),
                                 "placebo": (PX.get(t["strategy"]) or {}).get(K, np.nan)})
    R = pd.DataFrame(rows)
    if len(R):
        R["diff"] = R["alt"] - R["hold"]
        R["adj"] = R["diff"] - R["placebo"].fillna(0.0)
    R.attrs.update(n_hits=int(len(hits)), n_price_skip=n_tol)
    return R


def sell_summary(R):
    """유형·방식별 — 고유 (종목·공시일) 사건 평균. 판정 값 = adj(공시 없던 같은 전략 매매로 같은 걸 한 효과를 뺀 것).
    [§178 고침] 시총 점검: 종전 '5분위 평균의 평균'은 전체 평균과 같아 점검이 안 됐다 → 5분위 중 이득인 구간 수(≥4/5).
    판정: 고유 ≥ MIN_UNIQUE · adj 평균 > 0 · 앞·뒤 모두 > 0 · 시총 5구간 중 4↑ 이득 → '규칙 후보'."""
    out = []
    if R is None or not len(R):
        return pd.DataFrame()
    if "adj" not in R:
        R = R.assign(adj=R["diff"])
    for (cat, kind), g in R.groupby(["category", "kind"]):
        u = g.groupby(["code", "d"]).agg(diff=("diff", "mean"), adj=("adj", "mean"), mcap=("mcap", "first"),
                                         year=("year", "first"))
        early = u[u["year"] < SPLIT_YEAR]["adj"]
        late = u[u["year"] >= SPLIT_YEAR]["adj"]
        qpos, qn = np.nan, 0
        uq = u.dropna(subset=["mcap"])
        if len(uq) >= 50:
            q = pd.qcut(uq["mcap"].rank(method="first"), 5, labels=False)
            qm = uq.groupby(q)["adj"].mean()
            qpos, qn = int((qm > 0).sum()), len(qm)
        yr = u.groupby("year")["adj"].mean()
        r = {"유형": cat, "방식": kind, "매매": len(g), "고유": len(u),
             "차이(원래)": round(float(u["diff"].mean()), 2), "보정차이": round(float(u["adj"].mean()), 2),
             "보정중앙": round(float(u["adj"].median()), 2), "이득비율": round(float((u["adj"] > 0).mean() * 100), 1),
             "앞(~2022)": round(float(early.mean()), 2) if len(early) >= 10 else np.nan,
             "뒤(2023~)": round(float(late.mean()), 2) if len(late) >= 10 else np.nan,
             "시총구간이득": f"{qpos}/{qn}" if qn else "-", "이득인해": f"{int((yr > 0).sum())}/{len(yr)}"}
        ok = (r["고유"] >= MIN_UNIQUE and r["보정차이"] > 0 and all(v == v and v > 0 for v in (r["앞(~2022)"], r["뒤(2023~)"]))
              and qn and qpos >= 4)
        r["판정"] = "규칙 후보" if ok else "근거 부족"
        out.append(r)
    return pd.DataFrame(out).sort_values(["판정", "고유"], ascending=[False, False])


# ───────────── 실행 ─────────────
def load_tables(paths=None):
    out = {}
    for p in sorted(paths or glob.glob(TRAIN_GLOB)):
        eng = os.path.basename(p)[:-len("_train.pkl")]
        try:
            T = pd.read_pickle(p)
        except Exception:
            continue
        if T is None or T.empty or not {"code", "entry_date", "exit_date", "net_pct", "date"}.issubset(T.columns):
            continue
        T = T.copy()
        T["code"] = T["code"].astype(str).str.zfill(6)
        for c in ("date", "entry_date", "exit_date"):
            T[c] = T[c].astype(str)
        if "year" not in T:
            T["year"] = T["entry_date"].str[:4]
        out[eng] = T
    return out


def _md(df, cols):
    L = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for _, r in df.iterrows():
        L.append("| " + " | ".join("" if pd.isna(r.get(c)) else str(r.get(c)) for c in cols) + " |")
    return L


def _load_buy_summary(out_dir):
    import ast
    p = os.path.join(out_dir, "disc_buy_summary.csv")
    if not os.path.exists(p):
        return pd.DataFrame(), []
    BS = pd.read_csv(p)
    summ = []
    for r in BS.to_dict("records"):
        try:
            r["kept"] = ast.literal_eval(r.get("kept") or "{}")
        except Exception:
            r["kept"] = {}
        summ.append(r)
    return BS, summ


def run(tables=None, events=None, px=None, real=None, out_dir=None, log=print, sell_only=False):
    import dart_event_study as DS
    import dart_trade_check as TC
    import strategy_engine as E
    from strategies._swing_base import trade_cost_pct
    import warnings
    warnings.filterwarnings("ignore", message=".*constant.*")       # 한 해에 공시가 0건인 지표 — 순위상관 경고 생략
    warnings.filterwarnings("ignore", category=RuntimeWarning)
    out_dir = out_dir or OUT_DIR
    os.makedirs(out_dir, exist_ok=True)
    tables = load_tables() if tables is None else tables
    if events is None:
        events = DS.build_events(DS.load_disclosures())
    events = events.assign(code=events["code"].astype(str).str.zfill(6), date=events["date"].astype(str))
    if px is None:
        from strategies.daily_loader import load_macro_daily
        px = load_macro_daily()[["code", "date", "open", "close", "market_cap"]]
        px = px.assign(code=px["code"].astype(str).str.zfill(6), date=px["date"].astype(str))
    real = TC.real_engines() if real is None else real
    log(f"[disc] 전략 {len(tables)}개 · 공시 {len(events):,}건")
    # ①
    yr, summ = [], []
    if sell_only:
        BS, summ = _load_buy_summary(out_dir)
        log(f"  ① 건너뜀(--sell-only) — 지난 결과 {len(summ)}개 전략 재사용")
    for i, (e, T) in enumerate([] if sell_only else tables.items(), 1):
        try:
            R, s = buy_study(e, T, events)
        except Exception as ex:
            R, s = pd.DataFrame(), {"engine": e, "verdict": f"실패 {type(ex).__name__}: {str(ex)[:80]}"}
        yr.append(R)
        summ.append(s)
        log(f"  ① ({i}/{len(tables)}) {e}: {s.get('verdict')} · 상위30% {s.get('top_base')}→{s.get('top_aug')} · "
            f"나아진 해 {s.get('win_years')}/{s.get('years')} · 남은 공시 지표 {s.get('kept')}")
    if not sell_only:
        BY = pd.concat([r for r in yr if len(r)], ignore_index=True) if any(len(r) for r in yr) else pd.DataFrame()
        BS = pd.DataFrame(summ)
        BY.to_csv(os.path.join(out_dir, "disc_buy_years.csv"), index=False, encoding="utf-8-sig")
        BS.assign(kept=BS.get("kept", pd.Series(dtype=object)).astype(str)).to_csv(
            os.path.join(out_dir, "disc_buy_summary.csv"), index=False, encoding="utf-8-sig")
    # ②
    allT = pd.concat([T.assign(strategy=e)[["strategy", "code", "entry_date", "exit_date", "net_pct"]]
                      for e, T in tables.items()], ignore_index=True) if tables else pd.DataFrame()
    panel = price_panel(px)
    SR = sell_study(allT, events, panel, lambda d: trade_cost_pct(E.DEFAULT_COSTS, d))
    SS = sell_summary(SR)
    log(f"  ② 보유 중 공시 {SR.attrs.get('n_hits', 0):,}건 · 다른 청산(손절 등)이라 뺀 것 {SR.attrs.get('n_price_skip', 0):,}건 · 비교 {len(SR):,}행")
    if len(SR):
        SR.to_csv(os.path.join(out_dir, "disc_sell_rows.csv.gz"), index=False, encoding="utf-8-sig", compression="gzip")
    SS.to_csv(os.path.join(out_dir, "disc_sell_summary.csv"), index=False, encoding="utf-8-sig")
    # ③
    cand = set(map(tuple, SS[SS["판정"] == "규칙 후보"][["유형", "방식"]].to_numpy())) if len(SS) else set()
    rows = []
    for s in summ:
        e = s["engine"]
        g = SR[SR["strategy"] == e] if len(SR) else pd.DataFrame()
        n_tr = len(tables.get(e, []))
        eff = {}
        for (cat, kind) in cand:
            x = g[(g["category"] == cat) & (g["kind"] == kind)] if len(g) else pd.DataFrame()
            if len(x):
                eff[f"{cat}·{kind}"] = round(float(x["adj"].sum() / max(n_tr, 1)), 3)
        rows.append({"전략": e, "본계좌": e in real, "매매": n_tr, "①판정": s.get("verdict"),
                     "①상위30%_지금": s.get("top_base"), "①상위30%_공시더함": s.get("top_aug"),
                     "①나아진해": f"{s.get('win_years', 0)}/{s.get('years', 0)}",
                     "①남은공시지표": ", ".join(f"{k} {v:+.3f}" for k, v in (s.get("kept") or {}).items()) or "-",
                     "②후보규칙_매매당변화%p": round(sum(eff.values()), 3) if eff else 0.0,
                     "②내역": "; ".join(f"{k} {v:+.3f}" for k, v in eff.items()) or "-"})
    ST = pd.DataFrame(rows).sort_values(["본계좌", "매매"], ascending=[False, False]) if rows else pd.DataFrame()
    ST.to_csv(os.path.join(out_dir, "disc_by_strategy.csv"), index=False, encoding="utf-8-sig")
    # 보고서
    n_help = int((BS.get("verdict") == "공시 지표 도움").sum()) if len(BS) else 0
    L = [f"# 공시로 전 전략 재평가 — {datetime.now():%Y-%m-%d %H:%M}", "",
         f"전략 {len(tables)}개 · 공시 {len(events):,}건(원공시·자회사 분리). 판정 기준은 2026-12-29 에 미리 정함.", "",
         "## ① 매수 점수 — 강도 v2 에 공시 지표를 더하면 (워크포워드, 해마다 그 이전 해만으로 학습)",
         f"공시 지표 = 신호일까지 {LOOK}일 안 원공시 유무: {', '.join(DISC_CATS)} + 나쁜·좋은 묶음 건수.",
         f"판정: 점수 상위 {int(TOP_SHARE * 100)}% 평균이 나아진 해 ≥ 2/3 이고 평균 차이 > 0 → '공시 지표 도움'. "
         f"→ **{n_help}/{len(BS)}개 전략**", ""]
    if len(BS):
        cols = ["engine", "verdict", "years", "win_years", "top_base", "top_aug", "d_top", "ic_base", "ic_aug", "all"]
        L += _md(BS.assign(engine=[f"**{x}**" if x in real else x for x in BS["engine"]]),
                 [c for c in cols if c in BS.columns]) + [""]
    L += ["## ② 보유 중 공시 — 나쁜 유형은 '다음 거래일 시가 매도', 좋은 유형은 '매도일 연장' vs 원래대로",
          f"차이(%p) = 바꾼 방식 − 원래대로, 고유 (종목·공시일) 사건 평균. 보정차이 = 차이 − 같은 전략의 공시 없던 매매로 같은 걸 했을 때 평균"
          f"(전략 자체가 보유 후반에 약하면 아무 때나 팔아도 이득으로 보이므로).",
          f"판정: 고유 ≥ {MIN_UNIQUE}건 · 보정차이 > 0 · 앞·뒤 모두 > 0 · 시총 5구간 중 4구간↑ 이득 → '규칙 후보'.",
          f"보유 중 공시 {SR.attrs.get('n_hits', 0):,}건 중 손절 등 다른 청산이라 뺀 것 {SR.attrs.get('n_price_skip', 0):,}건.", ""]
    if len(SS):
        L += _md(SS, list(SS.columns)) + [""]
    else:
        L += ["보유 중 공시 매매 없음", ""]
    L += ["## ③ 전략별 (굵게 = 본계좌)", ""]
    if len(ST):
        L += _md(ST, list(ST.columns)) + [""]
    L += ["주의: 유형 × 전략 칸이 많아 우연히 좋아 보이는 칸이 생긴다. '도움'·'규칙 후보'도 적용 전 실전 채점(§177)에 넣어 확인한다."]
    md = "\n".join(L)
    with open(os.path.join(out_dir, "report6.md"), "w", encoding="utf-8") as f:
        f.write(md)
    log(md)
    return BS, SS, ST


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--force" not in argv:
        try:
            import market_calendar as MC
            if MC.heavy_start_blocked():
                print(f"[skip] 무거운 작업 시간 제한 — {MC.heavy_hours_text()} (강행: --force)")
                return 0
        except Exception:
            pass
    try:
        run(sell_only="--sell-only" in argv)
    except Exception as e:
        print(f"[ERROR] {type(e).__name__}: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
