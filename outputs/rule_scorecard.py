# -*- coding: utf-8 -*-
"""
rule_scorecard.py — [§177] 넣은 규칙이 '실전에서' 맞는지 채점한다 + 미리 정한 판정 기준. (2026-12-29)

왜
  애프터 급락 제외(§155)·공시 거르기(§167)·자사주 가상 장부(§170)·보유·손익 추천(§175)은 모두 같은 과거 데이터로 검증해 넣었다.
  같은 데이터에서 규칙을 계속 찾으면 몇 개는 우연히 좋아 보인다. 그래서 넣은 뒤 쌓이는 '처음 보는 기간'으로 다시 채점한다.
  판정 기준은 결과를 보기 전(CRITERIA_DATE)에 정해 여기 적어 둔다 — 결과를 본 뒤 기준을 바꾸면 또 우연에 맞추게 된다.

무엇을 (주문 없음 · 읽기만)
  A. 제외 규칙(RULES) — 규칙이 뺀 신호 vs 같은 신호일·같은 전략의 다른 신호(어느 규칙에도 안 빠진 것)를 같은 방식으로 계산:
     매수일(신호 다음 거래일) 시가 → 그 전략 본계좌 보유일째 종가, 왕복 비용(매도 연도 거래세) 뺀 %.
     만기 전이면 마지막 종가로 평가('진행 중') — 판정에는 만기 지난 것만 쓴다. 1일째(시가→종가, 비용 전)는 참고.
     비교 묶음은 실제 산 것이 아니라 '같은 날 같은 전략 신호 전부'(강도·칸 때문에 못 산 것 포함) — 실제 체결과 무관하게 같은 잣대.
     판정(만기 지난 '뺀 신호'가 min_n 건 이상일 때): 차이 = 뺀 신호 평균 − 비교 평균
       차이 ≥ 0            → '끄기 검토' (뺀 게 손해)
       차이 ≤ keep_if(−1%p) → '효과 확인 — 유지'
       그 사이              → '판단 보류' (차이 작음 — 더 쌓기)
  B. 자사주 가상 장부(db/buyback/book.json) — decide_after 이후 · 청산 min_closed 건 이상일 때
       청산 평균 > promote_if(0%) 이고 장부 수익 > floor(−15%) → '본계좌 승격 검토'
       청산 평균 ≤ stop_if(−1%) → '중단 검토' · 그 밖 '판단 보류'
  C. 보유·손익 추천 방법 자체 승률(db/exit_reco.json "method", §175) — 표시만.
출력: db/rule_scorecard/scorecard.json · report.md · (--notify) 텔레그램 요약.
실행: 토요일 13:00 run_exit_reco.bat 끝에서 자동, 수동은 python rule_scorecard.py [--notify]
"""
import json
import os
import sys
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

OUT_DIR = os.path.join(HERE, "db", "rule_scorecard")
REAL_DIR = os.path.join(HERE, "db", "kiwoom_real")
SIGNALS = os.path.join(REAL_DIR, "signals.csv")
BOOK = os.path.join(HERE, "db", "buyback", "book.json")
EXIT_RECO = os.path.join(HERE, "db", "exit_reco.json")

CRITERIA_DATE = "2026-12-29"         # 아래 판정 기준을 정한 날 — 결과를 보고 바꾸지 않는다(바꾸면 이 날짜와 이유를 설명서에)
RULES = [
    {"id": "am_drop", "sec": "§155", "name": "애프터 −3% 급락 제외", "log": "am_skip.csv", "since": "20261223",
     "min_n": 20, "keep_if": -1.0},
    {"id": "disc_skip", "sec": "§167", "name": "매수 전 나쁜 공시 제외", "log": "disc_skip.csv", "since": "20261228",
     "min_n": 20, "keep_if": -1.0},
]
# [§179] 보유 중 공시 매도 — 판 날 종가 vs 만기까지 들었다면(만기일 종가), 매입가 대비 %p. 2026-12-29 정함.
DISC_EXIT = {"id": "disc_exit", "sec": "§179", "name": "보유 중 공시 매도", "log": "disc_exit.csv", "since": "20261230",
             "min_n": 10, "keep_if": 1.0}
