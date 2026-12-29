# -*- coding: utf-8 -*-
"""
real_exit_sweep.py — 본계좌 전략마다 '보유일 × 손절 × 익절'을 한 번에 탐색한다. (2026-12-09, 설명서 §112)

왜 따로 만들었나
  hold_sweep 은 보유일만(강도 기준·손절·익절 없음), setting_sweep 은 강도·손절·익절만(보유일 고정)을 본다.
  보유일과 손절·익절은 서로 영향을 준다(오래 들고 있으면 손절에 더 자주 걸린다). 그래서 본계좌 설정 그대로
  (전략별 점수 방식·기준 점수·칸 수) 세 가지를 함께 바꿔 본다.

방법
  ① 대상 = 본계좌(kiwoom_real) 전략, 기준 점수·점수 방식(v2/AI)·칸 수는 지금 설정 그대로.
  ② 보유일마다 엔진 백테스트(2021~) → 점수(워크포워드 — 그 해 이전 매매로만 학습) → 기준 미만 제외
     (점수 기록이 없는 신호는 통과·맨 뒤 순서 — 라이브와 같음).
  ③ 손절·익절 재청산(종가 판정 → 다음날 시가, 만기는 상한 — setting_sweep 과 같은 규칙).
  ④ 해마다 따로 칸 단독 자본 시뮬(그 전략 칸 수) → 해별 수익·MDD.
     점수 = 해 평균 수익 + 0.3 × 해 평균 MDD(음수) — setting_sweep 과 같은 균형 점수. 해 평균 매매 10건 미만 조합은 제외.
  ⑤ 고르기 = 이웃 평균 점수(보유일·손절·익절 각각 한 칸 앞뒤) 최고 — 튀는 한 점(운) 대신 넓게 좋은 구간.
  ⑥ 해마다 검증: 해 Y 에 'Y 이전 해만 보고 고른 조합'이 Y 에서 지금 설정보다 나았나.
     권장 = 지금 설정보다 점수가 높고 · 해마다 검증 60% 이상 이김. 아니면 '지금 유지'.
  [§175] ⑤⑥을 반기 단위로: 고르기·검증은 반기별 칸 시뮬(2021H1…) — 비교가 5번 → 11번(우연 구별력↑, 계산 시간은 거의 같음).
     화면 성적(연복리·MDD)은 그대로 해별 시뮬. 같은 조합을 고른 기간(동점)은 비교에서 뺀다.
     권장 = ① 지금보다 점수가 높고 ② 반기마다 검증 WIN_SHARE(70%) 이상 이김(비교 MIN_TESTS 이상)
            ③ 표본 밖을 합친 성적도 지금보다 높고 ④ 고른 조합의 연복리가 플러스. 하나라도 아니면 '지금 유지' + 이유(why).
     전 전략 합계 승률(method) = 이 방법 자체가 동전 던지기(50%)보다 나은지 — exit_reco.json · 화면에 같이 표시.
한계
  과거 기준이다. 익절은 실제로는 장중 지정가(닿으면 그 값)인데 여기선 종가 판정 → 다음날 시가(보수적).
  손절은 실제와 같은 '종가 무렵 판정'에 가깝다. 전략마다 칸 단독 운용(본계좌는 다른 전략과 예수금을 나눠 씀).
실행
  평소: 일요일 AI 파이프라인 [11] 단계(강도 v2 재학습 [7] 뒤)가 자동 실행 — §113
  [§118] python real_exit_sweep.py --all   # 모든 전략 → db/exit_reco.json(본계좌 설정에서 전략 고를 때 추천 요약) — 토요일 13:00 작업
         본계좌 전략만 돌릴 때도 그 전략 추천은 exit_reco.json 에 합쳐진다.
  python real_exit_sweep.py                       # 본계좌 전략 전부
  python real_exit_sweep.py --names gc_for3d --holds 5,10,15,20
저장: results/real_exit_sweep_YYYYMMDD.json · results/real_exit_sweep_YYYYMMDD.csv
"""
import argparse
import copy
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

