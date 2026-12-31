# -*- coding: utf-8 -*-
"""
strategy_robust.py — [§197] 전 전략 '혼자서도 꾸준한가' — 미리 정한 설정 하나로 한 번, 엄격하게. 주문 없음 · 연구용.

  python strategy_robust.py          # → db/strategy_robust/report.md · result.json · years.csv

왜: 백테스트 탭 48번(10-18~12-31)은 기간·기준을 바꿔 가며 돌려 1등이 매번 바뀌고, 운 검사(SPA)도 거의 '구별 안 됨'.
  그중 h52w_for3d_mkt · for_high20_mkt 가 거의 모든 기간 상위였다. 이게 진짜 꾸준함인지, 기간 고르기의 운인지 한 번에 가른다.
설정(미리 정함, 2026-12-31 — 결과 보고 안 바꿈):
  · 매매 = 엔진 기본 청산(db/strength_v2/*_train.pkl — 신호 다음 날 시가 진입 · 그 전략 기본 보유일), 2021~2026.
  · 3칸 단독 계좌, 같은 날은 점수 높은 순(하루 상위 2×칸), 해마다 새로 시작(combo_exit_sweep.sim_year — rule_lab 과 같은 장부).
  · 점수 = 해 Y 는 Y 이전 해만으로 학습한 강도 v2(워크포워드). 기준 점수 없음(점수는 순서에만).
  · 흔들기 30번: 매번 무작위 10% 후보를 빼고 다시 → 연복리 10번째 백분위(p10) = 경로 운을 뺀 '나쁜 쪽' 성적.
판정 '꾸준함'(미리 정함 — 모두 만족):
  ① 6해 중 플러스 ≥ 4  ② 앞(2021~23) · 뒤(2024~26) 연복리 둘 다 플러스  ③ 흔들기 p10 연복리 > 0
  — 59개를 한꺼번에 보므로 우연히 넘는 전략도 섞일 수 있다(아래 '가짜 전략' 대조로 그 수를 가늠).
가짜 전략 대조: 각 전략과 '같은 날 사고 같은 날 파는' 매매를 종목만 무작위로 바꾼 장부(그날 거래된 아무 종목 — 고르는 힘 0,
  시장 흐름·보유 기간·매매 수는 그대로)를 같은 판정에 넣어 몇 개가 '꾸준함'으로 나오는지(20번) — 진짜 통과 수가 이보다
  확실히 많아야(가짜의 95% 위) 의미. 오름장 덕에 아무 종목이나 통과하는 몫을 가늠한다. 전략별로는 '가짜 대비 연복리'(진짜 − 가짜 평균)도.
다음(§198): '꾸준함' 전략만 본계좌 실제 설정 · 합친 계좌(real_mix_check)로 넣기/바꾸기 + 무작위 대조.
"""
import json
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

OUT_DIR = os.path.join(HERE, "db", "strategy_robust")
FROM_YEAR = "2021"
EARLY = ("2021", "2022", "2023")
SLOTS = 3
PERTURB = 30
DROP = 0.10
FAKE_N = 20
MIN_POS_YEARS = 4
SEED = 197


def wf_score(T):
    """해 Y 매매 → Y 이전 해만으로 학습한 강도 v2 점수(없으면 NaN)."""
    import strength_model as SM
    base = SM._feats()[0]
    sc = np.full(len(T), np.nan)
    yrs = T["year"].astype(str)
    for Y in sorted(yrs.unique()):
        if Y < FROM_YEAR:
            continue
        te = (yrs == Y).to_numpy()
        m = SM.fit(T[(yrs < Y).to_numpy()], base)
        if m:
            sc[te] = SM.score_frame(T[te], m)
    return sc


def _cagr(yv, years=None):
    ys = [y for y in sorted(yv) if years is None or str(y) in years]
    if not ys:
        return np.nan
    comp = float(np.prod([1 + yv[y][0] / 100 for y in ys]))
    return (comp ** (1 / len(ys)) - 1) * 100