# [§179] 자사주 취득 후 10일 더 보유 — 주문 없이 기록만. 만기 매도일 종가 vs 10거래일 뒤 종가, 매입가 대비 %p.
EXT_SHADOW = {"id": "ext_shadow", "sec": "§179", "name": "자사주 취득 → 10일 더 보유(기록만)", "log": "ext_shadow.csv",
              "since": "20261230", "days": 10, "min_n": 20, "adopt_if": 1.0}
BUYBACK = {"sec": "§170", "name": "자사주 가상 장부", "since": "20261228", "decide_after": "20270329",
           "min_closed": 20, "promote_if": 0.0, "stop_if": -1.0, "floor": -15.0}


def _st(x):
    x = pd.Series(x, dtype=float).dropna()
    if not len(x):
        return {"n": 0, "mean": None, "med": None, "win": None}
    return {"n": int(len(x)), "mean": round(float(x.mean()), 2), "med": round(float(x.median()), 2),
            "win": round(float((x > 0).mean() * 100), 1)}


def _read_csv(path):
    if not os.path.exists(path):
        return pd.DataFrame()
    try:
        d = pd.read_csv(path, dtype=str, encoding="utf-8-sig").fillna("")
    except Exception:
        return pd.DataFrame()
    if "code" in d:
        d["code"] = d["code"].astype(str).str.zfill(6)
    if "signal_date" in d:
        d["signal_date"] = d["signal_date"].astype(str).str.replace("-", "", regex=False)
    return d


def holdings_by_strategy():
    """본계좌 지금 설정의 전략별 보유일(라이브 이름)."""
    try:
        import live_config as LC
        return {k: int(v) for k, v in (LC.account("kiwoom_real").get("holding") or {}).items() if v}
    except Exception:
        return {}


def trade_returns(rows, px, hold_of):
    """rows(signal_date·code·strategy[·holding_days]) → 각 행 수익. px = code·date·open·close(YYYYMMDD 문자열)."""
    from strategies._swing_base import trade_cost_pct
    import strategy_engine as E
    if rows is None or not len(rows) or px is None or not len(px):
        return pd.DataFrame(columns=["signal_date", "code", "strategy", "buy_date", "net", "day1", "matured"])
    dates = np.array(sorted(px["date"].unique()))
    O = px.pivot_table(index="date", columns="code", values="open", aggfunc="last")
    C = px.pivot_table(index="date", columns="code", values="close", aggfunc="last")
    out = []
    for r in rows.itertuples(index=False):
        rd = r._asdict()
        code, sd, strat = str(rd["code"]).zfill(6), str(rd["signal_date"]), str(rd.get("strategy", ""))
        i = int(np.searchsorted(dates, sd, side="right"))           # 신호 다음 거래일
        if i >= len(dates) or code not in O.columns:
            continue
        h = hold_of.get(strat) or int(float(rd.get("holding_days") or 20) or 20)
        o = O.at[dates[i], code]
        if not np.isfinite(o) or o <= 0:
            continue
        j = i + int(h) - 1
        matured = j < len(dates)
        jj = min(j, len(dates) - 1)
        cs = C[code].iloc[: jj + 1].dropna() if code in C.columns else pd.Series(dtype=float)
        cs = cs[cs.index >= dates[i]]
        if not len(cs):
            continue
        cx = float(cs.iloc[-1])                                       # 거래 정지면 마지막 종가(엔진과 같음)
        c1 = C.at[dates[i], code]
        out.append({"signal_date": sd, "code": code, "strategy": strat, "buy_date": dates[i], "hold": int(h),
                    "net": round((cx / o - 1) * 100 - trade_cost_pct(E.DEFAULT_COSTS, dates[jj]), 2),
                    "day1": round((c1 / o - 1) * 100, 2) if np.isfinite(c1) else np.nan, "matured": bool(matured)})
    return pd.DataFrame(out)


