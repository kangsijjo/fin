"""[§163] 공시 규모·방식별 반응(2단계) — 회사별 상세 받기(이어 받기·한도 멈춤), 1단계와 잇기, 규모·방식 표."""
import os
import sys
from datetime import date

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import dart_detail as DD  # noqa: E402


class _R:
    def __init__(self, j):
        self._j = j

    def json(self):
        return self._j


def _ev(n=120):
    rng = np.random.default_rng(0)
    rows = []
    for i in range(n):
        big = i % 2 == 0
        rows.append({"code": f"{i:06d}", "date": "20250102", "base_date": "20250102", "rcept_no": f"R{i}",
                     "corp_code": f"{i:08d}", "category": "유상증자", "norm": "유상증자결정",
                     "ex_same": 0.0, "ex_gap": 0.0, "ex_d1": 0.0, "ex_d5": 0.0, "ex_d15": 0.0,
                     "ex_buy15": (-0.08 if big else 0.02) + rng.normal(0, 0.01)})
    return pd.DataFrame(rows)


def test_fetch_per_corp_resume_and_quota(tmp_path, monkeypatch):
    monkeypatch.setattr(DD, "DETAIL_DIR", str(tmp_path))
    ev = _ev(6)
    calls = []

    def get(url, params=None, timeout=None):
        calls.append((url.rsplit("/", 1)[1], params["corp_code"]))
        if len(calls) == 4:
            return _R({"status": "020", "message": "한도"})
        i = int(params["corp_code"])
        return _R({"status": "000", "list": [{"rcept_no": f"R{i}", "corp_code": params["corp_code"],
                                               "nstk_ostk_cnt": "1,000", "bfic_tisstk_ostk": "10,000", "ic_mthn": "제3자배정증자"}]})
    r = DD.run_fetch(ev, get=get, key="k", today=date(2026, 12, 27), sleep=lambda x: None, log=lambda *a: None)
    assert r == "quota" and calls[0][0] == "piicDecsn.json"
    saved = pd.read_csv(tmp_path / "piicDecsn.csv", dtype=str)
    assert len(saved) == 3 and set(DD.load_state()["piicDecsn"]) == {f"{i:08d}" for i in range(3)}
    calls.clear()

    def get2(url, params=None, timeout=None):
        calls.append(params["corp_code"])
        i = int(params["corp_code"])
        return _R({"status": "000", "list": [{"rcept_no": f"R{i}", "corp_code": params["corp_code"]}]})
    assert DD.run_fetch(ev, get=get2, key="k", today=date(2026, 12, 27), sleep=lambda x: None, log=lambda *a: None) == "done"
    assert calls == [f"{i:08d}" for i in range(3, 6)]               # 받은 회사는 건너뜀
    assert len(pd.read_csv(tmp_path / "piicDecsn.csv", dtype=str)) == 6


def test_join_by_rcept_no_then_corp_nearest_date():
    ev = _ev(4)
    det = pd.DataFrame([{"rcept_no": "R0", "corp_code": "00000000", "x": "a"},
                        {"rcept_no": "2025010299999", "corp_code": "00000001", "x": "b"},    # 같은 날, 번호만 다름
                        {"rcept_no": "2025010300001", "corp_code": "00000002", "x": "c"},    # 다음 날 주요사항보고서
                        {"rcept_no": "2025012000001", "corp_code": "00000003", "x": "d"}])   # 18일 뒤 → 다른 건
    j = DD.join_detail(ev, det)
    assert sorted(j["code"]) == ["000000", "000001", "000002"] and set(j["x"]) == {"a", "b", "c"}


