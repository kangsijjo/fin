# -*- coding: utf-8 -*-
"""
universe_replay.py — "6/30부터 국내 전체(코스피+코스닥)로 매매했다면?" 계좌 규칙 재현 시뮬. (2026-12-07)

무엇을 하나
  키움 안C · KIS 안D · 키움 본계좌의 **지금 설정**(전략·전략별 칸/칸 없음·보유일·손절·익절·본계좌 금액 상한)을
  그대로 써서, 2026-06-30 부터 오늘까지 하루씩 장부를 굴린다. 같은 규칙을
    ① 코스닥만(지금과 같은 유니버스)   ② 국내 전체(코스피+코스닥)
  두 번 돌려 나란히 비교하고, 어떤 종목을 언제·어떤 전략으로·왜 사고팔았는지 한 줄씩 남긴다.

매매 규칙(라이브 트레이더와 맞춤)
  · 신호 = 엔진 전략(strategy_engine.ALL_STRATEGIES)이 그날 낸 신호 → 다음 거래일 시가 매수
  · 후보가 칸보다 많으면 신호일 거래대금 큰 순(전략 우선순위 순서로 전략별 칸을 채움 / 칸 없음이면 전체 10종목)
  · 예산 = 남은 현금 ÷ 남은 빈칸(균등분배), 최소 주문 10만 원, 이미 가진 종목은 건너뜀
  · 청산: 익절(그날 고가가 목표가 이상 → 목표가) → 손절(종가가 손절선 이하 → 그 종가) → 만기(진입일 포함 N일째 종가)
  · 비용: 왕복 0.33%(수수료 0.015×2 + 슬리피지 0.05×2 + 거래세 0.20) — 엔진과 동일
  · 아침 매수는 그날 매도대금을 못 쓴다(매도는 15시대) — 라이브와 같다

라이브와 다른 점(한계 — 결과 해석 시 꼭 감안)
  · 강도/AI 점수 필터·순위를 쓰지 않는다: 코스피 종목엔 점수가 없어서 두 유니버스 모두 '거래대금 순'으로 통일.
    → 실제 모의계좌 성적과 숫자가 다를 수 있다(이 시뮬은 '유니버스 차이'만 공정하게 보려는 것).
  · 손절은 종가 기준(KIS 장중 손절 감시는 더 빨리 끊는다), 상한가 제외·일일 손실 한도·킬스위치 미반영.
  · 지금 설정을 6/30 부터 적용(그동안 설정을 바꾼 이력은 무시).

실행 (코스피 일봉을 최신까지 채운 뒤 — python backfill_kospi_daily.py --start 20180614)
  python universe_replay.py
  python universe_replay.py --accounts kis --start 20260630 --capital 10000000
저장: results/universe_replay_YYYYMMDD.xlsx (요약·매매내역·일별자산·전략별) — openpyxl 없으면 CSV 4개
      + results/universe_replay_latest.json (대시보드 백테스트 탭 '국내 전체 확장 검증' 패널이 읽음)
"""
import argparse
import copy
import json
import gc
import math
import os
import sys
import time
from collections import defaultdict
from datetime import datetime

import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

START = "20260630"
CAPITAL0 = 10_000_000
MIN_ORDER = 100_000
POOL_MAX = 10
UNI_LABEL = {"kosdaq": "코스닥만", "all": "국내 전체"}
# [2026-12-07] 후보 고르는 방식 — 코스피엔 강도 v2·개선 AI 점수가 없어 두 유니버스 모두 거래대금 순으로 통일.
#   결과·대시보드에 그대로 적어 '강도 v2 매매인지 개선 AI 매매인지' 헷갈리지 않게 한다.
SELECTION = "거래대금 순(강도 v2·개선 AI 미사용)"


def _cost_pct(costs, date):
    tax = (costs.get("tax_by_year") or {}).get(str(date)[:4], costs.get("tax_pct", 0.20))
    return 2 * costs.get("fee_pct", 0.015) + 2 * costs.get("slip_pct", 0.05) + tax


def _load_names():
    p = os.path.join(HERE, "name_cache.csv")
    names, mkts = {}, {}
    if os.path.exists(p):
        try:
            d = pd.read_csv(p, dtype={"code": str}, encoding="utf-8-sig")
            d["code"] = d["code"].astype(str).str.zfill(6)
            names = dict(zip(d["code"], d["name"].astype(str)))
            if "market" in d.columns:
                mkts = dict(zip(d["code"], d["market"].astype(str)))
        except Exception as e:
            print(f"[warn] name_cache.csv 읽기 실패: {e}")
    return names, mkts


