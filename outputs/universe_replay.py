# -*- coding: utf-8 -*-
"""
universe_replay.py — "6/30부터 국내 전체(코스피+코스닥)로 매매했다면?" 계좌 규칙 재현 시뮬. (2026-12-07)

무엇을 하나
  키움 안C · KIS 안D · 키움 본계좌의 **지금 설정**(전략·전략별 칸/칸 없음·보유일·손절·익절·본계좌 금액 상한·
  강도 기준·면제·점수 방식)을 그대로 써서, 2026-06-30 부터 오늘까지 하루씩 장부를 굴린다.
    유니버스 ① 코스닥만(지금)   ② 국내 전체(코스피+코스닥)
    선정 방식(--modes, 기본 전부)
      account = 계좌 설정 그대로 — 전략마다 그 계좌의 점수 방식(강도 v1/v2 · 본계좌는 전략별 개선 AI 가능)으로
                기준 미달은 버리고(면제 전략은 안 버림) 점수 높은 순으로 칸을 채운다 = 라이브 트레이더와 같은 판단
      v2      = 모든 전략을 강도 v2 로 판단(기준: 계좌 강도 기준)
      ai      = 모든 전략을 개선 AI 로 판단(기준: AI 기준, 기본 5 = 그 전략 평균)
      tv      = 점수 없이 거래대금 순(비교용 바탕선)
  어떤 종목을 언제·어떤 전략으로·어떤 판단(점수)으로 사고팔았는지 한 줄씩 남긴다.

점수 계산(기간 백테스트 테스트기와 같은 방식 — period_backtest.run_job)
  · 강도 v2: 전략마다 db/strength_v2/<전략>_train.pkl(그 전략의 과거 매매)로 해마다 그 이전 매매만 학습해 채점
  · 개선 AI: 저장된 모든 전략 학습표 + 가격 피처(ai_features)로 해마다 풀링 학습해 채점
  · 학습표는 **코스닥 매매로만** 만들어져 있다 → 코스피 신호 점수는 '코스닥에서 배운 기준을 코스피에 적용'한 값.
    또 수급·신용 피처는 stock.db 에 그 종목 자료가 있어야 채워진다(없으면 결측 → 모델이 결측 그대로 처리).
    → 콘솔·대시보드에 '점수를 매긴 신호 비율'을 시장별로 보여준다(코스피가 낮으면 결과 해석 주의).
  · 점수를 못 매긴 신호: 기준이 있는 전략에선 빠지고(라이브와 같음), 면제 전략에선 거래대금 순으로 뒤에 선다.

매매 규칙(라이브 트레이더와 맞춤)
  · 신호 = 엔진 전략이 그날 낸 신호 → 다음 거래일 시가 매수
  · 칸보다 후보가 많으면 점수 높은 순(같으면 거래대금 큰 순), 전략 우선순위 순서로 전략별 칸을 채움 / 칸 없음이면 전체 10종목
  · 예산 = 남은 현금 ÷ 남은 빈칸(균등분배), 최소 주문 10만 원, 이미 가진 종목은 건너뜀
  · 청산: 익절(그날 고가가 목표가 이상 → 목표가) → 손절(종가가 손절선 이하 → 그 종가) → 만기(진입일 포함 N일째 종가)
  · 비용: 왕복 0.33%(수수료 0.015×2 + 슬리피지 0.05×2 + 거래세 0.20) — 엔진과 동일
  · 아침 매수는 그날 매도대금을 못 쓴다(매도는 15시대) — 라이브와 같다

라이브와 다른 점(한계)
  · 점수는 '해마다 그 이전 매매로 학습'(워크포워드) — 라이브는 지금 모델 하나로 채점한다.
  · 손절은 종가 기준(KIS 장중 손절 감시는 더 빨리 끊는다), 상한가 제외·일일 손실 한도·킬스위치 미반영.
  · 지금 설정을 6/30 부터 적용(그동안 설정을 바꾼 이력은 무시).

실행 (코스피 일봉을 최신까지 채운 뒤 — python backfill_kospi_daily.py --start 20180614)
  python universe_replay.py                       # 3계좌 × 2유니버스 × 4선정
  python universe_replay.py --modes account,tv --accounts kis
저장: results/universe_replay_YYYYMMDD.xlsx (요약·전략별·매매내역·일별자산) — openpyxl 없으면 CSV 4개
      + results/universe_replay_latest.json (대시보드 백테스트 탭 패널 · 천억이 탭 '재현' 칸이 읽음)
"""
import argparse
import copy
import gc
import json
import os
import sys
import time
from collections import defaultdict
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