def verdict(sk_matured, cmp_matured, min_n, keep_if):
    n = len(sk_matured)
    if n < min_n:
        return "자료 쌓는 중", f"만기 지난 뺀 신호 {n}/{min_n}건"
    if not len(cmp_matured):
        return "판단 보류", "비교할 신호 없음"
    d = float(np.mean(sk_matured) - np.mean(cmp_matured))
    if d >= 0:
        return "끄기 검토", f"뺀 신호가 비교보다 {d:+.2f}%p — 뺀 게 손해"
    if d <= keep_if:
        return "효과 확인 — 유지", f"뺀 신호가 비교보다 {d:+.2f}%p"
    return "판단 보류", f"차이 {d:+.2f}%p — {keep_if:+g}%p 안쪽이라 더 쌓기"


def score_rules(px, sig=None, logs=None, hold_of=None, rules=None):
    rules = rules or RULES
    sig = _read_csv(SIGNALS) if sig is None else sig
    hold_of = holdings_by_strategy() if hold_of is None else hold_of
    logs = {r["id"]: _read_csv(os.path.join(REAL_DIR, r["log"])) for r in rules} if logs is None else logs
    skipped_any = set()
    for r in rules:
        L = logs.get(r["id"])
        if L is not None and len(L):
            skipped_any |= set(zip(L["signal_date"], L["code"]))
    res = []
    for r in rules:
        L = logs.get(r["id"])
        base = {"id": r["id"], "sec": r["sec"], "name": r["name"], "since": r["since"], "min_n": r["min_n"],
                "keep_if": r["keep_if"]}
        if L is None or not len(L) or not {"signal_date", "code", "strategy"}.issubset(L.columns):
            res.append({**base, "verdict": "자료 쌓는 중", "why": "뺀 신호 기록 없음", "skipped": _st([]), "compare": _st([])})
            continue
        L = L.drop_duplicates(["signal_date", "code"])
        sk = trade_returns(L[["signal_date", "code", "strategy"]], px, hold_of)
        pairs = set(zip(L["signal_date"], L["strategy"]))
        cm = pd.DataFrame()
        if sig is not None and len(sig) and {"signal_date", "code", "strategy"}.issubset(sig.columns):
            S = sig[[(a, b) in pairs for a, b in zip(sig["signal_date"], sig["strategy"])]]
            S = S[[(a, b) not in skipped_any for a, b in zip(S["signal_date"], S["code"])]]
            S = S.drop_duplicates(["signal_date", "code"])
            cols = ["signal_date", "code", "strategy"] + (["holding_days"] if "holding_days" in S else [])
            cm = trade_returns(S[cols], px, hold_of)
        skm = sk[sk["matured"]]["net"] if len(sk) else pd.Series(dtype=float)
        cmm = cm[cm["matured"]]["net"] if len(cm) else pd.Series(dtype=float)
        v, why = verdict(skm.to_numpy(), cmm.to_numpy(), r["min_n"], r["keep_if"])
        res.append({**base, "verdict": v, "why": why,
                    "skipped": _st(skm), "compare": _st(cmm),
                    "skipped_all": _st(sk["net"] if len(sk) else []), "compare_all": _st(cm["net"] if len(cm) else []),
                    "skipped_day1": _st(sk["day1"] if len(sk) else []), "compare_day1": _st(cm["day1"] if len(cm) else []),
                    "n_logged": int(len(L)), "n_open": int((~sk["matured"]).sum()) if len(sk) else 0})
    return res


def _dates_close(px):
    dates = np.array(sorted(px["date"].unique())) if px is not None and len(px) else np.array([])
    C = px.pivot_table(index="date", columns="code", values="close", aggfunc="last") if len(dates) else pd.DataFrame()
    return dates, C


