"""
dart_backfill.py — DART 과거 공시 목록 받기 (유가·코스닥 상장사만, 빠짐없이) [§162]

  python dart_backfill.py                 # 2018-06-01(일봉 시작)부터 어제까지, 끊긴 곳부터 이어서
  python dart_backfill.py 20230101        # 시작일 지정(처음 한 번만 의미 있음)
  python dart_backfill.py status          # 진행 상황

저장: db/dart_hist/YYYY-MM/YYYYMMDD.csv (접수일별, 열은 DART list.json 그대로 + 중복은 rcept_no 로 제거)
진행: db/dart_hist/_state.json — next_start(다음에 받을 주의 첫날)

왜 따로 받나
  · 매일 19:00 수집(dart_collector.py)은 하루 1,000건(100건×10쪽)에서 잘려 공시가 많은 날 일부가 빠졌다(12-11 정확히 1,000건).
    그쪽 상한은 같이 늘렸지만(§162), 과거는 받은 적이 없어 2026-05 이전이 없다.
  · 여기서는 시장 구분(corp_cls Y=유가, K=코스닥)으로 나눠 한 주씩, 마지막 쪽까지 받는다. 펀드·기타법인(E·N)은 뺀다.
한도: DART 개인 키는 하루 호출 한도가 있다(약 2만 건). 한도 초과(status 020)면 그 자리에서 멈추고 다음 실행 때 이어 받는다.
"""
import csv
import glob
import json
import os
import sys
import time
from datetime import date, datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "db", "dart_hist")
DART_BASE = "https://opendart.fss.or.kr/api"
START_DEFAULT = "20180601"
CLASSES = ("Y", "K")
GAP = 0.12
FIELDS = ["corp_code", "corp_name", "stock_code", "corp_cls", "report_nm", "rcept_no", "flr_nm", "rcept_dt", "rm"]


class QuotaExceeded(Exception):
    pass


def _key():
    try:
        import config  # noqa: F401  (.env 로드)
    except Exception:
        pass
    k = os.getenv("DART_API_KEY", "").strip()
    if not k:
        raise RuntimeError(".env 에 DART_API_KEY 없음")
    return k


def fetch_range(get, key, bgn, end, cls, sleep=time.sleep):
    """bgn~end(YYYYMMDD), 시장 cls 의 공시 전부(마지막 쪽까지). get=requests.get 호환."""
    out, page = [], 1
    while True:
        params = {"crtfc_key": key, "bgn_de": bgn, "end_de": end, "corp_cls": cls,
                  "page_no": page, "page_count": 100}
        for attempt in range(3):
            sleep(GAP)
            try:
                j = get(f"{DART_BASE}/list.json", params=params, timeout=20).json()
                break
            except Exception as e:
                if attempt == 2:
                    raise RuntimeError(f"DART 호출 실패 {bgn}~{end} {cls} p{page}: {e}")
                sleep(2 * (attempt + 1))
        st = str(j.get("status", ""))
        if st == "013":                 # 데이터 없음
            return out
        if st == "020":
            raise QuotaExceeded(j.get("message", "요청 제한 초과"))
        if st != "000":
            raise RuntimeError(f"DART status={st} {j.get('message')}")
        out += j.get("list") or []
        if page >= int(j.get("total_page") or 1):
            return out
        page += 1


def _day_path(d):
    return os.path.join(OUT_DIR, f"{d[:4]}-{d[4:6]}", f"{d}.csv")


def save_rows(rows):
    """접수일별 파일에 합쳐 저장(rcept_no 로 중복 제거). → 저장한 날 수."""
    by_day = {}
    for r in rows:
        d = str(r.get("rcept_dt") or "")
        if len(d) == 8:
            by_day.setdefault(d, []).append(r)
    for d, rs in by_day.items():
        p = _day_path(d)
        have = {}
        if os.path.exists(p):
            with open(p, encoding="utf-8-sig", newline="") as f:
                have = {r["rcept_no"]: r for r in csv.DictReader(f)}
        for r in rs:
            have[str(r.get("rcept_no"))] = r
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
            w.writeheader()
            for k in sorted(have):
                w.writerow({c: have[k].get(c, "") for c in FIELDS})
        os.replace(tmp, p)
    return len(by_day)


def load_state():
    try:
        with open(os.path.join(OUT_DIR, "_state.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(st):
    os.makedirs(OUT_DIR, exist_ok=True)
    p = os.path.join(OUT_DIR, "_state.json")
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)
    os.replace(p + ".tmp", p)


def _d(s):
    return datetime.strptime(s, "%Y%m%d").date()


def run(start=None, today=None, get=None, key=None, sleep=time.sleep, log=print):
    """→ 'done' | 'quota' | 'error'. 한 주(월~일)씩 Y·K 를 받고 진행 저장."""
    if get is None:
        import requests
        get = requests.get
    key = key or _key()
    today = today or date.today()
    st = load_state()
    cur = _d(st.get("next_start") or start or START_DEFAULT)
    last = today - timedelta(days=1)
    n_rows = n_weeks = 0
    while cur <= last:
        wk_end = min(cur + timedelta(days=6 - cur.weekday()), last)
        b, e = cur.strftime("%Y%m%d"), wk_end.strftime("%Y%m%d")
        try:
            rows = []
            for cls in CLASSES:
                rows += fetch_range(get, key, b, e, cls, sleep=sleep)
        except QuotaExceeded as ex:
            log(f"[dart_backfill] 하루 한도 도달({ex}) — {b} 부터 다음 실행 때 이어 받음")
            st["next_start"] = b
            save_state(st)
            return "quota"
        except Exception as ex:
            log(f"[dart_backfill] 오류 {b}~{e}: {ex} — 다음 실행 때 이 주부터")
            st["next_start"] = b
            save_state(st)
            return "error"
        save_rows(rows)
        n_rows += len(rows)
        n_weeks += 1
        cur = wk_end + timedelta(days=1)
        st["next_start"] = cur.strftime("%Y%m%d")
        st["updated"] = datetime.now().strftime("%Y-%m-%d %H:%M")
        save_state(st)
        if n_weeks % 10 == 0:
            log(f"  … {e} 까지 · 이번 실행 {n_rows:,}건")
    log(f"[dart_backfill] 완료 — 이번 실행 {n_weeks}주 {n_rows:,}건 · 어제({last:%Y-%m-%d})까지")
    return "done"


def status():
    st = load_state()
    files = sorted(glob.glob(os.path.join(OUT_DIR, "*", "*.csv")))
    n = 0
    for p in files:
        with open(p, encoding="utf-8-sig") as f:
            n += max(0, sum(1 for _ in f) - 1)
    span = f"{os.path.basename(files[0])[:8]} ~ {os.path.basename(files[-1])[:8]}" if files else "-"
    print(f"받은 날 {len(files)}일 · 공시 {n:,}건 · 범위 {span} · 다음 시작 {st.get('next_start', START_DEFAULT)}")
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "status":
        return status()
    start = argv[0] if argv and argv[0].isdigit() and len(argv[0]) == 8 else None
    try:
        r = run(start)
    except Exception as e:
        print(f"[ERROR] {e}")
        return 1
    return 0 if r in ("done", "quota") else 1


if __name__ == "__main__":
    sys.exit(main())
