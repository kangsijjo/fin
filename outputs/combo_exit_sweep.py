# -*- coding: utf-8 -*-
"""
combo_exit_sweep.py — 합친 계좌(§136) 촘촘 탐색: 전략마다 보유일 × 손절 × 익절을 1% 간격으로 다 계산해 최적을 찾는다.
(2026-12-18, 설명서 §137)

무엇을 하나
  여러 전략이 예수금 하나(자본 1)와 전체 N칸을 나눠 쓰는 계좌(칸 없음 규칙 — 같은 날 후보는 전략 구분 없이 점수 높은 순,
  이미 든 종목은 다시 안 삼, 금액 = 그날 현금 ÷ 빈 칸)에서, 전략 하나씩 그 전략의 보유일·손절·익절만 바꿔 가며
  (다른 전략은 지금 설정 그대로) 계좌 전체 성적이 어떻게 변하는지 본다.
    보유일 5~25일(1일 간격) × 손절 없음·−30~−1%(1%) × 익절 +1~+30%·없음(1%) = 전략마다 약 2만 조합
  손절·익절 판정은 기존과 같다: 그날 종가가 선을 넘으면 다음날 시가에 판다(만기는 상한, 같은 날 둘 다면 손절).
  해마다(2021~) 따로 자본 1에서 시작해 해별 수익·MDD(year_sim 과 같은 규칙).

최적을 고르는 법(과적합 막기)
  점수 = 해 평균 수익 + 0.3 × 해 평균 MDD(음수) — setting_sweep 과 같은 균형 점수(해 평균 매수 10건 미만 조합은 제외).
  ① 이웃 평균: 보유 ±2일 · 손절 ±2칸 · 익절 ±2칸 안의 점수 평균이 가장 높은 조합 — 한 점만 튀는 '운 좋은 1등'을 피한다.
  ② 해마다 검증: 해 Y 에 'Y 이전 해만 보고 고른 조합'이 Y 에서 지금 설정보다 나았나.
  ③ 권장 = 지금 설정보다 (이웃 평균) 점수가 높고 · 해마다 검증 60% 이상 이김. 아니면 '지금 유지'.
  마지막에 모든 전략을 각자 고른 값으로 한꺼번에 바꾼 계좌도 해마다 검증으로 확인한다(전략끼리 서로 영향).

대상
  기본(--real): 지금 본계좌 설정 — 전략·기준 점수·점수 방식·보유일·손절·익절, 칸 = 최대 보유 종목 수.
  --names a,b --slots N: 고른 전략(백테스트 탭 버튼) — 기준 점수 없음, 엔진 기본 보유일·손절·익절 없음, 점수 = 전략 설정 점수 방식.

결과(설정은 절대 안 바꿈)
  results/combo_exit_sweep_{real|custom}_YYYYMMDD_HHMM.json · .csv.gz(전 조합 × 해)
  analysis/YYYYMMDD_combo_exit_sweep_{real|custom}.md — 대시보드 📒 분석 기록(사람이 읽는 로그)
  db/combo_exit_reco.json(본계좌만) — 개선 AI 실험 'sweep' 변형(탐색 추천 규칙 정답)이 읽는다
  텔레그램 요약
실행
  일요일 AI 파이프라인 [12](본계좌) · 대시보드 데이터+로그 [합친 계좌 촘촘 탐색] · 백테스트 탭 [🧺 촘촘 탐색]
  python combo_exit_sweep.py            python combo_exit_sweep.py --names gc_for3d,rsi_vol --slots 4
"""
import argparse
import copy
import gc
import gzip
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

FROM_YEAR = 2021
HOLDS = list(range(5, 26))
STOPS = [None] + [float(x) for x in range(-30, 0)]          # 느슨 → 빡빡: 없음, −30 … −1
TAKES = [float(x) for x in range(1, 31)] + [None]           # 빡빡 → 느슨: +1 … +30, 없음
RADIUS = 2                                                  # 이웃 평균 반경(각 축 ±2칸)
WIN_SHARE = 0.6
RESULTS_DIR = os.path.join(HERE, "results")
ANALYSIS_DIR = os.path.join(HERE, "analysis")
RECO_PATH = os.path.join(HERE, "db", "combo_exit_reco.json")
BIG = 10 ** 6


def _log(*a):
    print(f"[{datetime.now():%H:%M:%S}]", *a, flush=True)


# ── 격자 ─────────────────────────────────────────────────────────────────────────
def grid(cur_hold, cur_stop, cur_take, holds=None, stops=None, takes=None):
    """격자(지금 설정값 포함 — 격자 밖이어도 넣어 비교 기준이 되게). [§198] stops·takes 로 격자를 바꿀 수 있음(None = 기본)."""
    hs = sorted(set(holds or HOLDS) | {int(cur_hold)})
    ss = [None] + sorted({float(v) for v in list(STOPS if stops is None else stops) + [cur_stop] if v is not None})
    ts = sorted({float(v) for v in list(TAKES if takes is None else takes) + [cur_take] if v is not None}) + [None]
    return hs, ss, ts


def _prev_day(ds, i0, entry):
    """진입일 바로 전 거래일(가격표 기준) = 신호일. 가격표 첫날이면 하루 전 달력일."""
    if i0 > 0:
        return str(ds[i0 - 1])
    from datetime import datetime as _dt, timedelta as _td
    return (_dt.strptime(str(entry), "%Y%m%d") - _td(days=1)).strftime("%Y%m%d")


