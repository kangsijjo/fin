# -*- coding: utf-8 -*-
"""
estimate_study.py — [§192] 추정치(잠정실적 · 증권사 투자의견)를 강도 점수 재료로 넣으면 '같은 날 무엇을 살지'가 나아지나.
  재무만(§187) / 추정치만 / 합침 을 같은 방식으로 비교. 주문 없음 · 연구용.

  python estimate_study.py            # → db/dart_study/report8.md · est_score_years.csv · est_score_summary.csv
  python estimate_study.py --force    # 무거운 작업 시간 제한 무시
  (db/estimates/prelim_parsed.csv 가 없으면 prelim_parse 를 먼저 돌림)

방식(§187 과 같음): 해 Y(2021~)마다 'Y 이전 해만으로' 강도 v2 를 4가지 재료로 학습해 Y 매매를 채점 —
  ⒜ 지금 v2 ⒝ v2 + 재무(FIN_FEATS) ⒞ v2 + 추정치(EST_FEATS) ⒟ v2 + 재무 + 추정치
  잣대: 같은 날 점수 1등만 샀다면 평균 수익(top1) · 점수 상위 30% 평균 · 순위상관(IC).
추정치 지표(신호일까지 나온 것만 — 미래 정보 없음):
  잠정실적(신호일까지 100일 안 가장 최근 '분기' 잠정실적, 같은 날 연결·별도가 둘 다면 연결):
    est_op_yoy  영업이익 전년 같은 분기 대비 (당기 − 전년)/|전년| (±3 에서 자름)
    est_rev_yoy 매출 전년 같은 분기 대비
    est_op_y    분기 영업이익 × 4 ÷ 신호일 시총
    bin_est_turn_up / bin_est_turn_down  영업이익 흑자 전환 / 적자 전환
  투자의견(신호일까지 90일 안):
    est_n_rep   보고서 수 log(1+n)
    est_upside  목표가 가운데값 ÷ 신호일 종가 − 1 (±2 에서 자름)
    est_tp_rev  같은 증권사의 직전 목표가 대비 변화 log(이번/직전) 평균(직전이 365일 안일 때)
    bin_est_cover 180일 안 보고서 있음
  의견 등급(BUY 등)은 거의 다 '매수'라 쓰지 않음. KIS 의견 자료는 2022~23년이 다른 해보다 적음(삼성전자 2018 387건 · 2022 69건) —
  해마다 학습이 다시 정하므로 치우침은 '그해 정보량 차이'로만 남는다. 보고서에 해별 의견 있는 매매 비율을 같이 적는다.
판정(미리 정함, 2026-12-30): 전략마다 '1등 평균 차이'(6해 평균) → 전략 간 · 묶음(쌍둥이 전략 합침, rule_lab.family) 간 95% 구간이
  모두 0 위 → '도움', 모두 아래 → '해로움', 그 밖 '구별 안 됨'. 비교 셋: 재무만−지금 · 추정치만−지금 · 합침−재무만(재무에 더 얹을 값).
  IC·상위 30% 는 참고(판정에 안 씀). '도움'이어도 본계좌는 실제 설정 확인(§190 교훈) 전엔 바꾸지 않는다.
"""
import glob
import os
import sys
from datetime import datetime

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
EST_DIR = os.path.join(HERE, "db", "estimates")
FROM_YEAR = "2021"
PRELIM_DAYS = 100
OPN_DAYS, COVER_DAYS, REV_DAYS = 90, 180, 365
EST_FEATS = ["est_op_yoy", "est_rev_yoy", "est_op_y", "bin_est_turn_up", "bin_est_turn_down",
             "est_n_rep", "est_upside", "est_tp_rev", "bin_est_cover"]
ARMS = {"base": [], "fin": ["FIN"], "est": ["EST"], "both": ["FIN", "EST"]}
COMPARE = [("fin", "base", "재무만 − 지금"), ("est", "base", "추정치만 − 지금"), ("both", "fin", "합침 − 재무만")]


