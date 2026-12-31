# -*- coding: utf-8 -*-
"""
real_mix_check.py — [§183] 본계좌 전략 구성 점검: 각 전략이 합친 계좌에 보탬이 되나. 주문 없음 · 읽기만.

  python real_mix_check.py            # → db/real_mix/report.md · result.json
  python real_mix_check.py --force    # 무거운 작업 시간 제한 무시

왜: 전략 하나씩 칸 1~3개로 따로 돌리면(보유·손익 추천 §175) rsi_reversal 은 연복리 −17% 지만, 합친 계좌(5칸, 지금 설정)는
  +24.1%(2021~, §137 combo_exit_sweep). 1칸짜리 단독 시뮬은 흔들림이 커서 '빼야 하나'를 말해 주지 않는다 →
  합친 계좌에서 **한 전략씩 빼 보고(그 칸은 남은 전략이 나눠 씀)** · **한 전략만 5칸으로** 돌려 비교한다.
계산: combo_exit_sweep 와 같은 엔진(백테스트 → 점수 → 계좌 기준 점수 거르기 → 지금 보유일·손절·익절 → 5칸 공유 풀,
  하루 점수 상위부터, 해마다 새로 시작). 전략별 칸 제한(3/1/1)은 풀 방식이라 따로 안 건다(종전 합친 계좌 탐색과 같음).
판정(미리 정함, 2026-12-29): '빼면' 연복리가 오르고 · 6해 중 4해 이상에서 빼는 쪽이 낫고 · 해 평균 MDD 가 나빠지지 않으면
  → '빼기 검토'. 그 밖은 '유지'. 단 6개 해 비교라 우연이 섞일 수 있어 바로 바꾸지 않고 성적표(§177)로 지켜본다.
[§185] 재무 거르기(지금 전부 + 재무 없음 / 자본잠식(부분) / 둘 다 안 삼): 같은 풀 계좌에서 그 매매를 빼고(빈 칸은 다른 신호가 채움) 비교.
  재무 = 진입일까지 접수된 가장 최근 보고서(fin_trade_check 와 같은 시점 규칙 · 15개월 넘게 묵으면 '재무 없음').
  판정(미리 정함, 2026-12-30): 거르면 연복리↑ · 6해 중 4해↑ · 해 평균 MDD 안 나빠짐 → '거르기 적용', 그 밖 '적용 안 함'.
[§190] 자사주 앞세우기: 신호일까지 7일 안에 자사주 취득 공시(disc_rules.BUY_GOOD)가 있으면 같은 날 후보 맨 앞(점수 +1000).
  신호일 = 진입 전 거래일(후보 날짜들로 근사) — 진입일 당일 공시는 안 봄(미래 정보 없음). 거르기와 겹치면(나쁜 공시도 있음) 앞세우지 않음.
  가짜: 같은 수의 후보를 무작위로 앞세운 계좌 30번.
  판정(미리 정함, 2026-12-30): 연복리가 지금보다 높고 · 무작위로 앞세운 계좌들의 80% 위(상위 20%) → '채택 검토', 그 밖 '보류'.
  python real_mix_check.py --bonus-only   # 이 비교만(전략 빼기·재무 거르기 생략)
[§198] 본계좌 공시 규칙을 기본으로 넣음: 매수 전 거르기(§167, 신호일까지 7일 안 유상증자·결정 철회·전환청구권 행사) +
  보유 중 매도(§179, 신호일 뒤 전환청구권 행사·결정 철회 공시 → 다음 거래일 종가). 실제 본계좌와 같게 — 종전 결과(§183~§190)는 없이 계산.
  python real_mix_check.py --no-disc      # 종전처럼 공시 규칙 없이
[§198] 후보 넣어 보기(--cand, 참고용): §197 꾸준함 검사에서 흔들기 p10 > 0 이었던 전략(결과를 보고 고른 것 — 판정 아님, 참고)을
  ⒜ 지금 3전략에 더하기 ⒝ 본계좌 전략 하나와 바꾸기. 대조: 본계좌에 없는 '모든' 전략을 같은 방식으로 더하기·바꾸기 → 후보가 그중 몇 % 위인가.
  후보·대조 전략 설정 = 본계좌에서 그 전략을 고르면 처음 들어가는 값(real_exit_sweep.all_rows: 기본 기준 점수·엔진 기본 보유일·손절·익절 없음).
  참고 기준(미리 정함, 2026-12-31): 연복리가 지금보다 높고 · 같은 방식 전체의 80% 위 → '지켜볼 만함', 그 밖 '근거 없음'.
  python real_mix_check.py --cand         # 59개 전략 백테스트가 더 필요해 20~40분 더
"""
import json
import os
import sys
import time
from datetime import datetime

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

