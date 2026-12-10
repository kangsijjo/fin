# -*- coding: utf-8 -*-
"""[§115 2026-12-10] 정지 스위치를 계좌별로 — 사고 난 계좌만 멈춘다.

실사례: 12-09 키움 **모의**계좌 주문 거부 판정(오발동)으로 하나뿐인 전체 스위치가 걸려
12-10 **본계좌** 오전 매수까지 빠졌다."""
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
OUTPUTS = os.path.dirname(HERE)
sys.path.insert(0, OUTPUTS)
sys.path.insert(0, HERE)

from test_trader_logic import _wd_env  # noqa: E402


@pytest.fixture
def ks(tmp_path, monkeypatch):
    import kill_switch as K
    monkeypatch.setattr(K, "STATE_PATH", str(tmp_path / "kill_switch.json"))
    return K


def test_engage_one_account_only_blocks_it(ks):
    assert ks.engage("order_blocked", "모의 거부", notify=False, account="kiwoom") is True
    assert ks.status("kiwoom")[0] is True
    assert ks.status("real")[0] is False, "모의계좌 사고로 본계좌가 멈추면 안 된다"
    assert ks.status("kis")[0] is False
    assert ks.buy_blocked("키움 안C", "kiwoom") is True
    assert ks.buy_blocked("본계좌", "real") is False
    assert ks.status()[0] is True and ks.status()[1]["engaged_accounts"] == ["kiwoom"]
    # 같은 계좌 재발동 없음, 다른 계좌는 따로 걸림
    assert ks.engage("no_run", "x", notify=False, account="kiwoom") is False
    assert ks.engage("no_run", "x", notify=False, account="kis") is True


def test_all_blocks_every_account(ks):
    ks.engage("manual", "점검", notify=False)          # 계좌 생략 = all
    for a in ("kiwoom", "kis", "real"):
        on, st, _ = ks.status(a)
        assert on and st["account"] == "all"


def test_release_one_or_all(ks):
    ks.engage("order_blocked", "a", notify=False, account="kiwoom")
    ks.engage("no_run", "b", notify=False, account="kis")
    assert ks.release("모의 확인", notify=False, account="kiwoom") is True
    assert ks.status("kiwoom")[0] is False and ks.status("kis")[0] is True
    assert ks.status("kiwoom")[1]["released_at"]
    assert ks.release("전부", notify=False) is True
    assert ks.status()[0] is False
    assert ks.release("또", notify=False) is False


def test_legacy_file_reads_as_all(ks):
    """옛 상태 파일(계좌 구분 없음) — 걸려 있으면 전체, 해제 기록은 모든 계좌의 해제 시점."""
    with open(ks.STATE_PATH, "w", encoding="utf-8") as f:
        json.dump({"engaged": True, "reason": "order_blocked", "reason_text": "r", "engaged_at": "2026-12-09 18:50:09"}, f)
    assert ks.status("real")[0] is True
    with open(ks.STATE_PATH, "w", encoding="utf-8") as f:
        json.dump({"engaged": False, "released_at": "2026-12-10 09:25:58", "prev": {}}, f)
    on, st, _ = ks.status("kiwoom")
    assert on is False and st["released_at"] == "2026-12-10 09:25:58"
    ks.engage("no_run", "x", notify=False, account="kis")          # 새 형식으로 저장돼도 옛 해제 기록 유지
    assert ks.status("kiwoom")[1]["released_at"] == "2026-12-10 09:25:58"


def test_released_at_takes_later_of_account_and_all(ks):
    with open(ks.STATE_PATH, "w", encoding="utf-8") as f:
        json.dump({"accounts": {"all": {"engaged": False, "released_at": "2026-12-01 09:00:00"},
                                "kis": {"engaged": False, "released_at": "2026-12-05 09:00:00"}}}, f)
    assert ks.status("kis")[1]["released_at"] == "2026-12-05 09:00:00"
    assert ks.status("real")[1]["released_at"] == "2026-12-01 09:00:00"


def test_fail_open_still(ks):
    with open(ks.STATE_PATH, "w", encoding="utf-8") as f:
        f.write("{ 깨짐")
    assert ks.buy_blocked("x", "real") is False


def test_cli_release_account(ks, monkeypatch, capsys):
    ks.engage("order_blocked", "a", notify=False, account="kiwoom")
    ks.engage("order_blocked", "b", notify=False, account="real")
    monkeypatch.setattr(ks, "release", lambda note="", notify=True, account=None: calls.append((note, account)))
    calls = []
    monkeypatch.setattr(sys, "argv", ["kill_switch.py", "release", "kiwoom", "확인함"])
    ks._cli()
    monkeypatch.setattr(sys, "argv", ["kill_switch.py", "release", "전부 확인"])
    ks._cli()
    assert calls == [("확인함", "kiwoom"), ("전부 확인", None)]


