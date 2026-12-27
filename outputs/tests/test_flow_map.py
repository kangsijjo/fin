"""[§152] 실시간 수급맵 — 숫자 해석·종목표·순위·알림·저장·키움 연속조회·대시보드."""
import json
import os
import types
from datetime import datetime

import pytest

import flow_map as FM


def test_num_parses_kiwoom_signs():
    assert FM.num("--30000") == -30000 and FM.num("+1,234") == 1234 and FM.num("") == 0 and FM.num(None) == 0
    assert FM.num("-12.5") == -12.5 and FM.num("abc") == 0


def _raw():
    return {
        "frgn": [{"stk_cd": "000001", "stk_nm": "가", "cur_prc": "-10000", "flu_rt": "-1.50", "acc_trde_qty": "100000",
                  "netprps_amt": "--300", "netprps_amt_irds": "-50"},
                 {"stk_cd": "000002", "stk_nm": "나", "cur_prc": "+5000", "flu_rt": "+2.00", "acc_trde_qty": "400000",
                  "netprps_amt": "+200", "netprps_amt_irds": "+20"}],
        "frgn_w": [{"stk_cd": "000001", "netprps_amt": "--400"}, {"stk_cd": "000002", "netprps_amt": "+250"}],
        "inst": [{"stk_cd": "000001", "netprps_amt": "--150"}, {"stk_cd": "000002", "netprps_amt": "+80"},
                 {"stk_cd": "000003", "stk_nm": "다", "cur_prc": "1000", "acc_trde_qty": "1000", "netprps_amt": "+5"}],
        "prog": [{"stk_cd": "000001", "netprps_prica": "--90"}, {"stk_cd": "000002", "netprps_prica": "+40"}],
        "sect": {"kospi": [{"inds_cd": "001_AL", "inds_nm": "종합", "frgnr_netprps": "-622", "orgn_netprps": "+601",
                            "ind_netprps": "-10", "cur_prc": "+2653", "pred_pre": "+90"}]},
        "chart": {"000001": [{"tm": "093000", "frgnr_invsr": "-10", "orgn": "5"}, {"tm": "090000", "frgnr_invsr": "0", "orgn": "0"}],
                  "000009": {"error": "x"}},
    }


def test_build_table_rankings_sectors_charts():
    T = FM.build_table(_raw())
    a, b = T["000001"], T["000002"]
    assert a["f"] == -300 and a["fw"] == -400 and a["i"] == -150 and a["p"] == -90 and a["price"] == 10000
    assert a["fi"] == -550 and a["tv"] == 1000.0 and a["ratio"] == -55.0          # 10만주×1만원 = 10억 = 1000 백만원
    assert b["fi"] == 330 and b["flu"] == 2.0
    R = FM.rankings(T)
    assert [r["code"] for r in R["buy"]][:1] == ["000002"] and R["sell"][0]["code"] == "000001"
    assert R["twin_buy"][0]["code"] == "000002" and R["twin_sell"][0]["code"] == "000001"
    assert R["prog_buy"][0]["code"] == "000002" and R["prog_sell"][0]["code"] == "000001"
    S = FM.sectors(_raw())
    assert S["kospi"][0]["frgn"] == -622 and S["kospi"][0]["inst"] == 601
    C = FM.charts(_raw())
    assert [p["tm"] for p in C["000001"]] == ["0900", "0930"] and C["000009"] == {"error": "x"}


def test_alert_levels_and_once_keys():
    assert FM.alert_level({"fi": -600, "tv": 1000, "p": -1}) == 1          # 6억 ≥ max(5억, 1억)
    assert FM.alert_level({"fi": -600, "tv": 10000, "p": -1}) == 0         # 거래대금 100억의 10% = 10억 미만
    assert FM.alert_level({"fi": -2500, "tv": 5000, "p": -1}) == 2
    assert FM.alert_level({"fi": -2500, "tv": 5000, "p": 10}) == 0         # 프로그램이 사는 중이면 알림 없음
    assert FM.alert_level(None) == 0
    sent = []
    T = FM.build_table(_raw())
    out = FM.alerts(T, [{"code": "000001", "name": "가"}, {"code": "000002", "name": "나"}], "20261223",
                    send=lambda t, k: sent.append((t, k)))
    assert len(out) == 1 and out[0]["level"] == 1 and sent[0][1] == "flow_20261223_000001_L1" and "주문 없음" in sent[0][0]