def _cl(C, d, code):
    try:
        v = float(C.at[d, code])
        return v if v > 0 else np.nan
    except Exception:
        return np.nan


def score_disc_exit(px, log_df=None):
    """[§179] 공시로 판 매매: 판 날 종가 − 만기일 종가(매입가 대비 %p). 양수 = 판 게 이득. 만기일 = 신호 다음 거래일부터 보유일째."""
    r = DISC_EXIT
    L = _read_csv(os.path.join(REAL_DIR, r["log"])) if log_df is None else log_df
    base = {"id": r["id"], "sec": r["sec"], "name": r["name"], "since": r["since"], "min_n": r["min_n"], "keep_if": r["keep_if"]}
    if L is None or not len(L):
        return {**base, "verdict": "자료 쌓는 중", "why": "공시 매도 기록 없음", "sold": _st([]), "n_open": 0}
    dates, C = _dates_close(px)
    vals, n_open = [], 0
    for x in L.to_dict("records"):
        code, sd = str(x.get("code", "")).zfill(6), str(x.get("signal_date", ""))
        try:
            h, ep = int(float(x.get("holding_days") or 0)), float(x.get("entry_px") or 0)
        except ValueError:
            continue
        i = int(np.searchsorted(dates, sd, side="right"))
        j = i + h - 1
        if h <= 0 or ep <= 0 or i >= len(dates):
            continue
        if j >= len(dates):
            n_open += 1
            continue
        cs, ce = _cl(C, str(x.get("date")), code), _cl(C, dates[j], code)
        if cs == cs and ce == ce:
            vals.append((cs - ce) / ep * 100)
    m = float(np.mean(vals)) if vals else 0.0
    if len(vals) >= r["min_n"]:
        v, why = (("끄기 검토", f"판 게 만기까지 든 것보다 {m:+.2f}%p — 이득 없음") if m <= 0 else
                  ("효과 확인 — 유지", f"판 게 {m:+.2f}%p 이득") if m >= r["keep_if"] else
                  ("판단 보류", f"{m:+.2f}%p — +{r['keep_if']:g}%p 안쪽이라 더 쌓기"))
    else:
        v, why = "자료 쌓는 중", f"만기 지난 공시 매도 {len(vals)}/{r['min_n']}건"
    return {**base, "verdict": v, "why": why, "sold": _st(vals), "n_open": n_open}


def score_ext_shadow(px, log_df=None):
    """[§179] 자사주 취득 뒤 만기 매도한 종목을 10거래일 더 들었다면: (10일 뒤 종가 − 판 날 종가) / 매입가 %p."""
    r = EXT_SHADOW
    L = _read_csv(os.path.join(REAL_DIR, r["log"])) if log_df is None else log_df
    base = {"id": r["id"], "sec": r["sec"], "name": r["name"], "since": r["since"], "min_n": r["min_n"]}
    if L is None or not len(L):
        return {**base, "verdict": "자료 쌓는 중", "why": "기록 없음", "ext": _st([]), "n_open": 0}
    dates, C = _dates_close(px)
    vals, n_open = [], 0
    for x in L.to_dict("records"):
        code, d = str(x.get("code", "")).zfill(6), str(x.get("date", ""))
        try:
            ep = float(x.get("entry_px") or 0)
        except ValueError:
            continue
        i = int(np.searchsorted(dates, d, side="left"))
        if ep <= 0 or i >= len(dates):
            continue
        if i + r["days"] >= len(dates):
            n_open += 1
            continue
        c0, c1 = _cl(C, dates[i], code), _cl(C, dates[i + r["days"]], code)
        if c0 == c0 and c1 == c1:
            vals.append((c1 - c0) / ep * 100)
    m = float(np.mean(vals)) if vals else 0.0
    if len(vals) < r["min_n"]:
        v, why = "자료 쌓는 중", f"10일 지난 기록 {len(vals)}/{r['min_n']}건"
    elif m >= r["adopt_if"]:
        v, why = "도입 검토", f"10일 더 들었다면 {m:+.2f}%p"
    elif m <= 0:
        v, why = "도입 안 함", f"10일 더 들었다면 {m:+.2f}%p"
    else:
        v, why = "판단 보류", f"{m:+.2f}%p — +{r['adopt_if']:g}%p 안쪽"
    return {**base, "verdict": v, "why": why, "ext": _st(vals), "n_open": n_open}


