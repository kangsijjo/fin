# -*- coding: utf-8 -*-
"""
gap_check.py — '아침 시가가 전날 종가보다 크게 다르면 그 신호는 사지 않는다'(갭 필터)가 도움이 되나 검증. (2026-12-10, 설명서 §119)

왜
  신호는 전날 정규장 종가(15:30)로 18:30에 확정되고, 다음날 09:00 시가에 산다. 그 사이(애프터마켓 16:00~20:00·밤사이
  뉴스·해외장)에 크게 빠지거나 오른 종목을 그대로 사도 되는가? 실매매에서는 08:50~08:59 장전 동시호가의 '예상 체결가'로
  시가를 거의 미리 알 수 있다 → 그 값으로 거를 수 있다. 여기서는 실제 시가를 그 예상가 대신 쓴다(예상가 ≈ 시가).

방법
  ① 대상 = 본계좌 전략(지금 설정: 점수 방식·기준·칸·보유일). --all 이면 모든 전략(본계좌 기본값, real_exit_sweep 과 같음).
  ② 엔진 백테스트(2021~, 보유일 = 설정) → 점수(워크포워드) → 기준 미만 제외 — real_exit_sweep 과 같은 매매.
  ③ 갭 = 진입일 시가 ÷ 신호일 종가 − 1.
  ④ 규칙별로 후보를 거른 뒤 해마다 칸 시뮬(setting_sweep.year_sim, 점수순):
       없음 · 하락갭 ≤ −2/−3/−5/−7/−10% 제외 · 상승갭 ≥ +3/+5/+7/+10% 제외 · 둘 다(±5%·±7%)
     거른 자리는 같은 날 다음 후보가 채운다(실매매에서도 08:55 에 예상가를 보고 다음 후보로 넘길 수 있다).
  ⑤ 판정: 해마다 검증 — 해 Y 에 'Y 이전 해만 보고 고른 규칙'이 Y 에서 '없음'보다 나았나. 60% 이상 이기고
     전체 점수(해 평균 수익 + 0.3 × 해 평균 MDD)도 높으면 '권장', 아니면 '필요 없음'.
  ⑥ 갭 구간별 매매 평균·날 단위 평균도 함께(어느 갭이 나쁜지 눈으로 보게).
한계
  실제 시가를 예상가로 썼다(장전 예상가는 시가와 조금 다를 수 있다). 상한가 시초가는 백테스트가 이미 '못 산 것'으로 뺀다.
실행
  python gap_check.py            # 본계좌 전략
  python gap_check.py --all      # 모든 전략(시간이 꽤 걸림)
저장: results/gap_check_YYYYMMDD.json
"""
import argparse
import gc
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
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

FROM_YEAR = 2021
WIN_SHARE = 0.6
# (이름, 하락갭 하한 %, 상승갭 상한 %) — None = 그쪽은 안 거름
RULES = [("없음", None, None),
         ("하락 −2%↓ 제외", -2.0, None), ("하락 −3%↓ 제외", -3.0, None), ("하락 −5%↓ 제외", -5.0, None),
         ("하락 −7%↓ 제외", -7.0, None), ("하락 −10%↓ 제외", -10.0, None),
         ("상승 +3%↑ 제외", None, 3.0), ("상승 +5%↑ 제외", None, 5.0), ("상승 +7%↑ 제외", None, 7.0),
         ("상승 +10%↑ 제외", None, 10.0),
         ("±5% 밖 제외", -5.0, 5.0), ("±7% 밖 제외", -7.0, 7.0)]
GAP_BINS = [-100, -10, -7, -5, -3, -1, 1, 3, 5, 7, 10, 100]


def add_gap(trs, df):
    """매매 → 갭(%) 배열. 신호일 종가 = 그 종목의 진입일 바로 전 거래일 종가."""
    k = df[["code", "date", "close"]].copy()
    k["prev_close"] = k.groupby("code")["close"].shift(1)
    m = dict(zip(zip(k["code"].astype(str), k["date"].astype(str)), k["prev_close"]))
    out = np.full(len(trs), np.nan)
    for i, t in enumerate(trs):
        pc = m.get((str(t.code), str(t.entry_date)))
        if pc and pc > 0 and t.entry_price and t.entry_price > 0:
            out[i] = (float(t.entry_price) / float(pc) - 1) * 100
    return out


def rule_mask(gap, lo, hi):
    """거르지 않을 후보 마스크. 갭을 모르는 매매는 통과(라이브에서 예상가를 못 받으면 그냥 사는 것과 같음)."""
    g = np.asarray(gap, float)
    keep = np.ones(len(g), bool)
    if lo is not None:
        keep &= ~(g <= lo)
    if hi is not None:
        keep &= ~(g >= hi)
    return keep


