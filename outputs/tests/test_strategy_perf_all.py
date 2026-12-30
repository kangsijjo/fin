# -*- coding: utf-8 -*-
"""§98 — 천억이 탭 '전략별 성과(모든 매매)' + 추천 칸 '쓰는 곳'(본계좌·강도 방식 포함)."""
import os
from datetime import datetime

import pytest

LOCAL = {"REMOTE_ADDR": "127.0.0.1"}
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_usage_includes_real_account_and_strength_version(tmp_path, monkeypatch):
    import live_config as LC
    import real_account as RA
    import virtual_config as VC
    monkeypatch.setenv("LIVE_CONFIG_PATH", str(tmp_path / "lc.json"))
    monkeypatch.setenv("VIRTUAL_CONFIG_PATH", str(tmp_path / "vc.json"))
    LC.save(LC.default_config())
    rows = [{"engine": "star_high_500d_20", "slots": 3, "exempt": False, "stop": None, "take": None, "holding": 20}]
    VC.save({p: {"min_score": None, "strength_version": "v2", "strategies": rows} for p in VC.PORTFOLIOS},
            now=datetime(2026, 10, 27, 10, 0))
    monkeypatch.setattr(RA, "get_mode", lambda: "dryrun")
    import retired as RT
    monkeypatch.setattr(RT, "RETIRED", {})                      # [§148] 사용처 계산 자체를 시험
    u = VC.strategy_usage("20261027")["star_high_500d_20"]
    assert [x["place"] for x in u] == ["kiwoom", "kiwoom_real", "ai", "strength"]
    assert VC.usage_text(u) == "키움 6칸 · 본계좌(드라이런) 6칸 · AI 가상매매 3칸 · 강도 가상매매(v2) 3칸"
    assert u[1]["mirror"], "본계좌를 따로 저장 안 했으면 키움 모의 설정을 따른다"
    monkeypatch.setattr(RA, "get_mode", lambda: "live")
    assert VC.strategy_usage("20261027")["star_high_500d_20"][1]["label"] == "본계좌"


@pytest.fixture
def dash(tmp_path, monkeypatch):
    import integrated_dashboard_server as d
    import real_account as RA
    import virtual_config as VC
    monkeypatch.setattr(d, "REAL_DIR", tmp_path / "real")
    monkeypatch.setattr(d, "RESULTS_DIR", tmp_path / "results")      # 재현 결과는 테스트마다 따로(2026-12-07)
    (tmp_path / "real").mkdir()
    (tmp_path / "results").mkdir()
    (tmp_path / "real" / "dryrun_20261105.csv").write_text(
        "time,side,code,name,strategy,qty,price,msg\n09:00:01,buy,000001,a,gc_for3d,1,100,x\n"
        "09:00:02,tp_sell,000001,a,gc_for3d,1,110,x\n", encoding="utf-8-sig")
    monkeypatch.setattr(RA, "get_mode", lambda: "dryrun")
    tr = lambda s, b, sp, bd, open_=False: {"strategy": s, "qty": 10, "buy_price": b, "sell_price": sp,   # noqa: E731
                                            "buy_date": bd, "sell_date": "20261110", "open": open_}
    kiwoom = {"trades": [tr("high_500d_filt", 1000, 1100, "20261001"), tr("high_500d_filt", 1000, 900, "20261102"),
                         tr("high_500d_filt", 1000, "", "20261103", True)],
              "positions": [{"strategy": "high_500d_filt", "entry_date": "20261103", "pnl_pct": -2.0}]}
    real = {"trades": [], "positions": [{"strategy": "gc_for3d", "entry_date": "20261105", "pnl_pct": 1.0, "bot": False}]}
    monkeypatch.setattr(d, "get_kiwoom_mock", lambda *a, **k: real if k.get("acct") == "kiwoom_real" else kiwoom)
    monkeypatch.setattr(d, "get_kis_mock", lambda *a, **k: {"trades": [], "positions": []})
    monkeypatch.setattr(d, "get_ai_paper", lambda: {"start": "20260630", "updated": "x", "portfolios": {
        "ai": {"trades": [{"strategy": "gc_for3d", "entry_date": "20261020", "net_pct": 5.0, "pnl": 50000}],
               "positions": [{"strategy": "gc_for3d", "entry_date": "20261104", "pnl_pct": 3.0}]},
        "strength": {"trades": [], "positions": []}}})
    monkeypatch.setattr(VC, "strategy_usage", lambda today=None: {"gc_for3d": [{"place": "ai", "label": "AI 가상매매", "slots": 1}]})
    return d


