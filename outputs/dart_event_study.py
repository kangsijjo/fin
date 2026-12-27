"""
dart_event_study.py — 공시 유형별 주가 반응표 (1단계) [§162]

  python dart_event_study.py            # db/dart_hist(+db/dart) 공시 × macro_data/daily 일봉 → db/dart_study/
  python dart_event_study.py --force    # 무거운 작업 시간 제한(§134) 무시

무엇을 재나 (D = 공시 접수일, i = D 이전·당일 중 마지막 거래일)
  same   : D 당일 등락(종가 i / 종가 i-1)  — 장중 공시는 여기서 이미 반응(DART 목록엔 시각이 없음)
  gap    : 다음 날 시가 갭(시가 i+1 / 종가 i)
  d1·d5·d15 : 종가 i 대비 1·5·15거래일 뒤 종가
  buy15  : **우리 매매 관점** — 다음 날 시가에 사서 15거래일째 종가(종가 i+15 / 시가 i+1)
  모두 '시장 대비'(같은 날 같은 구간 전 종목 중앙값을 뺀 값)로도 계산 → ex_*.
유형: 공시 제목을 정규화([기재정정] 등 꼬리표·'주요사항보고서(…)' 껍데기·공백 제거)한 뒤 규칙으로 분류(CATEGORIES).
      정정 공시는 뺀다(원공시만). 같은 종목·같은 날·같은 유형은 1건으로.
산출 (db/dart_study/)
  by_category.csv  유형별 건수·평균·중앙값·승률(시장 대비>0)·앞뒤 절반 평균(안정성)
  by_name.csv      정규화 제목별(50건 이상)
  events.csv.gz    공시 1건마다 수익률(2·3단계 재료)
  report.md        요약(우리 매수 관점 buy15 기준 좋은/나쁜 유형)
  latest.json      위 요약(대시보드용)
주의: 미래 정보 없음 — 모든 수익률은 공시 '이후' 가격만 쓴다. 다만 장중 공시는 same 에 반응이 섞여, 다음 날 매수(buy15)만이 우리가 실제로 얻는 몫이다.
"""
import glob
import json
import os
import re
import sys
from datetime import datetime

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "db", "dart_study")
DART_DIRS = (os.path.join(HERE, "db", "dart_hist"), os.path.join(HERE, "db", "dart"))
HORIZONS = (1, 5, 15)
MIN_NAME_N = 50

# (유형, 제목에 들어 있으면 해당하는 문구들) — 위에서부터 먼저 맞는 것
CATEGORIES = [
    ("결정 철회", ["철회"]),                      # [§165] '기타주요경영사항(제3자배정유상증자결정철회)' 가 유상증자로 잡히던 것
    ("유무상증자", ["유무상증자결정"]),
    ("무상증자", ["무상증자결정"]),
    ("유상증자", ["유상증자결정"]),
    ("전환사채 발행", ["전환사채권발행결정"]),
    ("신주인수권부사채 발행", ["신주인수권부사채권발행결정"]),
    ("교환사채 발행", ["교환사채권발행결정"]),
    ("전환청구권 행사", ["전환청구권행사", "신주인수권행사", "교환청구권행사"]),
    ("추가상장", ["추가상장"]),
    ("감자", ["감자결정"]),
    ("자사주 소각", ["주식소각결정"]),
    ("자사주 취득", ["자기주식취득결정", "자기주식취득신탁계약체결결정"]),
    ("자사주 처분", ["자기주식처분결정", "자기주식취득신탁계약해지결정"]),
    ("공급계약 해지", ["공급계약해지"]),
    ("공급계약 체결", ["공급계약체결"]),
    ("잠정실적", ["(잠정)실적", "잠정실적"]),
    ("손익구조 변동", ["손익구조30%", "손익구조15%", "매출액또는손익구조"]),
    ("최대주주 변경", ["최대주주변경"]),
    ("횡령·배임", ["횡령·배임", "횡령ㆍ배임", "횡령배임"]),
    ("소송", ["소송등의"]),
    ("매매거래정지", ["매매거래정지"]),
    ("상장폐지·관리", ["상장폐지", "상장적격성", "관리종목", "기업심사위원회"]),
    ("불성실공시", ["불성실공시법인"]),
    ("투자주의·경고·위험", ["투자주의", "투자경고", "투자위험", "단기과열"]),
    ("조회공시·해명", ["조회공시", "현저한시황변동", "풍문또는보도"]),
    ("타법인주식 취득", ["타법인주식및출자증권취득결정"]),
    ("타법인주식 처분", ["타법인주식및출자증권처분결정"]),
    ("유형자산 취득", ["유형자산취득결정"]),
    ("유형자산 처분", ["유형자산처분결정"]),
    ("신규시설투자", ["신규시설투자"]),
    ("합병·분할", ["회사합병결정", "회사분할결정", "회사분할합병결정", "주식교환·이전결정", "주식교환ㆍ이전결정"]),
    ("영업양수도", ["영업양수결정", "영업양도결정"]),
    ("주식분할·병합", ["주식분할결정", "주식병합결정"]),
    ("현금배당", ["현금·현물배당결정", "현금ㆍ현물배당결정", "현금배당결정"]),
    ("투자판단 주요경영사항", ["투자판단관련주요경영사항"]),
    ("특허", ["특허권취득"]),
    ("증권신고서·투자설명서", ["증권신고서", "투자설명서"]),
    ("5% 대량보유 보고", ["주식등의대량보유상황보고서"]),
    ("임원·주요주주 지분 변동", ["임원ㆍ주요주주특정증권등소유상황보고서", "임원·주요주주특정증권등소유상황보고서"]),
    ("정기보고서", ["분기보고서", "반기보고서", "사업보고서"]),
    ("주주총회", ["주주총회소집", "주주총회결과"]),
    ("기업설명회(IR)", ["기업설명회"]),
]


