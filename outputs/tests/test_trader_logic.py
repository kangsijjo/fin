"""
트레이더 핵심 로직 단위테스트 — 2026-07-02~05 세션에서 실버그를 잡았던 임시 테스트의 영구화.

배경: 기존 test_feature_contract 는 '데이터 계약'만 커버 — 만기청산 날짜비교·매수 상한·
익절 헬퍼 같은 트레이더 로직 버그는 전부 그 밖이었고, 아래 테스트들의 임시판이 잡았다.
(잡은 버그: _glob 미정의 조용한 실패, 익절 전략 오배정, 매도 price=0, tp 체결 중복기록)

전부 임시 디렉토리/합성 데이터 사용 — 실주문·실파일 무접촉, 네트워크 불필요.
실행: cd C:/fin/outputs ; python -m pytest tests -q
"""
import os
import sys
from datetime import datetime

import pandas as pd
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
OUTPUTS = os.path.dirname(HERE)
sys.path.insert(0, OUTPUTS)


# ─────────────────────────────────────────────────────────────────────────────
# 호가단위(_tick_floor) — 익절 지정가 유효가격
# ─────────────────────────────────────────────────────────────────────────────

def test_tick_floor_krx_bands():
    import kiwoom_trader as kt
    cases = [  # (원시가, 기대 tick, 기대 결과)
        (1999,          1, 1999),
        (2481 * 1.2,    5, 2975),
        (7450 * 1.2,   10, 8940),
        (32400 * 1.5,  50, 48600),
        (52600 * 1.5, 100, 78900),
        (250000 * 1.2, 500, 300000),
    ]
    for raw, tick, want in cases:
        got = kt._tick_floor(raw)
        assert got == want and got % tick == 0, (raw, got, want)


# ─────────────────────────────────────────────────────────────────────────────
# 익절 지정가 헬퍼 3종 — 임시 ORDERS_DIR 로 격리
#   (실제로 _glob 미정의 조용한 실패·전략 오배정을 잡아낸 테스트)
# ─────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def kt_tmp_orders(tmp_path, monkeypatch):
    import kiwoom_trader as kt
    monkeypatch.setattr(kt, "ORDERS_DIR", str(tmp_path))
    today = datetime.today().strftime("%Y%m%d")
    pd.DataFrame([
        {"time": "09:03", "side": "buy", "code": "105330", "name": "KNW",
         "strategy": "rsi_vol", "qty": 247, "price": 6888,
         "order_type": "3", "ok": True, "order_no": "B1", "msg": ""},
        {"time": "09:03", "side": "tp_sell", "code": "105330", "name": "KNW",
         "strategy": "rsi_vol", "qty": 247, "price": 8260,
         "order_type": "0", "ok": True, "order_no": "T1", "msg": "target+20%"},
        {"time": "09:04", "side": "tp_sell", "code": "091590", "name": "NHT",
         "strategy": "high_52w_filt", "qty": 160, "price": 10840,
         "order_type": "0", "ok": False, "order_no": "", "msg": "err"},
    ]).to_csv(tmp_path / f"orders_{today}.csv", index=False, encoding="utf-8-sig")
    return kt, tmp_path, today


def test_today_tp_orders_filters_ok(kt_tmp_orders):
    kt, _, _ = kt_tmp_orders
    assert kt._today_tp_orders() == {"105330": "T1"}   # ok=False 는 제외


def test_held_strategy_map_uses_buy_time_strategy(kt_tmp_orders):
    """익절 목표%는 '매수 당시' 전략으로 — 최신 신호 기준이면 오배정(+20%↔+50%)."""
    kt, _, _ = kt_tmp_orders
    assert kt._held_strategy_map().get("105330") == "rsi_vol"


def test_reconcile_tp_fill_synthetic_sell_and_idempotent(kt_tmp_orders):
    """발주됐는데 미보유 = 체결 → 합성 sell 1회만 기록(재실행 멱등)."""
    kt, tmp_path, today = kt_tmp_orders
    kt._reconcile_tp_fills(pos={})                     # 105330 미보유 → 체결 처리
    assert "105330" in kt.today_ordered_codes("sell")
    df = pd.read_csv(tmp_path / f"orders_{today}.csv", dtype=str)
    row = df[(df["side"] == "sell") & (df["code"] == "105330")]
    assert len(row) == 1
    assert row.iloc[0]["price"] == "8260"
    assert "profit_target" in row.iloc[0]["msg"]
    kt._reconcile_tp_fills(pos={})                     # 멱등 — 중복 기록 없음
    df2 = pd.read_csv(tmp_path / f"orders_{today}.csv", dtype=str)
    assert len(df2[(df2["side"] == "sell") & (df2["code"] == "105330")]) == 1


def test_reconcile_tp_holding_not_filled(kt_tmp_orders):
    """아직 보유 중이면 체결 아님(합성 sell 금지). ok=False 발주도 체결 처리 금지."""
    kt, tmp_path, today = kt_tmp_orders
    kt._reconcile_tp_fills(pos={"105330": {"qty": 247, "name": "KNW"}})
    df = pd.read_csv(tmp_path / f"orders_{today}.csv", dtype=str)
    assert not len(df[df["side"] == "sell"])


# ─────────────────────────────────────────────────────────────────────────────
# 대시보드 실현손익 FIFO(_attach_realized_pnl) — 매도 price=0 종가보정 포함
# ─────────────────────────────────────────────────────────────────────────────

def _srv():
    sys.argv = [sys.argv[0]]   # 서버 모듈이 sys.argv[1] 을 PORT 로 파싱 → 차단
    import integrated_dashboard_server as srv
    return srv


# ─────────────────────────────────────────────────────────────────────────────
# 매수 후보 배정순서 — 강도(score_ic) 내림차순, 무기록은 tv순 폴백 (2026-07-06 역선택 수정)
# ─────────────────────────────────────────────────────────────────────────────

def test_order_candidates_strength_first_tv_fallback():
    import kiwoom_trader as kt
    sigs = [
        {"code": "000001", "strategy": "rsi_vol"},   # 강도 5.0
        {"code": "000002", "strategy": "rsi_vol"},   # 강도 없음, tv 최고
        {"code": "000003", "strategy": "rsi_vol"},   # 강도 6.5 (최강)
    ]
    strength = {("000001", "rsi_vol"): 5.0, ("000003", "rsi_vol"): 6.5}
    tv = {"000001": 1e9, "000002": 9e9, "000003": 2e9}
    out = [s["code"] for s in kt._order_candidates(sigs, strength, tv, "rsi_vol")]
    assert out == ["000003", "000001", "000002"], out   # 강도순 → 무기록은 맨 뒤

    # 강도 기록이 아예 없으면 기존 tv 내림차순으로 완전 폴백
    out2 = [s["code"] for s in kt._order_candidates(sigs, {}, tv, "rsi_vol")]
    assert out2 == ["000002", "000003", "000001"], out2


# ─────────────────────────────────────────────────────────────────────────────
# 키움 진입가 원장 — 저장/로드/삭제/자가치유 (2026-07-06 신설)
# ─────────────────────────────────────────────────────────────────────────────

def test_kiwoom_ledger_roundtrip_and_heal(tmp_path, monkeypatch):
    import kiwoom_trader as kt
    monkeypatch.setattr(kt, "ORDERS_DIR", str(tmp_path))
    monkeypatch.setattr(kt, "KIWOOM_POSITIONS_CSV", str(tmp_path / "kiwoom_positions.csv"))
    monkeypatch.setattr(kt, "SIGNALS_CSV", str(tmp_path / "paper_signals.csv"))  # 실파일 미접촉

    kt.save_kiwoom_position("105330", 6888, "rsi_vol", "20260702", 7)
    led = kt.load_kiwoom_positions()
    assert led["105330"]["entry_px"] == 6888 and led["105330"]["strategy"] == "rsi_vol"

    kt.remove_kiwoom_position("105330")
    assert kt.load_kiwoom_positions() == {}

    # 자가치유: 브로커 보유(매입평균 7,000)가 원장에 없으면 주문로그 전략으로 등록
    pd.DataFrame([{"time": "09:03", "side": "buy", "code": "091590", "name": "NHT",
                   "strategy": "high_52w_filt", "qty": 160, "price": 7230,
                   "order_type": "3", "ok": True, "order_no": "B9", "msg": ""}]) \
        .to_csv(tmp_path / "orders_20260706.csv", index=False, encoding="utf-8-sig")
    kt.ensure_kiwoom_ledger({"091590": {"qty": 160, "name": "NHT", "avg_price": 7000}})
    led = kt.load_kiwoom_positions()
    assert led["091590"]["entry_px"] == 7000          # 브로커 매입평균 우선
    assert led["091590"]["strategy"] == "high_52w_filt"
    assert led["091590"]["holding_days"] == 20        # 전략별 보유일(_HEAL_HOLDING)


# ─────────────────────────────────────────────────────────────────────────────
# 원장 좀비행 방지 3종 (2026-07-10: 부활 금지 / prune / float 승격 차단)
# ─────────────────────────────────────────────────────────────────────────────

def test_ensure_no_resurrect_sold_today_and_prune(tmp_path, monkeypatch):
    """15:21 매도(미체결) 직후 status: ① 오늘 판 코드는 재등록 금지
    ② 원장에만 남은 좀비 행은 prune ③ 오늘 매수분은 잔고 미반영이어도 보존."""
    from datetime import datetime as _dt
    import kiwoom_trader as kt
    monkeypatch.setattr(kt, "ORDERS_DIR", str(tmp_path))
    monkeypatch.setattr(kt, "KIWOOM_POSITIONS_CSV", str(tmp_path / "kiwoom_positions.csv"))
    monkeypatch.setattr(kt, "SIGNALS_CSV", str(tmp_path / "paper_signals.csv"))

    today = _dt.today().strftime("%Y%m%d")
    # 오늘 주문로그: 111111 매도(만기), 222222 매수
    pd.DataFrame([
        {"time": "15:21", "side": "sell", "code": "111111", "name": "A",
         "strategy": "rsi_vol", "qty": 10, "price": 1000, "order_type": "3",
         "ok": True, "order_no": "S1", "msg": ""},
        {"time": "09:03", "side": "buy", "code": "222222", "name": "B",
         "strategy": "rsi_reversal", "qty": 5, "price": 2000, "order_type": "3",
         "ok": True, "order_no": "B2", "msg": ""},
    ]).to_csv(tmp_path / f"orders_{today}.csv", index=False, encoding="utf-8-sig")

    # 원장: 222222(오늘 매수, 잔고 미반영) + 333333(좀비 — 브로커 미보유)
    kt.save_kiwoom_position("222222", 2000, "rsi_reversal", "20260707", 5)
    kt.save_kiwoom_position("333333", 500, "rsi_vol", "20260601", 7)

    # 브로커 잔고: 111111(방금 매도주문, 15:30 체결 전이라 아직 보임) + 444444(정상 보유)
    kt.ensure_kiwoom_ledger({
        "111111": {"qty": 10, "name": "A", "avg_price": 990},
        "444444": {"qty": 3, "name": "C", "avg_price": 3000},
    })
    led = kt.load_kiwoom_positions()
    assert "111111" not in led          # ① 오늘 매도분 부활 금지 (105330 실사례)
    assert "333333" not in led          # ② 좀비 행 prune
    assert "222222" in led              # ③ 오늘 매수분은 잔고 미반영이어도 보존
    assert "444444" in led              # 정상 보유는 자가치유 등록


def test_ensure_heal_backtracks_signal_date_and_holding(tmp_path, monkeypatch):
    """치유 시 signal_date 를 신호CSV에서 역추적(매수일이 아니라), holding 은 전략별."""
    from datetime import datetime as _dt
    import kiwoom_trader as kt
    monkeypatch.setattr(kt, "ORDERS_DIR", str(tmp_path))
    monkeypatch.setattr(kt, "KIWOOM_POSITIONS_CSV", str(tmp_path / "kiwoom_positions.csv"))
    monkeypatch.setattr(kt, "SIGNALS_CSV", str(tmp_path / "paper_signals.csv"))

    pd.DataFrame([
        {"signal_date": "20260701", "code": "555555", "strategy": "rsi_vol", "holding_days": 7},
        {"signal_date": "20260620", "code": "555555", "strategy": "rsi_vol", "holding_days": 7},
    ]).to_csv(tmp_path / "paper_signals.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame([{"time": "09:03", "side": "buy", "code": "555555", "name": "D",
                   "strategy": "rsi_vol", "qty": 10, "price": 5000, "order_type": "3",
                   "ok": True, "order_no": "B5", "msg": ""}]) \
        .to_csv(tmp_path / "orders_20260702.csv", index=False, encoding="utf-8-sig")

    kt.ensure_kiwoom_ledger({"555555": {"qty": 10, "name": "D", "avg_price": 5100}})
    led = kt.load_kiwoom_positions()
    assert led["555555"]["signal_date"] == "20260701"   # 매수일(0702) 직전 신호일 역추적
    assert led["555555"]["holding_days"] == 7            # rsi_vol 전략별 보유일


def test_ledger_loader_survives_empty_signal_date(tmp_path, monkeypatch):
    """한 행의 signal_date 가 비어도 다른 행이 'YYYYMMDD.0' 으로 오염되지 않는다
    (pandas float 승격 → 원장 만기판정 전체 무력화 방지)."""
    import kiwoom_trader as kt
    p = tmp_path / "kiwoom_positions.csv"
    monkeypatch.setattr(kt, "KIWOOM_POSITIONS_CSV", str(p))
    p.write_text("code,entry_px,strategy,signal_date,holding_days\n"
                 "067290,3000.0,high_52w_filt,20260623,20\n"
                 "999999,1000.0,rsi_vol,,7\n", encoding="utf-8-sig")
    led = kt.load_kiwoom_positions()
    assert led["067290"]["signal_date"] == "20260623"   # '.0' 오염 없음
    assert led["999999"]["signal_date"] == ""
    assert led["067290"]["holding_days"] == 20 and led["999999"]["holding_days"] == 7


# ─────────────────────────────────────────────────────────────────────────────
# 만기 판정 — 원장 우선 (2026-07-07: 옛 신호 만기가 최근 매수분을 조기청산하던
# CJ ENM 사례의 일반형 수정. 원장에 없는 코드만 신호CSV 폴백)
# ─────────────────────────────────────────────────────────────────────────────

def _synth_macro_df(codes, dates):
    rows = [{"code": c, "date": d} for c in codes for d in dates]
    return pd.DataFrame(rows)


def test_expiry_due_helper():
    import kiwoom_trader as kt
    ds = ["20260102", "20260103", "20260106", "20260107", "20260108"]
    today = "20260108"
    # 신호 20260102, 보유 3일 → 진입 0103, 청산 0107(진입일 포함 3영업일째) ≤ today
    assert kt._expiry_due(ds, "20260102", 3, today) is True
    # 신호 20260106, 보유 3일 → 청산 인덱스가 달력 밖 → 미도래
    assert kt._expiry_due(ds, "20260106", 3, today) is False
    # 달력에 없는 신호일 → 판정 불가(None)
    assert kt._expiry_due(ds, "20251231", 3, today) is None
    assert kt._expiry_due(None, "20260102", 3, today) is None


def test_codes_due_ledger_priority_over_stale_signal(tmp_path, monkeypatch):
    """원장(최근 매수)이 있으면 같은 코드의 '만기 지난 옛 신호'가 due 를 오염시키지 않는다."""
    import kiwoom_trader as kt
    import strategies.daily_loader as dl

    dates = ["20260102", "20260103", "20260106", "20260107", "20260108",
             "20260109", "20260112", "20260113"]
    # sys.modules 고정 — 트레이더는 함수 내 `from strategies.daily_loader import ...` 로
    # 호출 시점에 sys.modules 를 조회한다. 앞선 테스트가 이 엔트리를 교체해 두면 아래
    # setattr 패치가 무력화됨(2026-07-17 11:02 preflight 순서-의존 실패 실사례). 고정으로 방탄.
    monkeypatch.setitem(sys.modules, "strategies.daily_loader", dl)
    monkeypatch.setattr(dl, "load_macro_daily",
                        lambda *a, **k: _synth_macro_df(["000030", "000040", "000050"], dates))
    monkeypatch.setattr(kt, "SIGNALS_CSV", str(tmp_path / "paper_signals.csv"))
    monkeypatch.setattr(kt, "KIWOOM_POSITIONS_CSV", str(tmp_path / "kiwoom_positions.csv"))
    monkeypatch.setattr(kt, "ORDERS_DIR", str(tmp_path))

    # 신호CSV: 세 코드 모두 '만기 한참 지난' 옛 신호 보유
    pd.DataFrame([
        {"signal_date": "20260102", "code": "000030", "strategy": "rsi_vol", "holding_days": 2},
        {"signal_date": "20260102", "code": "000040", "strategy": "rsi_vol", "holding_days": 2},
        {"signal_date": "20260102", "code": "000050", "strategy": "rsi_vol", "holding_days": 2},
    ]).to_csv(tmp_path / "paper_signals.csv", index=False, encoding="utf-8-sig")

    # 원장: 000030 은 최근 재매수(만기 미도래) / 000050 은 만기 도달 / 000040 은 원장 없음
    kt.save_kiwoom_position("000030", 1000, "rsi_vol", "20260112", 5)   # 만기 미도래
    kt.save_kiwoom_position("000050", 1000, "rsi_vol", "20260102", 2)   # 만기 도달

    due = kt.codes_due_for_exit()
    assert "000030" not in due   # 원장 우선 — 옛 신호가 조기청산 못 시킴 (핵심)
    assert "000040" in due       # 원장 없음 → 신호CSV 폴백 (유실 대비 안전망)
    assert "000050" in due       # 원장 기준 만기 도달


def test_kis_codes_due_ledger_expiry_and_stop(tmp_path, monkeypatch):
    """KIS: 만기·stop 모두 원장 기준. stop_pct 는 원장 전략으로 선택."""
    os.environ.setdefault("KIS_MOCK_APP_KEY", "test")
    os.environ.setdefault("KIS_MOCK_APP_SECRET", "test")
    os.environ.setdefault("KIS_MOCK_ACCOUNT", "12345678-01")
    import kis_trader as kx
    import strategies.daily_loader as dl

    dates = ["20260102", "20260103", "20260106", "20260107", "20260108",
             "20260109", "20260112", "20260113"]
    monkeypatch.setitem(sys.modules, "strategies.daily_loader", dl)   # 오염 방탄(위 테스트와 동일 사유)
    monkeypatch.setattr(dl, "load_macro_daily",
                        lambda *a, **k: _synth_macro_df(["000060", "000070", "000080"], dates))
    monkeypatch.setattr(kx, "SIGNALS_CSV", str(tmp_path / "kis_paper_signals.csv"))
    monkeypatch.setattr(kx, "KIS_POSITIONS_CSV", str(tmp_path / "kis_positions.csv"))

    # 옛 신호(만기 지남)는 000060 에만 존재 — 원장이 최근 재매수라 due 오염 금지
    pd.DataFrame([
        {"signal_date": "20260102", "code": "000060",
         "strategy": "h52w_for3d_mkt", "holding_days": 2},
    ]).to_csv(tmp_path / "kis_paper_signals.csv", index=False, encoding="utf-8-sig")

    kx.save_kis_position("000060", 10000, "h52w_for3d_mkt", "20260112", 20)  # 만기 미도래
    kx.save_kis_position("000070", 10000, "gc_for3d", "20260112", 15)        # stop 후보

    # 000070: gc_for3d stop -26% → 종가 7,300(-27%) 이면 stop 발동
    due = kx.codes_due_for_exit({"000070": 7300.0, "000060": 10500.0})
    assert due.get("000070") == "stop"
    assert "000060" not in due   # 옛 신호 만기 오염 차단 + stop 미달(-0%대 아님, +5%)

    # 종가가 stop 위면 발동 안 함 (-26% 경계)
    due2 = kx.codes_due_for_exit({"000070": 7500.0})
    assert "000070" not in due2

    # reasons 필터(2026-07-17 트리거 분리): am=stop만 / pm=expire만
    kx.save_kis_position("000080", 10000, "gc_for3d", "20260102", 2)   # 만기 도과
    due_am = kx.codes_due_for_exit({"000070": 7300.0, "000080": 9000.0}, reasons=("stop",))
    assert due_am.get("000070") == "stop" and "000080" not in due_am   # am: 만기 무시
    due_pm = kx.codes_due_for_exit({"000070": 7300.0, "000080": 9000.0}, reasons=("expire",))
    assert due_pm.get("000080") == "expire" and "000070" not in due_pm  # pm: stop 무시


