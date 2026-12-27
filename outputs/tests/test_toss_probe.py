"""[§160] toss_probe — 조회만 하는지, 토큰을 저장하지 않는지, 오류를 알기 쉽게 내는지."""
import json
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import toss_probe as TP  # noqa: E402


class _R:
    def __init__(self, status, body, headers=None):
        self.status_code, self._b, self.headers = status, body, headers or {}
        self.content = b"x"
        self.text = json.dumps(body)

    def json(self):
        return self._b


def _sess(token_status=200):
    calls = []

    class S:
        def post(self, url, data=None, headers=None, timeout=None):
            calls.append(("POST", url))
            if token_status != 200:
                return _R(token_status, {"error": "access_denied", "error_description": "ip"})
            return _R(200, {"access_token": "SECRET_TOKEN", "token_type": "Bearer", "expires_in": 86400},
                      {"X-RateLimit-Remaining": "9"})

        def get(self, url, params=None, timeout=None, headers=None):
            calls.append(("GET", url))
            assert headers["Authorization"] == "Bearer SECRET_TOKEN"
            if url.endswith("/rankings"):
                return _R(200, {"result": {"rankedAt": "2026-12-28T10:00:00+09:00", "rankings": [
                    {"rank": 1, "symbol": "005930", "price": {"changeRate": "0.0125"}, "tradingAmount": "1041436650000"}]}},
                          {"X-RateLimit-Remaining": "9"})
            if "investor-trading" in url and "/stocks/" in url:
                return _R(200, {"result": {"records": [{"date": "2026-12-24", "foreigner": {"netBuyVolume": "100"},
                                                        "institution": {"netBuyVolume": "-50"}, "cfd": None}]}})
            return _R(400, {"error": {"code": "invalid-request", "message": "bad"}})
    return S(), calls


def test_probe_reads_only_and_hides_token(tmp_path, monkeypatch, capsys):
    s, calls = _sess()
    monkeypatch.setitem(sys.modules, "requests", types.SimpleNamespace(Session=lambda: s))
    monkeypatch.setenv("TOSS_APP_KEY", "k")
    monkeypatch.setenv("TOSS_APP_SECRET", "s")
    monkeypatch.setattr(TP, "OUT_DIR", str(tmp_path))
    monkeypatch.setattr(TP, "GAP", 0)
    assert TP.main(["005930"]) == 0
    out = capsys.readouterr().out
    assert "SECRET_TOKEN" not in out and "토큰 발급 OK" in out and "005930" in out
    assert [m for m, u in calls if m == "POST"] == ["POST"]                 # 토큰 발급 외엔 POST(주문) 없음
    assert all(u.endswith("/oauth2/token") for m, u in calls if m == "POST")
    saved = open(next(tmp_path.glob("probe_*.json")), encoding="utf-8").read()
    assert "SECRET_TOKEN" not in saved and "X-RateLimit-Remaining" in saved


def test_probe_ip_hint(monkeypatch, capsys):
    s, _ = _sess(token_status=403)
    monkeypatch.setitem(sys.modules, "requests", types.SimpleNamespace(Session=lambda: s))
    monkeypatch.setenv("TOSS_APP_KEY", "k")
    monkeypatch.setenv("TOSS_APP_SECRET", "s")
    assert TP.main([]) == 1
    assert "허용 IP" in capsys.readouterr().out