ACCT = "kiwoom_real"
FROM_YEAR = 2021
HOLDS = [3, 5, 7, 10, 12, 15, 20, 25, 30]
STOPS = [None, -30.0, -25.0, -20.0, -15.0, -10.0, -7.0, -5.0]     # None(손절 없음)이 가장 느슨한 쪽 끝
TAKES = [10.0, 15.0, 20.0, 30.0, 50.0, None]                      # None(익절 없음)이 가장 느슨한 쪽 끝
WIN_SHARE = 0.7          # [§175] 반기 11번 중 8번 — 효과 없는 조합이 우연히 넘을 확률 ≈ 11% (종전 해마다 60% = 5번 중 3번 ≈ 50%)
MIN_TESTS = 6            # [§175] 동점(지난 기간 최고 = 지금 설정) 뺀 비교가 이보다 적으면 판정 근거 부족
PERIOD_NAME = "반기"


def period_of(d):
    """[§175] 진입일 → 반기 꼬리표('2021H1'·'2021H2')."""
    d = str(d)
    return d[:4] + ("H1" if d[4:6] <= "06" else "H2")


def _per_year(periods):
    return 2 if periods and "H" in str(periods[0]) else 1


def _obj(stats, periods):
    """setting_sweep.objective 와 같은 점수(기간 평균 수익 + 0.3 × 기간 평균 MDD) — 최소 매매 수만 기간 길이에 맞춤
    (해 10건 → 반기 5건). 해 단위면 setting_sweep.objective 와 똑같다."""
    import setting_sweep as SW
    v = [stats[y] for y in periods if y in stats]
    if not v:
        return None
    if np.mean([x[2] for x in v]) < SW.MIN_TRADES_YEAR / _per_year(periods):
        return None
    return float(np.mean([x[0] for x in v]) + SW.MDD_W * np.mean([x[1] for x in v]))


def _ord_stops(vals):
    """손절 값들을 느슨한 순서로: 없음 → −30 → … → −5."""
    xs = sorted({float(v) for v in vals if v is not None})
    return ([None] if None in vals else []) + xs


def _ord_takes(vals):
    """익절 값들을 빡빡한 순서로: +10 → … → +50 → 없음."""
    xs = sorted({float(v) for v in vals if v is not None})
    return xs + ([None] if None in vals else [])


def grid(cur_hold, cur_stop, cur_take, holds=None, stops=None, takes=None):
    """격자(지금 설정값 포함)."""
    hs = sorted(set(holds or HOLDS) | {int(cur_hold)})
    ss = _ord_stops(list(stops or STOPS) + [cur_stop])
    ts = _ord_takes(list(takes or TAKES) + [cur_take])
    return hs, ss, ts


def score_threshold_filter(score, th):
    """기준 통과 마스크 — 점수 기록이 없는 신호는 통과(라이브 fail-open)."""
    s = np.asarray(score, float)
    if th is None:
        return np.ones(len(s), bool)
    return np.isnan(s) | (s >= float(th))


def neighbors(hs, ss, ts):
    """조합 → 이웃(보유일·손절·익절 각각 한 칸 앞뒤, 자기 포함) 목록."""
    out = {}
    for i, h in enumerate(hs):
        for j, s in enumerate(ss):
            for k, t in enumerate(ts):
                nb = []
                for a in (i - 1, i, i + 1):
                    for b in (j - 1, j, j + 1):
                        for c in (k - 1, k, k + 1):
                            if 0 <= a < len(hs) and 0 <= b < len(ss) and 0 <= c < len(ts):
                                nb.append((hs[a], ss[b], ts[c]))
                out[(h, s, t)] = nb
    return out


def smoothed(table, nb, years):
    """{조합: 이웃 평균 점수} — 그 조합 자체가 무효(매매 부족)면 None. years = 해 또는 반기 꼬리표."""
    o = {k: _obj(v, years) for k, v in table.items()}
    out = {}
    for k in table:
        if o[k] is None:
            out[k] = None
            continue
        vs = [o[n] for n in nb.get(k, [k]) if n in o and o[n] is not None]
        out[k] = float(np.mean(vs)) if vs else None
    return out, o


def _argmax(d):
    ok = [(v, k) for k, v in d.items() if v is not None]
    if not ok:
        return None
    return max(ok, key=lambda x: x[0])[1]