OUT_DIR = os.path.join(HERE, "db", "real_mix")
MIN_BETTER_YEARS = 4


PLACEBO_N = 30          # [§186] 같은 수를 무작위로 뺀 계좌를 몇 번 — 풀 계좌가 몇 건 차이에 얼마나 흔들리는지(기준선)
FIN_FILTERS = {"재무 없음 거르기": ("재무없음",), "자본잠식(부분) 거르기": ("자본잠식(부분)",),
               "재무 없음·자본잠식 거르기": ("재무없음", "자본잠식(부분)")}


def fin_flags(codes, dates, fin=None):
    """[§185] (종목, 진입일) → {플래그: 같은 길이 bool 배열}. 진입일까지 접수된 가장 최근 보고서 기준."""
    import pandas as pd
    import fin_trade_check as FT
    keys = pd.DataFrame({"code": [str(c).zfill(6) for c in codes], "sig_date": [str(int(d)) for d in dates]})
    u = keys.drop_duplicates().reset_index(drop=True)
    fin = FT.load_fin() if fin is None else fin
    m = FT.label(FT.attach(u, FT.point_in_time(fin)))
    out = {}
    for f in {x for v in FIN_FILTERS.values() for x in v}:
        hit = set(map(tuple, m.loc[m["g_" + f], ["code", "sig_date"]].astype(str).to_numpy()))
        out[f] = np.array([(c, d) in hit for c, d in zip(keys["code"], keys["sig_date"])], bool)
    return out


BONUS_TOP = 80          # [§190] 무작위로 앞세운 계좌들의 몇 % 위여야 하나


def signal_dates(entries):
    """진입일 → 바로 전 거래일(후보 진입일들의 날짜 목록으로 근사). 첫날은 하루 전 달력일."""
    e = np.asarray(entries, np.int64)
    days = np.unique(e)
    i = np.searchsorted(days, e, side="left") - 1
    from datetime import datetime as _dt, timedelta as _td
    out = np.where(i >= 0, days[np.clip(i, 0, None)], 0)
    for k in np.flatnonzero(out == 0):
        out[k] = int((_dt.strptime(str(e[k]), "%Y%m%d") - _td(days=1)).strftime("%Y%m%d"))
    return out


def buyback_flags(codes, entries, events):
    """[§190] (종목, 진입일) → 자사주 앞세우기 대상 bool(나쁜 공시가 같이 있으면 제외 — disc_rules.Rules.buy 점수 +1)."""
    import disc_rules as DR
    R = DR.Rules(events or {})
    sig = signal_dates(entries)
    memo = {}
    out = np.zeros(len(sig), bool)
    for k, (c, d) in enumerate(zip(codes, sig)):
        key = (str(c).zfill(6), int(d))
        if key not in memo:
            memo[key] = R.buy(key[0], str(key[1]))[0] > 0
        out[k] = memo[key]
    return out


