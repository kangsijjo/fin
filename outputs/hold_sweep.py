# -*- coding: utf-8 -*-
"""
hold_sweep.py — 같은 전략을 '보유일만 바꿔' 과거 데이터로 돌려 몇 일 보유가 가장 나았는지 본다. (2026-12-02)

왜 매매당 평균 수익만 보면 안 되나
  보유가 길수록 한 매매의 평균 수익은 커지기 쉽다(시장에 오래 노출). 대신 칸(슬롯)이 오래 묶여
  다음 신호를 못 산다. 그래서 '10칸 자본 시뮬(일별 평가)'의 연복리(CAGR)·최대낙폭(MDD)으로 비교한다.
  run_full(strategy_engine --full)과 같은 방식: [2026-12-08] 최대 3종목(--slots) 단독 운용, 같은 날 후보는
  전략 설정 점수(강도 v2 / 개선 AI, 워크포워드) 높은 순으로 칸 배정(slot_score — 예전: 10칸 · 거래대금 큰 순).

출력
  보유일별: 매매 수 · 매매당 평균 · 승률 · 칸이 실제로 산 매매 평균 · CAGR · MDD · 점수 · 최근 N년(표본외) CAGR
  해마다: 그 해 수익률(%) — '지금 보유일'보다 나았던 해 수
  점수 = CAGR + 0.3 × MDD (setting_sweep 과 같은 균형 점수)
한계
  손절·익절 없이 만기 청산(실매매 KIS gc_for3d 의 −26% 손절 미반영 — 거의 안 걸리는 수준).
  10칸 단독 운용 가정(실계좌는 다른 전략과 칸을 나눠 씀). 과거 기준이라 미래를 보장하지 않는다.
실행
  python hold_sweep.py                              # gc_for3d, gc_20_60 × 보유 1~40일
  python hold_sweep.py --names gc_for3d --holds 5,10,15,20
저장: results/hold_sweep_YYYYMMDD.csv
"""
import argparse
import copy
import gc
import os
import sys
import time
from datetime import datetime, timedelta

import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

DEFAULT_NAMES = "gc_for3d,gc_20_60"
DEFAULT_HOLDS = "1,2,3,5,7,10,12,15,20,25,30,40"
MDD_W = 0.3


def _score(cagr, mdd):
    if cagr is None or mdd is None:
        return None
    return round(cagr + MDD_W * mdd, 2)


