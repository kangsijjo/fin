# -*- coding: utf-8 -*-
"""데이터+로그 탭 수동 수집 버튼(§77) — 실행 대상 존재·매매시간 차단·날짜 자리표시자·버튼/깜빡임·스케줄러 지표 잡."""
import os
from datetime import datetime

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(HERE)
DATA_TASKS = ["backfill", "supply_demand", "macro", "credit", "program", "indicators", "foreign_ratio", "news",
              "after_market", "recheck"]


@pytest.fixture(scope="module")
def dash():
    import integrated_dashboard_server as d
    return d


def _target_exists(cmd, cwd):
    """명령에서 실행 대상(.py/.ps1/.bat 파일 또는 -m 모듈)이 실제로 있는가."""
    for i, x in enumerate(cmd):
        if x == "-m":
            mod = cmd[i + 1].replace(".", os.sep)
            return os.path.exists(os.path.join(cwd, mod + ".py")) or os.path.isdir(os.path.join(cwd, mod))
        if x.endswith((".py", ".ps1", ".bat")) and i > 0:
            p = x if os.path.isabs(x) or ":" in x else os.path.join(cwd, x)
            p = p.replace("\\\\", os.sep).replace("C:" + os.sep + "fin", ROOT).replace("C:\\fin", ROOT)
            return os.path.exists(p) or os.path.exists(os.path.join(cwd, os.path.basename(x)))
    return False


def test_every_data_button_targets_an_existing_script(dash):
    for t in DATA_TASKS:
        cmd = dash._resolve_cmd(dash._RUN_TASKS[t])
        cwd = dash._RUN_CWD.get(t, str(dash.BASE))
        cwd = cwd.replace("C:\\fin", ROOT).replace("\\", os.sep)
        if not os.path.isdir(cwd):
            cwd = os.path.join(ROOT, "Stock_AI_Project") if "Stock_AI" in cwd else HERE
        cmd = [c.replace("C:\\fin", ROOT).replace("\\", os.sep) for c in cmd]
        assert _target_exists(cmd, cwd), (t, cmd, cwd)


def test_trade_window_blocks_broker_tasks_only(dash):
    mon_0905 = datetime(2026, 10, 26, 9, 5)
    assert dash._trade_window_block("credit", mon_0905), "매수 시간엔 키움 키 쓰는 수집 차단"
    assert dash._trade_window_block("program", datetime(2026, 10, 26, 15, 21))
    assert dash._trade_window_block("credit", datetime(2026, 10, 26, 10, 0)) == ""
    assert dash._trade_window_block("macro", mon_0905) == "", "증권사 키 안 쓰는 수집은 언제나"
    assert dash._trade_window_block("credit", datetime(2026, 10, 25, 9, 5)) == "", "휴일은 막지 않음"
    # [2026-12-07] AI 파이프라인도 2단계 수집이 KIS 키를 쓴다 — 매매 시간엔 막고, 그 밖엔 연다
    assert dash._trade_window_block("ai_pipeline", datetime(2026, 12, 7, 15, 10))
    assert dash._trade_window_block("ai_pipeline", datetime(2026, 12, 7, 14, 26)) == ""


def test_date_placeholders_resolved_at_click_time(dash):
    cmd = dash._resolve_cmd(dash._RUN_TASKS["credit"], now=datetime(2026, 10, 26))
    assert "2026-09-11" in cmd and not any("{" in c for c in cmd)
    cmd = dash._resolve_cmd(dash._RUN_TASKS["program"], now=datetime(2026, 10, 26))
    assert "2026-09-26" in cmd


def test_buttons_and_freshness_wired():
    src = open(os.path.join(HERE, "integrated_dashboard_server.py"), encoding="utf-8").read()
    for t, fresh in (("program", "program_trading"), ("indicators", "korea_indicators"),
                     ("foreign_ratio", "foreign_ratio"), ("news", "news")):
        assert f"runTask('{t}'" in src and f'data-fresh="{fresh}"' in src, t
    for tbl in ("korea_indicators", "program_trading", "foreign_ratio"):
        assert f'("{tbl}",' in src, tbl
    assert "pbtCollect('all')" in src


def test_scheduler_indicator_job_collects_today_prices_first():
    src = open(os.path.join(ROOT, "Stock_AI_Project", "scheduler.py"), encoding="utf-8").read()
    body = src[src.index("def daily_indicators_job"):src.index("def kiwoom_daily_job")]
    assert body.index("run_pipeline('collect')") < body.index("run_pipeline('indicators')")