def score_buyback(book=None, today=None):
    b = BUYBACK
    today = today or datetime.now().strftime("%Y%m%d")
    if book is None:
        try:
            with open(BOOK, encoding="utf-8") as f:
                book = json.load(f)
        except Exception:
            book = None
    base = {"sec": b["sec"], "name": b["name"], "since": b["since"], "decide_after": b["decide_after"],
            "min_closed": b["min_closed"]}
    if not book:
        return {**base, "verdict": "자료 쌓는 중", "why": "가상 장부 없음(buyback_signal.py)", "closed": _st([]), "ret_pct": None}
    closed = [float(x.get("net_pct")) for x in book.get("closed") or [] if x.get("net_pct") is not None]
    st, ret = _st(closed), book.get("ret_pct")
    out = {**base, "closed": st, "ret_pct": ret, "holding_n": len(book.get("holding") or [])}
    if today < b["decide_after"] or st["n"] < b["min_closed"]:
        return {**out, "verdict": "자료 쌓는 중", "why": f"청산 {st['n']}/{b['min_closed']}건 · 판정 {b['decide_after']} 이후"}
    if st["mean"] <= b["stop_if"]:
        return {**out, "verdict": "중단 검토", "why": f"청산 평균 {st['mean']:+.2f}% ≤ {b['stop_if']:+g}%"}
    if st["mean"] > b["promote_if"] and (ret is None or ret > b["floor"]):
        return {**out, "verdict": "본계좌 승격 검토", "why": f"청산 평균 {st['mean']:+.2f}% · 장부 {ret:+.1f}%"}
    return {**out, "verdict": "판단 보류", "why": f"청산 평균 {st['mean']:+.2f}% · 장부 {ret}%"}


def exit_method():
    try:
        with open(EXIT_RECO, encoding="utf-8") as f:
            return json.load(f).get("method")
    except Exception:
        return None


def _f(s):
    return "-" if not s or not s.get("n") else f"{s['n']}건 평균 {s['mean']:+.2f}% · 승률 {s['win']}%"