def disc_buy_skip(trs, panel, disc):
    """[§198] 본계좌 §167 — 신호일까지 7일 안 거르는 공시(disc_rules.Rules.buy −1) 매매를 뺀 bool(True = 남김)."""
    keep = np.ones(len(trs), bool)
    if disc is None:
        return keep
    for k, t in enumerate(trs):
        p = panel.get(str(t.code))
        if p is None:
            continue
        i0 = int(np.searchsorted(p[0], str(t.entry_date)))
        if disc.buy(str(t.code), _prev_day(p[0], i0, t.entry_date))[0] < 0:
            keep[k] = False
    return keep


# ── 재청산(벡터화) ───────────────────────────────────────────────────────────────
class HoldData:
    """한 전략·한 보유일의 매매 + 손절·익절 판정에 필요한 가격 경로.
    period_backtest.apply_exits(mode='close') 와 같은 규칙을 조합 2만 개에 빨리 적용하려고 미리 계산해 둔다."""

    def __init__(self, trs, score, panel, stops, takes, disc=None):
        """[§198] disc(disc_rules.Rules) 를 주면 본계좌 §179 보유 중 공시 매도 — 신호일 뒤 ~ 마지막 판정일 사이 HOLD_BAD 공시가 나면
        그다음 거래일 종가에 판다(손절·익절이 그보다 먼저 닿으면 그쪽, 같은 날이면 시가가 먼저라 손절·익절)."""
        n = len(trs)
        self.n = n
        self.entry = np.array([int(t.entry_date) for t in trs], np.int64)
        self.code = np.array([str(t.code) for t in trs], object)
        self.score = np.where(np.isnan(score), -1.0, score).astype(float)
        self.base_exit = np.array([int(t.exit_date) for t in trs], np.int64)
        self.base_net = np.array([float(t.net_pct) for t in trs], float)
        cost = np.array([float(getattr(t, "gross_pct", t.net_pct) or 0) - float(t.net_pct) for t in trs], float)
        ep = np.array([float(t.entry_price or 0) for t in trs], float)
        L = 1
        spans = []
        for k, t in enumerate(trs):
            p = panel.get(str(t.code))
            if p is None or ep[k] <= 0:
                spans.append(None)
                continue
            ds = p[0]
            i0 = int(np.searchsorted(ds, str(t.entry_date)))
            i1 = int(np.searchsorted(ds, str(t.exit_date)))
            if i0 >= len(ds) or ds[i0] != str(t.entry_date) or i1 >= len(ds) or i1 < i0:
                spans.append(None)
                continue
            spans.append((i0, i1))
            L = max(L, i1 - i0)
        R = np.full((n, L), np.nan)
        NX = np.full((n, L), np.nan)          # 다음날 시가 청산 순수익(비용 뺀 %)
        ND = np.zeros((n, L), np.int64)       # 다음날(청산일)
        for k, sp in enumerate(spans):
            if sp is None:
                continue
            i0, i1 = sp
            ds, op, _hi, _lo, cl = panel[str(trs[k].code)]
            m = i1 - i0                       # 판정일 j = i0 … i1-1 (만기일 종가 판정 = 만기 청산과 같음)
            if m <= 0:
                continue
            R[k, :m] = np.asarray(cl[i0:i1], float) / ep[k] - 1
            nxt = np.asarray(op[i0 + 1:i1 + 1], float)
            ok = nxt > 0
            NX[k, :m] = np.where(ok, (nxt / ep[k] - 1) * 100 - cost[k], np.nan)
            ND[k, :m] = np.array([int(x) for x in ds[i0 + 1:i1 + 1]], np.int64)
        self.NX, self.ND = NX, ND
        self.disc_k = np.full(n, BIG, np.int64)      # [§198] 공시 매도일(진입일부터 칸 수) · 그날 종가 순수익 · 날짜
        self.disc_net = np.full(n, np.nan)
        self.disc_date = np.zeros(n, np.int64)
        if disc is not None:
            for k, sp in enumerate(spans):
                if sp is None:
                    continue
                i0, i1 = sp
                ds, _op, _hi, _lo, cl = panel[str(trs[k].code)]
                last = str(ds[i1 - 1]) if i1 > i0 else str(ds[i0])
                hb = disc.hold_bad(str(trs[k].code), _prev_day(ds, i0, trs[k].entry_date), last)
                if not hb:
                    continue
                kk = int(np.searchsorted(ds, str(hb[0]), side="right"))
                if kk > i1 or kk >= len(ds) or not cl[kk] > 0:
                    continue
                self.disc_k[k] = kk - i0
                self.disc_net[k] = (float(cl[kk]) / ep[k] - 1) * 100 - cost[k]
                self.disc_date[k] = int(ds[kk])
        self.stop_first = self._first(R, stops, lambda r, v: r <= v / 100.0)
        self.take_first = self._first(R, takes, lambda r, v: r >= v / 100.0)

    @staticmethod
    def _first(R, vals, cmp):
        """각 선 값마다 처음 닿는 판정일 칸(없으면 BIG) → (n, len(vals))."""
        out = np.full((R.shape[0], len(vals)), BIG, np.int64)
        with np.errstate(invalid="ignore"):
            for j, v in enumerate(vals):
                if v is None:
                    continue
                hit = cmp(R, v)
                hit &= ~np.isnan(R)
                anyh = hit.any(axis=1)
                out[anyh, j] = hit[anyh].argmax(axis=1)
        return out

    def outcome(self, si, ti):
        """(손절 칸, 익절 칸) → (청산일, 순수익%) — apply_exits(mode='close') 와 같은 값."""
        j = np.minimum(self.stop_first[:, si], self.take_first[:, ti])
        hit = j < BIG
        jj = np.where(hit, j, 0)
        rows = np.arange(self.n)
        nx = self.NX[rows, jj]
        hit &= ~np.isnan(nx)                  # 다음날 시가가 없으면 원래 만기대로(apply_exits 와 같음)
        x = np.where(hit, self.ND[rows, jj], self.base_exit)
        v = np.where(hit, nx, self.base_net)
        d = self.disc_k < BIG                 # [§198] 공시 매도가 손절·익절(다음날 시가)보다 먼저면 그쪽(종가)
        if d.any():
            use = d & (~hit | (self.disc_k - 1 < j))
            x = np.where(use, self.disc_date, x)
            v = np.where(use, self.disc_net, v)
        return x, v


