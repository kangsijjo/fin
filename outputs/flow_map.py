# -*- coding: utf-8 -*-
"""
flow_map.py — 실시간 수급맵 (2026-12-23, 설명서 §152)  ※ 조회 전용, 주문 없음

파워맵처럼 장중 외국인·기관 수급을 종목·업종별로 본다. 키움 REST(데이터용 앱키)로 2분마다:
  ① ka10063 장중투자자별매매  — 외국인(거래소 잠정) · 외국인(외국계 창구 포함) · 기관계   [시장 전체 종목 목록]
  ② ka90004 종목별프로그램매매현황 — 코스피·코스닥 전 종목 프로그램 순매수(실시간에 가장 가까움)
  ③ ka10051 업종별투자자순매수 — 코스피·코스닥 업종별 외국인·기관·개인
  ④ ka10064 장중투자자별매매차트 — 본계좌 자동매매 보유 종목의 장중 시각별 외국인·기관
결과:
  db/flow/latest.json                — 대시보드 '📊 수급맵' 탭이 읽는 최신 판
  db/flow/YYYYMMDD/HHMM.csv.gz       — 하루치 스냅샷(나중에 'AI 학습 자료'로: 장중 수급 → 장 마감 확정치·다음날 수익)
알림: 보유 종목에 외국인+기관 매도가 몰리고 프로그램도 순매도면 텔레그램(종목·단계마다 하루 한 번).

주의: 장중 외국인·기관 숫자는 어디서나 '추정·잠정'이다(거래소 잠정치는 하루 몇 번만 갱신, 외국계 창구는 추정).
     확정치는 장 마감 후 일봉 수집에 들어온다.

실행: python flow_map.py           # 한 번 수집(장 시간 밖이면 그냥 끝)
      python flow_map.py --force   # 시간과 상관없이 한 번(점검용)
작업 스케줄러: register_tasks.ps1 23번 FlowMap — 거래일 09:02~15:34 2분마다.
"""
import argparse
import csv
import gzip
import hashlib
import io
import json
import os
import sys
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "db", "flow")
REAL_DIR = os.path.join(HERE, "db", "kiwoom_real")
BASE_URL = "https://api.kiwoom.com"
WINDOW = ("0902", "1535")
GAP = 0.3                    # 호출 사이 쉬는 시간(초) — 키움 초당 한도 아래로
MAX_PAGES = 40
TOP_N = 30
ALERT_L1 = (500, 0.10)       # 외국인+기관 순매도 ≥ max(5억, 거래대금 10%) & 프로그램 순매도 → 주의
ALERT_L2 = (2000, 0.20)      # ≥ max(20억, 거래대금 20%) → 경고


def num(v):
    """키움 숫자 문자열 → float. '--30000'(음수), '+123', '1,234', '' 모두 처리."""
    s = str(v if v is not None else "").replace(",", "").strip()
    if not s:
        return 0.0
    neg = s.startswith("-")
    s = s.lstrip("+-")
    try:
        x = float(s)
    except ValueError:
        return 0.0
    return -x if neg else x