def build_signals(strat_objs, df, costs, start, log=print):
    """{engine: {entry_date: [(code, tv_score), ...]}} — 엔진 백테스트의 '진입'만 쓴다(청산은 장부가 직접 판정)."""
    out = {}
    for eng, s in strat_objs.items():
        t1 = time.time()
        try:
            trades = s.backtest(df.copy(), costs) or []
        except Exception as e:
            log(f"    [warn] {eng}: 백테스트 오류 — 이 전략 신호 없음 ({e})")
            trades = []
        by = defaultdict(list)
        for t in trades:
            if str(t.entry_date) >= start:
                by[str(t.entry_date)].append((str(t.code).zfill(6), float(t.score or 0)))
        out[eng] = by
        gc.collect()
        log(f"    {eng}: {start} 이후 진입 신호 {sum(len(v) for v in by.values()):,}건 ({time.time() - t1:.0f}s)")
    return out


def simulate(acc_view, signals, px, cal, costs, capital, names, mkts, kospi_codes, acc_label, uni_label):
    """하루씩 장부를 굴린다 → (trades, equity rows)."""
    prio = list(acc_view["priority"])                      # 라이브 이름, 우선순위 순
    eng_of = acc_view["engine"]
    slots = acc_view["slots"]
    pool = acc_view.get("slot_mode") == "pool"
    stop, take, hold = acc_view["stop"], acc_view["take"], acc_view["holding"]
    cap = acc_view.get("cap") or {}
    cash = float(capital)
    pos = {}                                               # code → dict
    trades, eq = [], []
    last_close = {}
    idx = {d: i for i, d in enumerate(cal)}

    def market_of(code):
        if code in kospi_codes:
            return "코스피"
        m = mkts.get(code, "")
        return "코스피" if m.upper().startswith("KOSPI") else ("코스닥" if m else "코스닥")

    def close_pos(code, d, price, reason):
        nonlocal cash
        p = pos.pop(code)
        gross = p["qty"] * (price - p["entry_px"])
        cost = p["qty"] * p["entry_px"] * _cost_pct(costs, d) / 100
        cash += p["qty"] * price - cost
        trades.append({
            "계좌": acc_label, "유니버스": uni_label, "선정": SELECTION, "전략": p["strategy"], "종목코드": code,
            "종목명": names.get(code, ""), "시장": market_of(code),
            "신호일": p["signal_date"], "매수일": p["entry_date"], "매수가": round(p["entry_px"], 2), "수량": p["qty"],
            "매수금액": round(p["qty"] * p["entry_px"]), "매도일": d, "매도가": round(price, 2), "청산사유": reason,
            "보유일": idx[d] - idx[p["entry_date"]] + 1,
            "수익률%": round((price / p["entry_px"] - 1) * 100 - _cost_pct(costs, d), 2),
            "손익(원)": round(gross - cost),
        })

    for i, d in enumerate(cal):
        day = px.get(d, {})
        # ── 1) 아침 매수(시가) — 오늘 매도대금은 아직 못 씀 ─────────────────────────────
        held_by = defaultdict(int)
        for p in pos.values():
            held_by[p["strategy"]] += 1
        if pool:
            plan = [(None, POOL_MAX - len(pos))]
        else:
            plan = [(ln, max(0, slots.get(ln, 0) - held_by[ln])) for ln in prio]
        total_free = sum(max(0, a) for _, a in plan)
        if pool:
            cands_all = []
            for ln in prio:
                for code, sc in signals.get(eng_of[ln], {}).get(d, []):
                    cands_all.append((sc, ln, code))
            cands_all.sort(key=lambda x: -x[0])
            groups = [(None, POOL_MAX - len(pos), [(ln, code) for _, ln, code in cands_all])]
        else:
            groups = []
            for ln, avail in plan:
                c = sorted(signals.get(eng_of[ln], {}).get(d, []), key=lambda x: -x[1])
                groups.append((ln, avail, [(ln, code) for code, _ in c]))
        placed = 0
        for _, avail, cands in groups:
            n_this = 0
            for ln, code in cands:
                if n_this >= avail or placed >= total_free:
                    break
                if code in pos:
                    continue
                bar = day.get(code)
                if not bar or not bar[0] or bar[0] <= 0:
                    continue
                o = bar[0]
                budget = cash / max(1, total_free - placed)
                if ln in cap:
                    used = sum(p["qty"] * p["entry_px"] for p in pos.values() if p["strategy"] == ln)
                    budget = min(budget, max(0.0, cap[ln] - used))
                qty = int(budget // o)
                if qty < 1 or qty * o < MIN_ORDER:
                    continue
                cash -= qty * o
                prev = cal[i - 1] if i > 0 else d
                pos[code] = {"strategy": ln, "entry_date": d, "entry_px": o, "qty": qty,
                             "signal_date": prev, "exit_idx": i + int(hold.get(ln, 20)) - 1}
                n_this += 1
                placed += 1
        # ── 2) 장중·마감 청산: 익절(고가) → 손절(종가) → 만기(종가) ─────────────────────
        for code in list(pos):
            p = pos[code]
            bar = day.get(code)
            if not bar:
                continue                                      # 거래정지 등 — 다음 거래일로
            o, h, c = bar
            if c and c > 0:
                last_close[code] = c
            tk, st = take.get(p["strategy"]), stop.get(p["strategy"])
            if tk is not None and h and h >= p["entry_px"] * (1 + tk):
                close_pos(code, d, p["entry_px"] * (1 + tk), f"익절(+{tk * 100:.0f}%)")
            elif st is not None and c and c <= p["entry_px"] * (1 + st):
                close_pos(code, d, c, f"손절({st * 100:.0f}%)")
            elif i >= p["exit_idx"] and c and c > 0:
                close_pos(code, d, c, "만기")
        mv = sum(p["qty"] * last_close.get(code, p["entry_px"]) for code, p in pos.items())
        eq.append({"계좌": acc_label, "유니버스": uni_label, "날짜": d, "현금": round(cash), "평가금액": round(mv),
                   "총자산": round(cash + mv), "보유종목수": len(pos)})

    d = cal[-1]
    for code, p in pos.items():                              # 아직 보유 중 — 마지막 종가로 평가만
        lc = last_close.get(code, p["entry_px"])
        trades.append({
            "계좌": acc_label, "유니버스": uni_label, "선정": SELECTION, "전략": p["strategy"], "종목코드": code,
            "종목명": names.get(code, ""), "시장": market_of(code),
            "신호일": p["signal_date"], "매수일": p["entry_date"], "매수가": round(p["entry_px"], 2), "수량": p["qty"],
            "매수금액": round(p["qty"] * p["entry_px"]), "매도일": "", "매도가": round(lc, 2), "청산사유": "보유중(평가)",
            "보유일": idx[d] - idx[p["entry_date"]] + 1,
            "수익률%": round((lc / p["entry_px"] - 1) * 100, 2),
            "손익(원)": round(p["qty"] * (lc - p["entry_px"])),
        })
    return trades, eq


def summarize(trades, eq, capital):
    rows = []
    tdf, edf = pd.DataFrame(trades), pd.DataFrame(eq)
    if edf.empty:
        return pd.DataFrame()
    for (acc, uni), e in edf.groupby(["계좌", "유니버스"], sort=False):
        t = tdf[(tdf["계좌"] == acc) & (tdf["유니버스"] == uni)] if not tdf.empty else tdf
        closed = t[t["청산사유"] != "보유중(평가)"] if not t.empty else t
        v = e["총자산"].astype(float)
        mdd = float(((v / v.cummax()) - 1).min() * 100) if len(v) else 0.0
        rows.append({
            "계좌": acc, "유니버스": uni, "선정": SELECTION, "시작": e["날짜"].iloc[0], "끝": e["날짜"].iloc[-1],
            "시작자산": capital, "최종자산": int(v.iloc[-1]), "수익률%": round((v.iloc[-1] / capital - 1) * 100, 2),
            "MDD%": round(mdd, 2), "청산 매매": len(closed),
            "승률%": round((closed["수익률%"] > 0).mean() * 100, 1) if len(closed) else None,
            "평균수익%": round(closed["수익률%"].mean(), 2) if len(closed) else None,
            "보유중": int((t["청산사유"] == "보유중(평가)").sum()) if not t.empty else 0,
            "코스피 매매": int((t["시장"] == "코스피").sum()) if not t.empty else 0,
            "코스닥 매매": int((t["시장"] == "코스닥").sum()) if not t.empty else 0,
        })
    return pd.DataFrame(rows)


def by_strategy(trades):
    t = pd.DataFrame(trades)
    if t.empty:
        return t
    g = t.groupby(["계좌", "유니버스", "전략"])
    out = g.agg(매매=("수익률%", "size"), 승률=("수익률%", lambda x: round((x > 0).mean() * 100, 1)),
                평균수익=("수익률%", lambda x: round(x.mean(), 2)), 손익합=("손익(원)", "sum"),
                코스피=("시장", lambda x: int((x == "코스피").sum()))).reset_index()
    return out.rename(columns={"승률": "승률%", "평균수익": "평균수익%", "손익합": "손익합(원)", "코스피": "코스피 매매"})


def main():
    ap = argparse.ArgumentParser(description="6/30~ 계좌 규칙 재현: 코스닥만 vs 국내 전체")
    ap.add_argument("--accounts", default="kiwoom,kis,kiwoom_real")
    ap.add_argument("--start", default=START)
    ap.add_argument("--capital", type=int, default=CAPITAL0)
    ap.add_argument("--universes", default="kosdaq,all")
    args = ap.parse_args()

    os.chdir(HERE)
    import live_config as LC
    import strategy_engine as SE
    from market_compare import load_universe, KOSPI_DIR

    accs = [a.strip() for a in args.accounts.split(",") if a.strip() in LC.ALL_ACCOUNTS]
    unis = [u.strip() for u in args.universes.split(",") if u.strip() in UNI_LABEL]
    cfg = LC.load()
    views = {a: LC.account(a, cfg) for a in accs}
    engines = {s.name: s for s in SE.ALL_STRATEGIES}

    if "all" in unis:
        kf = sorted(f for f in os.listdir(KOSPI_DIR) if f[:8].isdigit() and f.endswith(".csv")) \
            if os.path.isdir(KOSPI_DIR) else []
        if not kf:
            print(f"[ERROR] {KOSPI_DIR} 에 코스피 일봉이 없습니다 — python backfill_kospi_daily.py --start 20180614 먼저")
            sys.exit(1)
        print(f"[코스피 일봉] {kf[0][:8]} ~ {kf[-1][:8]}")

    names, mkts = _load_names()
    t0 = time.time()
    all_trades, all_eq = [], []
    last_dates = {}
    for u in unis:
        print(f"\n=== [{UNI_LABEL[u]}] 일봉 로딩 ===")
        df = load_universe(u, None, None)
        last_dates[u] = str(df["date"].max())
        kospi_codes = set()
        if u == "all":                                     # 시작일 이후 코스피 파일의 종목코드만 빠르게
            for f in sorted(os.listdir(KOSPI_DIR)):
                if f[:8].isdigit() and f.endswith(".csv") and f[:8] >= args.start:
                    try:
                        kospi_codes |= set(pd.read_csv(os.path.join(KOSPI_DIR, f), usecols=["code"], dtype={"code": str},
                                                       encoding="utf-8-sig")["code"].str.zfill(6))
                    except Exception:
                        pass
        print(f"    {len(df):,}행 · {df['code'].nunique():,}종목 · ~{last_dates[u]}")
        cal = sorted(x for x in df["date"].astype(str).unique() if x >= args.start)
        sub = df[df["date"].astype(str) >= args.start]
        px = defaultdict(dict)
        for code, d, o, h, c in zip(sub["code"].astype(str), sub["date"].astype(str),
                                    sub["open"].astype(float), sub["high"].astype(float), sub["close"].astype(float)):
            px[d][code] = (o, h, c)
        del sub
        # 계좌들이 쓰는 엔진 전략 × 보유일 조합별로 신호를 한 번만 만든다
        need = {}
        for a, v in views.items():
            for ln, eng in v["engine"].items():
                if eng not in engines:
                    print(f"    [warn] {LC.ACCOUNT_LABEL[a]}: 엔진에 없는 전략 {eng} — 건너뜀")
                    continue
                s = copy.copy(engines[eng])
                if hasattr(s, "holding_days"):
                    s.holding_days = int(v["holding"].get(ln, getattr(s, "holding_days", 20)))
                need[eng] = s                                   # 신호(진입)는 보유일과 무관 — 엔진당 1회
        print(f"    신호 만들기: {len(need)}개 전략")
        sigs = build_signals(need, df, SE.DEFAULT_COSTS, args.start)
        del df
        gc.collect()
        for a, v in views.items():
            lab = LC.ACCOUNT_LABEL[a]
            v2 = dict(v)
            v2["priority"] = [ln for ln in v["priority"] if v["engine"][ln] in sigs]
            tr, eq = simulate(v2, sigs, px, cal, SE.DEFAULT_COSTS, args.capital, names, mkts, kospi_codes,
                              lab, UNI_LABEL[u])
            all_trades += tr
            all_eq += eq
            fin = eq[-1]["총자산"] if eq else args.capital
            print(f"    > {lab}: 매매 {len(tr)}건 · 최종 {fin:,}원 ({(fin / args.capital - 1) * 100:+.1f}%)")
        del px, sigs
        gc.collect()

    if len(set(last_dates.values())) > 1:
        print(f"\n[주의] 유니버스별 마지막 날짜가 다릅니다 {last_dates} — 코스피 일봉을 최신까지 채운 뒤 다시 돌리세요.")

    summ = summarize(all_trades, all_eq, args.capital)
    strat = by_strategy(all_trades)
    tdf = pd.DataFrame(all_trades)
    edf = pd.DataFrame(all_eq)
    if not tdf.empty:
        tdf = tdf.sort_values(["계좌", "유니버스", "매수일", "전략"])

    print(f"\n{'=' * 100}\n요약 — {args.start} ~ (시작 {args.capital:,}원, 선정: {SELECTION})\n{'=' * 100}")
    if not summ.empty:
        with pd.option_context("display.width", 200, "display.max_columns", 30):
            print(summ.to_string(index=False))
    if not strat.empty:
        print("\n[전략별]")
        with pd.option_context("display.width", 200, "display.max_columns", 30):
            print(strat.to_string(index=False))

    os.makedirs("results", exist_ok=True)
    stamp = f"{datetime.now():%Y%m%d}"
    out = os.path.join("results", f"universe_replay_{stamp}.xlsx")
    try:
        import openpyxl  # noqa: F401
        tmp = out + ".tmp.xlsx"
        with pd.ExcelWriter(tmp, engine="openpyxl") as w:
            summ.to_excel(w, sheet_name="요약", index=False)
            strat.to_excel(w, sheet_name="전략별", index=False)
            tdf.to_excel(w, sheet_name="매매내역", index=False)
            edf.to_excel(w, sheet_name="일별자산", index=False)
        os.replace(tmp, out)
        print(f"\n저장: {out}")
    except ImportError:
        for nm, d in (("요약", summ), ("전략별", strat), ("매매내역", tdf), ("일별자산", edf)):
            p = os.path.join("results", f"universe_replay_{stamp}_{nm}.csv")
            d.to_csv(p, index=False, encoding="utf-8-sig")
        print("\n저장: results/universe_replay_*_{요약,전략별,매매내역,일별자산}.csv (openpyxl 없음)")
    save_latest_json(summ, strat, tdf, edf, args, last_dates)
    print(f"(총 {(time.time() - t0) / 60:.0f}분) — 강도/AI 필터·장중 손절은 반영 안 됨: 실제 계좌 성적과 다를 수 있습니다.")


def _records(df):
    return json.loads(df.to_json(orient="records", force_ascii=False)) if df is not None and not df.empty else []


def save_latest_json(summ, strat, tdf, edf, args, last_dates, path=os.path.join("results", "universe_replay_latest.json")):
    """[2026-12-07] 대시보드 '국내 전체 확장 검증' 패널용."""
    doc = {"generated": datetime.now().strftime("%Y-%m-%d %H:%M"), "start": args.start, "capital": args.capital,
           "last_dates": last_dates, "selection": SELECTION,
           "note": "지금 설정으로 재현 · 강도/AI 미사용(거래대금 순) · 손절 종가 기준 · 왕복 0.33%",
           "summary": _records(summ), "by_strategy": _records(strat), "trades": _records(tdf), "equity": _records(edf)}
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False)
    os.replace(tmp, path)


if __name__ == "__main__":
    main()