# ── 합친 계좌 해별 시뮬 ──────────────────────────────────────────────────────────
def sim_year(ed, xd, cd, nt, slots):
    """정렬·가지치기된 한 해 후보(ed 진입일 오름 · 같은 날 점수 내림) → (수익%, MDD%, 매수 건수).
    setting_sweep.year_sim 과 같은 규칙(남은 현금 ÷ 남은 칸 · 보유 종목 재매수 금지 · 어제까지 판 돈만 아침에 씀)."""
    n = len(ed)
    if n == 0:
        return 0.0, 0.0, 0
    dates = sorted(set(ed) | set(xd))
    cash, pos, peak, mdd, cnt, k = 1.0, [], 1.0, 0.0, 0, 0
    for d in dates:
        if pos:
            keep = []
            for p in pos:
                if p[1] < d:
                    cash += p[2] * (1 + p[3] / 100)
                else:
                    keep.append(p)
            pos = keep
        if k < n and ed[k] == d:
            held = {p[0] for p in pos}
            while k < n and ed[k] == d:
                c = cd[k]
                if c not in held:
                    left = slots - len(pos)
                    if left > 0:
                        inv = cash / left
                        pos.append((c, xd[k], inv, nt[k]))
                        held.add(c)
                        cash -= inv
                        cnt += 1
                k += 1
        if pos:
            keep = []
            for p in pos:
                if p[1] <= d:
                    cash += p[2] * (1 + p[3] / 100)
                else:
                    keep.append(p)
            pos = keep
        eq = cash + sum(p[2] for p in pos)
        if eq > peak:
            peak = eq
        if eq / peak - 1 < mdd:
            mdd = eq / peak - 1
    return (cash - 1) * 100, mdd * 100, cnt


class Pool:
    """다른 전략(고정) + 탐색 중인 전략(보유일 h) 후보를 한 번 정렬·가지치기 → 조합마다 청산일·수익만 바꿔 해별 시뮬."""

    def __init__(self, fixed, hd, slots, by="year"):
        """fixed: [(entry, exit, code, net, score)] 배열 묶음(다른 전략, 지금 설정) · hd: 탐색 전략 HoldData.
        [§198] by="half" 면 반기(예 20211 = 2021 상반기, 20212 = 하반기)마다 새로 시작."""
        self.slots = int(slots)
        fe, fx, fc, fn, fs = fixed
        e = np.concatenate([fe, hd.entry]).astype(np.int64)
        s = np.concatenate([fs, hd.score])
        src = np.concatenate([np.full(len(fe), -1, np.int64), np.arange(hd.n)])
        order = np.lexsort((-s, e))           # 진입일 오름, 같은 날 점수 내림(같은 점수는 앞 순서 — 다른 전략 먼저)
        e, src = e[order], src[order]
        rank = pd.Series(e).groupby(e).cumcount().to_numpy()
        keep = rank < 2 * self.slots          # 하루 상위 2×칸만(year_sim 과 같은 가지치기)
        e, src, order = e[keep], src[keep], order[keep]
        self.e = e
        self.c = np.concatenate([fc, hd.code])[order]
        self.x = np.concatenate([fx, hd.base_exit])[order].copy()
        self.nt = np.concatenate([fn, hd.base_net])[order].copy()
        self.mine = np.where(src >= 0)[0]     # 탐색 전략 줄 위치
        self.mine_src = src[self.mine]
        yr = e // 10000 if by != "half" else (e // 10000) * 10 + np.where((e // 100) % 100 <= 6, 1, 2)
        self.years = sorted(set(yr.tolist()))
        self.yslice = {y: (int(np.searchsorted(yr, y, "left")), int(np.searchsorted(yr, y, "right"))) for y in self.years}
        self.c_list = self.c.tolist()

    def run(self, exit_mine, net_mine):
        self.x[self.mine] = exit_mine[self.mine_src]
        self.nt[self.mine] = net_mine[self.mine_src]
        el, xl, nl = self.e.tolist(), self.x.tolist(), self.nt.tolist()
        out = {}
        for y, (a, b) in self.yslice.items():
            out[y] = sim_year(el[a:b], xl[a:b], self.c_list[a:b], nl[a:b], self.slots)
        return out


