# -*- coding: utf-8 -*-
"""[2026-12-08] AI 검증 확장 — 평균(ens)·최근 6개월·auto(해마다 그 전까지 나았던 방식) 요약."""
import os
import sys

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)


def _P(seed=0):
    rng = np.random.default_rng(seed)
    rows = []
    for e in ("a", "b"):
        for Y in (2021, 2022, 2023):
            for m in range(1, 13):
                d = f"{Y}{m:02d}15"
                for i in range(6):
                    net = rng.normal(0, 5)
                    good = net + rng.normal(0, 2)             # 잘 맞히는 점수
                    noise = rng.normal(0, 5)                  # 못 맞히는 점수
                    ai, v2 = (good, noise) if e == "a" else (noise, good)
                    rows.append((e, d, Y, net, ai, v2))
    P = pd.DataFrame(rows, columns=["engine", "date", "Y", "net_pct", "ai", "v2"])
    P["ens"] = P[["ai", "v2"]].mean(axis=1)
    return P


def test_summary_has_ens_recent_auto():
    import ai_model as AIM
    v = AIM.summarize_lift(_P())
    o = v["overall"]
    for k in ("ai", "v2", "ens", "auto", "ens_vs_ai_engines"):
        assert k in o, k
    assert v["recent"]["from"] == "20230615" and v["recent"]["n_cells"] == 14, "데이터 끝(12-15)에서 6개월(6/15~12/15 = 7묶음 × 2전략)"
    assert v["auto_pick_last"] == {"a": "ai", "b": "v2"}, "전략마다 그 전 해에 더 나았던 방식"
    assert o["auto"] > max(o["ai"], o["v2"]), "전략별로 맞는 방식을 고르면 한 방식보다 낫다(이 합성 자료에서)"
    assert {"Y", "ai", "v2", "ens"} <= set(v["years"][0]) and "ens_ic" in v["engines"][0]


def test_validate_cli_flag_exists():
    src = open(os.path.join(HERE, "ai_model.py"), encoding="utf-8").read()
    assert '"--validate"' in src and "def validate_only(" in src and 'validation_ext.json' in src
    assert 'te["ens"] = te[["ai", "v2"]].mean(axis=1, skipna=True)' in src
