# -*- coding: utf-8 -*-
"""[§180] 공시 가상매매 — 강도 가상매매와 같은 설정·계산 + 공시 규칙(감점 안 삼 · 가점 먼저·기준 면제 · 보유 중 감점 → 다음 거래일 종가 매도 ·
보유 중 자사주 → 만기 10거래일 연장 한 번). disc_rules 창·유형, 결과 JSON·대시보드."""
import csv
import os

import pandas as pd

import disc_rules as DR
import virtual_config as VC

CAL = [d.strftime("%Y%m%d") for d in pd.bdate_range("2026-01-05", periods=30)]


def _sig(rows):
    base = dict(name="x", holding_days=3, entry_price_close=100.0, ai_prob=0.5, score_v2=None)
    return pd.DataFrame([dict(base, signal_date=sd, code=c, strategy="gc_for3d", score_ic=sc) for sd, c, sc in rows])


def _hist(min_score=6.0, slots=3):
    return [{"effective": CAL[0], "portfolios": {
        p: {"min_score": min_score if p == "strength" else None, "strength_version": "v1", "strategies": [
            {"engine": "gc_for3d", "slots": slots, "exempt": False, "stop": None, "take": None, "holding": 3, "min_score": None}]}
        for p in VC.PORTFOLIOS}}]


def _closes(codes, path=None):
    return {d: {c: (path or {}).get(c, lambda i: 100.0)(i) for c in codes} for i, d in enumerate(CAL)}


def test_rules_windows():
    ev = {"000001": [(CAL[0], "유상증자", "a")], "000002": [(CAL[3], "자사주 취득", "b")], "000003": [(CAL[5], "최대주주 변경", "c")]}
    R = DR.Rules(ev)
    assert R.buy("000001", CAL[1]) == (-1, ["유상증자"])
    assert R.buy("000002", CAL[3]) == (1, ["자사주 취득"]), "신호일 당일 공시 포함"
    assert R.buy("000002", CAL[2]) == (0, []), "신호 뒤 공시는 안 봄"
    assert R.buy("000001", "20260120") == (0, []), "7일보다 옛 공시는 안 봄"
    assert R.hold_bad("000003", CAL[5], CAL[6]) is None, "산 날 당일 공시는 보유 중 아님"
    assert R.hold_bad("000003", CAL[4], CAL[5])[1] == "최대주주 변경"


def test_buy_side_skip_and_bonus_bypass_threshold_and_order():
    import ai_paper_trader as ap
    sig = _sig([(CAL[0], "000001", 9.0),            # 강도 높지만 유상증자 → 안 삼
                (CAL[0], "000002", 3.0),            # 강도 기준(6) 미달이지만 자사주 → 삼, 맨 앞
                (CAL[0], "000003", 8.0), (CAL[0], "000004", 7.0)])
    closes = _closes(["000001", "000002", "000003", "000004"])
    ev = {"000001": [(CAL[0], "유상증자", "")], "000002": [(CAL[0], "자사주 취득", "")]}
    base = ap.simulate(sig, CAL, CAL, closes, "score_ic", min_score=6.0, history=_hist(slots=2), port="strength")
    assert sorted(t["code"] for t in base["trades"]) == ["000001", "000003"]
    r = ap.simulate(sig, CAL, CAL, closes, "score_ic", min_score=6.0, history=_hist(slots=2), port="strength", disc=DR.Rules(ev))
    assert sorted(t["code"] for t in r["trades"]) == ["000002", "000003"], "감점 빼고 가점 먼저(칸 2)"
    assert {t["code"]: t["disc"] for t in r["trades"]} == {"000002": 1, "000003": 0}
    acts = {(x["code"], x["action"]) for x in r["disc_log"]}
    assert ("000001", "안 삼(감점)") in acts and ("000002", "먼저 삼(가점)") in acts
    assert r["disc_counts"]["안 삼"] == 1 and r["disc_counts"]["먼저 삼"] == 1
    assert "disc_log" not in base and all("disc" not in t for t in base["trades"]), "강도 포트 결과는 그대로"


def test_hold_bad_sells_next_trading_day_close():
    import ai_paper_trader as ap
    sig = _sig([(CAL[0], "000001", 9.0)])
    sig["holding_days"] = 10
    h = _hist()
    h[0]["portfolios"]["strength"]["strategies"][0]["holding"] = 10
    closes = _closes(["000001"], {"000001": lambda i: 100.0 + i})
    ev = {"000001": [(CAL[2], "전환청구권 행사", "")]}
    r = ap.simulate(sig, CAL, CAL, closes, "score_ic", min_score=6.0, history=h, port="strength", disc=DR.Rules(ev))
    t = r["trades"][0]
    assert t["exit_date"] == CAL[3] and t["reason"].startswith("공시 매도(전환청구권 행사"), t
    assert abs(t["net_pct"] - ((103 / 100 - 1) * 100 - ap.COST_PCT)) < 0.01


def test_hold_good_extends_once():
    import ai_paper_trader as ap
    sig = _sig([(CAL[0], "000001", 9.0)])
    closes = _closes(["000001"])
    ev = {"000001": [(CAL[1], "자사주 취득", ""), (CAL[5], "자사주 취득", "")]}
    base = ap.simulate(sig, CAL, CAL, closes, "score_ic", min_score=6.0, history=_hist(), port="strength")
    r = ap.simulate(sig, CAL, CAL, closes, "score_ic", min_score=6.0, history=_hist(), port="strength", disc=DR.Rules(ev))
    b, t = base["trades"][0], r["trades"][0]
    assert CAL.index(t["exit_date"]) == CAL.index(b["exit_date"]) + DR.EXT_DAYS, (b, t)
    assert t["reason"] == "만기 (연장 뒤)"
    assert sum(1 for x in r["disc_log"] if x["action"].startswith("보유 연장")) == 1, "한 번만"


def test_load_events_reads_day_files(tmp_path):
    d = tmp_path / "2026-01"
    d.mkdir()
    with open(d / "20260105.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["rcept_no", "stock_code", "report_nm"])
        w.writerow(["1", "000001", "주요사항보고서(자기주식취득결정)"])
        w.writerow(["2", "000002", "[기재정정]최대주주변경"])
        w.writerow(["3", "000003", "현금ㆍ현물배당결정"])
    ev = DR.load_events("20260101", "20260110", dirs=(str(tmp_path),))
    assert ev == {"000001": [("20260105", "자사주 취득", "주요사항보고서(자기주식취득결정)")]}, "정정·규칙 밖 유형 제외"


def test_dashboard_disc_tab_and_place():
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "integrated_dashboard_server.py")
    src = open(p, encoding="utf-8").read()
    assert 'id="tab-disc"' in src and "showTab('disc')" in src and "function fillDiscPaper(" in src
    assert "'strength','disc','cutmon'" in src, "탭 순서 목록에 공시 탭"
    assert '("disc", "공시 가상")' in src