# ── 고르기 ───────────────────────────────────────────────────────────────────────
def _obj(RET, MDD, N, yi):
    """점수 배열(전략 격자 모양) — 해 yi 만, 해 평균 매수 MIN_TRADES_YEAR 미만은 NaN."""
    import setting_sweep as SW
    if not len(yi):
        return np.full(RET.shape[:3], np.nan)
    o = RET[..., yi].mean(-1) + SW.MDD_W * MDD[..., yi].mean(-1)
    o[N[..., yi].mean(-1) < SW.MIN_TRADES_YEAR] = np.nan
    return o


def smooth(o, r=RADIUS):
    """이웃(각 축 ±r 칸) 평균 — 무효(NaN)는 빼고, 자기 자신이 무효면 NaN."""
    v = np.nan_to_num(o)
    m = (~np.isnan(o)).astype(float)
    pad = [(r, r)] * 3
    vp, mp = np.pad(v, pad), np.pad(m, pad)
    S, C = np.zeros_like(v), np.zeros_like(v)
    H, Sx, T = o.shape
    for a in range(2 * r + 1):
        for b in range(2 * r + 1):
            for c in range(2 * r + 1):
                S += vp[a:a + H, b:b + Sx, c:c + T]
                C += mp[a:a + H, b:b + Sx, c:c + T]
    with np.errstate(invalid="ignore", divide="ignore"):
        out = S / C
    out[np.isnan(o)] = np.nan
    return out


def _argmax3(a):
    if np.all(np.isnan(a)):
        return None
    return tuple(int(i) for i in np.unravel_index(np.nanargmax(a), a.shape))


def choose(RET, MDD, N, years, cur_idx):
    """권장 판정 + 해마다 검증. 반환: dict(인덱스 기준) — 바깥에서 값으로 바꾼다."""
    all_y = list(range(len(years)))
    o = _obj(RET, MDD, N, all_y)
    sm = smooth(o)
    best = _argmax3(sm)
    if best is None:
        return {"status": "판정 불가", "why": "매매가 모자란 조합뿐"}
    cur_o = o[cur_idx]
    wins = tests = 0
    pc = cc = 1.0
    oos, picks = {}, {}
    for i in range(1, len(years)):
        pk = _argmax3(smooth(_obj(RET, MDD, N, list(range(i)))))
        if pk is None:
            continue
        rp, rc = float(RET[pk + (i,)]), float(RET[cur_idx + (i,)])
        tests += 1
        wins += int(rp > rc)
        pc *= 1 + rp / 100
        cc *= 1 + rc / 100
        oos[years[i]] = {"pick": pk, "pick_ret": round(rp, 1), "cur_ret": round(rc, 1)}
        picks[years[i]] = pk
    better = np.isnan(cur_o) or sm[best] > cur_o + 1e-9
    win_ok = tests > 0 and wins / tests >= WIN_SHARE
    status = "권장" if (best != tuple(cur_idx) and better and win_ok) else "지금 유지"
    return {"status": status, "best": best, "obj_best": float(o[best]), "obj_best_smooth": float(sm[best]),
            "obj_cur": None if np.isnan(cur_o) else float(cur_o), "wins": f"{wins}/{tests}",
            "oos_pick": round((pc - 1) * 100, 1), "oos_cur": round((cc - 1) * 100, 1), "oos": oos, "wf_picks": picks,
            "top": _top(sm, o, 10)}


def _top(sm, o, k):
    flat = np.where(np.isnan(sm), -np.inf, sm).ravel()
    idx = np.argsort(-flat)[:k]
    return [{"idx": tuple(int(i) for i in np.unravel_index(j, sm.shape)), "smooth": round(float(sm.flat[j]), 2),
             "obj": round(float(o.flat[j]), 2)} for j in idx if np.isfinite(flat[j])]


def _stats(yv):
    ys = sorted(yv)
    comp = float(np.prod([1 + yv[y][0] / 100 for y in ys]))
    return {"cagr": round((comp ** (1 / max(len(ys), 1)) - 1) * 100, 1),
            "mdd": round(float(np.mean([yv[y][1] for y in ys])), 1),
            "n_year": round(float(np.mean([yv[y][2] for y in ys])), 1),
            "years": {str(y): round(yv[y][0], 1) for y in ys}}


# ── 대상 ─────────────────────────────────────────────────────────────────────────
def real_setup():
    """본계좌 지금 설정 → (행 목록, 전체 칸 수)."""
    import live_config as LC
    import real_exit_sweep as RX
    rows = RX.real_rows()
    A = LC.account("kiwoom_real")
    slots = int(A.get("max_hold") or sum(r["slots"] for r in rows) or 3)
    return rows, slots


def custom_setup(names, slots):
    """백테스트 탭에서 고른 전략 → 기준 점수 없음 · 엔진 기본 보유일 · 손절·익절 없음 · 전략 설정 점수 방식."""
    import slot_score as SS
    import strategy_engine as SE
    smap = {s.name: s for s in SE.ALL_STRATEGIES}
    kinds = SS.score_kinds(names)
    rows = []
    for n in names:
        if n not in smap:
            continue
        rows.append({"engine": n, "live": n, "th": None, "slots": int(slots), "kind": kinds.get(n, "v2"),
                     "hold": int(getattr(smap[n], "holding_days", 10) or 10), "stop": None, "take": None})
    return rows, int(slots)


