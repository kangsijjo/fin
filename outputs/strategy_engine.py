"""
전략 비교 엔진 (strategy_engine.py)
=====================================
전체 전략을 일봉 데이터로 백테스트하고 성과 비교표를 출력한다.

사용법:
    python strategy_engine.py                   # 전체 전략 비교
    python strategy_engine.py --strategy high   # 이름 포함 전략만
    python strategy_engine.py --start 20200101 --end 20241231
    python strategy_engine.py --out results/compare.csv
"""

import argparse
import os
import sys
import math
from datetime import datetime, timedelta

import pandas as pd

from strategies.high_with_filters  import HighWithFiltersStrategy
from strategies.high_52w           import FiftyTwoWeekHighStrategy
from strategies.breakout_5d        import FiveDayBreakoutStrategy
from strategies.volume_surge       import VolumeSurgeStrategy
from strategies.momentum_5d        import FiveDayMomentumStrategy
from strategies.gap_buy            import GapBuyStrategy
from strategies.rsi_reversal       import RsiReversalStrategy
from strategies.vol_ma_breakout    import VolMaBreakoutStrategy
from strategies.foreign_high       import ForeignHighStrategy
from strategies.swing_golden_cross import SwingGoldenCrossStrategy
from strategies.breakout_20d       import Breakout20DStrategy
from strategies.pullback_ma        import PullbackMaStrategy
from strategies.ma_ribbon          import MaRibbonStrategy
from strategies.macd_cross         import MacdCrossStrategy
from strategies.bb_breakout        import BbBreakoutStrategy
from strategies.bb_squeeze         import BbSqueezeStrategy
from strategies.inst_foreign       import InstForeignStrategy
from strategies.stochastic_cross   import StochasticCrossStrategy
from strategies.high52w_foreign         import High52wForeignStrategy
from strategies.inst_pullback           import InstPullbackStrategy
from strategies.bb_squeeze_breakout     import BbSqueezeBreakoutStrategy
from strategies.rsi_volume              import RsiVolumeStrategy
from strategies.high52w_short_decrease  import High52wShortDecreaseStrategy
from strategies.gc_foreign              import GcForeignStrategy
from strategies.high52w_credit_decrease import High52wCreditDecreaseStrategy
from strategies.supply_reversal        import SupplyReversalStrategy, SupplyRatioStrategy, SupplyCrossoverStrategy
from strategies.daily_loader       import load_macro_daily

# [2026-10-23] 비용 현실화 — 종전 0.245%(수수료·슬리피지를 한쪽만, 거래세 0.18% 고정)는 왕복 비용을 ~0.09%p 낮게 잡았다.
# 왕복 = 수수료 0.015%×2 + 슬리피지 0.05%×2 + 매도 연도의 코스닥 증권거래세(2026년 0.20%, §64).
# total_pct 는 tax_by_year 를 모르는 옛 코드용 2026 기준값(= ai_paper_trader COST_PCT 0.33 과 같음).
DEFAULT_COSTS = {"fee_pct": 0.015, "slip_pct": 0.05, "tax_pct": 0.20, "total_pct": 0.33,
                 "tax_by_year": {"2018": 0.30, "2019": 0.25, "2020": 0.25, "2021": 0.23, "2022": 0.23,
                                 "2023": 0.20, "2024": 0.18, "2025": 0.15, "2026": 0.20}}
MKT = True