def test_after_market_signed_price_and_snapshot_replace(tmp_path, monkeypatch):
    """① 키움 signed 가격(cur_prc '-3050')이 음수로 DB 누적되던 것 → abs 정규화
    ② 재실행 시 순위권 이탈 종목의 스테일 행 잔존 → (date,market,side) 통째 교체."""
    import sqlite3
    import after_market as am
    rows = [{"stk_cd": "005930", "stk_nm": "삼성전자", "cur_prc": "-3050",
             "flu_rt": "-4.2", "acc_trde_qty": "1000", "tdy_close_pric_flu_rt": "1.1"}]
    recs = am._parse_rows(rows, "KOSPI", "down")
    assert recs[0]["ovt_price"] == 3050          # 가격 부호 제거
    assert recs[0]["ovt_chg_rt"] == -4.2         # 등락률 부호는 유지

    db = tmp_path / "stock.db"
    monkeypatch.setattr(am, "_db_path", lambda: str(db))
    r1 = [{"date": "20260712", "market": "KOSPI", "side": "up", "rank": 1,
           "code": "000001", "name": "A", "ovt_price": 100, "ovt_chg_rt": 1.0,
           "ovt_volume": 10, "reg_close_chg_rt": 0.5}]
    am._save_db(r1)
    am._save_db([dict(r1[0], code="000002", name="B")])   # 2차 실행: A 이탈, B 진입
    con = sqlite3.connect(str(db))
    codes = [r[0] for r in con.execute("SELECT code FROM after_market WHERE side='up'")]
    con.close()
    assert codes == ["000002"]                    # 스테일 A 행이 남지 않음


def test_data_collector_preferred_filter_code_suffix():
    """data_collector 우선주 판정도 신호엔진과 동일하게 코드 끝자리 결합(유니버스 정합)."""
    import data_collector as dc
    assert dc._is_excluded("삼성전자우", "005935") is True
    assert dc._is_excluded("이오플로우", "294090") is False   # '우'로 끝나는 보통주
    assert dc._is_excluded("KODEX 200", "069500") is True


def test_factor_scorer_supply_dates_survive_beyond_8_rows():
    """[critical 회귀방지] supply_demand 날짜 정규화가 Series 앞 8'행' 슬라이스로
    9행째부터 'nan' 이 되어 수급 피처(for_net5_db)가 전 종목 소실되던 버그(2026-07-11 수정)."""
    import sqlite3
    from factor_scorer import FactorScorer
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE supply_demand (ticker TEXT, date TEXT, "
                "foreign_net_value REAL, institution_net_value REAL)")
    rows = [("000020", f"2026-06-{d:02d}", 100.0, 50.0) for d in range(1, 13)]   # 12행(>8)
    con.executemany("INSERT INTO supply_demand VALUES (?,?,?,?)", rows)
    con.commit()
    feats = FactorScorer().prepare_db_features(con, "20260612")
    got = feats.get("000020", {}).get("for_net5_db")
    assert got == 500.0, f"마지막 5일 합 500 이어야 함(버그면 None/결손): {got}"


def test_is_excluded_preferred_stock_needs_nonzero_code_suffix():
    """'우'로 끝나는 보통주(이오플로우 등) 오제외 수정 — 우선주는 코드 끝자리≠0 결합 판정."""
    import live_signal as ls
    import kis_live_signal as kls
    assert ls.is_excluded("삼성전자우", "005935") is True      # 진짜 우선주
    assert ls.is_excluded("미래에셋증권2우B", "00680K") is True
    assert ls.is_excluded("이오플로우", "294090") is False      # '우'로 끝나는 보통주
    assert ls.is_excluded("에코글로우", "159910") is False
    assert kls.is_excluded("성우", "458650") is False
    assert ls.is_excluded("삼성전자", "005930") is False
    assert ls.is_excluded("KODEX 200", "069500") is True       # ETF 는 그대로 제외


def test_append_signals_zero_byte_recreates_header(tmp_path, monkeypatch):
    """0바이트 신호 CSV 잔재에 헤더 없이 append 해 트레이더가 KeyError 로 죽던 것 방지."""
    import live_signal as ls
    p = tmp_path / "paper_signals.csv"
    p.write_text("")   # 직전 실행이 쓰다 죽은 잔재
    monkeypatch.setattr(ls, "SIGNALS_CSV", str(p))
    ls.append_signals([{
        "signal_date": "20260711", "code": "005930", "name": "삼성전자",
        "entry_price_close": 1000.0, "target_exit_date": "20260721",
        "lookback_high": 0.0, "market_strong": True,
        "strategy": "rsi_vol", "holding_days": 7,
    }])
    df = pd.read_csv(p, encoding="utf-8-sig")
    assert "signal_date" in df.columns and len(df) == 1


def test_order_with_retry_429(monkeypatch):
    """초당 주문한도(HTTP 429) 재시도 — 07-13 서킷브레이커 3연발 중 2건 유실 실사례.
    429 는 재시도(미접수 거부라 중복 없음), 그 외 예외는 즉시 전파(중복주문 위험)."""
    import pytest as _pt
    import kiwoom_trader as kt
    monkeypatch.setattr(kt.time, "sleep", lambda s: None)   # 대기 생략

    calls = {"n": 0}
    def flaky():   # 2번 429 후 성공
        calls["n"] += 1
        if calls["n"] <= 2:
            raise RuntimeError("API Error (HTTP 429): Unknown error")
        return {"return_code": 0, "ord_no": "OK1"}
    r = kt._order_with_retry(flaky, "매도", retries=2)
    assert r["ord_no"] == "OK1" and calls["n"] == 3

    def always_429():
        raise RuntimeError("API Error (HTTP 429)")
    with _pt.raises(RuntimeError, match="429"):
        kt._order_with_retry(always_429, "매도", retries=2)   # 소진 후 전파

    calls2 = {"n": 0}
    def other_err():
        calls2["n"] += 1
        raise RuntimeError("증거금 부족")
    with _pt.raises(RuntimeError, match="증거금"):
        kt._order_with_retry(other_err, "매수", retries=2)
    assert calls2["n"] == 1   # 429 아님 → 재시도 없이 즉시 전파(중복주문 방지)

    def rejected():   # HTTP 200 + return_code!=0 은 _assert_order_ok 가 승격
        return {"return_code": 8005, "return_msg": "주문거부"}
    with _pt.raises(RuntimeError, match="8005"):
        kt._order_with_retry(rejected, "매수", retries=2)


def test_assert_order_ok_promotes_rejection():
    """키움 동기 응답의 주문 거부(HTTP 200 + return_code!=0)를 예외로 승격 —
    거부가 ok=True 로 기록되던 critical 수정(2026-07-11)."""
    import pytest as _pt
    import kiwoom_trader as kt
    ok = {"return_code": 0, "ord_no": "123"}
    assert kt._assert_order_ok(ok, "매수") is ok                    # 정상 통과
    assert kt._assert_order_ok({"ord_no": "123"}, "매수")            # return_code 없음 → 통과
    with _pt.raises(RuntimeError, match="8005"):
        kt._assert_order_ok({"return_code": 8005, "return_msg": "증거금 부족"}, "매수")
    with _pt.raises(RuntimeError):
        kt._assert_order_ok({"return_code": "-1"}, "매도")


def test_norm_stk_code_prefix_only():
    """접두어 A 만 제거 — 코드 내 알파벳(0001A0 덕양에너젠, 실신호 8건)은 보존."""
    import kiwoom_trader as kt
    assert kt._norm_stk_code("A005930") == "005930"
    assert kt._norm_stk_code("005930") == "005930"
    assert kt._norm_stk_code("0001A0") == "0001A0"    # 기존 replace('A','')는 '000010'로 파괴
    assert kt._norm_stk_code("A0001A0") == "0001A0"
    assert kt._norm_stk_code("5930") == "005930"      # zfill 유지


def test_offset_date_bdate_fallback():
    """target_exit_date 영구 공란 수정 — 달력 밖 만기는 주말 건너뛴 근사일(2026-07-11)."""
    import live_signal as ls
    import kis_live_signal as kls
    ds = ["20260708", "20260709", "20260710"]   # 수~금
    assert ls._offset_date(ds, "20260708", 2) == "20260710"       # 달력 안 — 기존 경로
    # 금요일(0710) 기준 +2 영업일 → 주말 건너뛰고 화요일(0714)
    assert ls._offset_date(ds, "20260710", 2) == "20260714"
    assert kls._offset_date(ds, "20260710", 2) == "20260714"
    assert ls._offset_date(ds, "20991231", 5) == ""               # 달력에 없는 신호일


def test_expiry_due_calendar_edge_off_by_one():
    """만기 오프바이원 수정(2026-07-10) — 실행 시점 달력은 '어제'까지라 만기일 당일
    판정이 항상 False 였음. 달력 마지막+1 영업일이 만기이고 today 가 그 뒤면 due."""
    import kiwoom_trader as kt
    import kis_trader as kx
    ds = ["20260102", "20260103", "20260106", "20260107"]   # '어제'(0107)까지만 존재
    # 신호 0102·보유 4일 → 진입 0103, 만기 4일째 = 0108(달력 밖 +1) → 오늘 0108 = 만기일
    assert kt._expiry_due(ds, "20260102", 4, "20260108") is True
    assert kx._expiry_due(ds, "20260102", 4, "20260108") is True
    # 보유 5일 → 만기 0109(달력 밖 +2) → 오늘 0108엔 미도래 (데이터 정체 시 보수적 대기)
    assert kt._expiry_due(ds, "20260102", 5, "20260108") is False
    # 만기가 달력 안(0107)이면 기존 경로 그대로
    assert kt._expiry_due(ds, "20260102", 3, "20260108") is True


def test_kis_ensure_ledger_heal_and_prune(tmp_path, monkeypatch):
    """KIS 원장 자가치유(2026-07-10 신설): 좀비 prune + 브로커 보유 heal(전략별 보유일,
    신호일 역추적) + 오늘 매도분 부활 금지 — 키움 ensure 와 대칭."""
    from datetime import datetime as _dt
    os.environ.setdefault("KIS_MOCK_APP_KEY", "test")
    os.environ.setdefault("KIS_MOCK_APP_SECRET", "test")
    os.environ.setdefault("KIS_MOCK_ACCOUNT", "12345678-01")
    import kis_trader as kx
    monkeypatch.setattr(kx, "ORDERS_DIR", str(tmp_path))
    monkeypatch.setattr(kx, "KIS_POSITIONS_CSV", str(tmp_path / "kis_positions.csv"))
    monkeypatch.setattr(kx, "SIGNALS_CSV", str(tmp_path / "kis_paper_signals.csv"))

    today = _dt.today().strftime("%Y%m%d")
    pd.DataFrame([{"time": "09:01", "side": "buy", "code": "777777", "name": "G",
                   "strategy": "gc_for3d", "qty": 10, "price": 5000,
                   "order_type": "m", "reason": "signal", "ok": True, "order_no": "B7", "msg": ""}]) \
        .to_csv(tmp_path / "kis_orders_20260702.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame([{"time": "09:01", "side": "sell", "code": "888888", "name": "H",
                   "strategy": "h52w_for3d_mkt", "qty": 5, "price": 3000,
                   "order_type": "m", "reason": "expire", "ok": True, "order_no": "S8", "msg": ""}]) \
        .to_csv(tmp_path / f"kis_orders_{today}.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame([{"signal_date": "20260701", "code": "777777",
                   "strategy": "gc_for3d", "holding_days": 15}]) \
        .to_csv(tmp_path / "kis_paper_signals.csv", index=False, encoding="utf-8-sig")

    kx.save_kis_position("888888", 3000, "h52w_for3d_mkt", "20260601", 20)   # 오늘 매도된 잔재
    kx.save_kis_position("999999", 100, "gc_for3d", "20260601", 15)          # 좀비

    # 1단계(체결 전): 브로커 잔고에 888888 아직 보임 — 행 유지(매도 거부 가능성 보호),
    # 좀비 999999 는 prune, 777777 은 heal 등록.
    kx.ensure_kis_ledger({
        "777777": {"qty": 10, "name": "G", "avg_price": 5100},
        "888888": {"qty": 5, "name": "H", "avg_price": 3000},
    })
    led = kx.load_kis_positions()
    assert "888888" in led                          # 브로커가 아직 보유로 보임 → 보수적 유지
    assert "999999" not in led                      # 좀비 prune
    assert led["777777"]["entry_px"] == 5100        # 브로커 매입평균 우선
    assert led["777777"]["strategy"] == "gc_for3d"
    assert led["777777"]["holding_days"] == 15      # 전략별 보유일
    assert led["777777"]["signal_date"] == "20260701"  # 매수일(0702) 직전 신호일 역추적

    # 2단계(체결 후): 888888 이 잔고에서 사라짐 → prune + 오늘 매도분이라 부활 금지
    kx.ensure_kis_ledger({"777777": {"qty": 10, "name": "G", "avg_price": 5100}})
    led = kx.load_kis_positions()
    assert "888888" not in led
    assert "777777" in led


# ─────────────────────────────────────────────────────────────────────────────
# 서킷브레이커(-40%) + KIS 강도순 정렬 (2026-07-10 사용자 결정 도입)
# ─────────────────────────────────────────────────────────────────────────────

def test_circuit_breaker_codes_threshold_and_fallback():
    import kiwoom_trader as kt
    pos = {
        "067290": {"qty": 202, "name": "JW신약", "price": 1491, "avg_price": 3030},   # -50.8%
        "192410": {"qty": 223, "name": "오늘이엔엠", "price": 3325, "avg_price": 2920},  # +13.9%
        "105330": {"qty": 10, "name": "KNW", "price": 6500, "avg_price": 10000},      # -35.0% (경계 위)
        "900300": {"qty": 255, "name": "오가닉", "price": 0, "avg_price": 0,
                   "pnl_pct": -45.0},                                                  # 가격 결손 → pnl_pct 폴백
    }
    cb = kt._circuit_breaker_codes(pos)
    assert "067290" in cb and cb["067290"] <= -40
    assert "900300" in cb                        # 폴백 경로
    assert "105330" not in cb and "192410" not in cb

    # 비활성(None) 시 빈 dict
    orig = kt.CIRCUIT_BREAKER_PCT
    try:
        kt.CIRCUIT_BREAKER_PCT = None
        assert kt._circuit_breaker_codes(pos) == {}
    finally:
        kt.CIRCUIT_BREAKER_PCT = orig


def test_strength_thresholds_declared_per_account():
    """계좌별 강도 임계가 '의도한 값'으로 고정돼 있는지 + 가상매매가 키움과 동기인지.

    (2026-07-21 사용자 신고 회귀 방지: KIS 는 필터 자체가 없어 6 미만이 전량 체결됐고,
    키움은 5.7 인데 로그가 '< 6' 으로 표시돼 약속과 실제가 어긋나 있었다.)
    계좌별로 값이 '다른 것'은 의도된 설계다 — KIS 는 신호 풀이 희소(월 14건)해 6.0 이면
    사실상 매매 정지라 5.7. 다만 값이 조용히 표류하면 같은 사고가 재발하므로 못박는다."""
    import kiwoom_trader as kt
    import kis_trader as kx

    assert kt.MIN_STRENGTH_SCORE == 5.7, "키움 강도 임계가 의도(5.7)와 다름"
    assert kx.MIN_STRENGTH_SCORE == 5.7, "KIS 강도 임계가 의도(5.7)와 다름"

    # 가상매매(strength 포트폴리오)는 키움 라이브 룰을 미러링 → 같은 값이어야 비교 성립
    # [2026-10-21] 값은 live_config 단일 출처 — 가상매매도 같은 출처를 읽는지 확인
    src = open(os.path.join(OUTPUTS, "ai_paper_trader.py"), encoding="utf-8").read()
    assert 'min_score=_LC.account("kiwoom")["min_strength"]' in src, \
        "ai_paper_trader 의 strength 시뮬 min_score 가 키움 라이브 임계(설정)와 다른 출처"


def test_verify_strength_recovers_and_fails_closed(tmp_path, monkeypatch):
    """매매 전 강도 재확인: 무기록이면 재계산 시도, 그래도 없으면 '무기록'으로 보고.

    (2026-07-21 사용자 요청 "매매 시행 전 강도 재확인 후 매매" — 호출부는 무기록을
    차단(fail-closed)하므로, 이 함수가 미확보분을 정확히 돌려주는 것이 안전의 핵심.)"""
    import kiwoom_trader as kt

    sigs = [{"code": "005930", "strategy": "rsi_reversal", "signal_date": "20260721"},
            {"code": "000660", "strategy": "rsi_reversal", "signal_date": "20260721"}]

    # (1) 전원 기록 있음 → 재계산 없이 그대로 통과, 미확보 0건
    full = {("005930", "rsi_reversal"): 6.4, ("000660", "rsi_reversal"): 7.1}
    out, missing = kt.verify_strength(sigs, dict(full))
    assert missing == set() and out == full

    # (2) 일부 무기록 + 재계산도 실패 → 그 항목이 '미확보'로 보고돼야(호출부가 차단)
    def _boom(*a, **k):
        raise RuntimeError("강도 로거 사용 불가(테스트)")
    monkeypatch.setattr(kt, "_strength_map", lambda *a, **k: {("005930", "rsi_reversal"): 6.4})
    import sys as _sys
    monkeypatch.setitem(_sys.modules, "strength_logger",
                        type("M", (), {"log_strength": staticmethod(_boom)}))
    out2, missing2 = kt.verify_strength(sigs, {("005930", "rsi_reversal"): 6.4})
    assert ("000660", "rsi_reversal") in missing2, "재계산 실패분이 미확보로 보고되지 않음"
    assert ("005930", "rsi_reversal") not in missing2


def test_kiwoom_get_api_memoized(monkeypatch):
    """get_api() 는 프로세스당 1회만 토큰 발급 — 캐시가 있으면 즉시 반환(재발급 없음).
    (2026-07-21 daily-am 토큰 429 크래시 회귀 방지: 매도·매수·익절·상태조회가 각각
    get_api 를 불러 토큰을 여러 번 발급 → 모의서버 rate limit 429 로 cmd_status 즉사.)"""
    import kiwoom_trader as kt
    sentinel = object()
    monkeypatch.setattr(kt, "_API_BUNDLE", sentinel)
    # 캐시가 채워져 있으면 config/네트워크를 건드리지 않고 그대로 반환해야 한다.
    assert kt.get_api() is sentinel