def sweep(base, holds, df_all, tds, cutoff, costs, log=print, slots=None, rank_score=True):
    """base 전략을 보유일만 바꿔 돌린다 → (요약 행 목록, {보유일: {연도: 수익률}})."""
    from capital_simulator import simulate_capital, build_price_lookup
    import strategy_engine as SE
    import slot_score as SS
    slots = SS.norm_slots(slots)
    kind = SS.score_kinds([base.name]).get(base.name, "v2") if rank_score else None

    rows, yearly = [], {}
    for h in holds:
        t0 = time.time()
        s = copy.copy(base)
        s.holding_days = h
        s.name = f"{base.name}_h{h}"
        try:
            trades = s.backtest(df_all.copy(), costs) or []
        except Exception as e:
            log(f"  > {s.name}: 오류 {e}")
            continue
        gc.collect()
        st = SE._stats(trades, None, None)
        if kind and trades:                              # [12-08] 같은 날 순위 = 전략 설정 점수(학습표는 원래 전략 것)
            try:
                sc, _k, _w = SS.score_trades(df_all, {base.name: trades}, {base.name: kind}, log=lambda *a, **k: None)
                trades = SS.rank_by_score({base.name: trades}, sc)[base.name]
            except Exception as e:
                log(f"  [warn] 점수 실패 — 전략 순서로 배정: {type(e).__name__}: {str(e)[:80]}")
        pm = {}
        if trades:
            codes = {str(t.code) for t in trades}
            pm, _ = build_price_lookup(df_all[df_all["code"].astype(str).isin(codes)])
        sa = simulate_capital(trades, max_concurrent=slots, price_map=pm, trading_dates=tds) or {}
        so = simulate_capital([t for t in trades if str(t.entry_date) >= cutoff], max_concurrent=slots,
                              price_map=pm, trading_dates=tds) or {}
        yr = {}
        for y in sorted({str(t.entry_date)[:4] for t in trades}):
            r = simulate_capital([t for t in trades if str(t.entry_date)[:4] == y], max_concurrent=slots,
                                 price_map=pm, trading_dates=tds) or {}
            yr[y] = r.get("total_ret_pct")
        yearly[h] = yr
        del pm
        gc.collect()
        rows.append({
            "strategy": base.name, "hold": h, "slots": slots, "rank_kind": kind or "전략 순서",
            "n_trades": st["n_trades"] or 0, "avg_net": st["avg_net"], "win_rate": st["win_rate"],
            "slot_n": sa.get("taken_n"), "slot_avg_net": sa.get("taken_avg_net"),
            "cagr": sa.get("cagr_pct"), "mdd": sa.get("real_mdd_pct"), "sharpe": sa.get("real_sharpe"),
            "score": _score(sa.get("cagr_pct"), sa.get("real_mdd_pct")),
            "oos_cagr": so.get("cagr_pct"), "oos_mdd": so.get("real_mdd_pct"),
        })
        log(f"  > {base.name} {h:>2}일: {st['n_trades'] or 0:,}건 평균 {st['avg_net']}% | "
            f"CAGR {sa.get('cagr_pct')}% MDD {sa.get('real_mdd_pct')}% | "
            f"최근 CAGR {so.get('cagr_pct')}% ({time.time() - t0:.0f}s)")
    return rows, yearly


def report(name, cur_hold, rows, yearly, oos_years, log=print):
    if not rows:
        log(f"\n[{name}] 결과 없음")
        return
    df = pd.DataFrame(rows)
    years = sorted({y for v in yearly.values() for y in v})
    base_y = yearly.get(cur_hold, {})
    log(f"\n{'=' * 100}\n[{name}] 보유일별 비교 (★ = 지금 설정 {cur_hold}일)\n{'=' * 100}")
    log(f"{'보유':>5} {'매매':>6} {'평균%':>7} {'승률%':>6} {'칸평균%':>7} {'CAGR%':>7} {'MDD%':>7} "
        f"{'점수':>7} {f'최근{oos_years:g}년CAGR':>12}  {'지금보다 나은 해':>10}  " + " ".join(f"{y:>7}" for y in years))
    for _, r in df.iterrows():
        h = int(r["hold"])
        yv = yearly.get(h, {})
        wins = sum(1 for y in years if yv.get(y) is not None and base_y.get(y) is not None and yv[y] > base_y[y])
        cmp_n = sum(1 for y in years if yv.get(y) is not None and base_y.get(y) is not None)
        win_txt = "-" if h == cur_hold else f"{wins}/{cmp_n}"
        mark = "★" if h == cur_hold else " "
        f = lambda v, w=7: f"{v:>{w}}" if v is not None and v == v else f"{'-':>{w}}"
        log(f"{mark}{h:>3}일 {int(r['n_trades']):>6} {f(r['avg_net'])} {f(r['win_rate'], 6)} {f(r['slot_avg_net'])} "
            f"{f(r['cagr'])} {f(r['mdd'])} {f(r['score'])} {f(r['oos_cagr'], 12)}  {win_txt:>10}  "
            + " ".join(f(yv.get(y)) for y in years))
    ok = df.dropna(subset=["score"])
    if ok.empty:
        return
    best = ok.sort_values("score", ascending=False).iloc[0]
    best_c = ok.sort_values("cagr", ascending=False).iloc[0]
    log(f"\n  점수(CAGR+0.3×MDD) 1위: {int(best['hold'])}일  (CAGR {best['cagr']}% · MDD {best['mdd']}%)")
    log(f"  CAGR 1위            : {int(best_c['hold'])}일  (CAGR {best_c['cagr']}% · MDD {best_c['mdd']}%)")
    # 튀는 한 점 경계 — 이웃 보유일과의 평균 점수
    ok = ok.sort_values("hold").reset_index(drop=True)
    ok["smooth"] = ok["score"].rolling(3, center=True, min_periods=2).mean().round(2)
    sm = ok.sort_values("smooth", ascending=False).iloc[0]
    log(f"  이웃 평균 점수 1위   : {int(sm['hold'])}일 근처 (앞뒤 보유일 포함 평균 점수 {sm['smooth']})")


