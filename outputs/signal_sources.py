# -*- coding: utf-8 -*-
"""[§157 2026-12-24] 신호 파일 한 곳 정리 — 모의계좌(안C·안D)를 끝낸 뒤 '지금 만들어지는 신호'가 어디 있는지.

  본계좌   db/kiwoom_real/signals.csv   live_signal.py(18:30 · 대시보드 [본계좌 신호])
  가상매매 db/virtual_signals.csv       virtual_signal.py(18:31 · [가상매매 신호·재계산]) — 강도·AI 가상 장부 전략 전부
  옛 모의  paper_signals.csv(키움 안C) · kis_paper_signals.csv(KIS 안D) — 끝낸 계좌는 더 쌓이지 않음(과거 기록으로만)

active() = 지금 쌓이는 파일(끝내지 않은 모의 계좌가 있으면 그 파일도). 하루 요약·점검·신용 수집 대상이 이걸 본다.
"""
import csv
import os

HERE = os.path.dirname(os.path.abspath(__file__))
REAL = os.path.join("db", "kiwoom_real", "signals.csv")
VIRTUAL = os.path.join("db", "virtual_signals.csv")
LEGACY = {"kiwoom": "paper_signals.csv", "kis": "kis_paper_signals.csv"}
LABEL = {REAL: "본계좌", VIRTUAL: "가상매매", "paper_signals.csv": "키움 모의", "kis_paper_signals.csv": "KIS 모의"}


def _retired(acct):
    try:
        import retired as RT
        return RT.is_retired(acct)
    except Exception:
        return False


def active(base=HERE):
    """지금 새 신호가 쌓이는 파일들(상대경로 → base 기준 절대경로)."""
    rel = [REAL, VIRTUAL] + [p for a, p in LEGACY.items() if not _retired(a)]
    return [os.path.join(base, p) for p in rel]


def every(base=HERE):
    """과거 기록까지 전부(신용 수집 대상처럼 '최근 N일 신호 종목'이 필요한 곳)."""
    return [os.path.join(base, p) for p in [REAL, VIRTUAL] + list(LEGACY.values())]


def label(path):
    for k, v in LABEL.items():
        if os.path.normpath(path).endswith(os.path.normpath(k)):
            return v
    return os.path.basename(path)


def rows(paths):
    """[(경로, 행)] — 없는 파일은 건너뜀."""
    out = []
    for p in paths:
        if not os.path.exists(p):
            continue
        try:
            with open(p, encoding="utf-8-sig", newline="") as f:
                for r in csv.DictReader(f):
                    out.append((p, r))
        except Exception:
            continue
    return out


def latest_date(paths):
    """가장 최근 signal_date(YYYYMMDD) — 없으면 ''."""
    best = ""
    for _, r in rows(paths):
        d = str(r.get("signal_date", "")).replace("-", "")[:8]
        if d > best:
            best = d
    return best