# ───────────── 자료 ─────────────
def load_prelim(est_dir=None, log=print):
    est_dir = est_dir or EST_DIR
    p = os.path.join(est_dir, "prelim_parsed.csv")
    if not os.path.exists(p):
        import prelim_parse as PP
        PP.run(est_dir, log=log)
    if not os.path.exists(p):
        return pd.DataFrame(columns=["code", "date"])
    P = pd.read_csv(p, dtype={"code": str, "date": str, "rcept_no": str})
    P = P[(P["kind"] == "quarter") & P["ok"].astype(str).str.lower().isin(["true", "1"])].copy()
    P["code"] = P["code"].astype(str).str.zfill(6)
    P["cons"] = P["consolidated"].astype(str).str.lower().isin(["true", "1"])
    P = P.sort_values(["code", "date", "cons", "rcept_no"]).drop_duplicates(["code", "date"], keep="last")
    return P.reset_index(drop=True)


def load_opinions(est_dir=None):
    est_dir = est_dir or EST_DIR
    out = []
    for p in glob.glob(os.path.join(est_dir, "opinion", "*.csv")):
        try:
            o = pd.read_csv(p, dtype=str, usecols=lambda c: c in ("stck_bsop_date", "hts_goal_prc", "stck_prdy_clpr", "mbcr_name"))
        except Exception:
            continue
        if not len(o) or "stck_bsop_date" not in o:
            continue
        o["code"] = os.path.basename(p)[:-4]
        out.append(o)
    if not out:
        return pd.DataFrame(columns=["code", "date", "goal", "broker"])
    O = pd.concat(out, ignore_index=True).rename(columns={"stck_bsop_date": "date", "hts_goal_prc": "goal", "mbcr_name": "broker"})
    O["goal"] = pd.to_numeric(O["goal"], errors="coerce")
    O = O[O["goal"] > 0].drop_duplicates(["code", "date", "broker", "goal"])
    return O[["code", "date", "goal", "broker"]].reset_index(drop=True)


def _ord(s):
    return pd.to_datetime(pd.Series(s).astype(str), format="%Y%m%d", errors="coerce").map(
        lambda t: t.toordinal() if t == t else -10 ** 9).to_numpy(np.int64)


def est_features(pairs, prelim, opinions, px):
    """pairs(code, date=신호일) → 같은 순서 DataFrame[EST_FEATS]. px: code·date·close·market_cap."""
    P = pairs.reset_index(drop=True).astype(str)
    P["code"] = P["code"].str.zfill(6)
    u = P.drop_duplicates().reset_index(drop=True)
    u["o"] = _ord(u["date"])
    pxu = px[["code", "date", "close", "market_cap"]].astype({"code": str, "date": str})
    u = u.merge(pxu, on=["code", "date"], how="left")
    F = pd.DataFrame(index=u.index, columns=EST_FEATS, dtype=float)
    # 잠정실적 — 가장 최근 분기(100일 안)
    if len(prelim):
        pr = prelim.copy()
        pr["o"] = _ord(pr["date"])
        L = u[["code", "o"]].reset_index().sort_values("o")
        R = pr.sort_values("o")[["code", "o", "op_cur", "op_py", "rev_cur", "rev_py", "scale"]]
        M = pd.merge_asof(L, R, on="o", by="code", direction="backward", tolerance=PRELIM_DAYS).set_index("index").sort_index()
        with np.errstate(divide="ignore", invalid="ignore"):
            oc, op_, rc, rp = (M[c].astype(float) for c in ("op_cur", "op_py", "rev_cur", "rev_py"))
            F["est_op_yoy"] = ((oc - op_) / op_.abs().where(op_.abs() > 0)).clip(-3, 3)
            F["est_rev_yoy"] = ((rc - rp) / rp.abs().where(rp.abs() > 0)).clip(-3, 3)
            mc = u["market_cap"].astype(float)
            F["est_op_y"] = (oc * M["scale"].astype(float) * 4 / mc.where(mc > 0)).clip(-2, 2)
            F["bin_est_turn_up"] = ((op_ <= 0) & (oc > 0)).astype(float)
            F["bin_est_turn_down"] = ((op_ > 0) & (oc <= 0)).astype(float)
    # 투자의견 — 90일 창
    if len(opinions):
        O = opinions.copy()
        O["code"] = O["code"].astype(str).str.zfill(6)
        O["o"] = _ord(O["date"])
        O = O.sort_values(["code", "broker", "o"])
        prev_g = O.groupby(["code", "broker"])["goal"].shift(1)
        prev_o = O.groupby(["code", "broker"])["o"].shift(1)
        O["rev"] = np.where((O["o"] - prev_o) <= REV_DAYS, np.log(O["goal"] / prev_g), np.nan)
        O = O.sort_values(["code", "o"])
        groups = {c: g for c, g in O.groupby("code")}
        n_rep = np.zeros(len(u))
        up = np.full(len(u), np.nan)
        tpr = np.full(len(u), np.nan)
        cov = np.zeros(len(u))
        close = u["close"].astype(float).to_numpy()
        for c, idx in u.groupby("code").indices.items():
            g = groups.get(c)
            if g is None:
                continue
            D, G, Rv = g["o"].to_numpy(), g["goal"].to_numpy(float), g["rev"].to_numpy(float)
            q = u["o"].to_numpy()[idx]
            hi = np.searchsorted(D, q, side="right")
            lo = np.searchsorted(D, q - OPN_DAYS, side="right")
            lc = np.searchsorted(D, q - COVER_DAYS, side="right")
            for k, i in enumerate(idx):
                a, b = lo[k], hi[k]
                n_rep[i] = b - a
                cov[i] = float(hi[k] > lc[k])
                if b > a:
                    if close[i] > 0:
                        up[i] = float(np.median(G[a:b])) / close[i] - 1
                    r = Rv[a:b]
                    r = r[~np.isnan(r)]
                    if len(r):
                        tpr[i] = float(r.mean())
        F["est_n_rep"] = np.log1p(n_rep)
        F["est_upside"] = np.clip(up, -2, 2)
        F["est_tp_rev"] = tpr
        F["bin_est_cover"] = cov
    for c in ("bin_est_turn_up", "bin_est_turn_down", "bin_est_cover"):
        F[c] = F[c].fillna(0.0)
    if F["est_n_rep"].isna().all():
        F["est_n_rep"] = 0.0
    F["code"], F["date"] = u["code"], u["date"]
    out = P.merge(F, on=["code", "date"], how="left")
    return out[EST_FEATS].astype(float)