ALL_STRATEGIES = [
    HighWithFiltersStrategy(lookback_days=500, holding_days=40, name="star_high_500d_40"),
    HighWithFiltersStrategy(lookback_days=500, holding_days=20, name="star_high_500d_20"),
    HighWithFiltersStrategy(lookback_days=252, holding_days=20, name="star_high_52w_20_filt"),
    FiftyTwoWeekHighStrategy(lookback_days=252, holding_days=20, name="high_52w_raw"),
    FiveDayBreakoutStrategy(lookback=5, vol_mult=2.0, holding_days=5,  name="breakout_5d"),
    FiveDayBreakoutStrategy(lookback=5, vol_mult=2.0, holding_days=10, name="breakout_5d_h10"),
    VolumeSurgeStrategy(name="vol_surge_1d"),
    FiveDayMomentumStrategy(name="momentum_5d"),
    RsiReversalStrategy(name="rsi_reversal"),
    VolMaBreakoutStrategy(vol_mult=3.0, holding_days=20, name="vol_ma_x3"),
    VolMaBreakoutStrategy(vol_mult=3.0, holding_days=20, use_market_filter=MKT, name="vol_ma_x3_mkt"),
    VolMaBreakoutStrategy(vol_mult=2.0, holding_days=20, use_market_filter=MKT, name="vol_ma_x2_mkt"),
    ForeignHighStrategy(n_days=5, high_period=60, holding_days=20, name="for_high60"),
    ForeignHighStrategy(n_days=3, high_period=20, holding_days=20, use_market_filter=MKT, name="for_high20_mkt"),
    InstForeignStrategy(n_days=3, holding_days=20, name="inst_for_3d"),
    InstForeignStrategy(n_days=3, holding_days=20, use_market_filter=MKT, name="inst_for_3d_mkt"),
    InstForeignStrategy(n_days=5, holding_days=20, use_market_filter=MKT, name="inst_for_5d_mkt"),
    MaRibbonStrategy(new_cross_only=True, holding_days=20, name="ma_ribbon_new"),
    MaRibbonStrategy(new_cross_only=True, holding_days=20, use_market_filter=MKT, name="ma_ribbon_mkt"),
    SwingGoldenCrossStrategy(fast=20, slow=60, holding_days=15, name="gc_20_60"),
    SwingGoldenCrossStrategy(fast=20, slow=60, holding_days=15, use_market_filter=MKT, name="gc_20_60_mkt"),
    SwingGoldenCrossStrategy(fast=5,  slow=20, holding_days=10, use_market_filter=MKT, name="gc_5_20_mkt"),
    PullbackMaStrategy(holding_days=20, name="pullback"),
    PullbackMaStrategy(holding_days=20, use_market_filter=MKT, name="pullback_mkt"),
    Breakout20DStrategy(lookback=20, vol_mult=1.5, holding_days=10, name="bo_20d"),
    Breakout20DStrategy(lookback=20, vol_mult=1.5, holding_days=10, use_market_filter=MKT, name="bo_20d_mkt"),
    Breakout20DStrategy(lookback=60, vol_mult=1.5, holding_days=20, use_market_filter=MKT, name="bo_60d_mkt"),
    MacdCrossStrategy(require_zero_cross=True,  holding_days=20, name="macd_zx"),
    MacdCrossStrategy(require_zero_cross=False, holding_days=20, name="macd_all"),
    MacdCrossStrategy(require_zero_cross=True,  holding_days=20, use_market_filter=MKT, name="macd_zx_mkt"),
    BbBreakoutStrategy(holding_days=10, name="bb_break"),
    BbBreakoutStrategy(holding_days=10, use_market_filter=MKT, name="bb_break_mkt"),
    BbSqueezeStrategy(holding_days=15, name="bb_squeeze"),
    BbSqueezeStrategy(holding_days=15, use_market_filter=MKT, name="bb_squeeze_mkt"),
    StochasticCrossStrategy(oversold=30, holding_days=10, name="stoch_os30"),
    StochasticCrossStrategy(oversold=20, holding_days=10, use_market_filter=MKT, name="stoch_os20_mkt"),
    High52wForeignStrategy(foreign_n=3, holding_days=20, name="h52w_for3d"),
    High52wForeignStrategy(foreign_n=3, holding_days=20, use_market_filter=MKT, name="h52w_for3d_mkt"),
    InstPullbackStrategy(n_days=3, holding_days=15, name="inst_pb"),
    InstPullbackStrategy(n_days=3, holding_days=15, use_market_filter=MKT, name="inst_pb_mkt"),
    BbSqueezeBreakoutStrategy(holding_days=10, name="bb_sqz_bk"),
    BbSqueezeBreakoutStrategy(holding_days=10, use_market_filter=MKT, name="bb_sqz_bk_mkt"),
    RsiVolumeStrategy(holding_days=7, name="rsi_vol"),
    High52wShortDecreaseStrategy(holding_days=20, name="h52w_short_dec"),
    GcForeignStrategy(fast_ma=20, slow_ma=60, foreign_n=3, holding_days=15, name="gc_for3d"),
    GcForeignStrategy(fast_ma=20, slow_ma=60, foreign_n=3, holding_days=15, use_market_filter=MKT, name="gc_for3d_mkt"),
    # [2026-10-23] 공개 지연을 반영한 '실매매 가능' 판 — 신용잔고는 1~2거래일, 공매도 비중은 다음날 공표 후 20:00 수집이라
    # 18:30 신호 때 최신값은 2거래일 전 것. 원본(h52w_cred_dec·h52w_short_dec)은 그날 값을 써서 실매매에선 신호가 안 나온다.
    #   _lag2  = 2거래일 전 값으로 판정(가격 조건은 그날) → 다음날 매수
    #   _wait2 = 그날 값으로 판정하되 공개를 기다려 2거래일 뒤 신호 → 그다음날 매수
    High52wCreditDecreaseStrategy(holding_days=20, data_lag=2, lag_mode="data", name="h52w_cred_dec_lag2"),
    High52wCreditDecreaseStrategy(holding_days=20, data_lag=2, lag_mode="entry", name="h52w_cred_dec_wait2"),
    High52wShortDecreaseStrategy(holding_days=20, data_lag=2, lag_mode="data", name="h52w_short_dec_lag2"),
    High52wShortDecreaseStrategy(holding_days=20, data_lag=2, lag_mode="entry", name="h52w_short_dec_wait2"),
    High52wCreditDecreaseStrategy(holding_days=20, name="h52w_cred_dec"),
    # ── 수급 역전(개인 이탈 + 외국인/기관 유입) — 2026-09-08 사용자 아이디어 ──
    # 개인 20일누적 양→음 교차 + 외인/기관 20일누적 음→양 교차, cross_window 내 동시 → 20일 보유.
    # 개인 데이터(supply_demand.individual_net) 백필 후에만 신호 발생(그 전엔 폴백 0건).
    # ablation 설계(2026-09-08): 원안(기준선) + 대안 A/B/C 를 분리·결합해 나란히 비교.
    #   결합만 보면 '무엇이 기여했나'를 모른다. 제로섬상 C(개인)는 B(외인+기관)와 상관이
    #   높아 독립 기여가 작을 것 — 그걸 데이터로 확인한다. 종 수는 6 이내로 제한(다중검정).
    SupplyReversalStrategy(smart_mode="or", cross_window=3, name="supply_rev_or"),      # 원안(20일 교차)
    SupplyReversalStrategy(smart_mode="or", cross_window=3, use_price_gate=True,
                           name="supply_rev_or_ma"),                                     # 원안+20일선
    SupplyReversalStrategy(accum_days=5, smart_mode="or", cross_window=3,
                           name="supply_5d"),                                            # A: 5일 창 교차
    SupplyRatioStrategy(mode="smart", name="supply_ratio"),                              # B: 비율+연속(외인+기관)
    SupplyRatioStrategy(mode="ind",   name="supply_ind"),                                # C: 개인 강도
    SupplyRatioStrategy(mode="both",  name="supply_abc"),                                # A+B+C 결합(사용자 가설)
    # ── 정정된 원안(2026-09-08, 스크린샷 확인): '선 역전' 신호 + 20일 내 +2% 익절 ──
    #   위 6종은 '절대 0 교차'로 잘못 해석한 버전. 아래 2종이 사용자 의도 그대로.
    #   hold20 은 같은 신호·고정 20일 대조군 — 익절 규칙의 기여만 분리해서 본다.
    SupplyCrossoverStrategy(take_profit_pct=2.0, name="supply_xover_tp2"),               # 사용자 규칙
    SupplyCrossoverStrategy(take_profit_pct=None, name="supply_xover_hold20"),           # 대조군(TP 없음)
]


