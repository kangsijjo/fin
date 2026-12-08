# -*- coding: utf-8 -*-
"""[§108 2026-12-08] 본계좌 칸 합 = 최대 보유 종목 수(1~10) · 저녁에도 남던 설정 잠금 표시 새로 고침."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
OUTPUTS = os.path.dirname(HERE)
sys.path.insert(0, OUTPUTS)


def _row(e, n):
    return {"engine": e, "slots": n, "exempt": False, "stop": None, "take": None, "holding": 15}


def _cfg(real_rows, mode="slots"):
    import live_config as LC
    c = LC.default_config()
    c["accounts"]["kiwoom_real"] = {"min_strength": 5.0, "strength_version": "v2", "slot_mode": mode,
                                    "strategies": real_rows, "daily_loss_limit": None, "loss_action": "halt"}
    return c


def test_real_slot_sum_1_to_10():
    import live_config as LC
    assert LC.validate(_cfg([_row("gc_for3d", 3), _row("rsi_vol", 2)])) == [], "본계좌 5칸(최대 5종목) 허용"
    assert LC.validate(_cfg([_row("gc_for3d", 2)])) == [], "2칸도 허용"
    assert LC.validate(_cfg([_row("gc_for3d", 10)])) == []
    assert any("1~10" in e for e in LC.validate(_cfg([_row("gc_for3d", 6), _row("rsi_vol", 5)]))), "11칸은 거부"
    assert LC.validate(_cfg([_row("gc_for3d", 1)], mode="pool")) == [], "칸 없음은 전과 같음(전체 10)"


def test_mock_still_needs_10():
    import live_config as LC
    c = LC.default_config()
    c["accounts"]["kiwoom"]["strategies"] = [_row("gc_for3d", 3), _row("rsi_vol", 2)]
    assert any("슬롯 합이 5 — 10" in e for e in LC.validate(c)), "모의계좌는 그대로 합 10"


def test_trader_real_max_concurrent_follows_slots():
    src = open(os.path.join(OUTPUTS, "kiwoom_trader.py"), encoding="utf-8").read()
    i = src.index('SLOT_MODE = _ACC.get("slot_mode", "slots")')
    assert 'if REAL and SLOT_MODE == "slots":' in src[i:i + 300]
    assert "MAX_CONCURRENT = max(1, sum(STRATEGY_MAX_SLOTS.values()))" in src[i:i + 400]


def test_dashboard_lock_refresh_and_label():
    src = open(os.path.join(OUTPUTS, "integrated_dashboard_server.py"), encoding="utf-8").read()
    assert "async function lcLockRefresh()" in src and "setInterval(()=>{ if(document.visibilityState==='visible') lcLockRefresh(); }, 60_000);" in src
    assert "(id==='real'||id==='mock') && typeof lcLockRefresh==='function'" in src
    assert "슬롯 합 ${tot} = 최대 ${tot}종목 (1~${L.slots_total})" in src
