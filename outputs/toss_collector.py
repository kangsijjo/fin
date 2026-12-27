"""
toss_collector.py — 토스증권 Open API 자료 쌓기 (조회만 · 주문 없음) [§161]

쌓는 자료 (키움에 없는 것만)
  1. 종목별 투자자 매매(일 단위): 외국인·기관(7갈래)·개인·기타법인 매수/매도/순매수(주), 외국인 보유, CFD 잔고
     → db/toss/investor/<종목코드>.csv   (과거로 끝까지 거슬러 받기 + 매일 최근 10일 갱신)
  2. 토스 이용자 매매 순위·시장 순위·투자자 순매수 순위(과거 제공 안 함 → 매일 장 마감 뒤 저장)
     → db/toss/rankings/YYYYMMDD_HHMM.json (원본) + rank_YYYYMMDD.csv (정리본)

사용법
  python toss_collector.py backfill [--max-minutes N] [종목...]  # 과거 끝까지(중단해도 이어 받음). 처음 한 번은 밤새 돌리기
  python toss_collector.py daily [--backfill-minutes N]          # 최근 10일 갱신(CFD 는 T+1 새벽 반영) + 남은 시간에 과거 받기
  python toss_collector.py rank                                   # 순위 저장(거래일만)
  python toss_collector.py status                                 # 진행 상황

토큰: 토스는 클라이언트당 유효 토큰이 하나뿐(재발급하면 이전 것 무효). 그래서 db/toss/.token.json 하나를 모든 실행이 나눠 쓰고,
      401 이 오면 먼저 파일을 다시 읽어(다른 실행이 새로 받았으면 그걸 씀) 그래도 같으면 새로 받는다 — 서로 무효로 만드는 핑퐁 방지.
호출 한도: 명세에 숫자가 없어 429 가 오면 Retry-After(없으면 2·4·8·16초)만큼 쉬고 간격을 늘린다.
"""
import csv
import glob
import json
import os
import sys
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "db", "toss")
BASE_URL = "https://openapi.tossinvest.com"
GAP = 0.25                 # 호출 간격(초) — 429 가 오면 늘어난다
GAP_MAX = 3.0
MAX_PAGES = 100            # 종목당 과거 페이지 상한(100건×100 = 약 40년)
RECENT_N = 10

FIELDS = ["date", "updated_at",
          "indiv_buy", "indiv_sell", "indiv_net",
          "fore_buy", "fore_sell", "fore_net",
          "inst_buy", "inst_sell", "inst_net",
          "inst_fin", "inst_ins", "inst_trust", "inst_pef", "inst_bank", "inst_etcfin", "inst_pension",
          "other_buy", "other_sell", "other_net",
          "fh_qty", "fh_limit", "fh_rate",
          "cfd_buy_qty", "cfd_buy_rate", "cfd_sell_qty", "cfd_sell_rate"]
_BREAK = (("inst_fin", "financialInvestment"), ("inst_ins", "insurance"), ("inst_trust", "trust"),
          ("inst_pef", "privateEquityFund"), ("inst_bank", "bank"), ("inst_etcfin", "otherFinancialInstitution"),
          ("inst_pension", "pensionFund"))
RANK_SETS = (("TOSS_SECURITIES_TRADING_AMOUNT", "realtime"), ("TOSS_SECURITIES_TRADING_AMOUNT", "1d"),
             ("TOSS_SECURITIES_TRADING_VOLUME", "realtime"), ("TOSS_SECURITIES_TRADING_VOLUME", "1d"),
             ("MARKET_TRADING_AMOUNT", "realtime"), ("MARKET_TRADING_AMOUNT", "1d"))
RANK_FIELDS = ["saved_at", "type", "duration", "ranked_at", "rank", "symbol", "change_rate", "trading_amount", "trading_volume"]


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


def _p(*a):
    return os.path.join(OUT_DIR, *a)


