"""[§177] 본계좌 예고 주문 안전 점검 — 직접 보유 매도·수량·중복·칸·최대 보유·금액·상한, 예고 파일·텔레그램 표시."""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from test_real_account import FakeApi, _item, real_kt  # noqa: E402,F401
from test_trade_plan import TODAY, _real_signals, keep_notifier  # noqa: E402,F401

import kiwoom_trader as K  # noqa: E402

POS = {"111111": {"qty": 10}, "222222": {"qty": 5}, "333333": {"qty": 7}}
LED = {"111111": {"strategy": "a", "qty": "10"}, "222222": {"strategy": "b", "qty": "3"}}


def _chk(buys=(), sells=(), slots=None, max_hold=10, dep=1_000_000, caps=None, mode="slots"):
    return K.preflight_check(list(buys), list(sells), POS, LED, slots or {"a": 2, "b": 2}, max_hold, dep, caps, mode)


def test_clean_plan_passes():
    assert _chk(buys=[{"code": "444444", "name": "x", "strategy": "a", "qty": 10, "price": 1000, "amount": 10_000}],
                sells=[{"code": "111111", "name": "y", "qty": 10}, {"code": "222222", "name": "z", "qty": 3}]) == []


def test_sell_rules():
    p = _chk(sells=[{"code": "333333", "name": "직접", "qty": 7}])
    assert any("직접 보유" in x for x in p)
    p = _chk(sells=[{"code": "222222", "name": "섞임", "qty": 5}])
    assert any("프로그램 몫 3주" in x for x in p), "사용자가 더 산 몫까지 팔면 안 됨"
    p = _chk(sells=[{"code": "111111", "qty": 0}])
    assert any("수량 0" in x for x in p)
    p = _chk(sells=[{"code": "111111", "qty": 5}, {"code": "111111", "qty": 5}])
    assert any("두 번" in x for x in p)


def test_buy_rules():
    b = lambda c, k="a", q=10, px=1000, amt=None: {"code": c, "name": c, "strategy": k, "qty": q, "price": px,  # noqa: E731
                                                   "amount": q * px if amt is None else amt}
    assert any("이미 보유" in x for x in _chk(buys=[b("333333")]))
    assert any("매도도 예정" in x for x in _chk(buys=[b("444444")], sells=[{"code": "444444", "qty": 1}]))
    assert any("수량×가격" in x for x in _chk(buys=[b("444444", amt=50_000)]))
    assert any("a 칸 초과" in x for x in _chk(buys=[b("444444"), b("555555")]))       # a: 보유 1 + 2 > 2
    assert any("쓰지 않는 전략" in x for x in _chk(buys=[b("444444", "zz")]))
    assert any("최대 보유 수" in x for x in _chk(buys=[b("444444")], max_hold=2))
    assert any("주문가능" in x for x in _chk(buys=[b("444444", q=2000)]))
    assert any("금액 상한" in x for x in _chk(buys=[b("444444")], caps={"a": 5_000}))
    assert not any("칸 초과" in x for x in _chk(buys=[b("444444"), b("555555")], mode="pool")), "칸 없음 방식은 전략 칸 안 봄"


def test_plan_file_and_telegram_carry_preflight(real_kt, keep_notifier):
    kt, RA, tmp = real_kt
    kt.MODE, kt.DRY = "live", False
    _real_signals(tmp, [("111111", "high_500d_filt", 10_000)], TODAY)
    api = FakeApi(deposit=3_000_000, quotes={"111111": (10_000, 13_000)})
    kt._API_BUNDLE = api
    assert kt._run_plan("plan-next") == 0 and api.orders == []
    p = json.load(open(tmp / "db" / "kiwoom_real" / "plan_next.json", encoding="utf-8"))
    assert p["preflight"]["ok"] is True and p["preflight"]["problems"] == []
    import trade_plan as TP
    assert "🛡 주문 점검 통과" in TP.account_block(dict(p, _label="본계좌"), "evening")
    bad = dict(p, _label="본계좌", preflight={"ok": False, "problems": ["매도 X — 프로그램이 산 종목이 아님(직접 보유)"]})
    t = TP.account_block(bad, "evening")
    assert "🛑 주문 점검 실패 1건" in t and "직접 보유" in t and "🛡" not in t
