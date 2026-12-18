# -*- coding: utf-8 -*-
"""[2026-12-08] 전략별 곡선 탭 — 모든 전략 × (강도 v2 / 개선 AI) 최대 N종목 자본 곡선(strategy_curves.py)."""
import json
import os
import sys
from types import SimpleNamespace

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

CAL = [d.strftime("%Y%m%d") for d in pd.bdate_range("2025-01-01", periods=60)]


class FakeStrat:
    def __init__(self, name):
        self.name = name

    def backtest(self, df, costs):
        """매일 후보 4개: 종목 0·1 은 +10%, 2·3 은 −10% (진입 다음날 청산)."""
        out = []
        for i, d in enumerate(CAL[:-2]):
            for c in range(4):
                out.append(SimpleNamespace(code=f"{c:06d}", entry_date=d, exit_date=CAL[i + 1], entry_price=100.0,
                                           net_pct=10.0 if c < 2 else -10.0, gross_pct=0))
        return out


def _patch(monkeypatch, tmp_path, ai_fail=False):
    import period_backtest as P
    import slot_score as SS
    import strategy_curves as SCV
    import strategies.daily_loader as DL
    rows = [(f"{c:06d}", d, 100.0, 0.0) for d in CAL for c in range(4)]
    daily = pd.DataFrame(rows, columns=["code", "date", "close", "change_pct"])
    monkeypatch.setattr(SCV, "OUT_DIR", str(tmp_path))
    monkeypatch.setattr(P, "trading_calendar", lambda: list(CAL))
    monkeypatch.setattr(P, "strategies_by_name", lambda: ({"s1": FakeStrat("s1"), "s2": FakeStrat("s2")}, {"s1": "키움 s1"}))
    monkeypatch.setattr(P, "aux_coverage", lambda cal, df=None, force=False: {})
    monkeypatch.setattr(P, "warmup_days", lambda s: 1)
    monkeypatch.setattr(DL, "load_macro_daily", lambda: daily.copy())
    monkeypatch.setattr(SCV, "_train_tables", lambda names, df, log: {n: None for n in names})
    import ai_features as AF
    monkeypatch.setattr(AF, "panel", lambda df: None)
    seen = []

    def score(df, tw, kinds, log=print, train_tables=None, pan=None):
        seen.append(dict(kinds))
        k = list(kinds.values())[0]
        out = {}
        for e, ts in tw.items():
            good = np.array([1.0 if t.net_pct > 0 else 0.0 for t in ts])
            out[e] = good * 9 if k == "v2" else (1 - good) * 9      # v2 는 좋은 종목을, AI 는 나쁜 종목을 위로
        if k == "ai" and ai_fail:
            raise RuntimeError("x")
        return out, kinds, []
    monkeypatch.setattr(SS, "score_trades", score)
    return SCV, seen


def test_run_two_lines_slots_and_file(monkeypatch, tmp_path):
    SCV, seen = _patch(monkeypatch, tmp_path)
    st = SCV.run(CAL[0], CAL[-1], slots=2, log=lambda *a: None)
    assert st["status"] == "done" and [set(k.values()) for k in seen] == [{"v2"}, {"ai"}], "모든 전략을 v2 로 한 번, AI 로 한 번"
    r = {x["strategy"]: x for x in st["strategies"]}
    assert set(r) == {"s1", "s2"} and r["s1"]["live"] == "키움 s1"
    a = r["s1"]
    assert a["v2"]["ret"] > 0 > a["ai"]["ret"], "점수 높은 순으로 최대 2종목 — v2 는 좋은 2종목, AI 는 나쁜 2종목"
    assert len(a["v2_curve"]) == len(st["dates"]) == len(CAL) and a["v2_curve"][0] == 0.0
    assert a["v2"]["covered"] == 100.0 and a["signals"] == 4 * (len(CAL) - 2)
    assert st["summary"]["v2"]["wins"] == 2 and st["summary"]["ai"]["wins"] == 0
    assert len(st["market"]["curve"]) == len(CAL)
    saved = SCV.load_run(CAL[0], CAL[-1], 2)
    assert saved["status"] == "done" and os.path.basename(SCV.out_path(CAL[0], CAL[-1], 2)) == f"{CAL[0]}_{CAL[-1]}_s2.json"
    runs = SCV.list_runs()
    assert runs[0]["start"] == CAL[0] and runs[0]["slots"] == 2 and "strategies" not in runs[0], "목록은 머리 정보만"
    assert SCV.load_run(CAL[0], CAL[-1], 3) is None, "종목 수가 다르면 다른 결과"


