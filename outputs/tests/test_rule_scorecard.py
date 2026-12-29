"""[§177] 규칙 성적표 — 뺀 신호 vs 같은 날·같은 전략 다른 신호, 만기 지난 것만 판정, 미리 정한 기준."""
import json
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import rule_scorecard as RS  # noqa: E402

DATES = [f"202701{d:02d}" for d in range(4, 30) if pd.Timestamp(f"202701{d:02d}").weekday() < 5]


def _px(codes, drift):
    rows = []
    for c in codes:
        p = 1000.0
        for d in DATES:
            o = p
            p = p * (1 + drift.get(c, 0.0))
            rows.append({"code": c, "date": d, "open": o, "close": p})
    return pd.DataFrame(rows)


def test_trade_returns_hold_cost_and_open():
    px = _px(["000001"], {"000001": 0.01})
    rows = pd.DataFrame([{"signal_date": DATES[0], "code": "000001", "strategy": "s"},
                         {"signal_date": DATES[-2], "code": "000001", "strategy": "s"}])
    t = RS.trade_returns(rows, px, {"s": 3}).set_index("signal_date")
    a = t.loc[DATES[0]]
    assert a["buy_date"] == DATES[1] and a["matured"]
    assert abs(a["net"] - ((1.01 ** 3 - 1) * 100 - 0.33)) < 0.02, "매수일 시가 → 3일째 종가, 2027 거래세 기본 0.20"
    assert not t.loc[DATES[-2]]["matured"], "만기 전이면 진행 중"


def test_verdict_rules():
    assert RS.verdict(np.zeros(5), np.zeros(9), 20, -1.0)[0] == "자료 쌓는 중"
    assert RS.verdict(np.full(20, 1.0), np.full(9, 0.5), 20, -1.0)[0] == "끄기 검토"
    assert RS.verdict(np.full(20, -2.0), np.full(9, 0.0), 20, -1.0)[0] == "효과 확인 — 유지"
    assert RS.verdict(np.full(20, -0.5), np.full(9, 0.0), 20, -1.0)[0] == "판단 보류"


def test_score_rules_compare_group_same_day_strategy_excludes_any_skipped():
    codes = [f"{i:06d}" for i in range(1, 9)]
    px = _px(codes, {"000001": -0.02, "000002": -0.02, "000003": 0.01, "000004": 0.01, "000005": 0.01,
                     "000006": 0.05, "000007": 0.05, "000008": -0.5})
    sd = DATES[0]
    sig = pd.DataFrame([{"signal_date": sd, "code": c, "strategy": "s1" if c != "000007" else "s2"} for c in codes])
    logs = {"am_drop": pd.DataFrame([{"signal_date": sd, "code": "000001", "strategy": "s1"},
                                     {"signal_date": sd, "code": "000002", "strategy": "s1"}]),
            "disc_skip": pd.DataFrame([{"signal_date": sd, "code": "000008", "strategy": "s1"}])}
    rules = [dict(r, min_n=2) for r in RS.RULES]
    res = {r["id"]: r for r in RS.score_rules(px, sig=sig, logs=logs, hold_of={"s1": 3, "s2": 3}, rules=rules)}
    a = res["am_drop"]
    assert a["skipped"]["n"] == 2 and a["compare"]["n"] == 4, "비교 = 같은 날 s1 중 어느 규칙에도 안 빠진 3·4·5·6 (s2·8 제외)"
    assert a["verdict"] == "효과 확인 — 유지"
    d = res["disc_skip"]
    assert d["verdict"] == "자료 쌓는 중" and d["skipped"]["n"] == 1


def test_no_logs_and_buyback_verdicts():
    res = RS.score_rules(_px(["000001"], {}), sig=pd.DataFrame(), logs={}, hold_of={})
    assert all(r["verdict"] == "자료 쌓는 중" for r in res)
    bk = {"closed": [{"net_pct": 1.0}] * 25, "ret_pct": 5.0, "holding": []}
    assert RS.score_buyback(bk, today="20270101")["verdict"] == "자료 쌓는 중", "판정일 전"
    assert RS.score_buyback(bk, today="20270401")["verdict"] == "본계좌 승격 검토"
    assert RS.score_buyback({"closed": [{"net_pct": -2.0}] * 25, "ret_pct": -10}, today="20270401")["verdict"] == "중단 검토"
    assert RS.score_buyback({"closed": [{"net_pct": 1.0}] * 25, "ret_pct": -20}, today="20270401")["verdict"] == "판단 보류"


def test_run_writes_report_and_json(tmp_path, monkeypatch, captured_notifications):
    monkeypatch.setattr(RS, "REAL_DIR", str(tmp_path / "real"))
    monkeypatch.setattr(RS, "SIGNALS", str(tmp_path / "real" / "signals.csv"))
    monkeypatch.setattr(RS, "BOOK", str(tmp_path / "none.json"))
    monkeypatch.setattr(RS, "EXIT_RECO", str(tmp_path / "er.json"))
    monkeypatch.setattr(RS, "holdings_by_strategy", lambda: {"s1": 3})
    (tmp_path / "er.json").write_text(json.dumps({"method": {"share": 52.5, "lo95": 46, "hi95": 59, "tests": 300,
                                                             "verdict": "동전 던지기와 구별 안 됨"}}), encoding="utf-8")
    RS.run(px=_px(["000001"], {}), notify=True, out_dir=str(tmp_path / "o"), log=lambda *a: None)
    md = (tmp_path / "o" / "report.md").read_text(encoding="utf-8")
    assert "§155" in md and "§167" in md and "§170" in md and "52.5%" in md and RS.CRITERIA_DATE in md
    assert json.load(open(tmp_path / "o" / "scorecard.json", encoding="utf-8"))["criteria_date"] == RS.CRITERIA_DATE
    assert any("규칙 성적표" in m for m in captured_notifications)


def test_weekly_bat_runs_scorecard_after_sweep():
    p = os.path.join(os.path.dirname(RS.__file__), "run_exit_reco.bat")
    bat = open(p, "rb").read().decode("ascii")
    assert "\r\n" in bat and bat.index("real_exit_sweep.py --all") < bat.index("rule_scorecard.py --notify")
    assert "exit /b %RC%" in bat, "종료 코드는 추천 계산 것 그대로"


def test_disc_exit_and_ext_shadow_scoring():
    """[§179] 공시 매도: 판 날 종가 − 만기일 종가(매입가 대비). 자사주 연장 기록: 10일 뒤 종가 − 판 날 종가."""
    px = _px(["000001"], {"000001": -0.01})                # 계속 내림 → 일찍 판 게 이득, 더 들면 손해
    L = pd.DataFrame([{"date": DATES[3], "code": "000001", "signal_date": DATES[0], "holding_days": 10, "entry_px": 1000}] * 10)
    r = RS.score_disc_exit(px, L)
    assert r["verdict"] == "효과 확인 — 유지" and r["sold"]["mean"] > 1
    r2 = RS.score_disc_exit(px, L.iloc[:3])
    assert r2["verdict"] == "자료 쌓는 중"
    S = pd.DataFrame([{"date": DATES[2], "code": "000001", "entry_px": 1000}] * 20)
    e = RS.score_ext_shadow(px, S)
    assert e["verdict"] == "도입 안 함" and e["ext"]["mean"] < 0
    late = pd.DataFrame([{"date": DATES[-3], "code": "000001", "entry_px": 1000}])
    assert RS.score_ext_shadow(px, late)["n_open"] == 1, "10일 안 지났으면 진행 중"