def run_variant(CX, data, grids, rows, slots, keep, drop_mask_fn=None, bonus_mask_fn=None):
    """keep 전략만 남긴 풀 계좌 → {해: (수익%, MDD%, 매매 수)}. drop_mask_fn(code, entry) → True 면 그 매매는 안 삼.
    [§190] bonus_mask_fn(code, entry) → True 면 같은 날 맨 앞(점수 +1000)."""
    sub = [r for r in rows if r["engine"] in keep]
    f = CX._fixed_arrays(data, grids, sub, None)
    if drop_mask_fn is not None and len(f[0]):
        k = ~drop_mask_fn(f[2], f[0])
        f = tuple(a[k] for a in f)
    if bonus_mask_fn is not None and len(f[0]):
        b = bonus_mask_fn(f[2], f[0])
        f = (f[0], f[1], f[2], f[3], np.where(b, np.nan_to_num(f[4].astype(float), nan=0.0) + 1000.0, f[4]))
    dummy = CX.HoldData([], np.array([]), {}, [None], [None])
    return CX.Pool(f, dummy, slots).run(np.array([], np.int64), np.array([], float))


def judge(base, drop):
    """빼기 판정(미리 정함): 연복리↑ · 4/6해↑ · 해 평균 MDD 안 나빠짐."""
    ys = sorted(set(base["years"]) & set(drop["years"]))
    better = sum(drop["years"][y] > base["years"][y] for y in ys)
    ok = drop["cagr"] > base["cagr"] and better >= MIN_BETTER_YEARS and drop["mdd"] >= base["mdd"]
    return ("빼기 검토" if ok else "유지"), f"{better}/{len(ys)}"


def bonus_check(CX, data, grids, rows, slots, names, events=None, placebo_n=PLACEBO_N, log=print):
    """[§190] 지금 vs 자사주 앞세우기 vs 같은 수 무작위 앞세우기."""
    import disc_rules as DR
    allf = CX._fixed_arrays(data, grids, rows, None)
    if events is None:
        events = DR.load_events(f"{CX.FROM_YEAR - 1}1215")
    hit = buyback_flags(allf[2], allf[0], events)
    keys = {(str(c), int(e)) for c, e, h in zip(allf[2], allf[0], hit) if h}

    def _mask(codes, entries, kk=keys):
        return np.array([(str(c), int(e)) in kk for c, e in zip(codes, entries)], bool)
    base = CX._stats(run_variant(CX, data, grids, rows, slots, names))
    res = CX._stats(run_variant(CX, data, grids, rows, slots, names, bonus_mask_fn=_mask))
    res["n_bonus"] = int(len(keys))
    log(f"  지금 + 자사주 앞세우기          연복리 {res['cagr']:+.1f}% · 해 평균 MDD {res['mdd']:+.1f}% · 앞세운 후보 {len(keys):,}/{len(allf[0]):,}")
    allk = [(str(c), int(e)) for c, e in zip(allf[2], allf[0])]
    rng = np.random.default_rng(190)
    cg = []
    for _ in range(int(placebo_n)):
        rk = {allk[i] for i in rng.choice(len(allk), size=len(keys), replace=False)} if keys else set()
        cg.append(CX._stats(run_variant(CX, data, grids, rows, slots, names,
                                        bonus_mask_fn=lambda codes, entries, rk=rk: np.array(
                                            [(str(c), int(e)) in rk for c, e in zip(codes, entries)], bool)))["cagr"])
    cg = np.array(cg, float)
    rank = float((cg < res["cagr"]).mean() * 100) if len(cg) else float("nan")
    ys = sorted(set(base["years"]) & set(res["years"]))
    better = sum(res["years"][y] > base["years"][y] for y in ys)
    ok = res["cagr"] > base["cagr"] and rank >= BONUS_TOP
    v = {"verdict": "채택 검토" if ok else "보류", "cagr": res["cagr"], "cagr_base": base["cagr"], "mdd": res["mdd"],
         "mdd_base": base["mdd"], "better_years": f"{better}/{len(ys)}", "n_bonus": len(keys), "n_cand": int(len(allf[0])),
         "years": res["years"], "years_base": base["years"],
         "placebo": {"n": int(len(cg)), "mean": round(float(cg.mean()), 1) if len(cg) else None,
                     "p10": round(float(np.percentile(cg, 10)), 1) if len(cg) else None,
                     "p90": round(float(np.percentile(cg, 90)), 1) if len(cg) else None, "rank_pct": round(rank, 0)}}
    log(f"    무작위로 같은 수 앞세우기 {len(cg)}번: 연복리 평균 {v['placebo']['mean']:+.1f}% "
        f"(10~90% {v['placebo']['p10']:+.1f}~{v['placebo']['p90']:+.1f}%) · 자사주 앞세우기는 무작위의 {rank:.0f}% 위 → {v['verdict']}")
    return v


