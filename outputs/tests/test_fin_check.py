"""[§171] 재무 과거 받기(100곳 묶음·이어 받기·한도) + 과거 시점 재무 지표(TTM·2년 적자·잠식) + 매매 비교."""
import os
import sys
from datetime import date

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import dart_fin_backfill as FB  # noqa: E402
import fin_trade_check as FC  # noqa: E402


class _R:
    def __init__(self, j):
        self._j = j

    def json(self):
        return self._j


def test_backfill_chunks_resume_quota(tmp_path, monkeypatch):
    monkeypatch.setattr(FB, "OUT_DIR", str(tmp_path))
    monkeypatch.setattr(FB, "CHUNK", 2)
    calls = []

    def get(url, params=None, timeout=None):
        calls.append((params["bsns_year"], params["reprt_code"], params["corp_code"]))
        if len(calls) == 5:
            return _R({"status": "020", "message": "한도"})
        return _R({"status": "000", "list": [{"corp_code": c, "bsns_year": params["bsns_year"], "reprt_code": params["reprt_code"],
                                               "fs_div": "CFS", "sj_div": "IS", "account_nm": "영업이익", "rcept_no": "x",
                                               "thstrm_amount": "1"} for c in params["corp_code"].split(",")]})
    codes = ["00000001", "00000002", "00000003"]
    assert FB.run(codes, get=get, key="k", today=date(2017, 6, 1), sleep=lambda x: None, log=lambda *a: None) == "quota"
    assert calls[0][2] == "00000001,00000002" and calls[1][2] == "00000003"
    n_before = len(calls)
    calls.clear()

    def get2(url, params=None, timeout=None):
        calls.append(1)
        return _R({"status": "013"})
    assert FB.run(codes, get=get2, key="k", today=date(2017, 6, 1), sleep=lambda x: None, log=lambda *a: None) == "done"
    assert len(calls) == 4 * 2 - (n_before - 1)                         # 받은 묶음은 건너뜀
    assert len(pd.read_csv(tmp_path / "2017_11013.csv")) == 3


def _row(year, reprt, filed, op, ni, equity=100.0, capital=50.0, liab=50.0, cum=True, fs="CFS", code="000001"):
    out = []
    for acc, v in (("영업이익", op), ("당기순이익", ni), ("자본총계", equity), ("자본금", capital), ("부채총계", liab)):
        isk = acc in ("영업이익", "당기순이익")
        out.append({"corp_code": "C" + code, "stock_code": code, "bsns_year": str(year), "reprt_code": reprt, "fs_div": fs,
                    "account_nm": acc, "rcept_no": f"{filed}000001",
                    "thstrm_amount": str(v if (reprt == "11011" or not isk) else -999),
                    "thstrm_add_amount": str(v) if (isk and reprt != "11011" and cum) else ""})
    return out


def _fin(tmp):
    rows = []
    rows += _row(2022, "11011", "20230320", op=-10, ni=-20)                # 2022 연간 적자
    rows += _row(2023, "11013", "20230515", op=-3, ni=-4)
    rows += _row(2023, "11011", "20240320", op=-5, ni=-6)                 # 2023 연간 적자 → 2년 연속
    rows += _row(2024, "11013", "20240515", op=8, ni=9, equity=40.0)      # 1분기 흑자, 자본 40 < 자본금 50 → 부분잠식
    rows += _row(2023, "11011", "20240320", op=999, ni=999, fs="OFS")    # 별도는 연결이 있으면 안 씀
    os.makedirs(tmp, exist_ok=True)
    df = pd.DataFrame(rows)
    for (y, r), g in df.groupby(["bsns_year", "reprt_code"]):
        g.to_csv(os.path.join(tmp, f"{y}_{r}.csv"), index=False, encoding="utf-8-sig")


def test_point_in_time_ttm_and_flags(tmp_path):
    _fin(tmp_path)
    fin = FC.load_fin(str(tmp_path))
    pit = FC.point_in_time(fin).set_index("filed")
    assert pit.loc["20240320", "ttm_op"] == -5 and bool(pit.loc["20240320", "op_loss_2y"])
    assert pit.loc["20240515", "ttm_op"] == pytest.approx(-5 + 8 - (-3))            # 2023연간 + 2024Q1 - 2023Q1
    assert pit.loc["20240515", "ttm_ni"] == pytest.approx(-6 + 9 - (-4))
    assert pd.isna(pit.loc["20230515", "ttm_op"])                                   # 2022 Q1 누적이 없어 TTM 불가


def test_attach_uses_only_filed_reports_and_labels(tmp_path):
    _fin(tmp_path)
    pit = FC.point_in_time(FC.load_fin(str(tmp_path)))
    tr = pd.DataFrame({"strategy": "s", "code": "000001", "net_pct": [1.0, -2.0, 3.0, 0.5],
                       "sig_date": ["20230319", "20240319", "20240320", "20240516"], "entry_date": "x"})
    mc = pd.DataFrame({"code": "000001", "date": ["20240516"], "market_cap": [80.0]})
    m = FC.label(FC.attach(tr, pit, mc)).set_index("sig_date")
    assert bool(m.loc["20230319", "g_재무없음"])                                      # 첫 보고서 접수(3/20) 전날
    assert not bool(m.loc["20240319", "g_2년연속영업적자"])                            # 2023 사업보고서 접수 전 → 1년 적자만 앎
    assert bool(m.loc["20240320", "g_2년연속영업적자"]) and bool(m.loc["20240320", "g_★부실묶음"])
    r = m.loc["20240516"]
    assert bool(r["g_자본잠식(부분)"]) and bool(r["g_★부실묶음"]) and bool(r["g_PBR2~5"])   # 80/40 = 2.0
    t = FC.table(FC.label(FC.attach(tr, pit, mc))).set_index("그룹")
    assert t.loc["(전체)", "n"] == 4 and "부실 묶음을 빼면" in t.index