def normalize(name):
    """→ (정규화 제목, 정정 여부, 자회사 공시 여부)."""
    s = str(name or "")
    tags = re.findall(r"\[([^\]]*)\]", s)
    corr = any(("정정" in t) or ("추가" in t) or ("발행조건확정" in t) for t in tags)
    s = re.sub(r"\[[^\]]*\]", "", s)
    sub = "자회사" in s or "종속회사" in s
    s = re.sub(r"\((자회사|종속회사)의\s*주요경영사항\)", "", s)
    s = re.sub(r"\(자율공시\)", "", s)
    s = re.sub(r"\s+", "", s)
    m = re.match(r"^주요사항보고서\((.*)\)$", s)
    if m:
        s = m.group(1)
    return s, corr, sub


def categorize(norm):
    for cat, keys in CATEGORIES:
        if any(k.replace(" ", "") in norm for k in keys):
            return cat
    return "기타"


def load_disclosures(dirs=DART_DIRS):
    seen, frames = set(), []
    for d in dirs:
        for p in sorted(glob.glob(os.path.join(d, "*", "*.csv"))):
            try:
                df = pd.read_csv(p, dtype=str, encoding="utf-8-sig").fillna("")
            except Exception:
                continue
            if df.empty or "rcept_no" not in df:
                continue
            df = df[~df["rcept_no"].isin(seen)]
            seen.update(df["rcept_no"])
            frames.append(df)
    if not frames:
        return pd.DataFrame(columns=["code", "date", "report_nm", "rcept_no", "corp_cls", "corp_code"])
    df = pd.concat(frames, ignore_index=True)
    df = df[df.get("corp_cls", "").isin(["Y", "K"]) & (df["stock_code"].str.len() == 6)]
    df = df.rename(columns={"stock_code": "code", "rcept_dt": "date"})
    if "corp_code" not in df:
        df["corp_code"] = ""
    return df[["code", "date", "report_nm", "rcept_no", "corp_cls", "corp_code"]].reset_index(drop=True)


def build_events(disc):
    norm = disc["report_nm"].map(normalize)
    disc = disc.assign(norm=[n[0] for n in norm], corr=[n[1] for n in norm], sub=[n[2] for n in norm])
    disc = disc[~disc["corr"]]
    cat = disc["norm"].map(categorize)
    # [§165] 자회사 공시(모회사가 대신 낸 '…(자회사의 주요경영사항)')는 따로 센다 — 1차에선 유상증자 4,581건 중 1,558건이 자회사 증자였다
    cat = np.where(disc["sub"] & (cat != "기타"), cat + " (자회사)", cat)
    disc = disc.assign(category=cat)
    return disc.drop_duplicates(["code", "date", "category", "norm"]).reset_index(drop=True)


