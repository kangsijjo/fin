# -*- coding: utf-8 -*-
"""
rule_lab.py — [§188] 규칙 공용 검증기: 전 전략 × 규칙 × 5년(2021~) 계좌 시뮬, 짝지은 흔들기로 운을 줄여 비교. 주문 없음 · 연구용.

  python rule_lab.py --quick                 # 본계좌 3전략 · 흔들기 10번 — 몇 분 (지금 바로 확인용)
  python rule_lab.py                         # 전 전략 · 흔들기 30번 — 주말용(몇 시간)
  python rule_lab.py --rules fin_score,disc_virtual --strategies rsi_vol,gc_for3d --perturb 20
  출력: db/rule_lab/report.md · result.json · per_strategy.csv

계좌(전략마다 따로): 칸 SLOTS(3) · 신호 다음 날 진입(엔진 매매 그대로) · 남은 현금 ÷ 남은 칸 · 보유 종목 재매수 안 함 ·
  같은 날은 점수 높은 순(하루 상위 2×칸) · 해마다 새로 시작 → 해별 수익·MDD, 연복리 = 해별 수익의 기하평균. (combo_exit_sweep.sim_year)
점수: 해 Y 매매는 'Y 이전 해만으로' 학습한 강도 v2 점수로 고른다(미래 정보 없음) — 규칙이 점수를 바꾸면(fin_score) 그 점수도 같은 방식.
짝지은 흔들기(운 줄이기, §186): 매번 같은 무작위 10% 의 후보를 두 장부(지금 · 규칙)에서 똑같이 빼고 연복리 차이를 잰다 → PERTURB 번 평균.
  풀 계좌는 몇 건 차이에 ±5~10%p 흔들려서, 한 번 비교로는 규칙 효과인지 경로 운인지 모른다.
규칙(RULES — 함수 하나씩, 더 넣기 쉬움):
  disc_buy_skip  매수 전 공시 감점(유상증자·결정 철회·전환청구권 행사, 신호일까지 7일) → 안 삼          (§167)
  disc_buy_bonus 매수 전 자사주 취득 → 같은 날 맨 앞                                                     (§180)
  disc_hold_sell 보유 중 전환청구권 행사·결정 철회 → 다음 거래일 종가 매도                               (§179·§181)
  disc_hold_ext  보유 중 자사주 취득 → 만기 10거래일 연장(한 번)                                         (§180)
  disc_virtual   위 넷 함께(= 공시 가상매매)
  fin_skip       재무 없음 · 자본잠식(부분) → 안 삼                                                     (§185)
  fin_score      강도 v2 + 재무 지표 6개로 다시 학습한 점수로 고름                                       (§187)
  all            disc_virtual + fin_score
  청산을 바꾸는 규칙은 일봉(매수일 시가 진입 · 종가 청산)으로 다시 계산 — 엔진 수익과 0.5%p 넘게 다른 매매(손절 등)는 바꾸지 않음.
판정(미리 정함, 2026-12-30): 전략마다 '짝지은 차이 평균'(연복리 %p) → 전략들 평균과 95% 구간(전략 간 t)
  · 구간 아래 끝 > 0 → '효과 있음' · 위 끝 < 0 → '해로움' · 그 밖 '구별 안 됨'. 본계좌 전략은 따로 표시(전략 하나는 판정 안 함).
"""
import argparse
import json
import os
import sys
import time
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

OUT_DIR = os.path.join(HERE, "db", "rule_lab")
FROM_YEAR = "2021"
SLOTS = 3
PERTURB = 30
DROP = 0.10
PRICE_TOL = 0.5
SEED = 188
RULE_NAMES = ["disc_buy_skip", "disc_buy_bonus", "disc_hold_sell", "disc_hold_ext", "disc_virtual",
              "fin_skip", "fin_score", "all"]


# ───────────── 계좌 ─────────────
def account(entry, exit_, code, net, score, slots=SLOTS):
    """→ {해: (수익%, MDD%, 매수 수)}."""
    import combo_exit_sweep as CX
    if not len(entry):
        return {}
    e = np.asarray(entry, np.int64)
    s = np.where(np.isnan(score), -1e9, np.asarray(score, float))
    o = np.lexsort((-s, e))
    e, x, c, n = e[o], np.asarray(exit_, np.int64)[o], np.asarray(code, object)[o], np.asarray(net, float)[o]
    rank = pd.Series(e).groupby(e).cumcount().to_numpy()
    k = rank < 2 * slots
    e, x, c, n = e[k], x[k], c[k], n[k]
    yr = e // 10000
    out = {}
    for y in sorted(set(yr.tolist())):
        a, b = int(np.searchsorted(yr, y, "left")), int(np.searchsorted(yr, y, "right"))
        out[y] = CX.sim_year(e[a:b].tolist(), x[a:b].tolist(), c[a:b].tolist(), n[a:b].tolist(), slots)
    return out