def evaluate(D, slots):
    """D(entry_date·exit_date·code·net·score·Y·gap) → {규칙: {Y: (수익, MDD, 건수)}}."""
    import setting_sweep as SW
    table = {}
    for name, lo, hi in RULES:
        Dk = D[rule_mask(D["gap"].to_numpy(), lo, hi)]
        table[name] = {Y: SW.year_sim(g, slots=slots) for Y, g in Dk.groupby("Y")}
    return table


def choose(table, years):
    """해마다 검증 — Y 이전 해만 보고 고른 규칙 vs '없음'."""
    import setting_sweep as SW
    obj = {k: SW.objective(v, years) for k, v in table.items()}
    best = max((k for k in obj if obj[k] is not None), key=lambda k: obj[k], default=None)
    wins, tests, oos = 0, 0, {}
    for i, Y in enumerate(years):
        prev = years[:i]
        if not prev:
            continue
        o = {k: SW.objective(v, prev) for k, v in table.items()}
        pk = max((k for k in o if o[k] is not None), key=lambda k: o[k], default=None)
        if pk is None or Y not in table[pk] or Y not in table["없음"]:
            continue
        rp, rb = table[pk][Y][0], table["없음"][Y][0]
        tests += 1
        wins += int(rp > rb)
        oos[Y] = {"pick": pk, "pick_ret": round(rp, 1), "none_ret": round(rb, 1)}
    ok = (best not in (None, "없음") and obj.get("없음") is not None and obj[best] > obj["없음"]
          and tests > 0 and wins / tests >= WIN_SHARE)
    return {"status": "권장" if ok else "필요 없음", "best": best,
            "obj": {k: (None if v is None else round(v, 2)) for k, v in obj.items()},
            "wins": f"{wins}/{tests}", "oos": oos}


def gap_buckets(D):
    """갭 구간별 매매 평균·날 단위 평균·건수."""
    b = pd.cut(D["gap"], GAP_BINS)
    rows = []
    for iv, g in D.groupby(b, observed=True):
        rows.append({"bin": f"{iv.left:g}~{iv.right:g}%", "n": int(len(g)), "trade_avg": round(float(g["net"].mean()), 2),
                     "day_avg": round(float(g.groupby("entry_date")["net"].mean().mean()), 2),
                     "win": round(float((g["net"] > 0).mean() * 100), 1)})
    return rows


def run_one(engine, df, row, score_fn, costs=None, log=print):
    """전략 1개 — 설정 보유일 백테스트·점수·기준 → 갭 → 규칙별 칸 시뮬."""
    import copy
    import setting_sweep as SW
    from real_exit_sweep import score_threshold_filter
    s = copy.copy(engine)
    s.holding_days = int(row["hold"])
    s.name = engine.name
    trs = [t for t in (s.backtest(df.copy(), costs) or []) if str(t.entry_date) >= f"{FROM_YEAR}0101"]
    if not trs:
        return {"engine": engine.name, "error": "매매 없음"}
    sc = np.asarray(score_fn(trs), float)
    keep = score_threshold_filter(sc, row["th"])
    trs = [t for t, m in zip(trs, keep) if m]
    sc = sc[keep]
    if not trs:
        return {"engine": engine.name, "error": "기준 통과 매매 없음"}
    if row.get("stop") is not None or row.get("take") is not None:      # 본계좌 손절·익절 설정 반영
        from period_backtest import apply_exits, build_panel
        trs = apply_exits(trs, build_panel(df, {str(t.code) for t in trs}), row.get("stop"), row.get("take"), "close")
    gap = add_gap(trs, df)
    D = pd.DataFrame({"entry_date": np.array([int(t.entry_date) for t in trs], np.int64),
                      "exit_date": np.array([int(t.exit_date) for t in trs], np.int64),
                      "code": [str(t.code) for t in trs], "net": [float(t.net_pct) for t in trs],
                      "score": np.where(np.isnan(sc), -1.0, sc), "Y": [str(t.entry_date)[:4] for t in trs], "gap": gap})
    years = sorted(D["Y"].unique().tolist())
    table = evaluate(D, int(row["slots"]))
    ch = choose(table, years)
    summ = {k: SW.summarize(v) for k, v in table.items()}
    log(f"  [{engine.name}] 매매 {len(D):,} · 갭 모름 {int(np.isnan(gap).sum())} · 판정 {ch['status']} "
        f"(최고 {ch['best']}, 해마다 {ch['wins']})")
    return {"engine": engine.name, "live": row.get("live"), "slots": row["slots"], "th": row["th"], "hold": row["hold"],
            "n": int(len(D)), "years": years, "choice": ch, "summary": summ, "buckets": gap_buckets(D),
            "gap_quantiles": {q: round(float(np.nanpercentile(gap, q)), 2) for q in (5, 25, 50, 75, 95)}}