def test_kis_order_candidates_strength_first_tv_fallback():
    """KIS 후보 정렬 — 강도 내림차순, 무기록은 tv순 뒤로. 필터(6.0 차단)는 미적용이므로
    낮은 강도도 '뒤로 밀릴 뿐' 제외되지 않는다."""
    os.environ.setdefault("KIS_MOCK_APP_KEY", "test")
    os.environ.setdefault("KIS_MOCK_APP_SECRET", "test")
    os.environ.setdefault("KIS_MOCK_ACCOUNT", "12345678-01")
    import kis_trader as kx
    sigs = [
        {"code": "000001", "strategy": "gc_for3d"},   # 강도 3.0 (낮지만 제외 안 됨)
        {"code": "000002", "strategy": "gc_for3d"},   # 무기록, tv 최고
        {"code": "000003", "strategy": "gc_for3d"},   # 강도 7.1
    ]
    strength = {("000001", "gc_for3d"): 3.0, ("000003", "gc_for3d"): 7.1}
    tv = {"000001": 1e9, "000002": 9e9, "000003": 2e9}
    out = [s["code"] for s in kx._order_candidates(sigs, strength, tv, "gc_for3d")]
    assert out == ["000003", "000001", "000002"], out
    out2 = [s["code"] for s in kx._order_candidates(sigs, {}, tv, "gc_for3d")]
    assert out2 == ["000002", "000003", "000001"], out2   # 무기록 전체 → tv순 폴백


def test_realized_pnl_fifo_and_close_backfill(monkeypatch):
    srv = _srv()
    # 매도일 종가 조회를 합성값으로 대체(파일 무접촉)
    monkeypatch.setattr(srv, "_daily_close_map",
                        lambda d: {"000010": 1100.0} if str(d) == "20260620" else {})
    df = pd.DataFrame([
        {"date": "20260601", "time": "09:01", "side": "buy",  "code": "000010",
         "qty": 10, "price": 1000, "ok": True},
        {"date": "20260620", "time": "15:21", "side": "sell", "code": "000010",
         "qty": 10, "price": 0, "ok": True},          # price=0 → 종가 1100 보정
        {"date": "20260602", "time": "09:01", "side": "buy",  "code": "000020",
         "qty": 5, "price": 2000, "ok": True},
        {"date": "20260621", "time": "15:21", "side": "sell", "code": "000020",
         "qty": 5, "price": 1800, "ok": True},
        {"date": "20260622", "time": "09:03", "side": "tp_sell", "code": "000020",
         "qty": 5, "price": 2400, "ok": True},        # tp '발주'는 체결 아님 → pnl 없음
    ]).fillna("")
    out = srv._attach_realized_pnl(df)
    s1 = out[(out["side"] == "sell") & (out["code"] == "000010")].iloc[0]
    assert s1["pnl"] == 1000 and s1["pnl_pct"] == 10.0
    assert s1["price"] == 1100                         # 표시가도 종가로 보정
    s2 = out[(out["side"] == "sell") & (out["code"] == "000020")].iloc[0]
    assert s2["pnl"] == -1000 and s2["pnl_pct"] == -10.0
    tp = out[out["side"] == "tp_sell"].iloc[0]
    assert tp["pnl"] == "" and tp["pnl_pct"] == ""     # 발주 행은 손익 미부여
    for _, b in out[out["side"] == "buy"].iterrows():
        assert b["pnl"] == ""


# ─────────────────────────────────────────────────────────────────────────────
# 유니버스 신선도 게이트 (market_calendar) — 2026-08-20 신설
#   실사고: latest_macro_date() 는 '폴더의 마지막 파일'일 뿐이라 수집이 밀리면
#   며칠 묵은 신호로 조용히 매수한다. 주말·휴장일을 stale 로 오판하면 반대로
#   멀쩡한 매매를 막으므로 두 방향 모두 못박는다.
# ─────────────────────────────────────────────────────────────────────────────

def test_universe_gap_ignores_weekend_and_holiday_marker(tmp_path):
    import market_calendar as mc
    d = str(tmp_path)
    (tmp_path / "20260814.csv").write_text("x", encoding="utf-8")       # 금
    (tmp_path / "20260817.csv.holiday").write_text("", encoding="utf-8")  # 대체휴일

    # 금 → 화(주말 + 휴장일 마커) = 빠진 거래일 없음
    # [2026-10-09] holidays=set() — 08-17 은 krx_holidays.txt 에도 있으므로, 이 테스트는
    # '마커' 경로만 격리해서 본다(목록 경로는 아래 test_universe_gap_uses_holiday_list).
    assert mc.universe_gap("20260814", "20260818", d, holidays=set()) == (0, [])
    assert mc.check_signal_freshness("20260814", "T", "20260818", d,
                                     holidays=set()) == (True, None)

    # 마커가 없으면 그 평일은 '빠진 거래일'
    (tmp_path / "20260817.csv.holiday").unlink()
    n, missing = mc.universe_gap("20260814", "20260818", d, holidays=set())
    assert (n, missing) == (1, ["20260817"])


# ─────────────────────────────────────────────────────────────────────────────
# KRX 휴장일 목록 + 신선도 대기 — 2026-10-09 신설
#   실사고: (1) .holiday 마커는 수집기가 '사후'에 만들어, PC 가 꺼져 있던 10-05(개천절
#   대체공휴일)를 10-06 아침 '빠진 거래일'로 오판. (2) 부팅 직후 신호 작업이 수집보다
#   1분 먼저 돌아 10-02 데이터로 '신규 0건'(10-08) → 수동 재실행.
# ─────────────────────────────────────────────────────────────────────────────

def test_universe_gap_uses_holiday_list_without_marker(tmp_path):
    import market_calendar as mc
    d = str(tmp_path)
    (tmp_path / "20261002.csv").write_text("x", encoding="utf-8")         # 금
    # 10-05(월) 마커 없음 — 목록에 있으면 휴장, 없으면 누락
    assert mc.universe_gap("20261002", "20261006", d, holidays={"20261005"}) == (0, [])
    assert mc.universe_gap("20261002", "20261006", d, holidays=set()) == (1, ["20261005"])


def test_holiday_file_loads_and_covers_2026_markers():
    """실파일 형식 회귀 — 주석/설명 허용, 앞 8자리만. 2026 확정 휴장일 포함."""
    import market_calendar as mc
    h = mc.load_holidays()
    for ds in ("20260924", "20260925", "20261005", "20261009", "20261231"):
        assert ds in h
    assert not any(len(x) != 8 for x in h)
    assert mc.load_holidays(os.path.join(OUTPUTS, "no_such_file.txt")) == set()  # fail-open


def test_trading_day_helpers():
    import market_calendar as mc
    from datetime import date, datetime
    hol = {"20261005", "20261009"}
    assert mc.is_trading_day(date(2026, 10, 8), hol)
    assert not mc.is_trading_day(date(2026, 10, 9), hol)          # 한글날
    assert not mc.is_trading_day(date(2026, 10, 10), hol)         # 토
    assert mc.prev_trading_day(date(2026, 10, 6), hol) == date(2026, 10, 2)   # 주말+대체휴일
    # 16:00 전엔 직전 거래일, 거래일 16:00 이후엔 당일, 휴장일엔 직전 거래일
    assert mc.expected_universe_date(datetime(2026, 10, 8, 11, 20), hol) == "20261007"
    assert mc.expected_universe_date(datetime(2026, 10, 8, 18, 30), hol) == "20261008"
    assert mc.expected_universe_date(datetime(2026, 10, 9, 18, 30), hol) == "20261008"


def test_wait_until_fresh_returns_when_data_arrives(tmp_path, monkeypatch):
    """10-08 재현: 11:20 에 10-02 까지만 있음 → 대기 중 10-07 파일 도착 → 0 반환."""
    import market_calendar as mc
    from datetime import datetime
    monkeypatch.setattr(mc, "load_holidays", lambda path=None: {"20261005"})
    (tmp_path / "20261002.csv").write_text("x", encoding="utf-8")
    calls = []

    def fake_sleep(sec):
        calls.append(sec)
        if len(calls) == 2:                                   # 2분 뒤 수집 완료
            (tmp_path / "20261007.csv").write_text("x", encoding="utf-8")

    rc = mc.wait_until_fresh(30, 60, data_dir=str(tmp_path), notify=False,
                             _now=lambda: datetime(2026, 10, 8, 11, 20), _sleep=fake_sleep)
    assert rc == 0 and len(calls) == 2


def test_wait_until_fresh_times_out_but_does_not_raise(tmp_path, monkeypatch):
    import market_calendar as mc
    from datetime import datetime
    monkeypatch.setattr(mc, "load_holidays", lambda path=None: set())
    (tmp_path / "20261002.csv").write_text("x", encoding="utf-8")
    rc = mc.wait_until_fresh(3, 60, data_dir=str(tmp_path), notify=False,
                             _now=lambda: datetime(2026, 10, 8, 11, 20), _sleep=lambda s: None)
    assert rc == 3


def test_wait_until_fresh_immediate_when_fresh(tmp_path, monkeypatch):
    import market_calendar as mc
    from datetime import datetime
    monkeypatch.setattr(mc, "load_holidays", lambda path=None: set())
    (tmp_path / "20261008.csv").write_text("x", encoding="utf-8")
    slept = []
    rc = mc.wait_until_fresh(30, 60, data_dir=str(tmp_path), notify=False,
                             _now=lambda: datetime(2026, 10, 8, 18, 30), _sleep=slept.append)
    assert rc == 0 and slept == []


def test_watchdog_business_age_skips_holidays(monkeypatch):
    """추석 주간 오경보 재현: 마지막 full 09-23 → 10-02 는 5영업일(연휴 2일 제외)."""
    import watchdog as wd
    from datetime import date
    monkeypatch.setattr(wd, "TODAY", date(2026, 10, 2))
    monkeypatch.setattr(wd, "_HOLIDAYS", {"20260924", "20260925"})
    assert wd._age_bdays("20260923") == 5
    monkeypatch.setattr(wd, "_HOLIDAYS", set())
    assert wd._age_bdays("20260923") == 7          # 종전 계산(오경보 원인)


def test_watchdog_task_refused_code_is_not_failure():
    import watchdog as wd
    assert 2147946720 in wd._TASK_OK_RESULTS       # 0x800710E0


def test_signal_freshness_warns_then_blocks(tmp_path):
    import market_calendar as mc
    d = str(tmp_path)
    (tmp_path / "20260814.csv").write_text("x", encoding="utf-8")
    (tmp_path / "20260817.csv.holiday").write_text("", encoding="utf-8")

    # [2026-10-30 사용자 결정] 1거래일 지연부터 그날 매수는 건너뜀(종전: 1일 경고·2일 차단)
    ok, msg = mc.check_signal_freshness("20260814", "T", "20260819", d)
    assert ok is False and msg and "1거래일" in msg and "건너뜀" in msg

    ok, msg = mc.check_signal_freshness("20260814", "T", "20260820", d)
    assert ok is False and msg and "2거래일" in msg

    # 밀리지 않았으면 그대로
    (tmp_path / "20260818.csv").write_text("x", encoding="utf-8")
    (tmp_path / "20260819.csv").write_text("x", encoding="utf-8")
    assert mc.check_signal_freshness("20260819", "T", "20260820", d) == (True, None)


def test_stale_alert_sent_once_per_day(monkeypatch, tmp_path):
    """08:50 예열·09:00 매매·재시도마다 같은 경보가 4~8통 → 하루 한 번."""
    import notifier
    monkeypatch.setenv("NOTIFY_ONCE_PATH", str(tmp_path / "once.json"))
    sent = []
    monkeypatch.setattr(notifier, "safe_send", lambda t: (sent.append(t), (True, "ok"))[1])
    assert notifier.safe_send_once("a", "k1")[0] is True
    assert notifier.safe_send_once("a", "k1")[0] is False
    assert notifier.safe_send_once("b", "k2")[0] is True
    assert sent == ["a", "b"]


def test_signal_freshness_fails_open_on_bad_input(tmp_path):
    """달력 판정 실패가 매매를 멈추면 안 된다(fail-open)."""
    import market_calendar as mc
    assert mc.universe_gap("bad-date", "20260820", str(tmp_path)) == (0, [])
    assert mc.check_signal_freshness("bad-date", "T", "20260820", str(tmp_path)) \
        == (True, None)


# ─────────────────────────────────────────────────────────────────────────────
# KIS 계좌 주문불가 분류 — 2026-08-20 신설
#   실사고: 08-10 이후 모의계좌가 msg_cd=40910000 으로 모든 주문을 거부했는데
#   종목 단위 실패와 동일 취급돼 열흘간 아무도 몰랐다(만기 청산 실패 누적).
# ─────────────────────────────────────────────────────────────────────────────

def test_kis_account_blocked_is_distinguished_from_order_error():
    import kis_trader as kx

    assert kx._is_account_blocked("40910000", "") is True
    assert kx._is_account_blocked("", "모의투자 주문이 불가한 계좌입니다.") is True
    assert kx._is_account_blocked("40580000", "주문가능금액이 부족합니다") is False

    with pytest.raises(kx.AccountBlocked):
        kx._raise_order_error("매도", {"msg_cd": "40910000",
                                       "msg1": "모의투자 주문이 불가한 계좌입니다."})

    # 평범한 주문 거부는 AccountBlocked 가 아니어야 한다(긴급 경보 오발 방지)
    with pytest.raises(RuntimeError) as ei:
        kx._raise_order_error("매수", {"msg_cd": "40580000",
                                       "msg1": "주문가능금액이 부족합니다"})
    assert not isinstance(ei.value, kx.AccountBlocked)


# ─────────────────────────────────────────────────────────────────────────────
# score_ic available-only 정규화 — 2026-08-20
#   결측 피처가 분모만 키워 라이브 강도를 5.0 쪽으로 누르던 것 수정.
# ─────────────────────────────────────────────────────────────────────────────

def test_score_ic_normalizes_on_available_features_only():
    import factor_scorer as fs

    sc = fs.FactorScorer.__new__(fs.FactorScorer)      # __init__(IC 계산) 우회
    sc.ic_weights = {"a": 0.2, "b": 0.2, "c": 0.2, "d": 0.2}
    sc.feat_stats = {k: [0.0, 1.0] for k in "abcd"}    # 값 1.0 → pct_rank = 0.5

    # 전부 최상위(값 2.0 → pct_rank 1.0): 가용 피처만으로 정규화하면 만점 쪽
    full = sc.score_ic({k: 2.0 for k in "abcd"})
    assert full["coverage"] == 1.0 and full["normalized_on"] == "available"
    assert full["total"] == 10.0

    # 절반만 존재해도 '아는 것 기준'으로는 동일한 만점이어야 한다
    half = sc.score_ic({"a": 2.0, "b": 2.0})
    assert half["n_available"] == 2 and half["coverage"] == 0.5
    assert half["normalized_on"] == "available"
    assert half["total"] == 10.0, "결측 피처가 분모를 키워 점수를 누르면 안 된다"


def test_score_ic_falls_back_to_full_denominator_when_coverage_too_low():
    """가용 질량이 하한 미만이면 소수 피처의 과증폭 대신 보수적(=5.0 쪽) 판정."""
    import factor_scorer as fs

    sc = fs.FactorScorer.__new__(fs.FactorScorer)
    sc.ic_weights = {k: 0.2 for k in "abcde"}          # 5개 균등 → 1개면 커버리지 0.2
    sc.feat_stats = {k: [0.0, 1.0] for k in "abcde"}

    r = sc.score_ic({"a": 2.0})
    assert r["coverage"] == 0.2 and r["normalized_on"] == "full"
    assert r["total"] == 6.0        # 5.0 + (0.2*0.5)/(0.5) * 5 * (1/5)


# ─────────────────────────────────────────────────────────────────────────────
# 장전 탐침 재탐침 범위 — 2026-08-21
#   실사고: 계좌 이상 시 캐시를 무시하고 재탐침하게 바꿨더니(08-20) 양 계좌를
#   매일 다시 찔러, 이미 '수용'으로 확정된 키움에도 매일 실주문이 나갔다.
#   탐침 주문(24.1만원)이 장중 내내 예수금을 묶었다(08-21 실측:
#   9,158,011 -> 8,916,171, 미체결 1건). 이상이 있는 계좌만 찔러야 한다.
# ─────────────────────────────────────────────────────────────────────────────

def test_probe_reprobes_only_the_broken_account():
    import preopen_probe as pp

    prev = {
        "kiwoom": {"accepted": True,  "msg": "접수됨(주문번호 0001240)", "fatal": False},
        "kis":    {"accepted": False, "msg": "거부: 40910000 모의투자 주문이 불가한 계좌입니다.",
                   "fatal": True},
    }
    assert pp.probe_targets(prev) == ["kis"], \
        "정상 계좌까지 재탐침하면 실주문이 예수금을 묶는다"

    # 양쪽 정상 → 재탐침 자체가 불필요
    ok = {"kiwoom": {"accepted": True, "msg": "접수됨", "fatal": False},
          "kis":    {"accepted": True, "msg": "접수됨", "fatal": False}}
    assert pp.probe_targets(ok) == []

    # fatal 키가 없던 옛 기록도 msg 로 판정된다(2026-08-20 이전 형식 호환)
    legacy = {"kiwoom": {"accepted": True, "msg": "접수됨(주문번호 1)"},
              "kis":    {"accepted": False,
                         "msg": "거부: 40910000 모의투자 주문이 불가한 계좌입니다."}}
    assert pp.probe_targets(legacy) == ["kis"]

    # 시간대 거부(정상 결과)는 재탐침 대상이 아니다
    timeband = {"kiwoom": {"accepted": False, "msg": "거부: RC4057 모의투자 장시작전"},
                "kis":    {"accepted": False, "msg": "거부: RC4057 모의투자 장시작전"}}
    assert pp.probe_targets(timeband) == []


def test_probe_cancel_helper_parses_order_no():
    """접수 메시지에서 주문번호를 못 뽑으면 취소를 시도하지 않아야 한다(오취소 방지)."""
    import preopen_probe as pp
    assert "취소 생략" in pp._cancel_kiwoom("", "005930")
    assert "취소 생략" in pp._cancel_kiwoom("접수됨", "005930")


# ─────────────────────────────────────────────────────────────────────────────
# 탐침 주문 취소 — 2026-10-09
#   실사고 09-28: 탐침 −29% 지정가 1주가 양 계좌에서 체결(0010S0 신규상장주 급락).
#   ① 키움 주문번호가 "0001671)" 로 파싱돼 즉시취소·잔재회수가 매번 실패
#   ② KIS 는 취소 경로가 없었고 주문번호도 소문자 키로 읽어 빈 값
# ─────────────────────────────────────────────────────────────────────────────

class _FakeKiwoomApi:
    def __init__(self, unfilled=()):
        self.cancelled = []
        outer = self

        class _Order:
            def stock_cancel_order_request_kt10003(self, **kw):
                outer.cancelled.append(kw["orig_ord_no"])
                return {"return_code": 0}

        class _Acct:
            def unfilled_orders_request_ka10075(self, **kw):
                return {"oso": [dict(u) for u in unfilled]}

        self.order, self.acct = _Order(), _Acct()