def main():
    ap = argparse.ArgumentParser(description="보유일 탐색 백테스트")
    ap.add_argument("--names", default=DEFAULT_NAMES, help="엔진 전략명(쉼표) — strategy_engine.ALL_STRATEGIES")
    ap.add_argument("--holds", default=DEFAULT_HOLDS, help="보유일 목록(쉼표)")
    ap.add_argument("--start", default=None)
    ap.add_argument("--end", default=None)
    ap.add_argument("--oos-years", type=float, default=2.0)
    ap.add_argument("--slots", type=int, default=None, help="[12-08] 최대 보유 종목(기본 3)")
    ap.add_argument("--no-rank-score", action="store_true", help="같은 날 후보를 점수 대신 전략 순서로(예전)")
    args = ap.parse_args()

    os.chdir(HERE)                                   # 로더·전략이 상대경로(./macro_data)를 쓴다
    import strategy_engine as SE
    from strategies.daily_loader import load_macro_daily

    holds = sorted({int(x) for x in args.holds.split(",") if x.strip()})
    names = [n.strip() for n in args.names.split(",") if n.strip()]
    bases = {s.name: s for s in SE.ALL_STRATEGIES}
    missing = [n for n in names if n not in bases]
    if missing:
        print(f"[ERROR] 없는 전략: {missing}")
        sys.exit(1)

    t0 = time.time()
    print("[1] 일봉 로딩...")
    df_all = load_macro_daily(start_date=args.start, end_date=args.end).reset_index(drop=True)
    tds = sorted(df_all["date"].astype(str).unique().tolist())
    d_max = str(df_all["date"].max())
    cutoff = (datetime.strptime(d_max, "%Y%m%d") - timedelta(days=int(args.oos_years * 365.25))).strftime("%Y%m%d")
    print(f"    {len(df_all):,}행 · {df_all['date'].min()} ~ {d_max} · 최근 구간 기준일 {cutoff}")
    print(f"[2] {', '.join(names)} × 보유 {holds}일 — 조합 {len(names) * len(holds)}개")

    all_rows, reports = [], []
    for n in names:
        base = bases[n]
        cur = int(getattr(base, "holding_days", 0) or 0)
        rows, yearly = sweep(base, holds if cur in holds else sorted(holds + [cur]),
                             df_all, tds, cutoff, SE.DEFAULT_COSTS, slots=args.slots,
                             rank_score=not args.no_rank_score)
        all_rows += rows
        reports.append((n, cur, rows, yearly))

    for n, cur, rows, yearly in reports:
        report(n, cur, rows, yearly, args.oos_years)

    os.makedirs("results", exist_ok=True)
    out = os.path.join("results", f"hold_sweep_{datetime.now():%Y%m%d}.csv")
    pd.DataFrame(all_rows).to_csv(out, index=False, encoding="utf-8-sig")
    print(f"\n저장: {out}  (총 {time.time() - t0:.0f}초)")
    import slot_score as SS
    print(f"주의: 손절·익절 없는 만기 청산, 최대 {SS.norm_slots(args.slots)}종목 단독 운용 · 같은 날 점수 높은 순 — 과거 기준입니다.")


if __name__ == "__main__":
    main()
