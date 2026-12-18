# -*- coding: utf-8 -*-
"""
strategy_curves.py — '전략별 곡선' 탭: **모든 전략**을 강도 v2 로 골랐을 때 vs 개선 AI 로 골랐을 때 일별 자본 곡선. (2026-12-08)

가정(전략마다 따로, 서로 영향 없음)
  · 전략마다 자본 1,000만 원 · 최대 N종목(기본 3) 동시 보유 — N개가 차 있으면 매도로 빌 때까지 새로 안 산다.
  · 같은 날 신호가 빈 칸보다 많으면 점수 높은 순 — 한 줄은 **강도 v2** 점수, 다른 줄은 **개선 AI** 점수(둘 다 워크포워드:
    해 Y 신호는 Y 이전 매매로만 학습한 모델로 채점 → 미래 정보 없음). 점수를 못 매긴 신호는 맨 뒤(살 수는 있음).
  · 매수·매도·비용은 기간 백테스트와 같다(period_backtest.equity_curve — 엔진 청산일·비용, 기간 끝 미청산은 그날 종가 평가).
  · 국내 전체(코스닥+코스피 통합 일봉).
결과: db/strategy_curves/{시작}_{끝}_s{N}.json (같은 기간·종목 수로 다시 돌리면 덮어씀). 돌리는 동안 status=running·진행률.

실행(무거움 — 평일 18:45 뒤·주말, 59전략이면 20~60분):  python strategy_curves.py --start 20250101 --end 20251205 [--slots 3]
"""
import argparse
import gc
import glob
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

OUT_DIR = os.path.join(HERE, "db", "strategy_curves")
KINDS = ("v2", "ai")
KIND_NAME = {"v2": "강도 v2", "ai": "개선 AI"}
# [§134] 시작 허용 시간은 market_calendar.heavy_start_blocked(대시보드와 같은 규칙 — 거래일 09:30~15:00·16:30~18:00·18:45 뒤)


def _log(*a):
    print(f"[{datetime.now():%H:%M:%S}]", *a, flush=True)


def out_path(start, end, slots):
    return os.path.join(OUT_DIR, f"{start}_{end}_s{int(slots)}.json")


def trades_path(start, end, slots):
    """[§135] 전략 × (강도 v2 / 개선 AI) 실제로 산 매매 — 곡선 결과와 따로(화면은 카드를 누를 때만 읽음)."""
    return os.path.join(OUT_DIR, "trades", f"{start}_{end}_s{int(slots)}.json")


def load_trades(start, end, slots, strategy=None):
    p = trades_path(start, end, slots)
    if not os.path.exists(p):
        return None
    with open(p, encoding="utf-8") as f:
        d = json.load(f)
    return d.get(strategy) if strategy else d


def list_runs():
    """저장된 결과 목록(최근 것 먼저) — 곡선 없이 머리 정보만."""
    out = []
    for p in glob.glob(os.path.join(OUT_DIR, "*_s*.json")):
        try:
            with open(p, encoding="utf-8") as f:
                d = json.load(f)
        except Exception:
            continue
        out.append({k: d.get(k) for k in ("start", "end", "eff_end", "slots", "status", "made", "n_strategies",
                                          "current", "progress", "error", "elapsed_min")})
    return sorted(out, key=lambda r: str(r.get("made") or ""), reverse=True)


def load_run(start, end, slots):
    p = out_path(start, end, slots)
    if not os.path.exists(p):
        return None
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def _write(state):
    import period_backtest as P
    os.makedirs(OUT_DIR, exist_ok=True)
    P.write_json_atomic(out_path(state["start"], state["end"], state["slots"]), state)


def _train_tables(names, df, log):
    """전략별 강도 v2 학습표 — 저장분, 없으면 지금 만들어 저장(기간 백테스트와 같은 방식)."""
    import strength_model as SM
    out = {}
    for n in names:
        p = SM.train_path(n)
        try:
            if os.path.exists(p):
                out[n] = pd.read_pickle(p)
            else:
                log(f"  학습표 만들기: {n}")
                out[n] = SM.build_train_table(n, df, log=log)
                try:
                    out[n].to_pickle(p + ".tmp")
                    os.replace(p + ".tmp", p)
                except Exception as e:
                    log(f"  {n} 학습표 저장 실패(무시): {e}")
        except Exception as e:
            out[n] = None
            log(f"  {n} 학습표 실패: {type(e).__name__}: {str(e)[:100]}")
    return out


