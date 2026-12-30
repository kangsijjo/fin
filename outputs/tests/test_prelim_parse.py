# -*- coding: utf-8 -*-
"""[§191] 잠정실적 원문 읽기 — 해마다 다른 칸 합치기·증감 칸 개수, 단위, 기간 종류."""
import zipfile

import numpy as np

import prelim_parse as PP


def _td(t, cs=1, rs=1):
    return f'<td colspan="{cs}" rowspan="{rs}"><span>{t}</span></td>'


def _doc(head, per, cells, unit="백만원", title="연결재무제표기준영업(잠정)실적(공정공시)"):
    rows = ["<tr>" + _td("1. 연결실적내용", 4) + _td(f"단위 : {unit}, %", 3) + "</tr>", "<tr>" + head + "</tr>", "<tr>" + per + "</tr>"]
    for lab, cur, acc in cells:
        rows.append("<tr>" + _td(lab, 1, 2) + _td("당해실적") + "".join(_td(c) for c in cur) + "</tr>")
        rows.append("<tr>" + _td("누계실적") + "".join(_td(c) for c in acc) + "</tr>")
    return f"<html><head><title>X/{title}</title><style>td{{}}</style></head><body><table>{''.join(rows)}</table></body></html>"


def test_num():
    assert PP.num("1,234") == 1234 and PP.num("-1,045") == -1045 and PP.num("△12") == -12
    assert PP.num("(1,234)") == -1234 and PP.num("-1,178 (16.43%)") == -1178
    assert np.isnan(PP.num("-")) and np.isnan(PP.num("")) and np.isnan(PP.num("흑자전환"))


def test_parse_2024_style():
    head = _td("구분", 2, 2) + _td("당기실적") + _td("전기실적") + _td("전기대비증감율(%)", 1, 2) + _td("전년동기실적") + _td("전년동기대비증감율(%)", 1, 2)
    per = _td("('23년 4분기 )") + _td("('23년 3분기 )") + _td("('22년 4분기 )")
    cells = [("매출액", ["119,536", "126,697", "-5.65", "46,149", "159.02"], ["411,612", "292,076", "-", "114,969", "258"]),
             ("영업이익", ["11,447", "13,214", "-13.37", "-15,976", "흑자전환"], ["1", "2", "-", "3", "4"]),
             ("당기순이익", ["15,391", "16,067", "-4.21", "10,804", "42.46"], ["1", "2", "-", "3", "4"]),
             ("지배기업 소유주지분 순이익", ["12,843", "1", "1", "8,845", "1"], ["1", "2", "-", "3", "4"])]
    d = PP.parse(_doc(head, per, cells), "연결재무제표기준영업(잠정)실적(공정공시)")
    assert d["ok"] and d["kind"] == "quarter" and d["unit"] == "백만원" and d["scale"] == 1e6 and d["consolidated"]
    assert (d["rev_cur"], d["rev_prev"], d["rev_py"]) == (119536, 126697, 46149)
    assert (d["op_cur"], d["op_py"]) == (11447, -15976) and (d["ni_cur"], d["ni_py"]) == (15391, 10804), "지배주주 줄 말고 당기순이익"


def test_parse_2026_style_two_level_header():
    """전기대비·전년동기대비가 두 칸(증감율 · 흑자적자전환여부)으로 합쳐진 머리줄."""
    head = _td("구분(단위 : 억원, %)", 2, 2) + _td("당기실적") + _td("전기실적") + _td("전기대비", 2) + _td("전년동기실적") + _td("전년동기대비", 2)
    per = _td("(26.3Q)") + _td("(26.2Q)") + _td("증감율(%)") + _td("흑자적자전환여부") + _td("(25.3Q)") + _td("증감율(%)") + _td("흑자적자전환여부")
    cells = [("매출액", ["4,771", "41", "11,536.6", "-", "168", "2,739.9", "-"], ["1"] * 7),
             ("영업이익", ["-300", "-", "-", "-", "200", "-", "적자전환"], ["1"] * 7)]
    d = PP.parse(_doc(head, per, cells, unit="억원"))
    assert d["kind"] == "quarter" and d["period"] == "(26.3Q)" and d["scale"] == 1e8
    assert (d["rev_cur"], d["rev_prev"], d["rev_py"]) == (4771, 41, 168) and (d["op_cur"], d["op_py"]) == (-300, 200)
    assert np.isnan(d.get("ni_cur", np.nan))


def test_kind_month_and_run(tmp_path):
    head = _td("구분", 2, 2) + _td("당기실적") + _td("전기실적") + _td("전기대비증감율(%)", 1, 2) + _td("전년동기실적") + _td("전년동기대비증감율(%)", 1, 2)
    per = _td("(25년2월)") + _td("(25년1월)") + _td("(24년2월)")
    html = _doc(head, per, [("매출액", ["12,062", "17,129", "-29.6", "13,088", "-7.8"], ["1"] * 5)], unit="억원")
    assert PP.parse(html, "영업(잠정)실적(공정공시)")["kind"] == "month"
    assert PP._kind("(2021.01.01~2021.03.31)", "") == "quarter"
    (tmp_path / "prelim").mkdir()
    with zipfile.ZipFile(tmp_path / "prelim" / "R1.zip", "w") as z:
        z.writestr("R1.xml", html.encode("cp949"))
    (tmp_path / "prelim_list.csv").write_text("code,date,rcept_no,report_nm,corp_code\n000001,20250312,R1,영업(잠정)실적(공정공시),1\n",
                                              encoding="utf-8-sig")
    P = PP.run(str(tmp_path), log=lambda *a: None)
    assert len(P) == 1 and P.iloc[0]["code"] == "000001" and P.iloc[0]["rev_cur"] == 12062 and P.iloc[0]["kind"] == "month"
    assert (tmp_path / "prelim_parsed.csv").exists()
