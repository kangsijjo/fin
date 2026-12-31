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
  [§199] 보유 중 '악재 공시'(매수 전 거르는 유형 = 유상증자·결정 철회·전환청구권 행사)가 나면 곧바로 매도 — 5분마다 점검해 바로 손절할 계획.
    일봉에는 공시 시각이 없어 두 끝으로 잰다(실제는 그 사이):
  disc_hold_now_close  공시일이 거래일이면 그날 종가(장 마감 뒤 공시면 미래를 본 셈 — 유리한 쪽 끝), 휴일이면 다음 거래일 시가
  disc_hold_now_open   공시 다음 거래일 시가(장중 공시였다면 실제보다 늦음 — 불리한 쪽 끝)
    공시 창 = (신호일, 만기 전날] — 본계좌 §179 와 같은 시작. 신호일과 진입일 사이(휴일) 공시면 진입일 시가에 판 셈(≈ 비용만 잃음).
  fin_skip       재무 없음 · 자본잠식(부분) → 안 삼                                                     (§185)
  fin_score      강도 v2 + 재무 지표 6개로 다시 학습한 점수로 고름                                       (§187)
  all            disc_virtual + fin_score
  청산을 바꾸는 규칙은 일봉(매수일 시가 진입 · 종가 청산)으로 다시 계산 — 엔진 수익과 0.5%p 넘게 다른 매매(손절 등)는 바꾸지 않음.
가짜 규칙(§189): 규칙마다 '같은 수의 매매를 무작위로 골라 똑같이 바꾼' 장부 — 거르기는 무작위로 빼기, 앞세우기는 무작위로 앞세우기,
  보유 중 매도는 무작위 매매를 보유 중 아무 날 다음 종가에, 연장은 무작위 매매를 10거래일, 재무 점수는 재무 지표를 같은 해 안에서 섞어 학습.
  흔들기마다 새로 뽑음. 순효과 = 규칙 − 가짜. (그만큼 바꾸기만 해도 생기는 효과 — 후보 줄기·오름장 연장 등 — 를 뺌)