def _real_members(names):
    """[§136] 지금 본계좌 설정의 전략(엔진 이름) 중 이번 계산에 있는 것 — 합친 계좌 카드 구성원."""
    try:
        import live_config as LC
        A = (LC.load().get("accounts") or {}).get("kiwoom_real") or {}
        return [s["engine"] for s in A.get("strategies", []) if s.get("engine") in names]
    except Exception:
        return []


def _stats(eq, taken, capital):
    import period_backtest as P
    s = P.curve_stats(eq)
    s["ret"] = round((float(eq.iloc[-1]) / capital - 1) * 100, 2) if len(eq) else 0.0
    s["n"] = len(taken)
    s["win"] = round(sum(x > 0 for x in taken) / len(taken) * 100, 1) if taken else None
    s["avg"] = round(float(np.mean(taken)), 2) if taken else None
    return s


def run(start, end, slots=3, names=None, log=_log):
    import period_backtest as P
    import slot_score as SS
    import strategy_engine as E
    from capital_simulator import build_price_lookup
    from strategies.daily_loader import load_macro_daily
    t0 = time.time()
    slots = SS.norm_slots(slots)
    cal = P.trading_calendar()
    smap, live = P.strategies_by_name()
    names = [n for n in (names or list(smap)) if n in smap]
    state = {"start": start, "end": end, "slots": slots, "status": "running", "made": datetime.now().strftime("%Y-%m-%d %H:%M"),
             "current": "가격 데이터 읽기", "progress": [0, len(names)], "n_strategies": len(names), "warnings": [],
             "capital": P.CAPITAL0, "kinds": {k: KIND_NAME[k] for k in KINDS},
             "rule": f"전략마다 자본 {P.CAPITAL0 / 1e4:,.0f}만 원 · 최대 {slots}종목 · 같은 날 후보는 점수 높은 순(강도 v2 줄 / 개선 AI 줄)"}
    _write(state)
    try:                                         # [§135] 같은 기간 옛 내역은 지운다(이번 계산이 실패하면 곡선과 안 맞는 내역이 남지 않게)
        os.remove(trades_path(start, end, slots))
    except OSError:
        pass
    df = load_macro_daily()
    df["date"] = df["date"].astype(str)
    df["code"] = df["code"].astype(str).str.zfill(6)
    cov = P.aux_coverage(cal, df)
    warns, eff_end, ok = P.check_data(start, end, names, cal, cov, False, smap)
    state["warnings"], state["eff_end"] = warns, eff_end
    if not ok:
        state.update(status="error", error="기간·데이터 점검 실패 — 경고 참고")
        _write(state)
        return state
    win = [d for d in cal if start <= d <= eff_end]
    i0, i1 = cal.index(win[0]), cal.index(win[-1])
    need = max([P.warmup_days(smap[n]) for n in names] + [P.STRENGTH_PAD])
    state["current"] = "강도 v2 학습표 준비"
    _write(state)
    tables = _train_tables(names, df, log)
    state["current"] = "개선 AI 가격 피처 계산(전체 일봉)"
    _write(state)
    pan = None
    try:
        import ai_features as AF
        pan = AF.panel(df)
    except Exception as e:
        warns.append({"level": "error", "strategy": "", "msg": f"개선 AI 가격 피처 실패 — AI 줄은 점수 없이: {type(e).__name__}: {str(e)[:100]}"})
    df = df[(df["date"] >= cal[max(0, i0 - need - 5)]) & (df["date"] <= cal[min(len(cal) - 1, i1 + 45)])].reset_index(drop=True)
    gc.collect()
    tw = {}
    for k, n in enumerate(names, 1):
        state["current"], state["progress"] = f"전략 백테스트: {n}", [k - 1, len(names)]
        _write(state)
        try:
            trs = smap[n].backtest(df.copy(), E.DEFAULT_COSTS) or []
            tw[n] = [t for t in trs if win[0] <= str(t.entry_date) <= eff_end]
        except Exception as e:
            warns.append({"level": "warn", "strategy": n, "msg": f"백테스트 실패 — 빠짐: {type(e).__name__}: {str(e)[:100]}"})
        gc.collect()
    state["progress"] = [len(names), len(names)]
    scores = {}
    for kind in KINDS:
        state["current"] = f"{KIND_NAME[kind]} 점수(워크포워드 — 처음엔 수 분, 이후 캐시)"
        _write(state)
        try:
            sc, _k, sw = SS.score_trades(df, tw, {n: kind for n in tw}, log=log, train_tables=tables, pan=pan)
        except Exception as e:
            sc, sw = {}, [f"{KIND_NAME[kind]} 점수 실패({type(e).__name__}: {str(e)[:100]}) — 점수 없이 전략 순서"]
        scores[kind] = sc
        for w in sw:
            if "점수 못 매긴" not in w:            # 전략마다 비율은 아래 covered 로 따로 보여준다
                warns.append({"level": "info", "strategy": w.split(":")[0] if ":" in w else "", "msg": f"[{KIND_NAME[kind]}] {w}"})
    pan = None
    tables = None
    gc.collect()
    state["current"] = "자본 곡선 계산"
    _write(state)
    codes = {str(t.code) for ts in tw.values() for t in ts}
    pm, _ = build_price_lookup(df[df["code"].isin(codes) & df["date"].isin(win)]) if codes else ({}, None)
    m = df[df["date"].isin(win)].groupby("date")["change_pct"].mean().reindex(win).fillna(0)
    meq = (1 + m / 100).cumprod() * P.CAPITAL0
    cap = float(P.CAPITAL0)
    rows = []
    trades = {}                                  # [§135] 전략 → {v2: [...], ai: [...]}
    for n, ts in tw.items():
        r = {"strategy": n, "live": live.get(n, ""), "signals": len(ts)}
        trades[n] = {}
        for kind in KINDS:
            sc = scores[kind].get(n)
            ranked = SS.rank_by_score({n: ts}, {n: sc})[n] if sc is not None else ts
            trades[n][kind] = []
            eq, taken = P.equity_curve(ranked, pm, win, slots=slots, capital=cap, detail=trades[n][kind])
            r[kind] = _stats(eq, taken, cap)
            r[kind]["covered"] = (round(float(np.isfinite(np.asarray(sc, float)).mean()) * 100, 1)
                                  if sc is not None and len(ts) else None)
            r[kind + "_curve"] = [round((v / cap - 1) * 100, 2) for v in eq.to_numpy(float)]
        rows.append(r)
    rows.sort(key=lambda r: -max(r["v2"]["ret"], r["ai"]["ret"]))
    members = _real_members(list(tw))
    if len(members) >= 2:
        # [§136 2026-12-18] 합친 계좌 카드 — 지금 본계좌 전략들이 예수금 하나(1,000만 원)와 전체 N칸을 나눠 쓴다(칸 없음 규칙).
        #   같은 날 후보는 전략 구분 없이 점수 높은 순, 이미 든 종목은 다른 전략 신호여도 다시 안 삼. 기준 점수 거르기는 없음(다른 카드와 같게).
        key = P.COMBINED_LABEL + " · 본계좌 전략"
        r = {"strategy": key, "live": "", "combined": True, "members": members, "signals": sum(len(tw[n]) for n in members)}
        trades[key] = {}
        for kind in KINDS:
            ranked = {n: (SS.rank_by_score({n: tw[n]}, {n: scores[kind][n]})[n] if scores[kind].get(n) is not None else tw[n])
                      for n in members}
            trades[key][kind] = []
            eq, taken = P.equity_curve(P.pool_trades(ranked), pm, win, slots=slots, capital=cap, detail=trades[key][kind])
            r[kind] = _stats(eq, taken, cap)
            r[kind]["covered"] = None
            r[kind + "_curve"] = [round((v / cap - 1) * 100, 2) for v in eq.to_numpy(float)]
        rows.insert(0, r)
    try:                                         # [§135] 매매 내역(실패해도 곡선 결과는 그대로)
        nm = P.name_map()
        for n in trades:
            P.add_names(trades[n], nm)
        os.makedirs(os.path.dirname(trades_path(start, end, slots)), exist_ok=True)
        state["has_trades"] = bool(P.write_json_atomic(trades_path(start, end, slots), trades))
    except Exception as e:
        warns.append({"level": "info", "strategy": "", "msg": f"매매 내역 저장 실패(곡선은 정상): {type(e).__name__}: {str(e)[:100]}"})
    trades = None
    solo = [r for r in rows if not r.get("combined")]
    state.update(status="done", current="", dates=win, strategies=rows,
                 market={"name": "시장(국내 전체 동일가중)", "curve": [round((v / cap - 1) * 100, 2) for v in meq.to_numpy(float)],
                         **P.curve_stats(meq)},
                 summary={k: {"wins": sum(1 for r in solo if r[k]["ret"] > r[o]["ret"]),       # [§136] 합친 계좌 카드는 빼고
                              "avg_ret": round(float(np.mean([r[k]["ret"] for r in solo])), 2) if solo else None}
                          for k, o in (("v2", "ai"), ("ai", "v2"))},
                 elapsed_min=round((time.time() - t0) / 60, 1), finished=datetime.now().strftime("%Y-%m-%d %H:%M"))
    _write(state)
    return state


