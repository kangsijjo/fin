# -*- coding: utf-8 -*-
"""
market_compare.py — 같은 전략을 코스닥 / 코스피 / 국내 전체(코스닥+코스피)로 각각 돌려 비교한다. (2026-12-07)

왜
  지금까지 매매 유니버스는 코스닥(macro_data/daily)뿐이었다. 국내 전체로 넓히기 전에
  '코스닥에서 고른 전략·설정이 코스피·전체에서도 통하는가'를 먼저 본다(매매에는 영향 없음).

방식
  strategy_engine.run_full 과 같은 '진짜 지표' — 10칸 자본 시뮬(일별 평가), 최근 N년 표본외.
  세 유니버스 모두 **같은 기간**(코스피 데이터가 있는 구간, 기본 2021-01-04~)으로 맞춘다.
  시장 게이트(_mkt 계열)는 각 유니버스의 평균 등락률로 계산된다(전체 = 두 시장 합산 평균).

한계
  · 손절·익절 없는 만기 청산(실매매 KIS 손절·키움 익절 미반영) — run_full 과 동일.
  · 개인 순매수(individual_net)는 stock.db 조인이라, 코스피 종목에 값이 없으면 supply 계열 신호가 0건일 수 있다.
  · 과거 기준 — 미래를 보장하지 않는다.

실행 (장 마감 후 권장 — 수집·매매와 메모리·CPU 경합 회피)
  python backfill_kospi_daily.py --start 20210101     # 코스피 일봉을 최신까지(멱등, 이어받기)
  python market_compare.py                           # 전 전략 × 3유니버스
  python market_compare.py --names gc_for3d,gc_for3d_mkt,rsi_reversal
저장: results/market_compare_YYYYMMDD.csv + results/market_compare_latest.json(대시보드 백테스트 탭이 읽음)
"""
import argparse
import gc
import json
import os
import sys
import time
from datetime import datetime

import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

KOSPI_DIR = os.path.join("macro_data", "daily_kospi")
UNIVERSES = ("kosdaq", "kospi", "all")
LABEL = {"kosdaq": "코스닥", "kospi": "코스피", "all": "전체"}
KEEP = ["n_trades", "slot_n", "slot_avg_net", "real_cagr_pct", "real_mdd_pct", "oos_cagr_pct", "oos_mdd_pct", "error"]


def load_universe(u, start, end):
    from strategies.daily_loader import load_macro_daily
    if u == "kosdaq":
        df = load_macro_daily(start_date=start, end_date=end)
    elif u == "kospi":
        df = load_macro_daily(start_date=start, end_date=end, data_dir=KOSPI_DIR)
    else:
        a = load_macro_daily(start_date=start, end_date=end)
        b = load_macro_daily(start_date=start, end_date=end, data_dir=KOSPI_DIR)
        dup = set(a["code"]) & set(b["code"])
        if dup:                                    # 이전상장 등으로 겹치면 코스피 쪽을 남긴다(최근 상장 시장)
            print(f"    [all] 두 시장에 모두 있는 종목 {len(dup)}개 — 같은 날짜는 코스피 행만 사용")
            a = a[~(a["code"].isin(dup) & a.set_index(["code", "date"]).index.isin(
                b.set_index(["code", "date"]).index))]
        df = pd.concat([a, b], ignore_index=True)
        del a, b
    return df.sort_values(["code", "date"]).reset_index(drop=True)