def _stats(trades, start_date, end_date):
    """매매 목록 기준 요약 통계 — **스크리닝용 근사치**다.

    [2026-09-04] sharpe → sharpe_proxy, mdd_roll → mdd_proxy_10t 로 이름을 바꿨다.
      · sharpe_proxy  = 매매별 수익률 평균/표준편차 x sqrt(연간 매매수). 자본곡선이 아니라
        매매 목록 기준이라 동시보유·미체결 기간을 무시한다. 진짜 Sharpe 가 아니다.
      · mdd_proxy_10t = 연속 10매매 합의 최소값. 진짜 MDD 가 아니다 — README 에서
        -8% → -42.6% 로 교정했던 그 함정과 같은 종류다.
    이름이 'sharpe', 'mdd' 면 읽는 사람이 진짜라고 믿는다. 진짜 값은 --verify 가
    capital_simulator 로 계산한다(real_sharpe / real_mdd_pct).
    """
    NULL_KEYS = ["n_trades","annual_trades","win_rate","avg_net","avg_win",
                 "avg_loss","profit_factor","avg_hold","ev_1slot","ev_10slot",
                 "mdd_proxy_10t","sharpe_proxy","worst_trade"]
    if not trades:
        return {k: None for k in NULL_KEYS}
    df = pd.DataFrame([t.__dict__ for t in trades])
    df["entry_date"] = df["entry_date"].astype(str)
    df["exit_date"]  = df["exit_date"].astype(str)
    df = df.sort_values("entry_date")
    n = len(df)
    wins   = df[df["net_pct"] > 0]["net_pct"]
    losses = df[df["net_pct"] <= 0]["net_pct"]
    win_rate      = len(wins) / n * 100
    avg_net       = df["net_pct"].mean()
    avg_win       = wins.mean()  if len(wins)   > 0 else 0.0
    avg_loss      = losses.mean() if len(losses) > 0 else 0.0
    profit_factor = (wins.sum() / (-losses.sum())) if losses.sum() < 0 else 999.0
    avg_hold      = df["holding_days"].mean()
    if start_date and end_date:
        d0 = datetime.strptime(str(start_date), "%Y%m%d")
        d1 = datetime.strptime(str(end_date),   "%Y%m%d")
    else:
        d0 = datetime.strptime(df["entry_date"].min(), "%Y%m%d")
        d1 = datetime.strptime(df["exit_date"].max(),  "%Y%m%d")
    years = max((d1 - d0).days / 365.25, 0.5)
    annual_trades = n / years
    slot_cap  = 252 / max(avg_hold, 1)
    ev_1slot  = min(annual_trades, slot_cap)       * avg_net
    ev_10slot = min(annual_trades, slot_cap * 10.) * avg_net
    roll10 = df["net_pct"].rolling(10, min_periods=1).sum()
    mdd_proxy_10t = roll10.min()
    rets = df["net_pct"]
    sharpe_proxy = (rets.mean() / (rets.std() + 1e-9)) * math.sqrt(annual_trades)
    return {"n_trades": n, "annual_trades": round(annual_trades,1), "win_rate": round(win_rate,1),
            "avg_net": round(avg_net,2), "avg_win": round(avg_win,2), "avg_loss": round(avg_loss,2),
            "profit_factor": round(profit_factor,2), "avg_hold": round(avg_hold,1),
            "ev_1slot": round(ev_1slot,1), "ev_10slot": round(ev_10slot,1),
            "mdd_proxy_10t": round(mdd_proxy_10t,2), "sharpe_proxy": round(sharpe_proxy,2),
            "worst_trade": round(rets.min(),2)}


