# -*- coding: utf-8 -*-
"""[§122 2026-12-10] 대시보드 '칸이 차서 못 산 신호' 표 · 저녁 예고 줄."""
import os
import sys

import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
OUTPUTS = os.path.dirname(HERE)
sys.path.insert(0, OUTPUTS)


def test_real_missed_with_since_return(tmp_path, monkeypatch):
    import integrated_dashboard_server as D
    rd = tmp_path / "db" / "kiwoom_real"
    rd.mkdir(parents=True)
    pd.DataFrame([{"date": "20261210", "signal_date": "20261209", "strategy": "gc_for3d", "code": "476830",
                   "name": "알지노믹스", "score": 5.1, "close": 30000, "why": "빈 칸 없음 (보유 3/3)"}]) \
        .to_csv(rd / "missed_20261210.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame([{"date": "20261211", "signal_date": "20261210", "strategy": "rsi_vol", "code": "373200",
                   "name": "엑스플러스", "score": 4.2, "close": 1000, "why": "빈 칸 없음 (보유 2/2)"}]) \
        .to_csv(rd / "missed_20261211.csv", index=False, encoding="utf-8-sig")
    md = tmp_path / "macro_data" / "daily"
    md.mkdir(parents=True)
    pd.DataFrame([{"code": "476830", "close": 33000}, {"code": "373200", "close": 950}]) \
        .to_csv(md / "20261211.csv", index=False, encoding="utf-8-sig")
    monkeypatch.setattr(D, "BASE", tmp_path)
    monkeypatch.setattr(D, "REAL_DIR", rd)
    M = D._real_missed()
    assert M["last_date"] == "20261211"
    assert [r["code"] for r in M["rows"]] == ["373200", "476830"], "최신 날짜부터"
    assert M["rows"][1]["ret_pct"] == 10.0 and M["rows"][0]["ret_pct"] == -5.0
    monkeypatch.setattr(D, "REAL_DIR", tmp_path / "none")
    assert D._real_missed() == {"rows": [], "last_date": None}


def test_trade_plan_shows_slot_full_line():
    import inspect
    import trade_plan as TP
    src = inspect.getsource(TP)
    assert "칸이 차서 못 살 신호" in src
    s = open(os.path.join(OUTPUTS, "integrated_dashboard_server.py"), encoding="utf-8").read()
    assert 'id="real-missed"' in s and 'out["missed"] = _real_missed()' in s