def main():
    ap = argparse.ArgumentParser(description="코스닥/코스피/전체 유니버스 전략 비교")
    ap.add_argument("--names", default=None, help="전략명(쉼표). 비우면 전 전략")
    ap.add_argument("--start", default=None, help="기본: 코스피 데이터 첫 날")
    ap.add_argument("--end", default=None)
    ap.add_argument("--oos-years", type=float, default=2.0)
    ap.add_argument("--universes", default=",".join(UNIVERSES))
    args = ap.parse_args()

    os.chdir(HERE)
    import strategy_engine as SE

    strategies = SE.ALL_STRATEGIES
    if args.names:
        want = [n.strip() for n in args.names.split(",") if n.strip()]
        have = {s.name: s for s in strategies}
        miss = [n for n in want if n not in have]
        if miss:
            print(f"[ERROR] 없는 전략: {miss}")
            sys.exit(1)
        strategies = [have[n] for n in want]
    unis = [u.strip() for u in args.universes.split(",") if u.strip() in UNIVERSES]

    kospi_files = sorted(f for f in os.listdir(KOSPI_DIR) if f[:8].isdigit() and f.endswith(".csv")) \
        if os.path.isdir(KOSPI_DIR) else []
    if not kospi_files and ("kospi" in unis or "all" in unis):
        print(f"[ERROR] {KOSPI_DIR} 에 코스피 일봉이 없습니다 — python backfill_kospi_daily.py 먼저")
        sys.exit(1)
    start = args.start or (kospi_files[0][:8] if kospi_files else None)
    if kospi_files:
        last_kospi = kospi_files[-1][:8]
        print(f"[코스피 일봉] {kospi_files[0][:8]} ~ {last_kospi} ({len(kospi_files):,}일)")
    end = args.end
    t0 = time.time()
    merged = None
    periods = {}
    for u in unis:
        print(f"\n=== [{LABEL[u]}] 로딩 ({start or '처음'} ~ {end or '끝'}) ===")
        df = load_universe(u, start, end)
        periods[u] = (str(df["date"].min()), str(df["date"].max()), df["code"].nunique())
        print(f"    {len(df):,}행 · {periods[u][2]:,}종목 · {periods[u][0]} ~ {periods[u][1]}")
        res = SE.run_full(strategies, df, args.oos_years)
        del df
        gc.collect()
        cols = ["strategy", "live"] + [c for c in KEEP if c in res.columns]
        res = res[cols].rename(columns={c: f"{u}_{c}" for c in KEEP})
        merged = res if merged is None else merged.merge(res.drop(columns=["live"]), on="strategy", how="outer")

    if merged is None or merged.empty:
        print("결과 없음")
        return
    ends = {v[1] for v in periods.values()}
    if len(ends) > 1:
        print(f"\n[주의] 유니버스별 마지막 날짜가 다릅니다 {periods} — 코스피 일봉을 최신까지 채운 뒤 다시 돌리면 정확해요.")

    sort_key = next((f"{u}_real_cagr_pct" for u in ("all", "kospi", "kosdaq") if f"{u}_real_cagr_pct" in merged), None)
    if sort_key:
        merged = merged.sort_values(sort_key, ascending=False, na_position="last")

    def f(v, w=7):
        return f"{v:>{w}.1f}" if isinstance(v, (int, float)) and v == v else f"{'-':>{w}}"

    print(f"\n{'=' * 118}\n전략별 비교 — CAGR / MDD / 최근{args.oos_years:g}년 CAGR (10칸 자본 시뮬, %)   ★=지금 매매에 쓰는 곳\n{'=' * 118}")
    head = f"{'전략':<24}{'사용처':<14}" + "".join(f"{LABEL[u] + ' CAGR':>11}{'MDD':>7}{'최근':>7}" for u in unis)
    print(head)
    for _, r in merged.iterrows():
        live = str(r.get("live") or "")[:12]
        line = f"{str(r['strategy'])[:23]:<24}{live:<14}"
        for u in unis:
            line += f"{f(r.get(f'{u}_real_cagr_pct'), 11)}{f(r.get(f'{u}_real_mdd_pct'))}{f(r.get(f'{u}_oos_cagr_pct'))}"
        print(line)

    if "kosdaq_real_cagr_pct" in merged and "all_real_cagr_pct" in merged:
        both = merged.dropna(subset=["kosdaq_real_cagr_pct", "all_real_cagr_pct"])
        better = both[both["all_real_cagr_pct"] > both["kosdaq_real_cagr_pct"]]
        print(f"\n  전체로 넓혔을 때 CAGR 이 오른 전략: {len(better)}/{len(both)}")
        lv = both[both["live"].astype(str).str.len() > 0]
        for _, r in lv.iterrows():
            print(f"   ★ {r['strategy']}: 코스닥 {f(r['kosdaq_real_cagr_pct'], 0)}% → 전체 {f(r['all_real_cagr_pct'], 0)}%"
                  f" (MDD {f(r['kosdaq_real_mdd_pct'], 0)} → {f(r['all_real_mdd_pct'], 0)})")

    os.makedirs("results", exist_ok=True)
    out = os.path.join("results", f"market_compare_{datetime.now():%Y%m%d}.csv")
    tmp = out + ".tmp"
    merged.to_csv(tmp, index=False, encoding="utf-8-sig")
    os.replace(tmp, out)
    save_latest_json(merged, periods, unis, args.oos_years)
    print(f"\n저장: {out}  (총 {(time.time() - t0) / 60:.0f}분)")


def save_latest_json(merged, periods, unis, oos_years, path=os.path.join("results", "market_compare_latest.json")):
    """[2026-12-07] 대시보드 '국내 전체 확장 검증' 패널용 — NaN 은 null 로."""
    doc = {"generated": datetime.now().strftime("%Y-%m-%d %H:%M"), "universes": unis, "oos_years": oos_years,
           "periods": {u: {"start": v[0], "end": v[1], "n_codes": int(v[2])} for u, v in periods.items()},
           "rows": json.loads(merged.to_json(orient="records", force_ascii=False))}
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False)
    os.replace(tmp, path)


if __name__ == "__main__":
    main()