def test_stale_report_is_ignored(tmp_path):
    _fin(tmp_path)
    pit = FC.point_in_time(FC.load_fin(str(tmp_path)))
    tr = pd.DataFrame({"strategy": "s", "code": "000001", "net_pct": [1.0], "sig_date": ["20251001"], "entry_date": "x"})
    m = FC.label(FC.attach(tr, pit))
    assert bool(m["g_재무없음"].iloc[0])                                              # 마지막 보고서(2024-05) 후 15개월 넘음


def test_run_report(tmp_path):
    _fin(tmp_path / "fin")
    tr = pd.DataFrame({"strategy": ["s", "r"] * 3, "code": "000001", "net_pct": [1.0, -2, 3, 0.5, 2, -1],
                       "sig_date": ["20240320", "20240516", "20240601", "20240320", "20240516", "20240601"], "entry_date": "x"})
    FC.run(trades=tr, fin=FC.load_fin(str(tmp_path / "fin")), mcap=pd.DataFrame(columns=["code", "date", "market_cap"]),
           real={"r"}, out_dir=str(tmp_path), log=lambda *a: None)
    md = (tmp_path / "report5.md").read_text(encoding="utf-8")
    assert "## 전 전략" in md and "## 본계좌 — r" in md and "★부실묶음" in md


def test_robust_split_size_years():
    rng = np.random.default_rng(1)
    n = 4000
    m = pd.DataFrame({"net_pct": rng.normal(0, 1, n), "sig_date": [f"{2018 + (i % 8)}0601" for i in range(n)],
                      "market_cap": rng.uniform(1, 100, n)})
    bad = np.arange(n) % 5 == 0
    m.loc[bad, "net_pct"] -= 2.0
    m["g_★부실묶음"] = bad
    r = FC.robust(m, "★부실묶음")
    assert r["차이_앞(~2022)"] < -1.5 and r["차이_뒤(2023~)"] < -1.5 and r["차이_시총구간안"] < -1.5
    assert r["나빴던해"] == "8/8"


def test_dart_account_names_with_loss_suffix(tmp_path):
    """[§182] 실제 DART 주요계정 이름 '당기순이익(손실)'·'영업이익(손실)'도 읽는다 — 종전엔 순이익이 전부 비었다."""
    rows = _row(2023, "11011", "20240320", op=-5, ni=-6)
    for r in rows:
        r["account_nm"] = {"당기순이익": "당기순이익(손실)", "영업이익": "영업이익(손실)"}.get(r["account_nm"], r["account_nm"])
    pd.DataFrame(rows).to_csv(tmp_path / "2023_11011.csv", index=False, encoding="utf-8-sig")
    w = FC.load_fin(str(tmp_path))
    assert w.iloc[0]["ni"] == -6 and w.iloc[0]["op"] == -5


def test_prefix_match_does_not_catch_neighbours(tmp_path):
    """[§182] 핵심 이름으로 시작하면 받되, '영업비용'·'자본잉여금' 같은 이웃 계정은 안 잡는다."""
    rows = _row(2023, "11011", "20240320", op=-5, ni=-6)
    extra = dict(rows[0], account_nm="영업비용", thstrm_amount="777")
    extra2 = dict(rows[0], account_nm="당기순이익(순손실)", thstrm_amount="-6")
    rows = [r for r in rows if r["account_nm"] != "당기순이익"] + [extra, extra2]
    pd.DataFrame(rows).to_csv(tmp_path / "2023_11011.csv", index=False, encoding="utf-8-sig")
    w = FC.load_fin(str(tmp_path))
    assert w.iloc[0]["op"] == -5 and w.iloc[0]["ni"] == -6


def test_no_fin_split_by_listing_and_robust_unique():
    """[§184] 재무 없음을 '상장 1년 안'과 그 밖으로 나누고, 점검표에 고유 (종목·신호일) 건수."""
    m = pd.DataFrame({"code": ["000001", "000002", "000003"], "sig_date": ["20240601", "20240601", "20240601"],
                      "equity": [np.nan, np.nan, 100.0], "ttm_op": [np.nan, np.nan, 5.0], "ttm_ni": [np.nan, np.nan, 3.0],
                      "capital": [np.nan, np.nan, 50.0], "liab": [np.nan, np.nan, 50.0], "op_loss_2y": [False] * 3,
                      "net_pct": [1.0, 2.0, 3.0],
                      "_listed": pd.to_datetime(["2024-01-02", "2020-01-02", "2019-01-02"])})
    L = FC.label(m.copy())
    assert list(L["g_재무없음·상장1년안"]) == [True, False, False] and list(L["g_재무없음·상장1년넘음"]) == [False, True, False]
    big = pd.concat([L.assign(strategy=s) for s in ("a", "b")] * 20, ignore_index=True)
    r = FC.robust(big, "재무없음")
    assert r["n"] == 80 and r["n_고유"] == 2
