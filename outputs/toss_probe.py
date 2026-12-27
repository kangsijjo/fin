"""
toss_probe.py — 토스증권 Open API 연결 시험 (조회만 · 주문 없음) [§160]

  python toss_probe.py                # 본계좌 보유 종목으로 시험
  python toss_probe.py 005930 000660  # 지정 종목으로 시험

하는 일
  1. .env 의 TOSS_APP_KEY / TOSS_APP_SECRET 으로 토큰 발급 (토큰 값은 화면·파일에 남기지 않음)
  2. 토스 이용자 거래대금 순위(실시간·1일), 시장 거래대금 순위(실시간) — 상위 10
  3. 종목별 투자자 매매(최근 5일): 외국인·기관 순매수, CFD 잔고
  4. 투자자 순매수 순위 — 명세 확인이 안 된 API 라 응답 모양만 기록
  5. 응답 헤더 중 호출 한도 관련 항목을 모두 출력 (명세에 이름이 안 나와 있어 실제로 확인)
  원본 응답은 db/toss/probe_YYYYMMDD_HHMM.json 에 저장(토큰 제외).

주의: 토스는 클라이언트당 유효 토큰이 하나뿐이라 새로 받으면 이전 토큰이 무효가 된다.
      아직 토스를 쓰는 다른 프로그램이 없어서 문제없음 — 나중에 수집기를 붙이면 토큰을 파일로 나눠 쓴다.
"""
import json
import os
import sys
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "db", "toss")
BASE_URL = "https://openapi.tossinvest.com"
GAP = 0.4


def _load_env():
    p = os.path.join(HERE, ".env")
    if not os.path.exists(p):
        return
    with open(p, encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            os.environ.setdefault(k.strip(), v.split("#")[0].strip().strip('"').strip("'"))


def _limit_headers(h):
    return {k: v for k, v in h.items() if any(w in k.lower() for w in ("limit", "remain", "retry", "reset", "quota"))}


def token(s, key, sec):
    r = s.post(BASE_URL + "/oauth2/token", timeout=15,
               data={"grant_type": "client_credentials", "client_id": key, "client_secret": sec},
               headers={"Content-Type": "application/x-www-form-urlencoded"})
    j = r.json() if r.content else {}
    if r.status_code != 200 or not j.get("access_token"):
        hint = ""
        if r.status_code == 403:
            hint = " — 허용 IP 미등록일 가능성(토스 WTS > 설정 > Open API > 허용 IP 관리)"
        elif r.status_code == 401:
            hint = " — 키/시크릿이 틀렸을 가능성(.env TOSS_APP_KEY/SECRET)"
        raise RuntimeError(f"토큰 발급 실패 HTTP {r.status_code}: {j.get('error')} {j.get('error_description', '')}{hint}")
    return j["access_token"], j.get("expires_in"), _limit_headers(r.headers)


def get(s, tok, path, params, log):
    time.sleep(GAP)
    r = s.get(BASE_URL + path, params=params, timeout=20, headers={"Authorization": "Bearer " + tok})
    try:
        j = r.json()
    except ValueError:
        j = {"_text": r.text[:300]}
    log.append({"path": path, "params": params, "status": r.status_code, "limit_headers": _limit_headers(r.headers), "body": j})
    return r.status_code, j


def _err(j):
    e = j.get("error") if isinstance(j, dict) else None
    if isinstance(e, dict):
        return f"{e.get('code')}: {e.get('message')}"
    return str(j)[:200]


def _hold_codes():
    try:
        with open(os.path.join(HERE, "db", "kiwoom_real", "snapshot.json"), encoding="utf-8") as f:
            snap = json.load(f)
        return [(str(p["code"]).zfill(6), p.get("name", "")) for p in snap.get("positions", [])]
    except Exception:
        return []


def _pct(x):
    try:
        return f"{float(x) * 100:+.2f}%"
    except (TypeError, ValueError):
        return "-"


def main(argv=None):
    import requests
    argv = sys.argv[1:] if argv is None else argv
    _load_env()
    key, sec = os.getenv("TOSS_APP_KEY", "").strip(), os.getenv("TOSS_APP_SECRET", "").strip()
    if not (key and sec):
        print("[ERROR] .env 에 TOSS_APP_KEY / TOSS_APP_SECRET 없음")
        return 1
    codes = [(c.zfill(6), "") for c in argv] or _hold_codes() or [("005930", "삼성전자")]
    s = requests.Session()
    log = []
    try:
        tok, exp, lh = token(s, key, sec)
    except Exception as e:
        print(f"[ERROR] {e}")
        return 1
    print(f"[1] 토큰 발급 OK (유효 {exp}초)  한도 헤더: {lh or '없음'}")

    print("\n[2] 순위 (상위 10)")
    for typ, dur in (("TOSS_SECURITIES_TRADING_AMOUNT", "realtime"), ("TOSS_SECURITIES_TRADING_AMOUNT", "1d"),
                     ("MARKET_TRADING_AMOUNT", "realtime")):
        st, j = get(s, tok, "/api/v1/rankings", {"type": typ, "marketCountry": "KR", "duration": dur, "count": 30}, log)
        if st != 200:
            print(f"  {typ}/{dur}: HTTP {st} {_err(j)}")
            continue
        res = j.get("result") or {}
        items = res.get("rankings") or []
        print(f"  {typ}/{dur}: {len(items)}개 · 기준 {res.get('rankedAt')}")
        for it in items[:10]:
            pr = it.get("price") or {}
            amt = it.get("tradingAmount")
            amt_s = f"{float(amt) / 1e8:,.0f}억" if amt not in (None, "") else "-"
            print(f"    {it.get('rank'):>3} {it.get('symbol')}  {_pct(pr.get('changeRate')):>8}  거래대금 {amt_s}")

    print("\n[3] 종목별 투자자 매매 (최근 5일, 단위 주)")
    for c, nm in codes:
        st, j = get(s, tok, f"/api/v1/stocks/{c}/investor-trading", {"count": 5}, log)
        if st != 200:
            print(f"  {c} {nm}: HTTP {st} {_err(j)}")
            continue
        recs = (j.get("result") or {}).get("records") or []
        print(f"  {c} {nm}: {len(recs)}건")
        for r in recs:
            fo = (r.get("foreigner") or {}).get("netBuyVolume")
            ins = (r.get("institution") or {}).get("netBuyVolume")
            cfd = r.get("cfd") or {}
            cfd_s = (f"CFD 매수잔고 {cfd.get('buyBalanceQuantity')}주({_pct(cfd.get('buyBalanceRate'))})"
                     if cfd else "CFD -")
            print(f"    {r.get('date')}  외국인 {fo}  기관 {ins}  {cfd_s}  (갱신 {r.get('updatedAt')})")

    print("\n[4] 투자자 순매수 순위 — 명세 미확인 API, 응답 모양만 기록")
    st, j = get(s, tok, "/api/v1/rankings/investor-trading", {"marketCountry": "KR"}, log)
    print(f"  HTTP {st}  " + (f"최상위 키: {list((j.get('result') or {}).keys())}" if st == 200 else _err(j)))

    hdrs = sorted({k for e in log for k in e["limit_headers"]})
    print(f"\n[5] 응답에 나온 한도 관련 헤더: {hdrs or '없음'}")
    os.makedirs(OUT_DIR, exist_ok=True)
    p = os.path.join(OUT_DIR, datetime.now().strftime("probe_%Y%m%d_%H%M.json"))
    with open(p, "w", encoding="utf-8") as f:
        json.dump(log, f, ensure_ascii=False, indent=1)
    print(f"\n원본 응답 저장: {p}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
