"""
fin_trade_check.py — 재무가 나쁜 종목을 샀던 매매는 실제로 더 나빴나 (과거 시점 기준 검증) [§171]

  python fin_trade_check.py            # → db/dart_study/report5.md, fin_check_*.csv
  python fin_trade_check.py --force    # 무거운 작업 시간 제한(§134) 무시

과거 시점(point-in-time): 매매마다 '신호일까지 접수된 보고서' 중 가장 최근 것만 쓴다(접수일 = rcept_no 앞 8자리).
  → 신호일 이후에 나온 실적은 절대 쓰지 않는다. 마지막 보고서가 15개월보다 오래됐으면 '재무 없음'으로 본다.
재무(db/dart_fin, DART 주요계정 — 연결 있으면 연결, 없으면 별도):
  최근 4분기(TTM) 영업이익·순이익 = 직전 사업연도 + 올해 누적 - 작년 같은 기간 누적(사업보고서면 그 연도 값)
  최근 두 사업연도 영업이익(2년 연속 적자), 자본총계·자본금(자본잠식), 부채총계(부채비율),
  신호일 시가총액(일봉)으로 PER(= 시총 ÷ TTM 순이익, 적자면 '적자')·PBR(= 시총 ÷ 자본총계).
비교: 그룹별 매매 수·평균·중앙값·승률 — 전 전략, 본계좌 전략, 본계좌 전략 하나하나. '★ 부실 묶음'을 빼면 평균이 어떻게 되나.
  부실 묶음 = TTM 영업적자이면서 TTM 순손실 · 2년 연속 영업적자 · 자본잠식(자본총계 < 자본금) 중 하나라도.
"""
import glob
import os
import sys
from datetime import datetime

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
FIN_DIR = os.path.join(HERE, "db", "dart_fin")
OUT_DIR = os.path.join(HERE, "db", "dart_study")
Q = {"11013": 1, "11012": 2, "11014": 3, "11011": 4}
STALE_DAYS = 456          # 15개월
# [§182] DART 주요계정(fnlttMultiAcnt)의 이름은 '당기순이익(손실)'·'영업이익(손실)' — 종전엔 '당기순이익'만 찾아 순이익이 전부 비었다
#   (TTM순손실·영업적자+순손실·PER·흑자 칸 0건). → 이름이 '핵심 이름으로 시작'하면 받는다(뒤에 붙는 (손실)·(순손실) 등 변형에 강함).
#   앞 2~3글자만으로 찾지 않는 이유: '영업'은 영업비용, '자본'은 자본총계·자본금, '매출'은 매출원가까지 잡는다(2024 자료로 확인).
ACC = {"rev": ("매출액",), "op": ("영업이익",), "ni": ("당기순이익",), "asset": ("자산총계",),
       "liab": ("부채총계",), "equity": ("자본총계",), "capital": ("자본금",)}
IS_KEYS = ("rev", "op", "ni")


def _num(s):
    return pd.to_numeric(s.astype(str).str.replace(",", "").str.strip().replace({"-": "", "": None, "nan": None}),
                         errors="coerce")


def load_fin(fin_dir=FIN_DIR):
    """→ 보고서 1건 1행: code, corp_code, year, q, filed, rev/op/ni(누적), asset/liab/equity/capital."""
    frames = []
    for p in sorted(glob.glob(os.path.join(fin_dir, "*_*.csv"))):
        try:
            frames.append(pd.read_csv(p, dtype=str, encoding="utf-8-sig").fillna(""))
        except Exception:
            continue
    if not frames:
        return pd.DataFrame()
    d = pd.concat(frames, ignore_index=True)
    d = d[d["reprt_code"].isin(Q)]
    acc = d["account_nm"].str.replace(r"\s+", "", regex=True)
    d["key"] = None
    for k, names in ACC.items():
        d.loc[acc.str.startswith(tuple(n.replace(" ", "") for n in names)), "key"] = k
    d = d[d["key"].notna()]
    # 손익은 누적: 사업보고서=당기, 분기·반기=누적(thstrm_add_amount)이 있으면 그것
    cum = _num(d.get("thstrm_add_amount", pd.Series("", index=d.index)))
    cur = _num(d["thstrm_amount"])
    is_q = d["reprt_code"] != "11011"
    d["val"] = np.where(d["key"].isin(IS_KEYS) & is_q & cum.notna(), cum, cur)
    # 연결 우선
    d["_cfs"] = (d.get("fs_div", "") == "CFS").astype(int)
    d = d.sort_values("_cfs").drop_duplicates(["corp_code", "bsns_year", "reprt_code", "key"], keep="last")
    w = d.pivot_table(index=["corp_code", "stock_code", "bsns_year", "reprt_code"], columns="key", values="val",
                      aggfunc="last").reset_index()
    filed = d.groupby(["corp_code", "bsns_year", "reprt_code"])["rcept_no"].max().str[:8].rename("filed").reset_index()
    w = w.merge(filed, on=["corp_code", "bsns_year", "reprt_code"], how="left")
    w["code"] = w["stock_code"].astype(str).str.zfill(6)
    w["year"] = w["bsns_year"].astype(int)
    w["q"] = w["reprt_code"].map(Q)
    for k in ACC:
        if k not in w:
            w[k] = np.nan
    return w[["code", "corp_code", "year", "q", "filed"] + list(ACC)].dropna(subset=["filed"])