def test_trades_saved_per_strategy_and_kind(monkeypatch, tmp_path):
    """[§135] 실제로 산 매매만(칸이 차서 못 산 신호 제외) 전략 × 점수 방식으로 따로 저장 — 목록·곡선 결과와 섞이지 않게."""
    SCV, _ = _patch(monkeypatch, tmp_path)
    import period_backtest as P
    monkeypatch.setattr(P, "name_map", lambda path=None: {"000000": "좋은주"})
    st = SCV.run(CAL[0], CAL[-1], slots=2, log=lambda *a: None)
    assert st["has_trades"]
    tr = SCV.load_trades(CAL[0], CAL[-1], 2, "s1")
    a = {x["strategy"]: x for x in st["strategies"]}["s1"]
    assert len(tr["v2"]) == a["v2"]["n"] and len(tr["ai"]) == a["ai"]["n"], "표의 '산 매매' 수와 같다"
    assert {r["code"] for r in tr["v2"]} == {"000000", "000001"} and all(r["ret"] == 10.0 for r in tr["v2"])
    assert {r["code"] for r in tr["ai"]} == {"000002", "000003"} and all(r["ret"] == -10.0 for r in tr["ai"])
    r0 = tr["v2"][0]
    assert r0["name"] == "좋은주" and r0["entry_date"] == CAL[0] and r0["entry_price"] == 100 and r0["score"] == 9.0
    assert r0["amount"] == 5_000_000 and r0["pnl"] == 500_000 and r0["why"] == "만기" and not r0["open"], "첫날 1,000만 원 ÷ 2칸"
    assert [x["start"] for x in SCV.list_runs()] == [CAL[0]], "내역 파일은 결과 목록에 안 섞인다"
    assert SCV.load_trades(CAL[0], CAL[-1], 3) is None


def test_combined_account_card_for_real_strategies(monkeypatch, tmp_path):
    """[§136] 본계좌 전략 합친 계좌 카드 — 예수금 하나·전체 N칸 공유, 같은 종목은 한 번만, 요약(이긴 전략 수)엔 안 셈."""
    SCV, _ = _patch(monkeypatch, tmp_path)
    monkeypatch.setattr(SCV, "_real_members", lambda names: ["s1", "s2"])
    st = SCV.run(CAL[0], CAL[-1], slots=2, log=lambda *a: None)
    c = st["strategies"][0]
    assert c.get("combined") and c["members"] == ["s1", "s2"] and c["strategy"].startswith("🧺 합친 계좌")
    assert st["summary"]["v2"]["wins"] == 2, "합친 계좌 카드는 전략 비교 요약에서 뺀다"
    assert c["v2"]["n"] == {x["strategy"]: x for x in st["strategies"]}["s1"]["v2"]["n"], \
        "두 전략이 같은 종목을 내면 한 번만 산다 — 칸 2개를 같은 좋은 종목 2개가 채움"
    tr = SCV.load_trades(CAL[0], CAL[-1], 2, c["strategy"])
    assert {r["strategy"] for r in tr["v2"]} <= {"s1", "s2"} and all(r["strategy"] for r in tr["v2"])
    monkeypatch.setattr(SCV, "_real_members", lambda names: ["s1"])
    assert not any(x.get("combined") for x in SCV.run(CAL[0], CAL[-1], slots=2, log=lambda *a: None)["strategies"]), \
        "전략 1개면 합칠 게 없다"


def test_open_position_at_period_end_is_evaluated(monkeypatch):
    """[§135] 기간 끝까지 안 판 종목 — open, 마지막 날 종가 평가, 청산 '기간 끝 보유 중'."""
    import period_backtest as P
    cal = CAL[:5]
    t = SimpleNamespace(code="000009", entry_date=cal[1], exit_date=CAL[10], entry_price=100.0, net_pct=30.0,
                        gross_pct=30.3, exit_price=130.0, holding_days=10, exit_reason="hold_exit", score=7.0)
    pm = {("000009", d): 100.0 + i for i, d in enumerate(cal)}
    det = []
    P.equity_curve([t], pm, cal, slots=1, capital=1_000_000, detail=det)
    assert len(det) == 1 and det[0]["open"] and det[0]["exit_price"] == 104 and det[0]["ret"] == 4.0
    assert det[0]["why"] == "기간 끝 보유 중" and det[0]["hold"] == 10 and det[0]["pnl"] == 40_000


def test_trades_api(monkeypatch, tmp_path):
    import integrated_dashboard_server as D
    import strategy_curves as SCV
    monkeypatch.setattr(SCV, "OUT_DIR", str(tmp_path))
    c = D.app.test_client()
    assert c.get("/api/stratcurves/trades?start=x&end=20251205&slots=3&strategy=s1").status_code == 400
    d = c.get("/api/stratcurves/trades?start=20250101&end=20251205&slots=3&strategy=s1").get_json()
    assert not d["ok"] and "다시 누르면" in d["msg"], "내역 저장 전 결과"
    os.makedirs(tmp_path / "trades")
    with open(tmp_path / "trades" / "20250101_20251205_s3.json", "w", encoding="utf-8") as f:
        json.dump({"s1": {"v2": [{"code": "000001"}], "ai": []}}, f)
    d = c.get("/api/stratcurves/trades?start=20250101&end=20251205&slots=3&strategy=s1").get_json()
    assert d["ok"] and d["trades"]["v2"][0]["code"] == "000001"
    assert not c.get("/api/stratcurves/trades?start=20250101&end=20251205&slots=3&strategy=zz").get_json()["ok"]
    src = open(os.path.join(HERE, "integrated_dashboard_server.py"), encoding="utf-8").read()
    assert 'id="sc-modal-trades"' in src and "scTrades('v2')" in src and 'id="pbt-trades"' in src and "pbtTrades(" in src