def _equity_curve(trades, strategy_name):
    if not trades:
        return pd.DataFrame()
    df = pd.DataFrame([t.__dict__ for t in trades])
    df = df.sort_values("entry_date")
    df["cum_pct"] = df["net_pct"].cumsum()
    df["strategy"] = strategy_name
    return df[["strategy","entry_date","exit_date","cum_pct","net_pct","code"]]


def verify_top(df_res, trades_by_name, top_n, oos_years, d_max):
    """비교표 상위 N개를 **진짜 지표**로 재검증한다. (2026-09-04 신설)

    왜 필요한가 — 다중검정 선택편향
      ALL_STRATEGIES 에 47개를 등록하고 ev_10slot 내림차순 1등을 뽑으면, 47개 중엔
      **우연히** 좋아 보이는 게 반드시 나온다. 비교표의 sharpe_proxy/mdd_proxy_10t 는
      매매 목록 기준 근사치라 이 편향을 걸러주지 못한다.
      실무에선 '비교표 스크리닝 → 상위 소수만 capital_simulator + 표본외' 2단계를
      손으로 하고 있었는데, 코드가 이를 강제하지 않았다. 이제 --verify 가 강제한다.

    재검증 두 가지
      · capital_simulator.simulate_capital — 자본곡선 기준 진짜 MDD/Sharpe/CAGR.
      · 최근 oos_years 년 표본외(OOS) — 규칙 고정 전략이라 재적합할 파라미터가 없으므로,
        '가장 최근 구간에서도 성과가 유지되는가' 가 walk-forward 의 실질적 등가물이다.
        표본내(IS) 대비 OOS 평균수익이 크게 꺾이면 과거 우연에 맞춘 전략일 가능성이 크다.
    """
    from capital_simulator import simulate_capital
    d1 = datetime.strptime(str(d_max), "%Y%m%d")
    cutoff = (d1 - timedelta(days=int(oos_years * 365.25))).strftime("%Y%m%d")

    def _avg(ts):
        return round(sum(t.net_pct for t in ts) / len(ts), 2) if ts else None

    def _wr(ts):
        return round(sum(1 for t in ts if t.net_pct > 0) / len(ts) * 100, 1) if ts else None

    rows = []
    for name in df_res["strategy"].head(top_n):
        trades = trades_by_name.get(name) or []
        oos = [t for t in trades if str(t.entry_date) >= cutoff]
        ins = [t for t in trades if str(t.entry_date) <  cutoff]
        sim_all = simulate_capital(trades) or {}
        sim_oos = simulate_capital(oos) or {}
        rows.append({
            "strategy":      name,
            "n_trades":      len(trades),
            "real_cagr_pct": sim_all.get("cagr_pct"),
            "real_mdd_pct":  sim_all.get("real_mdd_pct"),
            "real_sharpe":   sim_all.get("real_sharpe"),
            "is_avg_net":    _avg(ins),
            "oos_avg_net":   _avg(oos),
            "is_win_rate":   _wr(ins),
            "oos_win_rate":  _wr(oos),
            "oos_n":         len(oos),
            "oos_real_mdd":  sim_oos.get("real_mdd_pct"),
            "oos_cutoff":    cutoff,
        })
    return pd.DataFrame(rows)


