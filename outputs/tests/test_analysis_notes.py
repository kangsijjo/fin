# -*- coding: utf-8 -*-
"""[§116 2026-12-10] 데이터+로그 탭 '분석 기록' — analysis/*.md 목록·본문."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
OUTPUTS = os.path.dirname(HERE)
sys.path.insert(0, OUTPUTS)


def test_list_and_read(tmp_path, monkeypatch):
    import integrated_dashboard_server as D
    d = tmp_path / "analysis"
    d.mkdir()
    (d / "20261201_a.md").write_text("# 옛 기록\n\n> 요약: 하나\n본문", encoding="utf-8")
    (d / "20261210_b.md").write_text("# 새 기록\n> 요약: 둘\n", encoding="utf-8")
    (d / "memo.txt").write_text("x", encoding="utf-8")
    monkeypatch.setattr(D, "ANALYSIS_DIR", d)
    c = D.app.test_client()
    ns = c.get("/api/analysis_notes").get_json()["notes"]
    assert [n["name"] for n in ns] == ["20261210_b.md", "20261201_a.md"], "날짜 파일명 최신순, .md 만"
    assert ns[0]["title"] == "새 기록" and ns[0]["summary"] == "요약: 둘"
    r = c.get("/api/analysis_note/20261201_a.md").get_json()
    assert "본문" in r["content"]


def test_path_traversal_blocked(tmp_path, monkeypatch):
    import integrated_dashboard_server as D
    monkeypatch.setattr(D, "ANALYSIS_DIR", tmp_path)
    c = D.app.test_client()
    assert c.get("/api/analysis_note/..%2F..%2Fsecret.md").status_code in (400, 404)
    assert c.get("/api/analysis_note/x.txt").status_code == 400
    assert c.get("/api/analysis_note/none.md").status_code == 404


def test_first_note_exists_and_ui_wired():
    p = os.path.join(OUTPUTS, "analysis", "20261210_real_account_exit_review.md")
    txt = open(p, encoding="utf-8").read()
    assert txt.startswith("# ") and "\n> 요약:" in txt
    src = open(os.path.join(OUTPUTS, "integrated_dashboard_server.py"), encoding="utf-8").read()
    assert 'id="an-rows"' in src and "loadAnalysisNotes();" in src
