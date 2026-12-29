"""
buyback_signal.py — 자사주 취득 전략 가상매매(종이 장부) [§170]  · 주문 없음

  python buyback_signal.py           # 최근 공시 확인 → 신호 저장 → 장부 다시 계산 → 새 신호·청산 알림
  python buyback_signal.py book      # 장부만 다시 계산(공시 조회 없음)

규칙(§168 백테스트 기본안 그대로)
  자사주 취득결정(장내 직접) 또는 자사주 취득 신탁계약 체결 — 원공시(정정 제외)·자회사 공시 제외,
  금액(취득예정금액·계약금액) ÷ 신호일 시가총액 ≥ 1.8%. 신호일 = 접수일 이후 첫 거래일(접수일이 거래일이면 그날).
  신호 다음 거래일 시가 가상매수 → 매수일부터 15거래일째 종가 가상매도. 칸 5개, 칸마다 그날 평가금액 ÷ 5, 같은 날 넘치면 규모 큰 순.
백테스트와 다른 점: 금액·방식은 **공시 당일 받은 원공시 값**(정정 전)이라 미래 정보가 없다.

흐름(평일 18:31 run_kis_signal.bat 의 마지막 — DART 접수는 18시 전후에 끝남)
  1) DART 공시 목록(주요사항보고, 유가·코스닥)을 '마지막 확인일 - 5일 ~ 오늘'로 받아 자사주 원공시를 고른다.
  2) 회사별 상세 API(그날 하루)로 금액·취득방법 → 신호일 시가총액(일봉) 대비 규모 → db/buyback/signals.csv(조건 미달도 사유와 함께 기록).
     신호일 일봉이 아직 없으면(주말 공시 등) 다음 실행 때 다시 본다.
  3) 시작일(START) 이후 통과 신호로 장부를 처음부터 다시 계산 → db/buyback/book.json(보유·청산·내일 매수 예정·칸 없어 못 산 것·평가금액).
  4) 새 통과 신호·오늘 청산을 텔레그램으로 한 번씩.
"""
import csv
import json
import os
import sys
import time
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "db", "buyback")
SIG_CSV = os.path.join(OUT_DIR, "signals.csv")
BOOK_JSON = os.path.join(OUT_DIR, "book.json")
STATE_JSON = os.path.join(OUT_DIR, "state.json")
DART_BASE = "https://opendart.fss.or.kr/api"
START = "20261228"          # 가상 장부 시작(이날 이후 신호일만)
CAPITAL = 10_000_000        # 가상 원금(표시용)
GAP = 0.12
SIG_FIELDS = ["rcept_no", "disc_date", "signal_date", "code", "name", "corp_code", "kind", "method", "amount",
              "market_cap", "size_pct", "ok", "why", "title", "found_at"]


def _key():
    try:
        import config  # noqa: F401
    except Exception:
        pass
    k = os.getenv("DART_API_KEY", "").strip()
    if not k:
        raise RuntimeError(".env 에 DART_API_KEY 없음")
    return k


def _get_json(get, url, params, sleep=time.sleep):
    for attempt in range(3):
        sleep(GAP)
        try:
            return get(url, params=params, timeout=20).json()
        except Exception:
            if attempt == 2:
                raise
            sleep(2 * (attempt + 1))


def fetch_list(get, key, bgn, end, sleep=time.sleep):
    """주요사항보고(pblntf_ty=B) · 유가(Y)·코스닥(K) 공시 목록 전부."""
    out = []
    for cls in ("Y", "K"):
        page = 1
        while True:
            j = _get_json(get, f"{DART_BASE}/list.json", {"crtfc_key": key, "bgn_de": bgn, "end_de": end, "corp_cls": cls,
                                                           "pblntf_ty": "B", "page_no": page, "page_count": 100}, sleep)
            st = str(j.get("status", ""))
            if st == "013":
                break
            if st != "000":
                raise RuntimeError(f"DART list status={st} {j.get('message')}")
            out += j.get("list") or []
            if page >= int(j.get("total_page") or 1):
                break
            page += 1
    return out


