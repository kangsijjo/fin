# -*- coding: utf-8 -*-
"""
trade_plan.py — 매매 예고 텔레그램 (§110, 2026-12-09)

  python trade_plan.py evening    거래일 20:30 — 내일 아침(09:00~09:03) 매매 예정 (§154: 19:00 → 20:30, 애프터마켓 20:00 마감 뒤.
                                  본계좌 지정가는 오늘 정규장 종가 기준, 애프터 마감가·등락은 참고로 같이 보여 줌)
                                  본계좌 · 키움 모의(안C) · KIS 모의(안D) 각자 '지금 잔고·빈 칸·점수 순·기준·예산'으로
                                  실제로 살 종목(+ KIS 는 09:01 손절 매도). 18:30 신호가 끝난 뒤.
  python trade_plan.py preclose   거래일 15:10 — ① 오늘 15:21 매매 예정(키움 두 계좌: 만기·손절·급락 매도 + 빈 칸 보조 매수,
                                  KIS: 만기 매도) → 계산 끝나는 대로 1통
                                  ② 내일 살 예비 후보(장중 잠정 시세로 전략 신호) → 끝나는 대로 1통

계산은 각 트레이더의 plan 명령(kiwoom_trader.py / kis_trader.py plan-next|plan-close)이 한다 — 라이브 매수와 같은 고르기를
'주문 없이' 돌린다(주문·원장·전송 기록·경보 없음). 계좌마다 따로 프로세스(본계좌 프로필이 다른 계좌로 새지 않게).
결과: 각 계좌 plan_*.json + db/trade_plan/{evening|preclose}_YYYYMMDD.json, 로그 logs/trade_plan_YYYYMMDD.log.
"""
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

OUT_DIR = os.path.join(HERE, "db", "trade_plan")
LOG_DIR = os.path.join(HERE, "logs")
# (계좌키, 표시, 스크립트, 환경, plan 파일 폴더)
ACCOUNTS = [
    ("kiwoom_real", "💰 키움 본계좌", "kiwoom_trader.py", {"KIWOOM_PROFILE": "real"}, os.path.join("db", "kiwoom_real")),
    ("kiwoom", "🧪 키움 모의(안C)", "kiwoom_trader.py", {}, os.path.join("db", "kiwoom")),
    ("kis", "🧪 KIS 모의(안D)", "kis_trader.py", {}, os.path.join("db", "kis")),
]
try:                                         # [§148] 끝낸 모의계좌는 예고에서 뺀다
    import retired as _RT
    ACCOUNTS = [a for a in ACCOUNTS if not _RT.is_retired(a[0])]
except ImportError:
    pass
PLAN_TIMEOUT = 240                         # 계좌당(잔고·시세 조회 + 강도 재확인)
PREVIEW_TIMEOUT = 600
EVENING_FROM = "1600"                      # 저녁 예고: 오늘 신호가 있어야 — 16:00 뒤만
PRECLOSE_WINDOW = ("0900", "1517")         # 마감 전 예고: 15:21 실매매(재시도 15:26·15:31)와 겹치지 않게 15:17 전까지
WEEK = "월화수목금토일"
MODE_LABEL = {"live": "실주문", "dryrun": "드라이런", "off": "꺼짐", "mock": "모의"}


def _now():
    return datetime.now()


