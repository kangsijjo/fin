# -*- coding: utf-8 -*-
"""[2026-12-07] 코스닥·코스피 → 국내 전체 하나로 합치기(unify_market) · 매일 수집(pykrx_collector)도 두 시장을 한 파일에."""
import json
import os
import sys
import types
from datetime import datetime

import pandas as pd
import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

COLS_NEW = ["code", "open", "high", "low", "close", "volume", "trading_value", "change_pct", "시가총액",
            "foreign_net", "inst_net", "date"]


def _csv(path, codes, date, old=False):
    rows = [[c, 100, 110, 90, 105, 1000, 10 ** 9, 1.5, 10 ** 11, 1.0, -1.0, date] for c in codes]
    df = pd.DataFrame(rows, columns=COLS_NEW)
    if old:                                            # 2018 코스닥 파일은 한글 열 이름
        df = df.rename(columns={"trading_value": "거래대금", "change_pct": "등락률"})
    df.to_csv(path, index=False, encoding="utf-8-sig")


@pytest.fixture
def um(tmp_path, monkeypatch):
    import unify_market as UM
    daily, kospi = tmp_path / "daily", tmp_path / "daily_kospi"
    daily.mkdir()
    kospi.mkdir()
    _csv(daily / "20180615.csv", ["060310", "035720"], "20180615", old=True)
    _csv(daily / "20261207.csv", ["060310"], "20261207")
    (daily / "20180616.csv.holiday").write_text("")
    _csv(kospi / "20180615.csv", ["005930", "000660"], "20180615")
    _csv(kospi / "20261207.csv", ["005930"], "20261207")
    (daily / "_daily_cache.pkl").write_text("x")
    sv2, ai = tmp_path / "strength_v2", tmp_path / "ai_model"
    sv2.mkdir()
    ai.mkdir()
    (sv2 / "gc_for3d.json").write_text('{"old": 1}')
    (ai / "model.json").write_text('{"old": 1}')
    feat = tmp_path / "strength_feat.pkl"
    feat.write_text("old-feat")
    for k, v in dict(DAILY_DIR=str(daily), KOSPI_DIR=str(kospi), BACKUP_ROOT=str(tmp_path / "_unify_backup"),
                     STRENGTH_DIR=str(sv2), AI_DIR=str(ai), FEAT_CACHE=str(feat)).items():
        monkeypatch.setattr(UM, k, v)
    monkeypatch.setattr(UM, "_notify", lambda m: None)
    UM.T = tmp_path
    return UM


AFTER_CLOSE = datetime(2026, 12, 7, 23, 0)


def test_merge_combines_markets_into_daily_with_backup(um):
    ok, info = um.merge(fill=False, log=lambda *a: None, now=AFTER_CLOSE)
    assert ok, info
    d = pd.read_csv(os.path.join(um.DAILY_DIR, "20180615.csv"), dtype={"code": str})
    assert set(d["code"]) == {"060310", "035720", "005930", "000660"}
    assert "trading_value" in d.columns and "거래대금" not in d.columns, "옛 한글 열을 지금 이름으로 맞춤"
    assert d["trading_value"].notna().all()
    assert "market" not in d.columns, "시장 구분 열을 만들지 않는다(문자열 열이 숫자 집계를 깨뜨릴 수 있음)"
    assert os.path.exists(os.path.join(um.DAILY_DIR, "20180616.csv.holiday"))
    assert not os.path.exists(os.path.join(um.DAILY_DIR, "_daily_cache.pkl")), "로더 캐시를 지워 국내 전체로 다시 만든다"
    assert not os.path.exists(um.FEAT_CACHE), "거래대금 순위 피처가 유니버스에 따라 달라짐 → 처음부터"
    assert not os.path.exists(um.KOSPI_DIR), "코스피 폴더는 백업으로 옮김(아무도 따로 읽지 않게)"
    mk = um.read_marker()
    assert mk["state"] == "merged" and mk["rows_kospi"] == 3
    bk = os.path.join(mk["backup"], "daily_kosdaq", "20180615.csv")
    assert set(pd.read_csv(bk, dtype={"code": str})["code"]) == {"060310", "035720"}, "합치기 전 코스닥 원본 백업"
    assert os.path.exists(os.path.join(mk["backup"], "strength_v2", "gc_for3d.json"))
    ok2, info2 = um.merge(fill=False, log=lambda *a: None, now=AFTER_CLOSE)
    assert not ok2 and "이미 합쳐져" in info2["why"]


def test_merge_refuses_when_kospi_days_missing_or_in_trading_hours(um):
    os.remove(os.path.join(um.KOSPI_DIR, "20261207.csv"))
    ok, info = um.merge(fill=False, log=lambda *a: None, now=AFTER_CLOSE)
    assert not ok and info["missing"] == ["20261207"], "시장 하나가 빠진 날이 끼면 지표가 조용히 틀어진다"
    ok, info = um.merge(fill=False, log=lambda *a: None, now=datetime(2026, 12, 8, 10, 0))
    assert not ok and "장중" in info["why"]
    assert not os.path.exists(um.marker_path()), "거부하면 아무것도 바꾸지 않는다"


