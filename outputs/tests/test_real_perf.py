# -*- coding: utf-8 -*-
"""[§121 2026-12-10] 본계좌 투자 원금(입출금 내역)·현재 평가(자동매매 기준)·누적 수익률."""
import json
import os
import sys
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
OUTPUTS = os.path.dirname(HERE)
sys.path.insert(0, OUTPUTS)


def test_classify_cashflow():
    import kiwoom_trader as KT
    f = KT._classify_cashflow
    assert f({"io_tp_nm": "입금", "rmrk_nm": "이체입금", "trde_amt": "000000006130000"}) == 6130000
    assert f({"io_tp_nm": "출금", "rmrk_nm": "이체출금", "trde_amt": "-000000000500000"}) == -500000
    assert f({"io_tp_nm": "입금", "rmrk_nm": "예탁금이용료", "trde_amt": "120"}) is None, "이자는 투자금 아님"
    assert f({"io_tp_nm": "입금", "rmrk_nm": "배당금입금", "trde_amt": "3000"}) is None
    assert f({"io_tp_nm": "", "rmrk_nm": "무엇", "trde_amt": "100"}) is None
    assert f({"io_tp_nm": "입금", "trde_amt": "", "exct_amt": "2657"}) == 2657, "거래금액이 비면 정산금액"
    assert f({"io_tp_nm": "입금", "rmrk_nm": "대체입금", "trde_kind_nm": "입출금", "trde_amt": "000000000002657"}) == 2657, \
        "[§144] 거래종류 '입출금'의 '출금' 글자에 속지 않음(12-21 확인한 실제 응답)"
    assert f({"io_tp_nm": "출금", "rmrk_nm": "이체출금", "trde_kind_nm": "입출금", "trde_amt": "552006"}) == -552006


def test_real_cashflow_writes(tmp_path, monkeypatch):
    import kiwoom_trader as KT
    monkeypatch.setattr(KT, "ORDERS_DIR", str(tmp_path))
    seen = {}

    def kt00015(**kw):
        seen.update(kw)
        return {"trst_ovrl_trde_prps_array": [
            {"trde_dt": "20261208", "io_tp_nm": "입금", "rmrk_nm": "이체입금", "trde_amt": "6127521"},
            {"trde_dt": "20261103", "io_tp_nm": "입금", "rmrk_nm": "이체입금", "trde_amt": "2657"},
            {"trde_dt": "20261121", "io_tp_nm": "입금", "rmrk_nm": "예탁금이용료", "trde_amt": "3"}]}
    api = SimpleNamespace(acct=SimpleNamespace(comprehensive_transaction_history_request_kt00015=kt00015))
    out = KT._real_cashflow(api, today="20261210")
    assert seen["transaction_type"] == "1" and seen["end_date"] == "20261210"
    assert [z["date"] for z in out["items"]] == ["20261103", "20261208"], "날짜순"
    d = json.load(open(tmp_path / "cashflow.json", encoding="utf-8"))
    assert sum(z["amount"] for z in d["items"]) == 6130178 and len(d["skipped"]) == 1
    assert (tmp_path / "cashflow_probe.json").exists()


def test_real_perf_math():
    import integrated_dashboard_server as D
    cf = {"items": [{"date": "20261103", "amount": 2657}, {"date": "20261208", "amount": 6127521}], "fetched": "x"}
    snap = {"total_eval": 6169550, "positions": [
        {"code": "a", "qty": 10, "bot_qty": 10, "pnl": 1000},
        {"code": "b", "qty": 10, "bot_qty": 0, "pnl": 5000},          # 직접 보유 → 손익 뺌
        {"code": "c", "qty": 10, "bot_qty": 5, "pnl": -2000}]}         # 절반 직접 → −1000 뺌
    P = D._real_perf(snap, cf, today="20261210")
    assert P["invested"] == 6130178 and P["start"] == "20261208", "10만 원 미만 시험 입금은 시작일에서 뺌"
    assert P["first"] == "20261103" and P["days"] == 2
    assert P["manual_pnl"] == 4000 and P["value"] == 6169550 - 4000
    assert P["profit"] == 6165550 - 6130178 and P["pct"] == round((6165550 - 6130178) / 6130178 * 100, 2)
    assert D._real_perf(snap, None) is None and D._real_perf(snap, {"items": []}) is None


def test_status_calls_cashflow_only_for_real():
    import inspect
    import kiwoom_trader as KT
    src = inspect.getsource(KT.cmd_status)
    assert "if REAL:" in src and "_real_cashflow(api)" in src
    s = open(os.path.join(OUTPUTS, "integrated_dashboard_server.py"), encoding="utf-8").read()
    assert 'out["perf"] = _real_perf(snap, cf, principal=_pr)' in s and "입금−출금" in s   # [§150] 직접 넣은 원금 우선