def forward_returns(px):
    """px: DataFrame[code,date,open,close] → (dates, codes, ret dict of 2D arrays, bench dict of 1D arrays)."""
    close = px.pivot_table(index="date", columns="code", values="close", aggfunc="last").sort_index()
    opn = px.pivot_table(index="date", columns="code", values="open", aggfunc="last").reindex(close.index)
    C, O = close.to_numpy(dtype=np.float32), opn.to_numpy(dtype=np.float32)
    C[C <= 0], O[O <= 0] = np.nan, np.nan
    T = len(C)

    def shift(a, k):
        out = np.full_like(a, np.nan)
        if k > 0 and k < T:
            out[:-k] = a[k:]
        elif k < 0 and -k < T:
            out[-k:] = a[:k]
        return out
    with np.errstate(invalid="ignore", divide="ignore"):
        R = {"same": C / shift(C, -1) - 1, "gap": shift(O, 1) / C - 1}
        for h in HORIZONS:
            R[f"d{h}"] = shift(C, h) / C - 1
        R["buy15"] = shift(C, 15) / shift(O, 1) - 1
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        bench = {k: np.nanmedian(np.where(np.isfinite(v), v, np.nan), axis=1) for k, v in R.items()}
    return list(close.index), list(close.columns), R, bench


def attach_returns(ev, px):
    dates, codes, R, bench = forward_returns(px)
    di = np.array(dates)
    ci = {c: j for j, c in enumerate(codes)}
    pos = np.searchsorted(di, ev["date"].to_numpy(), side="right") - 1      # D 이전·당일 마지막 거래일
    col = ev["code"].map(ci)
    ok = (pos >= 0) & col.notna().to_numpy()
    ev = ev[ok].copy()
    pos, col = pos[ok], col[ok].astype(int).to_numpy()
    is_td = di[pos] == ev["date"].to_numpy()
    # [§163] 일봉은 수정주가가 아닌 원시 가격 — 무상증자·분할·병합·감자 권리락이 창 안에 끼면 가짜 급락/급등이 된다
    #   (1차 결과 무상증자 buy15 -33%, 승률 12%). 전략 백테스트와 같은 감지(KRX 등락률 vs 원시 종가 괴리)로 그 공시는 비운다.
    ca_base, ca_win = _ca_flags(px, di, pos, ev["code"].to_numpy())
    for k, a in R.items():
        v = a[pos, col]
        if k == "same":
            v = np.where(is_td & ~ca_base, v, np.nan)
        else:
            v = np.where(ca_win, np.nan, v)
        ev[k] = v
        ev["ex_" + k] = v - bench[k][pos]
    ev["base_date"] = di[pos]
    ev["ca_window"] = ca_win
    return ev.reset_index(drop=True)


def _ca_flags(px, di, pos, codes, horizon=15):
    """→ (기준일 당일 기업행위, 기준일 다음날~+horizon 사이 기업행위) bool 배열. change_pct 가 없으면 전부 False."""
    n = len(pos)
    if "change_pct" not in px.columns:
        return np.zeros(n, bool), np.zeros(n, bool)
    from bisect import bisect_left, bisect_right
    from strategies._swing_base import find_corporate_action_dates
    ca = find_corporate_action_dates(px[["code", "date", "close", "change_pct"]])
    end = di[np.minimum(pos + horizon, len(di) - 1)]
    base = di[pos]
    fb, fw = np.zeros(n, bool), np.zeros(n, bool)
    for j in range(n):
        lst = ca.get(str(codes[j]))
        if not lst:
            continue
        b = base[j]
        k = bisect_left(lst, b)
        fb[j] = k < len(lst) and lst[k] == b
        fw[j] = bisect_right(lst, end[j]) > bisect_right(lst, b)
    return fb, fw


