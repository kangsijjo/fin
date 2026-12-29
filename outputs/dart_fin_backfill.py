"""
dart_fin_backfill.py — 상장사 주요 재무(매출·영업이익·순이익·자산·부채·자본) 과거 받기 [§171]

  python dart_fin_backfill.py            # 2017~올해 · 1분기/반기/3분기/사업보고서 · 이어 받기
  python dart_fin_backfill.py status

DART '다중회사 주요계정'(fnlttMultiAcnt) — 한 번에 회사 100곳. 회사 목록은 과거 공시 목록(db/dart_hist·db/dart)의 유가·코스닥 corp_code 전부
(이미 상장폐지된 회사 포함 → 생존 편향 없음).
저장: db/dart_fin/<연도>_<보고서코드>.csv (응답 열 그대로). 진행: db/dart_fin/_state.json(받은 (연도,보고서,묶음)).
보고서코드: 11013=1분기, 11012=반기, 11014=3분기, 11011=사업보고서. 하루 한도(020)면 멈추고 다음에 이어 받는다.
'언제 알 수 있었나'는 응답의 rcept_no 앞 8자리(접수일)로 판단한다(fin_trade_check.py) — 미래 정보 없음.
"""
import glob
import json
import os
import sys
import time
from datetime import date

import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "db", "dart_fin")
DART_BASE = "https://opendart.fss.or.kr/api"
REPRTS = ("11013", "11012", "11014", "11011")
FIRST_YEAR = 2017
CHUNK = 100
GAP = 0.15


class QuotaExceeded(Exception):
    pass


def _key():
    try:
        import config  # noqa: F401
    except Exception:
        pass
    k = os.getenv("DART_API_KEY", "").strip()
    if not k:
        raise RuntimeError(".env 에 DART_API_KEY 없음")
    return k


def corp_codes(dirs=None):
    """과거 공시 목록에 나온 유가·코스닥 corp_code 전부(정렬)."""
    dirs = dirs or (os.path.join(HERE, "db", "dart_hist"), os.path.join(HERE, "db", "dart"))
    cc = set()
    for d in dirs:
        for p in glob.glob(os.path.join(d, "*", "*.csv")):
            try:
                df = pd.read_csv(p, dtype=str, usecols=["corp_code", "corp_cls", "stock_code"], encoding="utf-8-sig")
            except Exception:
                continue
            df = df[df["corp_cls"].isin(["Y", "K"]) & (df["stock_code"].fillna("").str.len() == 6)]
            cc.update(df["corp_code"].dropna().astype(str).str.zfill(8))
    return sorted(cc)


def fetch(get, key, codes, year, reprt, sleep=time.sleep):
    params = {"crtfc_key": key, "corp_code": ",".join(codes), "bsns_year": str(year), "reprt_code": reprt}
    for attempt in range(3):
        sleep(GAP)
        try:
            j = get(f"{DART_BASE}/fnlttMultiAcnt.json", params=params, timeout=30).json()
            break
        except Exception as e:
            if attempt == 2:
                raise RuntimeError(f"fnlttMultiAcnt {year} {reprt}: {e}")
            sleep(2 * (attempt + 1))
    st = str(j.get("status", ""))
    if st == "013":
        return []
    if st == "020":
        raise QuotaExceeded(j.get("message", "요청 제한 초과"))
    if st != "000":
        raise RuntimeError(f"fnlttMultiAcnt {year} {reprt}: status={st} {j.get('message')}")
    return j.get("list") or []


def _path(year, reprt):
    return os.path.join(OUT_DIR, f"{year}_{reprt}.csv")


def _append(year, reprt, rows):
    if not rows:
        return
    p = _path(year, reprt)
    new = pd.DataFrame(rows).astype(str)
    if os.path.exists(p):
        new = pd.concat([pd.read_csv(p, dtype=str, encoding="utf-8-sig").fillna(""), new], ignore_index=True)
    keys = [c for c in ("corp_code", "fs_div", "sj_div", "account_nm", "rcept_no") if c in new.columns]
    new = new.drop_duplicates(keys, keep="last")
    os.makedirs(OUT_DIR, exist_ok=True)
    new.to_csv(p + ".tmp", index=False, encoding="utf-8-sig")
    os.replace(p + ".tmp", p)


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
        json.dump(st, f)
    os.replace(p + ".tmp", p)


def run(codes=None, get=None, key=None, today=None, sleep=time.sleep, log=print):
    if get is None:
        import requests
        get = requests.get
    key = key or _key()
    codes = codes or corp_codes()
    today = today or date.today()
    chunks = [codes[i:i + CHUNK] for i in range(0, len(codes), CHUNK)]
    st = load_state()
    done = set(st.get("done", []))
    log(f"[fin] 회사 {len(codes):,}곳 · {len(chunks)}묶음 · {FIRST_YEAR}~{today.year}")
    for year in range(FIRST_YEAR, today.year + 1):
        for reprt in REPRTS:
            got = 0
            for i, ch in enumerate(chunks):
                tag = f"{year}_{reprt}_{i}_{len(codes)}"
                if tag in done:
                    continue
                try:
                    rows = fetch(get, key, ch, year, reprt, sleep)
                except QuotaExceeded as e:
                    save_state({"done": sorted(done)})
                    log(f"[fin] 하루 한도 도달({e}) — 다음 실행 때 이어 받음")
                    return "quota"
                _append(year, reprt, rows)
                got += len(rows)
                done.add(tag)
                save_state({"done": sorted(done)})
            if got:
                log(f"  {year} {reprt}: {got:,}행")
    log("[fin] 완료")
    return "done"


def status():
    files = sorted(glob.glob(os.path.join(OUT_DIR, "*_*.csv")))
    for p in files:
        with open(p, encoding="utf-8-sig") as f:
            n = sum(1 for _ in f) - 1
        print(f"  {os.path.basename(p)}: {n:,}행")
    print(f"파일 {len(files)}개 · 받은 묶음 {len(load_state().get('done', []))}")
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "status":
        return status()
    try:
        r = run()
    except Exception as e:
        print(f"[ERROR] {type(e).__name__}: {e}")
        return 1
    return 0 if r in ("done", "quota") else 1


if __name__ == "__main__":
    sys.exit(main())