def pick_buybacks(rows):
    """→ [(row, kind)] 자사주 원공시(정정·자회사 제외)."""
    import dart_event_study as DS
    out = []
    for r in rows:
        norm, corr, sub = DS.normalize(r.get("report_nm"))
        if corr or sub or DS.categorize(norm) != "자사주 취득":
            continue
        out.append((r, "자사주 신탁계약" if "신탁" in norm else "자사주 취득"))
    return out


def fetch_detail(get, key, kind, corp_code, day, rcept_no, sleep=time.sleep):
    """그날 회사 상세에서 이 공시(rcept_no) → (금액, 방식) 또는 (None, 사유)."""
    import dart_detail as DD
    api = "tsstkAqTrctrCnsDecsn" if kind == "자사주 신탁계약" else "tsstkAqDecsn"
    j = _get_json(get, f"{DART_BASE}/{api}.json", {"crtfc_key": key, "corp_code": corp_code, "bgn_de": day, "end_de": day}, sleep)
    st = str(j.get("status", ""))
    if st == "013":
        return None, "상세 없음"
    if st != "000":
        return None, f"상세 status={st}"
    lst = [x for x in (j.get("list") or []) if str(x.get("rcept_no")) == str(rcept_no)] or (j.get("list") or [])[:1]
    if not lst:
        return None, "상세 없음"
    x = lst[0]
    if kind == "자사주 신탁계약":
        amt, method = x.get("ctr_prc"), "신탁"
    else:
        amt, method = x.get("aqpln_prc_ostk") or x.get("aqpln_prc"), DD._m_aq(x.get("aq_mth"))
    v = pd.to_numeric(str(amt or "").replace(",", ""), errors="coerce")
    return (float(v) if pd.notna(v) and v > 0 else None), method


def load_signals():
    if not os.path.exists(SIG_CSV):
        return pd.DataFrame(columns=SIG_FIELDS)
    return pd.read_csv(SIG_CSV, dtype=str, encoding="utf-8-sig").fillna("")


def save_signals(df):
    os.makedirs(OUT_DIR, exist_ok=True)
    df = df.drop_duplicates("rcept_no", keep="last").sort_values(["signal_date", "rcept_no"])
    df[SIG_FIELDS].to_csv(SIG_CSV + ".tmp", index=False, encoding="utf-8-sig")
    os.replace(SIG_CSV + ".tmp", SIG_CSV)
    return df