def test_slots_change_result(monkeypatch, tmp_path):
    SCV, _ = _patch(monkeypatch, tmp_path)
    a = SCV.run(CAL[0], CAL[-1], slots=2, log=lambda *a: None)["strategies"][0]["v2"]
    b = SCV.run(CAL[0], CAL[-1], slots=4, log=lambda *a: None)["strategies"][0]["v2"]
    assert a["ret"] > b["ret"] > -1, "4종목이면 나쁜 종목까지 사서 수익이 줄어야(점수 순 끊기가 효과 있음)"


def test_ai_score_failure_still_draws(monkeypatch, tmp_path):
    SCV, _ = _patch(monkeypatch, tmp_path, ai_fail=True)
    st = SCV.run(CAL[0], CAL[-1], slots=2, log=lambda *a: None)
    assert st["status"] == "done" and any("개선 AI" in w["msg"] for w in st["warnings"])
    assert st["strategies"][0]["ai"]["covered"] is None, "AI 점수 실패 → 점수 없이(전략 순서) 그린다"


def test_bad_period_is_error_file(monkeypatch, tmp_path):
    SCV, _ = _patch(monkeypatch, tmp_path)
    st = SCV.run(CAL[0], CAL[5], slots=3, log=lambda *a: None)
    assert st["status"] == "error" and SCV.load_run(CAL[0], CAL[5], 3)["status"] == "error", "거래일 20일 미만 → 실패 기록"


def test_block_hours():
    import strategy_curves as SCV
    from datetime import datetime
    assert SCV._blocked(datetime(2026, 12, 8, 18, 0)) and not SCV._blocked(datetime(2026, 12, 8, 19, 0))
    assert not SCV._blocked(datetime(2026, 12, 6, 12, 0))
    assert not SCV._blocked(datetime(2026, 12, 8, 12, 0)), "[§134] 거래일 낮 빈 시간(09:30~15:00)엔 스크립트도 돈다(대시보드와 같게)"
    assert SCV._blocked(datetime(2026, 12, 8, 9, 10)) and SCV._blocked(datetime(2026, 12, 8, 15, 21))


def test_dashboard_tab_api_and_run_args(monkeypatch, tmp_path):
    import integrated_dashboard_server as D
    import strategy_curves as SCV
    monkeypatch.setattr(SCV, "OUT_DIR", str(tmp_path))
    with open(tmp_path / "20250101_20251205_s3.json", "w", encoding="utf-8") as f:
        json.dump({"start": "20250101", "end": "20251205", "slots": 3, "status": "done", "made": "x", "dates": ["20250102"],
                   "strategies": []}, f)
    c = D.app.test_client()
    d = c.get("/api/stratcurves?start=20250101&end=20251205&slots=3").get_json()
    assert d["runs"][0]["start"] == "20250101" and d["result"]["status"] == "done" and "blocked" in d["task"]
    assert c.get("/api/stratcurves?start=20240101&end=20251205&slots=3").get_json().get("result") is None
    assert D._RUN_TASKS["strategy_curves"][-1].endswith("strategy_curves.py")
    assert "strategy_curves" in D._HEAVY_TASKS and "strategy_curves" in D._AI_GROUP
    monkeypatch.setattr(D, "_heavy_window_block", lambda t, now=None: "")
    monkeypatch.setattr(D, "_trade_window_block", lambda t, now=None: "")
    calls = []

    class FakeP:
        pid = 1

        def poll(self):
            return None
    monkeypatch.setattr(D._sp, "Popen", lambda cmd, **k: calls.append(cmd) or FakeP())
    monkeypatch.setattr(D, "_RUN_PROCS", {})
    h = {"X-Dashboard-Action": "1"}
    bad = c.post("/api/run/strategy_curves?start=20251205&end=20250101&slots=3", headers=h)
    assert bad.status_code == 400 and not calls, "시작 ≥ 끝이면 거부"
    assert c.post("/api/run/strategy_curves?start=20250101&end=20251205&slots=25", headers=h).status_code == 400
    ok = c.post("/api/run/strategy_curves?start=20250101&end=20251205&slots=2", headers=h).get_json()
    assert ok["ok"] and calls and calls[0][-6:] == ["--start", "20250101", "--end", "20251205", "--slots", "2"]
    src = open(os.path.join(HERE, "integrated_dashboard_server.py"), encoding="utf-8").read()
    assert "showTab('stratcurve')" in src and 'id="tab-stratcurve"' in src and "'backtest','stratcurve','aimodel'" in src
    assert 'id="sc-modal"' in src and "scHover(event)" in src and 'id="uni-sc"' not in src, "곡선은 새 탭으로 옮김"
