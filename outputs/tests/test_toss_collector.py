"""[§161] toss_collector — 투자자 매매 과거 쌓기(이어 받기)·최근 갱신·순위 저장·토큰 공유·429 대기."""
import csv
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import toss_collector as TC  # noqa: E402


class _R:
    def __init__(self, status, body, headers=None):
        self.status_code, self._b, self.headers = status, body, headers or {}
        self.content = b"x"
        self.text = json.dumps(body)

    def json(self):
        return self._b


def _rec(d, cfd=True):
    r = {"date": d, "updatedAt": d + "T18:00:00+09:00",
         "foreigner": {"buyVolume": "10", "sellVolume": "4", "netBuyVolume": "6"},
         "institution": {"buyVolume": "5", "sellVolume": "7", "netBuyVolume": "-2",
                         "breakdown": {"pensionFund": {"netBuyVolume": "-1"}, "bank": "3"}},
         "individual": None, "otherCorporation": None,
         "foreignerHolding": {"holdingQuantity": "100", "limitQuantity": "200", "holdingRate": "0.5"}}
    r["cfd"] = {"buyBalanceQuantity": "7", "buyBalanceRate": "0.001", "sellBalanceQuantity": "1",
                "sellBalanceRate": "0.0001"} if cfd else None
    return r


DAYS = ["2026-12-%02d" % d for d in (24, 23, 22, 21, 18, 17, 16, 15, 14, 11)]


class _Sess:
    """종목 005930 은 날짜 10개, 3개씩 페이지. 그 외 종목은 unsupported-symbol."""

    def __init__(self, fail_429=0):
        self.calls, self.fail_429, self.tokens = [], fail_429, 0

    def post(self, url, data=None, headers=None, timeout=None):
        self.tokens += 1
        return _R(200, {"access_token": f"T{self.tokens}", "expires_in": 86400})

    def get(self, url, params=None, timeout=None, headers=None):
        self.calls.append((url, dict(params or {}), headers["Authorization"]))
        if self.fail_429:
            self.fail_429 -= 1
            return _R(429, {}, {"Retry-After": "1"})
        if "/stocks/005930/investor-trading" in url:
            n = int(params.get("count", 10))
            until = params.get("until")
            pool = [d for d in DAYS if not until or d <= until]
            page = pool[:min(n, 3)]
            rest = pool[len(page):]
            return _R(200, {"result": {"records": [_rec(d) for d in page], "nextUntil": rest[0] if rest else None}})
        if "/investor-trading" in url and "/stocks/" in url:
            return _R(400, {"error": {"code": "unsupported-symbol", "message": "x"}})
        if url.endswith("/rankings"):
            return _R(200, {"result": {"rankedAt": "2026-12-28T15:40:00+09:00", "rankings": [
                {"rank": 1, "symbol": "005930", "price": {"changeRate": "0.01"}, "tradingAmount": "100", "tradingVolume": "5"}]}})
        return _R(400, {"error": {"code": "invalid-request"}})


def _cli(tmp_path, s):
    return TC.Toss("k", "s", session=s, token_path=str(tmp_path / ".token.json"), sleep=lambda x: None)


def test_flat_fields():
    r = TC.flat(_rec("2026-12-24"))
    assert r["date"] == "20261224" and r["fore_net"] == "6" and r["inst_net"] == "-2"
    assert r["inst_pension"] == "-1" and r["inst_bank"] == "3" and r["inst_ins"] == ""
    assert r["cfd_buy_qty"] == "7" and r["fh_rate"] == "0.5" and r["indiv_net"] == ""
    assert TC.flat(_rec("2026-12-24", cfd=False))["cfd_buy_qty"] == ""


def test_backfill_pages_to_the_end_and_resumes(tmp_path, monkeypatch):
    monkeypatch.setattr(TC, "OUT_DIR", str(tmp_path))
    s = _Sess()
    cli = _cli(tmp_path, s)
    st = {}
    n, err = TC.backfill_code(cli, "005930", st, max_pages=2)     # 2페이지에서 끊김(상한) → 완료 처리
    assert n == 6 and st["005930"]["done"]
    st = {}
    n, err = TC.backfill_code(cli, "005930", st)                   # 끝까지
    assert n == 10 and err == "" and st["005930"]["done"] and st["005930"]["oldest"] == "20261211"
    rows = list(csv.DictReader(open(TC.inv_path("005930"), encoding="utf-8")))
    assert [r["date"] for r in rows] == sorted(d.replace("-", "") for d in DAYS)
    # 이어 받기: 중간 상태(next_until)부터 시작
    st = {"005930": {"next_until": "2026-12-15"}}
    s.calls.clear()
    TC.backfill_code(cli, "005930", st)
    assert s.calls[0][1]["until"] == "2026-12-15"
    # 없는 종목은 완료(재시도 안 함)
    st = {}
    n, err = TC.backfill_code(cli, "999999", st)
    assert err == "unsupported-symbol" and st["999999"]["done"]