def choose(table, hs, ss, ts, cur_key, years, htable=None, periods=None):
    """권장 판정 + 기간마다 검증. [§175] htable/periods(반기)가 있으면 고르기·검증은 반기로, 성적 표시는 해별 table 로."""
    import setting_sweep as SW
    T, P = (htable, list(periods)) if htable and periods else (table, list(years))
    pname = PERIOD_NAME if _per_year(P) == 2 else "해"
    nb = neighbors(hs, ss, ts)
    sm, o = smoothed(T, nb, P)
    best = _argmax(sm)
    if best is None:
        return {"status": "판정 불가", "why": "매매가 모자란 조합뿐", "period": pname}
    cur_o = o.get(cur_key)
    wins, tests, ties, pc, cc, oos = 0, 0, 0, 1.0, 1.0, {}
    for i, Y in enumerate(P):
        prev = P[:i]
        if not prev or Y not in T.get(cur_key, {}):
            continue
        pk = _argmax(smoothed(T, nb, prev)[0])
        if pk is None or Y not in T[pk]:
            continue
        rp, rc = T[pk][Y][0], T[cur_key][Y][0]
        pc *= 1 + rp / 100
        cc *= 1 + rc / 100
        oos[Y] = {"pick": list(pk), "pick_ret": round(rp, 1), "cur_ret": round(rc, 1)}
        if pk == cur_key or abs(rp - rc) < 1e-12:    # [§175] 지난 기간 최고가 지금 설정과 같으면 비교 아님(동점)
            ties += 1
            continue
        tests += 1
        wins += int(rp > rc)
    bstats = SW.summarize(table[best]) if best in table else SW.summarize(T[best])
    better = cur_o is None or sm[best] > cur_o + 1e-9
    min_t = MIN_TESTS if pname == PERIOD_NAME else 3
    share = wins / tests if tests else 0.0
    if best == cur_key:
        status, why = "지금 유지", "지금 설정이 탐색 최고 구간"
    elif not better:
        status, why = "지금 유지", "탐색 최고가 지금 설정보다 낫지 않음"
    elif tests < min_t:
        status, why = "지금 유지", f"{pname}마다 검증 비교 {tests}번(동점 {ties}) — {min_t}번 미만이라 근거 부족"
    elif share < WIN_SHARE:
        status, why = "지금 유지", f"{pname}마다 검증 {wins}/{tests} — {WIN_SHARE:.0%} 미만(우연과 구별 안 됨)"
    elif pc <= cc:
        status, why = "지금 유지", f"이긴 {pname}는 많아도 표본 밖 합계가 지금보다 낮음({(pc - 1) * 100:+.1f}% vs {(cc - 1) * 100:+.1f}%)"
    elif (bstats.get("cagr") or 0) <= 0:
        status, why = "지금 유지", f"탐색 최고도 손실(연복리 {bstats.get('cagr')}%) — 설정으로 못 살림"
    else:
        status, why = "권장", None
    return {"status": status, "why": why, "period": pname, "best": list(best), "best_stats": bstats,
            "cur": list(cur_key), "cur_stats": SW.summarize(table[cur_key]) if cur_key in table else None,
            "obj_best": round(o[best], 2), "obj_best_smooth": round(sm[best], 2),
            "obj_cur": None if cur_o is None else round(cur_o, 2),
            "wins": f"{wins}/{tests}", "n_wins": wins, "n_tests": tests, "ties": ties,
            "oos_pick": round((pc - 1) * 100, 1), "oos_cur": round((cc - 1) * 100, 1), "oos_years": oos}


def best_where(table, years, pred):
    """조건(pred) 안에서 점수 1위 조합(이웃 평균 아님 — 한 축만 볼 때)."""
    import setting_sweep as SW
    c = {k: SW.objective(v, years) for k, v in table.items() if pred(k)}
    k = _argmax(c)
    return None if k is None else {"key": list(k), "obj": round(c[k], 2), "stats": SW.summarize(table[k])}