# ───────────────────────── 클라이언트 ─────────────────────────
class Toss:
    def __init__(self, key, secret, session=None, token_path=None, sleep=time.sleep):
        import requests
        self.key, self.secret = key, secret
        self.s = session or requests.Session()
        self.token_path = token_path or _p(".token.json")
        self.sleep = sleep
        self.gap = GAP
        self._tok = None
        self.calls = 0
        self.limit_headers = {}

    def _read_file_token(self):
        try:
            with open(self.token_path, encoding="utf-8") as f:
                t = json.load(f)
            if float(t["expires_at"]) - time.time() > 600:
                return t["token"]
        except Exception:
            pass
        return None

    def _issue(self):
        r = self.s.post(BASE_URL + "/oauth2/token", timeout=15,
                        data={"grant_type": "client_credentials", "client_id": self.key, "client_secret": self.secret},
                        headers={"Content-Type": "application/x-www-form-urlencoded"})
        j = r.json() if getattr(r, "content", b"x") else {}
        if r.status_code != 200 or not j.get("access_token"):
            hint = {403: " — 허용 IP 미등록?", 401: " — 키/시크릿 확인"}.get(r.status_code, "")
            raise RuntimeError(f"토큰 발급 실패 HTTP {r.status_code}: {j.get('error')}{hint}")
        os.makedirs(os.path.dirname(self.token_path), exist_ok=True)
        with open(self.token_path, "w", encoding="utf-8") as f:
            json.dump({"token": j["access_token"], "expires_at": time.time() + float(j.get("expires_in") or 3600)}, f)
        return j["access_token"]

    def token(self):
        if not self._tok:
            self._tok = self._read_file_token() or self._issue()
        return self._tok

    def renew(self):
        """401 — 다른 실행이 새로 받았으면 그것을, 아니면 새로 받는다."""
        old = self._tok
        f = self._read_file_token()
        self._tok = f if (f and f != old) else self._issue()

    def get(self, path, params=None):
        """→ (HTTP 상태, 본문). 429 는 쉬었다 다시(최대 5번), 401 은 토큰 갱신 뒤 한 번 다시."""
        renewed = False
        for attempt in range(6):
            self.sleep(self.gap)
            r = self.s.get(BASE_URL + path, params=params or {}, timeout=20,
                           headers={"Authorization": "Bearer " + self.token()})
            self.calls += 1
            lh = {k: v for k, v in r.headers.items() if any(w in k.lower() for w in ("limit", "remain", "retry", "reset"))}
            if lh:
                self.limit_headers = lh
            if r.status_code == 429 and attempt < 5:
                try:
                    wait = float(r.headers.get("Retry-After"))
                except (TypeError, ValueError):
                    wait = 2.0 * (2 ** attempt)
                self.gap = min(GAP_MAX, self.gap * 1.5 + 0.05)
                self.sleep(wait)
                continue
            if r.status_code == 401 and not renewed:
                renewed = True
                self.renew()
                continue
            try:
                return r.status_code, r.json()
            except ValueError:
                return r.status_code, {"_text": str(getattr(r, "text", ""))[:300]}
        return r.status_code, {}


def client_from_env(**kw):
    _load_env()
    key, sec = os.getenv("TOSS_APP_KEY", "").strip(), os.getenv("TOSS_APP_SECRET", "").strip()
    if not (key and sec):
        raise RuntimeError(".env 에 TOSS_APP_KEY / TOSS_APP_SECRET 없음")
    return Toss(key, sec, **kw)


# ───────────────────────── 투자자 매매 ─────────────────────────
def _side(x, k):
    return (x or {}).get(k) if isinstance(x, dict) else None


def _net(x):
    return x.get("netBuyVolume") if isinstance(x, dict) else x


def flat(rec):
    """토스 investor-trading 레코드 1건 → FIELDS 행."""
    row = {"date": str(rec.get("date") or "").replace("-", ""), "updated_at": rec.get("updatedAt") or ""}
    for pre, key in (("indiv", "individual"), ("fore", "foreigner"), ("inst", "institution"), ("other", "otherCorporation")):
        x = rec.get(key)
        row[pre + "_buy"], row[pre + "_sell"], row[pre + "_net"] = _side(x, "buyVolume"), _side(x, "sellVolume"), _side(x, "netBuyVolume")
    br = (rec.get("institution") or {}).get("breakdown") or {}
    for col, key in _BREAK:
        row[col] = _net(br.get(key)) if br else None
    fh, cfd = rec.get("foreignerHolding") or {}, rec.get("cfd") or {}
    row["fh_qty"], row["fh_limit"], row["fh_rate"] = fh.get("holdingQuantity"), fh.get("limitQuantity"), fh.get("holdingRate")
    row["cfd_buy_qty"], row["cfd_buy_rate"] = cfd.get("buyBalanceQuantity"), cfd.get("buyBalanceRate")
    row["cfd_sell_qty"], row["cfd_sell_rate"] = cfd.get("sellBalanceQuantity"), cfd.get("sellBalanceRate")
    return {k: ("" if row.get(k) is None else row[k]) for k in FIELDS}


def inv_path(code):
    return _p("investor", f"{code}.csv")


def read_rows(code):
    try:
        with open(inv_path(code), encoding="utf-8", newline="") as f:
            return {r["date"]: r for r in csv.DictReader(f)}
    except FileNotFoundError:
        return {}