판정(미리 정함, 2026-12-30 §189): 순효과의 전략 간 95% 구간과 묶음(쌍둥이 전략 합침) 간 95% 구간이 모두 0 위 → '효과 있음',
  모두 0 아래 → '해로움', 그 밖 '구별 안 됨'. 본계좌 전략은 따로 표시(전략 하나는 판정 안 함).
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
              "disc_hold_now_close", "disc_hold_now_open",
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
        sc_p = np.full(len(T), np.nan)
        if need_fin_score:                                 # 가짜: 재무 지표를 같은 해 안에서 행끼리 섞음(분포는 같고 정보만 없음)
            import fin_score_study as FS
            Tp = T.copy()
            prng = np.random.default_rng(SEED)
            for _, idx in T.groupby("year").indices.items():
                Tp.loc[T.index[idx], FS.FIN_FEATS] = T.loc[T.index[prng.permutation(idx)], FS.FIN_FEATS].to_numpy()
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
                mp = SM.fit(Tp[Tp["year"] < Y], base + FS.FIN_FEATS)
                if mp:
                    sc_p[te] = SM.score_frame(Tp[te], mp)
        keep = (T["year"] >= FROM_YEAR).to_numpy()
        T = T[keep].reset_index(drop=True)
        self.score = sc_b[keep]
        self.score_fin = sc_a[keep] if need_fin_score else None
        self.score_fin_p = sc_p[keep] if need_fin_score else None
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
        self.nowc_exit, self.nowc_net = self.exit.copy(), self.net.copy()     # [§199] 악재 공시 → 곧바로(그날 종가)
        self.nowo_exit, self.nowo_net = self.exit.copy(), self.net.copy()     # [§199] 악재 공시 → 다음 거래일 시가
        O, C, _M = panel
        dates = O.index.to_numpy().astype(str)
        di = {d: i for i, d in enumerate(dates)}
        col = {c: j for j, c in enumerate(O.columns)}
        Ov, Cv = O.to_numpy(float), C.to_numpy(float)
        self._dates, self._Cv, self._Ov, self._cost = dates, Cv, Ov, cost_fn
        self._ie = np.full(len(self.code), -1)
        self._ix = np.full(len(self.code), -1)
        self._j = np.full(len(self.code), -1)
        self._o = np.full(len(self.code), np.nan)
        self._ext_days = DR.EXT_DAYS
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
            self._ie[i], self._ix[i], self._j[i], self._o[i] = ie, ix, j, o_in
            hb = R.hold_bad(self.code[i], str(self.entry[i]), dates[ix - 1] if ix > 0 else str(self.entry[i]))
            if hb:
                k = int(np.searchsorted(dates, hb[0], side="right"))
                if k < ix and Cv[k, j] > 0:
                    self.sell_exit[i] = int(dates[k])
                    self.sell_net[i] = (Cv[k, j] / o_in - 1) * 100 - cost_fn(dates[k])
            last = dates[ix - 1] if ix > 0 else str(self.entry[i])
            bad = R.between(self.code[i], str(self.sig[i])[:8], last, DR.BUY_BAD)
            if bad:
                d = min(x[0] for x in bad)
                k0 = int(np.searchsorted(dates, d, side="left"))
                if k0 <= ix and k0 < len(dates):
                    if dates[k0] == d and k0 >= ie and Cv[k0, j] > 0:            # 거래일 공시 → 그날 종가
                        self.nowc_exit[i], self.nowc_net[i] = int(dates[k0]), (Cv[k0, j] / o_in - 1) * 100 - cost_fn(dates[k0])
                    elif Ov[max(k0, ie), j] > 0:                                   # 휴일 공시 → 다음 거래일 시가
                        kk = max(k0, ie)
                        self.nowc_exit[i], self.nowc_net[i] = int(dates[kk]), (Ov[kk, j] / o_in - 1) * 100 - cost_fn(dates[kk])
                k1 = max(int(np.searchsorted(dates, d, side="right")), ie)
                if k1 <= ix and k1 < len(dates) and Ov[k1, j] > 0:
                    self.nowo_exit[i], self.nowo_net[i] = int(dates[k1]), (Ov[k1, j] / o_in - 1) * 100 - cost_fn(dates[k1])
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

    def arm(self, rule, rng=None):
        """규칙 → (진입, 청산, 종목, 수익, 점수, 쓸 행 bool). rng 를 주면 '가짜 규칙': 같은 수의 매매를 무작위로 골라 똑같이 바꿈."""
        x, n, s = self.exit.copy(), self.net.copy(), self.score.copy()
        use = np.ones(len(self.code), bool)
        parts = {"disc_virtual": ["disc_buy_skip", "disc_buy_bonus", "disc_hold_sell", "disc_hold_ext"],
                 "all": ["disc_buy_skip", "disc_buy_bonus", "disc_hold_sell", "disc_hold_ext", "fin_score"]}.get(rule, [rule])
        fake = rng is not None
        N = len(self.code)

        def pick(pool, cnt):
            pool = np.flatnonzero(pool)
            return rng.choice(pool, size=min(int(cnt), len(pool)), replace=False) if cnt and len(pool) else np.array([], int)

        if "fin_score" in parts and self.score_fin is not None:
            s = (self.score_fin_p if fake else self.score_fin).copy()
        if "disc_hold_ext" in parts:                        # 연장 먼저, 감점 매도가 있으면 그쪽이 이김
            if fake:
                L, E = len(self._dates), self._ext_days
                ok = (self._ix >= 0) & (self._ix + E < L)
                for i in pick(ok, (self.ext_exit != self.exit).sum()):
                    k, j = self._ix[i] + E, self._j[i]
                    if self._Cv[k, j] > 0:
                        x[i] = int(self._dates[k])
                        n[i] = (self._Cv[k, j] / self._o[i] - 1) * 100 - self._cost(self._dates[k])
            else:
                ch = self.ext_exit != self.exit
                x[ch], n[ch] = self.ext_exit[ch], self.ext_net[ch]
        if "disc_hold_sell" in parts:
            if fake:                                        # 보유 중 아무 날 → 그다음 거래일 종가 매도
                ok = (self._ie >= 0) & (self._ix - self._ie >= 2)
                for i in pick(ok, (self.sell_exit != self.exit).sum()):
                    k, j = int(rng.integers(self._ie[i] + 1, self._ix[i])), self._j[i]
                    if self._Cv[k, j] > 0:
                        x[i] = int(self._dates[k])
                        n[i] = (self._Cv[k, j] / self._o[i] - 1) * 100 - self._cost(self._dates[k])
            else:
                ch = self.sell_exit != self.exit
                x[ch], n[ch] = self.sell_exit[ch], self.sell_net[ch]
        for nm, ex_, nt_, px_ in (("disc_hold_now_close", self.nowc_exit, self.nowc_net, "close"),
                                  ("disc_hold_now_open", self.nowo_exit, self.nowo_net, "open")):
            if nm not in parts:
                continue
            ch = (ex_ != self.exit) | (np.abs(nt_ - self.net) > 1e-12)
            if fake:                                        # [§199] 무작위 매매를 보유 중 아무 날 그 시각(종가/시가)에
                ok = (self._ie >= 0) & (self._ix - self._ie >= 1)
                for i in pick(ok, ch.sum()):
                    lo_, hi_ = (self._ie[i], self._ix[i]) if px_ == "close" else (self._ie[i] + 1, self._ix[i] + 1)
                    k, j = int(rng.integers(lo_, hi_)), self._j[i]
                    P_ = self._Cv if px_ == "close" else self._Ov
                    if k < len(self._dates) and P_[k, j] > 0:
                        x[i] = int(self._dates[k])
                        n[i] = (P_[k, j] / self._o[i] - 1) * 100 - self._cost(self._dates[k])
            else:
                x[ch], n[ch] = ex_[ch], nt_[ch]
        if "disc_buy_skip" in parts:
            if fake:
                use[pick(np.ones(N, bool), (self.buy_disc < 0).sum())] = False
            else:
                use &= self.buy_disc >= 0
        if "disc_buy_bonus" in parts:
            bon = np.zeros(N, bool)
            if fake:
                bon[pick(use, (self.buy_disc > 0).sum())] = True
            else:
                bon = self.buy_disc > 0
            s = np.where(bon, np.nan_to_num(s, nan=0.0) + 1000.0, s)
        if "fin_skip" in parts:
            if fake:
                use[pick(use, self.fin_bad.sum())] = False
            else:
                use &= ~self.fin_bad
        return self.entry, x, self.code, n, s, use

    def counts(self):
        return {"trades": int(len(self.code)), "buy_skip": int((self.buy_disc < 0).sum()), "buy_bonus": int((self.buy_disc > 0).sum()),
                "hold_sell": int((self.sell_exit != self.exit).sum()), "hold_ext": int((self.ext_exit != self.exit).sum()),
                "fin_bad": int(self.fin_bad.sum()), "hold_now": int((self.nowo_exit != self.exit).sum())}


