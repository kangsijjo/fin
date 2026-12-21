"""[§150] 본계좌 퍼센트 기준 전략별 성과 · 직접 넣은 원금 · 강도매매 누적(합계)%."""
import os
import pytest

import integrated_dashboard_server as D
import real_manual as RM


def test_strategy_pct_equal_weight_regardless_of_amount():
    trades = [
        {"strategy": "A", "pnl_pct": 10.0, "buy_amt": 10_000_000},
        {"strategy": "A", "pnl_pct": -4.0, "buy_amt": 10_000},      # 금액이 작아도 같은 무게
        {"strategy": "B", "pnl_pct": 3.0},
        {"strategy": "B", "open": True, "pnl_pct": 50.0},          # 보유 중 줄은 끝난 매매에서 뺌
        {"strategy": "C", "pnl_pct": None},
    ]
    pos = [{"strategy": "B", "pnl_pct": -2.0}, {"strategy": "D", "pnl_pct": 1.0}]
    sp = D._strategy_pct(trades, pos)
    rows = {r["strategy"]: r for r in sp["rows"]}
    assert rows["A"]["n"] == 2 and rows["A"]["sum"] == 6.0 and rows["A"]["avg"] == 3.0 and rows["A"]["win_pct"] == 50.0
    assert rows["B"]["n"] == 1 and rows["B"]["open_n"] == 1 and rows["B"]["open_avg"] == -2.0
    assert rows["D"]["n"] == 0 and rows["D"]["sum"] is None and rows["D"]["open_n"] == 1
    assert "C" not in rows
    assert [r["strategy"] for r in sp["rows"]][:2] == ["A", "B"]          # 누적(합계) 높은 순, 끝난 매매 없는 건 뒤
    T = sp["total"]
    assert T["n"] == 3 and T["sum"] == 9.0 and T["open_n"] == 2


def test_strategy_pct_empty():
    sp = D._strategy_pct([], [])
    assert sp["rows"] == [] and sp["total"]["n"] == 0 and sp["total"]["sum"] is None


@pytest.fixture
def rmdir(tmp_path, monkeypatch):
    monkeypatch.setattr(RM, "DIR", str(tmp_path))
    return tmp_path


def test_principal_set_get_clear(rmdir):
    assert RM.get_principal() is None
    ok, _ = RM.set_principal("6,140,720", "2026-12-08", "첫 입금")
    assert ok
    p = RM.get_principal()
    assert p["amount"] == 6140720 and p["date"] == "20261208" and p["note"] == "첫 입금"
    assert RM.set_principal(0, "20261208")[0] is False
    assert RM.set_principal(100, "2026-13-40")[0] is False
    assert RM.set_principal("abc", "20261208")[0] is False
    assert RM.clear_principal()[0] is True and RM.get_principal() is None
    assert RM.clear_principal()[0] is False


def test_real_perf_with_principal_adds_only_later_flows():
    snap = {"total_eval": 6_194_248, "positions": []}
    cf = {"fetched": "x", "items": [{"date": "20261103", "amount": 2657},
                                    {"date": "20261221", "amount": -552006}]}
    P = D._real_perf(snap, cf, today="20261221", principal={"amount": 6140720, "date": "20261208"})
    assert P["source"] == "manual" and P["invested"] == 6140720 - 552006
    assert P["start"] == "20261208" and P["days"] == 13 and P["n_flows"] == 1
    assert P["profit"] == 6194248 - 5588714 and P["pct"] == round((6194248 - 5588714) / 5588714 * 100, 2)
    # 원금 없으면 예전처럼(키움 입출금만) — 이 예는 입금−출금이 음수라 계산 불가
    assert D._real_perf(snap, cf, today="20261221") is None
    # 잔고 스냅샷 없으면 None
    assert D._real_perf(None, cf, principal={"amount": 1, "date": "20261208"}) is None


def test_principal_api_guarded_and_works(rmdir, monkeypatch):
    c = D.app.test_client()
    r = c.post("/api/real/principal", json={"amount": 6140720, "date": "20261208"},
               headers={"X-Dashboard-Action": "1"}, environ_base={"REMOTE_ADDR": "127.0.0.1"})
    assert r.status_code == 200, r.get_json()
    assert RM.get_principal()["amount"] == 6140720
    r = c.post("/api/real/principal", json={"amount": 6140720, "date": "20261208"},
               environ_base={"REMOTE_ADDR": "127.0.0.1"})           # 행동 헤더 없음
    assert r.status_code in (400, 403)
    r = c.post("/api/real/principal", json={"clear": True},
               headers={"X-Dashboard-Action": "1"}, environ_base={"REMOTE_ADDR": "127.0.0.1"})
    assert r.status_code == 200 and RM.get_principal() is None


def test_dashboard_html_has_pct_sections():
    h = D.HTML
    assert 'id="real-stratpct"' in h and 'id="real-cum"' in h
    assert "realPrincipal()" in h and "누적(합계)" in h and "sumOf(s)" in h


def test_ai_paper_by_strategy_sum_net():
    import inspect, ai_paper_trader as A
    src = inspect.getsource(A)
    assert '"sum_net"' in src and 'key=lambda r: -r["sum_net"]' in src
