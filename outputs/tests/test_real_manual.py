# -*- coding: utf-8 -*-
"""[§138 2026-12-18] 본계좌 직접 매매 기록(직접 매도 · 매수 주문 취소) — 자동 대조 + 수동 입력."""
import os
import sys
import json
import importlib

import pandas as pd
import pytest

OUTPUTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, OUTPUTS)

import real_manual as RM   # noqa: E402


@pytest.fixture
def rm(tmp_path, monkeypatch):
    d = tmp_path / "db" / "kiwoom_real"
    d.mkdir(parents=True)
    monkeypatch.setattr(RM, "DIR", str(d))
    return d


def _orders(d, date, rows):
    pd.DataFrame(rows, columns=RM.ORDER_FIELDS).to_csv(d / f"orders_{date}.csv", index=False, encoding="utf-8-sig")


def _ledger(d, rows):
    pd.DataFrame(rows, columns=["code", "entry_px", "strategy", "signal_date", "holding_days", "qty"]) \
        .to_csv(d / "kiwoom_positions.csv", index=False, encoding="utf-8-sig")


# ── 분류(kt00007 원문 → 사건) ─────────────────────────────────────────────
ROWS = [
    # 프로그램 매수(주문번호 0000101) → 사용자가 취소(0000105), 원주문 체결 0
    {"ord_no": "0000101", "stk_cd": "A111111", "stk_nm": "가", "io_tp_nm": "현금매수", "mdfy_cncl": "", "cntr_qty": "0",
     "ord_qty": "10", "ord_tm": "090100"},
    {"ord_no": "0000105", "stk_cd": "A111111", "stk_nm": "가", "io_tp_nm": "현금매수", "mdfy_cncl": "취소",
     "ori_ord": "0000101", "cnfm_qty": "10", "ord_tm": "093000"},
    # 사용자가 자동매매 종목 222222 를 직접 매도(체결 3주 @ 5,100)
    {"ord_no": "0000200", "stk_cd": "222222", "stk_nm": "나", "io_tp_nm": "현금매도", "mdfy_cncl": "", "cntr_qty": "3",
     "cntr_uv": "5100", "ord_tm": "101500"},
    # 프로그램 매도(주문번호가 프로그램 것) → 기록 안 함
    {"ord_no": "0000300", "stk_cd": "333333", "stk_nm": "다", "io_tp_nm": "현금매도", "cntr_qty": "5", "cntr_uv": "900"},
    # 직접만 산 종목 매도(ours 아님) → 기록 안 함
    {"ord_no": "0000400", "stk_cd": "444444", "stk_nm": "라", "io_tp_nm": "현금매도", "cntr_qty": "2", "cntr_uv": "100"},
    # 체결 0 인 직접 매도 주문 → 기록 안 함
    {"ord_no": "0000500", "stk_cd": "222222", "stk_nm": "나", "io_tp_nm": "현금매도", "cntr_qty": "0"},
    # 사용자가 직접 낸 매수를 취소(원주문이 프로그램 것 아님) → 기록 안 함
    {"ord_no": "0000600", "stk_cd": "555555", "io_tp_nm": "현금매수", "mdfy_cncl": "취소", "ori_ord": "0000599"},
]


def test_classify_picks_only_user_actions_on_program_positions():
    ev = RM.classify(ROWS, {"101", "300"}, set(), {"111111", "222222", "333333"}, "20261218")
    kinds = {(e["kind"], e["code"]) for e in ev}
    assert kinds == {("buy_cancel", "111111"), ("sell", "222222")}
    bc = [e for e in ev if e["kind"] == "buy_cancel"][0]
    assert bc["orig_no"] == "101" and bc["filled"] == 0 and bc["qty"] == 10
    s = [e for e in ev if e["kind"] == "sell"][0]
    assert s["qty"] == 3 and s["price"] == 5100 and s["source"] == "auto"


def test_classify_skips_code_the_program_sold_that_day():
    ev = RM.classify(ROWS, {"101", "300"}, {"222222"}, {"111111", "222222"}, "20261218")
    assert not any(e["kind"] == "sell" for e in ev), "그날 프로그램이 판 종목(주문번호 누락 대비)은 직접 매도로 안 본다"