# 라이브 운용 중인 전략 ↔ 엔진 이름 (대시보드 ★ 표시용)
LIVE_MAP = {
    # 2026-10-18 키움 rsi_reversal·rsi_vol 제거 → star_high_500d_20(라이브명 high_500d_filt) (설명서 §56)
    "star_high_500d_20":     "키움 high_500d_filt",
    "star_high_52w_20_filt": "키움 high_52w_filt",
    "h52w_for3d_mkt":        "KIS h52w_for3d_mkt",
    "for_high20_mkt":        "KIS for_high20_mkt",
    "gc_for3d":              "KIS gc_for3d",
}


def live_map():
    """[2026-10-27 §79] '지금' 모의계좌(키움·KIS)에서 운용 중인 전략 → '키움 high_500d_filt · KIS …'.
    LIVE_MAP(위)은 10-18 구성으로 고정된 옛 표라, 대시보드에서 전략을 바꾼 뒤엔 ★ 표시가 틀렸다 → 설정에서 읽는다.
    설정을 못 읽으면 LIVE_MAP 으로 대체."""
    try:
        import live_config as LC
        cfg = LC.load()
        out = {}
        for a, lab in (("kiwoom", "키움"), ("kis", "KIS")):
            for s in cfg["accounts"][a]["strategies"]:
                t = f"{lab} {LC.live_name(s['engine'])}"
                out[s["engine"]] = (out[s["engine"]] + " · " + t) if s["engine"] in out else t
        return out
    except Exception:
        return dict(LIVE_MAP)


