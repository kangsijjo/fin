"""[§170] 자사주 가상매매 — 원공시 당일 상세로 신호(조건 미달은 사유 기록), 신호일 대기, 장부(칸·청산·보유·예정), 알림."""
import json
import os
import sys
from datetime import date

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import buyback_signal as BS  # noqa: E402

DATES = [f"202612{d:02d}" for d in (28, 29, 30, 31)] + [f"202701{d:02d}" for d in range(4, 31) if d not in (9, 10, 16, 17, 23, 24, 30)]


class _R:
    def __init__(self, j):
        self._j = j

    def json(self):
        return self._j


def _px(n=7, upto=None):
    rows = []
    for k in range(n):
        for i, d in enumerate(DATES[:upto] if upto else DATES):
            p = 100.0 * (1 + 0.01 * i)
            rows.append({"code": f"{k:06d}", "date": d, "open": p, "close": p, "market_cap": 1e10})
    return pd.DataFrame(rows)


LIST = [  # (code, 공시명, 접수일, 방식/금액)
    ("000001", "주요사항보고서(자기주식취득결정)", "20261228", ("장내직접취득", "300,000,000")),      # 3% → 신호
    ("000002", "주요사항보고서(자기주식취득결정)", "20261228", ("장외직접취득", "300,000,000")),      # 장외 → 제외
    ("000003", "주요사항보고서(자기주식취득결정)", "20261228", ("장내직접취득", "100,000,000")),      # 1% → 제외
    ("000004", "주요사항보고서(자기주식취득신탁계약체결결정)", "20261228", ("", "250,000,000")),     # 신탁 2.5% → 신호
    ("000005", "[기재정정]주요사항보고서(자기주식취득결정)", "20261228", ("장내직접취득", "900,000,000")),  # 정정 → 안 봄
    ("000006", "주요사항보고서(유상증자결정)", "20261228", ("", "")),                              # 다른 유형
]


def _get(calls):
    def get(url, params=None, timeout=None):
        calls.append(url.rsplit("/", 1)[1])
        if url.endswith("list.json"):
            if params["corp_cls"] != "K":
                return _R({"status": "013"})
            return _R({"status": "000", "total_page": 1, "list": [
                {"corp_code": f"C{c}", "corp_name": c, "stock_code": c, "corp_cls": "K", "report_nm": nm,
                 "rcept_no": f"{d}00{c[-1]}", "rcept_dt": d} for c, nm, d, _ in LIST]})
        c = params["corp_code"][1:]
        mth, amt = next(x[3] for x in LIST if x[0] == c)
        rn = next(f"{x[2]}00{x[0][-1]}" for x in LIST if x[0] == c)
        if url.endswith("tsstkAqTrctrCnsDecsn.json"):
            return _R({"status": "000", "list": [{"rcept_no": rn, "ctr_prc": amt}]})
        return _R({"status": "000", "list": [{"rcept_no": rn, "aqpln_prc_ostk": amt, "aq_mth": mth}]})
    return get


def test_collect_signals_and_reasons(tmp_path, monkeypatch):
    for k in ("OUT_DIR", "SIG_CSV", "BOOK_JSON", "STATE_JSON"):
        monkeypatch.setattr(BS, k, str(tmp_path / os.path.basename(getattr(BS, k))) if k != "OUT_DIR" else str(tmp_path))
    calls = []
    new = BS.collect(_px(upto=1), {"000001": "가"}, get=_get(calls), key="k", today=date(2026, 12, 28),
                     sleep=lambda x: None, log=lambda *a: None)
    assert sorted(r["code"] for r in new) == ["000001", "000004"]
    sig = BS.load_signals().set_index("code")
    assert sig.loc["000002", "why"] == "취득방법 장외 직접취득(특정인)" and sig.loc["000003", "why"].startswith("규모 1.00%")
    assert "000005" not in sig.index and "000006" not in sig.index
    assert sig.loc["000004", "method"] == "신탁" and float(sig.loc["000001", "size_pct"]) == 3.0
    calls.clear()
    assert BS.collect(_px(upto=1), {}, get=_get(calls), key="k", today=date(2026, 12, 28),
                      sleep=lambda x: None, log=lambda *a: None) == []
    assert all(c == "list.json" for c in calls), "이미 기록한 공시는 상세를 다시 부르지 않는다"


def test_weekend_disclosure_waits_for_signal_day(tmp_path, monkeypatch):
    for k in ("SIG_CSV", "BOOK_JSON", "STATE_JSON"):
        monkeypatch.setattr(BS, k, str(tmp_path / os.path.basename(getattr(BS, k))))
    monkeypatch.setattr(BS, "OUT_DIR", str(tmp_path))
    global LIST
    old = LIST
    LIST = [("000001", "주요사항보고서(자기주식취득결정)", "20270102", ("장내직접취득", "300,000,000"))]
    try:
        new = BS.collect(_px(upto=4), {}, get=_get([]), key="k", today=date(2027, 1, 2), sleep=lambda x: None, log=lambda *a: None)
        assert new == [] and BS.load_signals().empty                     # 신호일(1/4) 일봉 없음 → 대기
        new = BS.collect(_px(upto=5), {}, get=_get([]), key="k", today=date(2027, 1, 4), sleep=lambda x: None, log=lambda *a: None)
        assert [r["signal_date"] for r in new] == ["20270104"]
    finally:
        LIST = old


def test_book_slots_exit_hold_pending():
    rows = []
    for k in range(7):
        rows.append({"rcept_no": str(k), "disc_date": "20261228", "signal_date": "20261228", "code": f"{k:06d}",
                     "name": f"n{k}", "corp_code": "", "kind": "자사주 취득", "method": "장내 매수", "amount": "1",
                     "market_cap": "1", "size_pct": str(2 + k), "ok": "1", "why": "", "title": "", "found_at": ""})
    rows.append({**rows[0], "rcept_no": "late", "code": "000000", "signal_date": DATES[-1], "size_pct": "9"})
    sig = pd.DataFrame(rows)
    b = BS.build_book(_px(), sig)
    assert len(b["closed"]) == 5 and sorted(c["code"] for c in b["closed"]) == [f"{k:06d}" for k in (2, 3, 4, 5, 6)]   # 규모 큰 5개
    assert sorted(x["code"] for x in b["slot_full"]) == ["000000", "000001"]
    c = b["closed"][0]
    assert c["entry_date"] == "20261229" and c["exit_date"] == DATES[DATES.index("20261228") + 15]
    assert [p["code"] for p in b["pending"]] == ["000000"]                # 마지막 날 신호 → 다음 날 매수 예정
    assert b["ret_pct"] > 0
    b2 = BS.build_book(_px(upto=8), sig.iloc[:1])
    assert len(b2["holding"]) == 1 and b2["holding"][0]["entry_date"] == "20261229"


def test_notify_once(monkeypatch, captured_notifications):
    b = {"closed": [{"name": "x", "net_pct": 3.2, "exit_date": "20270120"}], "last_date": "20270120", "ret_pct": 1.0,
         "start": BS.START, "holding": []}
    BS.notify([{"name": "가", "code": "000001", "kind": "자사주 취득", "size_pct": "3.0"}], b)
    assert any("자사주 가상" in m and "가(000001)" in m and "오늘 청산" in m for m in captured_notifications)


def test_kis_signal_bat_runs_it():
    bat = open(os.path.join(os.path.dirname(BS.__file__), "run_kis_signal.bat"), encoding="utf-8", errors="replace").read()
    assert "buyback_signal.py" in bat and bat.index("buyback_signal.py") > bat.index("ai_paper_trader.py")