def run_strategy(engine, df, th, slots, score_fn, cur, hs, ss, ts, costs=None, log=print):
    """전략 1개 → {table, ...}. score_fn(trades) → 점수 배열(같은 순서). cur = (보유일, 손절, 익절)."""
    import setting_sweep as SW
    from period_backtest import apply_exits, build_panel
    t0 = time.time()
    table, htable, n_by_hold, panel, scache, dayavg = {}, {}, {}, {}, {}, {}
    years_all, periods_all = set(), set()
    for h in hs:
        s = copy.copy(engine)
        s.holding_days = h
        s.name = engine.name
        try:
            trs = [t for t in (s.backtest(df.copy(), costs) or []) if str(t.entry_date) >= f"{FROM_YEAR}0101"]
        except Exception as e:
            log(f"  [{engine.name}] {h}일 백테스트 오류: {type(e).__name__}: {str(e)[:100]}")
            continue
        gc.collect()
        if not trs:
            continue
        keys = [(str(t.entry_date), str(t.code)) for t in trs]
        miss = [i for i, k in enumerate(keys) if k not in scache]
        if miss:                                     # 같은 진입은 보유일이 달라도 점수가 같다(신호일 피처) — 새 진입만 채점
            sc = score_fn([trs[i] for i in miss])
            for i, v in zip(miss, sc):
                scache[keys[i]] = float(v)
        score = np.array([scache[k] for k in keys], float)
        keep = score_threshold_filter(score, th)
        trs = [t for t, m in zip(trs, keep) if m]
        score = score[keep]
        n_by_hold[h] = len(trs)
        if not trs:
            continue
        # [§118] 하루 후보는 점수 상위 2×칸까지만 — year_sim 이 어차피 그만큼만 본다(결과 같음, 재청산이 몇 배 빨라짐:
        #   신호가 하루 수십 개인 전략도 전체 전략 탐색을 몇 시간 안에 끝내려고). 점수 없음(-1)은 맨 뒤.
        sfill = np.where(np.isnan(score), -1.0, score)
        O = pd.DataFrame({"d": [int(t.entry_date) for t in trs], "s": sfill})
        O = O.sort_values(["d", "s"], ascending=[True, False], kind="stable")
        top = np.zeros(len(trs), bool)
        top[O.index[O.groupby("d", sort=False).cumcount().to_numpy() < 2 * int(slots)]] = True
        trs = [t for t, m in zip(trs, top) if m]
        score = score[top]
        need = {str(t.code) for t in trs} - set(panel)
        if need:                                     # 재청산용 가격표 — 매매가 있는 종목만
            panel.update(build_panel(df, need))
        B = pd.DataFrame({"entry_date": np.array([int(t.entry_date) for t in trs], np.int32),
                          "code": [str(t.code) for t in trs], "Y": [str(t.entry_date)[:4] for t in trs],
                          "P": [period_of(t.entry_date) for t in trs],
                          "score": np.where(np.isnan(score), -1.0, score)})
        years_all |= set(B["Y"])
        periods_all |= set(B["P"])
        for st in ss:
            for tk in ts:
                out = apply_exits(trs, panel, st, tk, "close") if (st is not None or tk is not None) else trs
                D = B.assign(exit_date=np.array([int(t.exit_date) for t in out], np.int32),
                             net=np.array([float(t.net_pct) for t in out], float))
                table[(h, st, tk)] = {Y: SW.year_sim(g, slots=slots) for Y, g in D.groupby("Y")}
                htable[(h, st, tk)] = {P: SW.year_sim(g, slots=slots) for P, g in D.groupby("P")}   # [§175] 고르기·검증용
                # [§118] 날 단위 평균 — 그날 후보 평균의 평균(2~3칸 계좌 성적은 신호 평균이 아니라 이것을 따른다, 분석 기록 12-10)
                dayavg[(h, st, tk)] = float(D.groupby("entry_date")["net"].mean().mean())
        log(f"  [{engine.name}] 보유 {h:>2}일: 기준 통과 {n_by_hold[h]:,}건(하루 상위 {2 * int(slots)}개 {len(trs):,}건) · "
            f"조합 {len(ss) * len(ts)} ({time.time() - t0:.0f}s)")
    years = sorted(years_all)
    return {"table": table, "years": years, "htable": htable, "periods": sorted(periods_all), "n_by_hold": n_by_hold, "dayavg": dayavg, "sec": round(time.time() - t0, 1)}


