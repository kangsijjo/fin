# -*- coding: utf-8 -*-
"""[2026-12-10] 주문 한 건의 '가격' 거부(상/하한가)는 계좌 사고가 아니다 · KIS 탐침 취소는 5xx 에 재시도한다.

실사고: 12-07 키움 모의 레인보우로보틱스 익절지정가가 RC4027 '모의투자 상/하한가 오류'로 거부된 1건이
'최근 3거래일 주문 1건 전부 실패'로 집계돼 12-09 18:50 정지 스위치가 걸렸다 → 12-10 모의·본계좌 오전 매수 누락.
같은 날 08:50 KIS 탐침 취소가 서버 500 한 번에 실패해 000660 −29% 주문이 살아남았다."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from test_trader_logic import _wd_env  # noqa: E402


def test_price_band_reject_is_not_account_blocked(tmp_path, monkeypatch):
    import kill_switch as _ks
    monkeypatch.setattr(_ks, "status", lambda *a, **k: (False, {}, None))
    rej = ("09:00:08,tp_sell,277810,레인보우로보틱스,,1,743000,00,False,,"
           "익절지정가 거부: return_code=20 [2000](RC4027:모의투자 상/하한가 오류입니다.)\n")
    w = _wd_env(tmp_path, monkeypatch, ["20261207", "20261208", "20261209"], {("kiwoom", "20261207"): [rej]})
    out = w.check_account_blocked(3)
    assert out[0][2] is True, f"상/하한가 거부 1건을 계좌 사고로 오판: {out[0][3]}"


def test_real_account_rejection_still_caught(tmp_path, monkeypatch):
    """가격 거부를 빼도 진짜 계좌 거부(처음 보는 문구)는 그대로 잡는다."""
    import kill_switch as _ks
    monkeypatch.setattr(_ks, "status", lambda *a, **k: (False, {}, None))
    rows = ["09:00:08,tp_sell,277810,레인보우로보틱스,,1,743000,00,False,,"
            "거부 (RC4027:모의투자 상/하한가 오류입니다.)\n",
            "09:00:05,buy,214370,케어젠,rsi_reversal,23,41250,3,False,,"
            "매수 거부: return_code=20 [2000](RC5006:모의투자 개인공매도이수전용 계좌입니다.)\n"]
    w = _wd_env(tmp_path, monkeypatch, ["20261207", "20261208", "20261209"], {("kiwoom", "20261209"): rows})
    out = w.check_account_blocked(3)
    assert out[0][2] is False and "케어젠" in out[0][3] and "레인보우" not in out[0][3]


class _Resp:
    def __init__(self, code, data=None):
        self.status_code, self._d = code, data or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(f"{self.status_code} Server Error")

    def json(self):
        return self._d


def _kis_env(monkeypatch, seq):
    import preopen_probe as pp
    import requests
    import kis_trader as kx
    calls = []

    class C:
        def _hashkey(self, b):
            return "h"

        def _hdrs(self, tr, hk):
            return {}

    monkeypatch.setattr(kx, "KISMockClient", C)
    monkeypatch.setattr(pp.time, "sleep", lambda s: None)
    monkeypatch.setattr(pp, "_alert_cancel_fail", lambda *a: calls.append("alert"))

    def post(*a, **k):
        calls.append("post")
        return seq.pop(0)
    monkeypatch.setattr(requests, "post", post)
    pp._LAST_KIS_ORDER.update({"odno": "0000001456", "orgno": "00950"})
    return pp, calls


def test_kis_cancel_retries_on_500(monkeypatch):
    pp, calls = _kis_env(monkeypatch, [_Resp(500), _Resp(200, {"rt_cd": "0"})])
    assert pp._cancel_kis("접수됨", "000660") == "취소됨(0000001456)"
    assert calls == ["post", "post"], "500 한 번이면 다시 시도해 취소"


def test_kis_cancel_gives_up_after_3_and_alerts(monkeypatch):
    pp, calls = _kis_env(monkeypatch, [_Resp(500), _Resp(502), _Resp(500)])
    assert pp._cancel_kis("접수됨", "000660").startswith("취소실패")
    assert calls == ["post", "post", "post", "alert"]


def test_kis_cancel_no_retry_on_business_reject(monkeypatch):
    pp, calls = _kis_env(monkeypatch, [_Resp(200, {"rt_cd": "1", "msg1": "취소 가능 수량 없음"})])
    assert pp._cancel_kis("접수됨", "000660").startswith("취소실패")
    assert calls == ["post", "alert"], "거부 응답은 재시도하지 않음"
