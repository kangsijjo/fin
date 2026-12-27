"""[§151] 보유 재점검 — 과거 같은 전략 '남은 기간' 계산 · 판정 · Claude(구독) 호출 · 대시보드 API."""
import json
import os
import subprocess
import types

import numpy as np
import pandas as pd
import pytest

import hold_reassess as HR


def test_sim_rest_and_hit_before():
    cl = np.array([100, 98, 96, 75, 80, 85], float)
    op = np.array([100, 99, 97, 74, 79, 84], float)
    # k=1 에서 들고 감 · 손절 -24: d3 종가 75(-25%) → d4 시가 79
    assert HR.sim_rest(100, cl, op, 1, 5, -24, None) == (79, 4)
    # 손절 없으면 만기 종가
    assert HR.sim_rest(100, cl, op, 1, 5, None, None) == (85, 5)
    # 마지막 날 선을 넘으면 그날 종가
    assert HR.sim_rest(100, np.array([100, 100, 111.0]), np.array([100, 100, 100.0]), 0, 2, None, 10) == (111.0, 2)
    assert HR.hit_before(100, cl, 4, -24, None) is True
    assert HR.hit_before(100, cl, 3, -24, None) is False


def test_similar_band_widens_and_verdict():
    rows = [(0.5, 1.0, 1.0)] * 5 + [(4.0, 2.0, 2.0)] * 20
    b, sel = HR.similar(rows, 0.0)
    assert b == 5.0 and len(sel) == 25
    st = HR.group_stats([(0, x, x) for x in [2, 3, 1.5, 2.5, -1] * 8])
    assert HR.verdict(st)[0] == "보유 유리"
    st = HR.group_stats([(0, x, x) for x in [-2, -3, -1.5, 1, -2.5] * 8])
    assert HR.verdict(st)[0] == "매도 유리"
    st = HR.group_stats([(0, x, x) for x in [2, -2, 1, -1] * 8])
    assert HR.verdict(st)[0] == "중립"
    assert HR.verdict(HR.group_stats([(0, 1, 1)] * 5))[0] == "판단 어려움"
    assert HR.verdict({"n": 0})[0] == "판단 어려움"


def test_day_index_appends_today():
    ds = ["20261218", "20261221", "20261222"]
    ei, ti, out = HR.day_index(ds, "20261218", "20261223")
    assert ei == 1 and out[-1] == "20261223" and ti == 3
    ei, ti, out = HR.day_index(ds, "20261218", "20261222")
    assert ti == 2 and len(out) == 3
    assert HR.day_index(ds, "20261201", "20261223")[0] is None


def _synthetic():
    dates = pd.bdate_range("2026-08-03", periods=90).strftime("%Y%m%d").tolist()
    hol = {"20261225"}
    dates = [d for d in dates if d not in hol]
    rows = []
    rng = np.random.default_rng(0)
    for c in ["000001", "000002", "000003", "358570"]:
        px = 1000.0
        for i, d in enumerate(dates):
            px *= 1 + rng.normal(0, 0.01)
            rows.append({"code": c, "date": d, "open": px * 0.995, "high": px * 1.01, "low": px * 0.99, "close": px,
                         "volume": 1000, "trading_value": 5e9 if i < 60 else 1e9, "foreign_net": 1e8 if i < 60 else -1e8})
    df = pd.DataFrame(rows)
    trades = [(dates[i], c, 0) for c in ["000001", "000002", "000003"] for i in range(5, 60, 3)]
    sig = dates[-12]
    g = df[(df.code == "358570")].set_index("date")
    info = {"code": "358570", "name": "테스트", "qty": 10, "price": float(g.loc[dates[-1], "close"]) * 0.97,
            "avg_price": float(g.loc[dates[-11], "open"]) * 1.10, "pnl_pct": None, "snap_at": "x",
            "strategy": "gc_for3d", "signal_date": sig, "holding": 15, "entry_px": float(g.loc[dates[-11], "open"]) * 1.10}
    return dates, df, trades, info