def summarize_engine(name, res, hs, ss, ts, cur, th, slots, kind):
    """결과 요약(json 용)."""
    import setting_sweep as SW
    table, years = res["table"], res["years"]
    cur_key = (int(cur[0]), cur[1], cur[2])
    out = {"engine": name, "kind": kind, "th": th, "slots": slots, "years": years, "n_by_hold": res["n_by_hold"],
           "grid": {"holds": hs, "stops": ss, "takes": ts}, "sec": res["sec"],
           "current": {"hold": cur_key[0], "stop": cur_key[1], "take": cur_key[2],
                       "stats": SW.summarize(table[cur_key]) if cur_key in table else None}}
    out["choice"] = choose(table, hs, ss, ts, cur_key, years, res.get("htable"), res.get("periods"))
    da = res.get("dayavg") or {}
    r2 = lambda v: None if v is None else round(v, 2)   # noqa: E731
    out["current"]["day_avg"] = r2(da.get(cur_key))
    if out["choice"].get("best"):
        out["choice"]["best_day_avg"] = r2(da.get(tuple(out["choice"]["best"])))
    # 한 축씩: 손절·익절 없이 보유일만 / 지금 보유일에서 손절·익절만
    out["hold_only"] = []
    for h in hs:
        k = (h, None, None)
        if k in table:
            o = SW.objective(table[k], years)
            out["hold_only"].append({"hold": h, "obj": None if o is None else round(o, 2), **SW.summarize(table[k])})
    out["best_hold_plain"] = best_where(table, years, lambda k: k[1] is None and k[2] is None)
    out["best_exit_at_cur_hold"] = best_where(table, years, lambda k: k[0] == cur_key[0])
    out["best_hold_by_exit"] = []                     # 손절·익절을 그 보유일에 가장 좋게 맞췄을 때 보유일별 점수
    for h in hs:
        b = best_where(table, years, lambda k, h=h: k[0] == h)
        if b:
            out["best_hold_by_exit"].append(b)
    return out


def _fmt(v):
    return "없음" if v is None else (f"{v:+g}%" if isinstance(v, float) else str(v))


def report(r, log=print):
    name, cur = r["engine"], r["current"]
    thx = "기준 없음" if r["th"] is None else f"≥ {r['th']}"
    log(f"\n{'=' * 92}\n[{name}] 점수 {r['kind']} {thx} · {r['slots']}칸 · {r['years'][0] if r['years'] else '-'}~ "
        f"| 지금: 보유 {cur['hold']}일 · 손절 {_fmt(cur['stop'])} · 익절 {_fmt(cur['take'])}\n{'=' * 92}")
    log("① 손절·익절 없이 보유일만 바꾸면")
    log(f"  {'보유':>4} {'점수':>7} {'연복리%':>8} {'해평균MDD%':>10} {'해매매':>6}  해별 수익%")
    for x in r["hold_only"]:
        mark = "★" if x["hold"] == cur["hold"] else " "
        log(f" {mark}{x['hold']:>3}일 {str(x['obj']):>7} {x['cagr']:>8} {x['mdd']:>10} {x['n_year']:>6}  "
            + " ".join(f"{y}:{v:+.1f}" for y, v in x["yearly"].items()))
    log("② 보유일마다 손절·익절을 가장 좋게 맞추면")
    for b in r["best_hold_by_exit"]:
        h, st, tk = b["key"]
        mark = "★" if h == cur["hold"] else " "
        log(f" {mark}{h:>3}일  손절 {_fmt(st):>6} · 익절 {_fmt(tk):>6} → 점수 {b['obj']:>7} · 연복리 {b['stats']['cagr']}% · "
            f"해평균MDD {b['stats']['mdd']}%")
    c = r["choice"]
    if c.get("best"):
        h, st, tk = c["best"]
        log(f"③ 결론: {c['status']} — 보유 {h}일 · 손절 {_fmt(st)} · 익절 {_fmt(tk)} "
            f"(이웃 평균 점수 {c['obj_best_smooth']}, 지금 설정 점수 {c['obj_cur']})")
        pn = c.get("period", "해")
        log(f"   {pn}마다 검증(그 {pn} 이전만 보고 고른 조합 vs 지금 설정): {c['wins']} 이김(동점 {c.get('ties', 0)} 뺌) · "
            f"누적 {c['oos_pick']}% vs {c['oos_cur']}%" + (f" · 유지 이유: {c['why']}" if c.get("why") else ""))
        for Y, v in c["oos_years"].items():
            p = v["pick"]
            log(f"     {Y}: 고른 조합(보유 {p[0]}일·손절 {_fmt(p[1])}·익절 {_fmt(p[2])}) {v['pick_ret']:+.1f}% vs 지금 {v['cur_ret']:+.1f}%")
    else:
        log(f"③ 결론: {c.get('status')} — {c.get('why', '')}")


def real_rows():
    """본계좌 전략 → [{engine, th, slots, kind, hold, stop, take}] (지금 설정)."""
    import live_config as LC
    A = LC.account(ACCT)
    out = []
    for ln in A["priority"]:
        kind = A["score_by"].get(ln, A.get("strength_version", "v2"))
        th = None if ln in A["exempt"] else A["min_strength_by"].get(ln)
        st = A["stop"].get(ln)
        tk = A["take"].get(ln)
        out.append({"engine": A["engine"][ln], "live": ln, "th": th, "slots": int(A["slots"][ln]), "kind": kind,
                    "hold": int(A["holding"][ln]), "stop": None if st is None else round(st * 100, 1),
                    "take": None if tk is None else round(tk * 100, 1)})
    return out


