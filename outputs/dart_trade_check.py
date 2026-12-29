"""
dart_trade_check.py — 공시 효과가 '우리 전략 매매'에서도 통하는지 검증 (3단계-1) + 자사주 전략 후보 [§166]

  python dart_trade_check.py            # → db/dart_study/report3.md, trade_check_*.csv
  python dart_trade_check.py --force    # 무거운 작업 시간 제한(§134) 무시

A. 우리 매매 검증
  매매 = 전략별 강도 v2 학습표(db/strength_v2/<엔진>_train.pkl — 엔진 백테스트의 실제 매매·비용 뺀 수익 net_pct·신호일 date).
  공시 = 1단계 유형(db/dart_hist + db/dart, 정정 제외, 자회사 분리).
  '매수 전에 알 수 있었던 공시' = 접수일이 [신호일 - LOOKBACK_DAYS(달력일), 매수일 - 1일] 안.
    (신호일 18:30 이후 공시도 다음 날 아침 매수 전엔 보이므로 포함. 매수일 당일 공시는 장중일 수 있어 제외 — 미래 정보 없음)
  비교: 유형마다 '그 공시가 있던 매매' vs '공시가 전혀 없던 매매' 평균·중앙값·승률, 전 전략 합계·본계좌 전략 합계·전략별.
  [§174] 본계좌가 실제로 거르는 3유형(§167)은 앞/뒤 기간·시총 구간 안·해마다·고유 건수로 한 번 더 점검(trade_check_robust_*.csv).
B. 자사주 전략 후보
  장내 자사주 취득(직접·신탁) 원공시, 규모(금액/시총) ≥ MIN_BUYBACK_PCT → 다음 거래일 시가 매수, 15거래일째 종가 매도.
  비용 = 엔진과 같은 왕복 비용(매도 연도 거래세). 연도별 건수·평균·중앙값·승률(절대 수익, 시장 대비 아님).
  주의: 금액은 마지막 정정본 값(원공시 시점보다 나중 정보가 조금 섞임) — 실제 규칙으로 만들 땐 원공시 값만 써야 한다.
"""
import glob
import os
import sys
from datetime import datetime

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "db", "dart_study")
TRAIN_GLOB = os.path.join(HERE, "db", "strength_v2", "*_train.pkl")
LOOKBACK_DAYS = 7          # 신호일 전 달력 7일(≈ 5거래일)
MIN_N = 30
MIN_BUYBACK_PCT = 1.8
HOLD = 15
BAD = ["유상증자", "전환청구권 행사", "최대주주 변경", "전환사채 발행", "신주인수권부사채 발행", "결정 철회",
       "상장폐지·관리", "매매거래정지", "투자판단 주요경영사항", "조회공시·해명"]
GOOD = ["자사주 취득", "자사주 소각", "현금배당", "기업설명회(IR)", "공급계약 체결", "잠정실적"]
SKIP_CATS = ("유상증자", "결정 철회", "전환청구권 행사")   # [§174] 본계좌가 실제로 거르는 유형 — kiwoom_trader.DISC_SKIP_CATS 와 같게
SKIP_ALL = "★지금 거르는 묶음"


def load_trades(paths=None):
    rows = []
    for p in sorted(paths or glob.glob(TRAIN_GLOB)):
        eng = os.path.basename(p)[:-len("_train.pkl")]
        try:
            T = pd.read_pickle(p)
        except Exception:
            continue
        if T is None or T.empty or not {"code", "entry_date", "net_pct"}.issubset(T.columns):
            continue
        sig = T["date"] if "date" in T.columns else T["entry_date"]
        rows.append(pd.DataFrame({"strategy": eng, "code": T["code"].astype(str).str.zfill(6),
                                  "sig_date": sig.astype(str), "entry_date": T["entry_date"].astype(str),
                                  "net_pct": T["net_pct"].astype(float)}))
    return pd.concat(rows, ignore_index=True) if rows else pd.DataFrame(
        columns=["strategy", "code", "sig_date", "entry_date", "net_pct"])


