# -*- coding: utf-8 -*-
"""[§148 2026-12-21] 끝낸 계좌 — 자동매매를 그만둔 모의계좌 목록(한 곳에서만 정한다).

사용자 결정(2026-12-21): 키움 모의(안C)는 모의투자 기간 만료, KIS 모의(안D)도 함께 그만두고
본계좌 · 강도매매 · AI매매(가상)만 운영한다. 지난 모의계좌 기록은 지우지 않고 대시보드
강도매매 탭 아래 '지난 모의계좌 기록(종료)'에 읽기 전용으로 남긴다.

여기 있는 계좌는
  · 트레이더(kiwoom_trader 모의 프로필 · kis_trader)가 실행되자마자 아무것도 안 하고 끝난다(주문·조회 없음)
  · 매매 예고 · 하루 요약 · 사전 예열/장전 탐침 · watchdog 점검 · KIS 만료 예고에서 빠진다
  · 대시보드에서 매매·잔고 버튼이 없어지고, 설정·매매 화면은 '종료' 기록으로만 보인다
[§157 2026-12-24] 신호도 정리: 18:30(live_signal)은 본계좌 신호만, 18:31(run_kis_signal)의 KIS 신호는 바로 끝나고
가상매매 전략 신호는 전부 virtual_signal.py 가 만든다(→ 강도 기록 · 강도매매·AI매매 가상 장부). 모의계좌에서만 쓰던
전략(star_high_500d_40·supply_abc·macd_zx·inst_for_3d_mkt·stoch_os20_mkt)은 신호 기록이 멈춘다.
다시 켜려면 아래에서 지우고 register_tasks.bat 를 관리자 권한으로 다시 실행.
"""

RETIRED = {"kiwoom": "2026-12-21", "kis": "2026-12-21"}
LABEL = {"kiwoom": "키움 모의(안C)", "kis": "KIS 모의(안D)"}


def is_retired(acct):
    return acct in RETIRED


def note(acct):
    """'키움 모의(안C) — 2026-12-21 종료' 한 줄."""
    return f"{LABEL.get(acct, acct)} — {RETIRED.get(acct, '')} 종료"
