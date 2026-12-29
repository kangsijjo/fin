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


def run_variant(CX, data, grids, rows, slots, keep):
    """keep 전략만 남긴 풀 계좌 → {해: (수익%, MDD%, 매매 수)}."""
    sub = [r for r in rows if r["engine"] in keep]
    f = CX._fixed_arrays(data, grids, sub, None)
    dummy = CX.HoldData([], np.array([]), {}, [None], [None])
    return CX.Pool(f, dummy, slots).run(np.array([], np.int64), np.array([], float))


def judge(base, drop):
    """빼기 판정(미리 정함): 연복리↑ · 4/6해↑ · 해 평균 MDD 안 나빠짐."""
    ys = sorted(set(base["years"]) & set(drop["years"]))
    better = sum(drop["years"][y] > base["years"][y] for y in ys)
    ok = drop["cagr"] > base["cagr"] and better >= MIN_BETTER_YEARS and drop["mdd"] >= base["mdd"]
    return ("빼기 검토" if ok else "유지"), f"{better}/{len(ys)}"


def run(rows=None, slots=None, data=None, grids=None, log=print):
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
    base = res["지금(전부)"]
    verdicts = {}
    for n in names:
        v, b = judge(base, res[f"{n} 빼기"])
        verdicts[n] = {"verdict": v, "better_years": b, "cagr_drop": res[f"{n} 빼기"]["cagr"], "cagr_base": base["cagr"]}
    out = {"made": datetime.now().strftime("%Y-%m-%d %H:%M"), "slots": slots, "from_year": CX.FROM_YEAR,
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