# ── 실행 ─────────────────────────────────────────────────────────────────────────
def build_all(rows, df, ctx, holds_for, log=_log, stops=None, takes=None, disc=None):
    """전략 × 보유일 → HoldData (점수는 같은 진입이면 보유일이 달라도 같아 한 번만 매김).
    [§198] stops·takes = 격자(None 기본) · disc(disc_rules.Rules) = 본계좌 공시 규칙(매수 전 거르기 §167 + 보유 중 매도 §179)."""
    import real_exit_sweep as RX
    import strategy_engine as SE
    from period_backtest import build_panel
    smap = {s.name: s for s in SE.ALL_STRATEGIES}
    data, grids, panel = {}, {}, {}
    for r in rows:
        eng = r["engine"]
        hs, ss, ts = grid(r["hold"], r["stop"], r["take"], holds_for, stops, takes)
        grids[eng] = (hs, ss, ts)
        kind = "v2" if r["kind"] == "v1" else r["kind"]
        fn = RX.make_score_fn(eng, kind, df, ctx, log=log)
        scache = {}
        t0 = time.time()
        for h in hs:
            s = copy.copy(smap[eng])
            s.holding_days = h
            s.name = eng
            try:
                trs = [t for t in (s.backtest(df.copy(), SE.DEFAULT_COSTS) or []) if str(t.entry_date) >= f"{FROM_YEAR}0101"]
            except Exception as e:
                log(f"  [{eng}] {h}일 백테스트 오류: {type(e).__name__}: {str(e)[:100]}")
                continue
            gc.collect()
            keys = [(str(t.entry_date), str(t.code)) for t in trs]
            miss = [i for i, k in enumerate(keys) if k not in scache]
            if miss:
                for i, v in zip(miss, fn([trs[i] for i in miss])):
                    scache[keys[i]] = float(v)
            sc = np.array([scache[k] for k in keys], float)
            keep = RX.score_threshold_filter(sc, r["th"])
            trs = [t for t, m in zip(trs, keep) if m]
            sc = sc[keep]
            need = {str(t.code) for t in trs} - set(panel)
            if need:
                panel.update(build_panel(df, need))
            if disc is not None:
                kp = disc_buy_skip(trs, panel, disc)
                trs = [t for t, m in zip(trs, kp) if m]
                sc = sc[kp]
            data[(eng, h)] = HoldData(trs, sc, panel, ss, ts, disc)
        log(f"  [{eng}] 보유 {hs[0]}~{hs[-1]}일 {len(hs)}개 준비 · 점수 {kind} · 기준 {r['th']} ({time.time() - t0:.0f}s)")
    return data, grids


def _fixed_arrays(data, grids, rows, skip, cur_pick=None):
    """skip 을 뺀 전략들의 '지금 설정'(또는 cur_pick 의 값) 매매 → 배열 묶음."""
    E, X, C, Nt, S = [], [], [], [], []
    for r in rows:
        eng = r["engine"]
        if eng == skip:
            continue
        hs, ss, ts = grids[eng]
        h, st, tk = (cur_pick or {}).get(eng, (r["hold"], r["stop"], r["take"]))
        hd = data.get((eng, h))
        if hd is None:
            continue
        x, n = hd.outcome(ss.index(st), ts.index(tk))
        E.append(hd.entry)
        X.append(x)
        C.append(hd.code)
        Nt.append(n)
        S.append(hd.score)
    if not E:
        return (np.array([], np.int64), np.array([], np.int64), np.array([], object), np.array([], float),
                np.array([], float))
    return (np.concatenate(E), np.concatenate(X), np.concatenate(C), np.concatenate(Nt), np.concatenate(S))


def search_strategy(eng, r, data, grids, rows, slots, log=_log):
    """전략 하나의 격자 전부 → RET·MDD·N 배열(보유 × 손절 × 익절 × 해)."""
    hs, ss, ts = grids[eng]
    fixed = _fixed_arrays(data, grids, rows, eng)
    years = None
    RET = MDD = N = None
    t0 = time.time()
    for a, h in enumerate(hs):
        hd = data.get((eng, h))
        if hd is None:
            continue
        pool = Pool(fixed, hd, slots)
        if years is None:
            years = pool.years
            shape = (len(hs), len(ss), len(ts), len(years))
            RET, MDD, N = np.full(shape, np.nan), np.full(shape, np.nan), np.zeros(shape)
        for b in range(len(ss)):
            for c in range(len(ts)):
                x, n = hd.outcome(b, c)
                res = pool.run(x, n)
                for yi, y in enumerate(years):
                    v = res.get(y, (0.0, 0.0, 0))
                    RET[a, b, c, yi], MDD[a, b, c, yi], N[a, b, c, yi] = v
        log(f"  [{eng}] 보유 {h:>2}일: 후보 {hd.n:,}건 · 조합 {len(ss) * len(ts)} ({time.time() - t0:.0f}s)")
    return RET, MDD, N, years


