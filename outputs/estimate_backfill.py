"""
estimate_backfill.py — '추정치' 과거 자료 받기 (조회만 · 주문 없음) [§172]

  python estimate_backfill.py opinion        # KIS 종목투자의견(증권사 의견·목표가) 2018~오늘, 종목별 · 이어 받기
  python estimate_backfill.py prelim         # DART 잠정실적 공시 원문(문서 zip) · 이어 받기
  python estimate_backfill.py prelim-sample  # 잠정실적 원문 30건만(형식 확인용)
  python estimate_backfill.py status

1) 투자의견·목표가 (KIS 실전 키 — .env KIS_DATA_APP_KEY/SECRET, 계좌번호 없음 → 주문 불가)
   /uapi/domestic-stock/v1/quotations/invest-opinion (tr_id FHKST663300C0) · 종목마다 2018-01-01~오늘, 다음 쪽은 tr_cont 로.
   → db/estimates/opinion/<종목>.csv (응답 열 그대로: 영업일·투자의견·직전 의견·목표가·괴리율 …). 진행 _opinion_state.json.
   KIS 토큰은 1분에 1번만 발급되고 24시간 유효 → db/estimates/.kis_token.json 에 저장해 재사용(값은 화면에 안 냄).
2) 잠정실적 원문 (DART)
   과거 공시 목록(db/dart_hist·db/dart)에서 '잠정실적' 원공시(정정·자회사 제외)를 골라 document.xml(zip)을 받는다
   → db/estimates/prelim/<접수번호>.zip. 금액은 공시 본문 표에만 있어서, 받은 뒤 형식을 보고 읽는 코드를 따로 만든다.
   DART 하루 한도(020)면 멈추고 이어 받는다.
컨센서스(증권사 예상 실적)는 KIS 종목추정실적이 '지금 값'만 줘서 과거 검증이 불가능 — 여기선 받지 않는다.
"""
import glob
import json
import os
import sys
import time
from datetime import date, datetime

import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "db", "estimates")
KIS_BASE = "https://openapi.koreainvestment.com:9443"
DART_BASE = "https://opendart.fss.or.kr/api"
OPINION_FROM = "20180101"
KIS_GAP = 0.07
DART_GAP = 0.12
MAX_PAGES = 30


def _env():
    try:
        import config  # noqa: F401
    except Exception:
        pass


# ───────────────────────── KIS 투자의견 ─────────────────────────
class Kis:
    def __init__(self, key, secret, session=None, token_path=None, sleep=time.sleep):
        import requests
        self.key, self.secret = key, secret
        self.s = session or requests.Session()
        self.token_path = token_path or os.path.join(OUT_DIR, ".kis_token.json")
        self.sleep = sleep
        self._tok = None

    def token(self):
        if self._tok:
            return self._tok
        try:
            with open(self.token_path, encoding="utf-8") as f:
                t = json.load(f)
            if float(t["expires_at"]) - time.time() > 600:
                self._tok = t["token"]
                return self._tok
        except Exception:
            pass
        r = self.s.post(KIS_BASE + "/oauth2/tokenP", timeout=15,
                        data=json.dumps({"grant_type": "client_credentials", "appkey": self.key, "appsecret": self.secret}),
                        headers={"content-type": "application/json; charset=utf-8"})
        j = r.json()
        if not j.get("access_token"):
            raise RuntimeError(f"KIS 토큰 발급 실패: {j.get('error_description') or j.get('msg1') or r.status_code}"
                               " (1분에 1번만 발급됨 — 잠시 뒤 다시)")
        exp = time.time() + float(j.get("expires_in") or 86400)
        os.makedirs(os.path.dirname(self.token_path), exist_ok=True)
        with open(self.token_path, "w", encoding="utf-8") as f:
            json.dump({"token": j["access_token"], "expires_at": exp}, f)
        self._tok = j["access_token"]
        return self._tok

    def get(self, path, tr_id, params, tr_cont=""):
        for attempt in range(4):
            self.sleep(KIS_GAP)
            h = {"content-type": "application/json; charset=utf-8", "authorization": "Bearer " + self.token(),
                 "appkey": self.key, "appsecret": self.secret, "tr_id": tr_id, "custtype": "P", "tr_cont": tr_cont}
            r = self.s.get(KIS_BASE + path, headers=h, params=params, timeout=20)
            try:
                j = r.json()
            except ValueError:
                j = {}
            msg = str(j.get("msg1", ""))
            if ("초당" in msg) or ("EGW00201" in str(j.get("msg_cd", ""))):
                self.sleep(1.0 * (attempt + 1))          # 초당 거래건수 초과
                continue
            return j, (r.headers.get("tr_cont") or "").strip()
        return j, ""


