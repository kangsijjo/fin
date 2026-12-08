# -*- coding: utf-8 -*-
"""
universe_replay.py — "6/30부터 지금 설정으로 매매했다면?" 계좌 규칙 재현 시뮬 — 국내 전체(코스피+코스닥). (2026-12-07)

무엇을 하나
  키움 안C · KIS 안D · 키움 본계좌의 **지금 설정**(전략·전략별 칸/칸 없음·보유일·손절·익절·본계좌 금액 상한·
  강도 기준·면제·점수 방식)을 그대로 써서, 2026-06-30 부터 오늘까지 하루씩 장부를 굴린다.
    유니버스 = macro_data/daily 그대로(unify_market.py merge 뒤엔 국내 전체 — 코스닥·코스피 구분 없음)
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
  · 학습표는 일봉 유니버스 그대로(통합 뒤 unify_market.py retrain = 국내 전체 매매로 학습).
    수급·신용 피처는 stock.db 에 그 종목 자료가 있어야 채워진다(없으면 결측 → 모델이 결측 그대로 처리).
    → 콘솔·대시보드에 '점수를 매긴 신호 비율'을 보여준다.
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

실행
  python universe_replay.py                       # 3계좌 × 선정 방식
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
MODES = ("account", "v2", "ai", "ens", "tv")
VER_NAME = {"v1": "강도 v1", "v2": "강도 v2", "ai": "개선 AI", "ens": "강도 v2+AI 평균"}   # [2026-12-08] ens = 두 점수 평균
TV_LABEL = "거래대금 순(강도·AI 미사용)"
SELECTION = TV_LABEL                    # 예전 결과 파일·대시보드 기본값과의 호환
V2_MIN_FALLBACK = 5.7                   # 계좌가 AI 방식일 때 '모두 강도 v2' 줄의 기준(키움·KIS 기본과 같음)


def _cost_pct(costs, date):
    tax = (costs.get("tax_by_year") or {}).get(str(date)[:4], costs.get("tax_pct", 0.20))
    return 2 * costs.get("fee_pct", 0.015) + 2 * costs.get("slip_pct", 0.05) + tax


def _load_names():
    p = os.path.join(HERE, "name_cache.csv")
    names = {}
    if os.path.exists(p):
        try:
            d = pd.read_csv(p, dtype={"code": str}, encoding="utf-8-sig")
            d["code"] = d["code"].astype(str).str.zfill(6)
            names = dict(zip(d["code"], d["name"].astype(str)))
        except Exception as e:
            print(f"[warn] name_cache.csv 읽기 실패: {e}")
    return names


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
def score_signals(versions, sigs, df, log=print):
    """→ ({ver: {(engine, code, entry_date): 점수}}, {ver: [점수 매긴 신호, 전체 신호]}, 경고 목록)"""
    scores, cov, warns = {}, {}, []
    versions_all = list(versions)
    versions = [v for v in versions if v != "ens"]
    if "ens" in versions_all:                     # 평균은 두 점수로 만든다
        versions += [v for v in ("v2", "ai") if v not in versions]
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
        cov[ver] = [int(np.isfinite(sc).sum()), len(sc)]
        log(f"    {VER_NAME.get(ver, ver)} 점수: {cov[ver][0]:,}/{cov[ver][1]:,} 신호 ({time.time() - t1:.0f}s)")
    if "ens" in versions_all:                     # [2026-12-08] 강도 v2 와 개선 AI 점수 평균(한쪽만 있으면 그 값)
        a, b = scores.get("v2", {}), scores.get("ai", {})
        scores["ens"] = {k: (a[k] + b[k]) / 2 if k in a and k in b else a.get(k, b.get(k)) for k in set(a) | set(b)}
        cov["ens"] = [len(scores["ens"]), len(keys)]
        log(f"    {VER_NAME['ens']} 점수: {cov['ens'][0]:,}/{cov['ens'][1]:,} 신호")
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
        elif mode == "ens":                                 # 같은 0~10 척도(5 = 그 전략 보통) — 그 전략 기준 그대로
            ver = "ens"
            thr = view.get("min_strength_by", {}).get(ln) if own in ("v2", "ai") else view.get("min_ai", 5.0)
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


def dedupe_modes(modes, views):
    """[2026-12-07] 모든 계좌에서 앞 모드와 고르는 규칙이 똑같은 모드는 빼기 — 같은 결과가 두 번 나와 중복처럼 보임.
    (예: 세 계좌가 다 강도 v2 를 쓰면 '강도 v2 순' = '계좌 설정 그대로') → (남은 모드, {뺀 모드: 이유})"""
    keep, notes = [], {}
    for m in modes:
        same = next((k for k in keep if all(selection_rules(v, m)[0] == selection_rules(v, k)[0] for v in views.values())), None)
        if same is None:
            keep.append(m)
        else:
            notes[m] = f"모든 계좌에서 '{selection_rules(next(iter(views.values())), same)[1]}'와 고르는 규칙이 같아 생략"
    return keep, notes


# ── 장부 ─────────────────────────────────────────────────────────────────────
def simulate(acc_view, signals, px, cal, costs, capital, names, acc_label, mode="tv", scores=None, max_hold=0):
    """하루씩 장부를 굴린다 → (trades, equity rows).
    max_hold>0 — [2026-12-07] 계좌 전체 보유 한도: 그만큼 차 있으면 매도로 빌 때까지 새로 안 삼(돈도 그 칸 수로 나눔).
    [2026-12-08] 같은 날 후보가 빈 칸보다 많으면 **전략을 가리지 않고 점수 높은 순**(같으면 우선순위 → 거래대금).
    전략별 칸 수는 그대로 지킨다. 한도가 없으면(0) 예전처럼 전략 우선순위 순서."""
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
            "계좌": acc_label, "모드": mode, "선정": sel_label, "전략": p["strategy"],
            "점수": None if sc is None or sc != sc else round(sc, 2), "종목코드": code,
            "종목명": names.get(code, ""),
            "신호일": p["signal_date"], "매수일": p["entry_date"], "매수가": round(p["entry_px"], 2), "수량": p["qty"],
            "매수금액": round(p["qty"] * p["entry_px"]), "매도일": d if closed else "", "매도가": round(price, 2),
            "청산사유": reason, "보유일": idx[d] - idx[p["entry_date"]] + 1,
            "수익률%": round((price / p["entry_px"] - 1) * 100 - (_cost_pct(costs, d) if closed else 0), 2),
            "손익(원)": round(p["qty"] * (price - p["entry_px"])
                            - (p["qty"] * p["entry_px"] * _cost_pct(costs, d) / 100 if closed else 0)),
        }

    realized = defaultdict(float)                          # [12-08] 전략별 누적 실현손익(원) — 전략별 곡선용

    def close_pos(code, d, price, reason):
        nonlocal cash
        p = pos.pop(code)
        cost = p["qty"] * p["entry_px"] * _cost_pct(costs, d) / 100
        cash += p["qty"] * price - cost
        realized[p["strategy"]] += p["qty"] * (price - p["entry_px"]) - cost
        trades.append(row(p, code, d, price, reason, True))

    for i, d in enumerate(cal):
        day = px.get(d, {})
        # ── 1) 아침 매수(시가) — 오늘 매도대금은 아직 못 씀 ─────────────────────────────
        held_by = defaultdict(int)
        for p in pos.values():
            held_by[p["strategy"]] += 1
        if pool:
            total_free = max(0, (min(POOL_MAX, max_hold) if max_hold else POOL_MAX) - len(pos))
            allc = [(s, tv, ln, code) for ln in prio for s, tv, code in cands_for(ln, d)]
            allc.sort(key=lambda x: (-(x[0] if x[0] == x[0] else -1e9), -x[1]))
            groups = [(total_free, [(ln, code, s) for s, tv, ln, code in allc])]
        else:
            plan = [(ln, max(0, slots.get(ln, 0) - held_by[ln])) for ln in prio]
            total_free = sum(a for _, a in plan)
            if max_hold:
                total_free = min(total_free, max(0, max_hold - len(pos)))
                per_ln = dict(plan)
                allc = [(s, k, tv, ln, code) for k, ln in enumerate(prio) for s, tv, code in cands_for(ln, d)]
                allc.sort(key=lambda x: (-(x[0] if x[0] == x[0] else -1e9), x[1], -x[2]))
                groups = [(total_free, [(ln, code, s) for s, k, tv, ln, code in allc])]
            else:
                per_ln = None
                groups = [(avail, [(ln, code, s) for s, tv, code in cands_for(ln, d)]) for ln, avail in plan]
        if pool:
            per_ln = None
        placed = 0
        took = defaultdict(int)
        for avail, cands in groups:
            n_this = 0
            for ln, code, s in cands:
                if n_this >= avail or placed >= total_free:
                    break
                if code in pos:
                    continue
                if per_ln is not None and took[ln] >= per_ln.get(ln, 0):
                    continue                               # 그 전략 칸은 다 참 — 다음 점수 후보로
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
                took[ln] += 1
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
        unreal = defaultdict(float)
        for code, p in pos.items():
            unreal[p["strategy"]] += p["qty"] * (last_close.get(code, p["entry_px"]) - p["entry_px"])
        eq.append({"계좌": acc_label, "모드": mode, "선정": sel_label, "날짜": d,
                   "현금": round(cash), "평가금액": round(mv), "총자산": round(cash + mv), "보유종목수": len(pos),
                   # [12-08] 전략별 누적 손익(실현 + 그날 종가 평가, 원) — main 이 strategy_curves 로 옮기고 표에선 뺀다
                   "전략손익": {ln: round(realized[ln] + unreal[ln]) for ln in prio}})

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
    for (acc, sel), e in edf.groupby(["계좌", "선정"], sort=False):
        t = tdf[(tdf["계좌"] == acc) & (tdf["선정"] == sel)] if not tdf.empty else tdf
        closed = t[t["청산사유"] != "보유중(평가)"] if not t.empty else t
        v = e["총자산"].astype(float)
        mdd = float(((v / v.cummax()) - 1).min() * 100) if len(v) else 0.0
        rows.append({
            "계좌": acc, "모드": e["모드"].iloc[0] if "모드" in e.columns else "tv", "선정": sel,
            "시작": e["날짜"].iloc[0], "끝": e["날짜"].iloc[-1],
            "시작자산": capital, "최종자산": int(v.iloc[-1]), "수익률%": round((v.iloc[-1] / capital - 1) * 100, 2),
            "MDD%": round(mdd, 2), "청산 매매": len(closed),
            "승률%": round((closed["수익률%"] > 0).mean() * 100, 1) if len(closed) else None,
            "평균수익%": round(closed["수익률%"].mean(), 2) if len(closed) else None,
            "보유중": int((t["청산사유"] == "보유중(평가)").sum()) if not t.empty else 0,
        })
    return pd.DataFrame(rows)


def by_strategy(trades):
    t = pd.DataFrame(trades)
    if t.empty:
        return t
    if "선정" not in t.columns:
        t["선정"] = SELECTION
    if "모드" not in t.columns:
        t["모드"] = "tv"
    g = t.groupby(["계좌", "모드", "선정", "전략"], sort=False)
    out = g.agg(매매=("수익률%", "size"), 승률=("수익률%", lambda x: round((x > 0).mean() * 100, 1)),
                평균수익=("수익률%", lambda x: round(x.mean(), 2)), 손익합=("손익(원)", "sum")).reset_index()
    return out.rename(columns={"승률": "승률%", "평균수익": "평균수익%", "손익합": "손익합(원)"})


def universe_label():
    """일봉 유니버스 이름 — unify_market merge 표시가 있으면 '국내 전체', 없으면 '코스닥(통합 전)'."""
    try:
        with open(os.path.join(HERE, "macro_data", "daily", "_UNIFIED.json"), encoding="utf-8") as f:
            if (json.load(f) or {}).get("state") in ("merged", "retrained"):
                return "국내 전체"
    except Exception:
        pass
    return "코스닥(통합 전)"


def main():
    ap = argparse.ArgumentParser(description="6/30~ 계좌 규칙 재현(국내 전체) × 선정 방식")
    ap.add_argument("--accounts", default="kiwoom,kis,kiwoom_real")
    ap.add_argument("--start", default=START)
    ap.add_argument("--capital", type=int, default=CAPITAL0)
    ap.add_argument("--modes", default=",".join(MODES), help="account(계좌 설정)·v2·ai·tv(거래대금) 중 쉼표로")
    ap.add_argument("--max-hold", type=int, default=3,
                    help="계좌 전체 최대 보유 종목 수(가득 차면 매도 전까지 매수 안 함, 같은 날은 점수 높은 순) — "
                         "[2026-12-08] 기본 3(점검 공통), 0 = 계좌 설정 그대로")
    args = ap.parse_args()
    args.max_hold = max(0, min(int(args.max_hold or 0), 20))
    if args.max_hold:
        print(f"[보유 한도] 계좌마다 최대 {args.max_hold}종목 — 가득 차면 매도로 빌 때까지 새로 안 삼")

    os.chdir(HERE)
    import live_config as LC
    import strategy_engine as SE
    from strategies.daily_loader import load_macro_daily

    accs = [a.strip() for a in args.accounts.split(",") if a.strip() in LC.ALL_ACCOUNTS]
    modes = [m.strip() for m in args.modes.split(",") if m.strip() in MODES] or ["account"]
    cfg = LC.load()
    views = {a: LC.account(a, cfg) for a in accs}
    modes, mode_notes = dedupe_modes(modes, views)
    for m, why in mode_notes.items():
        print(f"[선정 방식] {VER_NAME.get(m, m)} 순 — {why}")
    engines = {s.name: s for s in SE.ALL_STRATEGIES}
    uni = universe_label()

    # 필요한 점수 방식: 계좌 설정이 쓰는 것 + 강제 모드
    need_vers = set()
    if "account" in modes:
        for v in views.values():
            for ln in v["priority"]:
                need_vers.add(v.get("score_by", {}).get(ln) or v.get("strength_version", "v2"))
    need_vers |= {m for m in modes if m in ("v2", "ai", "ens")}
    need_vers = [x for x in ("v1", "v2", "ai", "ens") if x in need_vers]
    print(f"[선정 방식] {', '.join(modes)} · 점수 계산: {', '.join(VER_NAME[v] for v in need_vers) or '없음'}")

    names = _load_names()
    t0 = time.time()
    all_trades, all_eq, warnings = [], [], []
    print(f"\n=== [{uni}] 일봉 로딩 ===")
    df = load_macro_daily().reset_index(drop=True)
    df["date"] = df["date"].astype(str)
    df["code"] = df["code"].astype(str).str.zfill(6)
    last_date = str(df["date"].max())
    print(f"    {len(df):,}행 · {df['code'].nunique():,}종목 · ~{last_date}")
    cal = sorted(x for x in df["date"].unique() if x >= args.start)
    sub = df[df["date"] >= args.start]
    px = defaultdict(dict)
    for code, d, o, h, c in zip(sub["code"], sub["date"],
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
    scores, coverage, w = score_signals(need_vers, sigs, df)
    warnings += w
    for x in w:
        print(f"    [warn] {x}")
    del df
    gc.collect()
    for a, v in views.items():
        lab = LC.ACCOUNT_LABEL[a]
        v2 = dict(v)
        v2["priority"] = [ln for ln in v["priority"] if v["engine"][ln] in sigs]
        for m in modes:
            tr, eq = simulate(v2, sigs, px, cal, SE.DEFAULT_COSTS, args.capital, names, lab,
                              mode=m, scores=scores, max_hold=args.max_hold)
            all_trades += tr
            all_eq += eq
            fin = eq[-1]["총자산"] if eq else args.capital
            sel = eq[-1]["선정"] if eq else m
            print(f"    > {lab} · {sel}: 매매 {len(tr)}건 · 최종 {fin:,}원 ({(fin / args.capital - 1) * 100:+.1f}%)")
    del px, sigs, scores
    gc.collect()

    summ = summarize(all_trades, all_eq, args.capital)
    strat = by_strategy(all_trades)
    tdf = pd.DataFrame(all_trades)
    curves = strategy_curves(all_eq)
    edf = pd.DataFrame([{k: v for k, v in e.items() if k != "전략손익"} for e in all_eq])
    if not tdf.empty:
        tdf = tdf.sort_values(["계좌", "모드", "매수일", "전략"])

    print(f"\n{'=' * 110}\n요약({uni}) — {args.start} ~ (시작 {args.capital:,}원)\n{'=' * 110}")
    if not summ.empty:
        with pd.option_context("display.width", 220, "display.max_columns", 30):
            print(summ.drop(columns=["모드"]).to_string(index=False))
    for ver, c in coverage.items():
        print(f"  [점수 커버리지] {VER_NAME.get(ver, ver)}: {c[0]:,}/{c[1]:,} 신호")

    os.makedirs("results", exist_ok=True)
    stamp = f"{datetime.now():%Y%m%d}" + (f"_max{args.max_hold}" if args.max_hold else "")   # 한도별로 따로 남김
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
    save_latest_json(summ, strat, tdf, edf, args, last_date, modes=modes, coverage=coverage, warnings=warnings,
                     mode_notes=mode_notes, universe=uni, curves=curves)
    print(f"(총 {(time.time() - t0) / 60:.0f}분) — 점수는 워크포워드(해마다 그 이전 매매로 학습) · 손절 종가 기준")


def _records(df):
    return json.loads(df.to_json(orient="records", force_ascii=False)) if df is not None and not df.empty else []


def strategy_curves(eq_rows):
    """[2026-12-08] 일별 장부의 '전략손익' → {"dates": [...], "series": [{계좌, 모드, 전략, pnl: [원…]}]} (대시보드 전략별 곡선).
    날짜는 모든 계좌·방식이 같은 달력이라 한 번만, 손익은 그 날짜 순서대로."""
    dates, series, idx = sorted({e["날짜"] for e in eq_rows}), [], {}
    pos_of = {d: i for i, d in enumerate(dates)}
    for e in eq_rows:
        for ln, v in (e.get("전략손익") or {}).items():
            k = (e["계좌"], e.get("모드", "tv"), ln)
            if k not in idx:
                idx[k] = len(series)
                series.append({"계좌": k[0], "모드": k[1], "전략": ln, "pnl": [None] * len(dates)})
            series[idx[k]]["pnl"][pos_of[e["날짜"]]] = int(v)
    return {"dates": dates, "series": series}


def save_latest_json(summ, strat, tdf, edf, args, last_date, modes=("tv",), coverage=None, warnings=None,
                     mode_notes=None, universe="국내 전체", curves=None,
                     path=os.path.join("results", "universe_replay_latest.json")):
    """[2026-12-07] 대시보드 '국내 전체 확장 검증' 패널 · 천억이 탭 재현 칸용."""
    labels = {}
    if summ is not None and not summ.empty and "모드" in summ.columns:
        labels = dict(zip(summ["모드"], summ["선정"]))
    doc = {"generated": datetime.now().strftime("%Y-%m-%d %H:%M"), "start": args.start, "capital": args.capital,
           "last_date": last_date, "universe": universe, "modes": list(modes), "mode_labels": labels,
           "selection": labels.get("account") or labels.get("tv") or SELECTION,
           "coverage": coverage or {}, "warnings": warnings or [], "mode_notes": mode_notes or {},
           "max_hold": int(getattr(args, "max_hold", 0) or 0),
           "note": "지금 설정으로 재현 · 점수는 워크포워드(해마다 그 이전 매매로 학습) · 손절 종가 기준 · 왕복 0.33%",
           "summary": _records(summ), "by_strategy": _records(strat), "trades": _records(tdf), "equity": _records(edf),
           "strategy_curves": curves or {"dates": [], "series": []}}
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False)
    os.replace(tmp, path)


if __name__ == "__main__":
    main()