def test_snapshot_roundtrip(tmp_path):
    T = FM.build_table(_raw())
    FM.save_snapshot(T, "20261223", "0930", out_dir=str(tmp_path))
    T["000001"]["f"] = -500
    FM.save_snapshot(T, "20261223", "0932", out_dir=str(tmp_path))
    s = FM.day_series("000001", "20261223", out_dir=str(tmp_path))
    assert [x["tm"] for x in s] == ["0930", "0932"] and s[1]["f"] == -500 and s[0]["fw"] == -400
    assert FM.day_series("000001", "20261224", out_dir=str(tmp_path)) == []


class _Resp:
    def __init__(self, body, headers=None, status=200):
        self._b, self.headers, self.status_code = body, headers or {}, status

    def json(self):
        return self._b


def test_client_token_cache_and_pagination(tmp_path):
    calls = []

    class S:
        def post(self, url, json=None, headers=None, timeout=None):
            calls.append((url, headers, json))
            if url.endswith("/oauth2/token"):
                return _Resp({"token": "T1", "expires_dt": "20991231235959"})
            n = sum(1 for u, *_ in calls if u.endswith("/mrkcond"))
            if n == 1:
                return _Resp({"return_code": 0, "lst": [{"a": 1}]}, {"cont-yn": "Y", "next-key": "K2"})
            return _Resp({"return_code": 0, "lst": [{"a": 2}]}, {"cont-yn": "N"})
    FM.GAP = 0
    c = FM.Client("key", "sec", session=S(), token_path=str(tmp_path / "tok.json"))
    rows, first = c.post("/api/dostk/mrkcond", "ka10063", {"x": 1}, "lst")
    assert rows == [{"a": 1}, {"a": 2}] and c.calls == 2
    h2 = [h for u, h, _ in calls if u.endswith("/mrkcond")][1]
    assert h2["cont-yn"] == "Y" and h2["next-key"] == "K2" and h2["api-id"] == "ka10063" and h2["authorization"] == "Bearer T1"
    c2 = FM.Client("key", "sec", session=S(), token_path=str(tmp_path / "tok.json"))
    assert c2.token() == "T1" and sum(1 for u, *_ in calls if u.endswith("/oauth2/token")) == 1   # 파일 캐시 재사용


def test_client_error_raises(tmp_path):
    class S:
        def post(self, url, json=None, headers=None, timeout=None):
            if url.endswith("/oauth2/token"):
                return _Resp({"token": "T", "expires_dt": "20991231235959"})
            return _Resp({"return_code": 1504, "return_msg": "지원하지 않는 API"})
    FM.GAP = 0
    c = FM.Client("k", "s", session=S(), token_path=str(tmp_path / "t.json"))
    with pytest.raises(RuntimeError):
        c.post("/x", "ka1", {}, "lst")