def compare(ctx, rules, perturb, drop=DROP, seed=SEED):
    """→ {규칙: base0·rule0·d0·d_mean(규칙−지금) · p0·p_mean(가짜−지금) · adj0·adj_mean(규칙−가짜)}.
    흔들기 k 마다 같은 후보 빼기를 지금·규칙·가짜 셋에 똑같이, 가짜의 무작위 선택은 k 마다 새로."""
    rng = np.random.default_rng(seed)
    uk = np.unique(ctx.keys)
    masks = [np.ones(len(ctx.keys), bool)]
    for _ in range(int(perturb)):
        dropk = set(rng.choice(uk, size=int(round(len(uk) * drop)), replace=False).tolist())
        masks.append(np.array([k not in dropk for k in ctx.keys], bool))

    def run_arm(arm, m):
        e, x, c, n, s, u = arm
        k = m & u
        return cagr(account(e[k], x[k], c[k], n[k], s[k]))

    base_c = np.array([run_arm(ctx.arm("none"), m) for m in masks])
    out = {}
    for ri, r in enumerate(rules):
        a = ctx.arm(r)
        rc = np.array([run_arm(a, m) for m in masks])
        pc = np.array([run_arm(ctx.arm(r, rng=np.random.default_rng([seed, ri, k])), m) for k, m in enumerate(masks)])
        d, p = rc - base_c, pc - base_c
        tail = slice(1, None) if len(d) > 1 else slice(0, 1)
        out[r] = {"base0": round(float(base_c[0]), 2), "rule0": round(float(rc[0]), 2), "d0": round(float(d[0]), 2),
                  "d_mean": round(float(np.nanmean(d[tail])), 2), "p0": round(float(p[0]), 2),
                  "p_mean": round(float(np.nanmean(p[tail])), 2), "adj0": round(float(d[0] - p[0]), 2),
                  "adj_mean": round(float(np.nanmean(d[tail] - p[tail])), 2),
                  "d_pos": round(float(np.nanmean(d[tail] > 0) * 100), 0)}
    return out


def family(name):
    """쌍둥이 전략(_mkt·_lag2 등)은 한 묶음 — 전략 간 구간이 너무 좁아지지 않게."""
    s = str(name)
    while True:
        for suf in ("_mkt", "_lag2", "_wait2", "_h10", "_tp2", "_hold20", "_ma", "_filt"):
            if s.endswith(suf):
                s = s[:-len(suf)]
                break
        else:
            return s