def test_analyze_size_buckets_and_method(tmp_path, monkeypatch):
    monkeypatch.setattr(DD, "DETAIL_DIR", str(tmp_path / "d"))
    monkeypatch.setattr(DD, "STUDY_DIR", str(tmp_path / "s"))
    os.makedirs(tmp_path / "d")
    ev = _ev(120)
    det = pd.DataFrame([{"rcept_no": f"R{i}", "corp_code": f"{i:08d}",
                         "nstk_ostk_cnt": f"{(5000 if i % 2 == 0 else 500):,}", "bfic_tisstk_ostk": "10,000",
                         "ic_mthn": "주주배정증자" if i % 2 == 0 else "제3자배정증자"} for i in range(120)])
    det.to_csv(tmp_path / "d" / "piicDecsn.csv", index=False, encoding="utf-8-sig")
    mcap = pd.DataFrame(columns=["code", "base_date", "market_cap"])
    tab, note = DD.analyze_one("유상증자", DD.SPECS["유상증자"], ev, mcap)
    assert "이어짐 120건" in note
    big = tab[tab["구분"] == "방식: 주주배정(실권주 공모 포함)"].iloc[0]
    small = tab[tab["구분"] == "방식: 제3자배정"].iloc[0]
    assert big["ex_buy15_mean"] < small["ex_buy15_mean"]
    assert any(str(g).startswith("규모") for g in tab["구분"])
    md = DD.run_analyze(ev=ev, mcap=mcap, log=lambda *a: None)
    assert "## 유상증자" in md and (tmp_path / "s" / "report2.md").exists()
    assert "상세 파일 없음" in md                                     # 받지 않은 API 는 표 없이 안내


def test_missing_size_column_lists_real_columns(tmp_path, monkeypatch):
    monkeypatch.setattr(DD, "DETAIL_DIR", str(tmp_path))
    pd.DataFrame([{"rcept_no": "R0", "corp_code": "00000000", "weird_col": "1"}]).to_csv(
        tmp_path / "piicDecsn.csv", index=False, encoding="utf-8-sig")
    tab, note = DD.analyze_one("유상증자", DD.SPECS["유상증자"], _ev(2), pd.DataFrame(columns=["code", "base_date", "market_cap"]))
    assert tab is None and "weird_col" in note


def test_method_and_purpose_grouping():
    assert DD._m_piic("주주배정후 실권주 일반공모") == "주주배정(실권주 공모 포함)" and DD._m_piic("제3자배정증자") == "제3자배정"
    assert DD._m_aq("코스닥시장을 통한 장내직접취득") == "장내 매수" and DD._m_aq("장외직접매수") == "장외 직접취득(특정인)"
    assert DD._m_pp("자기주식 취득 및 소각을 통한 주주가치 제고") == "소각 목적 포함"
    j = pd.DataFrame({"fdpp_op": ["1,000", "0", ""], "fdpp_dtrp": ["10", "500", ""],
                      "act_mktprcfl_cvprc_lwtrsprc": ["700", "1000", ""], "cv_prc": ["1000", "1000", ""]})
    assert list(DD._group_series(j, "fdpp", None)) == ["운영자금", "채무상환", "(빈칸)"]
    assert list(DD._group_series(j, "refix", None)) == ["70% 까지", "리픽싱 없음(100%)", "(빈칸)"]


def test_detail_from_latest_correction_joins_original():
    """[§165] DART 상세 API 는 마지막 정정본 접수번호로 준다 → 정정 → 원공시로 이어 붙인다."""
    disc = pd.DataFrame([
        {"corp_code": "00000001", "report_nm": "주요사항보고서(유상증자결정)", "rcept_no": "20250102000001"},
        {"corp_code": "00000001", "report_nm": "[기재정정]주요사항보고서(유상증자결정)", "rcept_no": "20250210000005"},
        {"corp_code": "00000001", "report_nm": "[기재정정]주요사항보고서(유상증자결정)", "rcept_no": "20250301000007"},
        {"corp_code": "00000002", "report_nm": "[기재정정]주요사항보고서(유상증자결정)", "rcept_no": "20250301000009"}])   # 원공시 없음
    cm = DD.build_corr_map(disc)
    assert cm == {"20250210000005": "20250102000001", "20250301000007": "20250102000001"}
    ev = _ev(2).assign(rcept_no=["20250102000001", "X"], corp_code=["00000001", "00000009"])
    det = pd.DataFrame([{"rcept_no": "20250301000007", "corp_code": "00000001", "x": "final"}])
    assert DD.join_detail(ev, det).empty                                   # 정정 연결 없이는 못 잇는다(날짜 차이 58일)
    j = DD.join_detail(ev, det, cm)
    assert list(j["x"]) == ["final"] and list(j["rcept_no"]) == ["20250102000001"]