def test_probe_kiwoom_cancel_strips_closing_bracket(monkeypatch, tmp_path):
    import preopen_probe as pp
    import kiwoom_trader as kt
    api = _FakeKiwoomApi()
    monkeypatch.setattr(kt, "get_api", lambda: api)
    monkeypatch.setattr(pp, "PROBE_ORDER_LOG", str(tmp_path / "orders.json"))
    res = pp._cancel_kiwoom("접수됨(주문번호 0001671)", "0010S0")
    assert api.cancelled == ["0001671"], "닫는 괄호가 주문번호에 섞이면 취소가 형식오류로 거부된다"
    assert res == "취소됨(0001671)"


def test_probe_cleanup_matches_legacy_bracketed_records(monkeypatch, tmp_path):
    """과거에 '0004542)' 로 저장된 기록도 미체결 '0004542' 와 매칭돼 회수돼야 한다."""
    import json
    import preopen_probe as pp
    import kiwoom_trader as kt
    log = tmp_path / "orders.json"
    log.write_text(json.dumps([{"at": "2026-10-06 08:50:05", "code": "468670",
                                "ord_no": "0004542)"}]), encoding="utf-8")
    api = _FakeKiwoomApi(unfilled=[{"ord_no": "0004542", "stk_cd": "468670", "stk_nm": "x"},
                                   {"ord_no": "0009999", "stk_cd": "005930", "stk_nm": "user"}])
    monkeypatch.setattr(kt, "get_api", lambda: api)
    monkeypatch.setattr(pp, "PROBE_ORDER_LOG", str(log))
    assert pp.cleanup_leftover_probe_orders(verbose=False) == 1
    assert api.cancelled == ["0004542"], "탐침이 아닌 주문(0009999)은 절대 건드리면 안 된다"


def test_probe_kis_cancel_without_order_no_alerts(captured_notifications):
    import preopen_probe as pp
    pp._LAST_KIS_ORDER.clear()
    assert "취소 생략" in pp._cancel_kis("접수됨(주문번호 )", "0010S0")
    assert any("취소 실패" in m for m in captured_notifications), "살아 있는 주문을 알리지 않았다"


def test_probe_kis_is_wired_to_canceller():
    import inspect
    import preopen_probe as pp
    src = inspect.getsource(pp.main)
    assert '("kis", probe_kis, _cancel_kis)' in src, "KIS 탐침이 접수돼도 취소하지 않는다"


# ─────────────────────────────────────────────────────────────────────────────
# 크래시 알림 문구 ↔ bat 재시도 정책 정합 — 2026-08-21
#   실사고: 08-21 15:22 KIS daily-pm 이 ReadTimeout 으로 죽으며
#   "실행 중단(자동 재시도 없음)" 이라고 알렸는데, bat 에는 2026-07-21 부터
#   5분 간격 2회 재시도 루프가 있었다. 문구만 옛 상태로 남아 사용자가
#   '완전히 멈췄다'고 오해했다. 둘이 어긋나면 다시 같은 오해가 생긴다.
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("mod_name,bat_name", [
    ("kis_trader", "run_kis_trader.bat"),
    ("kiwoom_trader", "run_kiwoom.bat"),
])
def test_crash_notice_matches_bat_retry_policy(mod_name, bat_name):
    import importlib
    mod = importlib.import_module(mod_name)

    note = mod._retry_note()
    assert bat_name in note, "알림이 어느 러너가 재시도하는지 밝혀야 한다"
    assert "재시도 없음" not in note, "bat 에 재시도 루프가 있는데 없다고 알리면 안 된다"

    bat = open(os.path.join(OUTPUTS, bat_name), encoding="utf-8").read()
    assert "goto :attempt" in bat and "TRIES" in bat, \
        f"{bat_name} 의 재시도 루프가 사라졌다면 _retry_note 문구도 함께 고쳐야 한다"
    # 대기 전/후 마커가 모두 있어야 '재시도 대기 중 사망'을 구분할 수 있다
    assert "retry in 300s" in bat and "wait done - starting attempt" in bat, \
        f"{bat_name}: 재시도 대기 전후 마커가 모두 있어야 진단이 가능하다"


def test_expire_sell_gets_a_larger_balance_retry_budget():
    """만기 청산은 마감 동시호가(15:20~15:30) 안에서 끝내면 되므로 더 끈질기게 기다린다.

    08-21 실사고: 15:21:07 시작 → 잔고조회 3회 전부 타임아웃 → 15:22:18 크래시.
    그 시점에 창이 8분 남아 있었고 15:40 조회는 정상이었다.

    [2026-09-04] '끈질김'의 측정 방식을 바꿨다. 종전엔 **시도 횟수**(6회)로 봤는데,
    서버가 느린 것이지 죽은 게 아니라면 짧은 시도를 여러 번 하는 건 전부 헛되다
    (15초씩 6번 = 전부 타임아웃). 이제 **한 번의 시도가 기다리는 시간**으로 본다:
    15초 x 6 = 90초 대기 → 40초 x 3 = 120초 대기. 총 소요는 비슷, 성공률은 상승.
    """
    import inspect
    import kis_trader as kx

    sig = inspect.signature(kx.KISMockClient.get_balance)
    assert "attempts" in sig.parameters
    assert sig.parameters["attempts"].default == 3, "기본값(매수 경로)은 종전 유지"

    src = inspect.getsource(kx.cmd_sell)
    assert "BALANCE_TIMEOUT_EXPIRE if _expire else BALANCE_TIMEOUT" in src, (
        "만기 경로와 손절 경로의 대기 예산이 분리돼 있어야 한다")
    assert kx.BALANCE_TIMEOUT_EXPIRE > kx.BALANCE_TIMEOUT


def test_token_cache_is_bound_to_the_app_key():
    """자격증명 재발급 후 옛 토큰이 재사용되면 안 된다.

    [2026-08-21] 모의계좌 재발급 시 APP_KEY/SECRET 이 바뀌는데, 토큰 캐시에는
    '어느 키로 받은 토큰인지' 정보가 없어서 만료 전(최대 24시간)까지 옛 토큰을
    새 자격증명과 섞어 계속 보냈다. 증상은 인증 실패인데 원인은 캐시라
    '재발급했는데도 안 된다'로 오진하기 쉽다.
    """
    import json
    import time
    import kis_trader as kx

    cl = kx.KISMockClient.__new__(kx.KISMockClient)      # __init__ 우회(네트워크 무접촉)
    fp = kx.KISMockClient._key_fingerprint()
    assert fp and len(fp) == 12

    import tempfile
    import os as _os
    d = tempfile.mkdtemp()
    cache = _os.path.join(d, "tok.json")
    orig = kx.TOKEN_CACHE
    try:
        kx.TOKEN_CACHE = cache

        # 지문이 맞고 만료 전 → 재사용
        json.dump({"token": "GOOD", "expire": time.time() + 3600, "key_fp": fp},
                  open(cache, "w"))
        assert cl._load_cached_token() == "GOOD"

        # 지문이 다르면(=키 교체) 만료 전이어도 폐기
        json.dump({"token": "OLD", "expire": time.time() + 3600, "key_fp": "deadbeef1234"},
                  open(cache, "w"))
        assert cl._load_cached_token() is None, "앱키가 바뀌었는데 옛 토큰을 재사용했다"

        # 구 형식(지문 없음)도 폐기 — 교체 여부를 알 수 없으므로 안전한 쪽
        json.dump({"token": "LEGACY", "expire": time.time() + 3600}, open(cache, "w"))
        assert cl._load_cached_token() is None
    finally:
        kx.TOKEN_CACHE = orig


def test_verify_kis_account_script_places_no_orders():
    """점검 스크립트가 주문 API 를 건드리지 않는지 못박는다(조회 전용 보장)."""
    src = open(os.path.join(OUTPUTS, "verify_kis_account.py"), encoding="utf-8").read()
    for forbidden in ("order_buy", "order_sell", "order-cash", "probe_kis", "probe_kiwoom"):
        assert forbidden not in src, f"점검 스크립트에 주문 경로({forbidden})가 들어갔다"


# ─────────────────────────────────────────────────────────────────────────────
# bat 파일 위생 — 2026-08-26
#   실사고 2건이 겹쳐 KIS 트레이더가 08-24~26 사흘간 로그조차 없이 죽었다.
#   ① 08-21 에 넣은 REM 주석이 괄호 블록 안에서 따옴표 짝을 깨뜨려 cmd 가 닫는
#      괄호를 잃고 파싱 붕괴 → '/b' is not recognized, 로그 0줄, exit 1.
#   ② 파일 끝 NUL 패딩(수백 바이트)이 goto 레이블 탐색을 깨뜨려
#      `goto :attempt` 가 "cannot find the batch label" 로 실패 → 재시도 루프가
#      2026-07-21 도입 이후 한 번도 작동한 적이 없었다(08-21 PM 미스터리의 답).
#   둘 다 파일을 열어보면 즉시 보이는 것이라 테스트로 고정한다.
# ─────────────────────────────────────────────────────────────────────────────

def _bat_files():
    import glob
    return sorted(glob.glob(os.path.join(OUTPUTS, "*.bat")))


def test_bats_have_no_nul_padding():
    """NUL 이 하나라도 있으면 goto/레이블 탐색이 깨진다."""
    bad = []
    for p in _bat_files():
        n = open(p, "rb").read().count(b"\x00")
        if n:
            bad.append(f"{os.path.basename(p)}({n})")
    assert not bad, f"bat 에 NUL 패딩이 있다 — goto 가 실패한다: {', '.join(bad)}"


def test_bats_end_with_newline():
    """마지막 줄이 개행으로 끝나지 않으면 cmd 가 그 줄을 잃을 수 있다."""
    bad = [os.path.basename(p) for p in _bat_files()
           if not open(p, "rb").read().endswith(b"\n")]
    assert not bad, f"bat 이 개행으로 끝나지 않는다: {', '.join(bad)}"


def test_no_quoted_rem_inside_paren_block():
    """괄호 블록 안 REM 에 홀수 개의 따옴표가 있으면 cmd 파싱이 붕괴한다.

    2026-08-21 실사고 재발 방지. 블록 안에는 주석을 두지 말고 블록 밖에 쓴다.
    """
    import re
    bad = []
    for p in _bat_files():
        text = open(p, encoding="utf-8", errors="replace").read()
        depth = 0
        for i, line in enumerate(text.split("\n"), 1):
            st = line.strip()
            if depth > 0 and re.match(r"(?i)^rem\b", st) and st.count('"') % 2:
                bad.append(f"{os.path.basename(p)}:{i}")
            depth = max(0, depth + st.count("(") - st.count(")"))
    assert not bad, (
        "괄호 블록 안 REM 에 홀수 따옴표가 있다(cmd 파싱 붕괴) — "
        f"주석을 블록 밖으로 옮길 것: {', '.join(bad)}")


def test_bats_are_ascii_only():
    """한국어 Windows 의 cmd 는 UTF-8 한글 바이트열을 CP949 로 오독해 줄을 잘못 자른다."""
    bad = []
    for p in _bat_files():
        n = sum(1 for c in open(p, "rb").read() if c > 127)
        if n:
            bad.append(f"{os.path.basename(p)}({n}bytes)")
    assert not bad, f"bat 에 비ASCII 바이트가 있다: {', '.join(bad)}"


# ─────────────────────────────────────────────────────────────────────────────
# 로그 에러 집계 — 2026-08-26
#   실사고: 하루요약이 "파이프라인 에러 18건"이라고 알렸는데 실제 크래시는 6건,
#   그중 1건은 재시도로 회복(최종 ExitCode=0), 5건은 손절 감시가 KIS 서버
#   브라운아웃에 걸린 것으로 매매 영향 0 이었다. 부풀림 원인은 파이썬의
#   chained exception 이 사건 하나에 Traceback 헤더를 3번 찍는 것.
# ─────────────────────────────────────────────────────────────────────────────

def _load_scan_helper():
    """실제 daily_summary._scan_today_errors 를 그대로 쓴다.

    [2026-09-04] 종전엔 소스를 텍스트로 잘라 exec 했다 — "import 하면 텔레그램이
    나가니까". 그 전제 자체가 버그였고(모듈 레벨 실행), main() 가드로 고쳤다.
    잘라내기는 끝 표시 문자열이 조금만 움직여도 깨지는 데다, **테스트가 진짜
    코드가 아닌 사본을 검증**하게 만든다. 이제 그냥 import 해서 쓴다.
    """
    import daily_summary
    return daily_summary._scan_today_errors


CHAINED = """Traceback (most recent call last):
  File "x", line 1
TimeoutError: read timed out

The above exception was the direct cause of the following exception:

Traceback (most recent call last):
  File "y", line 2
ReadTimeoutError: pool

During handling of the above exception, another exception occurred:

Traceback (most recent call last):
  File "z", line 3
ReadTimeout: boom
"""


def test_chained_exception_counts_as_one_event(tmp_path):
    scan = _load_scan_helper()
    (tmp_path / "kis_stop_20260826.log").write_text(CHAINED, encoding="utf-8")

    total, rec, detail = scan(str(tmp_path), "20260826")
    assert total == 1, f"체인 예외 1건이 {total}건으로 부풀려졌다"
    assert rec == 0 and detail[0][1] == 1


def test_retry_recovered_crash_is_reported_as_recovered(tmp_path):
    scan = _load_scan_helper()
    (tmp_path / "kis_trader_20260826_1521.log").write_text(
        CHAINED + "\n[..] KIS trader attempt 1 done. ExitCode=1\n"
                  "[..] retry in 300s\n"
                  "[..] KIS trader attempt 2 done. ExitCode=0\n", encoding="utf-8")

    total, rec, detail = scan(str(tmp_path), "20260826")
    assert (total, rec) == (1, 1), "재시도로 회복된 크래시가 회복으로 분류되지 않았다"
    assert detail[0][2] is True


def test_audit_does_not_count_its_own_report(tmp_path):
    """리포트 본문에 'Traceback' 이라는 단어가 들어가면 다음 실행이 자기를 센다."""
    scan = _load_scan_helper()
    (tmp_path / "daily_audit_20260826.log").write_text(
        "  [!! ] 오늘 로그 에러(Traceback (most recent call last)) — 3건\n",
        encoding="utf-8")

    total, _, _ = scan(str(tmp_path), "20260826", exclude_prefix=("daily_audit",))
    assert total == 0, "감사 리포트가 자기 자신을 에러로 셌다"


# ─────────────────────────────────────────────────────────────────────────────
# 3층 안전장치 — 계좌 정지 스위치 (2026-08-27 신설)
#   2026-08 실사고: bat 손상 3일 무실행 / KIS 계좌 12일 주문불가 / 청산 반복 실패가
#   전부 '경보는 갔지만 매매는 계속'이었다. watchdog 이 알리기만 하고 멈추지 않았다.
#   이 스위치의 계약을 못박는다 — 특히 '매도는 절대 막지 않는다'.
# ─────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def ks_tmp(tmp_path, monkeypatch):
    import kill_switch as ks
    monkeypatch.setattr(ks, "STATE_PATH", str(tmp_path / "kill_switch.json"))
    return ks


def test_kill_switch_engage_release_cycle(ks_tmp):
    ks = ks_tmp
    assert ks.status()[0] is False, "초기 상태는 허용이어야 한다"

    assert ks.engage("no_run", "테스트", notify=False) is True
    assert ks.status()[0] is True

    # 이미 걸려 있으면 재발동하지 않는다(알림 스팸 방지)
    assert ks.engage("order_blocked", "다른 사유", notify=False) is False
    assert ks.status()[1]["reason"] == "no_run", "최초 사유가 보존돼야 한다"

    assert ks.release("확인함", notify=False) is True
    assert ks.status()[0] is False
    assert ks.release("또", notify=False) is False


def test_kill_switch_blocks_buy_but_exits_zero(ks_tmp):
    """의도된 정지는 exit 0 — exit 1 이면 bat 재시도 루프가 5분 뒤 또 시도한다."""
    ks = ks_tmp
    ks.engage("no_run", "테스트", notify=False)
    with pytest.raises(SystemExit) as ei:
        ks.guard_buy("테스트계좌")
    assert ei.value.code == 0, "정지는 실패가 아니라 의도된 종료다"


def test_kill_switch_fails_open_on_unreadable_state(ks_tmp, monkeypatch):
    """상태를 못 읽었다고 매매를 멈추면, 막으려던 '조용한 실패'를 새로 만드는 셈이다."""
    ks = ks_tmp
    with open(ks.STATE_PATH, "w", encoding="utf-8") as f:
        f.write("{ 깨진 json")
    on, _, err = ks.status()
    assert on is False and err, "읽기 실패는 fail-open 이어야 한다"
    ks.guard_buy("테스트계좌")          # SystemExit 이 나면 안 된다
    assert ks.buy_blocked("테스트계좌") is False


def test_buy_blocked_returns_instead_of_exiting(ks_tmp):
    """[2026-11-20] 트레이더용 게이트는 종료하지 않고 True 만 돌려준다 —
    exit 하면 같은 실행의 뒤 단계(익절 지정가·잔고 스냅샷·완료 마커·체결 알림)까지 끊긴다."""
    ks = ks_tmp
    assert ks.buy_blocked("테스트계좌") is False
    ks.engage("no_run", "테스트", notify=False)
    assert ks.buy_blocked("테스트계좌") is True          # SystemExit 없이 반환


def test_sell_paths_do_not_consult_kill_switch():
    """매도·만기청산·손절은 스위치를 타지 않아야 한다(청산 중단 = 위험 증가)."""
    import inspect
    import kiwoom_trader as kt
    import kis_trader as kx

    for mod, name in ((kt, "kiwoom"), (kx, "kis")):
        buy = inspect.getsource(mod.cmd_buy)
        sell = inspect.getsource(mod.cmd_sell)
        assert "kill_switch.buy_blocked" in buy, f"{name}: cmd_buy 에 스위치가 없다"
        assert "kill_switch.guard_buy" not in buy, \
            f"{name}: cmd_buy 가 guard_buy(sys.exit)를 쓴다 — 뒤 단계까지 끊긴다"
        assert "kill_switch" not in sell, \
            f"{name}: cmd_sell 이 스위치를 참조한다 — 청산은 막으면 안 된다"


# ─────────────────────────────────────────────────────────────────────────────
# 일일 후보수 게이트 (2026-08-27 신설, 모니터 전용)
#   슬롯 10 제약이 비대칭으로 작동해(후보 적은 날 전부 사고, 많은 날 10건만)
#   per-trade +1.72% 우위가 실현 -0.75% 로 뒤집히는 것을 겨냥한 규칙.
#   Phase 1 은 차단하지 않고 기록만 한다 — 그 계약을 못박는다.
# ─────────────────────────────────────────────────────────────────────────────

def test_gate_is_monitor_only_for_now():
    """Phase 1 동안 GATE_ENFORCE 는 False 여야 한다(실수로 켜진 채 배포 방지)."""
    import kiwoom_trader as kt
    assert kt.GATE_ENFORCE is False, (
        "게이트가 차단 모드로 켜져 있다. 모니터 2~4주 관찰 후 사용자 승인으로만 켠다.")
    assert kt.GATE_MIN_CANDIDATES == 12


def test_gate_monitor_never_blocks(tmp_path, monkeypatch):
    import kiwoom_trader as kt
    monkeypatch.setattr(kt, "GATE_LOG", str(tmp_path / "g.csv"))
    monkeypatch.setattr(kt, "GATE_ENFORCE", False)
    # 후보가 기준에 한참 못 미쳐도 모니터 모드면 매수를 막지 않는다
    assert kt._gate_check(0, 5) is True
    assert kt._gate_check(99, 120) is True