def _summ(g):
    out = {"n": len(g)}
    for k in ["same", "gap", "d1", "d5", "d15", "buy15"]:
        x = g["ex_" + k].clip(-1, 1).dropna()
        out[f"ex_{k}_mean"] = round(x.mean() * 100, 2) if len(x) else np.nan
        out[f"ex_{k}_med"] = round(x.median() * 100, 2) if len(x) else np.nan
    x = g["ex_buy15"].dropna()
    out["win_buy15"] = round((x > 0).mean() * 100, 1) if len(x) else np.nan
    if len(x) >= 10:
        mid = g["base_date"].sort_values().iloc[len(g) // 2]
        a = g.loc[g["base_date"] < mid, "ex_buy15"].clip(-1, 1).dropna()
        b = g.loc[g["base_date"] >= mid, "ex_buy15"].clip(-1, 1).dropna()
        out["buy15_1st_half"] = round(a.mean() * 100, 2) if len(a) else np.nan
        out["buy15_2nd_half"] = round(b.mean() * 100, 2) if len(b) else np.nan
        sd = x.clip(-1, 1).std()
        out["t_buy15"] = round(x.clip(-1, 1).mean() / (sd / np.sqrt(len(x))), 2) if sd and sd > 0 else np.nan
    return pd.Series(out)


_SUM_COLS = ["base_date"] + ["ex_" + k for k in ("same", "gap", "d1", "d5", "d15", "buy15")]


def _group(df, key):
    if df.empty:
        return pd.DataFrame(columns=["n", "ex_buy15_mean"]).rename_axis(key)
    rows = {k: _summ(g[_SUM_COLS]) for k, g in df.groupby(key)}
    return pd.DataFrame(rows).T.rename_axis(key).sort_values("ex_buy15_mean")


def summarize(ev):
    by_cat = _group(ev, "category")
    vc = ev["norm"].value_counts()
    big = vc[vc >= MIN_NAME_N].index
    by_name = _group(ev[ev["norm"].isin(big)], "norm")
    return by_cat, by_name


def report_md(by_cat, ev):
    rel = by_cat[(by_cat["n"] >= 30)].copy()
    lines = [f"# 공시 유형별 주가 반응 (시장 대비, %) — {datetime.now():%Y-%m-%d %H:%M}",
             f"공시 {len(ev):,}건 · 기간 {ev['base_date'].min()}~{ev['base_date'].max()} · 유형 {len(by_cat)}개(30건 이상 {len(rel)}개)",
             f"기업행위(무상증자·분할·병합·감자 권리락)가 15일 창에 낀 {int(ev.get('ca_window', pd.Series(dtype=bool)).sum()):,}건은 수익률에서 제외(원시 가격 왜곡).",
             "", "buy15 = 다음 날 시가 매수 → 15거래일째 종가 (우리 매매 방식). t 는 평균이 0과 다른 정도(|t|≥2 면 우연 가능성 낮음).",
             "주의: 수익률 분포가 오른쪽으로 치우쳐 '시장 대비 평균'은 아무 공시나 +1% 안팎으로 나온다 → **중앙값·승률**과 '기타' 줄을 기준선으로 비교.", ""]
    cols = ["n", "ex_same_mean", "ex_gap_mean", "ex_d5_mean", "ex_buy15_mean", "ex_buy15_med", "win_buy15",
            "buy15_1st_half", "buy15_2nd_half", "t_buy15"]
    head = "| 유형 | 건수 | 당일 | 다음날 갭 | 5일 | buy15 평균 | buy15 중앙 | 승률 | 앞절반 | 뒤절반 | t |"
    for title, part in (("## 피해야 할 쪽 (buy15 평균 낮은 순)", rel.head(12)),
                        ("## 좋은 쪽 (buy15 평균 높은 순)", rel.tail(12).iloc[::-1])):
        lines += [title, "", head, "|" + "---|" * 11]
        for cat, r in part.iterrows():
            vals = [f"{int(r['n']):,}"] + [("" if pd.isna(r.get(c)) else f"{r.get(c)}") for c in cols[1:]]
            lines.append(f"| {cat} | " + " | ".join(vals) + " |")
        lines.append("")
    return "\n".join(lines)


def run(px=None, disc=None, out_dir=None, log=print):
    out_dir = out_dir or OUT_DIR
    if disc is None:
        disc = load_disclosures()
    log(f"[study] 공시(유가·코스닥) {len(disc):,}건")
    ev = build_events(disc)
    if px is None:
        from strategies.daily_loader import load_macro_daily
        px = load_macro_daily()[["code", "date", "open", "close", "change_pct", "market_cap"]]
    px = px.assign(code=px["code"].astype(str).str.zfill(6), date=px["date"].astype(str))
    ev = attach_returns(ev, px)
    log(f"[study] 가격 붙은 공시 {len(ev):,}건 · 유형 {ev['category'].nunique()}개")
    by_cat, by_name = summarize(ev)
    os.makedirs(out_dir, exist_ok=True)
    by_cat.to_csv(os.path.join(out_dir, "by_category.csv"), encoding="utf-8-sig")
    by_name.to_csv(os.path.join(out_dir, "by_name.csv"), encoding="utf-8-sig")
    ev.to_csv(os.path.join(out_dir, "events.csv.gz"), index=False, encoding="utf-8-sig", compression="gzip")
    md = report_md(by_cat, ev)
    with open(os.path.join(out_dir, "report.md"), "w", encoding="utf-8") as f:
        f.write(md)
    with open(os.path.join(out_dir, "latest.json"), "w", encoding="utf-8") as f:
        json.dump({"made": datetime.now().strftime("%Y-%m-%d %H:%M"), "n_events": int(len(ev)),
                   "span": [str(ev["base_date"].min()), str(ev["base_date"].max())] if len(ev) else None,
                   "by_category": json.loads(by_cat.reset_index().to_json(orient="records", force_ascii=False))},
                  f, ensure_ascii=False)
    log(md)
    return by_cat, by_name, ev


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