CAND_TOP = 80          # [§198] 후보가 '같은 방식 전체'의 몇 % 위여야 '지켜볼 만함'


def robust_candidates(path=None):
    """[§198] §197 결과에서 흔들기 p10 > 0 인 전략(p10 높은 순)."""
    path = path or os.path.join(HERE, "db", "strategy_robust", "result.json")
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return []
    rows = [r for r in d.get("rows") or [] if (r.get("p10") or -1) > 0 and not r.get("real")]
    return [r["strategy"] for r in sorted(rows, key=lambda r: -r["p10"])]


def candidate_check(CX, data, grids, rows_all, slots, names, cands, base, log=print):
    """[§198] 더하기·바꾸기 — 후보 vs 본계좌에 없는 모든 전략(대조)."""
    others = [r["engine"] for r in rows_all if r["engine"] not in names and any(k[0] == r["engine"] for k in data)]
    add, swap = {}, {n: {} for n in names}
    for o in others:
        add[o] = CX._stats(run_variant(CX, data, grids, rows_all, slots, names + [o]))
        for n in names:
            swap[n][o] = CX._stats(run_variant(CX, data, grids, rows_all, slots, [x for x in names if x != n] + [o]))
    log(f"  [후보] 대조 전략 {len(others)}개 · 더하기 연복리 가운데 {np.median([v['cagr'] for v in add.values()]):+.1f}%")

    def _rank(dist, c):
        v = [x["cagr"] for k, x in dist.items() if k != c]
        return round(float(np.mean([x < dist[c]["cagr"] for x in v]) * 100), 0) if v else None

    def _better(a):
        ys = sorted(set(a["years"]) & set(base["years"]))
        return f"{sum(a['years'][y] > base['years'][y] for y in ys)}/{len(ys)}"
    out = {"others": len(others), "add_median": round(float(np.median([v["cagr"] for v in add.values()])), 1) if add else None,
           "cands": {}}
    for c in cands:
        if c not in add:
            log(f"  [후보] {c}: 백테스트 없음 — 건너뜀")
            continue
        a = add[c]
        ra = _rank(add, c)
        e = {"add": dict(a, rank_pct=ra, better_years=_better(a),
                         verdict="지켜볼 만함" if a["cagr"] > base["cagr"] and (ra or 0) >= CAND_TOP else "근거 없음"),
             "swap": {}}
        for n in names:
            w = swap[n][c]
            rw = _rank(swap[n], c)
            e["swap"][n] = dict(w, rank_pct=rw, better_years=_better(w),
                                verdict="지켜볼 만함" if w["cagr"] > base["cagr"] and (rw or 0) >= CAND_TOP else "근거 없음")
        out["cands"][c] = e
        log(f"  [후보] {c}: 더하기 연복리 {a['cagr']:+.1f}%(전체의 {ra:.0f}% 위) · "
            + " · ".join(f"{n}↔ {e['swap'][n]['cagr']:+.1f}%({e['swap'][n]['rank_pct']:.0f}%)" for n in names))
    return out


