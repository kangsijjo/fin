# -*- coding: utf-8 -*-
"""[§111 2026-12-09] 매매내역·보유 포지션의 '판정점수'는 트레이더가 실제로 매수 판정에 쓴 점수여야 한다.

종전엔 늘 score_ic(옛 v1 강도)를 보여 줘서 본계좌 알지노믹스가 '기준 4 인데 3.54 를 샀다'처럼 보였다
(실제 판정은 강도 v2 6.02 ≥ 4)."""
import os
import sys
import pathlib

HERE = os.path.dirname(os.path.abspath(__file__))
OUTPUTS = os.path.dirname(HERE)
sys.path.insert(0, OUTPUTS)

CSV = ("signal_date,account,strategy,code,score_ic,score_v2,score_ai\n"
       "20261208,real_kiwoom,gc_for3d,476830,3.54,6.02,1.89\n"
       "20261208,real_kiwoom,rsi_vol,373200,5.86,5.59,2.10\n"
       "20261208,real_kiwoom,rsi_vol,111111,4.10,,3.30\n"
       "20261208,kiwoom_안C,gc_for3d,476830,3.54,6.02,1.89\n")


def _setup(tmp_path, monkeypatch, score_by):
    import integrated_dashboard_server as D
    import live_config as LC
    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "signal_strength_log.csv").write_text(CSV, encoding="utf-8-sig")
    monkeypatch.setattr(D, "BASE", pathlib.Path(tmp_path))
    monkeypatch.setattr(LC, "account", lambda acct, cfg=None: {"score_by": score_by, "strength_version": "v2"})
    return D


def test_real_v2_uses_score_v2(tmp_path, monkeypatch):
    D = _setup(tmp_path, monkeypatch, {"gc_for3d": "v2", "rsi_vol": "v2"})
    idx = D._signal_strength_index("real_kiwoom", "kiwoom_real")
    assert idx[("476830", "gc_for3d")] == [("20261208", 6.02)], "v2 전략은 score_v2(트레이더 판정값)"
    assert idx[("373200", "rsi_vol")] == [("20261208", 5.59)]
    assert idx[("111111", "rsi_vol")] == [("20261208", 4.10)], "score_v2 가 없으면 v1 으로 (트레이더와 같음)"


def test_ai_strategy_uses_score_ai(tmp_path, monkeypatch):
    D = _setup(tmp_path, monkeypatch, {"gc_for3d": "ai", "rsi_vol": "v1"})
    idx = D._signal_strength_index("real_kiwoom", "kiwoom_real")
    assert idx[("476830", "gc_for3d")] == [("20261208", 1.89)], "AI 전략은 score_ai"
    assert idx[("373200", "rsi_vol")] == [("20261208", 5.86)], "v1 전략은 score_ic"


def test_without_acct_keeps_old_behavior(tmp_path, monkeypatch):
    D = _setup(tmp_path, monkeypatch, {"gc_for3d": "v2"})
    idx = D._signal_strength_index("real_kiwoom")
    assert idx[("476830", "gc_for3d")] == [("20261208", 3.54)]


def test_call_sites_and_header():
    src = open(os.path.join(OUTPUTS, "integrated_dashboard_server.py"), encoding="utf-8").read()
    assert "_signal_strength_index(sidx_prefix, acct)" in src
    assert '_signal_strength_index("kis", "kis")' in src
    assert '<th class="r">강도</th>' not in src, "표 머리글은 '판정점수'(실제 판정 점수)"
    assert src.count(">판정점수</th>") == 6, "매매·보유 5곳 + 칸이 차서 못 산 신호(§122)"
