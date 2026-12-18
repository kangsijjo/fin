# -*- coding: utf-8 -*-
"""
period_backtest.py — 기간 지정 백테스트 테스트기 (대시보드 백테스트 탭 '기간 백테스트') — 2026-10-18 신설

무엇을 하나
  선택한 전략들을 지정 기간으로 백테스트한다. **전략마다 최대 3종목(기본, --slots 로 바꿈)을 단독 사용**,
  같은 날 신호가 빈 칸보다 많으면 **전략 설정 점수(강도 v2 / 개선 AI, 워크포워드) 높은 순**으로 끊는다(2026-12-08 사용자 결정 —
  slot_score.py. 예전: 10슬롯 · 전략 자체 순서(대개 거래대금)).
  엔진 규칙(다음날 시가 진입·보유일 만기·손절/익절/강도필터 없음·비용 왕복 ≈0.33% 연도별 거래세), 일별 MTM 자본곡선.
  ① 실행 전 데이터 충분성 점검 → 부족하면 경고(대시보드 + 텔레그램)
     · 가격 데이터 범위 밖(시작 이전 = 오류 / 종료 이후 = 마지막 데이터일로 자름)
     · 전략별 워밍업(과거 N거래일 필요 — 500일 신고가면 500일)이 기간 시작 전에 없음
     · 보조 데이터(외국인·기관·개인 수급 / 신용잔고 / 공매도 거래비중) 수집 구간 밖
     · 기간이 너무 짧음
  ② 전략별: 매매수·승률·신호 평균·슬롯 실매매 평균·총수익·CAGR·MDD·샤프·시장 대비·연도별 수익
  ③ (선택) 운 검정 — Hansen SPA·StepM(arch) / PBO(CSCV) / Deflated Sharpe — 전략 5개 이상일 때
  진행 상황과 결과는 db/period_bt/{job}.json 에 실시간 기록(대시보드가 3초마다 읽음).

사용
  python period_backtest.py --start 20230101 --end 20251231 --names a,b,c --job JOBID [--luck]
  python period_backtest.py --check --start 20230101 --end 20251231 --names a,b   # 점검만(JSON 출력)
"""
from __future__ import annotations

import argparse
import gc
import glob
import itertools
import json
import math
import os
import re
import sys
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
# ※ import 시 os.chdir 하지 않는다 — 대시보드 서버가 전략 목록·워밍업 계산용으로 import 한다.
#   작업 디렉터리 변경은 main()(별도 프로세스)에서만.

import numpy as np
import pandas as pd

OUT_DIR = os.path.join(HERE, "db", "period_bt")
COVERAGE_JSON = os.path.join(OUT_DIR, "coverage.json")
SLOTS = 3                # [2026-12-08] 기본 최대 3종목(예전 10) — slot_score.DEFAULT_SLOTS 와 같게
CAPITAL0 = 1e7
MIN_WINDOW = 20          # 이보다 짧으면 실행 거부(거래일)
SMALL_WINDOW = 60        # 이보다 짧으면 경고
MIN_TRADES = 30          # 전략별 완료 매매가 이보다 적으면 '표본 부족' 경고
KEEP_JOBS = 200        # 대시보드 '지난 계산 기록'에 보이는 건수(넘치면 archive 로 이동, 삭제 안 함)

# 보조 데이터 요구사항(전략 클래스 → 데이터 키)
_AUX_LABEL = {"foreign": "외국인 수급", "inst": "기관 수급", "individual": "개인 순매수",
              "credit": "신용잔고", "short": "공매도 거래비중"}
_NEEDS = {
    "ForeignHighStrategy": ["foreign"], "High52wForeignStrategy": ["foreign"],
    "GcForeignStrategy": ["foreign"], "InstForeignStrategy": ["foreign", "inst"],
    "InstPullbackStrategy": ["inst"],
    "SupplyReversalStrategy": ["foreign", "inst", "individual"],
    "SupplyRatioStrategy": ["foreign", "inst", "individual"],
    "SupplyCrossoverStrategy": ["foreign", "inst", "individual"],
    "High52wCreditDecreaseStrategy": ["credit"],
    "High52wShortDecreaseStrategy": ["short"],
}


# ── 공용 ─────────────────────────────────────────────────────────────────────
def trading_calendar():
    """macro_data/daily 파일명 기준 거래일 목록(가격 데이터가 실제로 있는 날)."""
    return sorted(os.path.basename(f)[:8] for f in glob.glob(os.path.join(HERE, "macro_data", "daily", "*.csv"))
                  if os.path.basename(f)[:8].isdigit() and len(os.path.basename(f)) == 12)


def strategies_by_name():
    import strategy_engine as E
    return {s.name: s for s in E.ALL_STRATEGIES}, E.live_map()      # [§79] 지금 설정 기준(종전: 10-18 고정 표)


def warmup_days(s) -> int:
    """신호가 나오려면 기간 시작 전에 필요한 과거 거래일 수(근사·보수적).
    전략 파라미터 중 '창 길이'의 최댓값(_swing_base.signal_lookback) + 시장강세 게이트(60일) + 여유 5일."""
    from strategies._swing_base import signal_lookback
    v = vars(s)
    w = signal_lookback(s)
    if v.get("use_mkt") or v.get("use_market_filter"):
        w += int(v.get("mkt_ma") or 60)
    return w + 5


def aux_needs(s):
    return _NEEDS.get(type(s).__name__, [])


def aux_coverage(cal, df=None, force=False):
    """보조 데이터 실제 수집 구간 {key: [시작, 끝]} — 가격 마지막 날짜가 같으면 캐시 사용."""
    try:
        cached = json.load(open(COVERAGE_JSON, encoding="utf-8"))
        if not force and cached.get("data_max") == cal[-1]:
            return cached["items"]
    except Exception:
        pass
    items = {}
    if df is None:
        from strategies.daily_loader import load_macro_daily
        df = load_macro_daily()
    for key, col in (("foreign", "foreign_net"), ("inst", "inst_net"), ("individual", "individual_net")):
        if col in df.columns:
            f = df[col].notna().groupby(df["date"]).mean()
            ok = f[f >= 0.5]
            items[key] = [str(ok.index.min()), str(ok.index.max())] if len(ok) else None
    sf = sorted(os.path.basename(p)[:8] for p in glob.glob(os.path.join(HERE, "macro_data", "shortfund_kosdaq", "*.csv")))
    items["short"] = [sf[0], sf[-1]] if sf else None
    db_ok = True
    try:
        import sqlite3
        from strategies.high52w_credit_decrease import _default_stock_db
        p = _default_stock_db()
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        a, b = con.execute("SELECT min(date), max(date) FROM credit_balance").fetchone()
        con.close()
        items["credit"] = [str(a).replace("-", "")[:8], str(b).replace("-", "")[:8]] if a else None
    except Exception:
        items["credit"] = None
        db_ok = False
    if not db_ok:          # [§93] DB 를 못 읽은 결과(개인·신용 '없음')는 저장하지 않음 — 다른 프로세스까지 '부족' 경고를 보지 않게
        return items
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(COVERAGE_JSON, "w", encoding="utf-8") as f:
        json.dump({"data_max": cal[-1], "built": datetime.now().strftime("%Y-%m-%d %H:%M"),
                   "items": items}, f, ensure_ascii=False)
    return items