def tag_trades(trades, events, lookback=LOOKBACK_DAYS, cats=None):
    """매매마다 '매수 전에 보였던 공시 유형' → cat_<유형> bool 열 + any_disc(살펴본 유형 중 하나라도).
    매매 × 공시를 그대로 잇면 수천만 행이라, 매매 창(달력일)을 날짜 키로 펼쳐 유형별 (종목,날짜) 키와 맞춘다."""
    cats = cats or (BAD + GOOD)
    tr = trades.reset_index(drop=True).copy()
    n = len(tr)
    sd = pd.to_datetime(tr["sig_date"], format="%Y%m%d", errors="coerce").values.astype("datetime64[D]")
    ed = pd.to_datetime(tr["entry_date"], format="%Y%m%d", errors="coerce").values.astype("datetime64[D]")
    lo = (sd - np.timedelta64(lookback, "D")).astype(np.int64)
    hi = (ed - np.timedelta64(1, "D")).astype(np.int64)
    ok = ~(np.isnat(sd) | np.isnat(ed))
    ln = np.where(ok, np.clip(hi - lo + 1, 0, 40), 0)
    codes = pd.Index(sorted(set(tr["code"]) | set(events["code"].astype(str))))
    cid = codes.get_indexer(tr["code"]).astype(np.int64)
    rep = np.repeat(np.arange(n), ln)
    off = np.arange(len(rep)) - np.repeat(np.cumsum(ln) - ln, ln)
    key = cid[rep] * 1_000_000 + (lo[rep] + off)
    ev = events[events["category"].isin(cats)]
    ed_ev = pd.to_datetime(ev["date"].astype(str), format="%Y%m%d", errors="coerce").values.astype("datetime64[D]")
    ev_key = codes.get_indexer(ev["code"].astype(str)).astype(np.int64) * 1_000_000 + ed_ev.astype(np.int64)
    anyh = np.zeros(n, bool)
    for c in cats:
        k = np.unique(ev_key[(ev["category"] == c).to_numpy() & ~np.isnat(ed_ev)])
        h = np.zeros(n, bool)
        if len(k) and len(key):
            h[rep[np.isin(key, k)]] = True
        tr["cat_" + c] = h
        anyh |= h
    tr["any_disc"] = anyh
    return tr


def _st(x):
    x = x.dropna()
    if not len(x):
        return {"n": 0, "mean": np.nan, "med": np.nan, "win": np.nan}
    return {"n": int(len(x)), "mean": round(float(x.mean()), 2), "med": round(float(x.median()), 2),
            "win": round(float((x > 0).mean() * 100), 1)}


def compare(tr, cats):
    """유형마다 그 공시가 있던 매매 vs 공시가 전혀 없던 매매."""
    base = _st(tr.loc[~tr["any_disc"], "net_pct"])
    out = [{"유형": "(살펴본 공시 없음 — 기준)", **base, "d_mean": 0.0, "d_med": 0.0, "d_win": 0.0}]
    for c in cats:
        col = "cat_" + c
        if col not in tr:
            continue
        s = _st(tr.loc[tr[col], "net_pct"])
        if s["n"] < 1:
            continue
        out.append({"유형": c, **s, "d_mean": round(s["mean"] - base["mean"], 2), "d_med": round(s["med"] - base["med"], 2),
                    "d_win": round(s["win"] - base["win"], 1)})
    any_bad = tr[[f"cat_{c}" for c in BAD if f"cat_{c}" in tr]].any(axis=1) if any(f"cat_{c}" in tr for c in BAD) else pd.Series(False, index=tr.index)
    s = _st(tr.loc[any_bad, "net_pct"])
    out.append({"유형": "★ 나쁜 공시 묶음(하나라도)", **s, "d_mean": round((s["mean"] or 0) - base["mean"], 2) if s["n"] else np.nan,
                "d_med": round((s["med"] or 0) - base["med"], 2) if s["n"] else np.nan,
                "d_win": round((s["win"] or 0) - base["win"], 1) if s["n"] else np.nan})
    return pd.DataFrame(out)


