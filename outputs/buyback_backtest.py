"""
buyback_backtest.py — 자사주 취득 전략 정식 백테스트 (공시 3단계-3) [§168]

  python buyback_backtest.py            # → db/dart_study/report4.md, buyback_trades.csv, buyback_equity.csv
  python buyback_backtest.py --force    # 무거운 작업 시간 제한(§134) 무시

규칙(기본안 = §166 후보)
  공시: 자사주 취득결정(장내 직접) 또는 자사주 취득 신탁계약 체결 — 원공시만(정정 제외), 자회사 공시 제외.
  규모: 취득예정금액(신탁은 계약금액) ÷ 신호일 시가총액 ≥ MIN_PCT(%).
  매수: 접수일(D) 이후 첫 거래일이 '신호일'(D 가 거래일이면 D) → 그다음 거래일 시가. 매도: 매수일부터 HOLD 거래일째 종가.
  비용: 엔진과 같은 왕복 비용(strategy_engine.DEFAULT_COSTS, 매도 연도 거래세).
  자금: 칸 SLOTS 개, 칸마다 '그날 평가금액 ÷ SLOTS' — 같은 날 후보가 남는 칸보다 많으면 규모 큰 순.
  제외: 보유 구간에 권리락·분할·병합(원시 가격 왜곡), 매수일 시가 없음(거래정지).

미래 정보를 막는 장치
  · 금액·방식: DART 상세 API 는 마지막 정정본 값을 준다(§165). '정정 없는 공시만' 따로 돌려(clean) 전체(all)와 비교한다 —
    둘이 비슷하면 정정본 효과는 작다. 실제 신호는 공시 당일 상세를 받으므로 원공시 값이다.
  · 시가총액은 신호일 종가 기준(신호 시점에 안다).
결과: 기본안 + 작은 격자(규모 1.0·1.5·1.8·2.5% × 보유 10·15·20일 × 칸 5·10) — 격자에서 제일 좋은 것만 고르면 과적합이니
      '기본안 주변이 고르게 좋은지'를 본다.
"""
import os
import sys
from datetime import datetime

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "db", "dart_study")
MIN_PCT, HOLD, SLOTS = 1.8, 15, 5
GRID_PCT = (1.0, 1.5, 1.8, 2.5)
GRID_HOLD = (10, 15, 20)
GRID_SLOTS = (5, 10)


def candidates(ev, mcap, corr_map, det_by_api=None):
    """자사주 공시 후보 → DataFrame[code, date(접수일), rcept_no, kind, size_pct, corrected]."""
    import dart_detail as DD
    out = []
    for name in ("자사주 취득", "자사주 신탁계약"):
        sp = DD.SPECS[name]
        if det_by_api is not None:
            det = det_by_api.get(sp["api"])
        else:
            p = DD._csv(sp["api"])
            det = pd.read_csv(p, dtype=str, encoding="utf-8-sig").fillna("") if os.path.exists(p) else None
        if det is None or det.empty:
            continue
        det = det.assign(corrected=det["rcept_no"].astype(str).isin(set(corr_map)))
        j = DD.join_detail(ev[ev["category"].isin(sp["cats"])], det, corr_map)
        if j.empty:
            continue
        if "aq_mth" in j:
            j = j[j["aq_mth"].map(DD._m_aq) == "장내 매수"]
        j = j.merge(mcap, on=["code", "base_date"], how="left")
        num = DD._num(j[DD._pick(j, sp["num"])])
        cap = DD._num(j["market_cap"])
        j["size_pct"] = (num / cap * 100).where(cap > 0)
        j["kind"] = name
        out.append(j[["code", "date", "base_date", "rcept_no", "kind", "size_pct", "corrected"]])
    if not out:
        return pd.DataFrame(columns=["code", "date", "base_date", "rcept_no", "kind", "size_pct", "corrected"])
    c = pd.concat(out, ignore_index=True).dropna(subset=["size_pct"])
    c["corrected"] = c["corrected"].fillna(False).astype(bool)
    return c.sort_values(["code", "date", "size_pct"], ascending=[True, True, False]).drop_duplicates(["code", "date"])


def price_panel(px):
    close = px.pivot_table(index="date", columns="code", values="close", aggfunc="last").sort_index()
    opn = px.pivot_table(index="date", columns="code", values="open", aggfunc="last").reindex(close.index)
    C, O = close.to_numpy(dtype=float), opn.to_numpy(dtype=float)
    C[C <= 0], O[O <= 0] = np.nan, np.nan
    return list(close.index), {c: j for j, c in enumerate(close.columns)}, C, O


DROP = {}      # 마지막 build_trades 의 제외 사유별 건수(보고서용)


