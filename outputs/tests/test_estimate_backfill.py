"""[§172] 추정치 과거 받기 — KIS 투자의견(토큰 재사용·다음 쪽·이어 받기), DART 잠정실적 원문(zip·한도 멈춤)."""
import json
import os
import sys
import time

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import estimate_backfill as EB  # noqa: E402


class _R:
    def __init__(self, j=None, headers=None, content=None, status=200):
        self._j, self.headers, self.status_code = j or {}, headers or {}, status
        self.content = content if content is not None else json.dumps(self._j).encode()

    def json(self):
        return self._j


class _KisSess:
    def __init__(self):
        self.posts, self.gets = 0, []

    def post(self, url, data=None, headers=None, timeout=None):
        self.posts += 1
        return _R({"access_token": "TOK", "expires_in": 86400})

    def get(self, url, headers=None, params=None, timeout=None):
        self.gets.append((params["FID_INPUT_ISCD"], headers["tr_cont"], headers["tr_id"]))
        if headers["tr_cont"] == "":
            return _R({"rt_cd": "0", "output": [{"stck_bsop_date": "20250102", "hts_goal_prc": "10000"}]}, {"tr_cont": "M"})
        return _R({"rt_cd": "0", "output": [{"stck_bsop_date": "20240102", "hts_goal_prc": "9000"}]}, {"tr_cont": "D"})


def test_opinion_pages_token_resume(tmp_path, monkeypatch):
    monkeypatch.setattr(EB, "OUT_DIR", str(tmp_path))
    s = _KisSess()
    kis = EB.Kis("k", "s", session=s, token_path=str(tmp_path / ".t.json"), sleep=lambda x: None)
    EB.run_opinion(kis=kis, codes=["000001", "000002"], log=lambda *a: None)
    assert s.posts == 1 and s.gets[0] == ("000001", "", "FHKST663300C0") and s.gets[1] == ("000001", "N", "FHKST663300C0")
    assert len(pd.read_csv(tmp_path / "opinion" / "000001.csv")) == 2
    s2 = _KisSess()
    kis2 = EB.Kis("k", "s", session=s2, token_path=str(tmp_path / ".t.json"), sleep=lambda x: None)
    EB.run_opinion(kis=kis2, codes=["000001", "000002", "000003"], log=lambda *a: None)
    assert s2.posts == 0, "저장한 토큰 재사용(KIS 는 1분 1회 발급)"
    assert {g[0] for g in s2.gets} == {"000003"}, "끝낸 종목은 건너뜀"
    assert "TOK" not in (tmp_path / "opinion" / "000001.csv").read_text(encoding="utf-8-sig")


def test_prelim_zip_and_quota(tmp_path, monkeypatch):
    monkeypatch.setattr(EB, "OUT_DIR", str(tmp_path))
    lst = pd.DataFrame({"code": ["000001", "000002", "000003"], "date": ["20250101"] * 3,
                        "rcept_no": ["R1", "R2", "R3"], "report_nm": ["영업(잠정)실적(공정공시)"] * 3, "corp_code": ["1", "2", "3"]})
    monkeypatch.setattr(EB, "prelim_list", lambda: lst)
    calls = []

    def get(url, params=None, timeout=None):
        calls.append(params["rcept_no"])
        if params["rcept_no"] == "R2":
            return _R(content=b'<result><status>020</status><message>limit</message></result>')
        return _R(content=b"PK\x03\x04data")
    n = EB.run_prelim(get=get, key="k", sleep=lambda x: None, log=lambda *a: None)
    assert n == 1 and calls == ["R1", "R2"] and (tmp_path / "prelim" / "R1.zip").exists()
    calls.clear()
    EB.run_prelim(get=lambda url, params=None, timeout=None: (calls.append(params["rcept_no"]) or _R(content=b"PK..")),
                  key="k", sleep=lambda x: None, log=lambda *a: None)
    assert calls == ["R2", "R3"]
