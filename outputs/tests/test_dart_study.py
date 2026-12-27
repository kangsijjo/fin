"""[§162] DART 과거 받기(이어 받기·한도 멈춤) + 공시 유형별 주가 반응표."""
import csv
import os
import sys
from datetime import date

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import dart_backfill as DB  # noqa: E402
import dart_event_study as DS  # noqa: E402


class _R:
    def __init__(self, j):
        self._j = j

    def json(self):
        return self._j


def _fake_get(quota_after=None):
    calls = []

    def get(url, params=None, timeout=None):
        calls.append(dict(params))
        if quota_after is not None and len(calls) > quota_after:
            return _R({"status": "020", "message": "요청 제한 초과"})
        b, cls, page = params["bgn_de"], params["corp_cls"], params["page_no"]
        rows = [{"corp_code": "1", "corp_name": "가", "stock_code": "005930" if cls == "Y" else "035720",
                 "corp_cls": cls, "report_nm": "단일판매ㆍ공급계약체결", "rcept_no": f"{b}{cls}{page}{i}",
                 "flr_nm": "가", "rcept_dt": b, "rm": ""} for i in range(2)]
        return _R({"status": "000", "list": rows, "total_page": 2})
    return get, calls


def test_backfill_weeks_pages_and_resume(tmp_path, monkeypatch):
    monkeypatch.setattr(DB, "OUT_DIR", str(tmp_path))
    get, calls = _fake_get()
    r = DB.run("20261207", today=date(2026, 12, 22), get=get, key="k", sleep=lambda x: None, log=lambda *a: None)
    assert r == "done"
    # 3주(12-07~13, 14~20, 21) × (Y,K) × 2쪽 = 12 호출, 주 단위 범위(월~일)
    assert len(calls) == 12 and calls[0]["bgn_de"] == "20261207" and calls[0]["end_de"] == "20261213"
    assert all(c["corp_cls"] in ("Y", "K") for c in calls)
    rows = list(csv.DictReader(open(tmp_path / "2026-12" / "20261207.csv", encoding="utf-8-sig")))
    assert len(rows) == 8                                        # 2시장 × 2쪽 × 2건
    assert DB.load_state()["next_start"] == "20261222"
    # 다시 돌려도 받을 게 없음
    get2, calls2 = _fake_get()
    assert DB.run(today=date(2026, 12, 22), get=get2, key="k", sleep=lambda x: None, log=lambda *a: None) == "done"
    assert calls2 == []


def test_backfill_stops_on_quota_and_continues(tmp_path, monkeypatch):
    monkeypatch.setattr(DB, "OUT_DIR", str(tmp_path))
    get, _ = _fake_get(quota_after=5)                              # 첫 주(4호출) 끝, 둘째 주 중간에 한도
    r = DB.run("20261207", today=date(2026, 12, 22), get=get, key="k", sleep=lambda x: None, log=lambda *a: None)
    assert r == "quota" and DB.load_state()["next_start"] == "20261214"
    get2, calls2 = _fake_get()
    assert DB.run(today=date(2026, 12, 22), get=get2, key="k", sleep=lambda x: None, log=lambda *a: None) == "done"
    assert calls2[0]["bgn_de"] == "20261214"


def test_normalize_and_categorize():
    n, corr, sub = DS.normalize("[기재정정]주요사항보고서(전환사채권발행결정)")
    assert n == "전환사채권발행결정" and corr and not sub and DS.categorize(n) == "전환사채 발행"
    n, corr, sub = DS.normalize("단일판매ㆍ공급계약체결(자회사의 주요경영사항)")
    assert DS.categorize(n) == "공급계약 체결" and sub and not corr
    assert DS.categorize(DS.normalize("유무상증자결정")[0]) == "유무상증자"
    assert DS.categorize(DS.normalize("주요사항보고서(유상증자결정)")[0]) == "유상증자"
    assert DS.categorize(DS.normalize("연결재무제표기준영업(잠정)실적(공정공시)")[0]) == "잠정실적"
    assert DS.categorize(DS.normalize("[발행조건확정]증권신고서(지분증권)")[0]) == "증권신고서·투자설명서"
    assert DS.normalize("[발행조건확정]증권신고서(지분증권)")[1]
    assert DS.categorize("무언가이상한공시") == "기타"