def combined_check(rows, data, grids, slots, picks_by_year, final_pick):
    """모든 전략을 각자 고른 값으로 한꺼번에 바꾼 계좌 — 해마다 검증(해 Y 는 Y 이전으로 고른 값) + 전체 기간 고른 값 + 지금."""
    def run_with(pick):
        f = _fixed_arrays(data, grids, rows, None, pick)
        dummy = HoldData([], np.array([]), {}, [None], [None])
        pool = Pool(f, dummy, slots)
        return pool.run(np.array([], np.int64), np.array([], float))
    cur = run_with({})
    fin = run_with(final_pick)
    wf = {}
    for y in sorted(cur):
        pk = {eng: picks_by_year.get(eng, {}).get(y) for eng in picks_by_year}
        pk = {k: v for k, v in pk.items() if v is not None}
        if not pk:
            continue
        res = run_with(pk)
        if y in res:
            wf[y] = res[y]
    return cur, fin, wf


def _val(v, unit=""):
    return "없음" if v is None else (f"{v:+g}{unit}" if unit == "%" else f"{v:g}{unit}")


def _key_txt(k):
    return f"보유 {k[0]}일 · 손절 {_val(k[1], '%')} · 익절 {_val(k[2], '%')}"


def run(rows, slots, tag, holds=None, log=_log):
    from strategies.daily_loader import load_macro_daily
    t0 = time.time()
    log(f"[1] 일봉 로딩 — 대상 {', '.join(r['engine'] for r in rows)} · 합친 계좌 {slots}칸")
    df_full = load_macro_daily()
    df_full["date"] = df_full["date"].astype(str)
    df_full["code"] = df_full["code"].astype(str).str.zfill(6)
    df = df_full[df_full["date"] >= f"{FROM_YEAR - 3}0101"].reset_index(drop=True)
    ctx = {"df_full": df_full} if any(r["kind"] == "ai" for r in rows) else {}
    del df_full
    log(f"[2] 전략 × 보유일 백테스트·점수·가격 경로")
    data, grids = build_all(rows, df, ctx, holds, log=log)
    del df, ctx
    gc.collect()
    out_rows, tables, picks_by_year, final_pick = [], {}, {}, {}
    log(f"[3] 전략마다 격자 탐색(다른 전략은 지금 설정)")
    years = None
    for r in rows:
        eng = r["engine"]
        hs, ss, ts = grids[eng]
        cur = (r["hold"], r["stop"], r["take"])
        RET, MDD, N, ys = search_strategy(eng, r, data, grids, rows, slots, log=log)
        if RET is None:
            out_rows.append({"engine": eng, "error": "매매 없음"})
            continue
        years = years or ys
        cur_idx = (hs.index(cur[0]), ss.index(cur[1]), ts.index(cur[2]))
        ch = choose(RET, MDD, N, ys, cur_idx)
        val = lambda ix: (hs[ix[0]], ss[ix[1]], ts[ix[2]])   # noqa: E731
        yv = lambda ix: {y: (float(RET[ix + (i,)]), float(MDD[ix + (i,)]), int(N[ix + (i,)])) for i, y in enumerate(ys)}  # noqa: E731
        row = {"engine": eng, "live": r.get("live"), "kind": r["kind"], "th": r["th"], "status": ch["status"],
               "cur": list(cur), "cur_stats": _stats(yv(cur_idx)), "n_combos": int(np.prod(RET.shape[:3]))}
        if ch.get("best") is not None:
            b = ch["best"]
            row.update(best=list(val(b)), best_stats=_stats(yv(b)), wins=ch["wins"], oos_pick=ch["oos_pick"],
                       oos_cur=ch["oos_cur"], obj_best=round(ch["obj_best"], 2), obj_best_smooth=round(ch["obj_best_smooth"], 2),
                       obj_cur=None if ch["obj_cur"] is None else round(ch["obj_cur"], 2),
                       oos={str(y): dict(v, pick=list(val(v["pick"]))) for y, v in ch["oos"].items()},
                       top=[dict(t, key=list(val(t["idx"])), idx=None) for t in ch["top"]])
            picks_by_year[eng] = {y: val(p) for y, p in ch["wf_picks"].items()}
            final_pick[eng] = val(b) if ch["status"] == "권장" else cur
        else:
            row["why"] = ch.get("why")
        out_rows.append(row)
        tables[eng] = (hs, ss, ts, ys, RET, MDD, N)
        log(f"  → {eng}: {ch['status']} · " + (f"{_key_txt(val(ch['best']))} · 해마다 {ch['wins']}" if ch.get("best") else ""))
    log("[4] 모든 전략을 고른 값으로 한꺼번에 바꾼 계좌 확인")
    cur_all, fin_all, wf_all = combined_check(rows, data, grids, slots, picks_by_year, final_pick)
    comb = {"cur": _stats(cur_all), "final": _stats(fin_all), "final_pick": {k: list(v) for k, v in final_pick.items()}}
    if wf_all:
        ys2 = sorted(wf_all)
        comb["wf"] = {str(y): {"pick_ret": round(wf_all[y][0], 1), "cur_ret": round(cur_all[y][0], 1)} for y in ys2}
        comb["wf_wins"] = f"{sum(wf_all[y][0] > cur_all[y][0] for y in ys2)}/{len(ys2)}"
        comb["wf_pick"] = round((float(np.prod([1 + wf_all[y][0] / 100 for y in ys2])) - 1) * 100, 1)
        comb["wf_cur"] = round((float(np.prod([1 + cur_all[y][0] / 100 for y in ys2])) - 1) * 100, 1)
    res = {"made": datetime.now().strftime("%Y-%m-%d %H:%M"), "tag": tag, "slots": slots, "from_year": FROM_YEAR,
           "grid": {"holds": f"{min(HOLDS)}~{max(HOLDS)}", "stops": "없음·−30~−1%(1%)", "takes": "+1~+30%(1%)·없음",
                    "radius": RADIUS, "win_share": WIN_SHARE},
           "years": [int(y) for y in (years or [])], "rows": out_rows, "combined": comb,
           "min": round((time.time() - t0) / 60, 1)}
    return res, tables