def test_gate_enforce_blocks_only_below_threshold(tmp_path, monkeypatch):
    import kiwoom_trader as kt
    monkeypatch.setattr(kt, "GATE_LOG", str(tmp_path / "g.csv"))
    monkeypatch.setattr(kt, "GATE_ENFORCE", True)
    monkeypatch.setattr(kt, "GATE_MIN_CANDIDATES", 12)
    assert kt._gate_check(11, 30) is False, "기준 미만이면 차단해야 한다"
    assert kt._gate_check(12, 30) is True, "기준 이상이면 통과해야 한다"


def test_gate_records_every_day(tmp_path, monkeypatch):
    """차단하든 말든 매일 기록돼야 관찰 데이터가 쌓인다."""
    import csv as _csv
    import kiwoom_trader as kt
    p = tmp_path / "g.csv"
    monkeypatch.setattr(kt, "GATE_LOG", str(p))
    monkeypatch.setattr(kt, "GATE_ENFORCE", False)
    kt._gate_check(3, 20)
    kt._gate_check(40, 60)
    rows = list(_csv.DictReader(open(p, encoding="utf-8-sig")))
    assert len(rows) == 2
    assert rows[0]["blocked"] == "1" and rows[1]["blocked"] == "0"
    assert rows[0]["enforced"] == "0", "모니터 모드가 기록에 남아야 사후 해석이 된다"


# ─────────────────────────────────────────────────────────────────────────────
# 수집 자기검증 — 2026-08-29
#   실사고: KRX 수급 수집이 08-24~28 닷새간 매일 1초 만에 끝나며 '완료'로 기록됐다.
#   전량 '공백 없음' 판정 후 0행 삽입 + exit 0 → 스케줄러 로그에서 정상과 구분 불가.
#   watchdog 의 테이블 신선도 점검이 6영업일 뒤에야 잡았다.
#   교훈: 이 시스템의 실패 모드는 '안 도는 것'이 아니라 '돌았다는데 결과가 없는 것'.
# ─────────────────────────────────────────────────────────────────────────────

def _mk_db(tmp_path, cal_max, mine_max):
    import sqlite3
    p = tmp_path / "t.db"
    con = sqlite3.connect(str(p))
    con.execute("CREATE TABLE korea_stocks (date TEXT)")
    con.execute("CREATE TABLE supply_demand (date TEXT)")
    con.execute("INSERT INTO korea_stocks VALUES (?)", [cal_max])
    if mine_max:
        con.execute("INSERT INTO supply_demand VALUES (?)", [mine_max])
    con.commit()
    return con


