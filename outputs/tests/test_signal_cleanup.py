"""[§157] 모의계좌 종료 뒤 신호 정리 — 18:30 은 본계좌 신호만, KIS 신호는 바로 끝, 가상매매 전략 신호는 virtual_signal 이 전부."""
import csv
import os
import sys

import pytest

import retired as RT
import signal_sources as SS


def test_live_signal_main_goes_real_only_when_kiwoom_retired(monkeypatch):
    import live_signal as ls
    monkeypatch.setattr(RT, "RETIRED", {"kiwoom": "2026-12-21", "kis": "2026-12-21"})
    called = {}
    monkeypatch.setattr(ls, "main_real_only", lambda: called.setdefault("real", True) and 0)
    monkeypatch.setattr(ls, "load_macro_daily", lambda *a, **k: (_ for _ in ()).throw(AssertionError("모의 경로를 타면 안 됨")))
    assert ls.main([]) == 0 and called["real"]


def test_live_signal_main_mock_path_when_not_retired(monkeypatch):
    import live_signal as ls
    monkeypatch.setattr(RT, "RETIRED", {})
    monkeypatch.setattr(ls, "main_real_only", lambda: (_ for _ in ()).throw(AssertionError("모의가 돌면 전체 경로")))
    monkeypatch.setattr(ls, "load_macro_daily", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("mock-path")))
    with pytest.raises(RuntimeError, match="mock-path"):
        ls.main([])


def test_kis_live_signal_exits_when_retired(monkeypatch):
    import kis_live_signal as K
    monkeypatch.setattr(RT, "RETIRED", {"kis": "2026-12-21"})
    monkeypatch.setattr(K, "load_macro_daily", lambda *a, **k: (_ for _ in ()).throw(AssertionError("계산하면 안 됨")))
    assert K.main() == 0


def test_virtual_targets_include_retired_mock_strategies(monkeypatch, tmp_path):
    import live_config as LC
    import virtual_config as VC
    import virtual_signal as VS
    monkeypatch.setenv("VIRTUAL_CONFIG_PATH", str(tmp_path / "vc.json"))
    live_eng = LC.load()["accounts"]["kis"]["strategies"][0]["engine"]
    row = lambda e: {"engine": e, "slots": 3, "exempt": False, "stop": None, "take": None, "holding": 20}
    ports = {p: {"strategies": [row(live_eng), row("bo_60d_mkt")]} for p in VC.PORTFOLIOS}
    from datetime import datetime
    VC.save(ports, now=datetime(2026, 12, 24, 10, 0))
    monkeypatch.setattr(RT, "RETIRED", {"kiwoom": "x", "kis": "x"})
    assert sorted(t[0] for t in VS.targets("20261224")) == sorted([live_eng, "bo_60d_mkt"])


def _w(p, rows):
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=["signal_date", "code", "strategy"])
        w.writeheader()
        for r in rows:
            w.writerow(r)


def test_signal_sources(tmp_path, monkeypatch):
    _w(tmp_path / "db" / "kiwoom_real" / "signals.csv", [{"signal_date": "20261222", "code": "1", "strategy": "a"}])
    _w(tmp_path / "db" / "virtual_signals.csv", [{"signal_date": "20261223", "code": "2", "strategy": "b"}])
    _w(tmp_path / "paper_signals.csv", [{"signal_date": "20261230", "code": "3", "strategy": "c"}])
    monkeypatch.setattr(RT, "RETIRED", {"kiwoom": "x", "kis": "x"})
    act = SS.active(str(tmp_path))
    assert len(act) == 2 and SS.latest_date(act) == "20261223", "끝낸 모의 파일은 '지금 쌓이는 파일'이 아님"
    assert SS.latest_date(SS.every(str(tmp_path))) == "20261230"
    assert SS.label(act[0]) == "본계좌" and SS.label(act[1]) == "가상매매"
    monkeypatch.setattr(RT, "RETIRED", {})
    assert len(SS.active(str(tmp_path))) == 4


def test_credit_collector_targets_all_signal_files(tmp_path, monkeypatch):
    import credit_collector as CC
    from datetime import datetime
    d = datetime.today().strftime("%Y%m%d")
    _w(tmp_path / "db" / "kiwoom_real" / "signals.csv", [{"signal_date": d, "code": "000111", "strategy": "a"}])
    _w(tmp_path / "db" / "virtual_signals.csv", [{"signal_date": d, "code": "000222", "strategy": "b"}])
    _w(tmp_path / "paper_signals.csv", [{"signal_date": "20200101", "code": "000333", "strategy": "c"}])
    monkeypatch.chdir(tmp_path)
    codes = CC.target_codes()
    assert "000111" in codes and "000222" in codes and "000333" not in codes


def test_dashboard_tasks_buttons_and_fresh_fix():
    sys.argv = [sys.argv[0]]
    import integrated_dashboard_server as D
    import fresh_fix as FF
    assert D._RUN_TASKS["virtual_signal"][-2:] == [str(D.BASE / "virtual_signal.py"), "--with-paper"]
    assert FF.SIGNAL_BUTTONS == ("본계좌 신호", "가상매매 신호·재계산")
    h = D.HTML
    assert ">본계좌 신호</button>" in h and ">가상매매 신호·재계산</button>" in h and 'id="ch-sig-file"' in h
    import retired as R
    if R.is_retired("kiwoom"):
        assert str(D._sig_view_csv()).endswith(os.path.join("db", "kiwoom_real", "signals.csv"))


def test_watchdog_labels():
    import inspect
    import watchdog as W
    src = inspect.getsource(W.check_signals)
    assert "본계좌 신호생성(18:30)" in src and "가상매매 신호·재계산(18:31)" in src
