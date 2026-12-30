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


def run_variant(CX, data, grids, rows, slots, keep, drop_mask_fn=None):
    """keep 전략만 남긴 풀 계좌 → {해: (수익%, MDD%, 매매 수)}. drop_mask_fn(code, entry) → True 면 그 매매는 안 삼."""
    sub = [r for r in rows if r["engine"] in keep]
    f = CX._fixed_arrays(data, grids, sub, None)
    if drop_mask_fn is not None and len(f[0]):
        k = ~drop_mask_fn(f[2], f[0])
        f = tuple(a[k] for a in f)
    dummy = CX.HoldData([], np.array([]), {}, [None], [None])
    return CX.Pool(f, dummy, slots).run(np.array([], np.int64), np.array([], float))


def judge(base, drop):
    """빼기 판정(미리 정함): 연복리↑ · 4/6해↑ · 해 평균 MDD 안 나빠짐."""
    ys = sorted(set(base["years"]) & set(drop["years"]))
    better = sum(drop["years"][y] > base["years"][y] for y in ys)
    ok = drop["cagr"] > base["cagr"] and better >= MIN_BETTER_YEARS and drop["mdd"] >= base["mdd"]
    return ("빼기 검토" if ok else "유지"), f"{better}/{len(ys)}"


def run(rows=None, slots=None, data=None, grids=None, log=print, fin=None, placebo_n=PLACEBO_N):
    import combo_exit_sweep as CX
    t0 = time.time()
    if rows is None:
        rows, slots = CX.real_setup()
    if data is None:
        from strategies.daily_loader import load_macro_daily
        df_full = load_macro_daily()
        df_full["date"] = df_full["date"].astype(str)
        df_full["code"] = df_full["code"].astype(str).str.zfill(6)
        df = df_full[df_full["date"] >= f"{CX.FROM_YEAR - 3}0101"].reset_index(drop=True)
        ctx = {"df_full": df_full} if any(r["kind"] == "ai" for r in rows) else {}
        holds = sorted({int(r["hold"]) for r in rows})       # 지금 보유일만(격자 탐색 아님 — 빠름)
        log(f"[1] 백테스트·점수 — {', '.join(r['engine'] for r in rows)} · 보유 {holds} · 합친 계좌 {slots}칸")
        data, grids = CX.build_all(rows, df, ctx, holds)
        del df, ctx, df_full
    names = [r["engine"] for r in rows]
    V = {"지금(전부)": names}
    for n in names:
        V[f"{n} 빼기"] = [x for x in names if x != n]
    for n in names:
        V[f"{n} 만({slots}칸)"] = [n]
    res = {}
    for k, keep in V.items():
        res[k] = CX._stats(run_variant(CX, data, grids, rows, slots, keep))
        log(f"  {k:28s} 연복리 {res[k]['cagr']:+.1f}% · 해 평균 MDD {res[k]['mdd']:+.1f}% · 해마다 {res[k]['years']}")
    try:                       # [§185] 재무 거르기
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
    except Exception as e:
        log(f"[warn] 재무 거르기 계산 실패(나머지는 그대로): {type(e).__name__}: {e}")
    base = res["지금(전부)"]
    verdicts = {}
    for n in names:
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
    out = {"made": datetime.now().strftime("%Y-%m-%d %H:%M"), "slots": slots, "from_year": CX.FROM_YEAR, "fin_verdicts": fin_v,
           "rows": [{k: r.get(k) for k in ("engine", "slots", "kind", "th", "hold", "stop", "take")} for r in rows],
           "variants": res, "verdicts": verdicts, "min": round((time.time() - t0) / 60, 1)}
    return out


def report(out):
    L = [f"# 본계좌 전략 구성 점검 — {out['made']}", "",
         f"합친 계좌 {out['slots']}칸 · {out['from_year']}~ · 지금 보유일·손절·익절·기준 점수 그대로. 연복리 = 해별 수익의 기하평균, MDD = 해별 MDD 평균.",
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
        out = run()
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