START = "20260630"
CAPITAL0 = 10_000_000
MIN_ORDER = 100_000
POOL_MAX = 10
UNI_LABEL = {"kosdaq": "코스닥만", "all": "국내 전체"}
MODES = ("account", "v2", "ai", "tv")
VER_NAME = {"v1": "강도 v1", "v2": "강도 v2", "ai": "개선 AI"}
TV_LABEL = "거래대금 순(강도·AI 미사용)"
SELECTION = TV_LABEL                    # 예전 결과 파일·대시보드 기본값과의 호환
V2_MIN_FALLBACK = 5.7                   # 계좌가 AI 방식일 때 '모두 강도 v2' 줄의 기준(키움·KIS 기본과 같음)


def _cost_pct(costs, date):
    tax = (costs.get("tax_by_year") or {}).get(str(date)[:4], costs.get("tax_pct", 0.20))
    return 2 * costs.get("fee_pct", 0.015) + 2 * costs.get("slip_pct", 0.05) + tax


def _load_names():
    p = os.path.join(HERE, "name_cache.csv")
    names, mkts = {}, {}
    if os.path.exists(p):
        try:
            d = pd.read_csv(p, dtype={"code": str}, encoding="utf-8-sig")
            d["code"] = d["code"].astype(str).str.zfill(6)
            names = dict(zip(d["code"], d["name"].astype(str)))
            if "market" in d.columns:
                mkts = dict(zip(d["code"], d["market"].astype(str)))
        except Exception as e:
            print(f"[warn] name_cache.csv 읽기 실패: {e}")
    return names, mkts


# ── 신호 ──────────────────────────────────────────────────────────────────────
def build_signals(strat_objs, df, costs, start, log=print):
    """{engine: {"by": {entry_date: [(code, tv), ...]}, "trades": [엔진 매매, ...]}} — 진입만 쓴다(청산은 장부가 판정)."""
    out = {}
    for eng, s in strat_objs.items():
        t1 = time.time()
        try:
            trades = s.backtest(df.copy(), costs) or []
        except Exception as e:
            log(f"    [warn] {eng}: 백테스트 오류 — 이 전략 신호 없음 ({e})")
            trades = []
        keep = [t for t in trades if str(t.entry_date) >= start]
        by = defaultdict(list)
        for t in keep:
            by[str(t.entry_date)].append((str(t.code).zfill(6), float(t.score or 0)))
        out[eng] = {"by": by, "trades": keep}
        del trades
        gc.collect()
        log(f"    {eng}: {start} 이후 진입 신호 {len(keep):,}건 ({time.time() - t1:.0f}s)")
    return out