def run(rows=None, slots=None, data=None, grids=None, log=print, fin=None, placebo_n=PLACEBO_N, events=None, bonus_only=False,
        disc=True, cand=False, cands=None):
    import combo_exit_sweep as CX
    import disc_rules as DR
    t0 = time.time()
    if rows is None:
        rows, slots = CX.real_setup()
    names = [r["engine"] for r in rows]
    rows_all = rows
    if cand:
        import real_exit_sweep as RX
        rows_all = rows + [r for r in RX.all_rows() if r["engine"] not in names]
    rules = None
    if disc:
        if events is None:
            events = DR.load_events(f"{CX.FROM_YEAR - 1}1215")
        rules = DR.Rules(events)
    if data is None:
        from strategies.daily_loader import load_macro_daily
        df_full = load_macro_daily()
        df_full["date"] = df_full["date"].astype(str)
        df_full["code"] = df_full["code"].astype(str).str.zfill(6)
        df = df_full[df_full["date"] >= f"{CX.FROM_YEAR - 3}0101"].reset_index(drop=True)
        ctx = {"df_full": df_full} if any(r["kind"] == "ai" for r in rows_all) else {}
        log(f"[1] 백테스트·점수 — {len(rows_all)}개 전략 · 지금 보유일 · 합친 계좌 {slots}칸 · 공시 규칙 {'넣음' if rules else '없음'}")
        data, grids = {}, {}
        for r in rows_all:                                    # 전략마다 지금(또는 기본) 보유일 하나만 — 격자 탐색 아님
            d1, g1 = CX.build_all([r], df, ctx, [int(r["hold"])], disc=rules)
            data.update(d1)
            grids.update(g1)
        del df, ctx, df_full
    V = {"지금(전부)": names}
    for n in names:
        V[f"{n} 빼기"] = [x for x in names if x != n]
    for n in names:
        V[f"{n} 만({slots}칸)"] = [n]
    res = {}
    if bonus_only:
        V = {"지금(전부)": names}
    for k, keep in V.items():
        res[k] = CX._stats(run_variant(CX, data, grids, rows, slots, keep))
        log(f"  {k:28s} 연복리 {res[k]['cagr']:+.1f}% · 해 평균 MDD {res[k]['mdd']:+.1f}% · 해마다 {res[k]['years']}")
    bonus_v = None
    try:                       # [§190] 자사주 앞세우기
        bonus_v = bonus_check(CX, data, grids, rows, slots, names, events, placebo_n, log)
    except Exception as e:
        log(f"[warn] 자사주 앞세우기 계산 실패(나머지는 그대로): {type(e).__name__}: {e}")
    try:                       # [§185] 재무 거르기
        if bonus_only:
            raise StopIteration
        allf = CX._fixed_arrays(data, grids, rows, None)
        flags = fin_flags(allf[2], allf[0], fin)
        bad_keys = {}
        for nm, fl in FIN_FILTERS.items():
            bad = np.zeros(len(allf[0]), bool)
            for f in fl:
                bad |= flags[f]
            bad_keys[nm] = {(str(c), int(e)) for c, e, b in zip(allf[2], allf[0], bad) if b}

            def _mask(codes, entries, bk=bad_keys[nm]):
                return np.array([(str(c), int(e)) in bk for c, e in zip(codes, entries)], bool)
            k = f"지금 + {nm}"
            res[k] = CX._stats(run_variant(CX, data, grids, rows, slots, names, _mask))
            res[k]["n_dropped"] = int(bad.sum())
            log(f"  {k:28s} 연복리 {res[k]['cagr']:+.1f}% · 해 평균 MDD {res[k]['mdd']:+.1f}% · 뺀 후보 {int(bad.sum()):,}/{len(bad):,}")
            if placebo_n:          # [§186] 같은 수를 무작위로 뺀 계좌 — 이 거르기가 '아무거나 그만큼 뺀 것'보다 나은가
                rng = np.random.default_rng(185)
                keys_all = [(str(c), int(e)) for c, e in zip(allf[2], allf[0])]
                cg = []
                for _ in range(int(placebo_n)):
                    pick = rng.choice(len(keys_all), size=int(bad.sum()), replace=False)
                    rk = {keys_all[i] for i in pick}
                    cg.append(CX._stats(run_variant(CX, data, grids, rows, slots, names,
                                                    lambda codes, entries, rk=rk: np.array(
                                                        [(str(c), int(e)) in rk for c, e in zip(codes, entries)], bool)))["cagr"])
                cg = np.array(cg, float)
                res[k]["placebo"] = {"n": len(cg), "mean": round(float(cg.mean()), 1), "p10": round(float(np.percentile(cg, 10)), 1),
                                     "p90": round(float(np.percentile(cg, 90)), 1),
                                     "rank_pct": round(float((cg < res[k]["cagr"]).mean() * 100), 0)}
                log(f"    무작위로 같은 수 빼기 {len(cg)}번: 연복리 평균 {cg.mean():+.1f}% (10~90% {np.percentile(cg, 10):+.1f}~"
                    f"{np.percentile(cg, 90):+.1f}%) · 이 거르기는 무작위의 {res[k]['placebo']['rank_pct']:.0f}% 위")
    except StopIteration:
        pass
    except Exception as e:
        log(f"[warn] 재무 거르기 계산 실패(나머지는 그대로): {type(e).__name__}: {e}")
    base = res["지금(전부)"]
    cand_v = None
    if cand:
        try:
            cand_v = candidate_check(CX, data, grids, rows_all, slots, names, cands if cands is not None else robust_candidates(),
                                     base, log)
        except Exception as e:
            log(f"[warn] 후보 넣어 보기 실패(나머지는 그대로): {type(e).__name__}: {e}")
    verdicts = {}
    for n in ([] if bonus_only else names):
        v, b = judge(base, res[f"{n} 빼기"])
        verdicts[n] = {"verdict": v, "better_years": b, "cagr_drop": res[f"{n} 빼기"]["cagr"], "cagr_base": base["cagr"]}
    fin_v = {}
    for nm in FIN_FILTERS:
        k = f"지금 + {nm}"
        if k in res:
            v, b = judge(base, res[k])
            fin_v[nm] = {"verdict": "거르기 적용" if v == "빼기 검토" else "적용 안 함", "better_years": b,
                         "cagr": res[k]["cagr"], "cagr_base": base["cagr"], "mdd": res[k]["mdd"], "mdd_base": base["mdd"],
                         "n_dropped": res[k].get("n_dropped"), "placebo": res[k].get("placebo")}
    out = {"made": datetime.now().strftime("%Y-%m-%d %H:%M"), "slots": slots, "from_year": CX.FROM_YEAR, "fin_verdicts": fin_v, "bonus": bonus_v, "disc": bool(rules), "candidates": cand_v,
           "rows": [{k: r.get(k) for k in ("engine", "slots", "kind", "th", "hold", "stop", "take")} for r in rows],
           "variants": res, "verdicts": verdicts, "min": round((time.time() - t0) / 60, 1)}
    return out