def merge_rows(code, rows):
    """날짜 기준 합치기 — 새로 받은 값이 이긴다(잠정치·T+1 CFD·외국인 보유 정정 반영). → 저장 후 총 행 수."""
    have = read_rows(code)
    for r in rows:
        if r["date"]:
            have[r["date"]] = r
    os.makedirs(_p("investor"), exist_ok=True)
    tmp = inv_path(code) + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for d in sorted(have):
            w.writerow({k: have[d].get(k, "") for k in FIELDS})
    os.replace(tmp, inv_path(code))
    return len(have)


def fetch_page(cli, code, until=None, count=100):
    """→ (행 목록, nextUntil, 오류문구). 오늘 날짜(장중 잠정) 행은 뺀다."""
    params = {"count": count}
    if until:
        params["until"] = until
    st, j = cli.get(f"/api/v1/stocks/{code}/investor-trading", params)
    if st != 200:
        e = j.get("error") if isinstance(j, dict) else None
        return [], None, (f"{e.get('code')}" if isinstance(e, dict) else f"HTTP {st}")
    res = j.get("result") or {}
    today = datetime.now().strftime("%Y%m%d")
    rows = [r for r in (flat(x) for x in res.get("records") or []) if r["date"] and r["date"] != today]
    return rows, res.get("nextUntil"), ""