def point_in_time(fin):
    """보고서마다 '그 보고서가 접수된 시점에 알 수 있던' 지표 → code, filed, ttm_op, ttm_ni, op_last2(2년 연속 적자), equity, capital, liab."""
    out = []
    for code, g in fin.sort_values(["filed", "year", "q"]).groupby("code"):
        known = {}                                     # (year, q) → row (접수 순서대로 알게 된 것)
        for r in g.itertuples(index=False):
            known[(r.year, r.q)] = r
            ann = lambda y: known.get((y, 4))         # noqa: E731
            if r.q == 4:
                ttm_op, ttm_ni = r.op, r.ni
                a1, a2 = ann(r.year), ann(r.year - 1)
            else:
                prev_a, prev_c = ann(r.year - 1), known.get((r.year - 1, r.q))
                ok = prev_a is not None and prev_c is not None
                ttm_op = (prev_a.op + r.op - prev_c.op) if ok else np.nan
                ttm_ni = (prev_a.ni + r.ni - prev_c.ni) if ok else np.nan
                a1, a2 = ann(r.year - 1), ann(r.year - 2)
            loss2 = (a1 is not None and a2 is not None and pd.notna(a1.op) and pd.notna(a2.op) and a1.op < 0 and a2.op < 0)
            out.append({"code": code, "filed": r.filed, "ttm_op": ttm_op, "ttm_ni": ttm_ni, "op_loss_2y": bool(loss2),
                        "equity": r.equity, "capital": r.capital, "liab": r.liab, "rev": r.rev})
    return pd.DataFrame(out)


def attach(trades, pit, mcap=None):
    """매매(code, sig_date) ← 신호일까지 접수된 가장 최근 지표(merge_asof). 15개월보다 묵었으면 비움."""
    t = trades.copy()
    t["_d"] = pd.to_datetime(t["sig_date"].astype(str), format="%Y%m%d", errors="coerce")
    p = pit.copy()
    p["_d"] = pd.to_datetime(p["filed"].astype(str), format="%Y%m%d", errors="coerce")
    t = t.dropna(subset=["_d"]).sort_values("_d")
    p = p.dropna(subset=["_d"]).sort_values("_d")
    m = pd.merge_asof(t, p.rename(columns={"_d": "_fd"}).assign(_d=p["_d"]), on="_d", by="code", direction="backward")
    stale = (m["_d"] - m["_fd"]).dt.days > STALE_DAYS
    cols = ["ttm_op", "ttm_ni", "equity", "capital", "liab", "rev"]
    m.loc[stale, cols] = np.nan
    m.loc[stale, "op_loss_2y"] = False
    m["op_loss_2y"] = m["op_loss_2y"].fillna(False).astype(bool)
    if mcap is not None:
        m = m.merge(mcap.rename(columns={"date": "sig_date"}), on=["code", "sig_date"], how="left")
    return m.drop(columns=["_fd"])