_ROW = ("09:00:05,buy,214370,케어젠,rsi_reversal,23,41250,3,False,,"
        "매수 거부: return_code=20 [2000](RC5006:모의투자 개인공매도이수전용 계좌입니다.)\n")


def test_watchdog_trips_only_the_failing_account(tmp_path, monkeypatch):
    import kill_switch as K
    monkeypatch.setattr(K, "STATE_PATH", str(tmp_path / "ks.json"))
    w = _wd_env(tmp_path, monkeypatch, ["20261208", "20261209", "20261210"], {("kiwoom", "20261210"): [_ROW]})
    monkeypatch.setattr(w, "_exit_fail_days", lambda *a, **k: {})
    res = w.check_account_blocked(3)
    assert res[0][2] is False and w._BLOCKED_ACCTS == ["kiwoom"]
    out = w.check_kill_switch(res)
    assert "키움 모의" in out[0][3]
    assert K.status("kiwoom")[0] is True
    assert K.status("real")[0] is False, "모의 사고가 본계좌를 멈췄다"
    assert K.status("kis")[0] is False


def test_watchdog_reads_real_ledger(tmp_path, monkeypatch):
    import kill_switch as K
    monkeypatch.setattr(K, "STATE_PATH", str(tmp_path / "ks.json"))
    w = _wd_env(tmp_path, monkeypatch, ["20261208", "20261209", "20261210"], {})
    (tmp_path / "db" / "kiwoom_real").mkdir(parents=True)
    from test_trader_logic import _LEDGER_HEAD
    (tmp_path / "db" / "kiwoom_real" / "orders_20261210.csv").write_text(
        _LEDGER_HEAD + _ROW.replace("모의투자 개인공매도이수전용 계좌입니다", "주문 불가 계좌"), encoding="utf-8-sig")
    res = w.check_account_blocked(3)
    assert res[0][2] is False and w._BLOCKED_ACCTS == ["real"] and "본계좌" in res[0][3]


def test_since_is_per_account(tmp_path, monkeypatch):
    """키움만 해제한 뒤면 키움의 옛 실패는 무시, 해제 안 한 KIS 실패는 그대로 잡는다."""
    import kill_switch as K
    monkeypatch.setattr(K, "STATE_PATH", str(tmp_path / "ks.json"))
    with open(K.STATE_PATH, "w", encoding="utf-8") as f:
        json.dump({"accounts": {"kiwoom": {"engaged": False, "released_at": "2026-12-10 09:25:00"}}}, f)
    kis_row = ("09:01:02,buy,030530,원익홀딩스,x,10,24950,시장가,False,,"
               "매수 불가 — [40910000] 모의투자 주문이 불가한 계좌입니다\n")
    w = _wd_env(tmp_path, monkeypatch, ["20261208", "20261209", "20261210"],
                {("kiwoom", "20261209"): [_ROW], ("kis", "20261209"): [kis_row]})
    res = w.check_account_blocked(3)
    assert w._BLOCKED_ACCTS == ["kis"], res


def test_exit_fail_days_split_by_account(tmp_path, monkeypatch):
    import watchdog as w
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "real_kiwoom_20261209.log").write_text("[실패] 111111 A 매도 오류: 무엇\n", encoding="utf-8")
    (logs / "kiwoom_20261210.log").write_text("[실패] 222222 B 매도 오류: 무엇\n", encoding="utf-8")
    monkeypatch.setattr(w, "_LOGS", str(logs))
    monkeypatch.setattr(w, "_OUT_LOGS", str(tmp_path / "none"))
    assert w._exit_fail_days(by_account=True) == {"real": 1, "kiwoom": 1}
    assert w._exit_fail_days() == 2, "합계(종전 동작)는 그대로"


def test_traders_check_their_own_account():
    import inspect
    import kiwoom_trader as kt
    import kis_trader as kx
    assert 'kill_switch.buy_blocked(LABEL, "kiwoom")' in inspect.getsource(kt.cmd_buy)
    assert 'kill_switch.status("real")' in inspect.getsource(kt._real_buy_allowed)
    assert 'kill_switch.buy_blocked("KIS 안D", "kis")' in inspect.getsource(kx.cmd_buy)
    src = open(os.path.join(OUTPUTS, "integrated_dashboard_server.py"), encoding="utf-8").read()
    assert 'KS.status("real")' in src