def _load_env():
    p = os.path.join(HERE, ".env")
    if not os.path.exists(p):
        return
    with open(p, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            os.environ.setdefault(k.strip(), v.split("#")[0].strip().strip('"').strip("'"))


def app_keys():
    """데이터용 키 우선, 없으면 본계좌 실서버 키(조회만)."""
    _load_env()
    for kk, ss, lab in (("KIWOOM_DATA_APP_KEY", "KIWOOM_DATA_APP_SECRET", "데이터용"),
                        ("KIWOOM_PROD_APP_KEY", "KIWOOM_PROD_APP_SECRET", "본계좌 실서버(조회만)")):
        k, s = os.getenv(kk, "").strip(), os.getenv(ss, "").strip()
        if k and s:
            return k, s, lab
    raise RuntimeError("키움 실서버 앱키 없음(.env KIWOOM_DATA_APP_KEY/SECRET)")


def _token_invalid(j):
    """키움 응답이 '토큰 무효(8005)'인지."""
    if str(j.get("return_code", 0)) in ("0", ""):
        return False
    m = str(j.get("return_msg") or "")
    return "8005" in m or "token" in m.lower() or "토큰" in m


class Client:
    """키움 REST 최소 클라이언트 — 토큰은 파일에 캐시(만료 10분 전까지 재사용), 연속조회 처리."""

    def __init__(self, key, secret, session=None, token_path=None):
        import requests
        self.key, self.secret = key, secret
        self.s = session or requests.Session()
        tag = hashlib.sha256(key.encode()).hexdigest()[:10]
        self.token_path = token_path or os.path.join(OUT_DIR, f".token_{tag}.json")
        self._tok = None
        self.calls = 0

    def reset_token(self):
        """[§159] 저장한 토큰이 서버에서 무효(8005)가 됐을 때 — 버리고 다음 호출에서 새로 받는다."""
        self._tok = None
        try:
            os.remove(self.token_path)
        except OSError:
            pass

    def token(self):
        if self._tok:
            return self._tok
        try:
            with open(self.token_path, encoding="utf-8") as f:
                t = json.load(f)
            if datetime.strptime(str(t["expires_dt"])[:14], "%Y%m%d%H%M%S").timestamp() - time.time() > 600:
                self._tok = t["token"]
                return self._tok
        except Exception:
            pass
        r = self.s.post(BASE_URL + "/oauth2/token", json={"grant_type": "client_credentials", "appkey": self.key,
                                                          "secretkey": self.secret}, timeout=15)
        j = r.json()
        if not j.get("token"):
            raise RuntimeError(f"토큰 발급 실패: {j.get('return_msg') or r.status_code}")
        os.makedirs(os.path.dirname(self.token_path), exist_ok=True)
        with open(self.token_path, "w", encoding="utf-8") as f:
            json.dump({"token": j["token"], "expires_dt": str(j.get("expires_dt", ""))}, f)
        self._tok = j["token"]
        return self._tok

    def post(self, path, api_id, body, list_key, max_pages=MAX_PAGES):
        """→ (행 목록, 첫 응답 본문). 연속조회(cont-yn/next-key)를 max_pages 까지."""
        rows, first, cont, nk = [], None, "N", ""
        renewed = False
        for _ in range(max_pages):
            while True:
                h = {"api-id": api_id, "authorization": "Bearer " + self.token(),
                     "Content-Type": "application/json;charset=UTF-8"}
                if cont == "Y":
                    h["cont-yn"], h["next-key"] = "Y", nk
                for attempt in range(3):
                    time.sleep(GAP)
                    r = self.s.post(BASE_URL + path, headers=h, json=body, timeout=20)
                    self.calls += 1
                    if r.status_code == 429:
                        time.sleep(1.5 * (attempt + 1))
                        continue
                    break
                j = r.json()
                # [§159] 같은 키로 다른 프로그램이 토큰을 새로 받으면 저장한 토큰이 만료 전에 무효(8005)가 된다
                #   (12-24 15:06~ 장 마감까지 매번 실패). 한 번만 새 토큰으로 다시 부른다.
                if not renewed and _token_invalid(j):
                    renewed = True
                    self.reset_token()
                    continue
                break
            if str(j.get("return_code", 0)) not in ("0", ""):
                raise RuntimeError(f"{api_id}: {j.get('return_msg')}")
            first = first or j
            rows += j.get(list_key) or []
            cont = str(r.headers.get("cont-yn", "N")).upper()
            nk = r.headers.get("next-key", "")
            if cont != "Y" or not nk:
                break
        return rows, first or {}


# ───────────────────────── 수집 ─────────────────────────
def collect(cli, today, hold_codes=()):
    raw = {}
    for lab, inv, fa in (("frgn", "6", "0"), ("frgn_w", "6", "1"), ("inst", "7", "0")):
        raw[lab], _ = cli.post("/api/dostk/mrkcond", "ka10063",
                               {"mrkt_tp": "000", "amt_qty_tp": "1", "invsr": inv, "frgn_all": fa,
                                "smtm_netprps_tp": "0", "stex_tp": "1"}, "opmr_invsr_trde")
    raw["prog"] = []
    for mk in ("P00101", "P10102"):
        r, _ = cli.post("/api/dostk/stkinfo", "ka90004", {"dt": today, "mrkt_tp": mk, "stex_tp": "1"},
                        "stk_prm_trde_prst")
        raw["prog"] += r
    raw["sect"] = {}
    for mk, lab in (("0", "kospi"), ("1", "kosdaq")):
        raw["sect"][lab], _ = cli.post("/api/dostk/sect", "ka10051",
                                       {"mrkt_tp": mk, "amt_qty_tp": "0", "base_dt": today, "stex_tp": "1"},
                                       "inds_netprps", max_pages=3)
    raw["chart"] = {}
    for c in hold_codes:
        try:
            raw["chart"][c], _ = cli.post("/api/dostk/chart", "ka10064",
                                          {"mrkt_tp": "000", "amt_qty_tp": "1", "trde_tp": "0", "stk_cd": c},
                                          "opmr_invsr_trde_chart", max_pages=3)
        except Exception as e:
            raw["chart"][c] = {"error": str(e)[:120]}
    return raw


def build_table(raw):
    """종목별 한 줄 — 금액 단위 백만원. f=외국인(잠정) fw=외국인(외국계 창구 포함) i=기관계 p=프로그램."""
    T = {}

    def row(x):
        c = str(x.get("stk_cd", "")).strip().replace("_AL", "").replace("_NX", "")[-6:]
        if not c:
            return None
        r = T.setdefault(c, {"code": c, "name": x.get("stk_nm", ""), "f": 0.0, "fw": 0.0, "i": 0.0, "p": 0.0,
                             "price": 0.0, "flu": 0.0, "vol": 0.0, "f_chg": 0.0, "i_chg": 0.0})
        if x.get("stk_nm"):
            r["name"] = x["stk_nm"]
        if x.get("cur_prc"):
            r["price"] = abs(num(x["cur_prc"]))
        if x.get("flu_rt") not in (None, ""):
            r["flu"] = num(x["flu_rt"])
        if x.get("acc_trde_qty"):
            r["vol"] = max(r["vol"], num(x["acc_trde_qty"]))
        return r
    for x in raw.get("frgn") or []:
        r = row(x)
        if r:
            r["f"], r["f_chg"] = num(x.get("netprps_amt")), num(x.get("netprps_amt_irds"))
    for x in raw.get("frgn_w") or []:
        r = row(x)
        if r:
            r["fw"] = num(x.get("netprps_amt"))
    for x in raw.get("inst") or []:
        r = row(x)
        if r:
            r["i"], r["i_chg"] = num(x.get("netprps_amt")), num(x.get("netprps_amt_irds"))
    for x in raw.get("prog") or []:
        r = row(x)
        if r:
            r["p"] = num(x.get("netprps_prica"))
    for r in T.values():
        r["tv"] = round(r["vol"] * r["price"] / 1e6, 1)            # 거래대금(백만원, 근사)
        fu = r["fw"] if r["fw"] else r["f"]
        r["fi"] = round(fu + r["i"], 1)                             # 외국인(창구 포함)+기관
        r["ratio"] = round(r["fi"] / r["tv"] * 100, 1) if r["tv"] > 0 else None
    return T


def rankings(T, n=TOP_N):
    rows = [r for r in T.values() if r["tv"] > 0]
    by = lambda key, rev=True, flt=None: [r for r in sorted(rows, key=lambda z: z[key], reverse=rev)
                                          if (flt is None or flt(r))][:n]
    fu = lambda r: r["fw"] if r["fw"] else r["f"]
    return {
        "buy": by("fi", True, lambda r: r["fi"] > 0),
        "sell": by("fi", False, lambda r: r["fi"] < 0),
        "twin_buy": by("fi", True, lambda r: fu(r) > 0 and r["i"] > 0),
        "twin_sell": by("fi", False, lambda r: fu(r) < 0 and r["i"] < 0),
        "prog_buy": by("p", True, lambda r: r["p"] > 0),
        "prog_sell": by("p", False, lambda r: r["p"] < 0),
    }


def sectors(raw):
    out = {}
    for mk, rows in (raw.get("sect") or {}).items():
        lst = []
        for x in rows or []:
            lst.append({"code": x.get("inds_cd", ""), "name": x.get("inds_nm", ""),
                        "frgn": num(x.get("frgnr_netprps")), "inst": num(x.get("orgn_netprps")),
                        "ind": num(x.get("ind_netprps")), "price": abs(num(x.get("cur_prc"))),
                        "chg": num(x.get("pred_pre"))})
        out[mk] = lst
    return out


def charts(raw):
    out = {}
    for c, rows in (raw.get("chart") or {}).items():
        if isinstance(rows, dict):
            out[c] = rows
            continue
        pts = [{"tm": str(x.get("tm", ""))[:4], "f": num(x.get("frgnr_invsr")), "i": num(x.get("orgn"))} for x in rows]
        out[c] = sorted(pts, key=lambda z: z["tm"])
    return out


def bot_holdings(real_dir=REAL_DIR):
    try:
        with open(os.path.join(real_dir, "snapshot.json"), encoding="utf-8") as f:
            snap = json.load(f)
    except Exception:
        return []
    return [{"code": str(p.get("code")), "name": p.get("name", ""), "pnl_pct": p.get("pnl_pct")}
            for p in snap.get("positions") or [] if p.get("bot") or float(p.get("bot_qty") or 0) > 0]


def alert_level(r):
    """보유 종목 매도 압력 단계 0/1/2 — 외국인(창구 포함)+기관 순매도가 크고 프로그램도 순매도일 때."""
    if not r or r.get("p", 0) > 0:
        return 0
    sell = -r.get("fi", 0)
    tv = r.get("tv") or 0
    for lv, (amt, rt) in ((2, ALERT_L2), (1, ALERT_L1)):
        if sell >= max(amt, tv * rt):
            return lv
    return 0


def alerts(T, holds, today, send=None):
    out = []
    for h in holds:
        r = T.get(h["code"])
        lv = alert_level(r)
        if not lv:
            continue
        txt = (f"{'🚨' if lv == 2 else '⚠️'} [수급 {'경고' if lv == 2 else '주의'}] {h['name']}({h['code']}) 보유 중 — "
               f"외국인+기관 {r['fi'] / 100:+,.1f}억 · 프로그램 {r['p'] / 100:+,.1f}억 · 거래대금 {r['tv'] / 100:,.0f}억 · "
               f"등락 {r['flu']:+.2f}% (장중 추정·잠정, 주문 없음)")
        out.append({"code": h["code"], "level": lv, "text": txt})
        if send:
            send(txt, f"flow_{today}_{h['code']}_L{lv}")
    return out


# ───────────────────────── 저장 ─────────────────────────
FIELDS = ["code", "f", "fw", "i", "p", "price", "flu", "tv"]


def save_snapshot(T, today, hhmm, out_dir=None):
    out_dir = out_dir or OUT_DIR
    d = os.path.join(out_dir, today)
    os.makedirs(d, exist_ok=True)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(FIELDS)
    for r in T.values():
        w.writerow([r[k] for k in FIELDS])
    p = os.path.join(d, f"{hhmm}.csv.gz")
    with gzip.open(p, "wt", encoding="utf-8", newline="") as f:
        f.write(buf.getvalue())
    return p


def save_latest(obj, out_dir=None):
    out_dir = out_dir or OUT_DIR
    os.makedirs(out_dir, exist_ok=True)
    p = os.path.join(out_dir, "latest.json")
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(p + ".tmp", p)
    return p


def load_latest(out_dir=None):
    out_dir = out_dir or OUT_DIR
    try:
        with open(os.path.join(out_dir, "latest.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def day_series(code, today, out_dir=None):
    """오늘 스냅샷들에서 한 종목의 시각별 f·fw·i·p — 대시보드 장중 흐름용."""
    out_dir = out_dir or OUT_DIR
    d = os.path.join(out_dir, today)
    out = []
    if not os.path.isdir(d):
        return out
    for fn in sorted(os.listdir(d)):
        if not fn.endswith(".csv.gz"):
            continue
        try:
            with gzip.open(os.path.join(d, fn), "rt", encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    if r["code"] == code:
                        out.append({"tm": fn[:4], **{k: float(r[k]) for k in ("f", "fw", "i", "p", "price", "flu")}})
                        break
        except Exception:
            continue
    return out


def in_window(now=None):
    now = now or datetime.now()
    try:
        import market_calendar as MC
        td = MC.is_trading_day(now)
    except Exception:
        td = now.weekday() < 5
    hm = now.strftime("%H%M")
    return td and WINDOW[0] <= hm <= WINDOW[1]


def run(cli=None, now=None, send=None, real_dir=None, out_dir=None, log=print):
    real_dir, out_dir = real_dir or REAL_DIR, out_dir or OUT_DIR
    now = now or datetime.now()
    today, hhmm = now.strftime("%Y%m%d"), now.strftime("%H%M")
    t0 = time.time()
    if cli is None:
        k, s, lab = app_keys()
        cli = Client(k, s)
        log(f"[flow] 키: {lab}")
    holds = bot_holdings(real_dir)
    raw = collect(cli, today, [h["code"] for h in holds])
    T = build_table(raw)
    if not T:
        raise RuntimeError("수급 자료가 비어 있음(장 시작 전이거나 조회 실패)")
    al = alerts(T, holds, today, send)
    hold_rows = []
    ch = charts(raw)
    for h in holds:
        r = dict(T.get(h["code"]) or {"code": h["code"], "name": h["name"]})
        r.update(pnl_pct=h.get("pnl_pct"), level=alert_level(T.get(h["code"])), chart=ch.get(h["code"]))
        hold_rows.append(r)
    obj = {"at": now.strftime("%Y-%m-%d %H:%M"), "date": today, "n": len(T), "calls": cli.calls,
           "sec": round(time.time() - t0, 1), "rank": rankings(T), "sectors": sectors(raw),
           "holdings": hold_rows, "alerts": al,
           "totals": {"f": round(sum(r["f"] for r in T.values())), "fw": round(sum(r["fw"] for r in T.values())),
                      "i": round(sum(r["i"] for r in T.values())), "p": round(sum(r["p"] for r in T.values()))}}
    save_snapshot(T, today, hhmm, out_dir)
    save_latest(obj, out_dir)
    log(f"[flow] {obj['at']} 종목 {len(T)} · 호출 {cli.calls} · {obj['sec']}초 · 알림 {len(al)}")
    return obj


def main():
    ap = argparse.ArgumentParser(description="실시간 수급맵 수집(조회 전용)")
    ap.add_argument("--force", action="store_true", help="장 시간 밖이어도 한 번")
    a = ap.parse_args()
    os.chdir(HERE)
    if not a.force and not in_window():
        print("[flow] 장 시간 밖 — 건너뜀")
        return 0
    try:
        import notifier
        send = notifier.safe_send_once
    except Exception:
        send = None
    try:
        run(send=send)
    except Exception as e:
        print(f"[flow] 오류: {type(e).__name__}: {str(e)[:300]}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