# ───────────── 비교 ─────────────
def study(engine, T, Fin, Est, log=print):
    """한 전략 → (해별 표: arm 별 top1·top·ic, 요약)."""
    import fin_score_study as FS
    import strength_model as SM
    from disc_strategy_study import _ic, _top_mean
    T = T[T["net_pct"].notna()].reset_index(drop=True)
    T = pd.concat([T, Fin.reset_index(drop=True).iloc[:len(T)], Est.reset_index(drop=True).iloc[:len(T)]], axis=1)
    base = SM._feats()[0]
    feats = {k: base + sum(({"FIN": FS.FIN_FEATS, "EST": EST_FEATS}[x] for x in v), []) for k, v in ARMS.items()}
    y = T["net_pct"].to_numpy(float)
    yrs = T["year"].astype(str)
    rows = []
    for Y in sorted(yrs.unique()):
        if Y < FROM_YEAR:
            continue
        tr, te = T[yrs < Y], (yrs == Y).to_numpy()
        if te.sum() < 30:
            continue
        ms = {k: SM.fit(tr, f) for k, f in feats.items()}
        if not all(ms.values()):
            continue
        yy, dd = y[te], T.loc[te, "date"].astype(str).to_numpy()
        r = {"engine": engine, "year": Y, "n": int(te.sum()), "all": float(np.mean(yy)),
             "cover_est": round(float((T.loc[te, "bin_est_cover"] > 0).mean()), 3),
             "cover_prelim": round(float(T.loc[te, "est_op_yoy"].notna().mean()), 3)}
        for k, m in ms.items():
            s = SM.score_frame(T[te], m)
            r[f"top1_{k}"], r[f"top_{k}"], r[f"ic_{k}"] = FS._day_top1(s, yy, dd), _top_mean(s, yy), _ic(s, yy)
        r["n_est_feat"] = sum(1 for f in ms["est"]["ic"] if f in EST_FEATS)
        rows.append(r)
    R = pd.DataFrame(rows)
    full = SM.fit(T, feats["both"])
    kept = {f: round(v, 4) for f, v in (full or {}).get("ic", {}).items() if f in EST_FEATS + FS.FIN_FEATS}
    s = {"engine": engine, "years": int(len(R)), "kept": kept}
    for a, b, _ in COMPARE:
        if len(R):
            d = (R[f"top1_{a}"] - R[f"top1_{b}"]).dropna()
            s[f"d_{a}_{b}"] = round(float(d.mean()), 3) if len(d) else np.nan
            s[f"win_{a}_{b}"] = f"{int((d > 0).sum())}/{len(d)}"
            s[f"dic_{a}_{b}"] = round(float((R[f"ic_{a}"] - R[f"ic_{b}"]).mean()), 4)
            s[f"dtop_{a}_{b}"] = round(float((R[f"top_{a}"] - R[f"top_{b}"]).mean()), 3)
    if len(R):
        for k in ARMS:
            s[f"top1_{k}"] = round(float(R[f"top1_{k}"].mean()), 3)
        s["cover_est"] = round(float(R["cover_est"].mean()), 3)
        s["cover_prelim"] = round(float(R["cover_prelim"].mean()), 3)
    return R, s


