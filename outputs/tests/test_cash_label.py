"""[§153] 본계좌 기록의 '예수금' 이름 바로잡기 — 쓰는 값은 100% 종목 주문가능금액(정산 전 매도 대금 포함, 미수 없음)."""
import inspect

import kiwoom_trader as KT


def test_label_by_profile():
    assert KT.CASH_LBL == ("주문가능(100% 현금)" if KT.REAL else "예수금")
    src = inspect.getsource(KT)
    assert 'CASH_LBL = "주문가능(100% 현금)" if REAL else "예수금"' in src
    for frag in ("({CASH_LBL} {dep:,} + 보유평가", "건  {CASH_LBL} {dep:,}원", "잔고 재확인 OK — {CASH_LBL}", "잔고 재확인: {CASH_LBL}"):
        assert frag in src, frag
    assert "예수금 {dep:,}" not in src and "예수금 {_dep2:,}" not in src


def test_real_budget_still_100pct_orderable():
    """방식은 그대로 — 100% 종목 주문가능금액(ord_alow_amt 는 미수 가능이라 안 씀)."""
    r = {"return_code": 0, "100stk_ord_alow_amt": "000000002554971", "ord_alow_amt": "000000006387000",
         "entr": "000000000895280", "ch_uncla": "0"}
    assert KT._real_orderable(r) == 2554971 and KT._REAL_CASH["basis"] == "100% 종목 주문가능금액"