def test_perf_all_merges_places_net_of_costs_and_aliases(dash):
    r = dash.get_strategy_perf_all()
    rows = {x["engine"]: x for x in r["rows"]}
    k = rows["star_high_500d_20"]["cells"]["kiwoom"]            # 라이브 별칭 high_500d_filt → 엔진 이름
    assert k["n"] == 2 and k["win_pct"] == 50.0 and k["open_n"] == 1 and k["open_avg_pct"] == -2.0
    assert k["avg_pct"] < 0 and k["pnl"] < 0, "+10% / -10% 에 매매비용을 빼면 평균·합계가 음수"
    g = rows["gc_for3d"]
    assert g["cells"]["ai"] == {"n": 1, "win_pct": 100.0, "avg_pct": 5.0, "pnl": 50000, "open_n": 1, "open_avg_pct": 3.0}
    assert g["cells"]["kiwoom_real"].get("dry") == 1 and g["cells"]["kiwoom_real"]["open_n"] == 0, \
        "본계좌: 드라이런 매수 건수만, 사용자 보유(bot 아님)는 안 셈"
    assert g["uses"][0]["label"] == "AI 가상매매" and g["total"]["n"] == 1
    assert "드라이런" in {p["key"]: p["note"] for p in r["places"]}["kiwoom_real"]


def test_perf_all_period_filter_by_entry_date(dash):
    r = dash.get_strategy_perf_all("2026-11-01", "20261130")
    rows = {x["engine"]: x for x in r["rows"]}
    k = rows["star_high_500d_20"]["cells"]["kiwoom"]
    assert k["n"] == 1 and k["win_pct"] == 0.0 and k["open_n"] == 1, "10-01 진입 매매는 빠짐"
    assert "ai" not in rows["gc_for3d"]["cells"] or rows["gc_for3d"]["cells"]["ai"]["n"] == 0
    with dash.app.test_client() as c:
        j = c.get("/api/strategy_perf_all?from=20261101", environ_base=LOCAL).get_json()
    assert j["ok"] and j["from"] == "20261101" and [p["key"] for p in j["places"]] == \
        ["kiwoom", "kis", "kiwoom_real", "ai", "strength", "disc", "replay_v2", "replay_ai"]


def test_wiring_ui():
    src = open(os.path.join(HERE, "integrated_dashboard_server.py"), encoding="utf-8").read()
    assert 'id="ch-perf"' in src and "function chPerfLoad" in src and "'ch-perf'," in src
    assert "function _useBadge" in src and "${_useBadge(r.used_elsewhere)}" in src and "${_useBadge(x.used_elsewhere)}" in src
    sr = open(os.path.join(HERE, "strategy_reco.py"), encoding="utf-8").read()
    assert '"slots": u.get("slots")' in sr


# ── [2026-12-07] 재현 칸(국내 전체 하나) + 전략 클릭 매매내역 ───────────────────────────────
def _replay(dash, tmp_path):
    import json
    t = lambda uni, code, bd, pct, pnl, why: {"계좌": "KIS 안D", "유니버스": uni, "모드": "account",  # noqa: E731
                                            "선정": "계좌 설정(강도 v2)", "전략": "gc_for3d", "종목코드": code,
                                            "종목명": "x", "시장": "코스피" if code == "005930" else "코스닥", "매수일": bd,
                                            "매수가": 1000, "수량": 10, "매도일": "" if why == "보유중(평가)" else "20261120",
                                            "매도가": 1100, "청산사유": why, "보유일": 15, "수익률%": pct, "손익(원)": pnl}
    (tmp_path / "results" / "universe_replay_latest.json").write_text(json.dumps({
        "generated": "2026-12-07 23:00", "mode_labels": {"account": "계좌 설정(강도 v2)"},
        "mode_notes": {"v2": "모든 계좌에서 '계좌 설정(강도 v2)'와 고르는 규칙이 같아 생략"}, "trades": [
        t("국내 전체", "005930", "20260801", 9.67, 967, "만기"), t("국내 전체", "000004", "20261203", -1.0, -100, "보유중(평가)"),
        t("코스닥만", "000005", "20260805", -5.0, -500, "손절(-26%)")]}, ensure_ascii=False), encoding="utf-8")