def test_compute_synthetic():
    dates, df, trades, info = _synthetic()
    today = (pd.Timestamp(dates[-1]) + pd.offsets.BDay(1)).strftime("%Y%m%d")
    res = HR.compute("358570", today=today, df=df, trades=trades, info=info, rules=(-24.0, 10.0), log=lambda *a: None)
    assert res["ok"] and res["k"] == 11 and res["x"] == 14 and res["rest"] == 3
    assert res["groups"]["all"]["n"] > 0 and res["verdict"]["label"] in ("보유 유리", "중립", "매도 유리", "판단 어려움")
    txt = " ".join(r["text"] for r in res["reasons"])
    assert "체결가가 시가보다" in txt and "외국인" in txt and "거래대금" in txt and "손절선" in txt
    assert res["facts"]["tv_ratio"] is not None and res["facts"]["foreign_neg_days"] > 0
    p = HR.build_prompt(res)
    assert "테스트(358570)" in p and "뉴스" in p and "판단은 내가 한다" in p


def test_compute_today_is_exit():
    dates, df, trades, info = _synthetic()
    info = dict(info, signal_date=dates[-16])
    res = HR.compute("358570", today=dates[-1], df=df, trades=trades, info=info, rules=(None, None), log=lambda *a: None)
    assert res["verdict"]["label"] == "오늘 매도 예정" and res["rest"] <= 0


def test_compute_missing_position(monkeypatch):
    monkeypatch.setattr(HR, "position_info", lambda code, real_dir=None: None)
    r = HR.compute("999999", df=pd.DataFrame())
    assert r["ok"] is False and "자동매매 보유만" in r["msg"]


def test_ask_claude_uses_subscription_env(monkeypatch, tmp_path):
    monkeypatch.setattr(HR, "OUT_DIR", str(tmp_path))
    monkeypatch.setattr(HR, "find_claude", lambda: "C:/x/claude.exe")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-pass")
    seen = {}

    def run(cmd, input=None, capture_output=None, cwd=None, env=None, timeout=None, creationflags=0):
        seen.update(cmd=cmd, input=input, cwd=cwd, env=env)
        return types.SimpleNamespace(returncode=0, stdout=json.dumps({"is_error": False, "result": "요약: 반반"}).encode(), stderr=b"")
    r = HR.ask_claude("질문", run=run)
    assert r["ok"] and r["text"] == "요약: 반반"
    assert "ANTHROPIC_API_KEY" not in seen["env"]
    assert seen["cwd"].endswith("claude_ws") and os.path.isdir(seen["cwd"])
    assert "-p" in seen["cmd"] and "WebSearch,WebFetch" in seen["cmd"] and "dontAsk" in seen["cmd"]
    assert seen["input"] == "질문".encode("utf-8")

    def run_err(cmd, **k):
        return types.SimpleNamespace(returncode=1, stdout=json.dumps({"is_error": True, "result": "limit"}).encode(), stderr=b"")
    assert HR.ask_claude("q", run=run_err) == {"ok": False, "msg": "limit"}

    def run_to(cmd, **k):
        raise subprocess.TimeoutExpired(cmd, 1)
    assert HR.ask_claude("q", run=run_to)["ok"] is False
    monkeypatch.setattr(HR, "find_claude", lambda: None)
    assert "찾지 못했습니다" in HR.ask_claude("q")["msg"]


def test_position_info_reads_snapshot_and_ledger(tmp_path):
    (tmp_path / "snapshot.json").write_text(json.dumps({"date": "20261223", "time": "10:10", "positions": [
        {"code": "358570", "name": "지아이", "qty": 57, "price": 9530, "avg_price": 10360, "pnl_pct": -8.2}]}), encoding="utf-8")
    (tmp_path / "kiwoom_positions.csv").write_text("code,entry_px,strategy,signal_date,holding_days,qty\n358570,10360.0,gc_for3d,20261207,15,57\n",
                                                   encoding="utf-8-sig")
    p = HR.position_info("358570", real_dir=str(tmp_path))
    assert p["strategy"] == "gc_for3d" and p["holding"] == 15 and p["price"] == 9530 and p["signal_date"] == "20261207"
    assert HR.position_info("000001", real_dir=str(tmp_path)) is None