def evaluate(entry, exit_, code, net, score, rng, perturb=PERTURB):
    """→ dict(cagr, early, late, years{}, pos_years, mdd, p10, p50)."""
    import rule_lab as RL
    yv = RL.account(entry, exit_, code, net, score, slots=SLOTS)
    out = {"cagr": _cagr(yv), "early": _cagr(yv, EARLY), "late": _cagr(yv, [str(y) for y in yv if str(y) not in EARLY]),
           "years": {str(y): round(v[0], 1) for y, v in yv.items()}, "pos_years": sum(1 for v in yv.values() if v[0] > 0),
           "n_years": len(yv), "mdd": float(np.mean([v[1] for v in yv.values()])) if yv else np.nan,
           "n_buy": int(sum(v[2] for v in yv.values()))}
    keys = np.array([f"{c}|{e}" for c, e in zip(code, entry)], object)
    uk = np.unique(keys)
    cs = []
    for _ in range(int(perturb)):
        drop = set(rng.choice(uk, size=int(round(len(uk) * DROP)), replace=False).tolist()) if len(uk) else set()
        k = np.array([x not in drop for x in keys], bool)
        cs.append(_cagr(RL.account(entry[k], exit_[k], code[k], net[k], score[k], slots=SLOTS)))
    cs = np.array([c for c in cs if c == c], float)
    out["p10"] = float(np.percentile(cs, 10)) if len(cs) else np.nan
    out["p50"] = float(np.percentile(cs, 50)) if len(cs) else np.nan
    return out


def steady(r):
    return bool(r.get("n_years", 0) >= 5 and r["pos_years"] >= MIN_POS_YEARS and r["early"] > 0 and r["late"] > 0 and r["p10"] > 0)


def arrays(T, score):
    T = T.reset_index(drop=True)
    k = (T["year"].astype(str) >= FROM_YEAR).to_numpy() & T["net_pct"].notna().to_numpy()
    return (T.loc[k, "entry_date"].astype(int).to_numpy(np.int64), T.loc[k, "exit_date"].astype(int).to_numpy(np.int64),
            T.loc[k, "code"].astype(str).str.zfill(6).to_numpy(object), T.loc[k, "net_pct"].astype(float).to_numpy(),
            score[k], T.loc[k, "year"].astype(str).to_numpy())


def random_pick_net(en, ex, panel, cost_fn, rng, tries=6):
    """같은 진입일 시가 · 같은 청산일 종가로 무작위 종목을 산 수익(%) — 두 날 가격이 있는 종목 중에서. 못 찾으면 NaN."""
    O, C = panel
    dates = O.index.to_numpy().astype(str)
    di = {d: i for i, d in enumerate(dates)}
    Ov, Cv = O.to_numpy(float), C.to_numpy(float)
    ie = np.array([di.get(str(d), -1) for d in en])
    ix = np.array([di.get(str(d), -1) for d in ex])
    out = np.full(len(en), np.nan)
    todo = np.flatnonzero((ie >= 0) & (ix >= 0))
    for _ in range(tries):
        if not len(todo):
            break
        j = rng.integers(0, Ov.shape[1], size=len(todo))
        o, c = Ov[ie[todo], j], Cv[ix[todo], j]
        ok = (o > 0) & (c > 0)
        out[todo[ok]] = (c[ok] / o[ok] - 1) * 100
        todo = todo[~ok]
    cost = np.array([cost_fn(str(d)) for d in ex])
    return out - cost