def per_strategy(tr):
    rows = []
    bad_cols = [f"cat_{c}" for c in BAD if f"cat_{c}" in tr]
    for eng, g in tr.groupby("strategy"):
        bad = g[bad_cols].any(axis=1) if bad_cols else pd.Series(False, index=g.index)
        a, b = _st(g.loc[~g["any_disc"], "net_pct"]), _st(g.loc[bad, "net_pct"])
        rows.append({"전략": eng, "매매": len(g), "공시없음_n": a["n"], "공시없음_평균": a["mean"], "공시없음_승률": a["win"],
                     "나쁜공시_n": b["n"], "나쁜공시_평균": b["mean"], "나쁜공시_승률": b["win"],
                     "차이_평균": round(b["mean"] - a["mean"], 2) if b["n"] and a["n"] else np.nan,
                     "빼면_전체평균": round(float(g.loc[~bad, "net_pct"].mean()), 2) if (~bad).any() else np.nan,
                     "전체평균": round(float(g["net_pct"].mean()), 2)})
    return pd.DataFrame(rows).sort_values("매매", ascending=False)


def real_engines():
    try:
        import live_config as LC
        A = LC.account("kiwoom_real")
        eng = set((A.get("engine") or {}).values())
        if not eng:
            eng = {LC.engine_name(r.get("name")) for r in A.get("rows") or []}
        return {e for e in eng if e}
    except Exception:
        return set()


# ───────────── B. 자사주 전략 후보 ─────────────
def buyback_candidates(ev, mcap, corr_map, min_pct=MIN_BUYBACK_PCT):
    import dart_detail as DD
    out = []
    for name in ("자사주 취득", "자사주 신탁계약"):
        sp = DD.SPECS[name]
        p = DD._csv(sp["api"])
        if not os.path.exists(p):
            continue
        det = pd.read_csv(p, dtype=str, encoding="utf-8-sig").fillna("")
        j = DD.join_detail(ev[ev["category"].isin(sp["cats"])], det, corr_map)
        if j.empty:
            continue
        j = j.merge(mcap, on=["code", "base_date"], how="left")
        num = DD._num(j[DD._pick(j, sp["num"])])
        j["size_pct"] = (num / DD._num(j["market_cap"]) * 100).where(DD._num(j["market_cap"]) > 0)
        if "aq_mth" in j:
            j = j[j["aq_mth"].map(DD._m_aq) == "장내 매수"]
        j["kind"] = name
        out.append(j[["code", "date", "base_date", "rcept_no", "kind", "size_pct", "buy15", "ex_buy15"]])
    if not out:
        return pd.DataFrame()
    c = pd.concat(out, ignore_index=True)
    c = c[(c["size_pct"] >= min_pct) & c["buy15"].notna()]
    return c.sort_values(["code", "date"]).drop_duplicates(["code", "base_date"]).reset_index(drop=True)


def buyback_summary(c):
    import strategy_engine as E
    from strategies._swing_base import trade_cost_pct
    if c.empty:
        return pd.DataFrame(), {}
    c = c.copy()
    c["net_pct"] = c["buy15"] * 100 - c["base_date"].astype(str).map(lambda d: trade_cost_pct(E.DEFAULT_COSTS, d))
    c["year"] = c["base_date"].astype(str).str[:4]
    rows = [{"연도": y, **_st(g["net_pct"]), "시장대비_중앙": round(float(g["ex_buy15"].median() * 100), 2)}
            for y, g in c.groupby("year")]
    tot = {"연도": "전체", **_st(c["net_pct"]), "시장대비_중앙": round(float(c["ex_buy15"].median() * 100), 2)}
    return pd.DataFrame(rows + [tot]), tot