def build_trades(cand, dates, col, C, O, ca, hold):
    """후보 → 매매(진입일 인덱스·청산일 인덱스·총수익%).
    [§168] 생존 편향 방지: 보유 중 거래정지·상장폐지로 청산일 종가가 없으면 매매를 버리지 않고
    '청산일 이전 마지막 종가'로 청산한다(정지 후 폭락분은 반영 못 하므로 여전히 낙관적 — 건수를 보고서에 남김).
    매수일 시가가 없으면(매수 불가) 뺀다. 보유 구간 권리락·분할은 원시 가격 왜곡이라 뺀다."""
    di = np.array(dates)
    rows = []
    drop = {"가격 없는 종목": 0, "기간 끝(청산일 없음)": 0, "매수일 시가 없음": 0, "보유 중 권리락·분할": 0,
            "청산일 종가 없음→마지막 종가로 청산": 0}
    for r in cand.itertuples(index=False):
        j = col.get(r.code)
        if j is None:
            drop["가격 없는 종목"] += 1
            continue
        s = int(np.searchsorted(di, str(r.date), side="left"))      # 접수일 이후 첫 거래일 = 신호일
        e_in, e_out = s + 1, s + hold
        if e_out >= len(di):
            drop["기간 끝(청산일 없음)"] += 1
            continue
        o = O[e_in, j]
        if not np.isfinite(o):
            drop["매수일 시가 없음"] += 1
            continue
        lst = ca.get(r.code) or []
        if any(di[e_in] <= d <= di[e_out] for d in lst):
            drop["보유 중 권리락·분할"] += 1
            continue
        stale = False
        c = C[e_out, j]
        if not np.isfinite(c):
            seg = C[e_in:e_out + 1, j]
            fin = np.where(np.isfinite(seg))[0]
            c = seg[fin[-1]] if len(fin) else o
            stale = True
            drop["청산일 종가 없음→마지막 종가로 청산"] += 1
        rows.append({"code": r.code, "disc_date": str(r.date), "signal_date": di[s], "entry_date": di[e_in],
                     "exit_date": di[e_out], "i_in": e_in, "i_out": e_out, "kind": r.kind,
                     "size_pct": float(r.size_pct), "corrected": bool(r.corrected), "stale_exit": stale,
                     "exit_px": float(c), "gross_pct": (c / o - 1) * 100})
    DROP.clear()
    DROP.update(drop)
    return pd.DataFrame(rows)


def simulate(trades, dates, C, col, slots, cost_fn):
    """칸 slots 개 · 매일 평가금액 ÷ slots 로 진입(규모 큰 순) · 청산일 종가에 비용 빼고 현금화. → (일별 평가금액, 실행된 매매)."""
    T = len(dates)
    if trades.empty:
        return pd.Series(1.0, index=dates), trades
    by_in = {i: g.sort_values("size_pct", ascending=False) for i, g in trades.groupby("i_in")}
    cash, pos, eq, done = 1.0, [], np.ones(T), []
    for t in range(T):
        keep = []
        for p in pos:                                            # 청산
            if p["i_out"] == t:
                v = p["units"] * (C[t, p["j"]] if np.isfinite(C[t, p["j"]]) else p["exit_px"])
                cash += v * (1 - cost_fn(p["exit_date"]) / 100)
                done.append(p["row"])
            else:
                keep.append(p)
        pos = keep
        val = cash + sum(p["units"] * (C[t, p["j"]] if np.isfinite(C[t, p["j"]]) else p["last"]) for p in pos)
        if t in by_in:                                           # 진입(시가)
            held = {p["code"] for p in pos}
            for r in by_in[t].itertuples(index=False):
                if len(pos) >= slots:
                    break
                if r.code in held:
                    continue
                amt = min(val / slots, cash)
                if amt <= 1e-9:
                    break
                pos.append({"code": r.code, "j": col[r.code], "i_out": r.i_out, "exit_date": r.exit_date, "exit_px": r.exit_px,
                            "units": amt / r.open_px, "last": r.open_px, "row": r._asdict()})
                cash -= amt
                held.add(r.code)
        for p in pos:
            v = C[t, p["j"]]
            if np.isfinite(v):
                p["last"] = v
        eq[t] = cash + sum(p["units"] * p["last"] for p in pos)
    return pd.Series(eq, index=dates), pd.DataFrame(done)


def stats(eq, done, cost_fn):
    if eq.empty:
        return {}
    yrs = max(len(eq) / 245, 1e-9)
    cagr = (eq.iloc[-1] ** (1 / yrs) - 1) * 100
    mdd = float(((eq / eq.cummax()) - 1).min() * 100)
    net = (done["gross_pct"] - done["exit_date"].map(cost_fn)) if len(done) else pd.Series(dtype=float)
    return {"매매": int(len(done)), "연복리%": round(cagr, 1), "최대낙폭%": round(mdd, 1),
            "평균%": round(float(net.mean()), 2) if len(net) else np.nan,
            "중앙%": round(float(net.median()), 2) if len(net) else np.nan,
            "승률%": round(float((net > 0).mean() * 100), 1) if len(net) else np.nan,
            "최종배수": round(float(eq.iloc[-1]), 2)}