def judge(BS, col):
    """전략 간 · 묶음 간 95% 구간 → 판정(§189 와 같은 틀)."""
    import rule_lab as RL
    g = BS[["engine", col]].dropna()
    if len(g) < 3:
        return {"verdict": "표본 부족", "n": int(len(g))}
    v = RL.verdict_over(g[col].tolist())
    f = RL.verdict_over(g.groupby(g["engine"].map(RL.family))[col].mean().tolist())
    if v.get("lo95", -1) > 0 and f.get("lo95", -1) > 0:
        vd = "도움"
    elif v.get("hi95", 1) < 0 and f.get("hi95", 1) < 0:
        vd = "해로움"
    else:
        vd = "구별 안 됨"
    return {"verdict": vd, "strat": v, "family": f}


def run(tables=None, fin=None, px=None, prelim=None, opinions=None, real=None, out_dir=None, log=print):
    import warnings
    warnings.filterwarnings("ignore", message=".*constant.*")
    warnings.filterwarnings("ignore", category=RuntimeWarning)
    import dart_trade_check as TC
    import disc_strategy_study as DSS
    import fin_score_study as FS
    import fin_trade_check as FT
    out_dir = out_dir or OUT_DIR
    os.makedirs(out_dir, exist_ok=True)
    tables = DSS.load_tables() if tables is None else tables
    fin = FT.load_fin() if fin is None else fin
    pit = FT.point_in_time(fin)
    if px is None:
        from strategies.daily_loader import load_macro_daily
        px = load_macro_daily()[["code", "date", "close", "market_cap"]]
        px = px.assign(code=px["code"].astype(str).str.zfill(6), date=px["date"].astype(str))
    prelim = load_prelim(log=log) if prelim is None else prelim
    opinions = load_opinions() if opinions is None else opinions
    real = TC.real_engines() if real is None else real
    log(f"[est-score] 전략 {len(tables)}개 · 잠정실적(분기) {len(prelim):,}건 · 투자의견 {len(opinions):,}건 · "
        f"의견 종목 {opinions['code'].nunique() if len(opinions) else 0:,}")
    mcap = px[["code", "date", "market_cap"]]
    yr, summ = [], []
    for i, (e, T) in enumerate(tables.items(), 1):
        try:
            T = T[T["net_pct"].notna()].reset_index(drop=True)
            pairs = T[["code", "date"]]
            R, s = study(e, T, FS.fin_features(pairs, pit, mcap), est_features(pairs, prelim, opinions, px))
        except Exception as ex:
            R, s = pd.DataFrame(), {"engine": e, "err": f"{type(ex).__name__}: {str(ex)[:80]}"}
        yr.append(R)
        summ.append(s)
        log(f"  ({i}/{len(tables)}) {e}: 1등 지금 {s.get('top1_base')} · 재무 {s.get('top1_fin')} · 추정치 {s.get('top1_est')} · "
            f"합침 {s.get('top1_both')} · 의견 있는 매매 {s.get('cover_est')} {s.get('err', '')}")
    BY = pd.concat([r for r in yr if len(r)], ignore_index=True) if any(len(r) for r in yr) else pd.DataFrame()
    BS = pd.DataFrame(summ)
    BY.to_csv(os.path.join(out_dir, "est_score_years.csv"), index=False, encoding="utf-8-sig")
    BS.assign(kept=BS.get("kept", pd.Series(dtype=object)).astype(str)).to_csv(
        os.path.join(out_dir, "est_score_summary.csv"), index=False, encoding="utf-8-sig")
    verdicts = {lab: judge(BS, f"d_{a}_{b}") if f"d_{a}_{b}" in BS else {"verdict": "결과 없음"} for a, b, lab in COMPARE}
    md = report(BS, BY, verdicts, real)
    with open(os.path.join(out_dir, "report8.md"), "w", encoding="utf-8") as f:
        f.write(md)
    log(md)
    return BS, verdicts