def cagr(yv):
    if not yv:
        return np.nan
    comp = float(np.prod([1 + v[0] / 100 for v in yv.values()]))
    return (comp ** (1 / len(yv)) - 1) * 100


# ───────────── 준비 ─────────────
class Ctx:
    """전략 하나의 매매(2021~) + 지금 점수 + 규칙에 필요한 표시들."""

    def __init__(self, engine, T, rules_ev, pit, mcap, panel, cost_fn, need_fin_score):
        import disc_rules as DR
        import strength_model as SM
        T = T[T["net_pct"].notna()].reset_index(drop=True)
        T["year"] = T["year"].astype(str)
        self.engine = engine
        # 점수: 해마다 그 이전 해만으로 학습
        base = SM._feats()[0]
        F = None
        if need_fin_score:
            import fin_score_study as FS
            F = FS.fin_features(T[["code", "date"]].astype(str), pit, mcap)
            T = pd.concat([T, F.reset_index(drop=True)], axis=1)
        sc_b = np.full(len(T), np.nan)
        sc_a = np.full(len(T), np.nan)
        for Y in sorted(T["year"].unique()):
            if Y < FROM_YEAR:
                continue
            tr, te = T[T["year"] < Y], (T["year"] == Y).to_numpy()
            mb = SM.fit(tr, base)
            if mb:
                sc_b[te] = SM.score_frame(T[te], mb)
            if need_fin_score:
                import fin_score_study as FS
                ma = SM.fit(tr, base + FS.FIN_FEATS)
                if ma:
                    sc_a[te] = SM.score_frame(T[te], ma)
        keep = (T["year"] >= FROM_YEAR).to_numpy()
        T = T[keep].reset_index(drop=True)
        self.score = sc_b[keep]
        self.score_fin = sc_a[keep] if need_fin_score else None
        self.code = T["code"].astype(str).str.zfill(6).to_numpy(object)
        self.sig = T["date"].astype(str).to_numpy()
        self.entry = T["entry_date"].astype(int).to_numpy(np.int64)
        self.exit = T["exit_date"].astype(int).to_numpy(np.int64)
        self.net = T["net_pct"].astype(float).to_numpy()
        self.keys = np.array([f"{c}|{d}" for c, d in zip(self.code, self.sig)], object)
        # 공시 표시
        R = DR.Rules(rules_ev or {})
        b = [R.buy(c, d) for c, d in zip(self.code, self.sig)]
        self.buy_disc = np.array([x[0] for x in b], int)
        # 보유 중 공시 → 바꾼 청산
        self.sell_exit, self.sell_net = self.exit.copy(), self.net.copy()
        self.ext_exit, self.ext_net = self.exit.copy(), self.net.copy()
        O, C, _M = panel
        dates = O.index.to_numpy().astype(str)
        di = {d: i for i, d in enumerate(dates)}
        col = {c: j for j, c in enumerate(O.columns)}
        Ov, Cv = O.to_numpy(float), C.to_numpy(float)
        for i in range(len(self.code)):
            j = col.get(self.code[i])
            ie, ix = di.get(str(self.entry[i])), di.get(str(self.exit[i]))
            if j is None or ie is None or ix is None:
                continue
            o_in, c_out = Ov[ie, j], Cv[ix, j]
            if not (o_in > 0 and c_out > 0):
                continue
            if abs((c_out / o_in - 1) * 100 - cost_fn(dates[ix]) - self.net[i]) > PRICE_TOL:
                continue
            hb = R.hold_bad(self.code[i], str(self.entry[i]), dates[ix - 1] if ix > 0 else str(self.entry[i]))
            if hb:
                k = int(np.searchsorted(dates, hb[0], side="right"))
                if k < ix and Cv[k, j] > 0:
                    self.sell_exit[i] = int(dates[k])
                    self.sell_net[i] = (Cv[k, j] / o_in - 1) * 100 - cost_fn(dates[k])
            hg = R.hold_good(self.code[i], str(self.entry[i]), dates[ix - 1] if ix > 0 else str(self.entry[i]))
            if hg and ix + DR.EXT_DAYS < len(dates) and Cv[ix + DR.EXT_DAYS, j] > 0:
                self.ext_exit[i] = int(dates[ix + DR.EXT_DAYS])
                self.ext_net[i] = (Cv[ix + DR.EXT_DAYS, j] / o_in - 1) * 100 - cost_fn(dates[ix + DR.EXT_DAYS])
        # 재무 거르기 표시(§185 와 같은 판정: 신호일까지 접수된 가장 최근 보고서)
        self.fin_bad = np.zeros(len(self.code), bool)
        if pit is not None:
            import fin_trade_check as FT
            u = pd.DataFrame({"code": self.code, "sig_date": self.sig}).drop_duplicates().reset_index(drop=True)
            m = FT.label(FT.attach(u, pit))
            bad = set(map(tuple, m.loc[m["g_재무없음"] | m["g_자본잠식(부분)"], ["code", "sig_date"]].astype(str).to_numpy()))
            self.fin_bad = np.array([(c, d) in bad for c, d in zip(self.code, self.sig)], bool)

    def arm(self, rule):
        """규칙 → (진입, 청산, 종목, 수익, 점수, 쓸 행 bool)."""
        x, n, s = self.exit.copy(), self.net.copy(), self.score.copy()
        use = np.ones(len(self.code), bool)
        parts = {"disc_virtual": ["disc_buy_skip", "disc_buy_bonus", "disc_hold_sell", "disc_hold_ext"],
                 "all": ["disc_buy_skip", "disc_buy_bonus", "disc_hold_sell", "disc_hold_ext", "fin_score"]}.get(rule, [rule])
        if "fin_score" in parts and self.score_fin is not None:
            s = self.score_fin.copy()
        if "disc_hold_ext" in parts:                        # 연장 먼저, 감점 매도가 있으면 그쪽이 이김
            ch = self.ext_exit != self.exit
            x[ch], n[ch] = self.ext_exit[ch], self.ext_net[ch]
        if "disc_hold_sell" in parts:
            ch = self.sell_exit != self.exit
            x[ch], n[ch] = self.sell_exit[ch], self.sell_net[ch]
        if "disc_buy_skip" in parts:
            use &= self.buy_disc >= 0
        if "disc_buy_bonus" in parts:
            s = np.where(self.buy_disc > 0, np.nan_to_num(s, nan=0.0) + 1000.0, s)
        if "fin_skip" in parts:
            use &= ~self.fin_bad
        return self.entry, x, self.code, n, s, use

    def counts(self):
        return {"trades": int(len(self.code)), "buy_skip": int((self.buy_disc < 0).sum()), "buy_bonus": int((self.buy_disc > 0).sum()),
                "hold_sell": int((self.sell_exit != self.exit).sum()), "hold_ext": int((self.ext_exit != self.exit).sum()),
                "fin_bad": int(self.fin_bad.sum())}