def label(m):
    """그룹 표지들."""
    has = m["equity"].notna() | m["ttm_op"].notna()
    eq, cap = m["equity"], m["capital"]
    mc = m.get("market_cap", pd.Series(np.nan, index=m.index))
    m["g_재무없음"] = ~has
    m["g_TTM영업적자"] = m["ttm_op"] < 0
    m["g_TTM순손실"] = m["ttm_ni"] < 0
    m["g_영업적자+순손실"] = (m["ttm_op"] < 0) & (m["ttm_ni"] < 0)
    m["g_2년연속영업적자"] = m["op_loss_2y"]
    m["g_자본잠식(부분)"] = (eq > 0) & (cap > 0) & (eq < cap)
    m["g_자본잠식(완전)"] = eq <= 0
    dr = m["liab"] / eq.where(eq > 0) * 100
    m["g_부채비율200%↑"] = dr > 200
    m["g_부채비율400%↑"] = dr > 400
    pbr = mc / eq.where(eq > 0)
    per = mc / m["ttm_ni"].where(m["ttm_ni"] > 0)
    for lo, hi, nm in ((0, 0.5, "PBR<0.5"), (0.5, 1, "PBR0.5~1"), (1, 2, "PBR1~2"), (2, 5, "PBR2~5"), (5, 1e9, "PBR5↑")):
        m["g_" + nm] = (pbr >= lo) & (pbr < hi)
    for lo, hi, nm in ((0, 5, "PER<5"), (5, 10, "PER5~10"), (10, 20, "PER10~20"), (20, 50, "PER20~50"), (50, 1e12, "PER50↑")):
        m["g_" + nm] = (per >= lo) & (per < hi)
    m["g_★부실묶음"] = m["g_영업적자+순손실"] | m["g_2년연속영업적자"] | m["g_자본잠식(부분)"] | m["g_자본잠식(완전)"]
    if "_listed" in m:     # [§184] 재무 없음이 '갓 상장'(첫 보고서 전) 때문인지 — 일봉 첫 날을 상장일로 근사
        sd = pd.to_datetime(m["sig_date"].astype(str), format="%Y%m%d", errors="coerce")
        new = ((sd - m["_listed"]).dt.days < 365) & m["_listed"].notna()
        m["g_재무없음·상장1년안"] = m["g_재무없음"] & new
        m["g_재무없음·상장1년넘음"] = m["g_재무없음"] & ~new
    m["g_흑자(TTM 영업·순이익 모두+)"] = (m["ttm_op"] > 0) & (m["ttm_ni"] > 0)
    return m


def _st(x):
    x = x.dropna()
    if not len(x):
        return {"n": 0, "mean": np.nan, "med": np.nan, "win": np.nan}
    return {"n": int(len(x)), "mean": round(float(x.mean()), 2), "med": round(float(x.median()), 2),
            "win": round(float((x > 0).mean() * 100), 1)}


def table(m):
    allst = _st(m["net_pct"])
    rows = [{"그룹": "(전체)", **allst}]
    for c in [c for c in m.columns if c.startswith("g_")]:
        s = _st(m.loc[m[c], "net_pct"])
        rows.append({"그룹": c[2:], **s, "d_mean": round(s["mean"] - allst["mean"], 2) if s["n"] else np.nan,
                     "d_win": round(s["win"] - allst["win"], 1) if s["n"] else np.nan})
    bad = m["g_★부실묶음"]
    keep = _st(m.loc[~bad, "net_pct"])
    rows.append({"그룹": "부실 묶음을 빼면", **keep, "d_mean": round(keep["mean"] - allst["mean"], 2),
                 "d_win": round(keep["win"] - allst["win"], 1)})
    return pd.DataFrame(rows)


ROBUST_FLAGS = ("★부실묶음", "영업적자+순손실", "2년연속영업적자", "자본잠식(부분)", "자본잠식(완전)", "TTM영업적자", "부채비율400%↑", "PBR<0.5",
                # [§184] 12-30 결과에서 본계좌 전략에 커 보인 것 — 점검 추가
                "재무없음", "재무없음·상장1년안", "재무없음·상장1년넘음", "PBR0.5~1", "PER<5", "PER5~10",
                "흑자(TTM 영업·순이익 모두+)",
                # 비싼 쪽도(rsi_vol PBR5↑ −1.70 · PER50↑ −1.33 이 커 보임) — 거르기 후보인지
                "PBR2~5", "PBR5↑", "PER50↑")
SPLIT_YEAR = "2023"       # 앞(2018~2022)에서 보고 뒤(2023~)에서 확인


def robust(m, flag):
    """[§172] 우연·소형주 효과를 걸러 보는 점검: 앞/뒤 기간 차이, 시총 5분위 안에서의 차이, 연도별로 나빴던 해 수.
    차이 = (그 그룹 평균) - (그 그룹이 아닌 매매 평균), %p."""
    g = m["g_" + flag]
    y = m["sig_date"].astype(str).str[:4]
    out = {"그룹": flag, "n": int(g.sum())}
    if "code" in m:            # [§184] 겹치는 (종목·신호일)을 1건으로 — 여러 전략이 같은 신호를 사면 n 이 부푼다
        out["n_고유"] = int(m.loc[g, ["code", "sig_date"]].drop_duplicates().shape[0])
    for nm, sel in (("전체", slice(None)), ("앞(~2022)", y < SPLIT_YEAR), ("뒤(2023~)", y >= SPLIT_YEAR)):
        a, b = m.loc[sel][g[sel]]["net_pct"], m.loc[sel][~g[sel]]["net_pct"]
        out[f"차이_{nm}"] = round(float(a.mean() - b.mean()), 2) if len(a) >= 30 and len(b) else np.nan
    if "market_cap" in m and m["market_cap"].notna().sum() > 100:
        q = pd.qcut(m["market_cap"].rank(method="first"), 5, labels=False)
        diffs, ws = [], []
        for k in range(5):
            s_ = q == k
            a, b = m.loc[s_ & g, "net_pct"], m.loc[s_ & ~g, "net_pct"]
            if len(a) >= 30 and len(b) >= 30:
                diffs.append(a.mean() - b.mean())
                ws.append(len(a))
        out["차이_시총구간안"] = round(float(np.average(diffs, weights=ws)), 2) if diffs else np.nan
    yrs = [(yy, m.loc[(y == yy) & g, "net_pct"], m.loc[(y == yy) & ~g, "net_pct"]) for yy in sorted(y.unique())]
    yrs = [(yy, a, b) for yy, a, b in yrs if len(a) >= 30 and len(b) >= 30]
    out["나빴던해"] = f"{sum(1 for _, a, b in yrs if a.mean() < b.mean())}/{len(yrs)}"
    return out