def _gaps():
    import importlib.util
    p = os.path.join(os.path.dirname(OUTPUTS), "Stock_AI_Project",
                     "src", "collector", "gaps.py")
    spec = importlib.util.spec_from_file_location("gaps_mod", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_assert_fresh_passes_when_current(tmp_path):
    g = _gaps()
    con = _mk_db(tmp_path, "2026-08-28", "2026-08-28")
    assert g.assert_fresh(con, "supply_demand") is True


def test_assert_fresh_exits_nonzero_when_stale(tmp_path):
    """정체를 성공으로 보고하면 스케줄러가 사고를 못 본다 — exit 1 이어야 한다."""
    g = _gaps()
    con = _mk_db(tmp_path, "2026-08-28", "2026-08-21")
    with pytest.raises(SystemExit) as ei:
        g.assert_fresh(con, "supply_demand")
    assert ei.value.code == 1


def test_assert_fresh_fails_open_on_query_error(tmp_path):
    """감시 로직이 수집을 막아선 안 된다 — 판정 불가는 통과."""
    import sqlite3
    g = _gaps()
    con = sqlite3.connect(":memory:")          # 테이블 자체가 없음
    assert g.assert_fresh(con, "supply_demand") is True


def test_every_collected_table_is_watched():
    """매일 수집하는 테이블은 전부 watchdog 감시 목록에 있어야 한다.

    foreign_ratio 가 수집 작업 8개 중 유일하게 빠져 있었다(2026-08-29 발견).
    korea_indicators 가 빠져 있던 것(08-20)과 같은 구멍이다.
    """
    import inspect
    import re
    import watchdog as wd

    watched = set(re.findall(r'\("(\w+)", "\w+", \d+',
                             inspect.getsource(wd.check_data)))
    for t in ("korea_stocks", "supply_demand", "korea_indicators",
              "foreign_ratio", "credit_balance", "macro_indicators", "news"):
        assert t in watched, f"{t} 이 watchdog 데이터 신선도 감시에서 빠졌다"


# ─────────────────────────────────────────────────────────────────────────────
# 테스트가 바깥으로 알림을 보내지 않는다 — 2026-08-29
#   실사고: AI 파이프라인(ci_gate → pytest)이 돌 때마다 테스트가 만든 가짜 상황
#   3건이 텔레그램으로 발송됐다(가짜 종목 444444, 일부러 깨뜨린 kill_switch.json 등).
#   사용자가 진짜 사고와 구분할 수 없었고, 알림 피로를 만들었다.
#   conftest.py 의 autouse fixture 로 세션 전체를 봉인했고, 여기서 그 계약을 못박는다.
# ─────────────────────────────────────────────────────────────────────────────

def test_notifications_are_sealed_during_tests(captured_notifications):
    """테스트 중 알림은 포착만 되고 밖으로 나가지 않아야 한다."""
    import notifier
    notifier.safe_send("테스트 발송 시도")
    assert captured_notifications and "테스트 발송 시도" in captured_notifications[-1]
    # 실제 전송 함수가 아니라 봉인된 대체 함수여야 한다
    assert notifier.safe_send.__name__ == "<lambda>", \
        "notifier 가 봉인되지 않았다 — conftest 의 autouse fixture 확인"


def test_conftest_seals_without_per_test_optin():
    """봉인은 autouse 여야 한다 — '테스트마다 막기'는 반드시 하나를 빠뜨린다."""
    src = open(os.path.join(OUTPUTS, "tests", "conftest.py"), encoding="utf-8").read()
    assert "autouse=True" in src and 'scope="session"' in src, \
        "알림 봉인이 autouse/session 이 아니면 새 테스트에서 또 새어 나간다"
    assert "notifier.safe_send" in src and "notifier.send" in src, \
        "safe_send 와 send 를 모두 막아야 한다"


# ─────────────────────────────────────────────────────────────────────────────
# import 부수효과 봉인 — 2026-08-29 (전수 점검에서 발견)
#   daily_audit.py 가 모듈 레벨에서 전체 감사를 실행하고 텔레그램까지 보냈다.
#   즉 **import 만 해도** 감사가 돌고 알림이 나갔다(점검 스크립트가 실제로 유발).
#   부수효과가 있는 코드는 import 시점이 아니라 호출 시점에 돌아야 한다.
# ─────────────────────────────────────────────────────────────────────────────

def test_importing_modules_sends_no_notification(captured_notifications):
    """주요 모듈을 import 하는 것만으로 알림이 나가면 안 된다."""
    import importlib
    for m in ("daily_audit", "watchdog", "kill_switch", "market_calendar",
              "factor_scorer", "strength_logger"):
        importlib.import_module(m)
    assert not captured_notifications, (
        f"import 만으로 알림이 발생했다: {captured_notifications[:2]}")


def test_daily_audit_has_main_guard():
    """감사 본문은 main() 안에 있고 __main__ 가드로만 실행돼야 한다."""
    import daily_audit
    assert hasattr(daily_audit, "main"), "daily_audit.main() 이 없다"
    src = open(os.path.join(OUTPUTS, "daily_audit.py"), encoding="utf-8").read()
    assert '__name__ == "__main__"' in src, "__main__ 가드가 없다"


# ─────────────────────────────────────────────────────────────────────────────
# 야후 티커 표기 — 2026-08-29
#   fdr.StockListing('S&P500') 이 클래스주를 구분자 없이 준다(BRKB, BFB).
#   야후 차트 API 는 하이픈 표기를 써서 404 로 영구 실패했다 —
#   매일 3회 재시도 x 2종목 = 6회 헛호출 + 크래시 2건이 알림에서 진짜 에러를 가렸다.
# ─────────────────────────────────────────────────────────────────────────────

def test_us_class_share_tickers_are_normalized():
    import importlib.util
    p = os.path.join(os.path.dirname(OUTPUTS), "Stock_AI_Project",
                     "src", "collector", "main_collector.py")
    src = open(p, encoding="utf-8").read()
    assert '"BRKB": "BRK-B"' in src and '"BFB":  "BF-B"' in src, \
        "클래스주 티커 매핑이 사라졌다 — 야후 404 가 재발한다"
    assert "_fetch_symbol(ticker, market)" in src, \
        "조회 시점에 교정이 적용되지 않는다"
    # 저장은 원래 ticker 로 해야 한다(교정은 조회에만)
    assert "df['ticker'] = ticker" in src, \
        "교정된 심볼로 저장하면 DB 티커가 어긋난다"


# ─────────────────────────────────────────────────────────────────────────────
# 작업 스케줄러 결과 감시 — 2026-08-30 신설
#   실사고: \KIS_Monthly 가 존재하지 않는 monthly_xlsx_builder.py 를 실행하도록
#   등록돼 3개월간 실패만 반복했는데 아무도 몰랐다. 종전 감시는 전부 '결과물'을
#   봤기 때문에, 결과물이 없는 작업은 감시 자체가 불가능했다.
# ─────────────────────────────────────────────────────────────────────────────

_BS = chr(92)


def _task(path, state="Ready", result=0, exec_line="", core=None, last="2026-08-29 09:00"):
    return {"path": path, "state": state, "result": result, "exec": exec_line,
            "core": (path.startswith(_BS + "StockAI") if core is None else core),
            "last": last}


def test_task_missing_targets_finds_ghost_in_arguments():
    r"""실행 파일이 아니라 **인자 쪽** 경로가 없는 경우까지 잡아야 한다.

    \KIS_Monthly 의 실행 파일은 cmd 였다. 실행 파일만 봤으면 사고를 놓쳤다.
    """
    import watchdog as w
    d = _BS
    ghost = f"cmd /c cd /d C:{d}fin{d}outputs && py -3.11 C:{d}fin{d}nope_xyz.py"
    assert w._task_missing_targets(ghost) == [f"C:{d}fin{d}nope_xyz.py"]


def test_task_missing_targets_accepts_existing_and_quoted():
    import watchdog as w
    d = _BS
    real = os.path.join(OUTPUTS, "watchdog.py")
    assert w._task_missing_targets(real + " --daily") == []
    # 따옴표로 감싼 공백 포함 경로도 인식해야 한다
    assert w._task_missing_targets(f'"C:{d}No Such Dir{d}x.exe" arg') == [
        f"C:{d}No Such Dir{d}x.exe"]
    assert w._task_missing_targets("") == []
    assert w._task_missing_targets(None) == []


def test_task_check_is_quiet_when_everything_is_healthy(monkeypatch):
    import watchdog as w
    monkeypatch.setattr(w, "_on_windows", lambda: True)   # 판정 로직은 OS 무관 — 리눅스에서도 검증
    real = os.path.join(OUTPUTS, "watchdog.py")
    tasks = [_task(_BS + "StockAI" + _BS + "Watchdog", exec_line=real),
             _task(_BS + "KIS_EOD", exec_line=real)]
    monkeypatch.setattr(w, "_query_scheduled_tasks", lambda: (tasks, None))
    rs = w.check_scheduled_tasks()
    assert len(rs) == 1 and rs[0][2] is True, rs


def test_task_check_flags_disabled_core_but_not_legacy(monkeypatch):
    """StockAI 폴더 작업이 꺼지면 경보. 루트 KIS_* 에는 의도적으로 꺼둔 레거시가 있다."""
    import watchdog as w
    monkeypatch.setattr(w, "_on_windows", lambda: True)   # 판정 로직은 OS 무관 — 리눅스에서도 검증
    real = os.path.join(OUTPUTS, "watchdog.py")
    monkeypatch.setattr(w, "_query_scheduled_tasks", lambda: ([
        _task(_BS + "KIS_KiwoomSell", state="Disabled", result=1, exec_line=real),
    ], None))
    assert all(r[2] for r in w.check_scheduled_tasks()), "레거시 비활성은 경보 대상이 아니다"

    monkeypatch.setattr(w, "_query_scheduled_tasks", lambda: ([
        _task(_BS + "StockAI" + _BS + "KiwoomTraderAM", state="Disabled", exec_line=real),
    ], None))
    bad = [r for r in w.check_scheduled_tasks() if not r[2]]
    assert len(bad) == 1 and "KiwoomTraderAM" in bad[0][3], bad


def test_task_check_benign_result_codes_are_not_failures(monkeypatch):
    """실행 중/미실행/중복방지는 실패가 아니다 — 좁게 잡으면 매일 오탐이 뜬다."""
    import watchdog as w
    monkeypatch.setattr(w, "_on_windows", lambda: True)   # 판정 로직은 OS 무관 — 리눅스에서도 검증
    real = os.path.join(OUTPUTS, "watchdog.py")
    for rc in (0, 267009, 267011, 267014, 2147750687):
        monkeypatch.setattr(w, "_query_scheduled_tasks", lambda: (
            [_task(_BS + "StockAI" + _BS + "X", result=rc, exec_line=real)], None))
        assert all(r[2] for r in w.check_scheduled_tasks()), f"rc={rc} 를 실패로 오판"
    for rc in (1, 2, 2147943467):
        monkeypatch.setattr(w, "_query_scheduled_tasks", lambda: (
            [_task(_BS + "StockAI" + _BS + "X", result=rc, exec_line=real)], None))
        bad = [r for r in w.check_scheduled_tasks() if not r[2]]
        assert bad and str(rc) in bad[0][3], f"rc={rc} 를 놓침"


def test_task_check_never_fails_silently(monkeypatch):
    """조회 자체가 실패하면 **조용히 넘어가면 안 된다**.

    이 점검이 침묵하면 이 점검을 만든 이유가 그대로 사라진다.
    """
    import watchdog as w
    monkeypatch.setattr(w, "_on_windows", lambda: True)   # 판정 로직은 OS 무관 — 리눅스에서도 검증
    monkeypatch.setattr(w, "_query_scheduled_tasks", lambda: (None, "rc=1 Access is denied"))
    bad = [r for r in w.check_scheduled_tasks() if not r[2]]
    assert len(bad) == 1 and "읽지 못" in bad[0][3], bad

    monkeypatch.setattr(w, "_query_scheduled_tasks", lambda: ([], None))
    bad = [r for r in w.check_scheduled_tasks() if not r[2]]
    assert len(bad) == 1 and "하나도 없" in bad[0][3], bad


def test_task_check_weekly_pipeline_failure_cleared_by_later_manual_run(monkeypatch, tmp_path):
    """[§126] 03:00 정기 실행이 실패해도, 그 뒤 수동 재실행이 완주했으면 경보가 아니다.
    작업 스케줄러의 마지막 결과는 다음 일요일까지 rc=1 로 남는다 — 이걸로 매일 경보하면 이미 해결된 일이다(12-14 오경보)."""
    import watchdog as w
    monkeypatch.setattr(w, "_on_windows", lambda: True)
    monkeypatch.setattr(w, "_LOGS", str(tmp_path))
    real = os.path.join(OUTPUTS, "watchdog.py")
    pipe = _task(_BS + "StockAI" + _BS + "AIPipeline", result=1, exec_line=real, last="2026-12-13 03:00")
    monkeypatch.setattr(w, "_query_scheduled_tasks", lambda: ([pipe], None))
    (tmp_path / "ai_pipeline_20261213_0300.log").write_text("... FAILED at step preflight", encoding="utf-8")
    bad = [r for r in w.check_scheduled_tasks() if not r[2]]
    assert bad and "AIPipeline" in bad[0][3], "재실행 전에는 경보"
    (tmp_path / "ai_pipeline_20261213_0936.log").write_text("[11] done\nAI pipeline DONE", encoding="utf-8")
    rs = w.check_scheduled_tasks()
    assert all(r[2] for r in rs) and "12-13 09:36 재실행 완주" in rs[0][3], rs
    # 재실행이 끝 표시 없이 멈췄으면 여전히 경보
    (tmp_path / "ai_pipeline_20261213_0936.log").write_text("[5] ...", encoding="utf-8")
    assert [r for r in w.check_scheduled_tasks() if not r[2]]
    # 같은 rc=1 이라도 다른 작업은 그대로 경보(파이프라인 완주 로그로 덮지 않는다)
    (tmp_path / "ai_pipeline_20261213_0936.log").write_text("AI pipeline DONE", encoding="utf-8")
    other = _task(_BS + "StockAI" + _BS + "KiwoomTraderAM", result=1, exec_line=real, last="2026-12-13 03:00")
    monkeypatch.setattr(w, "_query_scheduled_tasks", lambda: ([other], None))
    bad = [r for r in w.check_scheduled_tasks() if not r[2]]
    assert bad and "KiwoomTraderAM" in bad[0][3]


def test_task_query_is_locale_independent():
    """schtasks CSV 헤더는 로캘에 따라 번역된다 — 헤더 이름에 의존하면 안 된다.

    2026-10-28 PC 이관 후 언어팩이 다르면 조용히 깨질 자리다.
    감시 코드가 조용히 깨지는 건 감시가 없는 것보다 나쁘다.
    """
    src = open(os.path.join(OUTPUTS, "watchdog.py"), encoding="utf-8").read()
    i = src.find("def _query_scheduled_tasks")
    j = src.find("def _task_missing_targets")
    body = src[i:j]
    assert "Get-ScheduledTask" in body, "로캘 독립 API 를 쓰지 않는다"
    for banned in ("마지막 결과", "실행할 작업", "Last Result", "Task To Run", "/fo", "csv"):
        assert banned not in body, f"로캘 의존 CSV 헤더에 기대고 있다: {banned}"


# ─────────────────────────────────────────────────────────────────────────────
# 진입점 __main__ 전수 — 2026-09-04 (실사고 회귀 방지)
#   08-29 패치가 supply_demand.py 파일 끝의 _parse_args/__main__ 을 통째로 날렸다.
#   `python -m src.collector.supply_demand` 가 **모듈만 import 하고 1초 만에 종료**했고,
#   스케줄러는 매일 '✔ 완료'로 기록했다. 수급이 6일간 고착됐고, 강도 질량의 27.5%를
#   차지하는 korea_indicators 가 파생으로 함께 멈춰 최대 강도가 5.7대→4.2대로 내려앉아
#   매수가 조용히 0건이 됐다.
#   → 실행되는 파일에 __main__ 이 있는지는 **기계가 지켜야 한다**.
# ─────────────────────────────────────────────────────────────────────────────

def _entrypoint_targets():
    import glob as _glob
    import re as _re
    root = os.path.dirname(OUTPUTS)
    targets, bs = set(), chr(92)
    sched = os.path.join(root, "Stock_AI_Project", "scheduler.py")
    if os.path.exists(sched):
        s = open(sched, encoding="utf-8").read()
        for m in _re.findall(r'"-m",\s*"([\w.]+)"', s):
            targets.add(("module", m))
        for m in _re.findall(r'"([\w./' + bs + r'-]+\.py)"', s):
            targets.add(("file", m))
    for b in _glob.glob(os.path.join(OUTPUTS, "*.bat")):
        t = open(b, "rb").read().decode("utf-8", "replace")
        for m in _re.findall(r'([A-Za-z0-9_.' + bs + r'/:-]+\.py)', t):
            targets.add(("file", m))
        for m in _re.findall(r'-m\s+([\w.]+)', t):
            targets.add(("module", m))
    return targets, root


def test_every_entrypoint_has_main_guard():
    """스케줄러/bat 가 실행하는 모든 파일에 __main__ 이 있어야 한다.

    없으면 import 만 되고 **아무것도 안 하면서 exit 0** 이다 — 가장 조용한 실패.
    """
    targets, root = _entrypoint_targets()
    checked, bad = 0, []
    for kind, name in sorted(targets):
        if kind == "module":
            p = os.path.join(root, "Stock_AI_Project",
                             name.replace(".", os.sep) + ".py")
        else:
            base = name.replace(chr(92), "/").split("/")[-1]
            p = next((q for q in (os.path.join(OUTPUTS, base),
                                  os.path.join(root, "Stock_AI_Project", base))
                      if os.path.exists(q)), None)
        if not p or not os.path.exists(p):
            continue                      # 존재하지 않는 경로는 판정 대상 아님
        checked += 1
        if "__main__" not in open(p, encoding="utf-8", errors="replace").read():
            bad.append(os.path.relpath(p, root))
    assert checked >= 20, f"진입점을 {checked}개밖에 못 찾았다 — 탐지가 깨졌다"
    assert not bad, f"__main__ 없는 실행 대상(import 만 되고 아무것도 안 함): {bad}"


def test_supply_demand_checks_freshness_on_every_exit_path():
    """정체 검증은 성공 경로가 아니라 **종료 경로**에 있어야 한다.

    종전엔 assert_fresh 가 run() 맨 끝에 있어, 토큰 실패 같은 조기 return 에서는
    아예 실행되지 않았다 — 막으려던 그 조용한 실패를 그대로 통과시켰다.
    """
    p = os.path.join(os.path.dirname(OUTPUTS), "Stock_AI_Project",
                     "src", "collector", "supply_demand.py")
    src = open(p, encoding="utf-8").read()
    i = src.find('if __name__ == "__main__":')
    assert i != -1, "__main__ 가드가 없다"
    assert "assert_fresh" in src[i:], "정체 검증이 종료 경로에 없다"
    assert "sys.exit(1)" in src[i:], "실패가 exit 0 으로 보고된다"
    body = src[src.find("def run("):i]
    assert "return False" in body, "조기 종료가 실패로 표현되지 않는다"


# ─────────────────────────────────────────────────────────────────────────────
# KIS 토큰 만료 — 2026-09-04
#   KIS 는 만료 토큰에 401 이 아니라 **HTTP 500** 을 준다. 상태코드만 보면
#   '서버 장애'로 오분류되어 같은 만료 토큰으로 재시도만 반복하다 포기한다.
# ─────────────────────────────────────────────────────────────────────────────

class _FakeResp:
    def __init__(self, status, payload):
        self.status_code, self._p = status, payload

    def json(self):
        if self._p is None:
            raise ValueError("not json")
        return self._p


def test_token_error_is_detected_from_body_not_status():
    import kis_trader as kt
    expired = _FakeResp(500, {"rt_cd": "1", "msg_cd": "EGW00123",
                              "msg1": "기간이 만료된 token 입니다."})
    assert kt._is_token_error(expired)
    assert "EGW00123" in kt._kis_msg(expired)
    # 진짜 서버 장애는 토큰 오류가 아니다 — 재발급으로 풀리지 않는다
    outage = _FakeResp(500, {"rt_cd": "1", "msg_cd": "EGW00999", "msg1": "일시 오류"})
    assert not kt._is_token_error(outage)
    assert not kt._is_token_error(_FakeResp(500, None))     # 본문이 JSON 이 아님
    assert kt._kis_msg(_FakeResp(500, None))                # 그래도 문구는 나와야 한다


def _order_harness(monkeypatch, replies):
    """KISMockClient._order 를 가짜 응답 열로 돌린다 → (결과 또는 예외, 전송 횟수, 토큰 재발급 횟수)."""
    import kis_trader as kt
    sent, inval = [], []
    seq = list(replies)

    def fake_post(*a, **k):
        sent.append(1)
        return seq.pop(0)

    monkeypatch.setattr(kt.requests, "post", fake_post)
    monkeypatch.setattr(kt.time, "sleep", lambda s: None)
    c = kt.KISMockClient()
    monkeypatch.setattr(c, "_hdrs", lambda *a, **k: {})
    monkeypatch.setattr(c, "_hashkey", lambda body: "")
    monkeypatch.setattr(c, "invalidate_token", lambda: inval.append(1))
    try:
        out = c._order("VTTC0801U", "000001", 1, "매도")
    except Exception as e:      # noqa: BLE001
        out = e
    return out, len(sent), len(inval)


class _OkResp(_FakeResp):
    def raise_for_status(self):
        pass


_OK = {"rt_cd": "0", "output": {"odno": "0000123"}}
_RATE = {"rt_cd": "1", "msg_cd": "EGW00201", "msg1": "초당 거래건수를 초과하였습니다."}
_TOKEN = {"rt_cd": "1", "msg_cd": "EGW00123", "msg1": "기간이 만료된 token 입니다."}
_OUTAGE = {"rt_cd": "1", "msg_cd": "EGW00999", "msg1": "일시 오류"}


def test_order_retries_rate_limit_then_succeeds(monkeypatch):
    """[2026-11-21] 초당 한도는 게이트웨이 거부(미접수 확실) → 재전송. 11-20 손절 유실 회귀."""
    out, n, _ = _order_harness(monkeypatch, [_OkResp(500, _RATE), _OkResp(500, _RATE),
                                             _OkResp(200, _OK)])
    assert out == "0000123" and n == 3


def test_order_rate_limit_retry_is_capped(monkeypatch):
    import kis_trader as kt
    out, n, _ = _order_harness(monkeypatch, [_OkResp(500, _RATE)] * 10)
    assert isinstance(out, kt.requests.exceptions.HTTPError)
    assert n == 1 + kt._RATE_RETRY_MAX, "초당 한도 재전송이 상한을 넘는다"


def test_order_does_not_retry_unknown_5xx(monkeypatch):
    """일반 5xx 는 접수 여부를 모른다 — 재전송하면 이중주문. 한 번만 보내야 한다."""
    import kis_trader as kt
    out, n, inval = _order_harness(monkeypatch, [_OkResp(500, _OUTAGE)] * 5)
    assert isinstance(out, kt.requests.exceptions.HTTPError) and n == 1 and inval == 0


def test_order_token_retry_is_once(monkeypatch):
    import kis_trader as kt
    out, n, inval = _order_harness(monkeypatch, [_OkResp(500, _TOKEN)] * 5)
    assert isinstance(out, kt.requests.exceptions.HTTPError)
    assert n == 2 and inval == 1, "토큰 재발급 재전송이 1회를 넘는다"
    out, n, inval = _order_harness(monkeypatch, [_OkResp(500, _TOKEN), _OkResp(200, _OK)])
    assert out == "0000123" and n == 2


def test_order_buy_and_sell_share_retry_path():
    """매수/매도가 같은 경로를 쓰는지 — 한쪽만 고치면 다른 쪽이 남는다."""
    import inspect
    import kis_trader as kt
    for fn in (kt.KISMockClient.order_buy, kt.KISMockClient.order_sell):
        assert "_order(" in inspect.getsource(fn)


def test_token_cache_lifetime_is_capped():
    """KIS 가 expires_in 보다 먼저 만료시킨다 — 로컬 신뢰 수명을 잘라둔다."""
    src = open(os.path.join(OUTPUTS, "kis_trader.py"), encoding="utf-8").read()
    assert "12 * 3600" in src, "토큰 신뢰 수명 상한이 사라졌다"
    assert "def invalidate_token" in src, "토큰 폐기 경로가 없다"


# ─────────────────────────────────────────────────────────────────────────────
# 잔고조회 타임아웃 — 2026-09-04
#   실측: 한산한 장중 응답 평균 5.73초 / 최대 6.49초. 종전 timeout=15 는 2.6배뿐이라
#   마감 동시호가에 그대로 넘겼다(08-11/12/14/21/26, 09-01/03 ReadTimeout 대부분 15:21).
#   만기청산은 15:30 마감시한이 있어 '총 대기 예산'이 늘어나면 안 된다.
# ─────────────────────────────────────────────────────────────────────────────

def test_expire_path_waits_longer_per_attempt():
    import kis_trader as kt
    assert kt.BALANCE_TIMEOUT >= 20, "기본 타임아웃이 측정 기준선(5.7초) 대비 너무 얇다"
    assert kt.BALANCE_TIMEOUT_EXPIRE > kt.BALANCE_TIMEOUT, \
        "만기청산 경로가 기본보다 오래 기다리지 않는다"


def test_expire_path_total_budget_stays_within_close_deadline():
    """마감시한 방어 — 시도횟수 x 타임아웃 + 백오프가 커지면 15:30 을 놓친다.

    종전(15s x 6 + 백오프 30s = 120초)과 비슷한 예산을 유지해야 한다.
    누군가 나중에 '더 끈질기게' 하려고 횟수를 늘리면 이 테스트가 막는다.
    """
    import inspect
    import re as _re
    import kis_trader as kt
    src = inspect.getsource(kt.cmd_sell)
    m = _re.search(r"_bal_tries\s*=\s*(\d+)", src)
    assert m, "_bal_tries 를 찾지 못했다"
    tries = int(m.group(1))
    backoff = sum(2 * (i + 1) for i in range(tries - 1))
    worst = tries * kt.BALANCE_TIMEOUT_EXPIRE + backoff
    assert worst <= 140, (
        f"만기청산 최악 소요 {worst}초 — 15:21 시작 시 재시도 여유가 사라진다")
    # 실제 대기시간(타임아웃 합)은 종전 90초(15x6)보다 늘어야 한다
    assert tries * kt.BALANCE_TIMEOUT_EXPIRE >= 120, \
        "느린 서버를 기다리는 총 시간이 종전보다 줄었다"


def test_get_balance_accepts_timeout_override():
    import inspect
    import kis_trader as kt
    sig = inspect.signature(kt.KISMockClient.get_balance)
    assert "timeout" in sig.parameters, "호출측이 타임아웃을 정할 수 없다"
    src = inspect.getsource(kt.KISMockClient.get_balance)
    assert "timeout or BALANCE_TIMEOUT" in src, "기본값이 상수에서 오지 않는다"
    assert "timeout=15" not in src, "하드코딩된 15초가 남아 있다"


# ─────────────────────────────────────────────────────────────────────────────
# 전섹터 지표 커버리지 감시 — 2026-09-04
#   korea_indicators 는 '날짜'는 최신이어도 '종목 수'가 붕괴할 수 있다(1344→11).
#   indicators 를 인자 없이 돌리면 active_sector 한 섹터만 갱신, 전섹터는 주간만.
#   08-30 주간 갱신 실패로 마지막 full 이 08-28 고착 → 강도 -0.35(폴백이라 소폭).
#   기존 감시는 최신 날짜만 봐서 이 붕괴를 놓쳤다. 종목 수를 보는 점검을 넣는다.
# ─────────────────────────────────────────────────────────────────────────────

def _indicator_db(rows):
    """rows: [(date_str, n_tickers), ...] 로 인메모리 korea_indicators 를 만든다."""
    import sqlite3
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE korea_indicators (date TEXT, ticker TEXT)")
    for d, n in rows:
        con.executemany("INSERT INTO korea_indicators VALUES (?, ?)",
                        [(d, f"{i:06d}") for i in range(n)])
    con.commit()
    return con


def _bdays_ago(n):
    """오늘로부터 n 영업일 전 날짜(YYYYMMDD). 테스트를 오늘 기준으로 고정.

    [2026-10-12] 휴장일도 제외 — 워치독 _age_bdays 가 krx_holidays.txt 를 반영하게 된 뒤
    (10-09), 주말만 빼는 이 헬퍼와 기준이 어긋나 '창 안에 공휴일이 2개'인 날(10-12: 10-05·10-09)
    8영업일 전 = 워치독 기준 6영업일이 되어 테스트가 날짜에 따라 깨졌다. 같은 달력을 쓴다."""
    import numpy as np
    from datetime import date
    import watchdog as w
    hol = [f"{h[:4]}-{h[4:6]}-{h[6:8]}" for h in w._HOLIDAYS]
    d = np.busday_offset(date.today(), -n, roll="backward", holidays=hol)
    return str(d).replace("-", "")


def test_indicator_coverage_ok_when_recent_full(monkeypatch):
    import watchdog as w
    con = _indicator_db([(_bdays_ago(0), 1344), (_bdays_ago(1), 1344)])
    monkeypatch.setattr(w, "_open_db", lambda: con)
    out = w.check_indicator_coverage()
    assert len(out) == 1 and out[0][2] is True, out


def test_indicator_coverage_flags_stale_full(monkeypatch):
    """최신 날짜는 갱신되지만(11종목) 마지막 full 이 오래되면 경고 — 이번 사고 재현."""
    import watchdog as w
    rows = [(_bdays_ago(i), 11) for i in range(0, 8)]      # 최근 8영업일 은행만 11종목
    rows.append((_bdays_ago(8), 1344))                      # 마지막 full 은 8영업일 전
    con = _indicator_db(rows)
    monkeypatch.setattr(w, "_open_db", lambda: con)
    out = w.check_indicator_coverage()
    assert len(out) == 1 and out[0][2] is False, out
    assert "영업일째 미갱신" in out[0][3]


def test_indicator_coverage_partial_within_grace_is_ok(monkeypatch):
    """주간 갱신 정상 주기(full 5영업일 전 + 이후 partial)는 통과해야 한다(오탐 방지)."""
    import watchdog as w
    rows = [(_bdays_ago(i), 11) for i in range(0, 5)]      # 최근 5일 partial
    rows.append((_bdays_ago(5), 1344))                      # 5영업일 전 full → STALE 6 이내
    con = _indicator_db(rows)
    monkeypatch.setattr(w, "_open_db", lambda: con)
    out = w.check_indicator_coverage()
    assert out[0][2] is True, out


def test_indicator_coverage_flags_total_absence(monkeypatch):
    """전섹터 갱신이 최근 15일 내 한 번도 없으면 경고."""
    import watchdog as w
    con = _indicator_db([(_bdays_ago(i), 11) for i in range(0, 15)])
    monkeypatch.setattr(w, "_open_db", lambda: con)
    out = w.check_indicator_coverage()
    assert out[0][2] is False and "전섹터" in out[0][3]


def test_exit_fail_days_counts_only_real_sell_failures(monkeypatch, tmp_path):
    """[2026-11-21] 11-19(수능 장시작전)·11-20(초당한도+정지 안내문 인용)이 '이틀 연속
    청산 실패'로 집계돼 정지 스위치가 걸린 회귀. 진짜 매도 실패 줄만 세야 한다."""
    import watchdog as w
    logs, out_logs = tmp_path / "logs", tmp_path / "out_logs"
    logs.mkdir()
    out_logs.mkdir()
    (logs / "kis_trader_20261119_0900.log").write_text(
        "  [실패] 159010 아스플로: 매도 오류: 모의투자 장시작전 입니다.\n"
        "⚠ [KIS] 청산 실패 1건 — 계획 밖 보유 연장\n", encoding="utf-8")
    (logs / "kis_trader_20261120_0900.log").write_text(
        "  [실패] 159010 아스플로: 500 EGW00201 초당 거래건수를 초과하였습니다. (매도)\n"
        "⚠ [KIS] 청산 실패 1건 — 계획 밖 보유 연장\n"
        "  사유: … 20261119 sell 아스플로 — 매도 오류: 모의투자 장시작전 입니다.\n",
        encoding="utf-8")
    (out_logs / "kiwoom_20261119.log").write_text(
        "  [실패] 293490 카카오게임즈 익절지정가: 거부 (RC4057:모의투자 장시작전)\n",
        encoding="utf-8")
    (logs / "kis_trader_20261118_0900.log").write_text(
        "  [실패] 000001 테스트: 매도 오류: 주문가능수량이 부족합니다\n", encoding="utf-8")
    (out_logs / "kiwoom_20261117.log").write_text(
        "    [실패] 000002 매수만실패: 매수 거부: return_code=20\n", encoding="utf-8")
    monkeypatch.setattr(w, "_LOGS", str(logs))
    monkeypatch.setattr(w, "_OUT_LOGS", str(out_logs))
    assert w._exit_fail_days() == 1          # 11-18 진짜 매도 실패만


def test_indicator_coverage_does_not_trip_kill_switch(monkeypatch, tmp_path):
    """강도 열화는 '안전한 방향'(매수 스킵)이라 신규매수를 정지시키면 안 된다."""
    import watchdog as w
    # check_kill_switch 는 account_blocked/trade_kis/trade_kiwoom 세 키만 본다
    rows = [("indicator_cov", "전섹터 지표", False, "전섹터 지표가 9영업일째 미갱신")]
    import kill_switch as ks
    # [2026-11-21] 격리 — 종전엔 실제 db/kill_switch.json 과 실제 로그를 읽어서,
    # 실로그에 청산 실패가 있으면 이 테스트가 **운영 정지 스위치를 걸었다**(11-21 실측).
    monkeypatch.setattr(ks, "STATE_PATH", str(tmp_path / "kill_switch.json"))
    monkeypatch.setattr(w, "_exit_fail_days", lambda *a, **k: 0)
    on, _st, _err = ks.status()
    out = w.check_kill_switch(rows)
    on2, _st2, _err2 = ks.status()
    assert on == on2, "지표 커버리지 경고가 kill_switch 를 건드렸다"


# ──────────────────────────────────────────────────────────────────────────
# [2026-09-16] 계좌 주문불가 판정을 '문구'가 아니라 '주문 결과'로 — 실사고 회귀
#   09-16 키움 모의계좌가 09-08 초기화되며 '개인공매도이수전용'으로 바뀌어 매수가
#   RC5006 으로 거부됐다. 종전 판정은 문구 화이트리스트 5개였고 이 문구는 없어서
#   워치독이 "정상 16/16"을 찍었다 — 강도 5.76 통과 종목을 못 산 날인데도.
#   화이트리스트는 증권사가 문구를 바꾸면 반드시 뚫린다. 결과로 봐야 한다.
# ──────────────────────────────────────────────────────────────────────────
_LEDGER_HEAD = "time,side,code,name,strategy,qty,price,order_type,ok,order_no,msg\n"


def _wd_env(tmp_path, monkeypatch, dates, ledgers):
    """워치독을 임시 디렉토리로 격리. ledgers: {(broker,date): [csv 행 문자열]}"""
    import watchdog as w
    (tmp_path / "logs").mkdir()
    (tmp_path / "db" / "kiwoom").mkdir(parents=True)
    for d in dates:                                   # 거래일 달력 = 트레이더 로그
        (tmp_path / "logs" / f"kiwoom_{d}.log").write_text("run", encoding="utf-8")
    for (broker, d), rows in ledgers.items():
        name = "orders" if broker == "kiwoom" else "kis_orders"
        (tmp_path / "db" / "kiwoom" / f"{name}_{d}.csv").write_text(
            _LEDGER_HEAD + "".join(rows), encoding="utf-8-sig")
    monkeypatch.setattr(w, "_HERE", str(tmp_path))
    monkeypatch.setattr(w, "_LOGS", str(tmp_path / "logs"))
    monkeypatch.setattr(w, "_KIWOOM_DIR", str(tmp_path / "db" / "kiwoom"))
    monkeypatch.setattr(w, "_RETIRED", set())         # [§148] 이 판정 로직 자체를 시험(모의계좌 종료와 무관하게)
    return w


def test_account_blocked_catches_unknown_rejection_phrase(tmp_path, monkeypatch):
    """실사고 재현: 처음 보는 거부 문구여도 '시도 전부 실패'면 잡아야 한다."""
    # 해결 선언(kill_switch 해제) 필터가 실제 런타임 상태를 타지 않도록 고정한다
    import kill_switch as _ks
    monkeypatch.setattr(_ks, "status", lambda *a, **k: (False, {}, None))
    rej = ("09:00:05,buy,214370,케어젠,rsi_reversal,23,41250,3,False,,"
           "매수 거부: return_code=20 [2000](RC5006:모의투자 개인공매도이수전용 계좌입니다.)\n")
    w = _wd_env(tmp_path, monkeypatch, ["20260914", "20260915", "20260916"],
                {("kiwoom", "20260916"): [rej]})
    out = w.check_account_blocked(3)
    assert out[0][2] is False, "새 거부 문구를 놓쳤다(종전 화이트리스트 버그 재발)"
    assert "전부 실패" in out[0][3]


def test_account_blocked_ignores_rate_limit_429(tmp_path, monkeypatch):
    """HTTP 429(초당 주문한도)는 계좌 사고가 아니다 — 오경보 금지."""
    rows = ["09:01:05,buy,320000,한울반도체,high_52w_filt,41,23200,3,True,0006143,\n",
            "09:01:05,buy,067290,JW신약,high_52w_filt,314,3105,3,False,,"
            "API Error (HTTP 429): Unknown error\n"]
    w = _wd_env(tmp_path, monkeypatch, ["20260914", "20260915", "20260916"],
                {("kiwoom", "20260916"): rows})
    out = w.check_account_blocked(3)
    assert out[0][2] is True, f"429 를 계좌 사고로 오판했다: {out[0][3]}"


def test_account_blocked_429_only_no_success_is_not_alarm(tmp_path, monkeypatch):
    """성공 0건이라도 실패가 전부 429 면 계좌 사고가 아니다(06-30 실사례)."""
    rows = ["15:21:06,sell,058610,에스피지,rsi_reversal,12,0,3,False,,"
            "API Error (HTTP 429): Unknown error\n"]
    w = _wd_env(tmp_path, monkeypatch, ["20260914", "20260915", "20260916"],
                {("kiwoom", "20260916"): rows})
    out = w.check_account_blocked(3)
    assert out[0][2] is True, f"429 전용 실패로 오경보: {out[0][3]}"


def test_account_blocked_quiet_days_are_ok(tmp_path, monkeypatch):
    """주문 자체가 0건인 날(강도 미달로 안 산 날)은 정상이어야 한다."""
    w = _wd_env(tmp_path, monkeypatch, ["20260914", "20260915", "20260916"], {})
    out = w.check_account_blocked(3)
    assert out[0][2] is True, f"주문 0건을 사고로 오판: {out[0][3]}"


def test_account_blocked_detects_kis_ledger_too(tmp_path, monkeypatch):
    """KIS 원장(kis_orders_*.csv)도 같은 규칙으로 본다."""
    import kill_switch as _ks
    monkeypatch.setattr(_ks, "status", lambda *a, **k: (False, {}, None))
    rej = ("09:01:02,buy,030530,원익홀딩스,for_high20_mkt,10,24950,시장가,False,,"
           "매수 불가 — 계좌 상태 이상 [40910000] 모의투자 주문이 불가한 계좌입니다\n")
    w = _wd_env(tmp_path, monkeypatch, ["20260914", "20260915", "20260916"],
                {("kis", "20260916"): [rej]})
    out = w.check_account_blocked(3)
    assert out[0][2] is False and "KIS" in out[0][3], out


def test_buy_failure_alert_exists_in_both_traders():
    """매수 실패도 매도 실패와 같이 통보해야 한다(비대칭 재발 방지)."""
    for f in ("kiwoom_trader.py", "kis_trader.py"):
        src = open(os.path.join(OUTPUTS, f), encoding="utf-8").read()
        assert "_alert_buy_failures" in src, f"{f} 에 매수 실패 통보가 없다"
        assert "buy_failures.append" in src, f"{f} 가 매수 실패를 수집하지 않는다"


# ──────────────────────────────────────────────────────────────────────────
# [2026-09-16] 장전 탐침 결과에 유효기간 — 08-25 기록을 09-16 까지 22일 재사용했다
# ──────────────────────────────────────────────────────────────────────────
def test_probe_result_has_expiry():
    """탐침 캐시에 만료가 없으면 계좌가 바뀌어도 영원히 '정상'으로 읽힌다."""
    import preopen_probe as pp
    assert hasattr(pp, "PROBE_MAX_AGE_DAYS"), "탐침 결과 유효기간 상수가 없다"
    assert 1 <= pp.PROBE_MAX_AGE_DAYS <= 14, "유효기간이 비현실적"


def test_probe_age_days_measures_from_probed_at():
    """나이는 실제 주문 시각(probed_at)으로 잰다 — 이월(carried_from)로 재면 안 된다."""
    from datetime import datetime, timedelta
    import preopen_probe as pp
    old = (datetime.now() - timedelta(days=22)).strftime("%Y-%m-%d %H:%M:%S")
    new = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    assert pp._probe_age_days({"probed_at": old, "carried_from": new}) == 22
    assert pp._probe_age_days({"probed_at": new}) == 1
    assert pp._probe_age_days({}) is None            # 못 읽으면 판정 보류
    assert pp._probe_age_days({"probed_at": "쓰레기"}) is None


def test_stale_probe_does_not_narrow_targets_to_empty():
    """유효기간 초과로 재탐침할 때 대상이 빈 목록이 되면 탐침이 통째로 사라진다."""
    import inspect
    import preopen_probe as pp
    src = inspect.getsource(pp.main)
    i_stale = src.find("if stale_fatal:")
    i_assign = src.find("targets = list(stale_fatal)")
    assert i_stale != -1, "targets 축소가 stale_fatal 유무로 가드되지 않는다"
    assert i_stale < i_assign, "가드가 축소보다 뒤에 있다"


# ──────────────────────────────────────────────────────────────────────────
# [2026-09-19] 전략별 임계 모니터(Phase 1) — 모니터 전용이라는 계약을 테스트로 못박는다
#   후보수 게이트(GATE_ENFORCE=False)와 같은 패턴. 이 단계에서 매매가 바뀌면 안 된다.
# ──────────────────────────────────────────────────────────────────────────
def test_cut_monitor_does_not_touch_trading_code():
    """모니터는 순수 집계다 — 매매 스크립트가 이 모듈을 import 하면 안 된다."""
    for f in ("kiwoom_trader.py", "kis_trader.py", "kis_live_signal.py", "live_signal.py"):
        p = os.path.join(OUTPUTS, f)
        if not os.path.exists(p):
            continue
        src = open(p, encoding="utf-8").read()
        assert "strength_cut_monitor" not in src, (
            f"{f} 가 모니터를 import 한다 — Phase 1 은 매매에 개입하면 안 된다")


def test_cut_monitor_rules_follow_live_settings():
    """[2026-10-30 §82] 모니터는 v2·지금 설정 기준 — 현행 기준은 라이브 전략별 기준, 대안은 고정 오프셋(실행마다 표류 없음)."""
    import strength_cut_monitor as M
    import live_config as LC
    assert M.CUR_TH == {"kiwoom": 5.7, "kis": 5.7}, "현행 비교 기준이 라이브 임계(기본 5.7)와 다르다"
    assert M.CUR_TH_BY == {a: LC.account(a)["min_strength_by"] for a in ("kiwoom", "kis")}
    assert M.RULES == {"현행(설정)": 0.0, "기준 −0.5": -0.5, "기준 +0.5": 0.5, "강도 필터 없음": None}
    assert not hasattr(M, "CUTS_40"), "v1·옛 6전략 컷은 더 쓰지 않는다"


def test_cut_monitor_live_constants_match_traders():
    """슬롯 상한·보유일·손절·익절이 라이브 상수와 어긋나면 비교가 무의미해진다."""
    import strength_cut_monitor as M
    import kiwoom_trader as KW
    import kis_trader as KI
    assert M.CAPS["kiwoom"] == KW.STRATEGY_MAX_SLOTS, "키움 슬롯 상한 불일치"
    assert M.PRIORITY["kiwoom"] == KW.STRATEGY_PRIORITY, "키움 우선순위 불일치"
    assert M.PRIORITY["kis"] == KI.STRATEGY_PRIORITY, "KIS 우선순위 불일치"
    assert M.STOP == {**KW.STRATEGY_STOP, **KI.STRATEGY_STOP}, "손절값 불일치"
    assert M.TAKE == {**KW.PROFIT_TARGET, **KI.STRATEGY_TAKE}, "익절값 불일치"
    assert M.CUR_TH == {"kiwoom": KW.MIN_STRENGTH_SCORE, "kis": KI.MIN_STRENGTH_SCORE}, "강도 임계 불일치"


def test_cut_monitor_accounts_have_separate_books():
    """계좌별 보유 원장이 분리돼야 한다 — 섞이면 슬롯·중복매수 판정이 틀린다."""
    import inspect
    import strength_cut_monitor as M
    src = inspect.getsource(M.simulate)
    assert "books" in src and "books[acct]" in src, "보유 원장이 계좌별로 분리돼 있지 않다"


def test_dashboard_exposes_cut_monitor():
    """대시보드가 모니터를 서빙하는지 — 탭만 만들고 데이터를 안 물리는 사고 방지."""
    src = open(os.path.join(OUTPUTS, "integrated_dashboard_server.py"), encoding="utf-8").read()
    assert "def get_cut_monitor" in src, "getter 가 없다"
    assert '"cutmon":' in src, "/api/all 에 cutmon 이 빠졌다"
    assert "tab-cutmon" in src, "탭 마크업이 없다"
    assert "fillCutMonitor" in src, "렌더 함수가 없다"
    assert "_r(fillCutMonitor, d.cutmon)" in src, "렌더 함수가 호출되지 않는다"
    # showTab 의 id 배열과 탭 버튼 수가 일치해야 한다(하나 어긋나면 전 탭이 밀린다)
    import re
    m = re.search(r"\['overview'[^\]]*\]", src)
    assert m, "showTab id 배열을 찾지 못했다"
    ids = re.findall(r"'([a-z]+)'", m.group(0))
    btns = re.findall(r"onclick=\"showTab\('([a-z]+)'\)\"", src)
    assert ids == btns, f"showTab 배열과 탭 버튼 순서 불일치: {ids} vs {btns}"


def test_recheck_bat_runs_monitor_without_changing_exitcode():
    """모니터 실패가 recheck 종료코드를 바꾸면 안 된다(참고 집계지 감시 대상이 아니다)."""
    p = os.path.join(OUTPUTS, "run_recheck.bat")
    raw = open(p, "rb").read()
    assert b"\x00" not in raw, "bat 에 NUL 패딩 — 과거 재시도 루프를 죽인 사고 패턴"
    src = raw.decode("ascii")          # 한글이 섞이면 cp949 에서 깨진다
    assert "strength_cut_monitor.py" in src, "recheck 에 모니터 실행이 없다"
    i_guard = src.find('set "EXITCODE=!ERRORLEVEL!"')
    i_mon = src.find("strength_cut_monitor.py")
    assert i_guard < i_mon, "모니터가 EXITCODE 확정보다 먼저 실행된다"
    # 핵심: 모니터 실행 **이후**에 EXITCODE 를 다시 대입하는 곳이 없어야 한다.
    # (있으면 모니터의 종료코드가 recheck 결과로 새어나가 오경보가 된다)
    assert 'set "EXITCODE=' not in src[i_mon:], \
        "모니터 이후에 EXITCODE 를 덮어쓴다 — 모니터 실패가 recheck 실패로 보고된다"


# ──────────────────────────────────────────────────────────────────────────
# [2026-09-19] 탐침도 문구 화이트리스트를 쓰고 있었다 — 결과 기반 판정 추가
#   09-17 실사고: 키움이 RC5006 으로 탐침을 거부했는데 문구 목록에 없어 fatal=false.
#   같은 탐침을 KIS 는 수용했다 → 종목/시간 사유가 아니라 계좌 사유였다.
# ──────────────────────────────────────────────────────────────────────────
def test_probe_flags_one_sided_rejection_as_account_fault():
    """한쪽만 거부되면 문구를 몰라도 계좌 이상으로 판정해야 한다."""
    import inspect
    import preopen_probe as pp
    src = inspect.getsource(pp.main)
    assert "len(accepted) == 1" in src, "한쪽만 수용된 경우의 결과 기반 판정이 없다"
    assert "fatal_reason" in src, "판정 근거를 기록하지 않는다"
    i_acc = src.find("accepted = [k for k")
    i_verdict = src.find('res["verdict"] =')
    i_rule = src.find("len(accepted) == 1")
    assert i_acc < i_rule < i_verdict, "결과 판정이 verdict 계산 전에 와야 한다"


def test_probe_does_not_overwrite_carried_result():
    """승계된(재탐침 안 한) 결과를 결과판정으로 덮어쓰면 낡은 기록이 사고로 둔갑한다."""
    import inspect
    import preopen_probe as pp
    src = inspect.getsource(pp.main)
    i_rule = src.find("len(accepted) == 1")
    seg = src[i_rule:i_rule + 700]
    assert 'carried_from' in seg, "승계 결과(carried_from)를 제외하지 않는다"


def test_probe_phrase_list_still_present_as_backup():
    """문구 목록은 보조로 남아 있어야 한다 — 양쪽 다 거부된 경우엔 그것뿐이다."""
    import preopen_probe as pp
    assert pp._is_fatal("kiwoom", "모의투자 주문이 불가한 계좌입니다") is True
    assert pp._is_fatal("kiwoom", "장시작전 주문 불가") is False


# ──────────────────────────────────────────────────────────────────────────
# [2026-09-20] 해결 선언 이전 증거로 재발동하면 안 된다 — 해제/재발동 무한루프 방지
#   실사고 직전 상태: 09-16 주문실패·09-17 탐침 기록이 창에 남아 있어, 계좌를 교체하고
#   정지를 풀어도 다음 워치독이 같은 기록으로 다시 걸 상태였다.
# ──────────────────────────────────────────────────────────────────────────
def _acct_env(tmp_path, monkeypatch, dates, ledgers=None, probe=None):
    import json
    import watchdog as w
    (tmp_path / "logs").mkdir()
    (tmp_path / "db" / "kiwoom").mkdir(parents=True)
    for d in dates:
        (tmp_path / "logs" / f"kiwoom_{d}.log").write_text("run", encoding="utf-8")
    for d, rows in (ledgers or {}).items():
        (tmp_path / "db" / "kiwoom" / f"orders_{d}.csv").write_text(
            _LEDGER_HEAD + "".join(rows), encoding="utf-8-sig")
    if probe:
        (tmp_path / "db").mkdir(exist_ok=True)
        (tmp_path / "db" / "preopen_probe_result.json").write_text(
            json.dumps(probe, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(w, "_HERE", str(tmp_path))
    monkeypatch.setattr(w, "_LOGS", str(tmp_path / "logs"))
    monkeypatch.setattr(w, "_KIWOOM_DIR", str(tmp_path / "db" / "kiwoom"))
    monkeypatch.setattr(w, "_RETIRED", set())         # [§148] 이 판정 로직 자체를 시험(모의계좌 종료와 무관하게)
    return w


def _released_on(monkeypatch, day):
    """kill_switch 를 '해제 상태 + 해제일 day' 로 흉내낸다."""
    import kill_switch as ks
    monkeypatch.setattr(ks, "status",
                        lambda *a, **k: (False, {"released_at": f"{day[:4]}-{day[4:6]}-{day[6:]} 09:00:00"}, None))


def test_account_blocked_ignores_failures_before_release(tmp_path, monkeypatch):
    """해제 이전의 주문 실패로는 다시 걸면 안 된다(무한 해제/재발동 방지)."""
    rej = ("09:00:05,buy,214370,케어젠,rsi_reversal,23,41250,3,False,,"
           "매수 거부: RC5006 개인공매도이수전용 계좌입니다\n")
    _released_on(monkeypatch, "20260920")
    w = _acct_env(tmp_path, monkeypatch, ["20260916", "20260917", "20260918"],
                  {"20260916": [rej]})
    out = w.check_account_blocked(3)
    assert out[0][2] is True, f"해결 선언 이전 기록으로 재발동했다: {out[0][3]}"


def test_account_blocked_still_catches_failures_after_release(tmp_path, monkeypatch):
    """해제 이후에 새로 실패하면 즉시 다시 잡아야 한다(무력화되면 안 된다)."""
    rej = ("09:00:05,buy,214370,케어젠,rsi_reversal,23,41250,3,False,,"
           "매수 거부: RC5006 개인공매도이수전용 계좌입니다\n")
    _released_on(monkeypatch, "20260920")
    w = _acct_env(tmp_path, monkeypatch, ["20260918", "20260921", "20260922"],
                  {"20260921": [rej]})
    out = w.check_account_blocked(3)
    assert out[0][2] is False and "전부 실패" in out[0][3], "해제 이후 새 실패를 놓쳤다"


def test_account_blocked_ignores_stale_probe_record(tmp_path, monkeypatch):
    """해제 이전에 찍힌 탐침 fatal 기록으로도 재발동하면 안 된다."""
    _released_on(monkeypatch, "20260920")
    w = _acct_env(tmp_path, monkeypatch, ["20260916", "20260917", "20260918"],
                  probe={"probed_at": "2026-09-17 08:50:03",
                         "kiwoom": {"accepted": False, "fatal": True, "msg": "RC5006"},
                         "kis": {"accepted": True, "fatal": False, "msg": "ok"}})
    out = w.check_account_blocked(3)
    assert out[0][2] is True, f"해제 이전 탐침 기록으로 재발동했다: {out[0][3]}"


def test_account_blocked_uses_fresh_probe_record(tmp_path, monkeypatch):
    """해제 이후의 탐침 fatal 은 그대로 잡아야 한다."""
    _released_on(monkeypatch, "20260920")
    w = _acct_env(tmp_path, monkeypatch, ["20260918", "20260921", "20260922"],
                  probe={"probed_at": "2026-09-21 08:50:03",
                         "kiwoom": {"accepted": False, "fatal": True, "msg": "RC5006"},
                         "kis": {"accepted": True, "fatal": False, "msg": "ok"}})
    out = w.check_account_blocked(3)
    assert out[0][2] is False and "kiwoom" in out[0][3], "해제 이후 탐침 이상을 놓쳤다"


def test_account_blocked_no_release_record_keeps_old_behavior(tmp_path, monkeypatch):
    """해제 이력이 없으면(또는 정지 중이면) 필터 없이 종전대로 판정한다."""
    import kill_switch as ks
    monkeypatch.setattr(ks, "status", lambda *a, **k: (True, {}, None))   # 정지 중
    rej = ("09:00:05,buy,214370,케어젠,rsi_reversal,23,41250,3,False,,"
           "매수 거부: RC5006\n")
    w = _acct_env(tmp_path, monkeypatch, ["20260916", "20260917", "20260918"],
                  {"20260916": [rej]})
    out = w.check_account_blocked(3)
    assert out[0][2] is False, "정지 중일 때는 필터가 걸리면 안 된다"


# ─────────────────────────────────────────────────────────────────────────────
# 전체 전략 과거 백테스트(strategy_engine --full) — 2026-10-12
#   신호 평균과 '슬롯이 실제로 산 매매' 평균이 다르다(rsi_reversal +0.71% vs −1.62%).
#   대시보드는 날짜형 파일만 읽어야 한다(구 비교표가 _xover_ 실험파일을 최신으로 잡았던 사고).
# ─────────────────────────────────────────────────────────────────────────────

def test_capital_simulator_reports_taken_trade_average():
    from types import SimpleNamespace as T
    from capital_simulator import simulate_capital
    tr = [T(entry_date="20260105", exit_date="20260110", code="A", entry_price=100,
            net_pct=10.0, gross_pct=10.0, score=1.0),          # 슬롯 1개 → score 큰 이것만 진입
          T(entry_date="20260105", exit_date="20260110", code="B", entry_price=100,
            net_pct=-50.0, gross_pct=-50.0, score=0.5)]
    r = simulate_capital(tr, max_concurrent=1)
    assert r["taken_n"] == 1 and r["taken_avg_net"] == 10.0, r


def test_strategy_full_live_map_names_exist():
    import strategy_engine as E
    names = {s.name for s in E.ALL_STRATEGIES}
    assert set(E.LIVE_MAP) <= names, f"★ 매핑이 엔진에 없는 이름을 가리킨다: {set(E.LIVE_MAP) - names}"


def test_dashboard_strategy_full_picks_dated_file_and_fixes_float_dates(tmp_path, monkeypatch):
    import integrated_dashboard_server as D
    (tmp_path / "strategy_full_20261005.csv").write_text(
        "strategy,n_trades,period_start,period_end,oos_cutoff\nold,1,20180614,20261005,20241005\n",
        encoding="utf-8-sig")
    (tmp_path / "strategy_full_20261012.csv").write_text(
        "strategy,n_trades,period_start,period_end,oos_cutoff\n"
        "a,10,20180614.0,20261012.0,20241012.0\nb,,,,\n", encoding="utf-8-sig")
    (tmp_path / "strategy_full_xover_20261099.csv").write_text("strategy\nx\n", encoding="utf-8-sig")
    monkeypatch.setattr(D, "RESULTS_DIR", tmp_path)
    o = D.get_strategy_full()
    assert o["source"] == "strategy_full_20261012.csv", "실험 파일이 최신으로 잡혔다"
    assert o["period"] == "20180614~20261012" and o["oos_cutoff"] == "20241012", o
    assert [r["strategy"] for r in o["rows"]] == ["a", "b"] and o["rows"][1]["n_trades"] is None


# ─────────────────────────────────────────────────────────────────────────────
# 백테스트 0건 전략 2종 — 2026-10-12
#   h52w_cred_dec: 0바이트 outputs/db/stock.db 를 읽음 + DB 날짜 '2022-01-03' vs 일봉 '20220103' 불일치
#   h52w_short_dec: db/short 가 코스피 전용(코스닥 유니버스와 0종목 겹침) → 코스닥 거래비중으로 전환
# ─────────────────────────────────────────────────────────────────────────────

def test_credit_loader_normalizes_dates_and_skips_empty_stub(tmp_path):
    import sqlite3
    import strategies.high52w_credit_decrease as C
    stub = tmp_path / "stub.db"
    stub.write_bytes(b"")
    assert C._load_credit_ratio_db(str(stub)).empty, "0바이트 빈 DB 는 건너뛰어야 한다"
    real = tmp_path / "stock.db"
    con = sqlite3.connect(real)
    con.execute("CREATE TABLE credit_balance (date TEXT, ticker TEXT, credit_remain REAL, credit_remain_rt REAL)")
    con.execute("INSERT INTO credit_balance VALUES ('2022-01-03','20',0,1.5)")
    con.commit(); con.close()
    df = C._load_credit_ratio_db(str(real))
    assert df.to_dict("records") == [{"date": "20220103", "code": "000020", "credit_ratio": 1.5}]


def test_short_loader_reads_kosdaq_volume_share(tmp_path):
    import strategies.high52w_short_decrease as S
    (tmp_path / "20240102.csv").write_text(
        "code,short_vol,buy_vol,short_ratio,PER,date\n000250,10,100,4.5,10.0,20240102\n",
        encoding="utf-8-sig")
    (tmp_path / "20240103.csv").write_text("code,PER,date\n000250,10.0,20240103\n", encoding="utf-8-sig")
    df = S._load_short_ratio(str(tmp_path))
    assert df.to_dict("records") == [{"code": "000250", "short_ratio": 4.5, "date": "20240102"}], \
        "공매도 컬럼 없는 날(재무만)은 건너뛰어야 한다"


# ─────────────────────────────────────────────────────────────────────────────
# gc_for3d 강도 필터 면제 — 2026-10-15 사용자 결정 (§48)
#   워크포워드 900건: 필터없음 +0.36% / ≥4.0 −0.80% / ≥5.7 −5.50% — 강도가 높을수록 나빴다.
# ─────────────────────────────────────────────────────────────────────────────

def test_kis_strength_gate_exempts_only_gc_for3d():
    import kis_trader as kx
    assert kx._strength_gate("gc_for3d", 3.1)[0] is True
    assert kx._strength_gate("gc_for3d", None)[0] is True, "면제 전략은 무기록이어도 통과"
    assert kx._strength_gate("for_high20_mkt", 3.1)[0] is False
    assert kx._strength_gate("for_high20_mkt", None)[0] is False, "비면제는 fail-closed 유지"
    assert kx._strength_gate("h52w_for3d_mkt", 5.7)[0] is True
    assert kx.MIN_STRENGTH_SCORE == 5.7


def test_strength_exempt_in_sync_with_paper_mirror():
    import kis_trader as kx
    import kiwoom_trader as kt
    import ai_paper_trader as ap
    import strength_cut_monitor as M
    assert kx.STRENGTH_EXEMPT == {"gc_for3d"}
    assert kt.STRENGTH_EXEMPT == {"high_500d_filt", "high_52w_filt"}          # 2026-10-18 §56
    assert ap.STRENGTH_EXEMPT == M.EXEMPT == kx.STRENGTH_EXEMPT | kt.STRENGTH_EXEMPT


# ─────────────────────────────────────────────────────────────────────────────
# 키움 안C' — rsi 2종 제거, high_500d_filt 6슬롯, 신고가 2종 강도 면제 (2026-10-18 사용자 결정, §56)
# ─────────────────────────────────────────────────────────────────────────────
def test_kiwoom_slots_switched_to_high_breakouts():
    import kiwoom_trader as kt
    assert kt.STRATEGY_MAX_SLOTS == {"high_500d_filt": 6, "high_52w_filt": 4}
    assert sum(kt.STRATEGY_MAX_SLOTS.values()) == kt.MAX_CONCURRENT
    assert kt.STRATEGY_PRIORITY[0] == "high_500d_filt", "500일은 52주의 부분집합 — 먼저 배정해야 한다"
    assert set(kt.STRATEGY_PRIORITY) == set(kt.STRATEGY_MAX_SLOTS)
    for s in ("high_500d_filt", "rsi_reversal", "rsi_vol"):
        assert s in kt._HEAL_HOLDING, "레거시·신규 보유분 치유 보유일"
    assert kt.PROFIT_TARGET.get("rsi_vol") == 0.20, "레거시 rsi_vol 보유분 익절 유지"
    assert "high_500d_filt" not in kt.PROFIT_TARGET, "검증 안 된 익절은 넣지 않는다"


def test_kiwoom_strength_gate_exempts_breakouts_only():
    import kiwoom_trader as kt
    assert kt._strength_gate("high_500d_filt", 2.0)[0] is True
    assert kt._strength_gate("high_52w_filt", None)[0] is True, "면제는 무기록이어도 통과"
    assert kt._strength_gate("rsi_reversal", 7.0)[0] is True
    assert kt._strength_gate("rsi_reversal", 5.0)[0] is False
    assert kt._strength_gate("rsi_reversal", None)[0] is False, "비면제는 fail-closed 유지"


def test_kiwoom_buy_skips_unknown_strategy_instead_of_remapping():
    """교체 직후 남은 rsi 신호가 high_52w_filt(면제)로 바뀌어 강도 검사 없이 사지면 안 된다."""
    import inspect
    import kiwoom_trader as kt
    src = inspect.getsource(kt.cmd_buy)
    assert 'strat = "high_52w_filt"' not in src
    assert "운용 중이 아닌 전략" in src


def test_live_signal_generates_configured_kiwoom_strategies():
    """[2026-10-21] 신호 대상 = live_config 의 키움 전략(대시보드에서 고름). 감지기가 있으면 감지기, 없으면 엔진 신호."""
    src = open(os.path.join(OUTPUTS, "live_signal.py"), encoding="utf-8").read()
    main = src[src.index("def main("):]
    assert 'ES.run_configured("kiwoom"' in main
    assert "_HIGH_500D = dict(_HIGH_52W, lookback=500)" in src
    ksrc = open(os.path.join(OUTPUTS, "kis_live_signal.py"), encoding="utf-8").read()
    assert 'ES.run_configured("kis"' in ksrc


def test_live_map_matches_kiwoom_and_engine():
    import strategy_engine as E
    names = {s.name for s in E.ALL_STRATEGIES}
    assert set(E.LIVE_MAP) <= names
    kw = {v.split()[1] for v in E.LIVE_MAP.values() if v.startswith("키움")}
    import kiwoom_trader as kt
    assert kw == set(kt.STRATEGY_PRIORITY)
    eng = {s.name: s for s in E.ALL_STRATEGIES}["star_high_500d_20"]
    assert (eng.lookback, eng.holding, eng.use_mkt, eng.use_vol, eng.vol_mult, eng.min_tv) == \
        (500, 20, True, True, 1.5, 3_000_000_000), "라이브 감지 조건과 엔진 파라미터가 달라졌다"


def test_dashboard_kiwoom_slots_match_trader():
    """[2026-10-21] 대시보드 슬롯표도 live_config 에서 만든다 — 트레이더와 같은 값."""
    import kiwoom_trader as kt
    import kis_trader as kx
    import integrated_dashboard_server as d
    assert d._live_tables("kiwoom")[0] == kt.STRATEGY_MAX_SLOTS == {"high_500d_filt": 6, "high_52w_filt": 4}
    assert d._live_tables("kis")[0] == kx.STRATEGY_MAX_SLOTS
    assert d._live_tables("kis")[5] == {"h52w_for3d_mkt": -15, "for_high20_mkt": -10, "gc_for3d": -26}


def test_paper_strength_portfolio_buys_exempt_low_score():
    import pandas as pd
    import ai_paper_trader as ap
    sig = pd.DataFrame([
        {"signal_date": "20260105", "code": "000001", "name": "a", "strategy": "gc_for3d",
         "holding_days": 2, "entry_price_close": 100.0, "score_ic": 3.0, "ai_prob": 0.1},
        {"signal_date": "20260105", "code": "000002", "name": "b", "strategy": "rsi_reversal",
         "holding_days": 2, "entry_price_close": 100.0, "score_ic": 3.0, "ai_prob": 0.1}])
    cal = ["20260105", "20260106", "20260107", "20260108"]
    closes = {d: {"000001": 110.0, "000002": 110.0} for d in cal}
    r = ap.simulate(sig, cal, cal, closes, "score_ic", min_score=5.7)
    assert [t["code"] for t in r["trades"]] == ["000001"], r["trades"]


def test_daily_summary_virtual_lines():
    """[2026-11-21] 하루요약에 강도·AI 가상매매 오늘 진입/청산이 실린다."""
    import daily_summary as ds
    res = {"updated": "2026-11-19 18:32", "portfolios": {
        "strength": {"equity": 5316321, "ret_pct": -46.84, "n_pos": 1,
                     "positions": [{"name": "아스플로", "entry_date": "20261119"}],
                     "trades": [{"name": "우진엔텍", "entry_date": "20261016",
                                 "exit_date": "20261119", "net_pct": -26.2}]},
        "ai": {"equity": 6592426, "ret_pct": -34.08, "n_pos": 2, "positions": [], "trades": []}}}
    lines = ds._virtual_lines(res, "20261119")
    assert lines[0].startswith("• 강도 가상: 🟢진입 1(아스플로) / 🔴청산 1(우진엔텍 -26.2%)")
    assert "자산 5,316,321원(-46.8%) 보유 1" in lines[0]
    assert lines[1].startswith("• AI 가상: 체결 없음")
    assert len(lines) == 2                                   # 오늘 갱신분 → 지연 안내 없음
    assert "갱신 전" in ds._virtual_lines(res, "20261120")[-1]   # 어제 결과면 표시
    assert ds._virtual_lines(None, "20261119") == ["• 강도·AI 가상: 결과 파일 없음"]


# ── KIS 모의계좌 수명 관리 (2026-11-25) ───────────────────────────────────────
@pytest.fixture
def ka_tmp(tmp_path, monkeypatch):
    import kis_account as ka
    monkeypatch.setattr(ka, "STATE_PATH", str(tmp_path / "kis_account.json"))
    return ka


def test_kis_account_fail_open_without_state(ka_tmp):
    ka = ka_tmp
    assert ka.load() is None
    assert ka.buy_frozen("20270220") == (False, "")
    assert ka.expiry_alert("20270220") is None


def test_kis_account_freeze_window(ka_tmp):
    """개설 11-25 + 90일 = 2027-02-23 만료, 35일 전(01-19)부터 신규 매수 중단."""
    ka = ka_tmp
    ka.save({"account": "50225154", "opened": "20261125", "term_days": 90, "freeze_days": 35})
    assert str(ka.expiry(ka.load())) == "2027-02-23"
    assert ka.buy_frozen("20270118")[0] is False
    assert ka.buy_frozen("20270119")[0] is True
    assert ka.buy_frozen("20270301")[0] is True          # 만료 후에도 계속 중단


def test_kis_account_alert_milestones(ka_tmp):
    ka = ka_tmp
    ka.save({"account": "50225154", "opened": "20261125", "term_days": 90, "freeze_days": 35})
    assert ka.expiry_alert("20270119")[0].startswith("kis_expiry_freeze_")
    assert ka.expiry_alert("20270209")[0].startswith("kis_expiry_D14_")
    assert ka.expiry_alert("20270210") is None            # 사이 날은 조용히
    assert ka.expiry_alert("20270223")[0].startswith("kis_expiry_D0_")
    assert ka.expiry_alert("20270224")[0].startswith("kis_expiry_over_")


def test_kis_cmd_buy_checks_account_expiry():
    import inspect
    import kis_trader as kt
    src = inspect.getsource(kt.cmd_buy)
    assert "buy_frozen" in src, "KIS 매수가 모의계좌 만료 구간을 확인하지 않는다"
    assert src.index("buy_frozen") < src.index("todays_signals"), "신호를 읽기 전에 막아야 한다"


def test_watchdog_kis_expiry_check_silent_without_state(ka_tmp):
    import watchdog as w
    assert w.check_kis_account_expiry() == []


# ── 본계좌 잔액 부족 통보 (2026-12-02) ─────────────────────────────────────────
def test_real_cash_short_alert_message(monkeypatch):
    import kiwoom_trader as kt
    import notifier
    sent = []
    monkeypatch.setattr(notifier, "safe_send_once", lambda t, k: (sent.append((t, k)), (True, "ok"))[1])
    monkeypatch.setattr(kt, "LABEL", "키움 본계좌")
    monkeypatch.setattr(kt, "DRY", False)
    kt._alert_cash_short([("005930", "삼성전자", "필요 150,000원 > 잔여 90,000원")], 90_000, 1)
    assert len(sent) == 1
    text, key = sent[0]
    assert "잔액 부족" in text and "005930" in text and "90,000" in text and "주문 1건" in text
    assert key.startswith("real_cash_short:"), "하루 한 번만 보내야 한다"


def test_real_cash_short_collected_in_cmd_buy():
    """잔액 때문에 건너뛴 후보는 모으고, 본계좌일 때만 통보한다. 전략 금액 상한 스킵은 제외."""
    import inspect
    import kiwoom_trader as kt
    src = inspect.getsource(kt.cmd_buy)
    assert src.count("cash_short.append") == 2, "예산 부족·잔고 부족 두 곳 모두 수집해야 한다"
    assert "if REAL and cash_short" in src
    assert "budget >= _cash_budget" in src, "금액 상한이 줄인 예산은 잔액 부족으로 치지 않는다"


# ── KRX 로그인 감시 (2026-12-07) ──────────────────────────────────────────────
def _krx_logs(tmp_path, monkeypatch):
    import watchdog as w
    logs, out_logs = tmp_path / "logs", tmp_path / "out_logs"
    logs.mkdir()
    out_logs.mkdir()
    monkeypatch.setattr(w, "_LOGS", str(logs))
    monkeypatch.setattr(w, "_OUT_LOGS", str(out_logs))
    return w, out_logs


def _put(path, text, age_sec):
    import time
    path.write_text(text, encoding="utf-8")
    t = time.time() - age_sec
    os.utime(path, (t, t))


def test_watchdog_krx_password_expired_alerts(tmp_path, monkeypatch):
    """12-04 실사고 — 비밀번호 만료를 '유니버스 밀림'이 아니라 원인 그대로 알려야 한다."""
    w, d = _krx_logs(tmp_path, monkeypatch)
    _put(d / "krx_20261204.log", "KRX 로그인 시도...\n⚠️ KRX 비밀번호 변경이 필요합니다.\n   오류 메시지: 패스워드 변경 필요\n"
                                 "KRX 로그인 실패: 자격 증명을 확인하세요.\n", 3600)
    r = w.check_krx_login()
    assert r[0][2] is False and "비밀번호 만료" in r[0][3] and "KRX_PW" in r[0][3]


def test_watchdog_krx_login_recovers_after_fix(tmp_path, monkeypatch):
    w, d = _krx_logs(tmp_path, monkeypatch)
    _put(d / "krx_20261207.log", "오류 메시지: 패스워드 변경 필요\nKRX 로그인 실패: 자격 증명을 확인하세요.\n", 7200)
    _put(d / "paper_20261207.log", "KRX 로그인 시도...\nKRX 로그인 완료.\n", 60)   # 비밀번호 바꾼 뒤 15:50 수집
    assert w.check_krx_login()[0][2] is True


def test_watchdog_krx_login_generic_failure_and_skip_unrelated(tmp_path, monkeypatch):
    w, d = _krx_logs(tmp_path, monkeypatch)
    _put(d / "paper_20261207.log", "KRX 로그인 실패: 자격 증명을 확인하세요.\n", 600)
    _put(d / "krx_20261208.log", "로그인과 무관한 출력\n", 60)       # 로그인 흔적 없는 최신 파일은 건너뛴다
    r = w.check_krx_login()
    assert r[0][2] is False and "로그인 실패" in r[0][3] and "paper_20261207" in r[0][3]


def test_watchdog_krx_login_ignores_old_logs(tmp_path, monkeypatch):
    w, d = _krx_logs(tmp_path, monkeypatch)
    _put(d / "krx_20261101.log", "패스워드 변경 필요\n", 10 * 86400)   # 창(3일) 밖의 옛 사고
    assert w.check_krx_login()[0][2] is True