# ── 기록 · 삭제 ───────────────────────────────────────────────────────────
def test_record_sell_appends_marked_order_row_and_dedupes(rm):
    _ledger(rm, [["222222", 5000, "rsi_vol", "20261210", 2, 3]])
    ev = {"kind": "sell", "date": "20261218", "time": "10:15:00", "code": "222222", "name": "나", "qty": 3,
          "price": 5100, "order_no": "200", "source": "auto"}
    ok, msg = RM.record(ev)
    assert ok, msg
    assert RM.record(dict(ev))[0] is False, "같은 주문번호는 한 번만"
    o = pd.read_csv(rm / "orders_20261218.csv", dtype=str)
    r = o.iloc[0]
    assert r["side"] == "sell" and r["msg"].startswith(RM.MARK) and r["strategy"] == "rsi_vol" and r["qty"] == "3"
    ok, _ = RM.delete(RM.load()[0]["key"])
    assert ok and RM.load() == []
    assert len(pd.read_csv(rm / "orders_20261218.csv")) == 0, "지우면 그 기록이 더한 주문 줄도 지운다"


def test_record_buy_cancel_fixes_ledger(rm):
    _ledger(rm, [["111111", 1000, "gc_for3d", "20261217", 0, 10], ["999999", 10, "x", "20261201", 5, 1]])
    ok, _ = RM.record({"kind": "buy_cancel", "date": "20261218", "code": "111111", "qty": 10, "filled": 0,
                       "order_no": "105", "orig_no": "101", "source": "manual"})
    assert ok
    led = pd.read_csv(rm / "kiwoom_positions.csv", dtype=str)
    assert list(led["code"].str.zfill(6)) == ["999999"], "한 주도 안 샀으면 원장 줄 삭제"
    keys, nos = RM.canceled_buy_orders()
    assert ("20261218", "111111") in keys and "101" in nos


def test_record_partial_cancel_keeps_filled_qty(rm):
    _ledger(rm, [["111111", 1000, "gc_for3d", "20261217", 0, 10]])
    RM.record({"kind": "buy_cancel", "date": "20261218", "code": "111111", "qty": 6, "filled": 4,
               "orig_no": "101", "source": "manual"})
    led = pd.read_csv(rm / "kiwoom_positions.csv", dtype=str)
    assert led.iloc[0]["qty"] == "4"
    assert RM.canceled_buy_orders() == (set(), set()), "일부라도 샀으면 '성공 매수'는 살아 있다"


def test_validate_rejects_bad_input(rm):
    assert RM.record({"kind": "sell", "date": "20261218", "code": "1234567", "qty": 1, "price": 1})[0] is False
    assert RM.record({"kind": "sell", "date": "20261218", "code": "222222", "qty": 0, "price": 1})[0] is False
    assert RM.record({"kind": "sell", "date": "1218", "code": "222222", "qty": 1, "price": 1})[0] is False
    e, _ = RM.validate({"kind": "sell", "date": "2026-12-18", "code": "5930", "qty": 1, "price": 1, "time": "093000"})
    assert e["date"] == "20261218" and e["code"] == "005930" and e["time"] == "09:30:00", "앞 0 빠진 코드·키움 시각 꼴 정리"
    assert RM.record({"kind": "buy", "date": "20261218", "code": "222222", "qty": 1})[0] is False, "직접 매수 편입은 범위 밖"