def load_state():
    try:
        with open(_p("investor_state.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(st):
    os.makedirs(OUT_DIR, exist_ok=True)
    tmp = _p("investor_state.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)
    os.replace(tmp, _p("investor_state.json"))


def backfill_code(cli, code, state, max_pages=MAX_PAGES):
    """한 종목을 과거 끝까지(또는 상한까지). 중단되면 state['next_until'] 부터 이어 받는다."""
    s = state.setdefault(code, {})
    until, got, err = s.get("next_until"), [], ""
    for _ in range(max_pages):
        rows, nxt, err = fetch_page(cli, code, until)
        if err:
            break
        got += rows
        if not rows or not nxt or nxt == until:
            s["done"] = True
            nxt = None
            break
        until = nxt
    else:
        s["done"] = True              # 상한 도달 — 그 이전은 포기
    if got:
        merge_rows(code, got)
        s["oldest"] = min([r["date"] for r in got] + ([s["oldest"]] if s.get("oldest") else []))
    if err:
        s["err"] = err
        if err in ("unsupported-symbol", "stock-not-found", "unsupported-market"):
            s["done"] = True
    else:
        s.pop("err", None)
        s["next_until"] = None if s.get("done") else until
    return len(got), err


def universe():
    """최신 일봉 파일(db/daily/YYYY-MM/YYYYMMDD.csv)의 종목 전체."""
    files = sorted(glob.glob(os.path.join(HERE, "db", "daily", "*", "*.csv")))
    for fp in reversed(files):
        try:
            with open(fp, encoding="utf-8-sig", newline="") as f:
                codes = sorted({str(r["code"]).zfill(6) for r in csv.DictReader(f) if r.get("code")})
            if codes:
                return codes
        except Exception:
            continue
    return []


class _Lock:
    """backfill·daily 동시 실행 방지(같은 CSV 를 쓴다). 6시간 넘은 잠금은 죽은 것으로 본다."""

    def __init__(self):
        self.path = _p(".collect.lock")
        self.ok = False

    def __enter__(self):
        os.makedirs(OUT_DIR, exist_ok=True)
        try:
            if time.time() - os.path.getmtime(self.path) > 6 * 3600:
                os.remove(self.path)
        except OSError:
            pass
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            self.ok = True
        except FileExistsError:
            self.ok = False
        return self

    def __exit__(self, *a):
        if self.ok:
            try:
                os.remove(self.path)
            except OSError:
                pass


def run_backfill(cli, codes=None, max_minutes=None, clock=time.time):
    codes = codes or universe()
    state = load_state()
    todo = [c for c in codes if not state.get(c, {}).get("done")]
    t0 = clock()
    n_done = rows = 0
    print(f"[backfill] 남은 종목 {len(todo)}/{len(codes)}" + (f" · 시간 한도 {max_minutes}분" if max_minutes else ""))
    for i, c in enumerate(todo, 1):
        if max_minutes and clock() - t0 > max_minutes * 60:
            print(f"[backfill] 시간 한도 — {i - 1}종목 처리 후 멈춤(다음에 이어 받음)")
            break
        n, err = backfill_code(cli, c, state)
        save_state(state)
        rows += n
        n_done += 1
        if err:
            print(f"  {c}: {err}")
        if i % 50 == 0:
            print(f"  … {i}/{len(todo)} · 행 {rows:,} · 호출 {cli.calls:,} · 간격 {cli.gap:.2f}s · {(clock() - t0) / 60:.0f}분")
    left = sum(1 for c in codes if not state.get(c, {}).get("done"))
    print(f"[backfill] 이번 {n_done}종목 · 행 {rows:,} · 호출 {cli.calls:,} · 남은 종목 {left}")
    return left


def run_daily(cli, codes=None):
    codes = codes or universe()
    n = err = 0
    for c in codes:
        rows, _, e = fetch_page(cli, c, None, RECENT_N)
        if e:
            err += 1
            continue
        if rows:
            merge_rows(c, rows)
            n += 1
    print(f"[daily] 갱신 {n}종목 · 오류 {err} · 호출 {cli.calls:,}")
    return n


# ───────────────────────── 순위 ─────────────────────────
def run_rank(cli, now=None):
    now = now or datetime.now()
    saved = now.strftime("%Y%m%d%H%M")
    raw, tidy = {"saved_at": saved, "sets": {}}, []
    for typ, dur in RANK_SETS:
        st, j = cli.get("/api/v1/rankings", {"type": typ, "marketCountry": "KR", "duration": dur, "count": 100})
        raw["sets"][f"{typ}/{dur}"] = {"status": st, "body": j}
        res = (j.get("result") or {}) if st == 200 else {}
        for it in res.get("rankings") or []:
            pr = it.get("price") or {}
            tidy.append({"saved_at": saved, "type": typ, "duration": dur, "ranked_at": res.get("rankedAt") or "",
                         "rank": it.get("rank"), "symbol": it.get("symbol"), "change_rate": pr.get("changeRate"),
                         "trading_amount": it.get("tradingAmount"), "trading_volume": it.get("tradingVolume")})
    st, j = cli.get("/api/v1/rankings/investor-trading", {"marketCountry": "KR"})   # 명세 미확인 — 원본만 보관
    raw["investor_trading"] = {"status": st, "body": j}
    os.makedirs(_p("rankings"), exist_ok=True)
    with open(_p("rankings", now.strftime("%Y%m%d_%H%M.json")), "w", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False)
    cp = _p("rankings", now.strftime("rank_%Y%m%d.csv"))
    new = not os.path.exists(cp)
    with open(cp, "a", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=RANK_FIELDS)
        if new:
            w.writeheader()
        w.writerows(tidy)
    print(f"[rank] {len(tidy)}행 저장 · 투자자 순위 HTTP {st}")
    return len(tidy)


def status():
    codes = universe()
    st = load_state()
    done = [c for c in codes if st.get(c, {}).get("done")]
    olds = sorted(v["oldest"] for v in st.values() if v.get("oldest"))
    errs = sum(1 for v in st.values() if v.get("err"))
    print(f"종목 {len(codes)} · 과거 완료 {len(done)} · 진행 중 {sum(1 for c in codes if c in st and c not in done)} · 오류 {errs}")
    if olds:
        print(f"가장 오래된 날짜 {olds[0]} · 중간값 {olds[len(olds) // 2]}")
    print(f"순위 파일 {len(glob.glob(_p('rankings', 'rank_*.csv')))}일치")
    return 0


def _opt(argv, name, default=None):
    if name in argv:
        i = argv.index(name)
        v = argv[i + 1] if i + 1 < len(argv) else None
        del argv[i:i + 2]
        return float(v) if v else default
    return default


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv.pop(0) if argv else "status"
    if cmd == "status":
        return status()
    try:
        import market_calendar as MC
        trading = MC.is_trading_day()
    except Exception:
        trading = datetime.now().weekday() < 5
    try:
        cli = client_from_env()
    except Exception as e:
        print(f"[ERROR] {e}")
        return 1
    try:
        if cmd == "rank":
            if not trading:
                print("[rank] 휴장일 — 건너뜀")
                return 0
            run_rank(cli)
            return 0
        if cmd in ("backfill", "daily"):
            with _Lock() as lk:
                if not lk.ok:
                    print("[skip] 다른 수집이 실행 중(db/toss/.collect.lock)")
                    return 0
                if cmd == "backfill":
                    mm = _opt(argv, "--max-minutes")
                    run_backfill(cli, [c.zfill(6) for c in argv] or None, mm)
                else:
                    bm = _opt(argv, "--backfill-minutes", 0)
                    run_daily(cli)
                    if bm:
                        run_backfill(cli, None, bm)
            print(f"[한도 헤더] {cli.limit_headers or '없음'}")
            return 0
    except Exception as e:
        print(f"[ERROR] {type(e).__name__}: {e}")
        return 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