# ── 점수(강도 v1/v2 · 개선 AI) ─────────────────────────────────────────────────
def score_signals(versions, sigs, df, kospi_codes, log=print):
    """→ ({ver: {(engine, code, entry_date): 점수}}, {ver: {"코스닥": [매김, 전체], "코스피": [...]}}, 경고 목록)"""
    scores, cov, warns = {}, {}, []
    engs = [e for e in sigs if sigs[e]["trades"]]
    allt = [t for e in engs for t in sigs[e]["trades"]]
    keys = [(e, str(t.code).zfill(6), str(t.entry_date)) for e in engs for t in sigs[e]["trades"]]
    if not allt or not versions:
        return scores, cov, warns
    import strength_backtest as SB
    X0 = None
    for ver in versions:
        t1 = time.time()
        sc = np.full(len(allt), np.nan)
        try:
            if ver == "v1":
                sc, _ = SB.score_trades(df, allt, log=log)
            else:
                if X0 is None:
                    log("    점수 피처 계산(신호일 기준)…")
                    X0 = SB.trade_features(df, allt, log=log)
                if ver == "v2":
                    import strength_model as SM
                    pos = 0
                    for e in engs:
                        k = len(sigs[e]["trades"])
                        p = SM.train_path(e)
                        if os.path.exists(p):
                            yrs = [str(t.entry_date)[:4] for t in sigs[e]["trades"]]
                            sc[pos:pos + k], _ = SM.walk_forward(pd.read_pickle(p), X0.iloc[pos:pos + k].reset_index(drop=True), yrs)
                        else:
                            warns.append(f"강도 v2: {e} 학습표 없음(db/strength_v2/{e}_train.pkl) — 이 전략 점수 없음")
                        pos += k
                elif ver == "ai":
                    import ai_features as AF
                    import ai_model as AIM
                    log("    개선 AI 가격 피처·학습표 준비(수 분)…")
                    pan = AF.panel(df)
                    X = AF.attach(X0.copy(), pan=pan)
                    T_all = AIM.load_tables(pan=pan)
                    pos = 0
                    for e in engs:
                        k = len(sigs[e]["trades"])
                        yrs = [str(t.entry_date)[:4] for t in sigs[e]["trades"]]
                        sc[pos:pos + k], _ = AIM.walk_forward(T_all, X.iloc[pos:pos + k].reset_index(drop=True), yrs, e)
                        pos += k
                    del T_all, pan, X
        except Exception as ex:
            warns.append(f"{VER_NAME.get(ver, ver)} 점수 계산 실패 — {type(ex).__name__}: {str(ex)[:150]}")
            sc = np.full(len(allt), np.nan)
        gc.collect()
        sc = np.asarray(sc, dtype=float)
        scores[ver] = {k: float(v) for k, v in zip(keys, sc) if v == v}
        c = {"코스닥": [0, 0], "코스피": [0, 0]}
        for (e, code, d), v in zip(keys, sc):
            m = "코스피" if code in kospi_codes else "코스닥"
            c[m][1] += 1
            c[m][0] += 1 if v == v else 0
        cov[ver] = c
        log(f"    {VER_NAME.get(ver, ver)} 점수: 코스닥 {c['코스닥'][0]:,}/{c['코스닥'][1]:,}"
            f" · 코스피 {c['코스피'][0]:,}/{c['코스피'][1]:,} 신호 ({time.time() - t1:.0f}s)")
    return scores, cov, warns


def selection_rules(view, mode):
    """→ ({라이브이름: (점수방식|None, 기준|None, 면제여부)}, 라벨)"""
    rules = {}
    for ln in view["priority"]:
        if mode == "tv":
            rules[ln] = (None, None, True)
            continue
        own = view.get("score_by", {}).get(ln) or view.get("strength_version", "v2")
        ex = ln in view.get("exempt", set())
        if mode == "account":
            ver, thr = own, view.get("min_strength_by", {}).get(ln)
        elif mode == "ai":
            ver = "ai"
            thr = view.get("min_strength_by", {}).get(ln) if own == "ai" else view.get("min_ai", 5.0)
        else:                                               # v2
            ver = "v2"
            if own == "v2":
                thr = view.get("min_strength_by", {}).get(ln)
            else:
                thr = view.get("min_strength") if view.get("strength_version") in ("v1", "v2") else V2_MIN_FALLBACK
        rules[ln] = (ver, thr, ex)
    if mode == "tv":
        label = TV_LABEL
    elif mode == "account":
        vs = sorted({VER_NAME.get(r[0], r[0]) for r in rules.values() if r[0]})
        label = f"계좌 설정({'·'.join(vs) or '점수'})"
    else:
        label = f"{VER_NAME[mode]} 순"
    return rules, label