def opinion_codes():
    """과거 공시 목록의 유가·코스닥 종목코드 전부(상장폐지 포함) — 매매 기록 종목을 빠짐없이 덮기 위해."""
    codes = set()
    for d in (os.path.join(HERE, "db", "dart_hist"), os.path.join(HERE, "db", "dart")):
        for p in glob.glob(os.path.join(d, "*", "*.csv")):
            try:
                df = pd.read_csv(p, dtype=str, usecols=["stock_code", "corp_cls"], encoding="utf-8-sig")
            except Exception:
                continue
            codes.update(df.loc[df["corp_cls"].isin(["Y", "K"]), "stock_code"].dropna().str.strip().str.zfill(6))
    return sorted(c for c in codes if len(c) == 6)


def fetch_opinion(kis, code, d1, d2):
    rows, cont = [], ""
    for _ in range(MAX_PAGES):
        j, nxt = kis.get("/uapi/domestic-stock/v1/quotations/invest-opinion", "FHKST663300C0",
                         {"FID_COND_MRKT_DIV_CODE": "J", "FID_COND_SCR_DIV_CODE": "16633", "FID_INPUT_ISCD": code,
                          "FID_INPUT_DATE_1": d1, "FID_INPUT_DATE_2": d2}, cont)
        if str(j.get("rt_cd", "0")) not in ("0", ""):
            raise RuntimeError(f"{code}: {j.get('msg_cd')} {j.get('msg1')}")
        out = j.get("output") or []
        rows += out if isinstance(out, list) else [out]
        if nxt not in ("M", "F") or not out:
            break
        cont = "N"
    return rows


def _st_path(name):
    return os.path.join(OUT_DIR, f"_{name}_state.json")