def report(rules, bb, mth, extra=None):
    L = [f"# 규칙 성적표 — {datetime.now():%Y-%m-%d %H:%M}", "",
         f"판정 기준은 {CRITERIA_DATE} 에 미리 정함(결과를 보고 바꾸지 않음). 수익 = 매수일 시가 → 본계좌 보유일째 종가, 비용 뺀 %.",
         "비교 = 같은 신호일·같은 전략의 다른 신호(어느 규칙에도 안 빠진 것, 실제로 샀는지와 무관). 판정은 만기 지난 매매만.", ""]
    for r in rules:
        L += [f"## {r['sec']} {r['name']} — **{r['verdict']}**", f"- {r['why']} (기준: 뺀 신호 만기 {r['min_n']}건↑ · "
              f"차이 ≥0 끄기 검토 · ≤{r['keep_if']:+g}%p 유지)",
              f"- 만기 지난 것: 뺀 신호 {_f(r.get('skipped'))} / 비교 {_f(r.get('compare'))}",
              f"- 진행 중 포함: 뺀 신호 {_f(r.get('skipped_all'))} / 비교 {_f(r.get('compare_all'))}",
              f"- 1일째(시가→종가, 비용 전): 뺀 신호 {_f(r.get('skipped_day1'))} / 비교 {_f(r.get('compare_day1'))}", ""]
    for x in extra or []:
        st = x.get("sold") or x.get("ext")
        L += [f"## {x['sec']} {x['name']} — **{x['verdict']}**", f"- {x['why']} · 진행 중 {x.get('n_open', 0)}건",
              f"- {_f(st)}", ""]
    L += [f"## {bb['sec']} {bb['name']} — **{bb['verdict']}**", f"- {bb['why']}",
          f"- 청산 {_f(bb.get('closed'))} · 장부 수익 {bb.get('ret_pct')}% · 보유 {bb.get('holding_n', 0)}종목",
          f"- 기준: {BUYBACK['decide_after']} 이후 청산 {BUYBACK['min_closed']}건↑ — 평균 > {BUYBACK['promote_if']:+g}% 이고 장부 > "
          f"{BUYBACK['floor']:+g}% 면 승격 검토, 평균 ≤ {BUYBACK['stop_if']:+g}% 면 중단 검토", ""]
    if mth:
        L += ["## §175 보유·손익 추천 — 방법 자체 승률",
              f"- {mth.get('share')}% (95% {mth.get('lo95')}~{mth.get('hi95')}%, 비교 {mth.get('tests')}번) — {mth.get('verdict')}", ""]
    return "\n".join(L)


def telegram_text(rules, bb, mth, extra=None):
    parts = [f"{r['sec']} {r['name']}: {r['verdict']} ({r['why']})" for r in list(rules) + list(extra or [])]
    parts.append(f"{bb['sec']} {bb['name']}: {bb['verdict']} ({bb['why']})")
    if mth:
        parts.append(f"§175 추천 방법 승률 {mth.get('share')}% — {mth.get('verdict')}")
    return "📋 [규칙 성적표] 주간\n" + "\n".join("· " + p for p in parts)


def _load_px(since):
    from strategies.daily_loader import load_macro_daily
    px = load_macro_daily(start_date=since)[["code", "date", "open", "close"]]
    return px.assign(code=px["code"].astype(str).str.zfill(6), date=px["date"].astype(str))


def run(px=None, notify=False, out_dir=None, log=print, today=None):
    out_dir = out_dir or OUT_DIR
    os.makedirs(out_dir, exist_ok=True)
    if px is None:
        from datetime import timedelta
        since = min([r["since"] for r in RULES] + [(datetime.now() - timedelta(days=150)).strftime("%Y%m%d")])   # [§179] 공시 매도는 신호일부터
        try:
            from market_calendar import prev_trading_day
            since = prev_trading_day(datetime.strptime(since, "%Y%m%d").date()).strftime("%Y%m%d")
        except Exception:
            pass
        px = _load_px(since)
    rules = score_rules(px)
    extra = [score_disc_exit(px), score_ext_shadow(px)]          # [§179]
    bb = score_buyback(today=today)
    mth = exit_method()
    md = report(rules, bb, mth, extra)
    with open(os.path.join(out_dir, "report.md"), "w", encoding="utf-8") as f:
        f.write(md)
    with open(os.path.join(out_dir, "scorecard.json.tmp"), "w", encoding="utf-8") as f:
        json.dump({"made": datetime.now().strftime("%Y-%m-%d %H:%M"), "criteria_date": CRITERIA_DATE,
                   "rules": rules, "exit_rules": extra, "buyback": bb, "exit_method": mth}, f, ensure_ascii=False, indent=1, default=str)
    os.replace(os.path.join(out_dir, "scorecard.json.tmp"), os.path.join(out_dir, "scorecard.json"))
    log(md)
    if notify:
        try:
            from notifier import safe_send
            safe_send(telegram_text(rules, bb, mth, extra))
        except Exception:
            pass
    return rules, bb, mth


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        run(notify="--notify" in argv)
    except Exception as e:
        print(f"[ERROR] {type(e).__name__}: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