def run(px=None, ev=None, mcap=None, corr_map=None, det_by_api=None, out_dir=None, log=print):
    import strategy_engine as E
    import dart_detail as DD
    import dart_event_study as DS
    from strategies._swing_base import trade_cost_pct, find_corporate_action_dates
    out_dir = out_dir or OUT_DIR
    os.makedirs(out_dir, exist_ok=True)
    if px is None:
        from strategies.daily_loader import load_macro_daily
        px = load_macro_daily()[["code", "date", "open", "close", "change_pct", "market_cap"]]
    px = px.assign(code=px["code"].astype(str).str.zfill(6), date=px["date"].astype(str))
    if mcap is None:
        mcap = px.rename(columns={"date": "base_date"})[["code", "base_date", "market_cap"]]
    if ev is None:
        ev = pd.read_csv(os.path.join(out_dir, "events.csv.gz"), dtype={"code": str, "date": str, "base_date": str,
                                                                       "rcept_no": str, "corp_code": str})
    if corr_map is None:
        corr_map = DD.build_corr_map(DS.load_disclosures())
    cost_fn = lambda d: trade_cost_pct(E.DEFAULT_COSTS, d)  # noqa: E731
    cand = candidates(ev, mcap, corr_map, det_by_api)
    log(f"[buyback] 자사주 후보(장내·규모 계산됨) {len(cand):,}건 · 정정 있던 것 {int(cand['corrected'].sum()):,}건")
    dates, col, C, O = price_panel(px)
    ca = find_corporate_action_dates(px[["code", "date", "close", "change_pct"]]) if "change_pct" in px else {}
    res, keep, drops = [], {}, {}
    for hold in GRID_HOLD:
        tr_all = build_trades(cand, dates, col, C, O, ca, hold)
        drops[hold] = dict(DROP)
        if tr_all.empty:
            continue
        tr_all["open_px"] = [O[i, col[c]] for i, c in zip(tr_all["i_in"], tr_all["code"])]
        for pct in GRID_PCT:
            for slots in GRID_SLOTS:
                for subset in ("all", "clean"):
                    tr = tr_all[tr_all["size_pct"] >= pct]
                    if subset == "clean":
                        tr = tr[~tr["corrected"]]
                    eq, done = simulate(tr, dates, C, col, slots, cost_fn)
                    st = stats(eq, done, cost_fn)
                    res.append({"규모≥%": pct, "보유일": hold, "칸": slots, "공시": subset, "후보": len(tr), **st})
                    if (pct, hold, slots) == (MIN_PCT, HOLD, SLOTS):
                        keep[subset] = (eq, done)
    grid = pd.DataFrame(res)
    grid.to_csv(os.path.join(out_dir, "buyback_grid.csv"), index=False, encoding="utf-8-sig")
    L = [f"# 자사주 취득 전략 — 정식 백테스트 (공시 3단계-3) — {datetime.now():%Y-%m-%d %H:%M}", "",
         f"기본안: 장내 자사주 취득(직접·신탁) 시총 {MIN_PCT}% 이상 → 신호 다음 날 시가 매수 · {HOLD}거래일째 종가 매도 · 칸 {SLOTS}개 · 엔진 비용.",
         "all = 모든 원공시(금액은 마지막 정정본 값) · clean = 정정이 없던 공시만(미래 정보 없음). 둘이 비슷하면 정정본 효과는 작다.", ""]
    if HOLD in drops:
        L += [f"후보 처리(보유 {HOLD}일): " + " · ".join(f"{k} {v:,}" for k, v in drops[HOLD].items()), ""]
    if "all" in keep:
        eq, done = keep["all"]
        eq.to_csv(os.path.join(out_dir, "buyback_equity.csv"), header=["equity"], encoding="utf-8-sig")
        if len(done):
            done.drop(columns=["i_in", "i_out"], errors="ignore").to_csv(os.path.join(out_dir, "buyback_trades.csv"),
                                                                       index=False, encoding="utf-8-sig")
        years = pd.Index(eq.index).astype(str).str[:4]
        ye = eq.groupby(years).last()
        yr = (ye / ye.shift(1).fillna(1.0) - 1) * 100
        L += ["## 기본안 연도별 (칸 5개 포트폴리오 수익률 %)", "", "| 연도 | 수익률 | 매매 |", "|---|---|---|"]
        ny = done["exit_date"].astype(str).str[:4].value_counts() if len(done) else pd.Series(dtype=int)
        for y, v in yr.items():
            L.append(f"| {y} | {v:+.1f} | {int(ny.get(y, 0))} |")
        L.append("")
    cols = ["규모≥%", "보유일", "칸", "공시", "후보", "매매", "연복리%", "최대낙폭%", "평균%", "중앙%", "승률%", "최종배수"]
    L += ["## 격자 (기본안 주변이 고르게 좋은지 볼 것)", "", "| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for _, r in grid.iterrows():
        L.append("| " + " | ".join("" if pd.isna(r.get(c)) else str(r.get(c)) for c in cols) + " |")
    md = "\n".join(L)
    with open(os.path.join(out_dir, "report4.md"), "w", encoding="utf-8") as f:
        f.write(md)
    log(md)
    return grid, keep


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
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
        import traceback
        traceback.print_exc()
        print(f"[ERROR] {type(e).__name__}: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
