"""[§168] 자사주 전략 정식 백테스트 — 신호일·진입·청산 날짜, 권리락 제외, 칸·규모순, 비용, 정정 여부(clean), 보고서."""
import os
import sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import buyback_backtest as BB  # noqa: E402

DATES = [f"2025{m:02d}{d:02d}" for m in (1, 2) for d in range(1, 29)]


def _px(n_codes=4, ca_code=None):
    rows = []
    for k in range(n_codes):
        code = f"{k:06d}"
        for i, d in enumerate(DATES):
            p = 100.0 * (1 + 0.01 * i) if k % 2 == 0 else 100.0
            ch = 1.0 if k % 2 == 0 else 0.0
            if code == ca_code and i >= 10:
                p, ch = p / 2, (ch if i != 10 else 0.0)               # 10일째 권리락(원시가 반토막, KRX 등락률 0)
            rows.append({"code": code, "date": d, "open": p, "close": p, "change_pct": ch, "market_cap": 1e10})
    return pd.DataFrame(rows)


def _det():
    tsstk = pd.DataFrame([{"rcept_no": f"R{k}", "corp_code": f"{k:08d}", "aqpln_prc_ostk": "300,000,000",
                           "aq_mth": "장내직접취득"} for k in range(4)])
    tsstk.loc[3, "aq_mth"] = "장외직접취득"
    tsstk.loc[1, "rcept_no"] = "R1x"                                     # 1번은 정정본 번호로 옴
    return {"tsstkAqDecsn": tsstk, "tsstkAqTrctrCnsDecsn": pd.DataFrame(columns=["rcept_no", "corp_code", "ctr_prc"])}


def _ev():
    return pd.DataFrame([{"code": f"{k:06d}", "date": "20250105", "base_date": "20250105", "rcept_no": f"R{k}",
                          "corp_code": f"{k:08d}", "category": "자사주 취득"} for k in range(4)])


def test_candidates_only_on_market_and_size():
    mcap = _px()[["code", "date", "market_cap"]].rename(columns={"date": "base_date"})
    c = BB.candidates(_ev(), mcap, {"R1x": "R1"}, _det())
    assert sorted(c["code"]) == ["000000", "000001", "000002"]           # 장외(000003) 제외
    assert c["size_pct"].round(2).eq(3.0).all()
    assert c.set_index("code")["corrected"].to_dict() == {"000000": False, "000001": True, "000002": False}


def test_trade_dates_and_ca_exclusion():
    px = _px(ca_code="000002")
    dates, col, C, O = BB.price_panel(px)
    from strategies._swing_base import find_corporate_action_dates
    ca = find_corporate_action_dates(px[["code", "date", "close", "change_pct"]])
    cand = pd.DataFrame([{"code": f"{k:06d}", "date": "20250105", "kind": "자사주 취득", "size_pct": 3.0 - k * 0.1,
                          "corrected": False} for k in range(3)])
    tr = BB.build_trades(cand, dates, col, C, O, ca, hold=15)
    assert list(tr["code"]) == ["000000", "000001"]                       # 000002 는 보유 중 권리락 → 제외
    r = tr.iloc[0]
    assert r["signal_date"] == "20250105" and r["entry_date"] == "20250106" and r["exit_date"] == DATES[DATES.index("20250105") + 15]
    assert r["gross_pct"] == pytest.approx((C[r["i_out"], 0] / O[r["i_in"], 0] - 1) * 100)


def test_simulate_slots_size_order_and_costs():
    px = _px()
    dates, col, C, O = BB.price_panel(px)
    cand = pd.DataFrame([{"code": f"{k:06d}", "date": "20250105", "kind": "자사주 취득", "size_pct": s, "corrected": False}
                         for k, s in ((0, 2.0), (2, 5.0), (1, 1.0))])
    tr = BB.build_trades(cand, dates, col, C, O, {}, hold=10)
    tr["open_px"] = [O[i, col[c]] for i, c in zip(tr["i_in"], tr["code"])]
    eq, done = BB.simulate(tr, dates, C, col, slots=2, cost_fn=lambda d: 0.3)
    assert sorted(done["code"]) == ["000000", "000002"]                    # 칸 2개 → 규모 큰 둘
    g = float(tr.set_index("code").loc["000000", "gross_pct"])
    expect = 1 + 0.5 * (g / 100) + 0.5 * (g / 100) - 2 * 0.5 * (1 + g / 100) * 0.003
    assert eq.iloc[-1] == pytest.approx(expect, rel=1e-6)
    st = BB.stats(eq, done, lambda d: 0.3)
    assert st["매매"] == 2 and st["승률%"] == 100.0


def test_run_report(tmp_path, monkeypatch):
    import dart_detail as DD
    grid, keep = BB.run(px=_px(), ev=_ev(), corr_map={}, det_by_api=_det(), out_dir=str(tmp_path), log=lambda *a: None)
    assert (tmp_path / "report4.md").exists() and (tmp_path / "buyback_grid.csv").exists()
    md = (tmp_path / "report4.md").read_text(encoding="utf-8")
    assert "기본안 연도별" in md and "| 2025 |" in md
    assert set(grid["공시"]) == {"all", "clean"} and set(grid["칸"]) == set(BB.GRID_SLOTS)


def test_delisted_during_hold_is_kept_at_last_price():
    """[§168] 보유 중 정지·폐지로 청산일 종가가 없으면 버리지 않고 마지막 종가로 청산(생존 편향 방지)."""
    px = _px()
    m = (px["code"] == "000001") & (px["date"] > "20250110")
    px.loc[m, "close"] = 0.0                                              # 0 → 가격 없음(정지)
    px.loc[(px["code"] == "000001") & (px["date"] == "20250110"), "close"] = 60.0
    dates, col, C, O = BB.price_panel(px)
    cand = pd.DataFrame([{"code": "000001", "date": "20250105", "kind": "자사주 취득", "size_pct": 3.0, "corrected": False}])
    tr = BB.build_trades(cand, dates, col, C, O, {}, hold=15)
    assert len(tr) == 1 and bool(tr.iloc[0]["stale_exit"]) and tr.iloc[0]["gross_pct"] == pytest.approx(-40.0)
    assert BB.DROP["청산일 종가 없음→마지막 종가로 청산"] == 1
    tr["open_px"] = [O[i, col[c]] for i, c in zip(tr["i_in"], tr["code"])]
    eq, done = BB.simulate(tr, dates, C, col, slots=1, cost_fn=lambda d: 0.0)
    assert eq.iloc[-1] == pytest.approx(0.6)