def report(r, log=print):
    if "error" in r:
        log(f"\n[{r['engine']}] {r['error']}")
        return
    log(f"\n{'=' * 90}\n[{r['engine']}] {r['slots']}칸 · 기준 {r['th']} · 보유 {r['hold']}일 · 매매 {r['n']:,} | "
        f"갭 분포(5·25·50·75·95%): " + " / ".join(f"{v:+.1f}" for v in r["gap_quantiles"].values()) + f"\n{'=' * 90}")
    log("① 갭 구간별(매매 평균 · 날 단위 평균 · 승률 · 건수)")
    for b in r["buckets"]:
        log(f"   {b['bin']:>12}  {b['trade_avg']:+6.2f}%  {b['day_avg']:+6.2f}%  {b['win']:5.1f}%  {b['n']:>6,}")
    log("② 규칙별 칸 시뮬(연복리 · 해평균 MDD · 해매매 · 점수)")
    for k, s in r["summary"].items():
        log(f"   {k:<14} {s['cagr']:+7.1f}%  {s['mdd']:7.1f}%  {s['n_year']:6}  {str(r['choice']['obj'].get(k)):>7}  "
            + " ".join(f"{y}:{v:+.0f}" for y, v in s["yearly"].items()))
    c = r["choice"]
    log(f"③ 결론: {c['status']} — 최고 '{c['best']}' · 해마다 검증 {c['wins']}")
    for Y, v in c["oos"].items():
        log(f"     {Y}: 고른 규칙 '{v['pick']}' {v['pick_ret']:+.1f}% vs 없음 {v['none_ret']:+.1f}%")


def main():
    ap = argparse.ArgumentParser(description="갭 필터 검증")
    ap.add_argument("--all", action="store_true", help="모든 전략(본계좌 기본값)")
    ap.add_argument("--names", default=None, help="엔진 전략명(쉼표)")
    args = ap.parse_args()
    os.chdir(HERE)
    import strategy_engine as SE
    import real_exit_sweep as RX
    from strategies.daily_loader import load_macro_daily

    rows = RX.all_rows() if args.all else [dict(r, in_account=True) for r in RX.real_rows()]
    if args.names:
        want = {n.strip() for n in args.names.split(",") if n.strip()}
        rows = [r for r in rows if r["engine"] in want or r["live"] in want]
    smap = {s.name: s for s in SE.ALL_STRATEGIES}
    rows = [r for r in rows if r["engine"] in smap]
    if not rows:
        print("[ERROR] 대상 전략 없음")
        sys.exit(1)
    t0 = time.time()
    print("[1] 일봉 로딩...")
    df = load_macro_daily()
    df["date"] = df["date"].astype(str)
    df["code"] = df["code"].astype(str).str.zfill(6)
    df = df[df["date"] >= f"{FROM_YEAR - 3}0101"].reset_index(drop=True)
    print(f"    {len(df):,}행 · {df['date'].min()} ~ {df['date'].max()}")
    ctx = {}
    out = []
    for i, r in enumerate(rows, 1):
        print(f"[2] ({i}/{len(rows)}) {r['engine']} …", flush=True)
        try:
            kind = "v2" if r["kind"] in ("v1", "ai") else r["kind"]     # AI 점수는 여기서 안 만든다(무거움) → v2
            out.append(run_one(smap[r["engine"]], df, r, RX.make_score_fn(r["engine"], kind, df, ctx),
                               costs=SE.DEFAULT_COSTS))
        except Exception as e:
            print(f"  [{r['engine']}] 실패: {type(e).__name__}: {str(e)[:150]}")
            out.append({"engine": r["engine"], "error": f"{type(e).__name__}: {str(e)[:150]}"})
        gc.collect()
    for r in out:
        report(r)
    ok = [r for r in out if "error" not in r]
    n_reco = sum(1 for r in ok if r["choice"]["status"] == "권장")
    print(f"\n요약: {len(ok)}개 전략 중 갭 필터 '권장' {n_reco}개 (총 {time.time() - t0:.0f}초)")
    os.makedirs("results", exist_ok=True)
    p = os.path.join("results", f"gap_check_{datetime.now():%Y%m%d}{'_all' if args.all else ''}.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump({"generated": datetime.now().strftime("%Y-%m-%d %H:%M"), "from_year": FROM_YEAR,
                   "rules": [r[0] for r in RULES], "engines": out}, f, ensure_ascii=False, indent=1)
    print(f"저장: {p}")
    if out and not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