def test_run_backfill_time_limit_and_state(tmp_path, monkeypatch):
    monkeypatch.setattr(TC, "OUT_DIR", str(tmp_path))
    cli = _cli(tmp_path, _Sess())
    t = iter([0, 0, 10 ** 6, 10 ** 6, 10 ** 6])
    left = TC.run_backfill(cli, ["005930", "000660"], max_minutes=1, clock=lambda: next(t))
    assert left == 1 and TC.load_state()["005930"]["done"]


def test_daily_merges_newer_values(tmp_path, monkeypatch):
    monkeypatch.setattr(TC, "OUT_DIR", str(tmp_path))
    TC.merge_rows("005930", [dict(TC.flat(_rec("2026-12-24", cfd=False)))])
    cli = _cli(tmp_path, _Sess())
    TC.run_daily(cli, ["005930"])
    rows = TC.read_rows("005930")
    assert rows["20261224"]["cfd_buy_qty"] == "7"                    # T+1 로 들어온 CFD 반영
    assert cli.s.calls[0][1] == {"count": TC.RECENT_N}


def test_429_waits_then_succeeds(tmp_path, monkeypatch):
    monkeypatch.setattr(TC, "OUT_DIR", str(tmp_path))
    waits = []
    cli = TC.Toss("k", "s", session=_Sess(fail_429=2), token_path=str(tmp_path / ".t.json"), sleep=waits.append)
    st, j = cli.get("/api/v1/stocks/005930/investor-trading", {"count": 1})
    assert st == 200 and 1.0 in waits and cli.gap > TC.GAP


def test_401_uses_token_renewed_by_other_run(tmp_path):
    tp = tmp_path / ".token.json"
    tp.write_text(json.dumps({"token": "OLD", "expires_at": time.time() + 9999}), encoding="utf-8")

    class S(_Sess):
        def get(self, url, params=None, timeout=None, headers=None):
            self.calls.append(headers["Authorization"])
            if headers["Authorization"] == "Bearer OLD":
                tp.write_text(json.dumps({"token": "OTHER", "expires_at": time.time() + 9999}), encoding="utf-8")
                return _R(401, {})
            return _R(200, {"ok": 1})
    s = S()
    cli = TC.Toss("k", "s", session=s, token_path=str(tp), sleep=lambda x: None)
    st, _ = cli.get("/x")
    assert st == 200 and s.calls == ["Bearer OLD", "Bearer OTHER"] and s.tokens == 0   # 새로 발급하지 않음


def test_rank_saves_raw_and_tidy(tmp_path, monkeypatch):
    from datetime import datetime
    monkeypatch.setattr(TC, "OUT_DIR", str(tmp_path))
    cli = _cli(tmp_path, _Sess())
    n = TC.run_rank(cli, now=datetime(2026, 12, 28, 15, 40))
    assert n == len(TC.RANK_SETS)
    raw = json.load(open(tmp_path / "rankings" / "20261228_1540.json", encoding="utf-8"))
    assert "investor_trading" in raw and len(raw["sets"]) == len(TC.RANK_SETS)
    rows = list(csv.DictReader(open(tmp_path / "rankings" / "rank_20261228.csv", encoding="utf-8")))
    assert rows[0]["symbol"] == "005930" and rows[0]["type"] == TC.RANK_SETS[0][0]


def test_no_order_calls_and_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(TC, "OUT_DIR", str(tmp_path))
    src = open(TC.__file__, encoding="utf-8").read()
    assert "/orders" not in src and ".post(" in src and src.count(".post(") == 1   # POST 는 토큰 발급뿐
    with TC._Lock() as a:
        with TC._Lock() as b:
            assert a.ok and not b.ok
    with TC._Lock() as c:
        assert c.ok


def test_register_tasks():
    ps = open(os.path.join(os.path.dirname(TC.__file__), "register_tasks.ps1"), encoding="utf-8").read()
    assert "StockAI\\TossDaily" in ps and "StockAI\\TossRank" in ps and "run_toss.bat" in ps