def test_merge_resumes_with_original_backup(um, monkeypatch):
    calls = []
    real = um.backup
    monkeypatch.setattr(um, "backup", lambda *a, **k: calls.append(1) or real(*a, **k))
    um._write_marker({"state": "merging", "backup": str(um.T / "_unify_backup" / "first")})
    os.makedirs(um.T / "_unify_backup" / "first" / "daily_kosdaq")
    ok, info = um.merge(fill=False, log=lambda *a: None, now=AFTER_CLOSE)
    assert ok and not calls, "중간에 멈춘 합치기는 처음 백업을 그대로 쓴다(반쯤 합친 파일을 백업하면 안 됨)"
    assert info["backup"].endswith("first")


def test_rollback_restores_everything_and_splits_new_days(um):
    um.merge(fill=False, log=lambda *a: None, now=AFTER_CLOSE)
    _csv(os.path.join(um.DAILY_DIR, "20261208.csv"), ["060310", "005930"], "20261208")     # 합친 뒤 매일 수집분
    with open(os.path.join(um.STRENGTH_DIR, "gc_for3d.json"), "w") as f:
        f.write('{"new": 1}')
    ok, info = um.rollback(log=lambda *a: None)
    assert ok and info["post_merge_days"] == 1
    d = pd.read_csv(os.path.join(um.DAILY_DIR, "20180615.csv"), dtype={"code": str})
    assert set(d["code"]) == {"060310", "035720"}
    n = pd.read_csv(os.path.join(um.DAILY_DIR, "20261208.csv"), dtype={"code": str})
    assert set(n["code"]) == {"060310"}, "합친 뒤 받은 날은 코스닥 종목만 남김"
    k = pd.read_csv(os.path.join(um.KOSPI_DIR, "20261208.csv"), dtype={"code": str})
    assert set(k["code"]) == {"005930"}, "그 날의 코스피 종목은 코스피 폴더로"
    assert json.load(open(os.path.join(um.STRENGTH_DIR, "gc_for3d.json"))) == {"old": 1}
    assert open(um.FEAT_CACHE).read() == "old-feat"
    assert um.read_marker() is None


def _fake_pykrx(monkeypatch, empty=()):
    def ohlcv(date, market):
        if market in empty:
            return pd.DataFrame()
        codes = {"KOSDAQ": ["060310"], "KOSPI": ["005930"]}[market]
        return pd.DataFrame({"시가": [1] * len(codes), "고가": [1] * len(codes), "저가": [1] * len(codes),
                             "종가": [1] * len(codes), "거래량": [1] * len(codes), "거래대금": [1] * len(codes),
                             "등락률": [0.0] * len(codes), "시가총액": [1] * len(codes)},
                            index=pd.Index(codes, name="티커"))

    def net(d1, d2, market, who):
        codes = {"KOSDAQ": ["060310"], "KOSPI": ["005930"]}[market]
        return pd.DataFrame({"순매수거래대금": [5] * len(codes)}, index=pd.Index(codes, name="티커"))

    stock = types.SimpleNamespace(get_market_ohlcv=ohlcv, get_market_net_purchases_of_equities_by_ticker=net)
    monkeypatch.setitem(sys.modules, "pykrx", types.SimpleNamespace(stock=stock))
    sys.modules.pop("pykrx_collector", None)
    import pykrx_collector as PC
    monkeypatch.setattr(PC, "stock", stock)
    monkeypatch.setattr(PC.time, "sleep", lambda s: None)
    return PC


def test_daily_collector_gets_both_markets_after_unify(monkeypatch, tmp_path):
    PC = _fake_pykrx(monkeypatch)
    out = tmp_path / "daily"
    out.mkdir()
    monkeypatch.setattr(PC, "DATA_DIR", str(out))
    marker = tmp_path / "_UNIFIED.json"
    monkeypatch.setattr(PC, "_UNIFY_MARKER", str(marker))
    assert PC.collect_markets() == ("KOSDAQ",), "통합 전(또는 되돌린 뒤)엔 예전처럼 코스닥만"
    marker.write_text(json.dumps({"state": "merged"}))
    assert PC.collect_markets() == ("KOSDAQ", "KOSPI")
    PC.collect_macro_data("20261204", "20261204")
    d = pd.read_csv(out / "20261204.csv", dtype={"code": str})
    assert set(d["code"]) == {"060310", "005930"} and d["foreign_net"].tolist() == [5, 5]


def test_daily_collector_never_writes_half_a_day(monkeypatch, tmp_path):
    PC = _fake_pykrx(monkeypatch, empty=("KOSPI",))
    out = tmp_path / "daily"
    out.mkdir()
    monkeypatch.setattr(PC, "DATA_DIR", str(out))
    marker = tmp_path / "_UNIFIED.json"
    marker.write_text(json.dumps({"state": "retrained"}))
    monkeypatch.setattr(PC, "_UNIFY_MARKER", str(marker))
    PC.collect_macro_data("20261204", "20261204")
    assert not (out / "20261204.csv").exists(), "코스피만 빈 응답 = 스로틀 — 반쪽 파일을 쓰지 않음"
    assert not (out / "20261204.csv.holiday").exists(), "휴장 표시도 쓰지 않음(다음 실행이 다시 시도)"
