# -*- coding: utf-8 -*-
"""
disc_rules.py — [§180] 공시 점수 규칙(공시 가상매매용). 주문 없음 · 읽기만. (2026-12-29)

공시 점수를 '더하는 점수'(강도 + n점)로 쓰지 않는 이유(§178 ①): 공시 지표를 강도 v2 에 더해 워크포워드로 학습해도
  59개 전략 중 17개만 나아짐(우연 기대 ≈ 20) · 상위 30% 차이 −0.006%p. 공시가 있는 매매가 1~3%라 순위상관이 작아
  점수를 거의 못 움직인다. 효과가 큰 드문 사건은 **규칙**(빼기·먼저 사기·팔기·더 들기)일 때 제 효과가 난다.
그래서 공시 점수 = 신호·보유 종목마다 아래 규칙에 걸린 표시(−1 감점 / 0 / +1 가점) + 그때 하는 행동:
  매수 전(신호일까지 7일 안, [신호일−7, 신호일] 달력일 — 18:30 신호 때 보이는 공시):
    −1  유상증자 · 결정 철회 · 전환청구권 행사  → 사지 않는다(§167과 같은 3유형, 본계좌 전략 매매 평균 −0.95~−1.76%, 승률 39~45%)
    +1  자사주 취득                               → 같은 날 신호 중 맨 앞 · 강도 기준 면제(전략 매매 평균 +5.70%, 승률 63%, 기준 +0.80%)
  보유 중(산 날 다음 날 ~ 전날 접수):
    −1  전환청구권 행사 · 최대주주 변경 · 결정 철회 → 다음 거래일 종가에 판다(§178 ② 보정 후 +1.9 / +2.5 / +3.4%p, §179 본계좌와 같음)
    +1  자사주 취득                               → 만기를 EXT_DAYS(10) 거래일 늦춘다(한 번만, 보정 후 +1.2%p · 중앙값 ≈0 — 약한 근거라 가상에서만 시험)
  둘 다 걸리면 감점이 먼저(매수 전 −1 이면 가점이 있어도 안 삼, 보유 중 −1 이면 연장 중이어도 팜).
자료: db/dart(19:00 수집) + db/dart_hist(과거) 날짜별 파일 — 원공시만(정정 제외), 자회사 공시 제외(§165). 파일이 없는 날은 공시 없음으로 본다.
"""
import csv
import os
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
DIRS = (os.path.join(HERE, "db", "dart"), os.path.join(HERE, "db", "dart_hist"))
LOOK = 7
BUY_BAD = ("유상증자", "결정 철회", "전환청구권 행사")
BUY_GOOD = ("자사주 취득",)
HOLD_BAD = ("전환청구권 행사", "최대주주 변경", "결정 철회")
HOLD_GOOD = ("자사주 취득",)
EXT_DAYS = 10
ALL_CATS = tuple(dict.fromkeys(BUY_BAD + BUY_GOOD + HOLD_BAD + HOLD_GOOD))


def _d(s):
    return datetime.strptime(str(s)[:8], "%Y%m%d")


def load_events(since, until=None, dirs=DIRS):
    """since~until(YYYYMMDD) 날짜 파일 → {종목: [(접수일, 유형, 제목)] 날짜순}. 규칙에 쓰는 유형만."""
    import dart_event_study as DS
    until = until or datetime.now().strftime("%Y%m%d")
    out, d, seen = {}, _d(since), set()
    while d <= _d(until):
        day = d.strftime("%Y%m%d")
        for base in dirs:
            p = os.path.join(base, f"{day[:4]}-{day[4:6]}", f"{day}.csv")
            if not os.path.exists(p):
                continue
            try:
                with open(p, encoding="utf-8-sig", newline="") as f:
                    for r in csv.DictReader(f):
                        rn = r.get("rcept_no")
                        if rn in seen:
                            continue
                        seen.add(rn)
                        code = str(r.get("stock_code") or "").strip()
                        if len(code) != 6:
                            continue
                        norm, corr, sub = DS.normalize(r.get("report_nm"))
                        if corr or sub:
                            continue
                        cat = DS.categorize(norm)
                        if cat in ALL_CATS:
                            out.setdefault(code, []).append((day, cat, str(r.get("report_nm") or "")))
            except Exception:
                continue
        d += timedelta(days=1)
    for v in out.values():
        v.sort()
    return out


class Rules:
    def __init__(self, events):
        self.ev = events or {}

    def between(self, code, after, through, cats):
        """(after, through] 접수 중 cats 유형 → [(일, 유형, 제목)]."""
        return [x for x in self.ev.get(str(code).zfill(6), []) if after < x[0] <= through and x[1] in cats]

    def buy(self, code, signal_date):
        """매수 전 공시 점수 → (점수 −1/0/+1, [유형]). 창 = [신호일−7, 신호일]."""
        sd = str(signal_date)[:8]
        lo = (_d(sd) - timedelta(days=LOOK + 1)).strftime("%Y%m%d")
        h = self.between(code, lo, sd, BUY_BAD + BUY_GOOD)
        bad = sorted({x[1] for x in h if x[1] in BUY_BAD})
        if bad:
            return -1, bad
        good = sorted({x[1] for x in h if x[1] in BUY_GOOD})
        return (1, good) if good else (0, [])

    def hold_bad(self, code, entry_date, through):
        h = self.between(code, str(entry_date)[:8], str(through)[:8], HOLD_BAD)
        return h[0] if h else None

    def hold_good(self, code, entry_date, through):
        h = self.between(code, str(entry_date)[:8], str(through)[:8], HOLD_GOOD)
        return h[0] if h else None