def robust_table(tr, mcap=None):
    """[§174] 본계좌 공시 거르기(§167)를 fin_trade_check.robust 와 같은 점검으로 다시 본다.
    앞/뒤 기간 차이 · 시총 5분위 안 차이 · 나빴던 해 수 · 고유 (종목·신호일) 건수(여러 전략이 같은 신호를 사면 n 이 부풀기 때문)."""
    import fin_trade_check as FT
    m = tr[["strategy", "code", "sig_date", "net_pct"]].copy()
    flags = []
    for c in SKIP_CATS:
        if "cat_" + c in tr:
            m["g_" + c] = tr["cat_" + c].to_numpy()
            flags.append(c)
    if not flags:
        return pd.DataFrame()
    m["g_" + SKIP_ALL] = m[["g_" + c for c in flags]].any(axis=1)
    flags = [SKIP_ALL] + flags
    if mcap is not None and len(mcap):
        mc = mcap.rename(columns={"base_date": "sig_date", "date": "sig_date"})[["code", "sig_date", "market_cap"]]
        m = m.merge(mc.drop_duplicates(["code", "sig_date"]), on=["code", "sig_date"], how="left")
    rows = []
    for f in flags:
        r = FT.robust(m, f)
        g = m["g_" + f]
        r["n_고유"] = int(m.loc[g, ["code", "sig_date"]].drop_duplicates().shape[0])
        rows.append(r)
    cols = ["그룹", "n", "n_고유"] + [c for c in rows[0] if c not in ("그룹", "n", "n_고유")]
    return pd.DataFrame(rows)[cols]


def _md_table(df, cols):
    lines = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for _, r in df.iterrows():
        lines.append("| " + " | ".join("" if pd.isna(r.get(c)) else str(r.get(c)) for c in cols) + " |")
    return lines


