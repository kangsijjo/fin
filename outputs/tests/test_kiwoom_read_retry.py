# -*- coding: utf-8 -*-
"""[2026-12-08] 키움 조회(잔고·예수금) 429/502 재시도 — 본계좌 09:00 잔고 조회 429 로 매수가 5분 밀리던 것."""
import os
import sys

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)


@pytest.fixture
def kt(monkeypatch):
    import kiwoom_trader as KT
    monkeypatch.setattr(KT.time, "sleep", lambda s: None)
    return KT


def test_read_retry_recovers_from_rate_limit(kt):
    calls = []

    def fn():
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError("API Error (HTTP 429): Unknown error")
        return {"ok": 1}
    assert kt._read_with_retry(fn, "잔고 조회") == {"ok": 1} and len(calls) == 3


def test_read_retry_gives_up_and_never_retries_other_errors(kt):
    calls = []

    def bad():
        calls.append(1)
        raise RuntimeError("API Error (HTTP 502): Bad Gateway")
    with pytest.raises(RuntimeError):
        kt._read_with_retry(bad, "잔고 조회", retries=2)
    assert len(calls) == 3
    calls.clear()

    def other():
        calls.append(1)
        raise ValueError("return_code=1 잘못된 계좌")
    with pytest.raises(ValueError):
        kt._read_with_retry(other, "잔고 조회")
    assert len(calls) == 1, "429·게이트웨이 순단이 아니면 바로 올림(재시도로 덮지 않음)"


def test_balance_and_deposit_use_read_retry():
    src = open(os.path.join(HERE, "kiwoom_trader.py"), encoding="utf-8").read()
    assert '"잔고 조회")' in src and src.count('"예수금 조회")') >= 2
