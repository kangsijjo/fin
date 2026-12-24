"""[§156] 본계좌 — 직접 산 종목을 자동매매로 편입(전략 선택) · 되돌리기."""
import json

import pandas as pd
import pytest

import real_manual as RM


@pytest.fixture
def rdir(tmp_path, monkeypatch):
    monkeypatch.setattr(RM, "DIR", str(tmp_path))
    (tmp_path / "snapshot.json").write_text(json.dumps({"positions": [
        {"code": "443060", "name": "HD현대마린솔루션", "qty": 4, "avg_price": 203500, "bot": False, "bot_qty": 0},
        {"code": "358570", "name": "지아이이노베이션", "qty": 57, "avg_price": 10360, "bot": True, "bot_qty": 57}]}),
        encoding="utf-8")
    pd.DataFrame([{"code": "358570", "entry_px": "10360", "strategy": "gc_for3d", "signal_date": "20261207",
                   "holding_days": "15", "qty": "57"}]).to_csv(tmp_path / "kiwoom_positions.csv", index=False, encoding="utf-8-sig")
    return tmp_path


def test_adopt_writes_ledger_order_and_record(rdir):
    ok, msg = RM.adopt("443060", "high_500d_filt", "20261223", 20, today="20261223")
    assert ok, msg
    led = RM._ledger_df().set_index("code")
    r = led.loc["443060"]
    assert r["signal_date"] == "20261222" and r["strategy"] == "high_500d_filt" and r["qty"] == "4"
    assert float(r["entry_px"]) == 203500 and r["holding_days"] == "20"
    assert led.loc["358570"]["strategy"] == "gc_for3d", "다른 원장 줄은 그대로"
    o = pd.read_csv(rdir / "orders_20261223.csv", dtype=str)
    assert list(o["side"]) == ["buy"] and o["order_type"].iloc[0] == "직접 매수 편입" and o["msg"].iloc[0].startswith(RM.MARK)
    assert o["strategy"].iloc[0] == "high_500d_filt"
    assert "443060" in RM.adopted() and RM.adopted()["443060"]["strategy"] == "high_500d_filt"


def test_adopt_signal_date_is_previous_trading_day(rdir):
    ok, _ = RM.adopt("443060", "high_500d_filt", "20261228", 7, today="20261228")   # 월요일 → 전 거래일은 24일(25일 성탄)
    assert ok and RM._ledger_df().set_index("code").loc["443060"]["signal_date"] == "20261224"


@pytest.mark.parametrize("code,date,why", [
    ("358570", "20261223", "이미 자동매매"),
    ("999999", "20261223", "스냅샷에 이 종목이 없습니다"),
    ("443060", "20261224", "오늘보다 뒤"),
    ("443060", "20261220", "거래일이 아닙니다"),
    ("443060", "2026", "YYYYMMDD"),
])
def test_adopt_refusals(rdir, code, date, why):
    ok, msg = RM.adopt(code, "high_500d_filt", date, 20, today="20261223")
    assert not ok and why in msg


def test_adopt_refuses_mixed_and_missing_strategy(rdir):
    s = json.loads((rdir / "snapshot.json").read_text(encoding="utf-8"))
    s["positions"][0]["bot_qty"] = 1
    (rdir / "snapshot.json").write_text(json.dumps(s), encoding="utf-8")
    assert "섞인" in RM.adopt("443060", "x", "20261223", 20, today="20261223")[1]
    assert "전략을 고르세요" in RM.adopt("443060", "", "20261223", 20, today="20261223")[1]


def test_unadopt_and_delete_paths(rdir):
    RM.adopt("443060", "high_500d_filt", "20261223", 20, today="20261223")
    key = RM.adopted()["443060"]["key"]
    assert RM.update(key, {"qty": 1})[0] is False
    ok, msg = RM.delete(key)                                 # 기록 지우기 = 되돌리기
    assert ok and "되돌림" in msg
    assert "443060" not in set(RM._ledger_df()["code"]) and RM.adopted() == {}
    o = pd.read_csv(rdir / "orders_20261223.csv", dtype=str)
    assert len(o) == 0 and not any(r.get("kind") == "adopt" for r in RM.load())
    assert RM.unadopt("443060")[0] is False
    assert RM.unadopt("358570")[0] is False, "프로그램이 산 종목은 되돌릴 수 없음"


def test_unadopt_refused_after_sold(rdir):
    RM.adopt("443060", "high_500d_filt", "20261223", 20, today="20261223")
    led = RM._ledger_df()
    RM._ledger_save(led[led["code"] != "443060"])           # 프로그램이 팔아 원장에서 빠짐
    ok, msg = RM.unadopt("443060")
    assert not ok and "끝난 매매" in msg and RM.adopted() == {}


def test_generic_add_cannot_adopt(rdir):
    assert "보유 종목 표" in RM.validate({"kind": "adopt"})[1]


def test_api_adopt(monkeypatch):
    import integrated_dashboard_server as D
    import live_config as LC
    A = dict(LC.account("kiwoom_real"))
    A.update(priority=["gc_for3d", "rsi_vol"], holding={"gc_for3d": 15})
    monkeypatch.setattr(LC, "account", lambda k: A)
    seen = {}
    monkeypatch.setattr(RM, "adopt", lambda code, s, d, h: (seen.update(code=code, s=s, d=d, h=h) or True, "ok"))
    monkeypatch.setattr(RM, "unadopt", lambda code: (True, "undo " + code))
    c = D.app.test_client()
    h, env = {"X-Dashboard-Action": "1"}, {"REMOTE_ADDR": "127.0.0.1"}
    r = c.post("/api/real/adopt", json={"code": "443060", "strategy": "nope", "date": "20261223"}, headers=h, environ_base=env)
    assert r.status_code == 400
    r = c.post("/api/real/adopt", json={"code": "443060", "strategy": "gc_for3d", "date": "20261223"}, headers=h, environ_base=env)
    assert r.status_code == 200 and seen == {"code": "443060", "s": "gc_for3d", "d": "20261223", "h": 15}
    r = c.post("/api/real/adopt", json={"code": "443060", "undo": True}, headers=h, environ_base=env)
    assert r.get_json()["msg"] == "undo 443060"
    assert c.post("/api/real/adopt", json={"code": "1"}, environ_base=env).status_code in (400, 403)
    assert "adoptPick(" in D.HTML and "직접 매수 편입" in D.HTML and "/api/real/adopt" in D.HTML