def test_scheduler_restart_stops_old_copy_first():
    """[2026-10-27] '스케줄러 재시작' 버튼이 돌던 스케줄러를 두고 하나 더 켜던 문제 — 이제 start_scheduler.bat 이 먼저 끈다."""
    bat = open(os.path.join(HERE, "start_scheduler.bat"), "rb").read().decode("ascii")
    assert bat.index("Stop-Process") < bat.index('start "StockAI-Scheduler"')
    assert "run_scheduler.bat" in bat, "재시작 루프도 끈다(안 끄면 30초 뒤 되살림)"
    src = open(os.path.join(HERE, "integrated_dashboard_server.py"), encoding="utf-8").read()
    body = src[src.index('if task == "scheduler_restart":'):src.index('if task not in _RUN_TASKS:')]
    assert "start_scheduler.bat" in body and "run_scheduler.bat\"" not in body


# ── [2026-12-07] 6/30~ 계좌 재현 패널(백테스트 탭) — 국내 전체 하나(코스닥/코스피 비교 작업 ①② 는 없앰) ──
HEAVY = ("universe_replay",)


def test_universe_tasks_registered_and_scripts_exist(dash):
    for t in HEAVY:
        assert t in dash._RUN_TASKS and t in dash._HEAVY_TASKS, t
        script = dash._RUN_TASKS[t][1]
        assert os.path.exists(os.path.join(HERE, os.path.basename(script))), script
    assert "kospi_backfill" not in dash._RUN_TASKS and "market_compare" not in dash._RUN_TASKS, "통합 결정으로 비교 작업 없앰"


def test_universe_tasks_blocked_in_trading_daytime(dash):
    mon = datetime(2026, 12, 7)                                   # 월요일(거래일)
    assert dash._heavy_window_block("universe_replay", mon.replace(hour=10))
    assert dash._heavy_window_block("universe_replay", mon.replace(hour=18, minute=40)), "18:30 신호 생성과 겹침"
    assert dash._heavy_window_block("universe_replay", mon.replace(hour=19)) == ""
    assert dash._heavy_window_block("universe_replay", datetime(2026, 12, 6, 10)) == "", "휴일은 막지 않음"
    assert dash._heavy_window_block("strategy_full", mon.replace(hour=10)) == "", "다른 작업엔 영향 없음"


def test_short_local_heavy_tasks_allowed_in_daytime_quiet_windows(dash):
    """[§129] 전략별 곡선·갭 검증·본계좌 보유·손익 탐색은 거래일 09:30~13:30 · 16:30~17:30 에도 시작할 수 있다.
    매수(09:00)·매도 예고(15:10)·매도(15:21)·일봉 수집(15:50)·신호(18:30) 근처는 그대로 막는다."""
    mon = datetime(2026, 12, 7)
    for t in ("strategy_curves", "gap_check", "real_exit_sweep"):
        for h, m in ((9, 30), (12, 17), (13, 29), (16, 30), (17, 29)):
            assert dash._heavy_window_block(t, mon.replace(hour=h, minute=m)) == "", (t, h, m)
        for h, m in ((8, 40), (9, 10), (13, 30), (15, 0), (16, 10), (17, 30), (18, 40)):
            msg = dash._heavy_window_block(t, mon.replace(hour=h, minute=m))
            assert msg and "09:30~13:30" in msg, (t, h, m)
        assert dash._heavy_window_block(t, mon.replace(hour=19)) == ""
    for t in ("universe_replay", "exit_reco", "ai_experiment", "ai_experiment_day"):   # 몇 시간짜리는 그대로 저녁·휴일만
        assert dash._heavy_window_block(t, mon.replace(hour=10)), t
    assert dash._LOW_PRI == getattr(__import__("subprocess"), "BELOW_NORMAL_PRIORITY_CLASS", 0)