def run_full(strategies, df_all, oos_years=2.0, log=print, slots=None, rank_score=True):
    """[2026-10-12] 전 전략 과거 백테스트 — **진짜 지표**(자본곡선, 일별 MTM) + 최근 N년 표본외.
    [2026-12-08] 전략마다 **최대 3종목**(slots, 기본 slot_score.DEFAULT_SLOTS) · 같은 날 후보는 **전략 설정 점수
    (강도 v2 / 개선 AI, 워크포워드) 높은 순**(예전: 10슬롯 · 전략 자체 순서). rank_score=False 면 예전 순서.

    비교표(_stats)의 sharpe/mdd 는 매매목록 근사치라 실제와 크게 다를 수 있고, 무엇보다
    '신호 평균'은 슬롯이 실제로 사는 매매와 다르다 — rsi_reversal 은 신호 전체 평균 +0.71%
    인데 10슬롯이 실제로 산 매매(거래대금 큰 순)는 평균 −1.62%, 자본곡선 −100% 였다.
    그래서 신호 평균(avg_net)과 슬롯 실매매 평균(slot_avg_net)을 나란히 남긴다.
    한계: 엔진 전략은 손절/익절 없이 보유일 만기(라이브 KIS 손절·키움 익절 미반영).
    반환: 전략별 1행 DataFrame (real_cagr_pct 내림차순).
    """
    import gc
    import time
    from capital_simulator import simulate_capital, build_price_lookup
    import slot_score as SS
    slots = SS.norm_slots(slots)
    kinds = SS.score_kinds([s.name for s in strategies]) if rank_score else {}
    pan = None
    if rank_score and "ai" in kinds.values():
        try:
            import ai_features as AF
            log("  개선 AI 점수용 가격 피처(한 번만)…")
            pan = AF.panel(df_all)
        except Exception as e:
            log(f"  [warn] 가격 피처 실패 — AI 전략은 점수 없이 순서 배정: {e}")
    log(f"  {SS.describe(slots, kinds) if rank_score else f'최대 {slots}종목 · 전략 자체 순서'}")
    _LM = live_map()          # [§79] 지금 설정 기준 ★
    # 메모리: 일봉(≈0.8GB) + 전체 가격조회표(≈0.45GB) + 백테스트 작업복사본이 겹치면 3GB 환경에서
    # OOM(ma_ribbon_new 실측). → 조회표는 '백테스트가 끝난 뒤, 그 전략이 산 종목만'으로 만들고
    # 시뮬 직후 해제한다. 달력(trading_dates)은 전체 기준 1회.
    tds = sorted(df_all["date"].astype(str).unique().tolist())
    d_min, d_max = str(df_all["date"].min()), str(df_all["date"].max())
    cutoff = (datetime.strptime(d_max, "%Y%m%d")
              - timedelta(days=int(oos_years * 365.25))).strftime("%Y%m%d")
    log(f"  거래일 {len(tds):,}일 / 표본외 기준일 {cutoff}")

    def _avg(ts):
        return round(sum(t.net_pct for t in ts) / len(ts), 2) if ts else None

    rows = []
    for strat in strategies:
        t1 = time.time()
        try:
            trades = strat.backtest(df_all.copy(), DEFAULT_COSTS) or []
        except Exception as e:
            log(f"  > {strat.name}: ERROR {e}")
            rows.append({"strategy": strat.name, "live": _LM.get(strat.name, ""),
                         "n_trades": 0, "error": str(e)[:120]})
            continue
        gc.collect()                                   # 백테스트 작업복사본 해제 후 조회표 생성
        st = _stats(trades, None, None)
        rk = "전략 순서"
        if rank_score and trades:                      # [12-08] 같은 날 순위 = 전략 설정 점수(워크포워드)
            try:
                sc, _k, _w = SS.score_trades(df_all, {strat.name: trades}, {strat.name: kinds.get(strat.name, "v2")},
                                             log=lambda *a, **k: None, pan=pan)
                if any(v == v for v in sc[strat.name]):          # 하나라도 점수가 있으면
                    trades = SS.rank_by_score({strat.name: trades}, sc)[strat.name]
                    rk = kinds.get(strat.name, "v2")
            except Exception as e:
                log(f"  [warn] {strat.name} 점수 실패 — 전략 순서로 배정: {type(e).__name__}: {str(e)[:80]}")
        oos = [t for t in trades if str(t.entry_date) >= cutoff]
        ins = [t for t in trades if str(t.entry_date) < cutoff]
        pm = {}
        if trades:
            codes = {str(t.code) for t in trades}
            pm, _ = build_price_lookup(df_all[df_all["code"].astype(str).isin(codes)])
        sa = simulate_capital(trades, max_concurrent=slots, price_map=pm, trading_dates=tds) or {}
        so = simulate_capital(oos, max_concurrent=slots, price_map=pm, trading_dates=tds) or {}
        del pm
        gc.collect()
        rows.append({
            "strategy": strat.name, "live": _LM.get(strat.name, ""), "slots": slots, "rank_kind": rk,
            "n_trades": st["n_trades"] or 0, "annual_trades": st["annual_trades"],
            "avg_hold": st["avg_hold"], "avg_net": st["avg_net"], "win_rate": st["win_rate"],
            "profit_factor": st["profit_factor"],
            "slot_n": sa.get("taken_n"), "slot_avg_net": sa.get("taken_avg_net"),
            "real_cagr_pct": sa.get("cagr_pct"), "real_total_ret_pct": sa.get("total_ret_pct"),
            "real_mdd_pct": sa.get("real_mdd_pct"), "real_sharpe": sa.get("real_sharpe"),
            "is_avg_net": _avg(ins), "oos_avg_net": _avg(oos), "oos_n": len(oos),
            "oos_slot_avg_net": so.get("taken_avg_net"),
            "oos_cagr_pct": so.get("cagr_pct"), "oos_mdd_pct": so.get("real_mdd_pct"),
            "period_start": d_min, "period_end": d_max, "oos_cutoff": cutoff,
        })
        log(f"  > {strat.name}: {len(trades):,}건 평균 {st['avg_net']}% | 슬롯실매매 "
            f"{sa.get('taken_avg_net')}% CAGR {sa.get('cagr_pct')}% MDD {sa.get('real_mdd_pct')}% | "
            f"최근{oos_years:g}년 평균 {_avg(oos)}% CAGR {so.get('cagr_pct')}% ({time.time() - t1:.0f}s)")
    df = pd.DataFrame(rows)
    if "real_cagr_pct" in df.columns:
        df = df.sort_values("real_cagr_pct", ascending=False, na_position="last")
    return df.reset_index(drop=True)