def _log(msg):
    line = f"[{_now():%H:%M:%S}] {msg}"
    print(line, flush=True)
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(os.path.join(LOG_DIR, f"trade_plan_{_now():%Y%m%d}.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def _trading_day(d):
    try:
        import market_calendar as mc
        return mc.is_trading_day(d)
    except Exception:
        return d.weekday() < 5


def next_trading_day(d):
    cur = d + timedelta(days=1)
    for _ in range(30):
        if _trading_day(cur):
            return cur
        cur += timedelta(days=1)
    return cur


def guard(kind, now=None):
    """실행해도 되는 때인가 → '' 또는 막는 이유."""
    now = now or _now()
    if not _trading_day(now):
        return "오늘은 거래일이 아님"
    hm = now.strftime("%H%M")
    if kind == "evening" and hm < EVENING_FROM:
        return f"저녁 예고는 {EVENING_FROM[:2]}:{EVENING_FROM[2:]} 뒤에(오늘 신호가 18:30 에 나옴)"
    if kind == "preclose" and not (PRECLOSE_WINDOW[0] <= hm < PRECLOSE_WINDOW[1]):
        return ("마감 전 예고는 09:00~15:17 에만 — 15:21 실제 매매(재시도 포함)와 같은 키·원장을 동시에 쓰지 않게")
    return ""


def run_plans(kind, accounts=None, runner=None):
    """계좌마다 plan 명령 실행 → {계좌키: plan dict}. runner(cmd, env) 는 테스트용."""
    accounts = ACCOUNTS if accounts is None else accounts
    arg = "plan-next" if kind == "evening" else "plan-close"
    out = {}
    for key, label, script, extra, folder in accounts:
        env = {k: v for k, v in os.environ.items() if k != "KIWOOM_PROFILE"}
        env.update(extra, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        cmd = [sys.executable, os.path.join(HERE, script), arg]
        path = os.path.join(HERE, folder, f"plan_{'next' if kind == 'evening' else 'close'}.json")
        t0 = _now()
        try:
            if runner:
                rc, text = runner(cmd, env)
            else:
                p = subprocess.run(cmd, cwd=HERE, env=env, capture_output=True, text=True, encoding="utf-8",
                                   errors="replace", timeout=PLAN_TIMEOUT)
                rc, text = p.returncode, (p.stdout or "") + (p.stderr or "")
            _log(f"{label} {arg} rc={rc}\n" + "\n".join("    " + x for x in text.strip().splitlines()[-25:]))
        except subprocess.TimeoutExpired:
            rc = -1
            _log(f"{label} {arg} 시간 초과({PLAN_TIMEOUT}s)")
        d = None
        try:
            if os.path.exists(path) and os.path.getmtime(path) >= t0.timestamp() - 2:
                with open(path, encoding="utf-8") as f:
                    d = json.load(f)
        except Exception as e:
            _log(f"{label} 결과 읽기 실패: {e}")
        if d is None:
            d = {"ok": False, "error": f"계산 실패(rc={rc}) — logs/trade_plan_{_now():%Y%m%d}.log", "buys": [], "sells": []}
        d["_label"] = label
        out[key] = d
    return out


def _won(v):
    try:
        return f"{float(v):,.0f}원"
    except Exception:
        return "-"


def _pct(v):
    return "" if v is None else f" ({float(v):+.1f}%)"


def _slot_line(d):
    i = d.get("info") or {}
    if not i:
        return ""
    if i.get("slot_mode") == "pool" or i.get("max_hold"):
        cap = i.get("max_hold") or (i.get("held", 0) + i.get("avail", 0))
        s = f"보유 {i.get('held', 0)}/{cap} · 빈 칸 {i.get('avail', 0)}"
    else:
        s = "칸 " + " ".join(f"{k} {v}" for k, v in (i.get("slots") or {}).items())
    return s + f" · 주문가능 {_won(i.get('deposit'))}" + (f" · 신호 {i['n_signals']}건" if i.get("n_signals") is not None else "")


def account_block(d, kind):
    head = d.get("_label", d.get("label", ""))
    if d.get("real"):
        head += f" [{MODE_LABEL.get(d.get('mode'), d.get('mode'))}]"
    lines = [head]
    pf = d.get("preflight")                        # [§177] 본계좌 — 예고된 주문 안전 점검
    if pf and pf.get("ok") is False:
        lines.append(f"  🛑 주문 점검 실패 {len(pf.get('problems') or [])}건 — 확인 필요:")
        lines += [f"   ! {x}" for x in (pf.get("problems") or [])[:8]]
    elif pf and pf.get("ok") is None:
        lines.append(f"  ⚠ 주문 점검을 못 함 — {'; '.join(pf.get('problems') or [])}")
    sl = _slot_line(d)
    if sl:
        lines.append("  " + sl)
    sells = d.get("sells") or []
    if sells:
        when = (("내일 15:21 마감 동시호가 · 만기·공시 매도(손절·급락은 내일 시세로)" if d.get("real") else
                 "09:01 시가" if d.get("account") == "kis" else "") if kind == "evening" else "15:21 마감 동시호가")
        lines.append(f"  🔴 매도 {len(sells)}건{(' (' + when + ')') if when else ''}")
        for r in sells:
            lines.append(f"   · {r.get('name')}({r.get('code')}) {r.get('qty', 0):,}주 — {r.get('why')}{_pct(r.get('pnl_pct'))}")
    buys = d.get("buys") or []
    if buys:
        when = ("09:00 지정가 · 전일 종가+6호가까지만" if d.get("real") else "09:00~09:03 시장가") if kind == "evening" \
            else "지금 [본계좌 매수]를 누르면 · 지정가 · 전일 종가+6호가까지만" if kind == "now" else "15:21 빈 칸 보조 매수"
        tot = sum(float(b.get("amount") or 0) for b in buys)
        lines.append(f"  🟢 매수 {len(buys)}건 ({when}) · 합계 약 {_won(tot)}")
        for n, b in enumerate(buys, 1):
            sc = b.get("why") or ""
            lines.append(f"   {n}. {b.get('name')}({b.get('code')}) · {b.get('strategy')} · {sc} · "
                         f"{b.get('qty', 0):,}주 약 {_won(b.get('amount'))}")
    if not sells and not buys and d.get("ok", True):
        lines.append("  매매 예정 없음")
    for x in d.get("am_skip") or []:               # [§155] 본계좌 — 애프터마켓 급락이라 내일 안 삼
        lines.append(f"  🌙⚠ 애프터 급락으로 제외: {x.get('name')}({x.get('code')}) · {x.get('strategy')} · "
                     f"{float(x.get('am_chg') or 0):+.1f}% ({x.get('src')}) — 본계좌만 제외, 가상 매매는 그대로")
    for x in d.get("disc_skip") or []:             # [§167] 본계좌 — 매수 전 공시(유상증자·결정 철회·전환청구권 행사)라 안 삼
        _ds = x.get("dates") or [""]
        lines.append(f"  📢⚠ 공시로 제외: {x.get('name')}({x.get('code')}) · {x.get('strategy')} · "
                     f"{'·'.join(x.get('cats') or [])} ({str(_ds[-1])[4:6]}/{str(_ds[-1])[6:]}) — 본계좌만 제외, 가상 매매는 그대로")
    for x in d.get("short") or []:
        lines.append(f"  ⚠ 잔액 부족으로 못 삼: {x.get('name')}({x.get('code')}) — {x.get('why')}")
    for x in d.get("failed") or []:
        lines.append(f"  ⚠ 계산 중 확인 실패: {x.get('name')}({x.get('code')}) — {x.get('why')}")
    sf = d.get("slot_full") or []                  # [§122] 본계좌 — 강도는 통과했지만 칸이 차서 못 살 신호
    if sf:
        lines.append(f"  🈵 칸이 차서 못 살 신호 {len(sf)}건: " + ", ".join(
            f"{x.get('name')}({x.get('strategy')} {x.get('score') if x.get('score') is not None else '-'})" for x in sf[:5])
            + (f" 외 {len(sf) - 5}건" if len(sf) > 5 else ""))
    for x in d.get("notes") or []:
        lines.append(f"  ℹ {x}")
    if pf and pf.get("ok") is True and (sells or buys):
        lines.append("  🛡 주문 점검 통과(직접 보유 매도·수량·중복·칸·금액)")
    if not d.get("ok", True):
        lines.append(f"  🚨 예고 계산 실패: {d.get('error')}")
    return "\n".join(lines)


def evening_text(plans, now=None):
    now = now or _now()
    nd = next_trading_day(now)
    head = (f"🌙 내일({nd:%m/%d} {WEEK[nd.weekday()]}) 아침 매매 예고 — {now:%H:%M} 계산\n"
            "※ 지금 잔고·빈 칸·점수 순으로 계산한 것. 내일 시가·체결·밤사이 변경에 따라 수량·금액은 달라질 수 있어요.")
    return [head] + [account_block(plans[k], "evening") for k in plans]


def preclose_text(plans, now=None):
    now = now or _now()
    head = (f"⏰ 오늘 15:21 매매 예고 — {now:%H:%M} 계산\n"
            "※ 손절·급락 매도는 지금 시세 기준이라 15:21 에 바뀔 수 있어요. 키움 보조 매수는 이미 빈 칸만(오늘 판 칸은 내일 아침).")
    return [head] + [account_block(plans[k], "preclose") for k in plans]


ACCT_LABEL = {k: lab for k, lab, *_ in ACCOUNTS}


def preview_text(pv, top=8, now=None):
    now = now or _now()
    if not pv or not pv.get("as_of"):
        return [f"📋 내일 살 예비 후보 — 장중 시세를 못 받아 건너뜀({now:%H:%M})"]
    out = [f"📋 내일 살 예비 후보(장중 잠정 — {pv.get('updated', '')} 시세 기준)\n"
           "※ 오늘 종가로 뒤집힐 수 있고 점수 순위 전이에요. 확정 목록은 18:30 신호 뒤 20:30 예고로(애프터마켓 마감 반영).\n"
           "※ 외국인·기관 수급을 쓰는 전략은 장중엔 오늘 수급이 없어 거의 안 잡혀요."]
    for key in ("kiwoom_real", "kiwoom", "kis"):
        a = (pv.get("accounts") or {}).get(key)
        if a is None or key not in ACCT_LABEL:      # [§148] 끝낸 모의계좌는 빼고
            continue
        lines = [ACCT_LABEL.get(key, key)]
        if a.get("error"):
            lines.append(f"  🚨 계산 실패: {a['error']}")
        cnt = a.get("counts") or {}
        lines.append("  " + (" · ".join(f"{k} {v}" for k, v in cnt.items()) or "전략 없음"))
        items = a.get("items") or []
        for it in items[:top]:
            lines.append(f"   · {it.get('name')}({it.get('code')}) {it.get('strategy')} — {float(it.get('price') or 0):,.0f}")
        if len(items) > top:
            lines.append(f"   … 외 {len(items) - top}건")
        for sk in a.get("skipped") or []:
            lines.append(f"  ℹ {sk.get('strategy')}: {sk.get('why')}")
        out.append("\n".join(lines))
    return out


def send_blocks(blocks, send=None):
    """텔레그램 4000자 제한 — 계좌 블록 단위로 나눠 보낸다."""
    if send is None:
        from notifier import safe_send as send
    msgs, cur = [], ""
    for b in blocks:
        if cur and len(cur) + len(b) + 2 > 3800:
            msgs.append(cur)
            cur = ""
        cur = (cur + "\n\n" + b) if cur else b
    if cur:
        msgs.append(cur)
    for m in msgs:
        send(m)
    return msgs


def _save(kind, payload):
    try:
        os.makedirs(OUT_DIR, exist_ok=True)
        with open(os.path.join(OUT_DIR, f"{kind}_{_now():%Y%m%d}.json"), "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, default=str)
    except Exception as e:
        _log(f"저장 실패: {e}")


def run_preview(runner=None):
    """마감 전 예비 후보 — intraday_preview.py 를 세 계좌로(대시보드용 파일은 건드리지 않게 따로 저장)."""
    out = os.path.join(OUT_DIR, f"preview_close_{_now():%Y%m%d}.json")
    os.makedirs(OUT_DIR, exist_ok=True)
    cmd = [sys.executable, os.path.join(HERE, "intraday_preview.py"), "--accounts", "kiwoom,kiwoom_real,kis", "--out", out]
    t0 = _now()
    try:
        if runner:
            rc, text = runner(cmd, dict(os.environ))
        else:
            p = subprocess.run(cmd, cwd=HERE, capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=PREVIEW_TIMEOUT)
            rc, text = p.returncode, (p.stdout or "") + (p.stderr or "")
        _log(f"예비 후보 rc={rc}\n" + "\n".join("    " + x for x in text.strip().splitlines()[-15:]))
    except subprocess.TimeoutExpired:
        _log(f"예비 후보 시간 초과({PREVIEW_TIMEOUT}s)")
    try:
        if os.path.exists(out) and os.path.getmtime(out) >= t0.timestamp() - 2:
            with open(out, encoding="utf-8") as f:
                return json.load(f)
    except Exception as e:
        _log(f"예비 후보 읽기 실패: {e}")
    return None


def main(argv=None, runner=None, send=None):
    argv = sys.argv[1:] if argv is None else argv
    kind = (argv[0] if argv else "").strip()
    force = "--force" in argv
    if kind not in ("evening", "preclose"):
        print("사용법: python trade_plan.py evening|preclose [--force]")
        return 2
    os.chdir(HERE)
    why = guard(kind)
    if why and not force:
        _log(f"{kind} 건너뜀 — {why}")
        print(why)
        return 0
    _log(f"===== {kind} 시작 =====")
    plans = run_plans(kind, runner=runner)
    blocks = evening_text(plans) if kind == "evening" else preclose_text(plans)
    send_blocks(blocks, send=send)
    payload = {"kind": kind, "made": _now().strftime("%Y-%m-%d %H:%M"), "plans": plans}
    if kind == "preclose":                 # ② 예비 후보 — ①을 먼저 보낸 뒤(15:21 전에 도착하게)
        pv = run_preview(runner=runner)
        send_blocks(preview_text(pv), send=send)
        payload["preview"] = pv
    _save(kind, payload)
    _log(f"===== {kind} 끝 =====")
    return 0 if all(p.get("ok", True) for p in plans.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
