# -*- coding: utf-8 -*-
"""
prelim_parse.py — [§191] DART 잠정실적 공시 원문(zip) → 표 숫자. 조회·읽기만, 주문 없음.

  python prelim_parse.py            # db/estimates/prelim/*.zip → db/estimates/prelim_parsed.csv + 읽기 성공률
  python prelim_parse.py --sample   # 받은 것 중 20건만 읽어 화면에 보여 줌(형식 확인)

표 모양(2018~2026 공통 뼈대): 머리줄 '당기실적 · 전기실적 · 전기대비 · 전년동기실적 · 전년동기대비', 그 아래
  '매출액/영업이익/법인세비용차감전계속사업이익/당기순이익/지배기업 소유주지분 순이익' × '당해실적/누계실적'.
  해마다 칸 합치기(colspan)·증감 칸 개수가 달라서, 칸을 펼친 위치(머리줄의 '당기실적'·'전년동기실적' 열)로 값을 읽는다.
뽑는 값(당해실적 줄): 당기 · 전기 · 전년동기 — 매출액(rev) · 영업이익(op) · 세전이익(pti) · 당기순이익(ni).
  금액 단위(천원·백만원·억원·원)는 원 단위로 환산한 scale 열로 남김(비율은 단위와 무관).
기간 종류(kind): 분기(Q·분기·약 90일) · 월(월별 공시·약 30일) · 반기 · 연 · 모름. 연구는 분기만 쓴다(월별 매출 공시는 성격이 다름).
"""
import glob
import os
import re
import sys
import zipfile
from html.parser import HTMLParser

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
EST_DIR = os.path.join(HERE, "db", "estimates")
LABELS = {"rev": ("매출액", "수익(매출액)", "영업수익", "매출"), "op": ("영업이익",),
          "pti": ("법인세비용차감전", "세전"), "ni": ("당기순이익",)}
UNITS = {"원": 1, "천원": 1e3, "백만원": 1e6, "억원": 1e8, "십억원": 1e9}