def main():
    parser = argparse.ArgumentParser(description="전략 비교 백테스트 엔진")
    parser.add_argument("--start",    type=str, default=None)
    parser.add_argument("--end",      type=str, default=None)
    parser.add_argument("--strategy", type=str, default=None)
    parser.add_argument("--out",      type=str, default=None)
    parser.add_argument("--no-equity", action="store_true")
    parser.add_argument("--verify", type=int, default=0, metavar="TOP_N",
                        help="ev_10slot 상위 N개를 capital_simulator(진짜 MDD/Sharpe) + "
                             "최근 N년 표본외(OOS) 로 재검증해 별도 표로 출력")
    parser.add_argument("--oos-years", type=float, default=2.0,
                        help="--verify 의 표본외 구간 길이(년). 기본 2")
    parser.add_argument("--full", action="store_true",
                        help="[2026-10-12] 전 전략 진짜 지표(10슬롯 자본곡선·MTM) + 최근 --oos-years 년 "
                             "표본외 → results/strategy_full_YYYYMMDD.csv (대시보드 백테스트 탭)")
    parser.add_argument("--names", type=str, default=None,
                        help="정확한 전략명 목록(쉼표 구분) — --strategy 는 부분일치")
    parser.add_argument("--slots", type=int, default=None, help="[12-08] --full: 전략마다 최대 보유 종목(기본 3)")
    parser.add_argument("--no-rank-score", action="store_true", help="--full: 같은 날 후보를 점수 대신 전략 순서로(예전)")
    args = parser.parse_args()

    strategies = ALL_STRATEGIES
    if args.names:
        want = {n.strip() for n in args.names.split(",") if n.strip()}
        strategies = [s for s in strategies if s.name in want]
        missing = want - {s.name for s in strategies}
        if missing:
            print(f"[ERROR] --names 에 없는 전략: {sorted(missing)}")
            sys.exit(1)
    if args.full:
        print(f"\n=== 전체 전략 과거 백테스트(진짜 지표) — {len(strategies)}전략 ===")
        df_all = load_macro_daily(start_date=args.start, end_date=args.end).reset_index(drop=True)
        print(f"  일봉 {len(df_all):,}행 / {df_all['date'].min()} ~ {df_all['date'].max()}")
        df_full = run_full(strategies, df_all, args.oos_years, slots=args.slots, rank_score=not args.no_rank_score)
        os.makedirs("results", exist_ok=True)
        out_path = args.out or f"results/strategy_full_{datetime.now().strftime('%Y%m%d')}.csv"
        tmp = out_path + ".tmp"
        df_full.to_csv(tmp, index=False, encoding="utf-8-sig")
        os.replace(tmp, out_path)                 # 원자적 교체 — 대시보드가 반쪽 파일을 읽지 않게
        print(f"\n  -> 저장: {out_path} ({len(df_full)}전략)\n완료.\n")
        return df_full

    if args.strategy:
        strategies = [s for s in strategies if args.strategy.lower() in s.name.lower()]
        if not strategies:
            print(f"[ERROR] --strategy '{args.strategy}' 와 일치하는 전략 없음")
            sys.exit(1)

    print(f"\n{'='*60}")
    print(f"  전략 비교 백테스트")
    print(f"  기간: {args.start or '전체'} ~ {args.end or '전체'}")
    print(f"  전략 수: {len(strategies)}")
    print(f"{'='*60}")

    print("\n[1/2] 일봉 데이터 로딩...")
    df_all = load_macro_daily(start_date=args.start, end_date=args.end)
    df_all = df_all.reset_index(drop=True)
    d_min = df_all["date"].min()
    d_max = df_all["date"].max()
    n_code = df_all["code"].nunique()
    print(f"      -> {len(df_all):,}행, {n_code:,}종목, 기간 {d_min} ~ {d_max}")

    results   = []
    eq_frames = []
    trades_by_name = {}          # --verify 용

    print("\n[2/2] 전략 백테스트 실행...")
    for strat in strategies:
        print(f"  > {strat.name} ... ", end="", flush=True)
        try:
            trades = strat.backtest(df_all.copy(), DEFAULT_COSTS)
            stats  = _stats(trades, args.start, args.end)
            stats["strategy"] = strat.name
            results.append(stats)
            if args.verify:
                trades_by_name[strat.name] = trades
            if not args.no_equity:
                eq_frames.append(_equity_curve(trades, strat.name))
            print(f"{stats['n_trades']:,}건  승률 {stats['win_rate']}%  "
                  f"평균수익 {stats['avg_net']}%  EV/yr(10slot) {stats['ev_10slot']}%p  "
                  f"10매매근사MDD {stats['mdd_proxy_10t']}%")
        except Exception as e:
            print(f"ERROR: {e}")
            import traceback; traceback.print_exc()
            results.append({"strategy": strat.name, "n_trades": 0})

    df_res = pd.DataFrame(results)
    cols_order = ["strategy","n_trades","annual_trades","win_rate","avg_net","avg_win","avg_loss",
                  "profit_factor","avg_hold","ev_1slot","ev_10slot","mdd_proxy_10t","sharpe_proxy","worst_trade"]
    df_res = df_res.reindex(columns=[c for c in cols_order if c in df_res.columns])
    df_res = df_res.sort_values("ev_10slot", ascending=False).reset_index(drop=True)

    print(f"\n{'='*60}")
    print("  전략 성과 비교표")
    print(f"{'='*60}")
    pd.set_option("display.max_columns", None)
    pd.set_option("display.width", 200)
    pd.set_option("display.float_format", "{:.2f}".format)
    print(df_res.to_string(index=False))

    os.makedirs("results", exist_ok=True)
    today = datetime.now().strftime("%Y%m%d")
    out_path = args.out or f"results/strategy_compare_{today}.csv"
    df_res.to_csv(out_path, index=False, encoding="utf-8-sig")
    print(f"\n  -> 비교표 저장: {out_path}")

    if not args.no_equity and eq_frames:
        eq_path = f"results/strategy_equity_{today}.csv"
        pd.concat(eq_frames).to_csv(eq_path, index=False, encoding="utf-8-sig")
        print(f"  -> 수익곡선 저장: {eq_path}")

    if args.verify:
        df_ver = verify_top(df_res, trades_by_name, args.verify, args.oos_years, d_max)
        print()
        print("=" * 60)
        print(f"  상위 {args.verify}개 재검증 — 진짜 지표(capital_simulator) + 최근 {args.oos_years:g}년 표본외")
        print("=" * 60)
        print(df_ver.to_string(index=False))
        ver_path = f"results/strategy_verify_{today}.csv"
        df_ver.to_csv(ver_path, index=False, encoding="utf-8-sig")
        print(f"  -> 재검증표 저장: {ver_path}")

    print("\n완료.\n")
    return df_res


if __name__ == "__main__":
    main()