# ── 저장·보고 ────────────────────────────────────────────────────────────────────
def save(res, tables, tag):
    os.makedirs(RESULTS_DIR, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    base = os.path.join(RESULTS_DIR, f"combo_exit_sweep_{tag}_{stamp}")
    with open(base + ".json", "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=1, default=str)
    fmt = lambda v: "" if v is None else format(v, "g")   # noqa: E731
    with gzip.open(base + ".csv.gz", "wt", encoding="utf-8-sig", newline="") as f:
        f.write("engine,hold,stop,take,year,ret,mdd,n\n")
        for eng, (hs, ss, ts, ys, RET, MDD, N) in tables.items():
            for a, h in enumerate(hs):
                for b, st in enumerate(ss):
                    for c, tk in enumerate(ts):
                        for i, y in enumerate(ys):
                            if not np.isnan(RET[a, b, c, i]):
                                f.write(f"{eng},{h},{fmt(st)},{fmt(tk)},{y},{RET[a, b, c, i]:.2f},{MDD[a, b, c, i]:.2f},"
                                        f"{int(N[a, b, c, i])}\n")
    if tag == "real":
        reco = {"made": res["made"], "slots": res["slots"], "source": os.path.basename(base) + ".json",
                "rules": {r["engine"]: {"holding": r["best"][0], "stop": r["best"][1], "take": r["best"][2],
                                        "status": r["status"], "wins": r.get("wins"), "live": r.get("live")}
                          for r in res["rows"] if r.get("best")}}
        os.makedirs(os.path.dirname(RECO_PATH), exist_ok=True)
        with open(RECO_PATH + ".tmp", "w", encoding="utf-8") as f:
            json.dump(reco, f, ensure_ascii=False, indent=1)
        os.replace(RECO_PATH + ".tmp", RECO_PATH)
    note = write_note(res, tag)
    return base, note


def note_text(res, tag):
    who = "본계좌 지금 설정" if tag == "real" else "백테스트 탭에서 고른 전략"
    C = res["combined"]
    adv = [r for r in res["rows"] if r.get("status") == "권장"]
    head = (f"권장 {len(adv)}개 — " + ", ".join(f"{r['engine']} {_key_txt(r['best'])}" for r in adv)) if adv else "모든 전략 '지금 유지'"
    L = [f"# {res['made'][:10]} 합친 계좌 촘촘 탐색 — {who}({res['slots']}칸 공유)",
         "",
         f"> 요약: {head}. 합친 계좌 지금 연복리 {C['cur']['cagr']}% → 고른 값 {C['final']['cagr']}%"
         + (f", 해마다 검증 {C.get('wf_wins')}(누적 {C.get('wf_pick')}% vs 지금 {C.get('wf_cur')}%)" if C.get("wf_wins") else "") + ".",
         "",
         f"- 작성: combo_exit_sweep.py 자동 ({res['min']}분) · 해 {res['years'][0] if res['years'] else '-'}~{res['years'][-1] if res['years'] else '-'}",
         f"- 격자: 보유 {res['grid']['holds']}일 × 손절 {res['grid']['stops']} × 익절 {res['grid']['takes']} — 전략마다 약 2만 조합",
         "- 계좌: 예수금 하나 · 전체 칸 공유(칸 없음) · 같은 날 후보는 전략 구분 없이 점수 높은 순 · 이미 든 종목 재매수 안 함 · 금액 = 현금 ÷ 빈 칸",
         "- 판정: 종가가 선을 넘으면 다음날 시가 청산(만기 상한) · 점수 = 해 평균 수익 + 0.3×해 평균 MDD",
         f"- 고르기: 이웃(±{res['grid']['radius']}칸) 평균 최고 · 해마다 검증(그 해 이전만 보고 고른 값) {int(WIN_SHARE * 100)}% 이상 이기면 '권장'",
         "", "## 전략별", "",
         "| 전략 | 판정 | 지금 | 고른 값 | 지금 연복리 / MDD | 고른 값 연복리 / MDD | 해마다 검증 |",
         "|---|---|---|---|---|---|---|"]
    for r in res["rows"]:
        if r.get("error") or not r.get("best"):
            L.append(f"| {r['engine']} | {r.get('status', '실패')} | - | - | - | - | {r.get('why') or r.get('error') or ''} |")
            continue
        cs, bs = r["cur_stats"], r["best_stats"]
        L.append(f"| {r['engine']} | **{r['status']}** | {_key_txt(r['cur'])} | {_key_txt(r['best'])} | "
                 f"{cs['cagr']}% / {cs['mdd']}% | {bs['cagr']}% / {bs['mdd']}% | {r['wins']} (누적 {r['oos_pick']}% vs {r['oos_cur']}%) |")
    L += ["", "### 전략별 상위 10(이웃 평균 점수)", ""]
    for r in res["rows"]:
        if r.get("top"):
            L.append(f"- **{r['engine']}**: " + " · ".join(f"{_key_txt(t['key'])}({t['smooth']})" for t in r["top"][:10]))
    L += ["", "### 해마다 검증(그 해 이전만 보고 고른 값 → 그 해 결과)", ""]
    for r in res["rows"]:
        if r.get("oos"):
            L.append(f"- **{r['engine']}**: " + " · ".join(f"{y} {_key_txt(v['pick'])} {v['pick_ret']:+.1f}% vs 지금 {v['cur_ret']:+.1f}%"
                                                        for y, v in sorted(r["oos"].items())))
    L += ["", "## 모든 전략을 고른 값으로 한꺼번에", "",
          f"- 지금 설정: 연복리 {C['cur']['cagr']}% · 해평균 MDD {C['cur']['mdd']}% · 해별 {C['cur']['years']}",
          f"- 고른 값('권장'만 바꿈): 연복리 {C['final']['cagr']}% · 해평균 MDD {C['final']['mdd']}% · 해별 {C['final']['years']}"]
    if C.get("wf"):
        L.append(f"- 해마다 검증: {C['wf_wins']} · " + " · ".join(f"{y} {v['pick_ret']:+.1f}% vs {v['cur_ret']:+.1f}%" for y, v in C["wf"].items()))
    L += ["", "## 한계", "",
          "- 과거 기준이다. 조합이 많을수록 우연히 좋아 보이는 값이 섞인다 — 그래서 이웃 평균·해마다 검증으로만 권장한다.",
          "- 익절은 실제로는 장중 지정가인데 여기선 종가 판정 → 다음날 시가(보수적). 체결·호가 차이는 반영 안 됨.",
          "- 한 전략씩 바꿔 본 결과다(다른 전략은 지금 설정). 둘 이상을 함께 바꾼 효과는 마지막 '한꺼번에' 줄로만 확인했다.",
          "- 설정은 바꾸지 않았다. 바꿀지는 사용자가 정한다."]
    return "\n".join(L) + "\n"


def write_note(res, tag):
    os.makedirs(ANALYSIS_DIR, exist_ok=True)
    p = os.path.join(ANALYSIS_DIR, f"{res['made'][:10].replace('-', '')}_combo_exit_sweep_{tag}.md")
    with open(p, "w", encoding="utf-8") as f:
        f.write(note_text(res, tag))
    return p


def telegram(res, tag):
    C = res["combined"]
    lines = [f"🧺 [합친 계좌 촘촘 탐색 · {'본계좌' if tag == 'real' else '고른 전략'}] {res['slots']}칸 공유 · {res['min']}분"]
    for r in res["rows"]:
        if r.get("best"):
            lines.append(f"  {r['engine']}: {r['status']} — " + (f"{_key_txt(r['best'])} (해마다 {r['wins']})" if r["status"] == "권장"
                                                                 else f"지금 {_key_txt(r['cur'])} 유지 (최고 후보 {_key_txt(r['best'])}, 해마다 {r['wins']})"))
        else:
            lines.append(f"  {r['engine']}: {r.get('status', '실패')} {r.get('why') or r.get('error') or ''}")
    lines.append(f"  계좌 전체: 지금 연 {C['cur']['cagr']}% → 고른 값 {C['final']['cagr']}%"
                 + (f" · 해마다 검증 {C['wf_wins']}" if C.get("wf_wins") else ""))
    lines.append("  자세히: 대시보드 데이터+로그 📒 분석 기록 (설정은 안 바꿈)")
    try:
        import notifier
        notifier.safe_send("\n".join(lines))
    except Exception:
        pass


def main(argv=None):
    ap = argparse.ArgumentParser(description="합친 계좌 촘촘 탐색(전략마다 보유 5~25일 × 손절 −30~−1% × 익절 +1~+30%)")
    ap.add_argument("--names", default="", help="엔진 전략명(쉼표) — 비우면 본계좌 지금 설정")
    ap.add_argument("--slots", type=int, default=None, help="합친 계좌 전체 칸(고른 전략일 때, 기본 3)")
    ap.add_argument("--holds", default="", help="보유일 목록(쉼표, 시험용)")
    a = ap.parse_args(argv)
    os.chdir(HERE)
    names = [n.strip() for n in a.names.split(",") if n.strip()]
    if names:
        rows, slots = custom_setup(names, a.slots or 3)
        tag = "custom"
    else:
        rows, slots = real_setup()
        tag = "real"
    if len(rows) < 2:
        print("[ERROR] 합칠 전략이 2개 이상이어야 합니다")
        return 1
    holds = [int(x) for x in a.holds.split(",") if x.strip()] or None
    try:
        res, tables = run(rows, slots, tag, holds=holds)
    except Exception as e:
        try:
            import notifier
            notifier.safe_send(f"🚨 [합친 계좌 촘촘 탐색] 실패: {type(e).__name__}: {str(e)[:150]}")
        except Exception:
            pass
        raise
    base, note = save(res, tables, tag)
    _log(f"저장: {base}.json · .csv.gz · {note}")
    print(note_text(res, tag))
    telegram(res, tag)
    return 0


if __name__ == "__main__":
    sys.exit(main())