DEFAULT_SLOTS = 3                         # [§118] 본계좌에 없는 전략은 점검 기본(최대 3종목)으로
ALL_HOLDS = [5, 7, 10, 15, 20, 30]        # [§118] 전체 전략 탐색은 보유일을 줄인다(60개 × 몇 분 — 주말 몇 시간 안에)
RECO_PATH = os.path.join(HERE, "db", "exit_reco.json")


def all_rows():
    """[§118] 모든 전략 → 탐색 행. 본계좌에 있는 전략 = 지금 설정(칸·기준·점수 방식·보유일·손절·익절),
    없는 전략 = 본계좌 기본값(기준 점수·점수 방식)·DEFAULT_SLOTS 칸·엔진 기본 보유일·손절·익절 없음 —
    '본계좌에서 그 전략을 고르면' 처음 들어가는 값과 같게."""
    import live_config as LC
    import strategy_engine as SE
    A = LC.account(ACCT)
    mine = {r["engine"]: r for r in real_rows()}
    out = []
    for st in SE.ALL_STRATEGIES:
        if st.name in mine:
            out.append(dict(mine[st.name], in_account=True))
            continue
        ver = A.get("strength_version", "v2")
        out.append({"engine": st.name, "live": LC.live_name(st.name), "slots": DEFAULT_SLOTS, "kind": ver,
                    "th": float(A.get("min_ai") if ver == "ai" else A.get("min_strength") or 5.0),
                    "hold": int(getattr(st, "holding_days", 0) or 10), "stop": None, "take": None, "in_account": False})
    return out


def reco_entry(r, row):
    """탐색 요약 → 화면용 추천 한 줄(전략 선택 시 보여 줄 것)."""
    c = r.get("choice") or {}
    cur = r.get("current") or {}
    cs = cur.get("stats") or {}
    bs = c.get("best_stats") or {}
    bp = r.get("best_hold_plain") or {}
    best = c.get("best") or [None, None, None]
    return {"engine": r["engine"], "live": row.get("live"), "in_account": bool(row.get("in_account")),
            "kind": r.get("kind"), "th": r.get("th"), "slots": r.get("slots"),
            "status": c.get("status") or "판정 불가", "why": c.get("why"),
            "current": {"hold": cur.get("hold"), "stop": cur.get("stop"), "take": cur.get("take"),
                        "cagr": cs.get("cagr"), "mdd": cs.get("mdd"), "n_year": cs.get("n_year"),
                        "day_avg": cur.get("day_avg")},
            "best": {"hold": best[0], "stop": best[1], "take": best[2], "cagr": bs.get("cagr"), "mdd": bs.get("mdd"),
                     "n_year": bs.get("n_year"), "day_avg": c.get("best_day_avg")},
            "wins": c.get("wins"), "oos_pick": c.get("oos_pick"), "oos_cur": c.get("oos_cur"),
            "period": c.get("period") or "해", "n_wins": c.get("n_wins"), "n_tests": c.get("n_tests"),
            "best_hold_plain": None if not bp else {"hold": bp["key"][0], "cagr": bp["stats"].get("cagr"),
                                                     "mdd": bp["stats"].get("mdd")},
            "years": r.get("years"), "made": datetime.now().strftime("%Y-%m-%d %H:%M")}


def method_check(strategies):
    """[§175] 전 전략 합계 — '지난 기간 최고 조합을 고르는 방법'이 지금 설정을 이긴 비율(동점 뺌). 50% 근처면 동전 던지기.
    반기 검증 결과만 센다(해 단위 옛 결과가 섞여 있으면 뺌)."""
    E = [e for e in (strategies or {}).values() if e.get("period") == PERIOD_NAME and e.get("n_tests")]
    w = sum(int(e.get("n_wins") or 0) for e in E)
    t = sum(int(e.get("n_tests") or 0) for e in E)
    if not t:
        return None
    share = w / t
    se = (0.25 / t) ** 0.5
    return {"wins": w, "tests": t, "share": round(share * 100, 1), "lo95": round((share - 1.96 * se) * 100, 1),
            "hi95": round((share + 1.96 * se) * 100, 1), "strategies": len(E),
            "verdict": "동전 던지기보다 나음" if share - 1.96 * se > 0.5 else "동전 던지기와 구별 안 됨"}