def test_perf_all_replay_places_not_in_total(dash, tmp_path):
    _replay(dash, tmp_path)
    r = dash.get_strategy_perf_all()
    g = {x["engine"]: x for x in r["rows"]}["gc_for3d"]
    assert g["cells"]["replay_v2"]["n"] == 1 and g["cells"]["replay_v2"]["open_n"] == 1, "통합 전 결과의 '코스닥만' 줄은 버림"
    assert g["total"]["n"] == 1, "재현(가정 매매)은 실제·가상 합계에 넣지 않는다"
    assert "3계좌 합" in {p["key"]: p["note"] for p in r["places"]}["replay_v2"]


def test_perf_all_trades_for_lists_every_place(dash, tmp_path):
    _replay(dash, tmp_path)
    with dash.app.test_client() as c:
        j = c.get("/api/strategy_perf_all?trades=gc_for3d", environ_base=LOCAL).get_json()
    places = [t["place"] for t in j["trades"]]
    assert j["engine"] == "gc_for3d" and set(places) == {"ai", "replay_v2"}
    assert j["trades"][0]["buy_date"] == "20261203" and j["trades"][0]["status"] == "보유중", "최근 진입 먼저"
    kp = [t for t in j["trades"] if t.get("code") == "005930"][0]
    assert kp["account"] == "KIS 안D" and kp["pct"] == 9.67 and "market" not in kp, "시장 구분 표시 없음"
    assert kp["selection"].startswith("계좌 설정"), "재현 매매는 선정 방식을 함께 보여준다"
    assert {p["key"]: p["note"] for p in j["places"]}["replay_v2"].startswith("선정: 강도 v2 점수 순 (= 계좌 설정(강도 v2))")
    k = dash.get_strategy_perf_all(trades_for="high_500d_filt")       # 라이브 별칭으로 불러도 엔진으로 맞춤
    assert k["engine"] == "star_high_500d_20" and {t["status"] for t in k["trades"]} >= {"보유중"}
    assert "trades" not in dash.get_strategy_perf_all(), "평소 표 요청엔 목록을 안 싣는다"


def test_wiring_trade_dropdown():
    src = open(os.path.join(HERE, "integrated_dashboard_server.py"), encoding="utf-8").read()
    assert "function chPerfToggle" in src and "chPerfToggle(this.closest('tr').dataset.eng)" in src
    assert "&trades=${encodeURIComponent(eng)}" in src and "d.dataset.detailOf" in src, "정렬 뒤에도 펼침 행 유지"


def test_perf_all_replay_columns_by_selection(dash, tmp_path):
    """[2026-12-08] 천억이 탭 재현 = 국내 전체 '강도 v2' 칸 + '개선 AI' 칸. 계좌 설정은 규칙이 같은 칸으로, 거래대금 순은 안 실음."""
    import json
    t = lambda mode, pct: {"계좌": "KIS 안D", "모드": mode, "선정": mode, "전략": "gc_for3d",  # noqa: E731
                           "종목코드": "000001", "종목명": "x", "매수일": "20260801", "매수가": 1000,
                           "수량": 1, "매도일": "20260820", "매도가": 1000, "청산사유": "만기", "수익률%": pct, "손익(원)": 0}
    f = tmp_path / "results" / "universe_replay_latest.json"
    f.write_text(json.dumps({"mode_labels": {"account": "계좌 설정(강도 v2)"}, "universe": "국내 전체", "max_hold": 3,
                             "mode_notes": {"v2": "같아 생략"},
                             "trades": [t("account", 5.0), t("tv", -9.0), t("ai", 1.0)]}, ensure_ascii=False), encoding="utf-8")
    r = dash.get_strategy_perf_all()
    c = {x["engine"]: x for x in r["rows"]}["gc_for3d"]["cells"]
    assert c["replay_v2"]["n"] == 1 and c["replay_v2"]["avg_pct"] == 5.0, "세 계좌가 다 강도 v2 → 계좌 설정 = 강도 v2 칸"
    assert c["replay_ai"]["n"] == 1 and c["replay_ai"]["avg_pct"] == 1.0
    notes = {p["key"]: p["note"] for p in r["places"]}
    assert "replay_acct" not in notes and "국내 전체 · 계좌마다 최대 3종목" in notes["replay_ai"]
    f.write_text(json.dumps({"mode_labels": {"account": "계좌 설정(전략별 강도 v2·개선 AI)"},
                             "trades": [t("account", 5.0), t("v2", 2.0), t("ai", 1.0)]}, ensure_ascii=False), encoding="utf-8")
    r = dash.get_strategy_perf_all()
    c = {x["engine"]: x for x in r["rows"]}["gc_for3d"]["cells"]
    assert c["replay_acct"]["avg_pct"] == 5.0 and c["replay_v2"]["avg_pct"] == 2.0, "섞여 있으면 '재현·계좌 설정' 칸을 따로"
    assert [p["key"] for p in r["places"]][-1] == "replay_acct"