def final_verdict(g):
    """[§189] 판정 = 가짜 대비 순효과(adj_mean). 전략별 · 묶음별 95% 구간이 모두 0 위 → 효과 있음, 모두 아래 → 해로움."""
    if not len(g):
        return {"verdict": "결과 없음"}
    v = verdict_over(g["adj_mean"].tolist())
    f = verdict_over(g.groupby(g["strategy"].map(family))["adj_mean"].mean().tolist())
    raw = verdict_over(g["d_mean"].tolist())
    if v.get("lo95", -1) > 0 and f.get("lo95", -1) > 0:
        vd = "효과 있음"
    elif v.get("hi95", 1) < 0 and f.get("hi95", 1) < 0:
        vd = "해로움"
    else:
        vd = "구별 안 됨"
    if "lo95" not in v:
        vd = v["verdict"]
    return {"verdict": vd, "adj": v, "family": f, "raw": raw,
            "fake_mean": round(float(g["p_mean"].mean()), 2),
            "real": {s: {"d": float(a), "adj": float(b)} for s, a, b in
                     zip(g.loc[g["real"], "strategy"], g.loc[g["real"], "d_mean"], g.loc[g["real"], "adj_mean"])}}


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
                + " · ".join(f"{r} {v['d_mean']:+.1f}(가짜 {v['p_mean']:+.1f})" for r, v in res.items()) + f"  ({time.time() - t1:.0f}s)")
        except Exception as ex:
            log(f"  ({i}/{len(tables)}) {e}: 실패 {type(ex).__name__}: {str(ex)[:120]}")
    P = pd.DataFrame(rows)
    P.to_csv(os.path.join(out_dir, "per_strategy.csv"), index=False, encoding="utf-8-sig")
    summ = {}
    for r in rules:
        g = P[P["rule"] == r] if len(P) else pd.DataFrame()
        summ[r] = final_verdict(g)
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
         f"(매번 같은 무작위 {int(out['drop'] * 100)}% 후보를 세 장부에서 똑같이 뺌).",
         "규칙 차이 = 규칙 − 지금 · 가짜 차이 = '같은 수의 매매를 무작위로 골라 똑같이 바꾼' 장부 − 지금 · **순효과 = 규칙 − 가짜** (연복리 %p).",
         "판정(미리 정함, §189): 순효과의 전략 간 95% 구간과 묶음(쌍둥이 전략 합침) 간 95% 구간이 모두 0 위 → '효과 있음' · 모두 아래 → '해로움' · 그 밖 '구별 안 됨'.",
         "엔진 기본 청산 · 전략 단독 계좌라 '지금 연복리'는 본계좌 수익이 아님 — 규칙 간 비교용. 본계좌 적용은 실제 설정(real_mix)으로 따로 확인.", "",
         "| 규칙 | 판정 | 규칙 차이 | 가짜 차이 | 순효과 평균 | 95% 구간(전략) | 95% 구간(묶음) | 순효과 플러스 비율 | 본계좌 순효과 |",
         "|---|---|---|---|---|---|---|---|---|"]
    for r, s in out["summary"].items():
        a, f, w = s.get("adj") or {}, s.get("family") or {}, s.get("raw") or {}
        rl = " · ".join(f"{k} {v['adj']:+.1f}" for k, v in (s.get("real") or {}).items()) or "-"
        L.append(f"| {r} | **{s.get('verdict')}** | {w.get('mean', '-')} | {s.get('fake_mean', '-')} | {a.get('mean', '-')} | "
                 f"{a.get('lo95', '-')} ~ {a.get('hi95', '-')} | {f.get('lo95', '-')} ~ {f.get('hi95', '-')} (n {f.get('n', '-')}) | "
                 f"{a.get('pos_share', '-')}% | {rl} |")
    if len(P):
        L += ["", "## 전략별 순효과 (규칙 − 가짜, 짝지은 평균 %p · 괄호 = 규칙 − 지금)", ""]
        piv = P.pivot_table(index="strategy", columns="rule", values="adj_mean", aggfunc="first")
        raw = P.pivot_table(index="strategy", columns="rule", values="d_mean", aggfunc="first")
        base = P.groupby("strategy")["base0"].first()
        cols = [r for r in out["rules"] if r in piv.columns]
        L.append("| 전략 | 지금 연복리 | " + " | ".join(cols) + " |")
        L.append("|---|---|" + "---|" * len(cols))
        realset = set(P.loc[P["real"], "strategy"])
        for s in piv.index:
            nm = f"**{s}**" if s in realset else s
            L.append(f"| {nm} | {base.get(s, float('nan')):+.1f}% | " +
                     " | ".join(f"{piv.at[s, c]:+.1f} ({raw.at[s, c]:+.1f})" for c in cols) + " |")
        L += ["", "굵게 = 본계좌 전략(전략 하나 숫자는 경로 운이 커서 판정에 안 씀). 규칙이 움직인 매매 수는 per_strategy.csv."]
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