def parse_strength(text):
    """'4, 5, 5.7' → [4.0, 5.0, 5.7] (0~10, 최대 5개, 중복 제거·정렬). 빈 값 → []. 잘못되면 ValueError."""
    if text is None or str(text).strip() == "":
        return []
    vals = []
    for tok in re.split(r"[,\s]+", str(text).strip()):
        if not tok:
            continue
        if not re.fullmatch(r"\d{1,2}(\.\d{1,2})?", tok):
            raise ValueError(f"강도 값 '{tok[:10]}' — 0~10 숫자만(예: 4, 5, 5.7)")
        v = float(tok)
        if not 0 <= v <= 10:
            raise ValueError(f"강도 값 {v:g} — 0~10 범위여야 합니다")
        vals.append(v)
    vals = sorted(set(vals))
    if len(vals) > 5:
        raise ValueError("강도 값은 최대 5개까지")
    return vals


def parse_exits(stop, take):
    """손절(-50~-1)·익절(1~300) 검증 → (stop, take). 빈 값은 None. 잘못되면 ValueError."""
    def f(v):
        if v is None or str(v).strip() == "":
            return None
        return float(v)
    st, tk = f(stop), f(take)
    if st is not None and not -50 <= st <= -1:
        raise ValueError("손절은 -1 ~ -50(%)")
    if tk is not None and not 1 <= tk <= 300:
        raise ValueError("익절은 1 ~ 300(%)")
    return st, tk


STRENGTH_PAD = 280      # 강도 피처(RSI·ATR 지수평활) 안정화용 기간 앞 여유 거래일


def check_data(start, end, names, cal, cov, luck=False, strat_map=None, strength=None, hist_years=None):
    """데이터 충분성 점검 → (경고 목록, 실제 종료일, 실행 가능 여부).
    경고 = {"level": error|warn|info, "strategy": 이름|"", "msg": 문장}"""
    W = []
    add = lambda lv, st, m: W.append({"level": lv, "strategy": st, "msg": m})
    if not (re.fullmatch(r"\d{8}", str(start)) and re.fullmatch(r"\d{8}", str(end))):
        add("error", "", "날짜 형식은 YYYYMMDD 여야 합니다")
        return W, end, False
    if start >= end:
        add("error", "", f"시작일({start})이 종료일({end})보다 앞서야 합니다")
        return W, end, False
    if not cal:
        add("error", "", "가격 데이터(macro_data/daily)가 없습니다")
        return W, end, False
    if start < cal[0]:
        add("error", "", f"가격 데이터는 {cal[0]} 부터 있습니다 — 시작일을 그 이후로 정하세요")
        return W, end, False
    eff_end = end
    if end > cal[-1]:
        eff_end = cal[-1]
        add("warn", "", f"가격 데이터는 {cal[-1]} 까지입니다 — 종료일을 {cal[-1]} 로 줄여서 계산합니다")
    win = [d for d in cal if start <= d <= eff_end]
    if len(win) < MIN_WINDOW:
        add("error", "", f"기간 안 거래일이 {len(win)}일뿐입니다(최소 {MIN_WINDOW}일)")
        return W, eff_end, False
    if len(win) < SMALL_WINDOW:
        add("warn", "", f"기간 안 거래일 {len(win)}일 — 짧아서 결과가 우연에 크게 좌우됩니다")
    if not names:
        add("error", "", "전략을 하나 이상 고르세요")
        return W, eff_end, False
    if strat_map is None:
        strat_map, _ = strategies_by_name()
    unknown = [n for n in names if n not in strat_map]
    if unknown:
        add("error", "", f"알 수 없는 전략: {', '.join(unknown)}")
        return W, eff_end, False
    i0 = cal.index(win[0])
    for n in names:
        s = strat_map[n]
        w = warmup_days(s)
        if i0 < w:
            first_ok = cal[min(w, len(cal) - 1)]
            add("warn", n, f"과거 {w}거래일이 필요한데 가격 데이터가 {cal[0]} 부터라 "
                           f"{first_ok} 이전엔 신호가 나올 수 없습니다 — 그 구간 성과는 '현금'으로 계산됨")
        for k in aux_needs(s):
            c = (cov or {}).get(k)
            lab = _AUX_LABEL[k]
            if not c:
                add("warn", n, f"{lab} 데이터가 없습니다 — 신호가 나오지 않을 수 있습니다")
                W[-1]["collect"] = {"aux": k, "start": win[0], "end": win[-1]}
                continue
            # [2026-10-18] 기준은 '기간의 첫 거래일'(win[0]) — 종전 start(달력일) 비교는
            # 1/1(휴장)처럼 거래일이 아닌 시작일에서 데이터가 첫 거래일부터 있어도 오경보.
            if win[0] < c[0]:
                gap = [d for d in win if d < c[0]]
                add("warn", n, f"{lab} 데이터는 {c[0]} 부터입니다 — 그 이전 {len(gap)}거래일은 신호 없음")
                W[-1]["collect"] = {"aux": k, "start": gap[0], "end": gap[-1]}
            if eff_end > c[1]:
                gap = [d for d in win if d > c[1]]
                if len(gap) > 5:
                    add("warn", n, f"{lab} 데이터가 {c[1]} 에서 멈춰 있습니다 — 이후 {len(gap)}거래일은 신호 없음"
                                   f"(수집 중단 의심)")
                    W[-1]["collect"] = {"aux": k, "start": gap[0], "end": gap[-1]}
    if strength:
        # 강도는 해마다 '그 이전' 매매(trades_history_v3)로 가중치를 다시 만든다 — 학습 표본이 모자란 해는 채점 불가
        if hist_years is None:
            add("error", "", "강도 학습 데이터(trades_history_v3.csv)가 없습니다 — AI 파이프라인(주 1회)이 만듭니다")
        else:
            from strength_backtest import MIN_TRAIN
            for Y in sorted({d[:4] for d in win}):
                n = sum(v for y, v in hist_years.items() if y < Y)
                if n < MIN_TRAIN:
                    add("warn", "", f"{Y}년은 강도 학습 표본이 {n:,}건(필요 {MIN_TRAIN:,}건)이라 채점할 수 없습니다 — "
                                    f"그 해 신호는 강도 줄에서 빠집니다(라이브처럼 '강도 없음 = 안 삼')")
        add("info", "", f"강도 비교: 전략마다 [강도 없음] + " + " / ".join(f"≥{v:g}" for v in strength) +
            " 줄 — 강도 줄은 후보를 강도 높은 순으로 담음(모의매매와 같은 규칙). 처음 한 번은 강도 계산에 수 분")
        if luck:
            add("info", "", f"운 검정 시도 수 = 전략 수 × {len(strength) + 1} (강도 줄도 하나의 시도로 셈)")
    if luck:
        if len(names) < 5:
            add("info", "", "운 검정은 전략 5개 이상일 때만 의미가 있어 생략합니다")
        elif len(win) < 80:
            add("info", "", "운 검정은 거래일 80일 이상일 때만 수행합니다 — 생략")
    ok = not any(x["level"] == "error" for x in W)
    return W, eff_end, ok