def _px():
    dates = [f"202601{d:02d}" for d in range(1, 31)]
    rows = []
    for i, d in enumerate(dates):
        rows.append({"code": "000001", "date": d, "open": 100 + i, "close": 100 + i})      # 꾸준히 오름
        rows.append({"code": "000002", "date": d, "open": 100.0, "close": 100.0})          # 제자리
        rows.append({"code": "000003", "date": d, "open": 100.0, "close": 100.0})
    return pd.DataFrame(rows)


def test_returns_are_forward_only_and_market_relative():
    disc = pd.DataFrame([
        {"code": "000001", "date": "20260105", "report_nm": "단일판매ㆍ공급계약체결", "rcept_no": "1", "corp_cls": "K"},
        {"code": "000001", "date": "20260105", "report_nm": "[기재정정]단일판매ㆍ공급계약체결", "rcept_no": "2", "corp_cls": "K"},
        {"code": "000002", "date": "20260105", "report_nm": "유상증자결정", "rcept_no": "3", "corp_cls": "K"},
        {"code": "009999", "date": "20260105", "report_nm": "유상증자결정", "rcept_no": "4", "corp_cls": "K"},   # 가격 없음
    ])
    ev = DS.attach_returns(DS.build_events(disc), _px())
    assert len(ev) == 2                                              # 정정·가격 없는 종목 제외
    a = ev[ev["code"] == "000001"].iloc[0]
    i = 4                                                            # 20260105 = 5번째 날
    assert a["d5"] == pytest.approx((100 + i + 5) / (100 + i) - 1, rel=1e-5)
    assert a["buy15"] == pytest.approx((100 + i + 15) / (100 + i + 1) - 1, rel=1e-5)
    assert a["ex_d5"] == pytest.approx(a["d5"], rel=1e-5)           # 시장 중앙값 0(나머지 둘이 제자리)
    b = ev[ev["code"] == "000002"].iloc[0]
    assert b["ex_buy15"] == pytest.approx(0.0, abs=1e-6) and b["category"] == "유상증자"
    late = DS.attach_returns(DS.build_events(pd.DataFrame([
        {"code": "000001", "date": "20260125", "report_nm": "유상증자결정", "rcept_no": "9", "corp_cls": "K"}])), _px())
    assert np.isnan(late.iloc[0]["buy15"])                           # 15일 뒤가 없으면 비움(미래를 지어내지 않음)


def test_weekend_disclosure_uses_previous_trading_day():
    px = _px()
    px = px[px["date"] != "20260110"]                                # 10일을 휴장으로
    ev = DS.attach_returns(DS.build_events(pd.DataFrame([
        {"code": "000001", "date": "20260110", "report_nm": "유상증자결정", "rcept_no": "1", "corp_cls": "K"}])), px)
    r = ev.iloc[0]
    assert r["base_date"] == "20260109" and np.isnan(r["same"])


def test_run_writes_outputs(tmp_path):
    rows = []
    for k in range(40):
        d = f"202601{(k % 10) + 1:02d}"
        rows.append({"code": "000001", "date": d, "report_nm": "단일판매ㆍ공급계약체결", "rcept_no": f"a{k}", "corp_cls": "K"})
        rows.append({"code": "000002", "date": d, "report_nm": "유상증자결정", "rcept_no": f"b{k}", "corp_cls": "K"})
    by_cat, by_name, ev = DS.run(px=_px(), disc=pd.DataFrame(rows), out_dir=str(tmp_path), log=lambda *a: None)
    for f in ("by_category.csv", "by_name.csv", "events.csv.gz", "report.md", "latest.json"):
        assert (tmp_path / f).exists()
    assert set(by_cat.index) == {"공급계약 체결", "유상증자"}
    assert by_cat.loc["공급계약 체결", "ex_buy15_mean"] > by_cat.loc["유상증자", "ex_buy15_mean"]


def test_daily_collector_page_cap_raised():
    import inspect
    import dart_collector as DC
    assert inspect.signature(DC.fetch_disclosures).parameters["max_pages"].default >= 100