def test_perf_all_replay_ensemble_column(dash, tmp_path):
    import json
    t = {"계좌": "KIS 안D", "모드": "ens", "선정": "강도 v2+AI 평균 순", "전략": "gc_for3d", "종목코드": "000001",
         "종목명": "x", "매수일": "20260801", "매수가": 1000, "수량": 1, "매도일": "20260820", "매도가": 1000,
         "청산사유": "만기", "수익률%": 3.0, "손익(원)": 0}
    (tmp_path / "results" / "universe_replay_latest.json").write_text(json.dumps(
        {"mode_notes": {"v2": "같아 생략"}, "trades": [t]}, ensure_ascii=False), encoding="utf-8")
    r = dash.get_strategy_perf_all()
    assert {x["engine"]: x for x in r["rows"]}["gc_for3d"]["cells"]["replay_ens"]["avg_pct"] == 3.0
    assert [p["key"] for p in r["places"]][-1] == "replay_ens"


def test_trades_carry_strength_score(dash, monkeypatch, tmp_path):
    """[§193] 펼침 표 '강도 점수' — 계좌는 score_ic, 강도·공시 가상은 score, AI 가상은 strength + AI 확률(ai_score), 재현은 '점수'."""
    _replay(dash, tmp_path)
    kiwoom = {"trades": [{"strategy": "gc_for3d", "qty": 10, "buy_price": 1000, "sell_price": 1100, "buy_date": "20261001",
                          "sell_date": "20261010", "open": False, "score_ic": 6.123},
                         {"strategy": "gc_for3d", "qty": 10, "buy_price": 1000, "sell_price": "", "buy_date": "20261201",
                          "sell_date": "", "open": True, "score_ic": None}], "positions": []}
    monkeypatch.setattr(dash, "get_kiwoom_mock", lambda *a, **k: kiwoom if not k.get("acct") else {"trades": [], "positions": []})
    monkeypatch.setattr(dash, "get_ai_paper", lambda: {"start": "20260630", "updated": "x", "portfolios": {
        "ai": {"trades": [{"strategy": "gc_for3d", "entry_date": "20261020", "net_pct": 5.0, "pnl": 1, "score": 0.6312, "strength": 5.4}],
               "positions": [{"strategy": "gc_for3d", "entry_date": "20261104", "pnl_pct": 3.0, "score": 0.55}]},
        "strength": {"trades": [{"strategy": "gc_for3d", "entry_date": "20261021", "net_pct": 1.0, "pnl": 1, "score": 7.1}],
                     "positions": []}}})
    T = dash.get_strategy_perf_all(trades_for="gc_for3d")["trades"]
    by = {(t["place"], t["buy_date"]): t for t in T}
    assert by[("kiwoom", "20261001")]["score"] == 6.12 and by[("kiwoom", "20261201")]["score"] is None
    assert by[("ai", "20261020")]["score"] == 5.4 and by[("ai", "20261020")]["ai_score"] == 0.63
    assert by[("ai", "20261104")]["score"] is None and by[("ai", "20261104")]["ai_score"] == 0.55, "옛 결과: 강도 없음 · AI 확률만"
    assert by[("strength", "20261021")]["score"] == 7.1 and "ai_score" not in by[("strength", "20261021")]
    assert by[("replay_v2", "20260801")]["score"] is None
    src = open(os.path.join(HERE, "integrated_dashboard_server.py"), encoding="utf-8").read()
    assert ">강도 점수</th>" in src and "t.ai_score!=null" in src