# ── 트레이더 연동 ─────────────────────────────────────────────────────────
def test_held_buy_map_skips_canceled_buy_and_reconcile_records(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KIWOOM_PROFILE", "real")
    d = tmp_path / "db" / "kiwoom_real"
    d.mkdir(parents=True)
    import real_account as RA
    monkeypatch.setattr(RA, "REAL_DIR", str(d))
    monkeypatch.setattr(RM, "DIR", str(d))
    import kill_switch as KS
    monkeypatch.setattr(KS, "status", lambda *a, **k: (False, None, None))
    import kiwoom_trader as kt
    kt = importlib.reload(kt)
    try:
        _orders(d, "20261218", [["09:01:00", "buy", "111111", "가", "gc_for3d", 10, 1000, "0", True, "0000101", "ok"],
                                ["09:01:01", "buy", "222222", "나", "rsi_vol", 3, 5000, "0", True, "0000102", "ok"]])
        _ledger(d, [["222222", 5000, "rsi_vol", "20261217", 0, 3]])
        assert {"111111", "222222"} <= set(kt._held_buy_map())

        class Acct:
            def account_order_execution_detail_request_kt00007(self, **k):
                return {"acnt_ord_cntr_prps_dtl": ROWS if k["ord_dt"] == "20261218" else [], "cont_yn": "N"}

        class Api:
            acct = Acct()
        monkeypatch.setattr(kt, "datetime", type("D", (), {"today": staticmethod(lambda: pd.Timestamp("2026-12-18").to_pydatetime()),
                                                            "now": staticmethod(lambda: pd.Timestamp("2026-12-18 15:40").to_pydatetime())}))
        import notifier
        monkeypatch.setattr(notifier, "safe_send", lambda *a, **k: None)
        new = kt._real_reconcile_fills(Api())
        assert len(new) == 2, new
        assert "111111" not in kt._held_buy_map(), "취소돼 한 주도 안 산 자동 매수로 원장을 되살리지 않는다"
        assert (d / "manual_probe.json").exists()
        assert kt._real_reconcile_fills(Api()) == [], "두 번 돌려도 중복 기록 없음"
        nos, sells = kt._program_orders(sorted(str(p) for p in d.glob("orders_*.csv")))
        assert "101" in nos and "222222" not in sells.get("20261218", set()), "직접 기록 줄은 프로그램 매도로 안 본다"
    finally:
        monkeypatch.delenv("KIWOOM_PROFILE", raising=False)
        importlib.reload(kt)


def test_status_calls_reconcile_before_ledger_heal():
    src = open(os.path.join(OUTPUTS, "kiwoom_trader.py"), encoding="utf-8").read()
    body = src[src.index("def cmd_status():"):]
    assert body.index("_real_reconcile_fills(api)") < body.index("ensure_kiwoom_ledger(pos)")
    assert "if REAL and not DRY:" in body[:body.index("_real_reconcile_fills(api)")]


# ── 대시보드 ─────────────────────────────────────────────────────────────
def test_dashboard_manual_api(tmp_path, monkeypatch):
    sys.argv = [sys.argv[0]]
    import integrated_dashboard_server as srv
    import real_account as RA
    from pathlib import Path
    monkeypatch.setattr(RA, "REAL_DIR", str(tmp_path))
    monkeypatch.setattr(srv, "REAL_DIR", Path(tmp_path))
    monkeypatch.setattr(RM, "DIR", str(tmp_path))
    c = srv.app.test_client()
    H, L = {"X-Dashboard-Action": "1"}, {"REMOTE_ADDR": "127.0.0.1"}
    ev = {"kind": "sell", "date": "20261218", "code": "222222", "qty": 2, "price": 5100}
    assert c.post("/api/real/manual", json={"action": "add", "ev": ev}, environ_base=L).status_code == 403, "CSRF"
    r = c.post("/api/real/manual", json={"action": "add", "ev": ev}, headers=H, environ_base=L).get_json()
    assert r["ok"], r
    rows = c.get("/api/real").get_json()["manual"]["rows"]
    assert len(rows) == 1 and rows[0]["source"] == "manual"
    r = c.post("/api/real/manual", json={"action": "delete", "key": rows[0]["key"]}, headers=H, environ_base=L).get_json()
    assert r["ok"] and RM.load() == []
    assert c.post("/api/real/manual", json={"action": "x"}, headers=H, environ_base=L).status_code == 400


def test_dashboard_pairs_buy_cancel_out_of_open_positions():
    import integrated_dashboard_server as srv
    df = pd.DataFrame([
        {"date": "20261218", "time": "09:01", "side": "buy", "code": "111111", "name": "가", "qty": 10, "price": 1000, "ok": True},
        {"date": "20261218", "time": "09:30", "side": "buy_cancel", "code": "111111", "name": "가", "qty": 10, "price": 0, "ok": True},
    ])
    assert srv._round_trip_trades(df, None) == [], "다 취소된 매수는 '보유중'으로 남지 않는다"


# ── [§140] 수정 ──────────────────────────────────────────────────────────
def test_update_rewrites_record_and_order_row(rm):
    _ledger(rm, [["222222", 5000, "rsi_vol", "20261210", 2, 3]])
    RM.record({"kind": "sell", "date": "20261218", "code": "222222", "qty": 3, "price": 5100, "source": "manual"})
    k = RM.load()[0]["key"]
    ok, msg = RM.update(k, {"qty": 2, "price": 5200, "note": "일부만"})
    assert ok, msg
    rows = RM.load()
    assert len(rows) == 1 and rows[0]["qty"] == "2" and rows[0]["price"] == "5200" and rows[0]["source"] == "manual"
    o = pd.read_csv(rm / "orders_20261218.csv", dtype=str)
    assert len(o) == 1 and o.iloc[0]["qty"] == "2" and o.iloc[0]["price"] == "5200", "주문 기록 줄도 새 값 하나만"
    assert RM.update(rows[0]["key"], {"qty": 2})[0] is False, "바뀐 것 없으면 안 고침"
    assert RM.update(rows[0]["key"], {"qty": 0})[0] is False, "잘못된 값이면 옛 기록 그대로"
    assert RM.load()[0]["qty"] == "2"


def test_update_auto_keeps_order_no_so_reconcile_does_not_readd(rm):
    ev = {"kind": "sell", "date": "20261218", "time": "10:15:00", "code": "222222", "name": "나", "qty": 3,
          "price": 5100, "order_no": "200", "source": "auto"}
    RM.record(ev)
    ok, _ = RM.update("sell#200", {"price": 5050})
    assert ok
    r = RM.load()[0]
    assert r["key"] == "sell#200" and r["source"] == "edited" and r["time"] == "10:15:00" and r["name"] == "나"
    assert RM.record(dict(ev))[0] is False, "자동 대조가 같은 체결을 또 넣지 않음"
    assert RM.load()[0]["price"] == "5050"


def test_deleted_auto_record_is_not_readded(rm):
    ev = {"kind": "sell", "date": "20261218", "code": "222222", "qty": 3, "price": 5100, "order_no": "200", "source": "auto"}
    RM.record(ev)
    RM.delete("sell#200")
    assert RM.record(dict(ev)) == (False, "지운 자동 기록 — 다시 넣지 않음")
    m = {"kind": "sell", "date": "20261218", "code": "222222", "qty": 3, "price": 5100, "source": "manual"}
    assert RM.record(m)[0], "수동으로 다시 넣는 건 됨"


def test_update_cancel_filled_frees_held_buy(rm):
    _ledger(rm, [["111111", 1000, "gc_for3d", "20261217", 0, 10]])
    RM.record({"kind": "buy_cancel", "date": "20261218", "code": "111111", "qty": 10, "filled": 0,
               "orig_no": "101", "order_no": "105", "source": "auto"})
    assert "101" in RM.canceled_buy_orders()[1]
    ok, _ = RM.update("buy_cancel#105", {"qty": 6, "filled": 4})
    assert ok and RM.canceled_buy_orders() == (set(), set()), "일부 체결로 고치면 성공 매수로 다시 봄"
    o = pd.read_csv(rm / "orders_20261218.csv", dtype=str)
    assert list(o["qty"]) == ["6"]


def test_dashboard_manual_update_api(tmp_path, monkeypatch):
    sys.argv = [sys.argv[0]]
    import integrated_dashboard_server as srv
    monkeypatch.setattr(RM, "DIR", str(tmp_path))
    c = srv.app.test_client()
    H, L = {"X-Dashboard-Action": "1"}, {"REMOTE_ADDR": "127.0.0.1"}
    RM.record({"kind": "sell", "date": "20261218", "code": "222222", "qty": 2, "price": 5100})
    k = RM.load()[0]["key"]
    r = c.post("/api/real/manual", json={"action": "update", "key": k, "ev": {"qty": 1, "price": 5100}}, headers=H, environ_base=L)
    assert r.status_code == 200 and RM.load()[0]["qty"] == "1"
    assert c.post("/api/real/manual", json={"action": "update", "key": "x", "ev": {}}, headers=H, environ_base=L).status_code == 400
    src = srv.HTML
    assert "function rmEdit(" in src and "action:'update'" in src


def test_classify_expired_program_buy_after_close():
    """[§143] 전일 종가+6호가 지정가가 장 마감까지 다 안 채워진 몫 → 매수 취소(미체결 만료). 장중엔 아직 기록 안 함."""
    rows = [{"ord_no": "0000700", "stk_cd": "381970", "stk_nm": "케이카", "io_tp_nm": "현금매수", "ord_qty": "344",
             "cntr_qty": "0", "ord_tm": "090005"},
            {"ord_no": "0000710", "stk_cd": "111111", "io_tp_nm": "현금매수", "ord_qty": "10", "cntr_qty": "4"},
            {"ord_no": "0000720", "stk_cd": "222222", "io_tp_nm": "현금매수", "ord_qty": "10", "cntr_qty": "10"},
            {"ord_no": "0000730", "stk_cd": "333333", "io_tp_nm": "현금매수", "ord_qty": "10", "cntr_qty": "0"}]   # 직접 낸 주문
    prog = {"700", "710", "720"}
    assert RM.classify(rows, prog, set(), set(), "20261221") == [], "장중(day_over=False)엔 기록 안 함"
    ev = {e["code"]: e for e in RM.classify(rows, prog, set(), set(), "20261221", day_over=True)}
    assert set(ev) == {"381970", "111111"}
    assert ev["381970"]["kind"] == "buy_cancel" and ev["381970"]["qty"] == 344 and ev["381970"]["filled"] == 0
    assert ev["381970"]["orig_no"] == "700" and "미체결 만료" in ev["381970"]["note"]
    assert ev["111111"]["qty"] == 6 and ev["111111"]["filled"] == 4
    rows.append({"ord_no": "0000740", "stk_cd": "381970", "io_tp_nm": "현금매수", "mdfy_cncl": "취소", "ori_ord": "0000700"})
    ev = RM.classify(rows, prog, set(), set(), "20261221", day_over=True)
    assert [e["order_no"] for e in ev if e["code"] == "381970"] == ["740"], "사용자가 취소했으면 취소 줄 하나만"
