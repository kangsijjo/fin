# -*- coding: utf-8 -*-
"""[§198] 보유 × 손절 × 익절 전부 — 이웃 평균(끝 쪽 제외) · 표본 밖 검증 · 실제 장부로 한 전략."""
import os
import sys
from types import SimpleNamespace as NS

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
import exit_grid as EG  # noqa: E402
from test_combo_exit_sweep import _market  # noqa: E402


def test_smooth_drops_edges_and_finds_plateau():
    o = np.zeros((9, 9, 9))
    o[0, 0, 0] = 50.0                                    # 구석 튀는 칸
    o[4:7, 4:7, 4:7] = 5.0                               # 넓게 좋은 영역
    sm = EG.smooth(o)
    assert np.isnan(sm[0, 0, 0]) and all(4 <= i <= 6 for i in EG.argmax3(sm))
    assert EG.argmax3(o) == (0, 0, 0)


def test_walk_and_stats():
    H, S, T, P = 6, 6, 6, 10
    RET = np.zeros((H, S, T, P))
    RET[2:5, 2:5, 2:5, :] = 4.0                          # 영역이 늘 좋음
    MDD = np.full_like(RET, -5.0)
    N = np.full_like(RET, 20.0)
    w = EG.walk(RET, MDD, N, (0, 0, 0), "plateau")
    assert w["tests"] == P - 1 and w["wins"] == P - 1 and w["diff_mean"] == 4.0
    s = EG.stats_at(RET, MDD, (3, 3, 3))
    assert abs(s["cagr"] - ((1.04 ** 10) ** (2 / 10) - 1) * 100) < 0.05 and s["mdd"] == -5.0
    N[..., :] = 1.0                                      # 매수 부족 → 무효
    assert EG.pick(RET, MDD, N, list(range(5)), "peak") is None


def test_search_one_strategy_with_fake_backtest():
    import disc_rules as DR
    days, df = _market(7, n_codes=5, n_days=400)
    px = {(r.code, r.date): (r.open, r.close) for r in df.itertuples()}

    def bt(eng, h):
        out = []
        for i in range(0, len(days) - h - 1, 2):
            c = f"{(i // 2) % 5:06d}"
            ep = px[(c, days[i])][0]
            g = (px[(c, days[i + h - 1])][1] / ep - 1) * 100
            out.append(NS(code=c, entry_date=days[i], exit_date=days[i + h - 1], entry_price=float(ep), gross_pct=g, net_pct=g - 0.33))
        return out
    r = {"engine": "fa", "live": "fa", "slots": 2, "th": None, "kind": "v2", "hold": 5, "stop": -7.0, "take": None, "in_account": True}
    rules = DR.Rules({"000001": [(days[50], "전환청구권 행사", "t")]})
    RET, MDD, N, per, g, sec = EG.search(r, df, {}, rules, log=lambda *a, **k: None, holds=[4, 5, 6], stops=[-10.0, -5.0],
                                         takes=[15.0], backtest=bt, score_fn=lambda trs: np.zeros(len(trs)))
    hs, ss, ts = g
    assert hs == [4, 5, 6] and ss == [None, -10.0, -7.0, -5.0] and ts == [15.0, None]
    assert RET.shape == (3, 4, 2, len(per)) and all(p % 10 in (1, 2) for p in per)
    s = EG.summarize(r, RET, MDD, N, per, g, sec)
    assert s["current"]["hold"] == 5 and s["current"]["stop"] == -7.0 and s["current"]["take"] is None
    assert set(s) >= {"peak", "plateau", "best_by_hold", "best_by_stop"}
    S = [dict(s, engine=e) for e in ("a", "a_mkt", "b", "c")]
    v = {m: EG.method_verdict(S, m) for m in EG.METHODS}
    assert all(x["verdict"] in ("도움", "해로움", "구별 안 됨", "표본 부족") for x in v.values())
    assert EG.strategy_reco(S[0], {"plateau": {"verdict": "구별 안 됨"}, "peak": {"verdict": "구별 안 됨"}})["status"] == "지금 유지"
    md = EG.report(S, v, "x", True)
    assert "좋은 영역 가운데" in md and "공시 규칙 넣음" in md