def compare(ctx, rules, perturb, drop=DROP, seed=SEED):
    """→ {규칙: {'d0': 흔들기 없는 차이, 'diffs': [짝지은 차이...], 'base0', 'rule0'}}."""
    rng = np.random.default_rng(seed)
    uk = np.unique(ctx.keys)
    masks = [np.ones(len(ctx.keys), bool)]
    for _ in range(int(perturb)):
        dropk = set(rng.choice(uk, size=int(round(len(uk) * drop)), replace=False).tolist())
        masks.append(np.array([k not in dropk for k in ctx.keys], bool))
    out = {}
    base_c = []
    e0, x0, c0, n0, s0, u0 = ctx.arm("none")
    for m in masks:
        k = m & u0
        base_c.append(cagr(account(e0[k], x0[k], c0[k], n0[k], s0[k])))
    for r in rules:
        e, x, c, n, s, u = ctx.arm(r)
        rc = []
        for m in masks:
            k = m & u
            rc.append(cagr(account(e[k], x[k], c[k], n[k], s[k])))
        d = np.array(rc) - np.array(base_c)
        out[r] = {"base0": round(float(base_c[0]), 2), "rule0": round(float(rc[0]), 2), "d0": round(float(d[0]), 2),
                  "d_mean": round(float(np.nanmean(d[1:])), 2) if len(d) > 1 else round(float(d[0]), 2),
                  "d_pos": round(float(np.nanmean(d[1:] > 0) * 100), 0) if len(d) > 1 else None}
    return out