def _blocked(now=None):
    import market_calendar as MC
    return MC.heavy_start_blocked(now)


def main():
    ap = argparse.ArgumentParser(description="전략별 곡선 — 모든 전략 × (강도 v2 / 개선 AI) 최대 N종목 자본 곡선")
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--slots", type=int, default=3)
    ap.add_argument("--names", default="", help="쉼표 구분(비우면 모든 전략)")
    ap.add_argument("--force", action="store_true", help="매매·수집 시간에도 실행(권장 안 함)")
    a = ap.parse_args()
    os.chdir(HERE)
    if _blocked() and not a.force:
        import market_calendar as MC
        print(f"지금은 매수·매도·일봉 수집·신호 생성 시간이라 돌리지 않습니다 — {MC.heavy_hours_text()}(--force 로 강행)")
        return 1
    names = [n.strip() for n in a.names.split(",") if n.strip()] or None
    try:
        st = run(a.start, a.end, a.slots, names)
    except Exception as e:
        st = {"start": a.start, "end": a.end, "slots": a.slots, "status": "error",
              "error": f"{type(e).__name__}: {str(e)[:200]}", "made": datetime.now().strftime("%Y-%m-%d %H:%M")}
        try:
            old = load_run(a.start, a.end, a.slots) or {}
            old.update(st)
            _write(old)
        except Exception:
            pass
    try:
        from notifier import safe_send
        if st.get("status") == "done":
            S = st["summary"]
            solo = [r for r in st["strategies"] if not r.get("combined")]
            comb = [r for r in st["strategies"] if r.get("combined")]           # [§136]
            top = solo[:3]
            safe_send(f"📈 [전략별 곡선] {st['start']}~{st['eff_end']} · {len(solo)}전략 · 최대 {st['slots']}종목 · "
                      f"{st['elapsed_min']}분\n  강도 v2 가 더 나은 전략 {S['v2']['wins']}개(평균 {S['v2']['avg_ret']:+.1f}%) · "
                      f"개선 AI 가 더 나은 전략 {S['ai']['wins']}개(평균 {S['ai']['avg_ret']:+.1f}%)\n" +
                      "\n".join(f"  {r['strategy']}: v2 {r['v2']['ret']:+.1f}% · AI {r['ai']['ret']:+.1f}%" for r in top + comb))
        else:
            safe_send(f"🚨 [전략별 곡선] {a.start}~{a.end} 실패: {st.get('error')}")
    except Exception:
        pass
    print(json.dumps({k: st.get(k) for k in ("status", "error", "eff_end", "elapsed_min", "summary")}, ensure_ascii=False))
    return 0 if st.get("status") == "done" else 1


if __name__ == "__main__":
    sys.exit(main())