def _load_st(name):
    try:
        with open(_st_path(name), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_st(name, st):
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(_st_path(name) + ".tmp", "w", encoding="utf-8") as f:
        json.dump(st, f)
    os.replace(_st_path(name) + ".tmp", _st_path(name))


def run_opinion(kis=None, codes=None, today=None, log=print):
    _env()
    if kis is None:
        k, s = os.getenv("KIS_DATA_APP_KEY", "").strip(), os.getenv("KIS_DATA_APP_SECRET", "").strip()
        if not (k and s):
            raise RuntimeError(".env 에 KIS_DATA_APP_KEY / KIS_DATA_APP_SECRET 없음(§162 안내대로 넣기)")
        kis = Kis(k, s)
    codes = codes or opinion_codes()
    d2 = (today or date.today()).strftime("%Y%m%d")
    st = _load_st("opinion")
    done = set(st.get("done", []))
    todo = [c for c in codes if c not in done]
    log(f"[opinion] 종목 {len(codes):,} 중 남은 {len(todo):,}")
    od = os.path.join(OUT_DIR, "opinion")
    os.makedirs(od, exist_ok=True)
    n_rows = n_err = 0
    for i, c in enumerate(todo, 1):
        try:
            rows = fetch_opinion(kis, c, OPINION_FROM, d2)
        except Exception as e:
            n_err += 1
            log(f"  {c}: {str(e)[:120]}")
            if n_err >= 20 and n_err > i // 2:
                log("[opinion] 오류가 많아 멈춤 — 키·권한 확인")
                break
            continue
        if rows:
            pd.DataFrame(rows).to_csv(os.path.join(od, f"{c}.csv"), index=False, encoding="utf-8-sig")
            n_rows += len(rows)
        done.add(c)
        if i % 50 == 0:
            _save_st("opinion", {"done": sorted(done)})
            log(f"  … {i}/{len(todo)} · 행 {n_rows:,}")
    _save_st("opinion", {"done": sorted(done)})
    log(f"[opinion] 끝 — 행 {n_rows:,} · 오류 {n_err}")
    return n_rows


# ───────────────────────── DART 잠정실적 원문 ─────────────────────────
def prelim_list():
    import dart_event_study as DS
    disc = DS.load_disclosures()
    ev = DS.build_events(disc)
    ev = ev[ev["category"] == "잠정실적"]
    return ev[["code", "date", "rcept_no", "report_nm", "corp_code"]].sort_values("date").reset_index(drop=True)


def run_prelim(get=None, key=None, limit=None, sleep=time.sleep, log=print):
    _env()
    if get is None:
        import requests
        get = requests.get
    key = key or os.getenv("DART_API_KEY", "").strip()
    if not key:
        raise RuntimeError(".env 에 DART_API_KEY 없음")
    lst = prelim_list()
    pd_dir = os.path.join(OUT_DIR, "prelim")
    os.makedirs(pd_dir, exist_ok=True)
    lst.to_csv(os.path.join(OUT_DIR, "prelim_list.csv"), index=False, encoding="utf-8-sig")
    have = {os.path.basename(p)[:-4] for p in glob.glob(os.path.join(pd_dir, "*.zip"))}
    todo = [r for r in lst.itertuples(index=False) if r.rcept_no not in have]
    if limit:
        step = max(1, len(todo) // limit)
        todo = todo[::step][:limit]
    log(f"[prelim] 잠정실적 원공시 {len(lst):,}건 · 받을 것 {len(todo):,}")
    n = 0
    for i, r in enumerate(todo, 1):
        sleep(DART_GAP)
        try:
            resp = get(f"{DART_BASE}/document.xml", params={"crtfc_key": key, "rcept_no": r.rcept_no}, timeout=30)
            body = resp.content
        except Exception as e:
            log(f"  {r.rcept_no}: {str(e)[:80]}")
            continue
        if body[:2] != b"PK":                          # zip 이 아니면 오류 응답(XML/JSON)
            txt = body[:300].decode("utf-8", "replace")
            if "020" in txt:
                log("[prelim] 하루 한도 도달 — 다음 실행 때 이어 받음")
                break
            log(f"  {r.rcept_no}: zip 아님 — {txt[:80]}")
            continue
        with open(os.path.join(pd_dir, f"{r.rcept_no}.zip"), "wb") as f:
            f.write(body)
        n += 1
        if i % 200 == 0:
            log(f"  … {i}/{len(todo)}")
    log(f"[prelim] 이번에 {n:,}건 받음 · 누적 {len(have) + n:,}/{len(lst):,}")
    return n


def status():
    op = glob.glob(os.path.join(OUT_DIR, "opinion", "*.csv"))
    pr = glob.glob(os.path.join(OUT_DIR, "prelim", "*.zip"))
    print(f"투자의견: 종목 파일 {len(op):,} · 끝낸 종목 {len(_load_st('opinion').get('done', [])):,}")
    print(f"잠정실적 원문: {len(pr):,}건")
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv else "status"
    try:
        if cmd == "opinion":
            run_opinion()
        elif cmd == "prelim":
            run_prelim()
        elif cmd == "prelim-sample":
            run_prelim(limit=30)
        else:
            return status()
        return 0
    except Exception as e:
        print(f"[ERROR] {type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