def history_years():
    """trades_history_v3 의 진입 연도별 '라이브 전략' 행 수(없으면 전체) — 강도 학습 표본 점검용. 파일 없으면 None."""
    from strength_backtest import HIST_CSV, _ic_constants
    if not os.path.exists(HIST_CSV):
        return None
    h = pd.read_csv(HIST_CSV, usecols=["entry_date", "strategy"], dtype=str)
    _, _, live = _ic_constants()
    lv = h[h["strategy"].isin(live)]
    h = lv if len(lv) >= 2000 else h
    return h["entry_date"].str.replace("-", "").str[:4].value_counts().to_dict()


# ── 시뮬 ─────────────────────────────────────────────────────────────────────
def equity_curve(trades, price_map, cal, slots=SLOTS, capital=CAPITAL0, detail=None):
    """capital_simulator.simulate_capital(MTM) 과 같은 규칙으로 **일별** 자본을 돌려준다.
    (같은 날 후보는 score 큰 순, 예산 = 현금/남은 빈 슬롯, 청산은 exit_date 도달 시 net_pct 적용,
     기간 마지막 날 미청산 포지션은 그날 종가로 평가.) 반환: (equity Series, 실제 진입 net 목록)
    [§135] detail 에 빈 리스트를 주면 '실제로 산 매매'(칸이 차서 못 산 신호 제외)를 한 줄씩 채운다 — trade_rows 참고."""
    eq = pd.Series(float(capital), index=cal, dtype=float)
    if not trades:
        return eq, []
    T = pd.DataFrame([{"e": str(t.entry_date), "x": str(t.exit_date), "c": str(t.code),
                       "p": float(t.entry_price), "n": float(t.net_pct),
                       "s": float(getattr(t, "score", 0) or 0), "i": i} for i, t in enumerate(trades)]).sort_values("e")
    by = {d: g.sort_values("s", ascending=False) for d, g in T.groupby("e")}
    cash, pos, taken = float(capital), [], []
    for d in cal:
        # [2026-10-23] 실매매와 같은 순서: 어제까지 판 것만 아침에 쓰고(오늘 만기분은 매수 뒤 장 마감에 반영),
        # 이미 들고 있는 종목은 다시 사지 않는다 — capital_simulator.simulate_capital 과 같은 규칙(테스트 고정).
        keep = []
        for p in pos:
            if p["x"] < d:
                cash += p["v"] * (1 + p["n"] / 100)
            else:
                keep.append(p)
        pos = keep
        g = by.get(d)
        if g is not None:
            for r in g.itertuples():
                if any(p["c"] == r.c for p in pos):
                    continue
                left = slots - len(pos)
                if left <= 0:
                    break
                v = cash / left
                if v <= 0:
                    break
                pos.append({"c": r.c, "x": r.x, "v": v, "p": r.p, "n": r.n})
                taken.append(r.n)
                if detail is not None:
                    detail.append((trades[r.i], v))
                cash -= v
        keep = []
        for p in pos:                                  # 오늘 종가 청산분
            if p["x"] <= d:
                cash += p["v"] * (1 + p["n"] / 100)
            else:
                keep.append(p)
        pos = keep
        inv = 0.0
        for p in pos:
            px = price_map.get((p["c"], d))
            inv += p["v"] * (px / p["p"] if px and p["p"] > 0 else 1.0)
        eq[d] = cash + inv
    if detail is not None and cal:
        detail[:] = trade_rows(detail, price_map, cal[-1])
    return eq, taken


# ── [§135 2026-12-18] 실제로 산 매매 내역(대시보드: 전략을 누르면 표) ─────────────────────────────
EXIT_WHY = {"hold_exit": "만기", "default": "만기", "stop_loss": "손절", "take_profit": "익절", "trailing_stop": "추적 손절",
            "time_stop": "시간 손절", "eod": "당일 청산", "stop": "손절", "take": "익절"}


def trade_rows(picked, price_map, last_day):
    """[(매매, 투자금)] → 화면용 행. 기간 끝까지 안 판 것은 open=True · 수익률은 마지막 날 종가 평가(비용 전)."""
    out = []
    for t, v in picked:
        ep = float(getattr(t, "entry_price", 0) or 0)
        xd = str(t.exit_date)
        open_ = xd > str(last_day)
        sc = getattr(t, "score", None)
        try:
            sc = None if sc is None or sc != sc or float(sc) <= -1 else round(float(sc), 2)   # -1 = 점수 없음(slot_score.UNSCORED)
        except (TypeError, ValueError):
            sc = None
        row = {"code": str(t.code).zfill(6), "strategy": getattr(t, "strategy", None) or None,
               "entry_date": str(t.entry_date), "exit_date": xd,
               "entry_price": round(ep), "amount": round(float(v)), "score": sc, "open": open_,
               "why": EXIT_WHY.get(str(getattr(t, "exit_why", None) or getattr(t, "exit_reason", "default")), "만기")}
        hd = getattr(t, "holding_days", None)
        row["hold"] = int(hd) if isinstance(hd, (int, np.integer)) and hd > 0 else None
        if open_:
            last = price_map.get((str(t.code), str(last_day)))
            row["ret"] = round((last / ep - 1) * 100, 2) if last and ep > 0 else None
            row["exit_price"] = round(last) if last else None
            row["why"] = "기간 끝 보유 중"
        else:
            row["ret"] = round(float(t.net_pct), 2)
            xp = getattr(t, "exit_price", None)
            row["exit_price"] = round(float(xp)) if xp else (round(ep * (1 + float(getattr(t, "gross_pct", t.net_pct)) / 100))
                                                              if ep > 0 else None)
        row["pnl"] = round(float(v) * (row["ret"] or 0) / 100)
        out.append(row)
    return out


COMBINED_LABEL = "🧺 합친 계좌"      # [§136] 고른 전략들을 한 계좌로(예수금 하나 · 전체 N칸 공유)


def tag_strategy(t, name):
    """매매 사본에 전략 이름을 붙인다(합친 계좌에서 어느 전략 매매인지 — 원본은 다른 줄과 공유하므로 사본)."""
    import copy
    import dataclasses
    try:
        return dataclasses.replace(t, strategy=name)
    except Exception:
        t2 = copy.copy(t)
        t2.strategy = name
        return t2


def pool_trades(ranked_by_name):
    """{전략: [점수 붙은 매매]} → 한 목록(전략 이름 붙임). 같은 날 후보는 equity_curve 가 전략 구분 없이 점수 높은 순으로 담고,
    이미 들고 있는 종목은 다른 전략 신호여도 다시 사지 않는다 — 본계좌 '칸 없음(전체 N칸)'과 같은 규칙."""
    return [tag_strategy(t, n) for n, ts in ranked_by_name.items() for t in ts]


def name_map(path=None):
    """code → 종목명(./name_cache.csv). 없거나 못 읽으면 {}."""
    path = path or os.path.join(HERE, "name_cache.csv")
    try:
        d = pd.read_csv(path, dtype={"code": str}, encoding="utf-8-sig")
        return dict(zip(d["code"].astype(str).str.zfill(6), d["name"].astype(str)))
    except Exception:
        return {}