def save_reco(entries, path=None):
    """{live: 추천} 을 db/exit_reco.json 에 합친다(다른 전략의 지난 결과는 그대로 · 원자적 저장)."""
    path = path or RECO_PATH
    cur = {}
    try:
        with open(path, encoding="utf-8") as f:
            cur = json.load(f)
    except Exception:
        cur = {}
    st = cur.get("strategies") or {}
    st.update(entries)
    cur.update({"updated": datetime.now().strftime("%Y-%m-%d %H:%M"), "account": ACCT, "from_year": FROM_YEAR,
                "rule": (f"보유일×손절×익절, {PERIOD_NAME}별 칸 시뮬로 고르기·검증(이웃 평균 최고) · 권장 = 지금보다 점수↑ · "
                         f"{PERIOD_NAME}마다 검증 {WIN_SHARE:.0%} 이상(비교 {MIN_TESTS}번↑) · 표본 밖 합계↑ · 연복리 플러스"),
                "method": method_check(st), "strategies": st})
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cur, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def make_score_fn(engine, kind, df, ctx, log=print):
    """매매 목록 → 워크포워드 점수(v2 / AI). ctx: AI 용 공유 자료(필요할 때 한 번 만듦)."""
    import strength_backtest as SB

    def fn(trs):
        if kind != "ai":
            import strength_model as SM
            if not os.path.exists(SM.train_path(engine)):
                # [§118] 학습표 없는 전략(전체 탐색) — 점수 없이(기준 미적용, 라이브 fail-open 과 같음) 돌리고 표시한다
                ctx.setdefault("no_score", set()).add(engine)
                return np.full(len(trs), np.nan)
        X = SB.trade_features(df, trs, log=lambda *a: None).reset_index(drop=True)
        yrs = [str(t.entry_date)[:4] for t in trs]
        if kind == "ai":
            import ai_model as AIM
            import ai_features as AF
            if "T_all" not in ctx:
                ctx["pan"] = AF.panel(ctx["df_full"])
                ctx["T_all"] = AIM.load_tables(pan=ctx["pan"])
            s, _ = AIM.walk_forward(ctx["T_all"], AF.attach(X, df, pan=ctx["pan"]), yrs, engine)
            return s
        import strength_model as SM
        s, _ = SM.walk_forward(pd.read_pickle(SM.train_path(engine)), X, yrs)
        return s
    return fn