def _md(df, cols):
    L = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for _, r in df.iterrows():
        L.append("| " + " | ".join("" if pd.isna(r.get(c)) else str(r.get(c)) for c in cols) + " |")
    return L


def run(trades=None, fin=None, mcap=None, real=None, out_dir=None, log=print):
    import dart_trade_check as TC
    out_dir = out_dir or OUT_DIR
    os.makedirs(out_dir, exist_ok=True)
    fin = load_fin() if fin is None else fin
    if fin.empty:
        raise RuntimeError("db/dart_fin 에 재무가 없음 — dart_fin_backfill.py 를 먼저 돌리세요")
    pit = point_in_time(fin)
    trades = TC.load_trades() if trades is None else trades
    if mcap is None:
        from strategies.daily_loader import load_macro_daily
        px = load_macro_daily()[["code", "date", "market_cap"]]
        mcap = px.assign(code=px["code"].astype(str).str.zfill(6), date=px["date"].astype(str))
    real = TC.real_engines() if real is None else real
    log(f"[fin] 보고서 {len(fin):,}건 · 시점 지표 {len(pit):,}건 · 매매 {len(trades):,}건")
    m = attach(trades, pit, mcap)
    try:                       # [§184] 상장일 근사 = 일봉 첫 날(자료 시작 30일 안에 처음 나온 종목은 '모름')
        fd = mcap.groupby("code")["date"].min()
        d0 = pd.to_datetime(fd, format="%Y%m%d", errors="coerce")
        d0 = d0.where(d0 > d0.min() + pd.Timedelta(days=30))
        m["_listed"] = m["code"].map(d0)
    except Exception:
        pass
    m = label(m)
    cols = ["그룹", "n", "mean", "med", "win", "d_mean", "d_win"]
    L = [f"# 재무가 나쁜 종목을 산 매매 — 과거 시점 기준 검증 — {datetime.now():%Y-%m-%d %H:%M}", "",
         "매매 = 엔진 백테스트(비용 뺀 net_pct %). 재무 = 신호일까지 접수된 가장 최근 보고서(미래 실적 안 씀, 15개월 넘게 묵으면 '재무 없음').",
         "d_* = 그 묶음(전략 전체) 평균과의 차이. ★부실 묶음 = (TTM 영업적자 & 순손실) | 2년 연속 영업적자 | 자본잠식.", ""]
    parts = [("전 전략", m)]
    if real:
        parts.append((f"본계좌 전략 전체 ({', '.join(sorted(real))})", m[m["strategy"].isin(real)]))
        for e in sorted(real):
            parts.append((f"본계좌 — {e}", m[m["strategy"] == e]))
    for title, g in parts:
        if not len(g):
            continue
        t = table(g)
        t.to_csv(os.path.join(out_dir, f"fin_check_{title.split(' ')[0].replace('—', '')}_{len(g)}.csv"), index=False, encoding="utf-8-sig")
        L += [f"## {title} — 매매 {len(g):,}건", ""] + _md(t, cols) + [""]
        rb = pd.DataFrame([robust(g, f) for f in ROBUST_FLAGS if ("g_" + f) in g])
        if len(rb):
            L += [f"### 점검 — 우연·소형주 효과가 아닌가 ({title})",
                  "차이 = 그 그룹 평균 − 나머지 평균(%p). 앞에서 나쁘고 뒤에서도 나쁘며, 시총 구간 안에서도 나쁘고, 대부분의 해에 나빴다면 진짜 효과.", ""]
            L += _md(rb, list(rb.columns)) + [""]
    md = "\n".join(L)
    with open(os.path.join(out_dir, "report5.md"), "w", encoding="utf-8") as f:
        f.write(md)
    log(md)
    return m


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