def add_names(rows_by_key, names=None):
    names = names if names is not None else name_map()
    for rows in rows_by_key.values():
        for r in rows:
            r["name"] = names.get(r["code"], "")
    return rows_by_key


def curve_stats(eq):
    r = eq.pct_change().fillna(0)
    T = len(eq)
    tot = (eq.iloc[-1] / eq.iloc[0] - 1) * 100 if eq.iloc[0] else 0.0
    years = max(T / 252, 1 / 252)
    cagr = ((eq.iloc[-1] / eq.iloc[0]) ** (1 / years) - 1) * 100 if eq.iloc[-1] > 0 else -100.0
    mdd = float(((eq - eq.cummax()) / eq.cummax() * 100).min())
    sh = float(r.mean() / r.std() * math.sqrt(252)) if r.std() > 0 else 0.0
    yearly, prev = {}, float(eq.iloc[0])
    for y, g in eq.groupby(eq.index.str[:4]):
        yearly[y] = round((float(g.iloc[-1]) / prev - 1) * 100, 2)
        prev = float(g.iloc[-1])
    return {"total_ret": round(tot, 2), "cagr": round(cagr, 2), "mdd": round(mdd, 2),
            "sharpe": round(sh, 2), "yearly": yearly}


# ── 운 검정 ──────────────────────────────────────────────────────────────────
def luck_test(R: pd.DataFrame, mkt: pd.Series):
    """R: 일수익(%) T×N. SPA·StepM(현금/시장), PBO(CSCV), DSR(시도수=N, 잡음분산 1/T 완화판)."""
    from scipy.stats import norm, skew, kurtosis
    out = {"n": int(R.shape[1]), "T": int(R.shape[0])}
    try:
        from arch.bootstrap import SPA, StepM
        for bname, b in (("cash", np.zeros(len(R))), ("market", mkt.values)):
            spa = SPA(-b, -R.values, block_size=20, reps=2000, seed=7)
            spa.compute()
            st = StepM(-b, -R.values, size=0.05, block_size=20, reps=2000, seed=7)
            st.compute()
            out[f"spa_{bname}"] = round(float(spa.pvalues["consistent"]), 3)
            out[f"stepm_{bname}"] = [str(R.columns[i]) for i in st.superior_models]
    except Exception as e:
        out["spa_error"] = f"{type(e).__name__}: {str(e)[:80]} (arch 설치 확인)"
    T, N = R.shape
    S = 16 if T >= 160 else 8
    blocks = np.array_split(np.arange(T), S)
    M = R.values
    lam, oos_neg = [], 0
    for comb in itertools.combinations(range(S), S // 2):
        a = M[np.concatenate([blocks[c] for c in comb])]
        o = M[np.concatenate([blocks[c] for c in range(S) if c not in comb])]
        si = a.mean(0) / (a.std(0) + 1e-12)
        so = o.mean(0) / (o.std(0) + 1e-12)
        b = int(np.argmax(si))
        w = ((so < so[b]).sum() + 1) / (N + 1)
        lam.append(math.log(w / (1 - w)))
        oos_neg += so[b] < 0
    out["pbo"] = round(float(np.mean(np.array(lam) <= 0)), 3)
    out["pbo_blocks"] = S
    out["is_best_oos_neg"] = round(oos_neg / len(lam), 3)
    sr = R.mean() / R.std().replace(0, np.nan)
    best = str(sr.idxmax())
    x = R[best].values / 100
    srd = float(x.mean() / x.std()) if x.std() > 0 else 0.0
    ge = 0.5772156649
    sr0 = math.sqrt(1 / T) * ((1 - ge) * norm.ppf(1 - 1 / max(N, 2)) + ge * norm.ppf(1 - 1 / (max(N, 2) * math.e)))
    den = math.sqrt(max(1e-12, 1 - skew(x) * srd + (kurtosis(x, fisher=False) - 1) / 4 * srd ** 2))
    out.update(best=best, best_sharpe=round(srd * math.sqrt(252), 2),
               luck_max_sharpe=round(sr0 * math.sqrt(252), 2),
               dsr=round(float(norm.cdf((srd - sr0) * math.sqrt(T - 1) / den)), 3))
    return out


# ── 작업(JSON) ───────────────────────────────────────────────────────────────
def _job_path(job):
    return os.path.join(OUT_DIR, f"{job}.json")


def trades_path(job, archive=False):
    """[§135] 줄마다 실제로 산 매매 — 상태 JSON 은 3초마다 화면이 읽어 가볍게 두고, 내역은 따로(누를 때만 읽음)."""
    return os.path.join(OUT_DIR, "archive" if archive else "", "trades", f"{job}.json")


def write_json_atomic(path, obj, tries=20, wait=0.25):
    """상태 JSON 원자적 기록 — **실패해도 예외를 던지지 않는다**(→ 성공 여부 bool).

    [2026-10-18 실사고] 윈도우에선 대시보드가 상태 파일을 읽는 그 순간 os.replace 가
    PermissionError(WinError 5) 로 실패한다. 그 예외가 수집 실행기를 죽여 신용 단계가 '실패'로
    보고됐고, 자식 수집기는 고아로 계속 돌았다. → 짧게 재시도하고, 끝내 안 되면 제자리 쓰기
    (읽는 쪽은 JSON 파싱 실패를 '쓰는 중'으로 처리한다). 상태 기록이 본작업을 막으면 안 된다."""
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
    except OSError:
        return False
    for _ in range(tries):
        try:
            os.replace(tmp, path)
            return True
        except OSError:
            time.sleep(wait)
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        return True
    except OSError:
        return False


def _write(job, state):
    os.makedirs(OUT_DIR, exist_ok=True)
    write_json_atomic(_job_path(job), state)


def _cleanup():
    """[2026-10-19] 지난 계산 기록을 대시보드에서 다시 보게 되어 '삭제' → '보관 폴더로 이동'으로 바꿈.
    최근 KEEP_JOBS 건은 db/period_bt 에, 그 이전은 db/period_bt/archive 로(기록 목록엔 안 보이지만 지워지지 않음)."""
    jobs = sorted(glob.glob(os.path.join(OUT_DIR, "pbt_*.json")), key=os.path.getmtime)
    old = jobs[:-KEEP_JOBS] if len(jobs) > KEEP_JOBS else []
    if not old:
        return
    arc = os.path.join(OUT_DIR, "archive")
    os.makedirs(os.path.join(arc, "trades"), exist_ok=True)
    for p in old:
        try:
            os.replace(p, os.path.join(arc, os.path.basename(p)))
        except Exception:
            pass
        tp = trades_path(os.path.basename(p)[:-5])                    # [§135] 내역도 같이 보관 폴더로
        if os.path.exists(tp):
            try:
                os.replace(tp, trades_path(os.path.basename(p)[:-5], archive=True))
            except Exception:
                pass


def _notify(text):
    try:
        import notifier
        notifier.safe_send(text)
    except Exception:
        pass


def _result_row(n, live_label, warm, tw, eff_end, win, df, market_cagr, slots=SLOTS, detail=None):
    """기간 안 진입 매매(tw) → 결과 행 + 일수익(%) 시계열. (score 큰 순으로 슬롯 배정) · [§135] detail: 실제로 산 매매"""
    from capital_simulator import build_price_lookup
    done = [t for t in tw if str(t.exit_date) <= eff_end]
    pm = {}
    if tw:
        codes = {str(t.code) for t in tw}
        pm, _ = build_price_lookup(df[df["code"].astype(str).isin(codes) & df["date"].isin(win)])
    eq, taken = equity_curve(tw, pm, win, slots=slots, detail=detail)
    del pm
    nets = [t.net_pct for t in done]
    row = {"strategy": n, "live": live_label, "warmup": warm,
           "n_trades": len(tw), "n_done": len(done), "n_open": len(tw) - len(done),
           "win": round(sum(x > 0 for x in nets) / len(nets) * 100, 1) if nets else None,
           "avg_net": round(float(np.mean(nets)), 2) if nets else None,
           "slot_n": len(taken), "slot_avg": round(float(np.mean(taken)), 2) if taken else None,
           **curve_stats(eq)}
    row["vs_mkt"] = round(row["cagr"] - market_cagr, 2)
    return row, eq.pct_change().fillna(0) * 100, len(done)


EXIT_MODES = {"close": "종가 판정 → 다음날 시가 청산", "intraday": "장중 도달 → 그 가격 청산(갭이면 시가)"}


def build_panel(df, codes=None):
    """{code: (dates, open, high, low, close)} — 손절·익절 재청산용."""
    d = df if codes is None else df[df["code"].astype(str).isin(codes)]
    d = d.sort_values(["code", "date"])
    out = {}
    for c, g in d.groupby("code"):
        out[str(c)] = (g["date"].astype(str).to_numpy(), g["open"].to_numpy(float), g["high"].to_numpy(float),
                       g["low"].to_numpy(float), g["close"].to_numpy(float))
    return out


def apply_exits(trades, panel, stop=None, take=None, mode="close"):
    """[2026-10-21] 손절(stop, 음수 %)·익절(take, 양수 %)로 매매를 다시 청산한다. 만기(엔진 exit_date)는 그대로 상한.
    mode="close": 그날 **종가**가 선을 넘으면 **다음날 시가**에 판다(KIS 모의매매 손절과 같은 방식, 체결가 보수적).
    mode="intraday": 그날 저가/고가가 선에 닿으면 **그 가격**에 판다 — 시가부터 넘어 열렸으면 시가(갭 반영).
    같은 날 둘 다 닿으면 손절을 먼저(보수적). 비용은 엔진이 그 매매에 쓴 비용(gross−net)을 그대로 쓴다."""
    from types import SimpleNamespace
    if stop is None and take is None:
        return list(trades)
    out = []
    for t in trades:
        p = panel.get(str(t.code))
        ep = float(t.entry_price or 0)
        if p is None or ep <= 0:
            out.append(t)
            continue
        ds, op, hi, lo, cl = p
        i0 = np.searchsorted(ds, str(t.entry_date))
        i1 = np.searchsorted(ds, str(t.exit_date))
        if i0 >= len(ds) or ds[i0] != str(t.entry_date) or i1 >= len(ds) or i1 < i0:
            out.append(t)
            continue
        sp = ep * (1 + stop / 100) if stop is not None else None
        tp = ep * (1 + take / 100) if take is not None else None
        px = xd = why = None
        for j in range(i0, i1 + 1):
            if mode == "intraday":
                if sp is not None and lo[j] <= sp:
                    px, xd, why = min(sp, op[j]), ds[j], "stop"
                elif tp is not None and hi[j] >= tp:
                    px, xd, why = max(tp, op[j]), ds[j], "take"
            elif j < i1:                               # 종가 판정 → 다음날 시가(만기일 종가 판정은 만기 청산과 같음)
                if sp is not None and cl[j] <= sp:
                    px, xd, why = op[j + 1], ds[j + 1], "stop"
                elif tp is not None and cl[j] >= tp:
                    px, xd, why = op[j + 1], ds[j + 1], "take"
            if px is not None:
                break
        if px is None or not px > 0:
            out.append(t)
            continue
        cost = float(getattr(t, "gross_pct", t.net_pct) or 0) - float(t.net_pct)
        g = (px / ep - 1) * 100
        out.append(SimpleNamespace(entry_date=t.entry_date, exit_date=xd, code=t.code, entry_price=ep, exit_price=px,
                                   gross_pct=g, net_pct=g - cost, score=getattr(t, "score", 0), exit_why=why,
                                   strategy=getattr(t, "strategy", None)))
    return out


def _spawn_learn(names):
    """[§86] 백테스트가 끝나면 그 전략들을 개선 AI 가 배우게 — 학습표가 없거나 모델에 없는 전략이 있을 때만 별도 프로세스로
    `ai_model.py --learn`(학습표 생성·저장 → 재학습, 끝나면 텔레그램). 백테스트 결과에는 영향 없음. 환경변수 PBT_NO_LEARN=1 이면 안 함."""
    if os.getenv("PBT_NO_LEARN") == "1" or not names:
        return None
    try:
        import ai_model as AIM
        import strength_model as SM
        have = set((AIM.meta_info() or {}).get("engines") or [])
        need = [n for n in names if n not in have or not os.path.exists(SM.train_path(n))]
        if not need:
            return {"started": False, "why": "모두 이미 학습됨"}
        import subprocess
        os.makedirs(os.path.join(HERE, "logs"), exist_ok=True)
        flags = 0x08000000 if os.name == "nt" else 0          # CREATE_NO_WINDOW
        py = os.path.join(HERE, ".venv", "Scripts", "python.exe")
        py = py if os.path.exists(py) else sys.executable
        subprocess.Popen([py, "-u", os.path.join(HERE, "ai_model.py"), "--learn", ",".join(names)], cwd=HERE,
                         stdout=open(os.path.join(HERE, "logs", "run_ai_learn.log"), "w", encoding="utf-8", errors="replace"),
                         stderr=subprocess.STDOUT, creationflags=flags,
                         env=dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1"))
        return {"started": True, "n_new": len(need)}
    except Exception as e:
        return {"started": False, "why": f"{type(e).__name__}: {str(e)[:120]}"}


def _with_score(t, sc):
    """매매 복사본 — 슬롯 배정 순서를 강도로 바꾼다(원본은 그대로)."""
    from types import SimpleNamespace
    return SimpleNamespace(entry_date=t.entry_date, exit_date=t.exit_date, code=t.code,
                           entry_price=t.entry_price, net_pct=t.net_pct,
                           gross_pct=getattr(t, "gross_pct", t.net_pct), score=float(sc))


def run_job(job, start, end, names, luck, strength=None, stop=None, take=None, exit_mode="close",
            strength_version="v2", skip_limitup=False, slots=SLOTS, rank_score=True):
    t0 = time.time()
    strength = list(strength or [])
    import slot_score as SS
    slots = SS.norm_slots(slots)
    kinds = SS.score_kinds(names) if rank_score else {}
    state = {"job": job, "status": "running", "params": {"start": start, "end": end, "names": names,
             "luck": luck, "strength": strength, "stop": stop, "take": take,
             "exit_mode": exit_mode if (stop is not None or take is not None) else None,
             "strength_version": strength_version if strength else None,
             "skip_limitup": bool(skip_limitup), "slots": slots,
             "rank": SS.describe(slots, kinds) if rank_score else f"최대 {slots}종목 · 전략 자체 순서"},
             "started": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
             "progress": [0, len(names)], "current": "", "warnings": [], "results": [],
             "market": None, "luck": None}
    _write(job, state)
    cal = trading_calendar()
    smap, live = strategies_by_name()
    from strategies.daily_loader import load_macro_daily
    state["current"] = "가격 데이터 로딩"
    _write(job, state)
    df = load_macro_daily()
    df["date"] = df["date"].astype(str)
    cov = aux_coverage(cal, df)
    warns, eff_end, ok = check_data(start, end, names, cal, cov, luck, smap, strength,
                                    history_years() if strength else None)
    state["warnings"] = warns
    state["params"]["eff_end"] = eff_end
    if warns:
        _notify(f"⚠ [기간 백테스트] {start}~{end} 데이터 점검 경고 {len(warns)}건\n" +
                "\n".join(f"  · {w['strategy'] + ': ' if w['strategy'] else ''}{w['msg']}" for w in warns[:6]) +
                ("\n  …" if len(warns) > 6 else ""))
    if not ok:
        state.update(status="error", finished=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                     error="데이터 점검 실패 — 경고 참고")
        _write(job, state)
        return
    win = [d for d in cal if start <= d <= eff_end]
    i0 = cal.index(win[0])
    need = max(warmup_days(smap[n]) for n in names)
    if strength or rank_score:
        need = max(need, STRENGTH_PAD)          # 강도 피처(RSI·ATR 지수평활) 안정화 여유 — [12-08] 점수 순 배정에도 필요
    # 종료일 뒤 45거래일까지 남긴다 — 엔진은 청산가가 있어야 매매를 만들므로, 종료일에서 자르면
    # 기간 막바지 진입분이 통째로 사라져 마지막 몇 주가 '현금'으로 계산된다. 기간 안 진입만 집계하고,
    # 종료일에 미청산이면 그날 종가로 평가(자본곡선은 종료일에서 끝남).
    i1 = cal.index(win[-1])
    train_tables = {}
    if (strength and strength_version in ("v2", "ai")) or (rank_score and any(k in ("v2", "ai") for k in kinds.values())):
        # 강도 v2: 전략마다 '자기 과거 매매' 학습 표본이 필요 — 주간 학습 저장분(db/strength_v2/*_train.pkl)을 쓰고,
        # 없으면 전체 기간으로 지금 만든다(잘라내기 전 df). 각 해 Y 는 Y 이전 매매로만 학습(워크포워드).
        # [§85] 개선 AI 도 같은 학습표(+ 저장된 다른 전략 학습표 전부)로 해마다 풀링 학습한다.
        import strength_model as SM
        for n in names:
            state["current"] = f"강도 {strength_version} 학습 표본 준비: {n}"
            _write(job, state)
            try:
                p = SM.train_path(n)
                if os.path.exists(p):
                    train_tables[n] = pd.read_pickle(p)
                else:
                    train_tables[n] = SM.build_train_table(n, df, log=print)
                    try:            # [§86] 버리지 않고 저장 — 다음 백테스트가 빨라지고 개선 AI 가 이 전략도 배운다
                        train_tables[n].to_pickle(p + ".tmp")      # 원자적 교체(동시에 읽는 학습 프로세스가 반쪽 파일을 보지 않게)
                        os.replace(p + ".tmp", p)
                    except Exception as e_:
                        print(f"[pbt] {n} 학습표 저장 실패(무시): {e_}")
            except Exception as e:
                train_tables[n] = None
                state["warnings"].append({"level": "warn", "strategy": n,
                                          "msg": f"강도 v2 학습 표본을 만들지 못함({type(e).__name__}) — 이 전략 강도 줄 없음"})
        gc.collect()
    pf_pan = None
    if (strength and strength_version == "ai") or (rank_score and "ai" in kinds.values()):
        # [§97] 개선 AI 가격 피처 — 자르기 전 전체 일봉으로 한 번만 계산(학습표 T_all 과 기간 매매 X 가 같은 값을 쓴다)
        state["current"] = "개선 AI 가격 피처 계산"
        _write(job, state)
        try:
            import ai_features as AF
            pf_pan = AF.panel(df)
        except Exception as e:
            state["warnings"].append({"level": "error", "strategy": "",
                                      "msg": f"개선 AI 가격 피처 계산 실패 — {type(e).__name__}: {str(e)[:120]}"})
    df = df[(df["date"] >= cal[max(0, i0 - need - 5)]) &
            (df["date"] <= cal[min(len(cal) - 1, i1 + 45)])].reset_index(drop=True)
    m = df[df["date"].isin(win)].groupby("date")["change_pct"].mean().reindex(win).fillna(0)
    meq = (1 + m / 100).cumprod() * CAPITAL0
    state["market"] = {"name": "시장(일봉 유니버스 동일가중)", **curve_stats(meq)}   # [2026-12-07] 통합 뒤 = 국내 전체
    base_tw, base_meta = {}, {}                 # [12-08] 기본 줄: 전략마다 기간 매매를 모아 점수를 한꺼번에 매긴 뒤 계산
    trades_out = {}                             # [§135] 줄 이름 → 실제로 산 매매
    import strategy_engine as E
    R = {}
    kept = {}                                   # 강도 모드: 전략별 기간 내 매매(강도는 한꺼번에 계산)
    lu_keys, lu_drop = None, {}                 # [§91] 상한가 마감 신호 제외: (code, 진입일) 집합은 한 번만 만든다
    for k, n in enumerate(names, 1):
        state["current"] = n
        state["progress"] = [k - 1, len(names)]
        _write(job, state)
        s = smap[n]
        try:
            trs = s.backtest(df.copy(), E.DEFAULT_COSTS) or []
            gc.collect()
            tw = [t for t in trs if win[0] <= str(t.entry_date) <= eff_end]
            if skip_limitup:                    # [§91] 신호일 상한가 마감 신호 제외(모든 줄에 같은 규칙, 손절·익절보다 먼저)
                if lu_keys is None:
                    import signal_filters as SFL
                    lu_keys = SFL.limitup_entry_keys(df)
                n0 = len(tw)
                tw = [t for t in tw if (str(t.code).zfill(6), str(t.entry_date)) not in lu_keys]
                lu_drop[n] = n0 - len(tw)
            if stop is not None or take is not None:      # [2026-10-21] 손절·익절 재청산(모든 줄에 같은 규칙)
                tw = apply_exits(tw, build_panel(df, {str(t.code) for t in tw}), stop, take, exit_mode)
            del trs
            base_tw[n] = tw
            if strength:
                kept[n] = tw
        except Exception as e:
            base_meta[n] = {"strategy": n, "live": live.get(n, ""), "warmup": warmup_days(s),
                            "error": f"{type(e).__name__}: {str(e)[:120]}"}
        gc.collect()
    # [2026-12-08] 기본 줄 — 같은 날 후보는 전략 설정 점수 높은 순으로 최대 slots 종목(slot_score)
    base_sc = {}
    if rank_score and base_tw:
        state["current"] = "같은 날 순위용 점수(전략 설정 점수 — 처음엔 수 분, 이후 캐시)"
        _write(job, state)
        try:
            base_sc, _k, sw = SS.score_trades(df, base_tw, kinds, log=print, train_tables=train_tables, pan=pf_pan)
            for w in sw:
                state["warnings"].append({"level": "info", "strategy": w.split(":")[0] if ":" in w else "",
                                          "msg": f"[점수 순 배정] {w}"})
        except Exception as e:
            base_sc = {}
            state["warnings"].append({"level": "warn", "strategy": "",
                                      "msg": f"점수 계산 실패({type(e).__name__}: {str(e)[:120]}) — 기본 줄은 전략 자체 순서로 배정"})
    for n in names:
        if n in base_meta:
            state["results"].append(base_meta[n])
            continue
        if n not in base_tw:
            continue
        tw = base_tw[n]
        tr = SS.rank_by_score({n: tw}, base_sc)[n] if n in base_sc else tw
        try:
            trades_out[n] = []
            row, R[n], n_done = _result_row(n, live.get(n, ""), warmup_days(smap[n]), tr, eff_end, win, df,
                                            state["market"]["cagr"], slots=slots, detail=trades_out[n])
            if rank_score:
                row["rank_kind"] = kinds.get(n, "v2") if n in base_sc else "전략 순서"
            if n_done < MIN_TRADES:
                state["warnings"].append({"level": "warn", "strategy": n,
                                          "msg": f"기간 내 완료 매매 {n_done}건 — 표본 부족(결과 신뢰도 낮음)"})
            if strength:
                row["strength_min"] = None
                row["base"] = n
        except Exception as e:
            row = {"strategy": n, "live": live.get(n, ""), "warmup": warmup_days(smap[n]),
                   "error": f"{type(e).__name__}: {str(e)[:120]}"}
        state["results"].append(row)
    if len(base_tw) >= 2:
        # [§136 2026-12-18] 합친 계좌 줄 — 고른 전략들이 예수금 하나(1,000만 원)와 전체 N칸을 나눠 쓴다(본계좌 '칸 없음'과 같은 규칙).
        #   같은 날 후보는 전략 구분 없이 점수 높은 순(점수는 0~10 · 5 = 그 전략 보통이라 전략끼리 비교 가능), 이미 든 종목은 다시 안 삼.
        #   전략별 줄은 그대로(전략끼리 비교용). 강도 기준·손절·익절을 주면 기본 줄과 같은 규칙(강도 기준 줄은 합치지 않음).
        state["current"] = "합친 계좌"
        _write(job, state)
        try:
            members = [n for n in names if n in base_tw]
            pooled = pool_trades({n: (SS.rank_by_score({n: base_tw[n]}, base_sc)[n] if n in base_sc else base_tw[n])
                                  for n in members})
            trades_out[COMBINED_LABEL] = []
            row, _rc, n_done = _result_row(COMBINED_LABEL, "", max(warmup_days(smap[n]) for n in members), pooled, eff_end,
                                           win, df, state["market"]["cagr"], slots=slots, detail=trades_out[COMBINED_LABEL])
            row.update(combined=True, members=members)
            if rank_score:
                row["rank_kind"] = "전략별 점수"
            state["results"].append(row)
            del pooled
        except Exception as e:
            state["warnings"].append({"level": "warn", "strategy": "",
                                      "msg": f"합친 계좌 계산 실패 — {type(e).__name__}: {str(e)[:120]}"})
    base_tw.clear()
    gc.collect()
    if skip_limitup:
        state["warnings"].append({"level": "info", "strategy": "",
                                  "msg": f"신호일 상한가 마감 신호 제외 — 모든 줄에서 {sum(lu_drop.values()):,}건 뺌"
                                         + (" (" + ", ".join(f"{k} {v}" for k, v in lu_drop.items() if v) + ")"
                                            if any(lu_drop.values()) else "")})
    if strength and kept:
        # 모든 전략의 신호를 모아 강도를 한 번에 계산(DB 를 한 번만 읽는다) → 임계별 줄 추가
        state["current"] = "강도 계산(처음엔 수 분 — 이후 같은 날은 저장분 사용)"
        state["progress"] = [len(names), len(names)]
        _write(job, state)
        import strength_backtest as SB
        allt = [t for n in kept for t in kept[n]]
        try:
            if strength_version == "v2":
                import strength_model as SM
                X = SB.trade_features(df, allt, log=print)
                scores, info, pos = np.full(len(allt), np.nan), {}, 0
                for n in kept:
                    k = len(kept[n])
                    Xn = X.iloc[pos:pos + k].reset_index(drop=True)
                    yrs = [str(t.entry_date)[:4] for t in kept[n]]
                    scores[pos:pos + k], inf = SM.walk_forward(train_tables.get(n), Xn, yrs)
                    info[n] = inf
                    pos += k
            elif strength_version == "ai":
                import ai_model as AIM
                state["current"] = "개선 AI 해마다 학습(처음엔 수 분 — 같은 표본이면 저장분 사용)"
                _write(job, state)
                if pf_pan is None:
                    raise RuntimeError("가격 피처 없음(위 경고 참고)")
                import ai_features as AF
                X = AF.attach(SB.trade_features(df, allt, log=print), pan=pf_pan)
                T_all = AIM.load_tables(extra={n: t for n, t in train_tables.items() if t is not None and len(t)},
                                        pan=pf_pan)
                scores, info, pos = np.full(len(allt), np.nan), {}, 0
                for n in kept:
                    k = len(kept[n])
                    Xn = X.iloc[pos:pos + k].reset_index(drop=True)
                    yrs = [str(t.entry_date)[:4] for t in kept[n]]
                    scores[pos:pos + k], inf = AIM.walk_forward(T_all, Xn, yrs, n)
                    info[n] = inf
                    pos += k
                del T_all
                pf_pan = None                   # 메모리 반환
            else:
                scores, info = SB.score_trades(df, allt, log=print)
        except Exception as e:
            scores, info = None, {}
            state["warnings"].append({"level": "error", "strategy": "",
                                      "msg": f"강도 계산 실패 — {type(e).__name__}: {str(e)[:150]}"})
        state["strength_info"] = info
        if scores is not None:
            pos = 0
            for n in kept:
                tw = kept[n]
                sc = scores[pos:pos + len(tw)]
                pos += len(tw)
                n_un = int(np.isnan(sc).sum())
                if n_un:
                    # [2026-10-22] 어느 해가 빠졌는지·무슨 뜻인지까지 적는다(대시보드 ⚠/ℹ 표시에 그대로 뜸)
                    yrs_un = sorted({str(t.entry_date)[:4] for t, v in zip(tw, sc) if v != v})
                    state["warnings"].append({"level": "info", "strategy": n, "row": "strength",
                                              "msg": f"강도를 매기지 못한 신호 {n_un:,}건 / 전체 {len(tw):,}건"
                                                     f"({', '.join(yrs_un)}년) — 그 해 이전의 학습 표본이 모자라서. "
                                                     f"이 신호들은 강도 줄에서 빠지므로 강도 줄은 기본 줄보다 짧은 기간을 본 결과"})
                for th in strength:
                    lab = f"{n} ≥{th:g}"
                    state["current"] = lab
                    _write(job, state)
                    sel = [_with_score(t, v) for t, v in zip(tw, sc) if v == v and v >= th]
                    try:
                        trades_out[lab] = []
                        row, R[lab], n_done = _result_row(lab, "", warmup_days(smap[n]), sel, eff_end, win, df,
                                                          state["market"]["cagr"], slots=slots, detail=trades_out[lab])
                        row.update(base=n, strength_min=th, pass_pct=round(len(sel) / len(tw) * 100, 1) if tw else None)
                        if n_done < MIN_TRADES:
                            state["warnings"].append({"level": "warn", "strategy": lab,
                                                      "msg": f"강도 ≥{th:g} 통과 완료 매매 {n_done}건 — 표본 부족(결과 신뢰도 낮음)"})
                    except Exception as e:
                        row = {"strategy": lab, "base": n, "strength_min": th,
                               "error": f"{type(e).__name__}: {str(e)[:120]}"}
                    state["results"].append(row)
            del scores
        kept.clear()
        gc.collect()
    state["progress"] = [len(names), len(names)]
    if luck and len(R) >= 5 and len(win) >= 80:
        state["current"] = "운 검정"
        _write(job, state)
        try:
            state["luck"] = luck_test(pd.DataFrame(R), m)
        except Exception as e:
            state["luck"] = {"error": f"{type(e).__name__}: {str(e)[:120]}"}
    try:                                        # [§135] 매매 내역(실패해도 결과는 그대로)
        os.makedirs(os.path.dirname(trades_path(job)), exist_ok=True)
        write_json_atomic(trades_path(job), add_names(trades_out))
        state["has_trades"] = True
    except Exception as e:
        print(f"[pbt] 매매 내역 저장 실패(무시): {e}")
    trades_out = None
    state.update(status="done", current="", finished=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                 elapsed_sec=round(time.time() - t0))
    state["ai_learn"] = _spawn_learn(names)
    _write(job, state)
    _cleanup()
    okr = sorted([r for r in state["results"] if r.get("cagr") is not None and not r.get("combined")], key=lambda r: -r["cagr"])
    lines = [f"  {r['strategy']}: CAGR {r['cagr']:+.1f}% / MDD {r['mdd']:.1f}%" for r in okr[:3]]
    lines += [f"  {r['strategy']}({len(r.get('members') or [])}전략 · {slots}칸 공유): CAGR {r['cagr']:+.1f}% / MDD {r['mdd']:.1f}%"
              for r in state["results"] if r.get("combined") and r.get("cagr") is not None]   # [§136]
    lk = state.get("luck") or {}
    _notify(f"📊 [기간 백테스트 완료] {start}~{eff_end} · {len(names)}전략 · {state['elapsed_sec']}초\n"
            f"  시장 CAGR {state['market']['cagr']:+.1f}%\n" + "\n".join(lines) +
            (f"\n  운 검정: SPA(현금) p={lk.get('spa_cash')} · PBO {lk.get('pbo')} · DSR {lk.get('dsr')}"
             if lk and "pbo" in lk else "") +
            (f"\n  ⚠ 경고 {len(state['warnings'])}건 — 대시보드 확인" if state["warnings"] else ""))


def main():
    os.chdir(HERE)                       # 전략·로더가 상대경로(./macro_data …)를 쓴다 — 별도 프로세스에서만
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--names", default="")
    ap.add_argument("--job", default=None)
    ap.add_argument("--luck", action="store_true")
    ap.add_argument("--check", action="store_true", help="데이터 점검만 하고 JSON 출력")
    ap.add_argument("--strength", default="", help="강도 비교 임계(쉼표 구분, 예: 4,5,5.7)")
    ap.add_argument("--stop", type=float, default=None, help="손절 %(음수, 예 -10)")
    ap.add_argument("--take", type=float, default=None, help="익절 %(양수, 예 20)")
    ap.add_argument("--exit-mode", default="close", choices=sorted(EXIT_MODES))
    ap.add_argument("--strength-version", default="v2", choices=["v1", "v2", "ai"],
                    help="강도 방식 v2(전략별, 기본)/v1(공통·예전)/ai(개선 AI, §85)")
    ap.add_argument("--skip-limitup", action="store_true", help="[§91] 신호일 상한가 마감 신호 제외(모든 줄)")
    ap.add_argument("--slots", type=int, default=SLOTS, help="[12-08] 전략마다 최대 보유 종목 수(기본 3)")
    ap.add_argument("--no-rank-score", action="store_true", help="같은 날 후보를 점수 대신 전략 자체 순서로(예전 방식)")
    a = ap.parse_args()
    names = [n.strip() for n in a.names.split(",") if n.strip()]
    if a.check:
        cal = trading_calendar()
        cov = aux_coverage(cal)
        smap, _ = strategies_by_name()
        try:
            sv = parse_strength(a.strength)
            st_, tk_ = parse_exits(a.stop, a.take)
        except ValueError as e:
            print("PBT_CHECK " + json.dumps({"ok": False, "warnings": [{"level": "error", "strategy": "",
                                                                          "msg": str(e)}]}, ensure_ascii=False))
            return
        warns, eff_end, ok = check_data(a.start, a.end, names, cal, cov, a.luck, smap, sv,
                                        history_years() if sv else None)
        if st_ is not None or tk_ is not None:
            warns.append({"level": "info", "strategy": "",
                          "msg": "청산 규칙: " + " · ".join(x for x in (f"손절 {st_:g}%" if st_ is not None else "",
                                                                   f"익절 +{tk_:g}%" if tk_ is not None else "") if x)
                                 + f" — {EXIT_MODES[a.exit_mode]} (모든 줄에 같은 규칙, 만기는 그대로 상한)"})
        if a.skip_limitup:
            warns.append({"level": "info", "strategy": "",
                          "msg": "신호일 상한가 마감(등락률 ≥ +29.5%) 신호 제외 — 모든 줄에 같은 규칙(§91)"})
        win = [d for d in cal if a.start <= d <= eff_end]
        print("PBT_CHECK " + json.dumps({"ok": ok, "warnings": warns, "eff_end": eff_end,
                                         "n_days": len(win), "data": [cal[0], cal[-1]] if cal else None,
                                         "coverage": cov}, ensure_ascii=False))
        return
    job = a.job or datetime.now().strftime("pbt_%Y%m%d_%H%M%S")
    try:
        stop, take = parse_exits(a.stop, a.take)
        run_job(job, a.start, a.end, names, a.luck, parse_strength(a.strength), stop, take, a.exit_mode,
                a.strength_version, a.skip_limitup, slots=a.slots, rank_score=not a.no_rank_score)
    except Exception as e:
        try:
            st = json.load(open(_job_path(job), encoding="utf-8"))
        except Exception:
            st = {"job": job}
        st.update(status="error", error=f"{type(e).__name__}: {str(e)[:200]}",
                  finished=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        _write(job, st)
        _notify(f"🚨 [기간 백테스트] 실행 실패 — {type(e).__name__}: {str(e)[:120]}")
        raise


if __name__ == "__main__":
    main()