def _state():
    try:
        with open(STATE_JSON, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_state(st):
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(STATE_JSON, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)


def collect(px, names, get=None, key=None, today=None, sleep=time.sleep, log=print):
    """공시 확인 → 신호 기록. → 새로 '통과'한 신호 목록."""
    import buyback_backtest as BB
    if get is None:
        import requests
        get = requests.get
    key = key or _key()
    today = today or date.today()
    st = _state()
    last = st.get("last_checked") or START
    bgn = min(datetime.strptime(last, "%Y%m%d").date() - timedelta(days=5), today)
    bgn = max(bgn, datetime.strptime(START, "%Y%m%d").date() - timedelta(days=7))
    rows = fetch_list(get, key, bgn.strftime("%Y%m%d"), today.strftime("%Y%m%d"), sleep)
    picks = pick_buybacks(rows)
    sig = load_signals()
    done = set(sig.loc[sig["signal_date"] != "", "rcept_no"]) if len(sig) else set()
    dates = sorted(px["date"].astype(str).unique())
    di = np.array(dates)
    cap = px.set_index(["code", "date"])["market_cap"] if "market_cap" in px else pd.Series(dtype=float)
    new_rows, new_ok = [], []
    for r, kind in picks:
        rn = str(r.get("rcept_no"))
        if rn in done:
            continue
        d = str(r.get("rcept_dt"))
        k = int(np.searchsorted(di, d, side="left"))
        code = str(r.get("stock_code") or "").zfill(6)
        base = {"rcept_no": rn, "disc_date": d, "code": code, "name": names.get(code) or r.get("corp_name", ""),
                "corp_code": r.get("corp_code", ""), "kind": kind, "title": r.get("report_nm", ""),
                "found_at": datetime.now().strftime("%Y-%m-%d %H:%M")}
        if k >= len(di):                       # 신호일 일봉이 아직 없음 → 다음 실행 때
            log(f"  [대기] {code} {base['name']} {kind} {d} — 신호일 일봉이 아직 없음")
            continue
        sd = di[k]
        amt, method = fetch_detail(get, key, kind, base["corp_code"], d, rn, sleep)
        mc = cap.get((code, sd), np.nan)
        size = (amt / float(mc) * 100) if (amt and pd.notna(mc) and float(mc) > 0) else np.nan
        why = ""
        if amt is None:
            why = method
        elif method not in ("장내 매수", "신탁"):
            why = f"취득방법 {method}"
        elif not np.isfinite(size):
            why = "시가총액 없음"
        elif size < BB.MIN_PCT:
            why = f"규모 {size:.2f}% < {BB.MIN_PCT}%"
        row = {**base, "signal_date": sd, "method": method if amt is not None else "", "amount": amt or "",
               "market_cap": mc if pd.notna(mc) else "", "size_pct": round(size, 3) if np.isfinite(size) else "",
               "ok": "" if why else "1", "why": why}
        new_rows.append(row)
        if not why and sd >= START:
            new_ok.append(row)
        log(f"  {'[신호]' if not why else '[제외]'} {code} {row['name']} {kind} 공시 {d} → 신호일 {sd}"
            + (f" · 규모 {size:.2f}%" if np.isfinite(size) else "") + (f" — {why}" if why else ""))
    if new_rows:
        save_signals(pd.concat([sig, pd.DataFrame(new_rows).astype(str)], ignore_index=True))
    st["last_checked"] = today.strftime("%Y%m%d")
    _save_state(st)
    log(f"[buyback] 자사주 원공시 {len(picks)}건 확인 · 새 기록 {len(new_rows)}건 · 새 신호 {len(new_ok)}건")
    return new_ok


def build_book(px, sig=None, start=START):
    """시작일 이후 통과 신호로 장부를 처음부터 계산(백테스트와 같은 칸·자금 규칙, 보유 중인 것은 마지막 종가로 평가)."""
    import strategy_engine as E
    import buyback_backtest as BB
    from strategies._swing_base import trade_cost_pct
    sig = load_signals() if sig is None else sig
    ok = sig[(sig["ok"] == "1") & (sig["signal_date"] >= start)].copy()
    dates, col, C, O = BB.price_panel(px)
    T = len(dates)
    di = np.array(dates)
    cost = lambda d: trade_cost_pct(E.DEFAULT_COSTS, d)  # noqa: E731
    items = []
    for r in ok.itertuples(index=False):
        k = int(np.searchsorted(di, r.signal_date))
        items.append({"code": r.code, "name": r.name, "signal_date": r.signal_date, "size_pct": float(r.size_pct or 0),
                      "kind": r.kind, "i_in": k + 1, "i_out": k + BB.HOLD, "j": col.get(r.code)})
    pending = [x for x in items if x["i_in"] >= T]
    by_in = {}
    for x in items:
        if x["i_in"] < T and x["j"] is not None:
            by_in.setdefault(x["i_in"], []).append(x)
    s0 = int(np.searchsorted(di, start))
    cash, pos, closed, full = 1.0, [], [], []
    for t in range(s0, T):
        keep = []
        for p in pos:
            if p["i_out"] == t:
                px_out = C[t, p["j"]] if np.isfinite(C[t, p["j"]]) else p["last"]
                cash += p["units"] * px_out * (1 - cost(di[t]) / 100)
                closed.append({**{k: p[k] for k in ("code", "name", "signal_date", "kind", "size_pct", "entry_date", "entry_px")},
                               "exit_date": di[t], "exit_px": float(px_out),
                               "net_pct": round((px_out / p["entry_px"] - 1) * 100 - cost(di[t]), 2)})
            else:
                keep.append(p)
        pos = keep
        val = cash + sum(p["units"] * p["last"] for p in pos)
        for x in sorted(by_in.get(t, []), key=lambda z: -z["size_pct"]):
            o = O[t, x["j"]]
            if not np.isfinite(o) or any(p["code"] == x["code"] for p in pos):
                continue
            if len(pos) >= BB.SLOTS:
                full.append({k: x[k] for k in ("code", "name", "signal_date", "size_pct")})
                continue
            amt = min(val / BB.SLOTS, cash)
            pos.append({**x, "entry_date": di[t], "entry_px": float(o), "units": amt / o, "last": float(o)})
            cash -= amt
        for p in pos:
            v = C[t, p["j"]]
            if np.isfinite(v):
                p["last"] = float(v)
    eq = cash + sum(p["units"] * p["last"] for p in pos)
    hold = [{**{k: p[k] for k in ("code", "name", "signal_date", "kind", "size_pct", "entry_date", "entry_px")},
             "last": p["last"], "exit_date_plan": di[p["i_out"]] if p["i_out"] < T else f"매수 후 {BB.HOLD}거래일째",
             "pnl_pct": round((p["last"] / p["entry_px"] - 1) * 100, 2)} for p in pos]
    return {"made": datetime.now().strftime("%Y-%m-%d %H:%M"), "start": start, "last_date": di[-1] if T else "",
            "capital": CAPITAL, "equity": round(eq * CAPITAL), "ret_pct": round((eq - 1) * 100, 2),
            "rule": f"시총 {BB.MIN_PCT}%↑ 장내 자사주(직접·신탁) → 다음 날 시가 · {BB.HOLD}거래일 · 칸 {BB.SLOTS}",
            "holding": hold, "closed": closed,
            "pending": [{k: x[k] for k in ("code", "name", "signal_date", "size_pct", "kind")} for x in pending],
            "slot_full": full}


def save_book(book):
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(BOOK_JSON + ".tmp", "w", encoding="utf-8") as f:
        json.dump(book, f, ensure_ascii=False, indent=1)
    os.replace(BOOK_JSON + ".tmp", BOOK_JSON)


def notify(new_ok, book):
    msgs = []
    if new_ok:
        msgs.append("🏦 [자사주 가상] 새 신호 — 다음 거래일 시가 가상매수: " + ", ".join(
            f"{r['name']}({r['code']}) {r['kind'].replace('자사주 ', '')} 시총 {float(r['size_pct']):.1f}%" for r in new_ok))
    today_closed = [c for c in book.get("closed", []) if c["exit_date"] == book.get("last_date")]
    if today_closed:
        msgs.append("🏦 [자사주 가상] 오늘 청산: " + ", ".join(f"{c['name']} {c['net_pct']:+.1f}%" for c in today_closed))
    if not msgs:
        return
    msgs.append(f"장부 {book['ret_pct']:+.2f}% (시작 {book['start']}, 보유 {len(book['holding'])}칸) — 주문 없음(§170)")
    try:
        import notifier
        notifier.safe_send_once("\n".join(msgs), f"buyback_paper:{book.get('last_date')}:{len(new_ok)}:{len(today_closed)}")
    except Exception:
        pass


def _load_px():
    from strategies.daily_loader import load_macro_daily
    px = load_macro_daily()[["code", "date", "open", "close", "market_cap"]]
    return px.assign(code=px["code"].astype(str).str.zfill(6), date=px["date"].astype(str))


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        px = _load_px()
        new_ok = []
        if not (argv and argv[0] == "book"):
            try:
                from live_signal import load_name_cache
                names = load_name_cache()
            except Exception:
                names = {}
            new_ok = collect(px, names)
        book = build_book(px)
        save_book(book)
        print(f"[book] {book['rule']} · 평가 {book['equity']:,}원({book['ret_pct']:+.2f}%) · 보유 {len(book['holding'])} · "
              f"청산 {len(book['closed'])} · 내일 매수 예정 {len(book['pending'])}")
        notify(new_ok, book)
        return 0
    except Exception as e:
        print(f"[ERROR] {type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
