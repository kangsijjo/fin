# -*- coding: utf-8 -*-
"""[2026-12-08] 대시보드 어디서든 CAGR·MDD·샤프 머리글/카드에 마우스를 올리면 뜻이 보인다(_metricTips)."""
import os

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _src():
    return open(os.path.join(HERE, "integrated_dashboard_server.py"), encoding="utf-8").read()


def test_metric_tips_wired():
    s = _src()
    assert "function _metricTips()" in s and "_METRIC_TIP_RULES=" in s
    assert "document.querySelectorAll('th, .stat .l')" in s, "표 머리글과 요약 카드 이름"
    i = s.index("function _tblWatchAll(){")
    body = s[i:i + 900]
    assert body.count("_metricTips();") == 2, "처음 한 번 + 화면이 바뀔 때마다"
    assert "_pbtTipInit();" in body, "말풍선은 백테스트 탭을 안 열어도 어디서나"
    for k in ("cagr:'CAGR = 연평균 수익률", "mdd:'MDD = 최대 낙폭", "sharpe:'샤프 = 수익의"):
        assert k in s, "설명 문구는 기간 백테스트와 같은 _PBT_TIPS"
    assert "z-index:10001" in s, "전략별 곡선 팝업(9999) 위에도 보이게"