def test_run_end_to_end(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (real / "snapshot.json").write_text(json.dumps({"positions": [
        {"code": "000001", "name": "가", "bot": True, "bot_qty": 10, "pnl_pct": -3},
        {"code": "000002", "name": "나", "bot": False, "bot_qty": 0}]}), encoding="utf-8")
    R = _raw()

    class Cli:
        calls = 7

        def post(self, path, api_id, body, list_key, max_pages=40):
            if api_id == "ka10063":
                return {"6": {"0": R["frgn"], "1": R["frgn_w"]}, "7": {"0": R["inst"]}}[body["invsr"]][body["frgn_all"]], {}
            if api_id == "ka90004":
                return (R["prog"] if body["mrkt_tp"] == "P00101" else []), {}
            if api_id == "ka10051":
                return (R["sect"]["kospi"] if body["mrkt_tp"] == "0" else []), {}
            if api_id == "ka10064":
                assert body["stk_cd"] == "000001"
                return R["chart"]["000001"], {}
    sent = []
    obj = FM.run(cli=Cli(), now=datetime(2026, 12, 23, 10, 0), send=lambda t, k: sent.append(k),
                 real_dir=str(real), out_dir=str(tmp_path / "flow"), log=lambda *a: None)
    assert obj["n"] == 3 and obj["holdings"][0]["code"] == "000001" and obj["holdings"][0]["level"] == 1
    assert len(obj["holdings"]) == 1 and obj["holdings"][0]["chart"][0]["tm"] == "0900"
    assert sent == ["flow_20261223_000001_L1"]
    assert os.path.exists(tmp_path / "flow" / "20261223" / "1000.csv.gz")
    assert FM.load_latest(str(tmp_path / "flow"))["totals"]["p"] == -50


def test_in_window():
    assert FM.in_window(datetime(2026, 12, 23, 10, 0)) is True
    assert FM.in_window(datetime(2026, 12, 23, 8, 59)) is False
    assert FM.in_window(datetime(2026, 12, 25, 10, 0)) is False             # 성탄절
    assert FM.in_window(datetime(2026, 12, 26, 10, 0)) is False             # 토요일


def test_dashboard_api_and_tab(monkeypatch, tmp_path):
    import integrated_dashboard_server as D
    monkeypatch.setattr(FM, "OUT_DIR", str(tmp_path))
    FM.save_latest({"at": "2026-12-23 10:00", "n": 3, "totals": {}}, out_dir=str(tmp_path))
    c = D.app.test_client()
    env = {"REMOTE_ADDR": "127.0.0.1"}
    j = c.get("/api/flow", environ_base=env).get_json()
    assert j["ok"] and j["data"]["n"] == 3
    j = c.get("/api/flow/series?code=000001", environ_base=env).get_json()
    assert j["ok"] and j["series"] == []
    assert c.get("/api/flow/series?code=abc&date=x", environ_base=env).status_code == 400
    assert c.post("/api/flow/run", environ_base=env).status_code == 403              # 행동 헤더 없음
    calls = []

    class P:
        def __init__(self, cmd, **k):
            calls.append(cmd)

        def poll(self):
            return None
    monkeypatch.setattr(D._sp, "Popen", P)
    monkeypatch.setattr(D, "BASE", tmp_path)
    (tmp_path / "logs").mkdir()
    D._FLOW_PROC.clear()
    r = c.post("/api/flow/run", headers={"X-Dashboard-Action": "1"}, environ_base=env)
    assert r.status_code == 200 and calls[-1][-1] == "--force"
    assert c.post("/api/flow/run", headers={"X-Dashboard-Action": "1"}, environ_base=env).status_code == 409
    D._FLOW_PROC.clear()
    h = D.HTML
    assert 'id="tab-flowmap"' in h and "showTab('flowmap')" in h and "'real','flowmap','strength'" in h
    assert "쌍끌이 매수" in h and "fmTab(" in h


def test_register_task():
    s = open(os.path.join(os.path.dirname(FM.__file__), "register_tasks.ps1"), encoding="utf-8").read()
    assert "StockAI\\FlowMap" in s and "run_flow.bat" in s and "-Minutes 2" in s


def test_client_renews_invalid_token_once(tmp_path):
    """[§159] 저장한 토큰이 서버에서 무효(8005)면 새로 받아 한 번만 다시 부른다 — 계속 무효면 오류."""
    import json as _j
    tok = tmp_path / "tok.json"
    tok.write_text(_j.dumps({"token": "OLD", "expires_dt": "20991231235959"}), encoding="utf-8")
    calls = []

    class S:
        def __init__(self, always_bad=False):
            self.always_bad = always_bad

        def post(self, url, json=None, headers=None, timeout=None):
            calls.append((url, headers))
            if url.endswith("/oauth2/token"):
                return _Resp({"token": "NEW", "expires_dt": "20991231235959"})
            if self.always_bad or headers["authorization"] == "Bearer OLD":
                return _Resp({"return_code": 3, "return_msg": "[8005:Token이 유효하지 않습니다]"})
            return _Resp({"return_code": 0, "lst": [{"a": 1}]})
    FM.GAP = 0
    c = FM.Client("k", "s", session=S(), token_path=str(tok))
    rows, _ = c.post("/api/dostk/mrkcond", "ka10063", {}, "lst")
    assert rows == [{"a": 1}]
    assert sum(1 for u, _ in calls if u.endswith("/oauth2/token")) == 1
    assert _j.loads(tok.read_text(encoding="utf-8"))["token"] == "NEW"       # 새 토큰을 저장
    c2 = FM.Client("k", "s", session=S(always_bad=True), token_path=str(tmp_path / "t2.json"))
    with pytest.raises(RuntimeError):
        c2.post("/x", "ka1", {}, "lst")                                     # 무한 반복 없이 오류
    assert not FM._token_invalid({"return_code": 1504, "return_msg": "지원하지 않는 API"})