def test_universe_api_reads_latest_results(dash, tmp_path, monkeypatch):
    import json
    res, daily = tmp_path / "results", tmp_path / "daily"
    for p in (res, daily):
        p.mkdir()
    for d in ("20180614", "20261207"):
        (daily / f"{d}.csv").write_text("code\n", encoding="utf-8")
    (daily / "_UNIFIED.json").write_text(json.dumps({"state": "merged", "merged_at": "2026-12-07 23:30"}), encoding="utf-8")
    (res / "universe_replay_latest.json").write_text(json.dumps({"summary": [{"계좌": "KIS 안D"}], "trades": []},
                                                                ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(dash, "RESULTS_DIR", res)
    monkeypatch.setattr(dash, "MACRO_DAILY", daily)
    monkeypatch.setattr(dash, "UNIFY_MARKER", daily / "_UNIFIED.json")
    r = dash.app.test_client().get("/api/universe").get_json()
    assert r["daily"] == {"first": "20180614", "last": "20261207", "n": 2}
    assert r["unify"]["state"] == "merged"
    assert r["replay"]["summary"][0]["계좌"] == "KIS 안D" and "compare" not in r and "kospi" not in r
    assert set(r["tasks"]) == set(HEAVY)


def test_universe_panel_wired():
    src = open(os.path.join(HERE, "integrated_dashboard_server.py"), encoding="utf-8").read()
    for t in HEAVY:
        assert f"uniRun('{t}'" in src, t
    assert "id=\"uni-sec\"" in src and "uniLoad();" in src and "'uni-trades-rows'" in src
    for gone in ("uni-f-uni", "uni-f-mkt", "uniCompare", "uni-cmp-rows", "market_compare_latest"):
        assert gone not in src, gone
    assert not os.path.exists(os.path.join(HERE, "market_compare.py")), "시장 비교 스크립트는 통합 결정으로 삭제"


def test_universe_replay_labels_selection_method():
    """[2026-12-07] 재현이 강도 v2·개선 AI 중 무엇으로 골랐는지 헷갈림 — 결과마다 '선정' 칸을 단다."""
    import universe_replay as UR
    assert "거래대금" in UR.SELECTION and "미사용" in UR.SELECTION
    tr = [{"계좌": "a", "선정": UR.SELECTION, "청산사유": "만기", "수익률%": 1.0}]
    eq = [{"계좌": "a", "날짜": "20260630", "총자산": 10_000_000}]
    assert UR.summarize(tr, eq, 10_000_000).iloc[0]["선정"] == UR.SELECTION
    src = open(os.path.join(HERE, "integrated_dashboard_server.py"), encoding="utf-8").read()
    assert 'id="uni-f-sel"' in src and "<th>선정</th>" in src and "점수를 매긴 신호 비율" in src


def _view():
    return {"priority": ["a", "b"], "engine": {"a": "ea", "b": "eb"}, "slots": {"a": 1, "b": 1},
            "stop": {}, "take": {}, "holding": {"a": 2, "b": 2}, "strength_version": "v2", "min_strength": 5.7,
            "min_ai": 5.0, "score_by": {"a": "v2", "b": "v2"}, "min_strength_by": {"a": 5.7, "b": 5.7}, "exempt": {"b"}}


def test_universe_replay_selection_rules():
    """[2026-12-07] 재현도 강도·AI 로 판단 — 계좌 설정 / 모두 v2 / 모두 AI / 거래대금(비교용)."""
    import universe_replay as UR
    r, lab = UR.selection_rules(_view(), "account")
    assert r["a"] == ("v2", 5.7, False) and r["b"][2] is True and lab == "계좌 설정(강도 v2)"
    r, lab = UR.selection_rules(_view(), "ai")
    assert r["a"] == ("ai", 5.0, False) and lab == "개선 AI 순", "AI 강제 줄은 AI 기준(기본 5)"
    r, lab = UR.selection_rules(_view(), "tv")
    assert r["a"][0] is None and lab.startswith("거래대금 순")


def test_universe_replay_account_mode_filters_and_orders_by_score():
    import universe_replay as UR
    cal = ["20260630", "20260701", "20260702", "20260703"]
    px = {d: {c: (1000.0, 1000.0, 1000.0) for c in ("000001", "000002", "000003", "000004")} for d in cal}
    sigs = {"ea": {"by": {"20260630": [("000001", 9e9), ("000002", 1e9)]}, "trades": []},
            "eb": {"by": {"20260630": [("000003", 9e9), ("000004", 1e9)]}, "trades": []}}
    sc = {"v2": {("ea", "000001", "20260630"): 3.0, ("ea", "000002", "20260630"): 8.0,   # 000001 은 기준 미달
                 ("eb", "000004", "20260630"): 9.0}}                                         # 000003 은 점수 없음(면제)
    tr, eq = UR.simulate(_view(), sigs, px, cal, {"fee_pct": 0, "slip_pct": 0, "tax_pct": 0}, 10_000_000, {},
                         "acc", mode="account", scores=sc)
    got = {t["전략"]: (t["종목코드"], t["점수"], t["선정"]) for t in tr}
    assert got["a"] == ("000002", 8.0, "계좌 설정(강도 v2)"), "기준(5.7) 미달 000001 은 거래대금이 커도 버림"
    assert got["b"][0] == "000004", "면제 전략도 점수 높은 순 — 점수 없는 000003 은 뒤"
    tr2, _ = UR.simulate(_view(), sigs, px, cal, {"fee_pct": 0, "slip_pct": 0, "tax_pct": 0}, 10_000_000, {},
                         "acc", mode="tv", scores=sc)
    assert {t["종목코드"] for t in tr2} == {"000001", "000003"}, "거래대금 순이면 점수와 무관"


def test_universe_replay_drops_modes_identical_to_account():
    """[2026-12-07] 세 계좌가 다 강도 v2 면 '강도 v2 순' = '계좌 설정' — 같은 결과 두 번(중복처럼 보임) 대신 생략."""
    import universe_replay as UR
    keep, notes = UR.dedupe_modes(["account", "v2", "ai", "tv"], {"k": _view()})
    assert keep == ["account", "ai", "tv"] and "v2" in notes and "계좌 설정" in notes["v2"]
    v = _view()
    v["score_by"] = {"a": "ai", "b": "v2"}                       # 본계좌처럼 한 전략이 AI 면 v2 순은 다른 결과
    keep, notes = UR.dedupe_modes(["account", "v2", "ai", "tv"], {"k": v})
    assert keep == ["account", "v2", "ai", "tv"] and not notes


def test_dashboard_replay_summary_is_per_mode():
    src = open(os.path.join(HERE, "integrated_dashboard_server.py"), encoding="utf-8").read()
    assert "선정 방식별 수익률%" in src and "mode_notes" in src and "const _uniKeep=" in src, "통합 전 결과는 국내 전체 줄만"


def test_universe_replay_max_hold_blocks_new_buys_until_sold():
    """[2026-12-07] 계좌 최대 보유 N — 다 차 있으면 매도로 빌 때까지 새로 안 삼(돈은 N칸으로 나눔)."""
    import universe_replay as UR
    cal = [f"202607{d:02d}" for d in range(1, 9)]
    codes = [f"00000{i}" for i in range(1, 7)]
    px = {d: {c: (1000.0, 1000.0, 1000.0) for c in codes} for d in cal}
    v = _view()
    v.update(slots={"a": 5, "b": 5}, holding={"a": 3, "b": 3}, exempt={"a", "b"})
    sigs = {"ea": {"by": {d: [(c, 1e9) for c in codes[:3]] for d in cal}, "trades": []},
            "eb": {"by": {d: [(c, 1e9) for c in codes[3:]] for d in cal}, "trades": []}}
    costs = {"fee_pct": 0, "slip_pct": 0, "tax_pct": 0}
    tr, eq = UR.simulate(v, sigs, px, cal, costs, 9_000_000, {}, "acc", mode="tv", max_hold=3)
    assert max(e["보유종목수"] for e in eq) == 3
    first = [t for t in tr if t["매수일"] == cal[0]]
    assert len(first) == 3 and {t["전략"] for t in first} == {"a"}, "빈 칸 3개는 우선순위 높은 전략부터"
    assert all(abs(t["매수금액"] - 3_000_000) < 1000 for t in first), "돈은 3칸으로 나눔"
    assert not [t for t in tr if cal[0] < t["매수일"] < cal[3]], "가득 찬 동안(만기 3일째 매도 전)은 새 매수 없음"
    tr0, eq0 = UR.simulate(v, sigs, px, cal, costs, 9_000_000, {}, "acc", mode="tv")
    assert max(e["보유종목수"] for e in eq0) == 6, "한도 없으면 계좌 설정(전략별 칸) 그대로"


def test_dashboard_replay_max_hold_input():
    src = open(os.path.join(HERE, "integrated_dashboard_server.py"), encoding="utf-8").read()
    assert 'id="uni-maxhold"' in src and 'cmd += ["--max-hold", mh]' in src and "0 <= int(mh) <= 20" in src and 'value="3"' in src


def test_universe_replay_ensemble_mode():
    """[2026-12-08] 강도 v2+AI 평균(ens) 선정 — 같은 0~10 척도라 평균, 기준은 그 전략 기준 그대로."""
    import universe_replay as UR
    assert "ens" in UR.MODES and UR.VER_NAME["ens"] == "강도 v2+AI 평균"
    r, lab = UR.selection_rules(_view(), "ens")
    assert r["a"] == ("ens", 5.7, False) and lab == "강도 v2+AI 평균 순"
    keep, _ = UR.dedupe_modes(["account", "v2", "ai", "ens", "tv"], {"k": _view()})
    assert keep == ["account", "ai", "ens", "tv"], "평균은 계좌 설정(v2)과 규칙이 달라 남는다"


def test_universe_replay_ensemble_scores_average(monkeypatch, tmp_path):
    import sys
    import types
    import numpy as np
    import pandas as pd
    import universe_replay as UR
    T = types.SimpleNamespace
    sigs = {"e1": {"by": {}, "trades": [T(code="1", entry_date="20260701"), T(code="2", entry_date="20260702")]}}
    pkl = tmp_path / "e1_train.pkl"
    pd.DataFrame({"x": [1]}).to_pickle(pkl)
    monkeypatch.setitem(sys.modules, "strength_backtest",
                        T(trade_features=lambda df, tr, log=None: pd.DataFrame({"f": range(len(tr))})))
    monkeypatch.setitem(sys.modules, "strength_model",
                        T(train_path=lambda e: str(pkl), walk_forward=lambda t, X, y: (np.array([4.0, 6.0]), {})))
    monkeypatch.setitem(sys.modules, "ai_features", T(panel=lambda df: None, attach=lambda X, pan=None: X))
    monkeypatch.setitem(sys.modules, "ai_model",
                        T(load_tables=lambda pan=None: None,
                          walk_forward=lambda Ta, X, y, e: (np.array([8.0, np.nan]), {})))
    sc, cov, w = UR.score_signals(["ens"], sigs, pd.DataFrame(), log=lambda *a: None)
    assert not w
    assert sc["ens"][("e1", "000001", "20260701")] == 6.0, "두 점수 평균"
    assert sc["ens"][("e1", "000002", "20260702")] == 6.0, "AI 가 없으면 v2 값"
    assert cov["ens"] == [2, 2]


def test_replay_strategy_curves_add_up_to_account():
    """[2026-12-08] 전략별 누적 손익(실현 + 그날 종가 평가) 합 = 계좌 총자산 변화."""
    import universe_replay as UR
    cal = ["20260630", "20260701", "20260702", "20260703"]
    px = {"20260630": {"000001": (1000.0, 1000.0, 1000.0), "000002": (1000.0, 1000.0, 1000.0)},
          "20260701": {"000001": (1000.0, 1100.0, 1100.0), "000002": (1000.0, 1000.0, 900.0)},
          "20260702": {"000001": (1100.0, 1200.0, 1200.0), "000002": (900.0, 900.0, 950.0)},
          "20260703": {"000001": (1200.0, 1200.0, 1200.0), "000002": (950.0, 950.0, 950.0)}}
    v = _view()
    v["exempt"] = {"a", "b"}
    sigs = {"ea": {"by": {"20260630": [("000001", 9e9)]}, "trades": []},
            "eb": {"by": {"20260630": [("000002", 9e9)]}, "trades": []}}
    tr, eq = UR.simulate(v, sigs, px, cal, {"fee_pct": 0.015, "slip_pct": 0, "tax_pct": 0.2}, 10_000_000, {}, "acc",
                         mode="tv", max_hold=0)
    C = UR.strategy_curves(eq)
    assert C["dates"] == cal and {s["전략"] for s in C["series"]} == {"a", "b"}
    for i in range(len(cal)):
        assert abs(sum(s["pnl"][i] for s in C["series"]) - (eq[i]["총자산"] - 10_000_000)) <= 2
    a = [s for s in C["series"] if s["전략"] == "a"][0]["pnl"]
    assert a[0] == 0 and a[1] > 0 and a[-1] == a[1], "a: 산 날 0 → 오른 날 만기(2일) 청산 → 그 뒤엔 실현손익 그대로"


def test_dashboard_strategy_curves_and_no_intraday_tab():
    src = open(os.path.join(HERE, "integrated_dashboard_server.py"), encoding="utf-8").read()
    assert "showTab('stratcurve')" in src and "function scDraw()" in src and "function scOpen(st)" in src   # 곡선은 전략별 곡선 탭으로
    assert 'id="sc-modal"' in src and "scHover(event)" in src and "e.key==='Escape'" in src
    assert 'id="tab-intraday"' not in src and "showTab('intraday')" not in src, "장중시황 탭 없앰"
