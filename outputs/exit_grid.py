# -*- coding: utf-8 -*-
"""
exit_grid.py — [§198] 전 전략 × 보유일 3~30 × 손절 −5~−26%(0.5% 간격) × 익절 +15~+30%(1% 간격) 전부 — 연휴용 큰 탐색. 주문 없음 · 결과만.

  python exit_grid.py                       # 전 전략(약 10시간) → db/exit_grid.json · results/exit_grid_YYYYMMDD.md · 텔레그램
  python exit_grid.py --names rsi_vol       # 몇 개만
  python exit_grid.py --no-disc             # 공시 규칙 없이

격자: 보유 28 × 손절 44(없음 + −26.0 … −5.0) × 익절 17(+15 … +30 + 없음) = 전략당 20,944 조합(+ 지금 설정값이 격자 밖이면 추가).
장부(전략마다 따로): 엔진 백테스트(2021~) → 점수(지금 방식) → 기준 미만 제외 → 본계좌 공시 규칙(§167 매수 전 거르기 · §179 보유 중
  매도, --no-disc 면 없이) → 하루 상위 2×칸 → 칸 단독 시뮬을 **반기마다 새로 시작**(combo_exit_sweep.Pool by="half").
  손절·익절은 종가 판정 → 다음날 시가(apply_exits mode=close 와 같음, combo_exit_sweep.HoldData 벡터 계산).
  대상·설정 = real_exit_sweep.all_rows(본계좌 전략은 지금 설정 · 나머지는 본계좌 기본값 3칸).
점수 = 기간 평균 수익 + 0.3 × 기간 평균 MDD(반기 평균 매수 5건 미만 무효).
고르는 방식 둘을 반기마다 '그 전 반기들만 보고' 골라 다음 반기에 써 봄(표본 밖) vs 지금 설정:
  peak    = 지난 반기 점수 1등 조합
  plateau = 이웃(보유 ±2일 · 손절 ±1%p · 익절 ±2%p, 5×5×5) 평균이 가장 높은 조합 — 이웃이 60% 이상 있는 칸만(끝 쪽은 튀어서)
판정(미리 정함, 2026-12-31 — hold_scan §196 과 같은 틀):
  · 방법 — 전략별 표본 밖 반기 차이 평균 → 전략·묶음 95% 구간 모두 0 위 '도움' · 모두 아래 '해로움' · 그 밖 '구별 안 됨'.
  · 전략별 — 그 방법이 '도움'일 때만: 반기 검증 70%↑(비교 6번↑) · 표본 밖 합계↑ · 고른 조합 연복리 플러스 → '바꿀 근거 있음'.
  · 설정은 바꾸지 않는다.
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

HOLDS = list(range(3, 31))
STOPS = [round(-26.0 + 0.5 * i, 1) for i in range(43)]          # −26.0 … −5.0
TAKES = [float(x) for x in range(15, 31)]                       # +15 … +30
RADIUS = 2
MIN_NEIGHBOR = 0.6
OUT_PATH = os.path.join(HERE, "db", "exit_grid.json")
METHODS = ("peak", "plateau")
METHOD_NAME = {"peak": "지난 1등 조합", "plateau": "좋은 영역 가운데(이웃 평균)"}


def obj(RET, MDD, N, idx):
    """(H,S,T,P) → (H,S,T) 점수. 반기 평균 매수 MIN_TRADES_YEAR/2 미만은 NaN."""
    import setting_sweep as SW
    if not len(idx):
        return np.full(RET.shape[:3], np.nan)
    o = np.nanmean(RET[..., idx], -1) + SW.MDD_W * np.nanmean(MDD[..., idx], -1)
    o[np.nanmean(N[..., idx], -1) < SW.MIN_TRADES_YEAR / 2] = np.nan
    return o


def smooth(o, r=RADIUS, min_frac=MIN_NEIGHBOR):
    """이웃 평균 — 유효 이웃이 (2r+1)^3 의 min_frac 미만이면 NaN(끝 쪽 튐 방지), 자기 자신이 무효여도 NaN."""
    v = np.nan_to_num(o)
    m = (~np.isnan(o)).astype(float)
    pad = [(r, r)] * 3
    vp, mp = np.pad(v, pad), np.pad(m, pad)
    S, C = np.zeros_like(v), np.zeros_like(v)
    H, Sx, T = o.shape
    for a in range(2 * r + 1):
        for b in range(2 * r + 1):
            for c in range(2 * r + 1):
                S += vp[a:a + H, b:b + Sx, c:c + T]
                C += mp[a:a + H, b:b + Sx, c:c + T]
    with np.errstate(invalid="ignore", divide="ignore"):
        out = S / C
    out[(C < min_frac * (2 * r + 1) ** 3) | np.isnan(o)] = np.nan
    return out


def argmax3(a):
    if a is None or np.all(np.isnan(a)):
        return None
    return tuple(int(i) for i in np.unravel_index(np.nanargmax(a), a.shape))


def pick(RET, MDD, N, idx, method):
    o = obj(RET, MDD, N, idx)
    return argmax3(o if method == "peak" else smooth(o))


def walk(RET, MDD, N, cur, method):
    """반기 i 마다 0..i-1 로 고른 조합 vs 지금 → wins·tests·ties·diff_mean·oos_pick·oos_cur."""
    wins = tests = ties = 0
    diffs, pc, cc = [], 1.0, 1.0
    P = RET.shape[-1]
    for i in range(1, P):
        rc = RET[cur + (i,)]
        if rc != rc:
            continue
        k = pick(RET, MDD, N, list(range(i)), method)
        if k is None:
            continue
        rp = RET[k + (i,)]
        if rp != rp:
            continue
        pc *= 1 + rp / 100
        cc *= 1 + rc / 100
        if k == cur or abs(rp - rc) < 1e-12:
            ties += 1
            continue
        tests += 1
        wins += int(rp > rc)
        diffs.append(rp - rc)
    return {"wins": wins, "tests": tests, "ties": ties, "diff_mean": float(np.mean(diffs)) if diffs else 0.0,
            "oos_pick": round((pc - 1) * 100, 1), "oos_cur": round((cc - 1) * 100, 1)}


def stats_at(RET, MDD, k):
    """반기 연결 연복리(반기마다 새로 시작한 수익을 이어 붙임) · 반기 평균 MDD."""
    r = RET[k]
    r = r[~np.isnan(r)]
    if not len(r):
        return {"cagr": None, "mdd": None}
    comp = float(np.prod(1 + r / 100))
    return {"cagr": round((comp ** (2 / len(r)) - 1) * 100, 1), "mdd": round(float(np.nanmean(MDD[k])), 1)}


def search(r, df, ctx, rules, log=print, holds=None, stops=None, takes=None, backtest=None, score_fn=None):
    """전략 하나 → (RET, MDD, N, periods, grid). 보유일마다 만들고 바로 계산해 메모리를 아낀다."""
    import combo_exit_sweep as CX
    import real_exit_sweep as RX
    import strategy_engine as SE
    from period_backtest import build_panel
    eng, slots = r["engine"], int(r["slots"])
    hs, ss, ts = CX.grid(r["hold"], r["stop"], r["take"], holds or HOLDS, STOPS if stops is None else stops,
                         TAKES if takes is None else takes)
    if score_fn is None:
        kind = "v2" if r["kind"] == "v1" else r["kind"]
        score_fn = RX.make_score_fn(eng, kind, df, ctx, log=log)
    smap = {s.name: s for s in SE.ALL_STRATEGIES}
    empty = (np.array([], np.int64), np.array([], np.int64), np.array([], object), np.array([], float), np.array([], float))
    scache, panel, res, periods = {}, {}, {}, set()
    t0 = time.time()
    for h in hs:
        try:
            if backtest is not None:
                trs = backtest(eng, h)
            else:
                s = copy.copy(smap[eng])
                s.holding_days = h
                s.name = eng
                trs = s.backtest(df.copy(), SE.DEFAULT_COSTS) or []
            trs = [t for t in trs if str(t.entry_date) >= f"{CX.FROM_YEAR}0101"]
        except Exception as e:
            log(f"  [{eng}] {h}일 백테스트 오류: {type(e).__name__}: {str(e)[:100]}")
            continue
        gc.collect()
        if not trs:
            continue
        keys = [(str(t.entry_date), str(t.code)) for t in trs]
        miss = [i for i, k in enumerate(keys) if k not in scache]
        if miss:
            for i, v in zip(miss, score_fn([trs[i] for i in miss])):
                scache[keys[i]] = float(v)
        sc = np.array([scache[k] for k in keys], float)
        keep = RX.score_threshold_filter(sc, r["th"])
        trs = [t for t, m in zip(trs, keep) if m]
        sc = sc[keep]
        need = {str(t.code) for t in trs} - set(panel)
        if need:
            panel.update(build_panel(df, need))
        if rules is not None and trs:
            kp = CX.disc_buy_skip(trs, panel, rules)
            trs = [t for t, m in zip(trs, kp) if m]
            sc = sc[kp]
        if not trs:
            continue
        sf = np.where(np.isnan(sc), -1.0, sc)                     # 하루 상위 2×칸만(Pool 과 같은 가지치기 — 결과 같음, 메모리·속도용)
        O = pd.DataFrame({"d": [int(t.entry_date) for t in trs], "s": sf}).sort_values(["d", "s"], ascending=[True, False], kind="stable")
        top = np.zeros(len(trs), bool)
        top[O.index[O.groupby("d", sort=False).cumcount().to_numpy() < 2 * slots]] = True
        trs = [t for t, m in zip(trs, top) if m]
        sc = sc[top]
        hd = CX.HoldData(trs, sc, panel, ss, ts, rules)
        pool = CX.Pool(empty, hd, slots, by="half")
        for b in range(len(ss)):
            for c in range(len(ts)):
                x, n = hd.outcome(b, c)
                res[(h, b, c)] = pool.run(x, n)
        periods |= set(pool.years)
        del hd, pool
        log(f"  [{eng}] 보유 {h:>2}일 · 후보 {len(trs):,} · 조합 {len(ss) * len(ts)} ({time.time() - t0:.0f}s)", flush=True)
    per = sorted(periods)
    shape = (len(hs), len(ss), len(ts), len(per))
    RET, MDD, N = np.full(shape, np.nan), np.full(shape, np.nan), np.zeros(shape)
    for (h, b, c), out in res.items():
        a = hs.index(h)
        for pi, p in enumerate(per):
            v = out.get(p, (0.0, 0.0, 0))
            RET[a, b, c, pi], MDD[a, b, c, pi], N[a, b, c, pi] = v
    return RET, MDD, N, per, (hs, ss, ts), round(time.time() - t0, 1)


def summarize(r, RET, MDD, N, per, grid_, sec):
    hs, ss, ts = grid_
    cur = (hs.index(int(r["hold"])), ss.index(r["stop"] if r["stop"] is None else float(r["stop"])),
           ts.index(r["take"] if r["take"] is None else float(r["take"])))
    val = lambda k: {"hold": hs[k[0]], "stop": ss[k[1]], "take": ts[k[2]]} if k else None      # noqa: E731
    out = {"engine": r["engine"], "live": r.get("live"), "in_account": bool(r.get("in_account")), "slots": r.get("slots"),
           "th": r.get("th"), "kind": r.get("kind"), "periods": [str(p) for p in per], "sec": sec,
           "current": dict(val(cur), **stats_at(RET, MDD, cur))}
    allp = list(range(len(per)))
    for m in METHODS:
        k = pick(RET, MDD, N, allp, m)
        out[m] = dict(walk(RET, MDD, N, cur, m), pick_now=val(k), **({"pick_stats": stats_at(RET, MDD, k)} if k else {}))
    o = obj(RET, MDD, N, allp)                                   # 참고: 보유일별·손절별 가장 좋은 점수(지도처럼)
    with np.errstate(all="ignore"):
        out["best_by_hold"] = {str(h): (None if np.all(np.isnan(o[a])) else round(float(np.nanmax(o[a])), 2)) for a, h in enumerate(hs)}
        out["best_by_stop"] = {("없음" if s is None else str(s)): (None if np.all(np.isnan(o[:, b])) else round(float(np.nanmax(o[:, b])), 2))
                               for b, s in enumerate(ss)}
    return out


def method_verdict(S, m):
    import rule_lab as RL
    v = [(s["engine"], s[m]["diff_mean"]) for s in S if s.get(m) and s[m]["tests"] >= 3]
    if len(v) < 3:
        return {"verdict": "표본 부족", "n": len(v)}
    a = RL.verdict_over([x for _, x in v])
    fam = {}
    for e, x in v:
        fam.setdefault(RL.family(e), []).append(x)
    f = RL.verdict_over([float(np.mean(x)) for x in fam.values()])
    w = sum(s[m]["wins"] for s in S if s.get(m))
    t = sum(s[m]["tests"] for s in S if s.get(m))
    vd = "도움" if a.get("lo95", -1) > 0 and f.get("lo95", -1) > 0 else ("해로움" if a.get("hi95", 1) < 0 and f.get("hi95", 1) < 0 else "구별 안 됨")
    return {"verdict": vd, "strat": a, "family": f, "wins": w, "tests": t, "share": round(w / t * 100, 1) if t else None}


def strategy_reco(s, verdicts):
    import real_exit_sweep as RX
    for m in ("plateau", "peak"):
        if (verdicts.get(m) or {}).get("verdict") != "도움":
            continue
        w = s.get(m) or {}
        ps = (w.get("pick_stats") or {}).get("cagr") or 0
        cur = {k: s["current"][k] for k in ("hold", "stop", "take")}
        if w.get("tests", 0) >= RX.MIN_TESTS and w["wins"] / w["tests"] >= RX.WIN_SHARE and w["oos_pick"] > w["oos_cur"] \
                and ps > 0 and w.get("pick_now") != cur:
            return {"status": "바꿀 근거 있음", "method": m, "pick": w["pick_now"]}
    return {"status": "지금 유지", "method": None, "pick": None}


def _cfg(d):
    if not d:
        return "-"
    st = "없음" if d["stop"] is None else f"{d['stop']:g}%"
    tk = "없음" if d["take"] is None else f"+{d['take']:g}%"
    return f"{d['hold']}일·손절 {st}·익절 {tk}"


def report(S, verdicts, made, disc):
    L = [f"# 보유일 × 손절 × 익절 전부 — {made}", "",
         f"보유 3~30일 · 손절 −5~−26%(0.5%) · 익절 +15~+30%(1%) · 공시 규칙 {'넣음' if disc else '없음'} · 반기마다 새로 시작한 칸 단독 장부.",
         "반기마다 '그 전 반기들만 보고' 고른 조합을 다음 반기에 써 본 결과(표본 밖) vs 지금 설정. 판정(미리 정함): 전략·묶음 95% 구간 모두 0 위 → '도움'.", "",
         "| 고르는 방식 | 판정 | 전략 수 | 반기 차이 평균(%p) | 95%(전략) | 95%(묶음) | 이긴 반기 |", "|---|---|---|---|---|---|---|"]
    for m in METHODS:
        v = verdicts.get(m) or {}
        a, f = v.get("strat") or {}, v.get("family") or {}
        L.append(f"| {METHOD_NAME[m]} | **{v.get('verdict')}** | {a.get('n', '-')} | {a.get('mean', '-')} | {a.get('lo95', '-')} ~ {a.get('hi95', '-')} | "
                 f"{f.get('lo95', '-')} ~ {f.get('hi95', '-')} | {v.get('wins', '-')}/{v.get('tests', '-')} ({v.get('share', '-')}%) |")
    L += ["", "## 전략별 (지금 · 전체 기간 1등 · 영역 가운데 · 표본 밖 이긴 반기 · 추천)", "",
          "| 전략 | 지금 | 지금 연복리 | 1등 조합(연복리) | 영역 가운데(연복리) | 1등 이김 | 가운데 이김 | 추천 |", "|---|---|---|---|---|---|---|---|"]
    for s in sorted(S, key=lambda x: (not x.get("in_account"), x["engine"])):
        p, q, r = s["peak"], s["plateau"], s.get("reco") or {}
        nm = f"**{s['engine']}**" if s.get("in_account") else s["engine"]
        L.append(f"| {nm} | {_cfg(s['current'])} | {s['current'].get('cagr')}% | {_cfg(p.get('pick_now'))}({(p.get('pick_stats') or {}).get('cagr')}%) | "
                 f"{_cfg(q.get('pick_now'))}({(q.get('pick_stats') or {}).get('cagr')}%) | {p['wins']}/{p['tests']} | {q['wins']}/{q['tests']} | "
                 f"{r.get('status')}{(' → ' + _cfg(r.get('pick'))) if r.get('status') == '바꿀 근거 있음' else ''} |")
    L += ["", "굵게 = 본계좌 전략. 연복리 = 반기마다 새로 시작한 칸 단독 수익을 이어 붙인 값(본계좌 합친 계좌 성적 아님)."]
    return "\n".join(L)


def run(rows, df, ctx, rules, log=print, out_path=None, **kw):
    S = []
    t0 = time.time()
    for i, r in enumerate(rows, 1):
        try:
            RET, MDD, N, per, g, sec = search(r, df, ctx, rules, log=log, **kw)
            if not per:
                log(f"  ({i}/{len(rows)}) {r['engine']}: 매매 없음")
                continue
            s = summarize(r, RET, MDD, N, per, g, sec)
            S.append(s)
            log(f"  ({i}/{len(rows)}) {r['engine']}: 지금 {_cfg(s['current'])} {s['current']['cagr']}% · 1등 {_cfg(s['peak']['pick_now'])} · "
                f"가운데 {_cfg(s['plateau']['pick_now'])} · 이김 {s['peak']['wins']}/{s['peak']['tests']}·{s['plateau']['wins']}/{s['plateau']['tests']} "
                f"({sec:.0f}s · 누적 {(time.time() - t0) / 60:.0f}분)", flush=True)
            del RET, MDD, N
        except Exception as e:
            log(f"  ({i}/{len(rows)}) {r['engine']}: 실패 {type(e).__name__}: {str(e)[:150]}")
        gc.collect()
        _save(S, None, t0, out_path, rules is not None, partial=True)        # 중간 저장(끊겨도 거기까지는 남게)
    verdicts = {m: method_verdict(S, m) for m in METHODS}
    for s in S:
        s["reco"] = strategy_reco(s, verdicts)
    return _save(S, verdicts, t0, out_path, rules is not None, log=log)


def _save(S, verdicts, t0, out_path, disc, partial=False, log=print):
    made = datetime.now().strftime("%Y-%m-%d %H:%M")
    out = {"made": made, "partial": partial, "disc": disc, "grid": {"holds": f"{HOLDS[0]}~{HOLDS[-1]}", "stops": f"{STOPS[0]}~{STOPS[-1]} (0.5)",
                                                                   "takes": f"{TAKES[0]:g}~{TAKES[-1]:g} (1)"},
           "verdicts": verdicts, "strategies": {s["live"] or s["engine"]: s for s in S}, "min": round((time.time() - t0) / 60, 1)}
    out_path = out_path or OUT_PATH
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    tmp = out_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1, default=str)
    os.replace(tmp, out_path)
    if not partial:
        md = report(S, verdicts, made, disc)
        try:
            os.makedirs(os.path.join(HERE, "results"), exist_ok=True)
            with open(os.path.join(HERE, "results", f"exit_grid_{datetime.now():%Y%m%d}.md"), "w", encoding="utf-8") as f:
                f.write(md)
        except Exception:
            pass
        log(md)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="전 전략 보유일 × 손절 × 익절 전부(결과만)")
    ap.add_argument("--names", default=None)
    ap.add_argument("--no-disc", action="store_true")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)
    os.chdir(HERE)
    if not a.force:
        try:
            import market_calendar as MC
            if MC.heavy_start_blocked():
                print(f"[skip] 무거운 작업 시간 제한 — {MC.heavy_hours_text()} (강행: --force)")
                return 0
        except Exception:
            pass
    import combo_exit_sweep as CX
    import disc_rules as DR
    import real_exit_sweep as RX
    from strategies.daily_loader import load_macro_daily
    rows = RX.all_rows()
    if a.names:
        want = {n.strip() for n in a.names.split(",") if n.strip()}
        rows = [r for r in rows if r["engine"] in want or r["live"] in want]
    rules = None if a.no_disc else DR.Rules(DR.load_events(f"{CX.FROM_YEAR - 1}1215"))
    print(f"[exit-grid] 전략 {len(rows)}개 · 보유 {len(HOLDS)} × 손절 {len(STOPS) + 1} × 익절 {len(TAKES) + 1} · "
          f"공시 규칙 {'넣음' if rules else '없음'} · 일봉 로딩…", flush=True)
    df_full = load_macro_daily()
    df_full["date"] = df_full["date"].astype(str)
    df_full["code"] = df_full["code"].astype(str).str.zfill(6)
    df = df_full[df_full["date"] >= f"{RX.FROM_YEAR - 3}0101"].reset_index(drop=True)
    ctx = {"df_full": df_full} if any(r["kind"] == "ai" for r in rows) else {}
    if not ctx:
        del df_full
    try:
        out = run(rows, df, ctx, rules)
    except Exception as e:
        print(f"[ERROR] {type(e).__name__}: {e}")
        return 1
    v = out["verdicts"] or {}
    n = sum(1 for s in out["strategies"].values() if (s.get("reco") or {}).get("status") == "바꿀 근거 있음")
    try:
        from notifier import safe_send
        safe_send(f"🧮 [보유×손절×익절 전부] {len(out['strategies'])}개 · 1등 방식 {(v.get('peak') or {}).get('verdict')} · "
                  f"영역 가운데 {(v.get('plateau') or {}).get('verdict')} · 바꿀 근거 {n}개 · {out['min']:.0f}분 — results\\exit_grid_*.md")
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