def main():
    ap = argparse.ArgumentParser(description="본계좌 보유일 × 손절 × 익절 탐색")
    ap.add_argument("--names", default=None, help="엔진 전략명(쉼표) — 기본: 본계좌 전략 전부")
    ap.add_argument("--holds", default=None, help="보유일 목록(쉼표)")
    ap.add_argument("--all", action="store_true", help="[§118] 모든 전략(본계좌에서 고를 때 보일 추천) → db/exit_reco.json")
    args = ap.parse_args()

    os.chdir(HERE)
    import strategy_engine as SE
    from strategies.daily_loader import load_macro_daily

    rows = all_rows() if args.all else [dict(r, in_account=True) for r in real_rows()]
    if args.names:
        want = {n.strip() for n in args.names.split(",") if n.strip()}
        rows = [r for r in rows if r["engine"] in want or r["live"] in want]
    smap = {s.name: s for s in SE.ALL_STRATEGIES}
    rows = [r for r in rows if r["engine"] in smap]
    if not rows:
        print("[ERROR] 대상 전략 없음")
        sys.exit(1)
    holds = [int(x) for x in args.holds.split(",")] if args.holds else (ALL_HOLDS if args.all else None)

    t0 = time.time()
    print("[1] 일봉 로딩...")
    df_full = load_macro_daily()
    df_full["date"] = df_full["date"].astype(str)
    df_full["code"] = df_full["code"].astype(str).str.zfill(6)
    df = df_full[df_full["date"] >= f"{FROM_YEAR - 3}0101"].reset_index(drop=True)   # 워밍업 여유만
    ctx = {"df_full": df_full} if any(r["kind"] == "ai" for r in rows) else {}   # AI 점수에만 전체 일봉이 필요
    del df_full
    print(f"    {len(df):,}행 · {df['date'].min()} ~ {df['date'].max()}")

    results = []
    for i, r in enumerate(rows, 1):
        hs, ss, ts = grid(r["hold"], r["stop"], r["take"], holds=holds)
        print(f"[2] ({i}/{len(rows)}) {r['engine']}: 점수 {r['kind']} ≥ {r['th']} · {r['slots']}칸 · 보유 {hs} × "
              f"손절 {len(ss)} × 익절 {len(ts)}", flush=True)
        try:
            kind = "v2" if r["kind"] == "v1" else r["kind"]          # v1 점수는 여기서 못 만든다 → v2 로(표시)
            fn = make_score_fn(r["engine"], kind, df, ctx)
            res = run_strategy(smap[r["engine"]], df, r["th"], r["slots"], fn, (r["hold"], r["stop"], r["take"]),
                               hs, ss, ts, costs=SE.DEFAULT_COSTS)
            if r["engine"] in ctx.get("no_score", ()):
                kind = "점수 없음"
            results.append(summarize_engine(r["engine"], res, hs, ss, ts, (r["hold"], r["stop"], r["take"]),
                                            r["th"], r["slots"], kind))
            if not args.all:
                csv_rows = [{"engine": r["engine"], "hold": k[0], "stop": k[1], "take": k[2], "year": Y,
                             "ret": round(v[0], 2), "mdd": round(v[1], 2), "n": v[2]}
                            for k, yv in res["table"].items() for Y, v in yv.items()]
                results[-1]["_csv"] = csv_rows
            try:                                     # [§118] 전략마다 바로 합쳐 저장(중간에 멈춰도 끝난 것은 남게)
                save_reco({r["live"]: reco_entry(results[-1], r)})
            except Exception as e:
                print(f"  [reco] 저장 실패: {e}")
            if args.all:
                c = results[-1]["choice"]
                print(f"  → {c.get('status')} {c.get('best')} · {c.get('period', '해')}마다 {c.get('wins', '-')} · "
                      f"지금 연복리 {(results[-1]['current'].get('stats') or {}).get('cagr')}%", flush=True)
        except Exception as e:
            print(f"  [{r['engine']}] 실패: {type(e).__name__}: {str(e)[:150]}")
            results.append({"engine": r["engine"], "error": f"{type(e).__name__}: {str(e)[:150]}"})
        gc.collect()

    if not args.all:
        for x in results:
            if "error" not in x:
                report(x)
    else:
        ok = [x for x in results if "error" not in x]
        n_reco = sum(1 for x in ok if (x.get("choice") or {}).get("status") == "권장")
        mc = None
        try:
            with open(RECO_PATH, encoding="utf-8") as f:
                mc = json.load(f).get("method")
        except Exception:
            pass
        mtxt = (f" · 방법 자체 승률 {mc['share']}% (95% {mc['lo95']}~{mc['hi95']}%, {mc['verdict']})" if mc else "")
        msg = (f"🧭 [전 전략 보유일·손절·익절 추천] {len(ok)}/{len(results)}개 갱신 · 바꿀 근거('권장') {n_reco}개{mtxt} · "
               f"{(time.time() - t0) / 60:.0f}분 — 본계좌 설정에서 전략을 고르면 보입니다")
        print("\n" + msg)
        try:
            from notifier import safe_send
            safe_send(msg)
        except Exception:
            pass
        if results and not ok:
            sys.exit(1)
        return

    os.makedirs("results", exist_ok=True)
    stamp = f"{datetime.now():%Y%m%d}"
    csv = [c for x in results for c in x.pop("_csv", [])]
    pd.DataFrame(csv).to_csv(os.path.join("results", f"real_exit_sweep_{stamp}.csv"), index=False, encoding="utf-8-sig")
    out = {"generated": datetime.now().strftime("%Y-%m-%d %H:%M"), "account": ACCT, "from_year": FROM_YEAR,
           "engines": results, "sec": round(time.time() - t0)}
    with open(os.path.join("results", f"real_exit_sweep_{stamp}.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(f"\n저장: results/real_exit_sweep_{stamp}.json · .csv  (총 {time.time() - t0:.0f}초)")
    print("주의: 과거 기준 · 익절은 종가 판정→다음날 시가(실제 장중 지정가보다 보수적) · 전략마다 칸 단독 운용.")
    if results and all("error" in x for x in results):
        sys.exit(1)                                   # 전부 실패 — AI 파이프라인 로그에 [WARN] 이 남게


if __name__ == "__main__":
    main()
