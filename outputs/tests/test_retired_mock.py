# -*- coding: utf-8 -*-
"""[§148 2026-12-21] 모의계좌(키움 안C · KIS 안D) 자동매매 종료 — 본계좌·강도·AI 는 그대로."""
import os
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
OUTPUTS = os.path.dirname(HERE)
sys.path.insert(0, OUTPUTS)
sys.path.insert(0, HERE)

import retired as RT   # noqa: E402

ENV = dict(os.environ, PYTHONIOENCODING="utf-8")


def test_retired_accounts():
    assert RT.is_retired("kiwoom") and RT.is_retired("kis") and not RT.is_retired("kiwoom_real")
    assert "키움 모의(안C)" in RT.note("kiwoom")


@pytest.mark.parametrize("script,args,env", [
    ("kiwoom_trader.py", ["buy"], {}),
    ("kiwoom_trader.py", ["daily-am"], {}),
    ("kiwoom_trader.py", ["plan-next"], {}),
    ("kis_trader.py", ["daily"], {}),
    ("kis_trader.py", ["stopcheck"], {}),
])
def test_mock_traders_exit_without_doing_anything(script, args, env, tmp_path):
    """모의 트레이더는 실행하자마자 끝(증권사 호출·주문 없음, 종료코드 0)."""
    r = subprocess.run([sys.executable, os.path.join(OUTPUTS, script)] + args, cwd=str(tmp_path),
                       env=dict(ENV, **env), capture_output=True, text=True, timeout=60,
                       encoding="utf-8", errors="replace")   # [§164] Windows 기본 cp949 로 읽다 깨져 stdout=None
    assert r.returncode == 0, r.stderr[-500:]
    assert "그만둔 계좌" in r.stdout and "토큰" not in r.stdout


def test_real_trader_not_retired():
    src = open(os.path.join(OUTPUTS, "kiwoom_trader.py"), encoding="utf-8").read()
    assert 'if not REAL and _RT.is_retired("kiwoom")' in src, "본계좌 프로필은 그대로 돈다"


def test_trade_plan_and_usage_skip_retired():
    import trade_plan as TP
    assert [a[0] for a in TP.ACCOUNTS] == ["kiwoom_real"]
    assert TP.preview_text({"as_of": "x", "accounts": {"kiwoom": {"counts": {"a": 1}}, "kiwoom_real": {"counts": {"b": 1}}}})[1:] \
        and "안C" not in "".join(TP.preview_text({"as_of": "x", "accounts": {"kiwoom": {"counts": {"a": 1}}}}))


def test_warmup_and_probe_do_nothing(capsys):
    import pretrade_warmup as PW
    import preopen_probe as PP
    PW.main()
    PP.main()
    out = capsys.readouterr().out
    assert "예열·장전 탐침할 계좌 없음" in out and "장전 탐침 생략" in out


def test_watchdog_skips_retired(tmp_path, monkeypatch):
    from test_trader_logic import _wd_env
    import kill_switch as _ks
    monkeypatch.setattr(_ks, "status", lambda *a, **k: (False, {}, None))
    rej = ("09:00:05,buy,214370,케어젠,rsi_reversal,23,41250,3,False,,"
           "매수 거부: return_code=20 [2000](RC5006:모의투자 개인공매도이수전용 계좌입니다.)\n")
    w = _wd_env(tmp_path, monkeypatch, ["20261217", "20261218", "20261221"], {("kiwoom", "20261221"): [rej]})
    monkeypatch.setattr(w, "_RETIRED", {"kiwoom", "kis"})
    out = w.check_account_blocked(3)
    assert out[0][2] is True, "끝낸 키움 모의의 거부는 계좌 사고로 안 본다"
    monkeypatch.setattr(w, "IS_TRADING_DAY", True)
    monkeypatch.setattr(w, "_after", lambda hhmm: True)
    monkeypatch.setattr(w, "_real_active", lambda: False)
    keys = {k for k, *_ in w.check_trading() + w.check_snapshots()}
    assert not keys & {"trade_kis", "trade_kiwoom", "trade_kiwoom_pm", "trade_kis_pm", "snap_kis", "snap_kiwoom"}
    assert w.check_kis_account_expiry() == [] and w.check_idle_buying() == []


def test_watchdog_calendar_uses_real_logs(tmp_path, monkeypatch):
    """키움 모의 로그가 멈춰도 본계좌 로그로 거래일 달력이 이어진다."""
    import watchdog as w
    (tmp_path / "logs").mkdir()
    for n in ("kiwoom_20261217.log", "kiwoom_20261218.log", "real_kiwoom_20261218.log", "real_kiwoom_20261221.log",
              "real_kiwoom_20261222.log"):
        (tmp_path / "logs" / n).write_text("x", encoding="utf-8")
    monkeypatch.setattr(w, "_HERE", str(tmp_path))
    assert w._recent_trading_dates(3) == ["20261218", "20261221", "20261222"]


def test_dashboard_mock_tab_gone_archive_kept():
    sys.argv = [sys.argv[0]]
    import integrated_dashboard_server as srv
    h = srv.HTML
    assert "showTab('mock')" not in h and 'id="tab-mock"' not in h
    assert 'id="mock-archive"' in h and 'id="mock-orders"' in h and 'id="kis-orders"' in h and 'id="mock-stratperf"' in h
    assert h.index('id="tab-strength"') < h.index('id="mock-archive"') < h.index('id="tab-cutmon"'), "강도매매 탭 안"
    for t in ("kiwoom_buy", "kiwoom_sell", "kis_daily", "kis_stopcheck", "kiwoom_status", "kis_status"):
        assert f"runTask('{t}'" not in h
    assert "runTask('live_signal'" in h and "runTask('virtual_signal'" in h, "[§157] 신호 버튼 = 본계좌 신호 · 가상매매 신호·재계산"
    assert "runTask('kis_signal'" not in h
    c = srv.app.test_client()
    r = c.post("/api/run/kiwoom_buy", headers={"X-Dashboard-Action": "1"}, environ_base={"REMOTE_ADDR": "127.0.0.1"})
    assert r.status_code == 410
    assert dict(srv._PERF_PLACES)["kiwoom"].endswith("(종료)")


def test_ps1_unregisters_mock_tasks():
    ps = open(os.path.join(OUTPUTS, "register_tasks.ps1"), encoding="utf-8").read()
    blk = ps[ps.index("Removing retired mock-account tasks"):]
    for t in ("KisTraderAM", "KisTraderPM", "KisBalance", "KisStopCheck", "KiwoomTraderAM", "KiwoomTraderPM", "PretradeWarmup"):
        assert f'"{t}"' in blk
    assert "KisSignal" not in blk and "LiveSignal" not in blk, "신호 작업은 남긴다(강도·AI 가상매매가 그 안에서 돈다)"