def run(trades=None, events=None, ev_ret=None, mcap=None, corr_map=None, out_dir=None, log=print):
    import dart_event_study as DS
    out_dir = out_dir or OUT_DIR
    os.makedirs(out_dir, exist_ok=True)
    if events is None:
        events = DS.build_events(DS.load_disclosures())
    if trades is None:
        trades = load_trades()
    log(f"[check] 매매 {len(trades):,}건({trades['strategy'].nunique()}개 전략) · 공시 {len(events):,}건")
    cats = BAD + GOOD
    tr = tag_trades(trades, events, cats=cats)
    allc = compare(tr, cats)
    reng = real_engines()
    realc = compare(tr[tr["strategy"].isin(reng)], cats) if reng else pd.DataFrame()
    ps = per_strategy(tr)
    if mcap is None:
        try:
            from strategies.daily_loader import load_macro_daily
            px = load_macro_daily()[["code", "date", "market_cap"]]
            mcap = px.assign(code=px["code"].astype(str).str.zfill(6), base_date=px["date"].astype(str))[["code", "base_date", "market_cap"]]
        except Exception as e:
            log(f"[check] 시총 못 읽음 — 시총 구간 점검은 빈칸: {type(e).__name__}: {e}")
            mcap = pd.DataFrame(columns=["code", "base_date", "market_cap"])
    allc.to_csv(os.path.join(out_dir, "trade_check_all.csv"), index=False, encoding="utf-8-sig")
    ps.to_csv(os.path.join(out_dir, "trade_check_by_strategy.csv"), index=False, encoding="utf-8-sig")
    cols = ["유형", "n", "mean", "med", "win", "d_mean", "d_med", "d_win"]
    L = [f"# 공시 효과 — 우리 전략 매매에서도 통하나 (3단계-1) — {datetime.now():%Y-%m-%d %H:%M}", "",
         f"매매 {len(tr):,}건 · 전략 {tr['strategy'].nunique()}개 · 매수 전 {LOOKBACK_DAYS}일 안에 아래 유형 공시가 하나라도 있던 매매 {int(tr['any_disc'].sum()):,}건",
         "수익은 엔진 백테스트의 비용 뺀 매매 수익(net_pct, %). d_* = '살펴본 공시 없음' 기준과의 차이. 건수 30 미만은 참고만.",
         f"나쁜 공시 묶음 = {', '.join(BAD)}", "",
         "## 전 전략 합계", ""] + _md_table(allc, cols)
    if len(realc):
        L += ["", f"## 본계좌 전략만 ({', '.join(sorted(reng))})", ""] + _md_table(realc, cols)
    # [§174] 지금 거르는 공시 — 우연·소형주 효과 점검
    rb_parts = [("전 전략", tr)] + ([("본계좌 전략만", tr[tr["strategy"].isin(reng)])] if reng else [])
    for title, g in rb_parts:
        rb = robust_table(g, mcap) if len(g) else pd.DataFrame()
        if len(rb):
            rb.to_csv(os.path.join(out_dir, f"trade_check_robust_{'real' if title.startswith('본계좌') else 'all'}.csv"),
                      index=False, encoding="utf-8-sig")
            L += ["", f"## 점검 — 본계좌가 거르는 공시({', '.join(SKIP_CATS)})가 우연·소형주 효과가 아닌가 ({title})",
                  "차이 = 그 공시가 있던 매매 평균 − 나머지 매매 평균(%p, 음수면 거르는 게 맞음). 건수 30 미만 칸은 빈칸.",
                  "n_고유 = 겹치는 (종목·신호일)을 1건으로 센 수 — 여러 전략이 같은 종목을 같은 날 사면 n 이 부푼다.",
                  "앞(~2022)·뒤(2023~) 둘 다 음수 · 시총 구간 안에서도 음수 · 나빴던 해가 대부분이면 진짜 효과.", ""]
            L += _md_table(rb, list(rb.columns))
    L += ["", "## 전략별 — 나쁜 공시 묶음이 있던 매매를 빼면", ""] + _md_table(
        ps, ["전략", "매매", "공시없음_평균", "공시없음_승률", "나쁜공시_n", "나쁜공시_평균", "나쁜공시_승률", "차이_평균", "빼면_전체평균", "전체평균"])
    # B
    try:
        import dart_detail as DD
        if ev_ret is None:
            ev_ret = pd.read_csv(os.path.join(out_dir, "events.csv.gz"), dtype={"code": str, "date": str, "base_date": str,
                                                                               "rcept_no": str, "corp_code": str})
        if corr_map is None:
            corr_map = DD.build_corr_map(DS.load_disclosures())
        cand = buyback_candidates(ev_ret, mcap, corr_map)
        bs, tot = buyback_summary(cand)
        if len(bs):
            cand.to_csv(os.path.join(out_dir, "buyback_candidates.csv"), index=False, encoding="utf-8-sig")
            L += ["", f"## 자사주 전략 후보 — 장내 취득(직접·신탁) 시총 {MIN_BUYBACK_PCT}% 이상 → 다음 날 시가 매수 · {HOLD}거래일째 종가 매도 (비용 뺀 절대 수익 %)", ""]
            L += _md_table(bs, ["연도", "n", "mean", "med", "win", "시장대비_중앙"])
            L += ["", "주의: 금액은 마지막 정정본 값. 같은 종목·같은 날 중복 1건. 동시 보유 한도(슬롯)는 반영 안 함."]
        else:
            L += ["", "## 자사주 전략 후보", "", "후보 없음(상세 파일·events.csv.gz 확인)"]
    except Exception as e:
        L += ["", "## 자사주 전략 후보", "", f"계산 실패: {type(e).__name__}: {e}"]
    md = "\n".join(L)
    with open(os.path.join(out_dir, "report3.md"), "w", encoding="utf-8") as f:
        f.write(md)
    log(md)
    return tr, allc, ps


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
        print(f"[ERROR] {type(e).__name__}: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