# ── 장부 ─────────────────────────────────────────────────────────────────────
def simulate(acc_view, signals, px, cal, costs, capital, names, mkts, kospi_codes, acc_label, uni_label,
             mode="tv", scores=None):
    """하루씩 장부를 굴린다 → (trades, equity rows)."""
    prio = list(acc_view["priority"])                      # 라이브 이름, 우선순위 순
    eng_of = acc_view["engine"]
    slots = acc_view["slots"]
    pool = acc_view.get("slot_mode") == "pool"
    stop, take, hold = acc_view["stop"], acc_view["take"], acc_view["holding"]
    cap = acc_view.get("cap") or {}
    rules, sel_label = selection_rules(acc_view, mode)
    scores = scores or {}
    cash = float(capital)
    pos = {}                                               # code → dict
    trades, eq = [], []
    last_close = {}
    idx = {d: i for i, d in enumerate(cal)}

    def market_of(code):
        if code in kospi_codes:
            return "코스피"
        m = mkts.get(code, "")
        return "코스피" if m.upper().startswith("KOSPI") else "코스닥"

    def cands_for(ln, d):
        """그 전략의 그날 후보 → [(점수|nan, 거래대금, code)] — 기준 미달 제외, 점수 높은 순(같으면 거래대금)."""
        ver, thr, ex = rules[ln]
        eng = eng_of[ln]
        out = []
        for code, tv in signals.get(eng, {}).get("by", {}).get(d, []):
            s = scores.get(ver, {}).get((eng, code, d), float("nan")) if ver else float("nan")
            if ver and not ex and thr is not None and not (s == s and s >= thr):
                continue                                   # 기준 미달·점수 없음 — 라이브처럼 버림(면제 전략 제외)
            out.append((s, tv, code))
        out.sort(key=lambda x: (-(x[0] if x[0] == x[0] else -1e9), -x[1]))
        return out

    def row(p, code, d, price, reason, closed):
        sc = p.get("score")
        return {
            "계좌": acc_label, "유니버스": uni_label, "모드": mode, "선정": sel_label, "전략": p["strategy"],
            "점수": None if sc is None or sc != sc else round(sc, 2), "종목코드": code,
            "종목명": names.get(code, ""), "시장": market_of(code),
            "신호일": p["signal_date"], "매수일": p["entry_date"], "매수가": round(p["entry_px"], 2), "수량": p["qty"],
            "매수금액": round(p["qty"] * p["entry_px"]), "매도일": d if closed else "", "매도가": round(price, 2),
            "청산사유": reason, "보유일": idx[d] - idx[p["entry_date"]] + 1,
            "수익률%": round((price / p["entry_px"] - 1) * 100 - (_cost_pct(costs, d) if closed else 0), 2),
            "손익(원)": round(p["qty"] * (price - p["entry_px"])
                            - (p["qty"] * p["entry_px"] * _cost_pct(costs, d) / 100 if closed else 0)),
        }

    def close_pos(code, d, price, reason):
        nonlocal cash
        p = pos.pop(code)
        cost = p["qty"] * p["entry_px"] * _cost_pct(costs, d) / 100
        cash += p["qty"] * price - cost
        trades.append(row(p, code, d, price, reason, True))

    for i, d in enumerate(cal):
        day = px.get(d, {})
        # ── 1) 아침 매수(시가) — 오늘 매도대금은 아직 못 씀 ─────────────────────────────
        held_by = defaultdict(int)
        for p in pos.values():
            held_by[p["strategy"]] += 1
        if pool:
            total_free = max(0, POOL_MAX - len(pos))
            allc = [(s, tv, ln, code) for ln in prio for s, tv, code in cands_for(ln, d)]
            allc.sort(key=lambda x: (-(x[0] if x[0] == x[0] else -1e9), -x[1]))
            groups = [(total_free, [(ln, code, s) for s, tv, ln, code in allc])]
        else:
            plan = [(ln, max(0, slots.get(ln, 0) - held_by[ln])) for ln in prio]
            total_free = sum(a for _, a in plan)
            groups = [(avail, [(ln, code, s) for s, tv, code in cands_for(ln, d)]) for ln, avail in plan]
        placed = 0
        for avail, cands in groups:
            n_this = 0
            for ln, code, s in cands:
                if n_this >= avail or placed >= total_free:
                    break
                if code in pos:
                    continue
                bar = day.get(code)
                if not bar or not bar[0] or bar[0] <= 0:
                    continue
                o = bar[0]
                budget = cash / max(1, total_free - placed)
                if ln in cap:
                    used = sum(p["qty"] * p["entry_px"] for p in pos.values() if p["strategy"] == ln)
                    budget = min(budget, max(0.0, cap[ln] - used))
                qty = int(budget // o)
                if qty < 1 or qty * o < MIN_ORDER:
                    continue
                cash -= qty * o
                prev = cal[i - 1] if i > 0 else d
                pos[code] = {"strategy": ln, "entry_date": d, "entry_px": o, "qty": qty, "score": s,
                             "signal_date": prev, "exit_idx": i + int(hold.get(ln, 20)) - 1}
                n_this += 1
                placed += 1
        # ── 2) 장중·마감 청산: 익절(고가) → 손절(종가) → 만기(종가) ─────────────────────
        for code in list(pos):
            p = pos[code]
            bar = day.get(code)
            if not bar:
                continue                                      # 거래정지 등 — 다음 거래일로
            o, h, c = bar
            if c and c > 0:
                last_close[code] = c
            tk, st = take.get(p["strategy"]), stop.get(p["strategy"])
            if tk is not None and h and h >= p["entry_px"] * (1 + tk):
                close_pos(code, d, p["entry_px"] * (1 + tk), f"익절(+{tk * 100:.0f}%)")
            elif st is not None and c and c <= p["entry_px"] * (1 + st):
                close_pos(code, d, c, f"손절({st * 100:.0f}%)")
            elif i >= p["exit_idx"] and c and c > 0:
                close_pos(code, d, c, "만기")
        mv = sum(p["qty"] * last_close.get(code, p["entry_px"]) for code, p in pos.items())
        eq.append({"계좌": acc_label, "유니버스": uni_label, "모드": mode, "선정": sel_label, "날짜": d,
                   "현금": round(cash), "평가금액": round(mv), "총자산": round(cash + mv), "보유종목수": len(pos)})

    d = cal[-1]
    for code, p in pos.items():                              # 아직 보유 중 — 마지막 종가로 평가만
        trades.append(row(p, code, d, last_close.get(code, p["entry_px"]), "보유중(평가)", False))
    return trades, eq


def summarize(trades, eq, capital):
    rows = []
    tdf, edf = pd.DataFrame(trades), pd.DataFrame(eq)
    if edf.empty:
        return pd.DataFrame()
    if "선정" not in edf.columns:
        edf["선정"] = SELECTION
    if not tdf.empty and "선정" not in tdf.columns:
        tdf["선정"] = SELECTION
    for (acc, uni, sel), e in edf.groupby(["계좌", "유니버스", "선정"], sort=False):
        t = tdf[(tdf["계좌"] == acc) & (tdf["유니버스"] == uni) & (tdf["선정"] == sel)] if not tdf.empty else tdf
        closed = t[t["청산사유"] != "보유중(평가)"] if not t.empty else t
        v = e["총자산"].astype(float)
        mdd = float(((v / v.cummax()) - 1).min() * 100) if len(v) else 0.0
        rows.append({
            "계좌": acc, "유니버스": uni, "모드": e["모드"].iloc[0] if "모드" in e.columns else "tv", "선정": sel,
            "시작": e["날짜"].iloc[0], "끝": e["날짜"].iloc[-1],
            "시작자산": capital, "최종자산": int(v.iloc[-1]), "수익률%": round((v.iloc[-1] / capital - 1) * 100, 2),
            "MDD%": round(mdd, 2), "청산 매매": len(closed),
            "승률%": round((closed["수익률%"] > 0).mean() * 100, 1) if len(closed) else None,
            "평균수익%": round(closed["수익률%"].mean(), 2) if len(closed) else None,
            "보유중": int((t["청산사유"] == "보유중(평가)").sum()) if not t.empty else 0,
            "코스피 매매": int((t["시장"] == "코스피").sum()) if not t.empty else 0,
            "코스닥 매매": int((t["시장"] == "코스닥").sum()) if not t.empty else 0,
        })
    return pd.DataFrame(rows)


def by_strategy(trades):
    t = pd.DataFrame(trades)
    if t.empty:
        return t
    if "선정" not in t.columns:
        t["선정"] = SELECTION
    g = t.groupby(["계좌", "유니버스", "선정", "전략"], sort=False)
    out = g.agg(매매=("수익률%", "size"), 승률=("수익률%", lambda x: round((x > 0).mean() * 100, 1)),
                평균수익=("수익률%", lambda x: round(x.mean(), 2)), 손익합=("손익(원)", "sum"),
                코스피=("시장", lambda x: int((x == "코스피").sum()))).reset_index()
    return out.rename(columns={"승률": "승률%", "평균수익": "평균수익%", "손익합": "손익합(원)", "코스피": "코스피 매매"})


def main():
    ap = argparse.ArgumentParser(description="6/30~ 계좌 규칙 재현: 코스닥만 vs 국내 전체 × 선정 방식")
    ap.add_argument("--accounts", default="kiwoom,kis,kiwoom_real")
    ap.add_argument("--start", default=START)
    ap.add_argument("--capital", type=int, default=CAPITAL0)
    ap.add_argument("--universes", default="kosdaq,all")
    ap.add_argument("--modes", default=",".join(MODES), help="account(계좌 설정)·v2·ai·tv(거래대금) 중 쉼표로")
    args = ap.parse_args()

    os.chdir(HERE)
    import live_config as LC
    import strategy_engine as SE
    from market_compare import load_universe, KOSPI_DIR

    accs = [a.strip() for a in args.accounts.split(",") if a.strip() in LC.ALL_ACCOUNTS]
    unis = [u.strip() for u in args.universes.split(",") if u.strip() in UNI_LABEL]
    modes = [m.strip() for m in args.modes.split(",") if m.strip() in MODES] or ["account"]
    cfg = LC.load()
    views = {a: LC.account(a, cfg) for a in accs}
    engines = {s.name: s for s in SE.ALL_STRATEGIES}

    if "all" in unis:
        kf = sorted(f for f in os.listdir(KOSPI_DIR) if f[:8].isdigit() and f.endswith(".csv")) \
            if os.path.isdir(KOSPI_DIR) else []
        if not kf:
            print(f"[ERROR] {KOSPI_DIR} 에 코스피 일봉이 없습니다 — python backfill_kospi_daily.py --start 20180614 먼저")
            sys.exit(1)
        print(f"[코스피 일봉] {kf[0][:8]} ~ {kf[-1][:8]}")

    # 필요한 점수 방식: 계좌 설정이 쓰는 것 + 강제 모드
    need_vers = set()
    if "account" in modes:
        for v in views.values():
            for ln in v["priority"]:
                need_vers.add(v.get("score_by", {}).get(ln) or v.get("strength_version", "v2"))
    need_vers |= {m for m in modes if m in ("v2", "ai")}
    need_vers = [x for x in ("v1", "v2", "ai") if x in need_vers]
    print(f"[선정 방식] {', '.join(modes)} · 점수 계산: {', '.join(VER_NAME[v] for v in need_vers) or '없음'}")

    names, mkts = _load_names()
    t0 = time.time()
    all_trades, all_eq = [], []
    last_dates, coverage, warnings = {}, {}, []
    for u in unis:
        print(f"\n=== [{UNI_LABEL[u]}] 일봉 로딩 ===")
        df = load_universe(u, None, None)
        df["date"] = df["date"].astype(str)
        last_dates[u] = str(df["date"].max())
        kospi_codes = set()
        if u == "all":                                     # 시작일 이후 코스피 파일의 종목코드만 빠르게
            for f in sorted(os.listdir(KOSPI_DIR)):
                if f[:8].isdigit() and f.endswith(".csv") and f[:8] >= args.start:
                    try:
                        kospi_codes |= set(pd.read_csv(os.path.join(KOSPI_DIR, f), usecols=["code"], dtype={"code": str},
                                                       encoding="utf-8-sig")["code"].str.zfill(6))
                    except Exception:
                        pass
        print(f"    {len(df):,}행 · {df['code'].nunique():,}종목 · ~{last_dates[u]}")
        cal = sorted(x for x in df["date"].unique() if x >= args.start)
        sub = df[df["date"] >= args.start]
        px = defaultdict(dict)
        for code, d, o, h, c in zip(sub["code"].astype(str), sub["date"],
                                    sub["open"].astype(float), sub["high"].astype(float), sub["close"].astype(float)):
            px[d][code] = (o, h, c)
        del sub
        need = {}
        for a, v in views.items():
            for ln, eng in v["engine"].items():
                if eng not in engines:
                    print(f"    [warn] {LC.ACCOUNT_LABEL[a]}: 엔진에 없는 전략 {eng} — 건너뜀")
                    continue
                s = copy.copy(engines[eng])
                if hasattr(s, "holding_days"):
                    s.holding_days = int(v["holding"].get(ln, getattr(s, "holding_days", 20)))
                need[eng] = s                                   # 신호(진입)는 보유일과 무관 — 엔진당 1회
        print(f"    신호 만들기: {len(need)}개 전략")
        sigs = build_signals(need, df, SE.DEFAULT_COSTS, args.start)
        scores, cov, w = score_signals(need_vers, sigs, df, kospi_codes)
        coverage[u] = cov
        warnings += [f"[{UNI_LABEL[u]}] {x}" for x in w]
        for x in w:
            print(f"    [warn] {x}")
        del df
        gc.collect()
        for a, v in views.items():
            lab = LC.ACCOUNT_LABEL[a]
            v2 = dict(v)
            v2["priority"] = [ln for ln in v["priority"] if v["engine"][ln] in sigs]
            for m in modes:
                tr, eq = simulate(v2, sigs, px, cal, SE.DEFAULT_COSTS, args.capital, names, mkts, kospi_codes,
                                  lab, UNI_LABEL[u], mode=m, scores=scores)
                all_trades += tr
                all_eq += eq
                fin = eq[-1]["총자산"] if eq else args.capital
                sel = eq[-1]["선정"] if eq else m
                print(f"    > {lab} · {sel}: 매매 {len(tr)}건 · 최종 {fin:,}원 ({(fin / args.capital - 1) * 100:+.1f}%)")
        del px, sigs, scores
        gc.collect()

    if len(set(last_dates.values())) > 1:
        print(f"\n[주의] 유니버스별 마지막 날짜가 다릅니다 {last_dates} — 코스피 일봉을 최신까지 채운 뒤 다시 돌리세요.")

    summ = summarize(all_trades, all_eq, args.capital)
    strat = by_strategy(all_trades)
    tdf = pd.DataFrame(all_trades)
    edf = pd.DataFrame(all_eq)
    if not tdf.empty:
        tdf = tdf.sort_values(["계좌", "유니버스", "모드", "매수일", "전략"])

    print(f"\n{'=' * 110}\n요약 — {args.start} ~ (시작 {args.capital:,}원)\n{'=' * 110}")
    if not summ.empty:
        with pd.option_context("display.width", 220, "display.max_columns", 30):
            print(summ.drop(columns=["모드"]).to_string(index=False))
    for u, cv in coverage.items():
        for ver, c in cv.items():
            k, p = c["코스닥"], c["코스피"]
            print(f"  [점수 커버리지·{UNI_LABEL[u]}] {VER_NAME.get(ver, ver)}: 코스닥 {k[0]:,}/{k[1]:,}"
                  + (f" · 코스피 {p[0]:,}/{p[1]:,}" if p[1] else ""))

    os.makedirs("results", exist_ok=True)
    stamp = f"{datetime.now():%Y%m%d}"
    out = os.path.join("results", f"universe_replay_{stamp}.xlsx")
    try:
        import openpyxl  # noqa: F401
        tmp = out + ".tmp.xlsx"
        with pd.ExcelWriter(tmp, engine="openpyxl") as wr:
            summ.to_excel(wr, sheet_name="요약", index=False)
            strat.to_excel(wr, sheet_name="전략별", index=False)
            tdf.to_excel(wr, sheet_name="매매내역", index=False)
            edf.to_excel(wr, sheet_name="일별자산", index=False)
        os.replace(tmp, out)
        print(f"\n저장: {out}")
    except ImportError:
        for nm, d in (("요약", summ), ("전략별", strat), ("매매내역", tdf), ("일별자산", edf)):
            p = os.path.join("results", f"universe_replay_{stamp}_{nm}.csv")
            d.to_csv(p, index=False, encoding="utf-8-sig")
        print("\n저장: results/universe_replay_*_{요약,전략별,매매내역,일별자산}.csv (openpyxl 없음)")
    save_latest_json(summ, strat, tdf, edf, args, last_dates, modes=modes, coverage=coverage, warnings=warnings)
    print(f"(총 {(time.time() - t0) / 60:.0f}분) — 점수는 코스닥 매매로 학습된 모델(코스피는 적용만) · 손절 종가 기준")


def _records(df):
    return json.loads(df.to_json(orient="records", force_ascii=False)) if df is not None and not df.empty else []


def save_latest_json(summ, strat, tdf, edf, args, last_dates, modes=("tv",), coverage=None, warnings=None,
                     path=os.path.join("results", "universe_replay_latest.json")):
    """[2026-12-07] 대시보드 '국내 전체 확장 검증' 패널 · 천억이 탭 재현 칸용."""
    labels = {}
    if summ is not None and not summ.empty and "모드" in summ.columns:
        labels = dict(zip(summ["모드"], summ["선정"]))
    doc = {"generated": datetime.now().strftime("%Y-%m-%d %H:%M"), "start": args.start, "capital": args.capital,
           "last_dates": last_dates, "modes": list(modes), "mode_labels": labels,
           "selection": labels.get("account") or labels.get("tv") or SELECTION,
           "coverage": coverage or {}, "warnings": warnings or [],
           "note": "지금 설정으로 재현 · 점수는 코스닥 학습 모델(해마다 그 이전 매매로) · 손절 종가 기준 · 왕복 0.33%",
           "summary": _records(summ), "by_strategy": _records(strat), "trades": _records(tdf), "equity": _records(edf)}
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False)
    os.replace(tmp, path)


if __name__ == "__main__":
    main()
