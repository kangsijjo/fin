# -*- coding: utf-8 -*-
"""[§108 2026-12-08] 본계좌 '최대 보유 종목 수'(사용자가 1~10) · 저녁에도 남던 설정 잠금 표시 새로 고침."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
OUTPUTS = os.path.dirname(HERE)
sys.path.insert(0, OUTPUTS)


def _row(e, n):
    return {"engine": e, "slots": n, "exempt": False, "stop": None, "take": None, "holding": 15}


def _cfg(real_rows, mode="slots", max_hold=None):
    import live_config as LC
    c = LC.default_config()
    c["accounts"]["kiwoom_real"] = {"min_strength": 5.0, "strength_version": "v2", "slot_mode": mode,
                                    "strategies": real_rows, "daily_loss_limit": None, "loss_action": "halt"}
    if max_hold is not None:
        c["accounts"]["kiwoom_real"]["max_hold"] = max_hold
    return c


def test_validate_max_hold():
    import live_config as LC
    assert LC.validate(_cfg([_row("gc_for3d", 3), _row("rsi_vol", 2)], max_hold=5)) == [], "칸 합 5 = 최대 5"
    assert LC.validate(_cfg([_row("gc_for3d", 2)], max_hold=4)) == [], "칸 합이 최대보다 작아도 됨"
    assert LC.validate(_cfg([_row("gc_for3d", 3), _row("rsi_vol", 2)])) == [], "비우면 기본(칸 합 ≤ 10)"
    errs = " ".join(LC.validate(_cfg([_row("gc_for3d", 3), _row("rsi_vol", 2)], max_hold=3)))
    assert "최대 보유 종목 수(3) 이하" in errs, "칸 합이 최대 보유보다 크면 거부"
    assert "1~10" in " ".join(LC.validate(_cfg([_row("gc_for3d", 1)], mode="pool", max_hold=11)))
    assert "1~10" in " ".join(LC.validate(_cfg([_row("gc_for3d", 1)], mode="pool", max_hold=0)))
    assert LC.validate(_cfg([_row("gc_for3d", 1)], mode="pool", max_hold=2)) == [], "칸 없음 + 최대 2종목"


def test_mock_still_needs_10():
    import live_config as LC
    c = LC.default_config()
    c["accounts"]["kiwoom"]["strategies"] = [_row("gc_for3d", 3), _row("rsi_vol", 2)]
    assert any("슬롯 합이 5 — 10" in e for e in LC.validate(c)), "모의계좌는 그대로 합 10"


def test_account_view_and_diff_and_save(tmp_path, monkeypatch):
    import live_config as LC
    monkeypatch.setenv("LIVE_CONFIG_PATH", str(tmp_path / "live_config.json"))
    assert LC.max_hold_of({"slot_mode": "pool", "strategies": [_row("a", 1)]}) == 10, "예전 저장(값 없음) 칸 없음 = 10"
    assert LC.max_hold_of({"slot_mode": "slots", "strategies": [_row("a", 3), _row("b", 2)]}) == 5, "예전 저장 전략별 칸 = 칸 합"
    old = _cfg([_row("gc_for3d", 1)], mode="pool")
    new = _cfg([_row("gc_for3d", 1)], mode="pool", max_hold=2)
    assert any("최대 보유 종목 수 10 → 2" in x for x in LC.diff(old, new))
    LC.save(new, note="t")
    assert LC.load()["accounts"]["kiwoom_real"]["max_hold"] == 2, "저장됨"
    assert LC.account("kiwoom_real")["max_hold"] == 2 and LC.account("kiwoom")["max_hold"] == LC.SLOTS_TOTAL


def test_trader_uses_max_hold():
    src = open(os.path.join(OUTPUTS, "kiwoom_trader.py"), encoding="utf-8").read()
    assert 'MAX_CONCURRENT = int(_ACC.get("max_hold") or MAX_CONCURRENT)' in src
    assert "total_avail = min(total_avail, max(0, MAX_CONCURRENT - len(held)))" in src, "전략별 칸이어도 최대 보유 수 상한"


def test_dashboard_field_and_lock_refresh():
    import integrated_dashboard_server as D
    src = open(os.path.join(OUTPUTS, "integrated_dashboard_server.py"), encoding="utf-8").read()
    assert "onchange=\"lcSetAcc('${a}','max_hold',this.value)\"" in src and "k==='max_hold'" in src
    assert "칸 없음(최대 보유 수까지)" in src and "전략 칸 합 ${tot} / 최대 ${mhN}" in src
    new = D._lc_from_request({"accounts": {"kiwoom": {"strategies": []}, "kis": {"strategies": []},
                                           "kiwoom_real": {"strategies": [], "max_hold": "4"}}})
    assert new["accounts"]["kiwoom_real"]["max_hold"] == 4
    new = D._lc_from_request({"accounts": {"kiwoom_real": {"strategies": [], "max_hold": ""}}})
    assert new["accounts"]["kiwoom_real"]["max_hold"] is None, "비우면 기본"
    assert "async function lcLockRefresh()" in src and "setInterval(()=>{ if(document.visibilityState==='visible') lcLockRefresh(); }, 60_000);" in src
    assert "(id==='real'||id==='mock') && typeof lcLockRefresh==='function'" in src