class _Tables(HTMLParser):
    """표 → [줄 → [(글자, colspan)]]. 표 안의 표는 따로."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables, self._stack, self._row, self._cell, self._span = [], [], None, None, 1

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if t == "table":
            self._stack.append([])
        elif t == "tr" and self._stack:
            self._row = []
        elif t in ("td", "th") and self._row is not None:
            a = dict((k.lower(), v) for k, v in attrs)
            try:
                self._span = max(1, int(a.get("colspan") or 1))
            except ValueError:
                self._span = 1
            self._cell = []
        elif t == "br" and self._cell is not None:
            self._cell.append(" ")

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in ("td", "th") and self._cell is not None and self._row is not None:
            self._row.append((re.sub(r"\s+", " ", "".join(self._cell)).strip(), self._span))
            self._cell = None
        elif t == "tr" and self._row is not None and self._stack:
            self._stack[-1].append(self._row)
            self._row = None
        elif t == "table" and self._stack:
            self.tables.append(self._stack.pop())

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


def _expand(row):
    out = []
    for txt, sp in row:
        out += [txt] * sp
    return out


def _norm(s):
    return re.sub(r"\s+", "", str(s))


def num(s):
    """'1,234' · '-1,045' · '△1,234' · '(1,234)' · '-1,178 (16.43%)' → 첫 금액. '-'·빈칸 → NaN."""
    t = str(s).strip()
    if not t:
        return np.nan
    t = t.replace("△", "-").replace("▲", "-").replace("−", "-")
    m = re.match(r"^\(?\s*(-?\s*[\d,]+(?:\.\d+)?)\s*\)?", t)
    if not m:
        return np.nan
    v = m.group(1).replace(",", "").replace(" ", "")
    if v in ("", "-"):
        return np.nan
    x = float(v)
    if t.startswith("(") and t.split(")")[0].replace(",", "").replace("(", "").strip().replace(".", "", 1).isdigit():
        x = -x                                            # (1,234) = 음수 표기
    return x


def read_doc(path):
    with zipfile.ZipFile(path) as z:
        names = [n for n in z.namelist() if n.lower().endswith((".xml", ".htm", ".html"))] or z.namelist()
        b = z.read(names[0])
    for enc in ("utf-8", "cp949", "euc-kr"):
        try:
            return b.decode(enc)
        except UnicodeDecodeError:
            continue
    return b.decode("utf-8", "replace")


def _kind(period, text, report_nm=""):
    p = str(period)
    if "월별" in str(report_nm) or "monthly" in str(report_nm).lower():
        return "month"
    if re.search(r"Q|분기", p):
        return "quarter"
    if "반기" in p:
        return "half"
    m = re.findall(r"(20\d\d)[-.](\d\d)[-.](\d\d)", p)
    if len(m) < 2:                                         # 2026 형식: '실적기간' 표의 당기 시작~끝(제목 날짜 뒤)
        i = text.find("실적기간")
        m = re.findall(r"(20\d\d)[-.](\d\d)[-.](\d\d)", text[i:i + 400]) if i >= 0 else []
    if len(m) >= 2:
        a = pd.Timestamp(f"{m[0][0]}-{m[0][1]}-{m[0][2]}")
        b = pd.Timestamp(f"{m[1][0]}-{m[1][1]}-{m[1][2]}")
        d = (b - a).days
        if 80 <= d <= 100:
            return "quarter"
        if 25 <= d <= 35:
            return "month"
        if 170 <= d <= 190:
            return "half"
        if 350 <= d <= 370:
            return "year"
    if re.search(r"\d{1,2}\s*월", p):
        return "month"
    if re.search(r"(19|20)?\d\d\s*년", p):
        return "year"
    return "unknown"


def parse(html, report_nm=""):
    """원문 → dict(kind, unit, scale, consolidated, period, rev/op/pti/ni × cur/prev/py). 표를 못 찾으면 ok=False."""
    p = _Tables()
    try:
        p.feed(html)
    except Exception:
        pass
    text = re.sub(r"<[^>]+>", " ", re.sub(r"<style.*?</style>", " ", html, flags=re.S | re.I))
    text = re.sub(r"\s+", " ", text)
    mu = re.search(r"단위\s*[:：]?\s*(십억원|억원|백만원|천원|원)", text)
    out = {"ok": False, "unit": mu.group(1) if mu else "", "scale": UNITS.get(mu.group(1), np.nan) if mu else np.nan,
           "consolidated": "연결" in str(report_nm) or "연결실적" in text[:5000], "period": "", "kind": "unknown"}
    for tb in p.tables:
        rows = [_expand(r) for r in tb]
        hi = None
        for i, r in enumerate(rows):
            nr = [_norm(c) for c in r]
            if "당기실적" in nr and any(c.startswith("전년동기실적") for c in nr):
                hi = i
                break
        if hi is None:
            continue
        nr = [_norm(c) for c in rows[hi]]
        c_cur = nr.index("당기실적")
        c_prev = nr.index("전기실적") if "전기실적" in nr else None
        c_py = next(j for j, c in enumerate(nr) if c.startswith("전년동기실적"))
        if hi + 1 < len(rows):            # 기간 줄은 머리줄의 합친 칸(rowspan)이 빠져 위치가 밀림 → 숫자가 든 첫 칸 = 당기
            out["period"] = next((c for c in rows[hi + 1] if re.search(r"\d", c)), "")
        got = 0
        for r in rows[hi + 1:]:
            nr2 = [_norm(c) for c in r]
            if not nr2:
                continue
            for key, labs in LABELS.items():
                if f"{key}_cur" in out:
                    continue
                lab_ok = any(any(c.startswith(_norm(l)) for l in labs) for c in nr2[:2])
                if not lab_ok:
                    continue
                if "누계실적" in nr2[:3] and "당해실적" not in nr2[:3]:
                    continue
                if key == "ni" and any("지배" in c for c in nr2[:2]):
                    continue
                if key == "rev" and any(c.startswith("총매출") for c in nr2[:2]):
                    continue
                if max(c_cur, c_py) >= len(r):
                    continue
                out[f"{key}_cur"] = num(r[c_cur])
                out[f"{key}_prev"] = num(r[c_prev]) if c_prev is not None and c_prev < len(r) else np.nan
                out[f"{key}_py"] = num(r[c_py])
                got += 1
        if got:
            out["ok"] = True
            break
    out["kind"] = _kind(out["period"], text, report_nm)
    return out


def run(est_dir=None, sample=0, log=print):
    est_dir = est_dir or EST_DIR
    lst_p = os.path.join(est_dir, "prelim_list.csv")
    lst = pd.read_csv(lst_p, dtype=str) if os.path.exists(lst_p) else pd.DataFrame(columns=["code", "date", "rcept_no", "report_nm"])
    meta = {r.rcept_no: r for r in lst.itertuples(index=False)}
    zips = sorted(glob.glob(os.path.join(est_dir, "prelim", "*.zip")))
    if sample:
        zips = zips[:: max(1, len(zips) // sample)][:sample]
    rows = []
    for z in zips:
        rn = os.path.basename(z)[:-4]
        m = meta.get(rn)
        nm = getattr(m, "report_nm", "") if m is not None else ""
        try:
            d = parse(read_doc(z), nm)
        except Exception as e:
            d = {"ok": False, "err": f"{type(e).__name__}"}
        d.update({"rcept_no": rn, "code": getattr(m, "code", "") if m is not None else "",
                  "date": getattr(m, "date", rn[:8]) if m is not None else rn[:8], "report_nm": nm})
        rows.append(d)
    P = pd.DataFrame(rows)
    if not len(P):
        log("[prelim-parse] 받은 원문 없음 — python estimate_backfill.py prelim 먼저")
        return P
    cols = ["code", "date", "rcept_no", "report_nm", "ok", "kind", "unit", "scale", "consolidated", "period"] + \
        [f"{k}_{w}" for k in LABELS for w in ("cur", "prev", "py")]
    for c in cols:
        if c not in P:
            P[c] = np.nan
    P = P[cols]
    q = P[P["kind"] == "quarter"]
    log(f"[prelim-parse] 원문 {len(P):,}건 · 표 읽음 {P['ok'].mean() * 100:.1f}% · 분기 {len(q):,} · "
        f"분기 중 영업이익 숫자 {q['op_cur'].notna().mean() * 100 if len(q) else 0:.1f}% · 매출 {q['rev_cur'].notna().mean() * 100 if len(q) else 0:.1f}% · "
        f"단위 못 찾음 {P['scale'].isna().mean() * 100:.1f}%")
    log("  종류: " + " · ".join(f"{k} {v:,}" for k, v in P["kind"].value_counts().items()))
    if not sample:
        P.to_csv(os.path.join(est_dir, "prelim_parsed.csv"), index=False, encoding="utf-8-sig")
    return P


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    os.chdir(HERE)
    sample = 20 if "--sample" in argv else 0
    P = run(sample=sample)
    if sample and len(P):
        with pd.option_context("display.width", 250, "display.max_columns", 30):
            print(P[["code", "date", "kind", "unit", "period", "rev_cur", "rev_py", "op_cur", "op_py", "ni_cur", "ni_py"]].to_string())
    return 0


if __name__ == "__main__":
    sys.exit(main())