def run(tables=None, real=None, perturb=PERTURB, fake_n=FAKE_N, out_dir=None, log=print, panel=None, cost_fn=None):
    import warnings
    warnings.filterwarnings("ignore", message=".*constant.*")
    warnings.filterwarnings("ignore", category=RuntimeWarning)
    import dart_trade_check as TC
    import disc_strategy_study as DSS
    out_dir = out_dir or OUT_DIR
    os.makedirs(out_dir, exist_ok=True)
    tables = DSS.load_tables() if tables is None else tables
    real = TC.real_engines() if real is None else real
    if panel is None and fake_n:
        from strategies.daily_loader import load_macro_daily
        px = load_macro_daily(start_date=f"{int(FROM_YEAR) - 1}1201")[["code", "date", "open", "close"]]
        px = px.assign(code=px["code"].astype(str).str.zfill(6), date=px["date"].astype(str))
        P3 = DSS.price_panel(px)
        panel = (P3[0], P3[1])
        del px
    if cost_fn is None:
        import strategy_engine as E
        from strategies._swing_base import trade_cost_pct
        cost_fn = lambda d: trade_cost_pct(E.DEFAULT_COSTS, d)      # noqa: E731
    rng = np.random.default_rng(SEED)
    rows, fake_pass = [], np.zeros(int(fake_n))
    for i, (e, T) in enumerate(tables.items(), 1):
        try:
            sc = wf_score(T)
            en, ex, cd, nt, s, yr = arrays(T, sc)
            if not len(en):
                continue
            r = evaluate(en, ex, cd, nt, s, rng, perturb)
            r.update(strategy=e, real=e in real, steady=steady(r))
            rows.append(r)
            fc = []
            for f in range(int(fake_n)):                 # 가짜: 같은 날 사고 팔되 종목은 무작위
                nf = random_pick_net(en, ex, panel, cost_fn, rng)
                k = ~np.isnan(nf)
                fr = evaluate(en[k], ex[k], cd[k], nf[k], s[k], rng, perturb=max(5, perturb // 6))
                fake_pass[f] += steady(fr)
                fc.append(fr["cagr"])
            r["fake_cagr"] = float(np.nanmean(fc)) if fc else np.nan
            r["vs_fake"] = r["cagr"] - r["fake_cagr"] if fc else np.nan
            log(f"  ({i}/{len(tables)}) {e}: 연복리 {r['cagr']:+.1f}% · 앞 {r['early']:+.1f} · 뒤 {r['late']:+.1f} · "
                f"플러스 해 {r['pos_years']}/{r['n_years']} · 흔들기 p10 {r['p10']:+.1f} → {'꾸준함' if r['steady'] else '-'}", flush=True)
        except Exception as ex_:
            log(f"  ({i}/{len(tables)}) {e}: 실패 {type(ex_).__name__}: {str(ex_)[:120]}")
    R = pd.DataFrame(rows)
    n_pass = int(R["steady"].sum()) if len(R) else 0
    fake = {"mean": round(float(fake_pass.mean()), 2) if fake_n else None,
            "p95": float(np.percentile(fake_pass, 95)) if fake_n else None, "max": float(fake_pass.max()) if fake_n else None}
    if not n_pass:
        verdict = "꾸준한 전략 없음"
    elif fake_n and n_pass > (fake["p95"] or 0):
        verdict = "진짜 통과가 가짜보다 확실히 많음"
    else:
        verdict = "가짜 전략과 구별 안 됨(통과 전략도 운·오름장 덕일 수 있음)"
    out = {"made": datetime.now().strftime("%Y-%m-%d %H:%M"), "slots": SLOTS, "perturb": perturb, "drop": DROP,
           "n": int(len(R)), "n_steady": n_pass, "fake": fake, "verdict": verdict,
           "steady": R.loc[R["steady"], "strategy"].tolist() if len(R) else [], "rows": rows}
    with open(os.path.join(out_dir, "result.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1, default=float)
    if len(R):
        Y = pd.DataFrame([dict(strategy=r["strategy"], **r["years"]) for r in rows])
        Y.to_csv(os.path.join(out_dir, "years.csv"), index=False, encoding="utf-8-sig")
    md = report(out, R)
    with open(os.path.join(out_dir, "report.md"), "w", encoding="utf-8") as f:
        f.write(md)
    log(md)
    return out


def report(out, R):
    L = [f"# 전 전략 혼자서도 꾸준한가 — {out['made']}", "",
         f"엔진 기본 청산 · {out['slots']}칸 단독 · 2021~ · 같은 날 워크포워드 강도 v2 높은 순 · 흔들기 {out['perturb']}번(무작위 {int(out['drop'] * 100)}% 빼기).",
         f"꾸준함(미리 정함) = 플러스 해 ≥ {MIN_POS_YEARS}/6 · 앞(2021~23)·뒤(2024~26) 연복리 둘 다 + · 흔들기 p10 연복리 > 0.", "",
         f"**꾸준함 {out['n_steady']}개 / {out['n']}개** · 가짜 전략(같은 날 사고팔되 종목은 무작위) 통과 수 평균 {out['fake']['mean']} "
         f"(95% {out['fake']['p95']}, 최대 {out['fake']['max']}) → **{out['verdict']}**", ""]
    if len(R):
        R = R.sort_values(["steady", "p10"], ascending=[False, False])
        yrs = sorted({y for r in out["rows"] for y in r["years"]})
        L.append("| 전략 | 꾸준함 | 연복리 | 가짜 대비 | 앞 | 뒤 | 흔들기 p10 | 플러스 해 | 해 평균 MDD | " + " | ".join(yrs) + " |")
        L.append("|---|---|---|---|---|---|---|---|---|" + "---|" * len(yrs))
        for r in R.itertuples():
            nm = f"**{r.strategy}**" if r.real else r.strategy
            vf = getattr(r, "vs_fake", float("nan"))
            L.append(f"| {nm} | {'✔' if r.steady else ''} | {r.cagr:+.1f}% | {vf:+.1f} | {r.early:+.1f} | {r.late:+.1f} | {r.p10:+.1f} | "
                     f"{r.pos_years}/{r.n_years} | {r.mdd:.1f} | " + " | ".join(f"{r.years.get(y, float('nan')):+.1f}" for y in yrs) + " |")
        L += ["", "굵게 = 본계좌 전략. 엔진 기본 청산·단독 계좌라 본계좌(실제 보유일·익절·칸 나눔) 성적이 아님 — 다음 단계(§198)에서 실제 설정으로 확인."]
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