def report(BS, BY, verdicts, real):
    import disc_strategy_study as DSS
    L = [f"# 추정치(잠정실적·투자의견)를 강도 점수에 넣으면 — {datetime.now():%Y-%m-%d %H:%M}", "",
         "해마다 그 이전 해만으로 학습 · '1등' = 같은 날 후보 중 점수 1등만 샀다면 평균 수익(%) · 판정 기준은 2026-12-30 에 미리 정함.",
         "판정: 전략마다 1등 평균 차이 → 전략 간 · 묶음 간 95% 구간이 모두 0 위 '도움' · 모두 아래 '해로움' · 그 밖 '구별 안 됨'.", "",
         "| 비교 | 판정 | 전략 수 | 1등 차이 평균(%p) | 95% 구간(전략) | 95% 구간(묶음) | 플러스 비율 |", "|---|---|---|---|---|---|---|"]
    for lab, v in verdicts.items():
        s, f = v.get("strat") or {}, v.get("family") or {}
        L.append(f"| {lab} | **{v.get('verdict')}** | {s.get('n', '-')} | {s.get('mean', '-')} | {s.get('lo95', '-')} ~ {s.get('hi95', '-')} | "
                 f"{f.get('lo95', '-')} ~ {f.get('hi95', '-')} (n {f.get('n', '-')}) | {s.get('pos_share', '-')}% |")
    if len(BS) and "dic_fin_base" in BS:
        L += ["", "참고(판정 아님) — IC 차이 평균: " + " · ".join(
            f"{lab} {BS[f'dic_{a}_{b}'].mean():+.4f}" for a, b, lab in COMPARE if f"dic_{a}_{b}" in BS) +
            " · 상위 30% 차이 평균: " + " · ".join(f"{lab} {BS[f'dtop_{a}_{b}'].mean():+.3f}" for a, b, lab in COMPARE if f"dtop_{a}_{b}" in BS)]
    if len(BY):
        cv = BY.groupby("year")[["cover_est", "cover_prelim"]].mean().round(3)
        L += ["", "해별 자료가 있는 매매 비율(전략 평균): " + " · ".join(
            f"{y} 의견 {r.cover_est:.0%}/잠정 {r.cover_prelim:.0%}" for y, r in cv.iterrows())]
    if len(BS) and "d_est_base" in BS:
        cols = [c for c in ["engine", "years", "top1_base", "top1_fin", "top1_est", "top1_both", "d_fin_base", "d_est_base",
                            "win_est_base", "d_both_fin", "win_both_fin", "cover_est", "cover_prelim", "kept"] if c in BS.columns]
        V = BS.assign(engine=[f"**{x}**" if x in real else x for x in BS["engine"]],
                      kept=BS.get("kept", pd.Series(dtype=object)).astype(str)).sort_values("d_est_base", ascending=False)
        L += ["", "## 전략별", ""] + DSS._md(V, cols) + \
             ["", "굵게 = 본계좌 전략(전략 하나는 판정에 안 씀). kept = 전체 기간 '합침' 학습에서 남은 재무·추정치 지표와 IC(부호 = 방향)."]
    return "\n".join(L)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    os.chdir(HERE)
    if "--force" not in argv:
        try:
            import market_calendar as MC
            if MC.heavy_start_blocked():
                print(f"[skip] 무거운 작업 시간 제한 — {MC.heavy_hours_text()} (강행: --force)")
                return 0
        except Exception:
            pass
    try:
        run()
    except Exception as e:
        print(f"[ERROR] {type(e).__name__}: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