def report(out):
    L = [f"# 본계좌 전략 구성 점검 — {out['made']}", "",
         f"합친 계좌 {out['slots']}칸 · {out['from_year']}~ · 지금 보유일·손절·익절·기준 점수 그대로 · 공시 규칙(§167 거르기·§179 보유 중 매도) "
         f"{'넣음' if out.get('disc') else '없음'}. 연복리 = 해별 수익의 기하평균, MDD = 해별 MDD 평균.",
         "'빼기' = 그 전략 신호를 안 쓰고 남은 전략이 칸을 나눠 씀. '만' = 그 전략 하나로 전체 칸.", "",
         "| 구성 | 연복리 | 해 평균 MDD | " + " | ".join(sorted(next(iter(out["variants"].values()))["years"])) + " |",
         "|---|---|---|" + "---|" * len(next(iter(out["variants"].values()))["years"])]
    ys = sorted(next(iter(out["variants"].values()))["years"])
    for k, v in out["variants"].items():
        L.append(f"| {k} | {v['cagr']:+.1f}% | {v['mdd']:+.1f}% | " + " | ".join(f"{v['years'].get(y, 0):+.1f}" for y in ys) + " |")
    L += ["", f"판정(미리 정함): 빼면 연복리↑ · {MIN_BETTER_YEARS}/6해↑ · 해 평균 MDD 안 나빠짐 → '빼기 검토'", ""]
    for n, v in out["verdicts"].items():
        L.append(f"- **{n}**: {v['verdict']} — 빼면 연복리 {v['cagr_base']:+.1f}% → {v['cagr_drop']:+.1f}%, 빼는 쪽이 나은 해 {v['better_years']}")
    if out.get("fin_verdicts"):
        L += ["", "## [§185] 재무 거르기 — 판정(미리 정함): 거르면 연복리↑ · 4/6해↑ · 해 평균 MDD 안 나빠짐 → '거르기 적용'", ""]
        for n, v in out["fin_verdicts"].items():
            L.append(f"- **{n}**: {v['verdict']} — 연복리 {v['cagr_base']:+.1f}% → {v['cagr']:+.1f}% · MDD {v['mdd_base']:+.1f}% → "
                     f"{v['mdd']:+.1f}% · 거르는 쪽이 나은 해 {v['better_years']} · 뺀 후보 {v.get('n_dropped')}건")
            pl = v.get("placebo")
            if pl:
                L.append(f"  - [§186] 같은 수를 무작위로 뺀 계좌 {pl['n']}번: 연복리 평균 {pl['mean']:+.1f}% (10~90% {pl['p10']:+.1f}~{pl['p90']:+.1f}%)"
                         f" — 이 거르기는 무작위의 {pl['rank_pct']:.0f}% 위(50%↑면 '아무거나 뺀 것'보다 나음)")
    cv = out.get("candidates")
    if cv:
        L += ["", f"## [§198] 후보 넣어 보기(참고 — 후보는 §197 결과를 보고 고름) · 대조 = 본계좌에 없는 전략 {cv['others']}개 전부를 같은 방식으로",
              f"참고 기준(미리 정함): 연복리 > 지금 · 같은 방식 전체의 {CAND_TOP}% 위 → '지켜볼 만함'. 더하기 연복리 가운데 {cv.get('add_median')}%", "",
              "| 후보 | 방식 | 연복리 | 해 평균 MDD | 전체 중 위치 | 나은 해 | 참고 |", "|---|---|---|---|---|---|---|"]
        for c, e in cv["cands"].items():
            a_ = e["add"]
            L.append(f"| {c} | 더하기 | {a_['cagr']:+.1f}% | {a_['mdd']:+.1f}% | {a_['rank_pct']:.0f}% | {a_['better_years']} | {a_['verdict']} |")
            for n, w in e["swap"].items():
                L.append(f"| {c} | {n} 와 바꾸기 | {w['cagr']:+.1f}% | {w['mdd']:+.1f}% | {w['rank_pct']:.0f}% | {w['better_years']} | {w['verdict']} |")
    bv = out.get("bonus")
    if bv:
        L += ["", f"## [§190] 자사주 앞세우기 — 판정(미리 정함): 연복리↑ · 무작위로 같은 수 앞세운 계좌의 {BONUS_TOP}% 위 → '채택 검토'", "",
              f"- **{bv['verdict']}** — 연복리 {bv['cagr_base']:+.1f}% → {bv['cagr']:+.1f}% · MDD {bv['mdd_base']:+.1f}% → {bv['mdd']:+.1f}% · "
              f"나은 해 {bv['better_years']} · 앞세운 후보 {bv['n_bonus']}/{bv['n_cand']}건",
              f"  - 무작위로 같은 수 앞세우기 {bv['placebo']['n']}번: 연복리 평균 {bv['placebo']['mean']:+.1f}% "
              f"(10~90% {bv['placebo']['p10']:+.1f}~{bv['placebo']['p90']:+.1f}%) — 무작위의 {bv['placebo']['rank_pct']:.0f}% 위",
              "  - 해마다(지금 → 앞세우기): " + " · ".join(f"{y} {bv['years_base'].get(y, 0):+.1f}→{bv['years'][y]:+.1f}" for y in sorted(bv["years"]))]
    return "\n".join(L)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    os.chdir(HERE)
    if "--force" not in argv:
        try:
            import market_calendar as MC
            if MC.heavy_start_blocked():
                print(f"[skip] 무거운 작업 시간 제한 — {MC.heavy_hours_text()} (강행: --force)")
                return 0
        except Exception:
            pass
    try:
        out = run(bonus_only="--bonus-only" in argv, disc="--no-disc" not in argv, cand="--cand" in argv)
    except Exception as e:
        print(f"[ERROR] {type(e).__name__}: {e}")
        return 1
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(os.path.join(OUT_DIR, "result.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    md = report(out)
    with open(os.path.join(OUT_DIR, "report.md"), "w", encoding="utf-8") as f:
        f.write(md)
    print(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