def verdict_over(strat_means):
    v = np.array([x for x in strat_means if x == x], float)
    if len(v) < 3:
        return {"n": int(len(v)), "verdict": "전략 수 부족(본계좌만이면 판정 안 함)",
                "mean": round(float(v.mean()), 2) if len(v) else None}
    m, se = float(v.mean()), float(v.std(ddof=1) / np.sqrt(len(v)))
    lo, hi = m - 1.96 * se, m + 1.96 * se
    vd = "효과 있음" if lo > 0 else ("해로움" if hi < 0 else "구별 안 됨")
    return {"n": int(len(v)), "mean": round(m, 2), "lo95": round(lo, 2), "hi95": round(hi, 2),
            "pos_share": round(float((v > 0).mean() * 100), 0), "verdict": vd}


# ───────────── 실행 ─────────────
def run(strategies=None, rules=None, perturb=PERTURB, tables=None, events=None, fin=None, mcap=None, px=None, real=None,
        out_dir=None, log=print):
    import warnings
    warnings.filterwarnings("ignore", message=".*constant.*")
    warnings.filterwarnings("ignore", category=RuntimeWarning)
    import dart_trade_check as TC
    import disc_rules as DR
    import disc_strategy_study as DSS
    import fin_trade_check as FT
    import strategy_engine as E
    from strategies._swing_base import trade_cost_pct
    t0 = time.time()
    out_dir = out_dir or OUT_DIR
    os.makedirs(out_dir, exist_ok=True)
    rules = rules or RULE_NAMES
    real = TC.real_engines() if real is None else real
    tables = DSS.load_tables() if tables is None else tables
    if strategies:
        tables = {k: v for k, v in tables.items() if k in strategies}
    need_fin = any(r in ("fin_score", "all", "fin_skip") for r in rules)
    if events is None:
        events = DR.load_events(f"{int(FROM_YEAR) - 1}1215")
    if need_fin and fin is None:
        fin = FT.load_fin()
    pit = FT.point_in_time(fin) if need_fin else None
    if px is None:
        from strategies.daily_loader import load_macro_daily
        px = load_macro_daily()[["code", "date", "open", "close", "market_cap"]]      # 점수 학습(2018~)에 시총이 필요해 전체
        px = px.assign(code=px["code"].astype(str).str.zfill(6), date=px["date"].astype(str))
    if mcap is None and need_fin and "market_cap" in px:
        mcap = px[["code", "date", "market_cap"]]
    pp = px[px["date"] >= f"{int(FROM_YEAR) - 1}1201"]
    panel = DSS.price_panel(pp[["code", "date", "open", "close"]])
    cost_fn = lambda d: trade_cost_pct(E.DEFAULT_COSTS, d)       # noqa: E731
    log(f"[rule_lab] 전략 {len(tables)}개 · 규칙 {', '.join(rules)} · 흔들기 {perturb}번 · 공시 종목 {len(events):,}")
    per, rows = {}, []
    for i, (e, T) in enumerate(tables.items(), 1):
        t1 = time.time()
        try:
            ctx = Ctx(e, T, events, pit, mcap, panel, cost_fn, need_fin_score=any(r in ("fin_score", "all") for r in rules))
            res = compare(ctx, rules, perturb)
            per[e] = {"counts": ctx.counts(), "rules": res}
            for r, v in res.items():
                rows.append({"strategy": e, "real": e in real, "rule": r, **v, **ctx.counts()})
            log(f"  ({i}/{len(tables)}) {e}: 지금 연복리 {next(iter(res.values()))['base0']:+.1f}% · "
                + " · ".join(f"{r} {v['d_mean']:+.1f}" for r, v in res.items()) + f"  ({time.time() - t1:.0f}s)")
        except Exception as ex:
            log(f"  ({i}/{len(tables)}) {e}: 실패 {type(ex).__name__}: {str(ex)[:120]}")
    P = pd.DataFrame(rows)
    P.to_csv(os.path.join(out_dir, "per_strategy.csv"), index=False, encoding="utf-8-sig")
    summ = {}
    for r in rules:
        g = P[P["rule"] == r] if len(P) else pd.DataFrame()
        summ[r] = verdict_over(g["d_mean"].tolist() if len(g) else [])
        summ[r]["real"] = {s: float(x) for s, x in zip(g.loc[g["real"], "strategy"], g.loc[g["real"], "d_mean"])} if len(g) else {}
    out = {"made": datetime.now().strftime("%Y-%m-%d %H:%M"), "from_year": FROM_YEAR, "slots": SLOTS, "perturb": perturb,
           "drop": DROP, "rules": rules, "summary": summ, "per_strategy": per, "min": round((time.time() - t0) / 60, 1)}
    with open(os.path.join(out_dir, "result.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1, default=float)
    md = report(out, P)
    with open(os.path.join(out_dir, "report.md"), "w", encoding="utf-8") as f:
        f.write(md)
    log(md)
    return out


def report(out, P):
    L = [f"# 규칙 공용 검증 — {out['made']} ({out['min']}분)", "",
         f"전략마다 {out['slots']}칸 계좌 · {out['from_year']}~ · 점수는 해마다 그 이전 해로 학습 · 짝지은 흔들기 {out['perturb']}번"
         f"(매번 같은 무작위 {int(out['drop'] * 100)}% 후보를 두 장부에서 뺌). 차이 = 규칙 − 지금 연복리(%p).",
         "판정(미리 정함): 전략들의 '짝지은 차이 평균'의 평균과 95% 구간 — 아래 끝 > 0 '효과 있음' · 위 끝 < 0 '해로움' · 그 밖 '구별 안 됨'.", "",
         "| 규칙 | 판정 | 전략 수 | 평균 차이 | 95% 구간 | 플러스 전략 비율 | 본계좌(짝지은 평균) |", "|---|---|---|---|---|---|---|"]
    for r, s in out["summary"].items():
        rl = " · ".join(f"{k} {v:+.1f}" for k, v in (s.get("real") or {}).items()) or "-"
        L.append(f"| {r} | **{s.get('verdict')}** | {s.get('n')} | {s.get('mean') if s.get('mean') is not None else '-'} | "
                 f"{s.get('lo95', '-')} ~ {s.get('hi95', '-')} | {s.get('pos_share', '-')}% | {rl} |")
    if len(P):
        L += ["", "## 전략별 (짝지은 차이 평균 %p · 괄호 = 흔들기 없는 한 번 차이)", ""]
        piv = P.pivot_table(index="strategy", columns="rule", values="d_mean", aggfunc="first")
        p0 = P.pivot_table(index="strategy", columns="rule", values="d0", aggfunc="first")
        base = P.groupby("strategy")["base0"].first()
        cols = [r for r in out["rules"] if r in piv.columns]
        L.append("| 전략 | 지금 연복리 | " + " | ".join(cols) + " |")
        L.append("|---|---|" + "---|" * len(cols))
        realset = set(P.loc[P["real"], "strategy"])
        for s in piv.index:
            nm = f"**{s}**" if s in realset else s
            L.append(f"| {nm} | {base.get(s, float('nan')):+.1f}% | " +
                     " | ".join(f"{piv.at[s, c]:+.1f} ({p0.at[s, c]:+.1f})" for c in cols) + " |")
        L += ["", "굵게 = 본계좌 전략. 규칙이 움직인 매매 수는 per_strategy.csv(buy_skip·buy_bonus·hold_sell·hold_ext·fin_bad)."]
    return "\n".join(L)


def main(argv=None):
    ap = argparse.ArgumentParser(description="규칙 공용 검증기(주문 없음)")
    ap.add_argument("--quick", action="store_true", help="본계좌 3전략 · 흔들기 10번")
    ap.add_argument("--rules", default="")
    ap.add_argument("--strategies", default="")
    ap.add_argument("--perturb", type=int, default=None)
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)
    os.chdir(HERE)
    if not a.force:
        try:
            import market_calendar as MC
            if MC.heavy_start_blocked():
                print(f"[skip] 무거운 작업 시간 제한 — {MC.heavy_hours_text()} (강행: --force)")
                return 0
        except Exception:
            pass
    rules = [r.strip() for r in a.rules.split(",") if r.strip()] or None
    strategies = [s.strip() for s in a.strategies.split(",") if s.strip()] or None
    perturb = a.perturb
    if a.quick:
        import dart_trade_check as TC
        strategies = strategies or sorted(TC.real_engines())
        perturb = 10 if perturb is None else perturb
    try:
        run(strategies=strategies, rules=rules, perturb=PERTURB if perturb is None else perturb)
    except Exception as e:
        print(f"[ERROR] {type(e).__name__}: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