def test_dashboard_api(monkeypatch, tmp_path):
    import integrated_dashboard_server as D
    monkeypatch.setattr(HR, "OUT_DIR", str(tmp_path))
    c = D.app.test_client()
    h = {"X-Dashboard-Action": "1"}
    env = {"REMOTE_ADDR": "127.0.0.1"}
    r = c.get("/api/real/reassess?code=358570", environ_base=env)
    assert r.status_code == 200 and r.get_json()["result"] == {}
    monkeypatch.setattr(HR, "position_info", lambda code, real_dir=None: None)
    r = c.post("/api/real/reassess", json={"code": "358570"}, headers=h, environ_base=env)
    assert r.status_code == 400
    monkeypatch.setattr(HR, "position_info", lambda code, real_dir=None: {"code": code})
    import market_calendar as MC
    monkeypatch.setattr(MC, "heavy_start_blocked", lambda now=None: False)
    monkeypatch.setattr(HR, "find_claude", lambda: None)
    r = c.post("/api/real/reassess", json={"code": "358570", "ai": True}, headers=h, environ_base=env)
    assert r.status_code == 400 and "질문 복사" in r.get_json()["msg"]
    calls = []

    class P:
        def __init__(self, cmd, **k):
            calls.append(cmd)

        def poll(self):
            return None
    monkeypatch.setattr(D._sp, "Popen", P)
    monkeypatch.setattr(D, "BASE", tmp_path)
    (tmp_path / "logs").mkdir()
    D._HR_PROCS.clear()
    r = c.post("/api/real/reassess", json={"code": "358570"}, headers=h, environ_base=env)
    assert r.status_code == 200 and calls[-1][-2:] == ["--code", "358570"]
    r = c.post("/api/real/reassess", json={"code": "358570"}, headers=h, environ_base=env)
    assert r.status_code == 409                                     # 이미 돌고 있음
    D._HR_PROCS.clear()
    monkeypatch.setattr(MC, "heavy_start_blocked", lambda now=None: True)
    r = c.post("/api/real/reassess", json={"code": "358570"}, headers=h, environ_base=env)
    assert r.status_code == 409 and "매매·수집 시간" in r.get_json()["msg"]
    r = c.post("/api/real/reassess", json={"code": "358570"}, environ_base=env)   # 행동 헤더 없음
    assert r.status_code == 403
    D._HR_PROCS.clear()


def test_dashboard_html():
    import integrated_dashboard_server as D
    h = D.HTML
    assert 'id="real-reassess"' in h and "hrOpen(" in h and "보유 재점검" in h and "Claude에게 묻기" in h and "질문 복사" in h


def test_engine_trades_passes_real_costs(tmp_path, monkeypatch):
    """[§158] 엔진 백테스트에 비용(costs)을 None 으로 넘겨 PC 에서 TypeError('NoneType' not subscriptable) — 실제 비용을 넘긴다."""
    import live_config as LC
    import strategy_engine as SE
    seen = {}

    class Eng:
        name = "fake_eng"
        holding_days = 15

        def backtest(self, df, costs):
            seen["costs"] = costs
            float(costs["total_pct"])          # 실제 엔진과 같은 곳에서 터지는지
            return [types.SimpleNamespace(entry_date="20260105", code="5930", entry_price=100.0)]

    monkeypatch.setattr(SE, "ALL_STRATEGIES", [Eng()])
    monkeypatch.setattr(LC, "engine_name", lambda live: "fake_eng")
    monkeypatch.setattr(HR, "OUT_DIR", str(tmp_path))
    rows = HR._engine_trades("fake", 15, pd.DataFrame({"date": ["20260105"]}), "20260105")
    assert seen["costs"] is SE.DEFAULT_COSTS
    assert rows == [("20260105", "005930", 100.0)]
