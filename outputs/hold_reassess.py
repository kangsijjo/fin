# -*- coding: utf-8 -*-
"""
hold_reassess.py — 본계좌 보유 종목 '보유 재점검' (2026-12-23, 설명서 §151)

무엇을 하나
  지금 들고 있는 자동매매 종목 하나를 두고 "매도 예정일까지 더 들고 갈까, 지금 팔까"를 숫자로 본다.
  ① 같은 전략의 과거 매매(엔진 백테스트, 2018~ 전체 신호)를 지금과 같은 '경과일'에서 멈춰 세운다.
  ② 그때 손익(진입일 시가 기준)이 지금과 비슷했던 매매들이 '남은 기간'에 어떻게 됐는지 본다
     (본계좌 손절·익절·보유일 규칙 그대로: 종가가 선을 넘으면 다음날 시가, 아니면 만기일 종가).
  ③ 그 종목 자체의 흐름(외국인·거래대금·이동평균·고점 대비)과 매수 체결가 차이를 함께 정리한다.
  ④ 한 줄 판정(보유 유리 / 중립 / 매도 유리 / 판단 어려움) + 근거 강도 + 이유 문장.
  ⑤ (선택) --ai: PC 에 설치된 Claude Code(claude -p)에 결과를 넘겨 자연스러운 설명 + 뉴스·공시 확인을 받는다.
     API 키가 아니라 claude.ai 구독 로그인으로 돈다(ANTHROPIC_API_KEY 는 지우고 실행 — 있으면 API 과금이라).

주문은 절대 하지 않는다(읽기·계산만).

실행
  python hold_reassess.py --code 358570            # 계산만 → db/hold_reassess/358570.json
  python hold_reassess.py --code 358570 --ai       # 계산 + Claude 설명
  python hold_reassess.py --code 358570 --ai-only  # 오늘 계산이 있으면 Claude 설명만
"""
import argparse
import json
import math
import os
import pickle
import shutil
import subprocess
import sys
import time
from datetime import datetime

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
REAL_DIR = os.path.join(HERE, "db", "kiwoom_real")
OUT_DIR = os.path.join(HERE, "db", "hold_reassess")
ACCT = "kiwoom_real"
MIN_N = 15                 # 이보다 적으면 '판단 어려움'
BANDS = (3.0, 5.0, 8.0)    # 비슷한 손익 = 지금 ±3%p, 모자라면 ±5·±8
WANT_N = 20
AI_TIMEOUT = 300


def _p(*a):
    return os.path.join(OUT_DIR, *a)


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def out_path(code):
    return _p(f"{code}.json")


def load_result(code):
    try:
        with open(out_path(code), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def save_result(code, obj):
    os.makedirs(OUT_DIR, exist_ok=True)
    tmp = out_path(code) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, out_path(code))


# ───────────────────────── 보유 정보 ─────────────────────────
def position_info(code, real_dir=REAL_DIR):
    """스냅샷(현재가·평균가) + 원장(전략·신호일·보유일·진입가). 없으면 None."""
    import csv
    snap = {}
    try:
        with open(os.path.join(real_dir, "snapshot.json"), encoding="utf-8") as f:
            snap = json.load(f)
    except Exception:
        pass
    pos = next((p for p in snap.get("positions") or [] if str(p.get("code")) == code), None)
    led = None
    try:
        with open(os.path.join(real_dir, "kiwoom_positions.csv"), encoding="utf-8-sig") as f:
            led = next((r for r in csv.DictReader(f) if str(r.get("code", "")).zfill(6) == code), None)
    except Exception:
        pass
    if not pos or not led:
        return None
    return {"code": code, "name": pos.get("name", ""), "qty": int(pos.get("qty") or 0),
            "price": float(pos.get("price") or 0), "avg_price": float(pos.get("avg_price") or 0),
            "pnl_pct": pos.get("pnl_pct"), "snap_at": f"{snap.get('date', '')} {snap.get('time', '')}".strip(),
            "strategy": led.get("strategy", ""), "signal_date": str(led.get("signal_date", "")),
            "holding": int(float(led.get("holding_days") or 0) or 20),
            "entry_px": float(led.get("entry_px") or 0) or float(pos.get("avg_price") or 0)}


def exit_rules(live):
    """본계좌 그 전략의 손절·익절(%) — 없으면 None."""
    try:
        import live_config as LC
        A = LC.account(ACCT)
        st, tk = A.get("stop", {}).get(live), A.get("take", {}).get(live)
        return (None if st is None else round(st * 100, 2)), (None if tk is None else round(tk * 100, 2))
    except Exception:
        return None, None


# ───────────────────────── 날짜 ─────────────────────────
def day_index(dates, signal_date, today):
    """(진입 위치, 오늘 위치, 달력). 진입 = 신호 다음 거래일. 오늘이 자료 마지막 날 뒤의 거래일이면 끝에 붙인다."""
    ds = list(dates)
    if today > ds[-1]:
        try:
            import market_calendar as MC
            ok = MC.is_trading_day(datetime.strptime(today, "%Y%m%d").date())
        except Exception:
            ok = datetime.strptime(today, "%Y%m%d").weekday() < 5
        if ok:
            ds.append(today)
    if signal_date not in ds:
        return None, None, ds
    ti = ds.index(today) if today in ds else len(ds) - 1
    return ds.index(signal_date) + 1, ti, ds


# ───────────────────────── 과거 매매 경로 ─────────────────────────
def sim_rest(ep, closes, opens, k, x, stop, take):
    """경과일 k 종가에서 들고 있다가 라이브 규칙으로 끝까지: (청산가, 청산 위치). closes/opens 는 진입일=0."""
    for d in range(k + 1, x + 1):
        r = (closes[d] / ep - 1) * 100
        if (stop is not None and r <= stop) or (take is not None and r >= take):
            if d < x:
                return opens[d + 1], d + 1
            return closes[d], d
    return closes[x], x


def hit_before(ep, closes, k, stop, take):
    """k 전에 이미 손절·익절로 끝난 매매인가(지금은 '아직 들고 있는' 상황이라 빼야 함)."""
    for d in range(0, k):
        r = (closes[d] / ep - 1) * 100
        if (stop is not None and r <= stop) or (take is not None and r >= take):
            return True
    return False


def collect(trades, C, O, didx, k, x, stop, take, mkt=None):
    """trades = [(entry_date, code, entry_price)], C·O = {code: np.array(날짜순)}, didx = {date: i}.
    → [(r_k, fwd, fwd_vs_mkt)] — 경로가 만기까지 다 있는 매매만."""
    out = []
    for ed, code, ep in trades:
        i = didx.get(ed)
        c, o = C.get(code), O.get(code)
        if i is None or c is None or i + x >= len(c):
            continue
        cl, op = c[i:i + x + 1], o[i:i + x + 1]
        if not np.all(np.isfinite(cl)) or not np.all(np.isfinite(op[1:])):
            continue
        ep = float(ep) if ep and ep > 0 else float(op[0])
        if ep <= 0 or hit_before(ep, cl, k, stop, take):
            continue
        xp, xd = sim_rest(ep, cl, op, k, x, stop, take)
        rk = (cl[k] / ep - 1) * 100
        fwd = (xp / cl[k] - 1) * 100
        m = mkt(i + k, i + xd) if mkt else 0.0
        out.append((round(rk, 3), round(fwd, 3), round(fwd - m, 3)))
    return out


def group_stats(rows):
    if not rows:
        return {"n": 0}
    f = np.array([r[1] for r in rows])
    a = np.array([r[2] for r in rows])
    sd = float(f.std(ddof=1)) if len(f) > 1 else 0.0
    return {"n": int(len(f)), "mean": round(float(f.mean()), 2), "med": round(float(np.median(f)), 2),
            "up": round(float((f > 0).mean() * 100), 1), "worst": round(float(f.min()), 1), "best": round(float(f.max()), 1),
            "sd": round(sd, 2), "mkt_mean": round(float(a.mean()), 2), "mkt_med": round(float(np.median(a)), 2),
            "t": round(float(f.mean() / (sd / math.sqrt(len(f)))), 2) if sd > 0 and len(f) > 1 else 0.0}


def similar(rows, r_now):
    """지금 손익(전략 기준) ±3%p → 모자라면 ±5·±8. (밴드, 행들)."""
    for b in BANDS:
        sel = [r for r in rows if abs(r[0] - r_now) <= b]
        if len(sel) >= WANT_N:
            return b, sel
    return BANDS[-1], [r for r in rows if abs(r[0] - r_now) <= BANDS[-1]]


def verdict(st):
    """→ (판정, 근거 강도). 남은 기간 평균·중앙값·오른 비율이 같은 쪽을 가리킬 때만 한쪽 판정."""
    n = st.get("n", 0)
    if n < MIN_N:
        return "판단 어려움", f"비슷한 과거 매매가 {n}건뿐"
    m, md, up, t = st["mean"], st["med"], st["up"], abs(st.get("t") or 0)
    if m > 1 and md > 0 and up >= 55:
        v = "보유 유리"
    elif m < -1 and md < 0 and up <= 45:
        v = "매도 유리"
    else:
        return "중립", f"과거 {n}건 — 남은 기간 결과가 한쪽으로 기울지 않음"
    s = "강함" if (t >= 2 and n >= 30) else ("보통" if t >= 1 else "약함")
    return v, f"근거 {s} (과거 {n}건, t={st.get('t')})"


# ───────────────────────── 종목 흐름 ─────────────────────────
def stock_facts(g, info, ei, ti, ds):
    """g = 그 종목 일봉(date 순, 자료 마지막 날까지). 현재가는 스냅샷."""
    f = {}
    gd = {str(d): i for i, d in enumerate(g["date"].astype(str))}
    close = g["close"].to_numpy(float)
    opn = g["open"].to_numpy(float)
    fn = g["foreign_net"].to_numpy(float) if "foreign_net" in g else np.full(len(g), np.nan)
    tv = g["trading_value"].to_numpy(float) if "trading_value" in g else np.full(len(g), np.nan)
    sd, ed = info["signal_date"], (ds[ei] if ei is not None and ei < len(ds) else None)
    now = info["price"]
    last = len(g) - 1
    f["last_date"] = str(g["date"].iloc[-1])
    f["last_close"] = float(close[-1])
    f["today_chg"] = round((now / close[-1] - 1) * 100, 2) if close[-1] > 0 and f["last_date"] < ds[ti] else None
    if sd in gd:
        f["signal_close"] = float(close[gd[sd]])
    if ed and ed in gd:
        j = gd[ed]
        f["entry_open"] = float(opn[j])
        seg = close[j:]
        f["peak_close"] = float(np.nanmax(seg)) if len(seg) else None
        f["from_peak"] = round((now / f["peak_close"] - 1) * 100, 2) if f.get("peak_close") else None
        fs = fn[j:]
        f["foreign_sum_eok"] = round(float(np.nansum(fs)) / 1e8, 1)
        last10 = fs[-10:]
        f["foreign_days"] = int(np.sum(np.isfinite(last10)))
        f["foreign_neg_days"] = int(np.sum(last10 < 0))
        if sd in gd:
            s = gd[sd]
            base = np.nanmean(tv[max(0, s - 4):s + 1])
            rec = np.nanmean(tv[-5:])
            f["tv_recent_eok"] = round(rec / 1e8, 1) if np.isfinite(rec) else None
            f["tv_signal_eok"] = round(base / 1e8, 1) if np.isfinite(base) else None
            f["tv_ratio"] = round(rec / base * 100) if base and np.isfinite(base) and np.isfinite(rec) else None
    if last >= 59:
        ma20, ma60 = float(np.mean(close[-20:])), float(np.mean(close[-60:]))
        f["ma20"], f["ma60"] = round(ma20), round(ma60)
        f["gc_alive"] = bool(ma20 > ma60)
        f["vs_ma20"] = round((now / ma20 - 1) * 100, 2)
    return f


def reasons(info, f, st, band, rest, exit_date, stop, take, r_now):
    """사람이 읽는 이유 문장. (기호, 문장) — '+' 보유 쪽, '−' 매도 쪽, '·' 중립."""
    out = []
    out.append(("·", f"매도 예정 {exit_date[4:6]}-{exit_date[6:]} (오늘 뒤로 {rest}거래일 남음, 보유일 {info['holding']}일 기준)"))
    act = (info["price"] / info["avg_price"] - 1) * 100 if info["avg_price"] else None
    if act is not None and f.get("entry_open"):
        slip = (info["avg_price"] / f["entry_open"] - 1) * 100
        s = f"실제 손익 {act:+.1f}% · 전략 기준(진입일 시가 {f['entry_open']:,.0f}원) {r_now:+.1f}%"
        if abs(slip) >= 2:
            s += f" — 체결가가 시가보다 {slip:+.1f}% {'비싸' if slip > 0 else '싸'}게 잡힘"
        out.append(("·", s))
    if st.get("n", 0):
        sgn = "+" if st["mean"] > 1 and st["med"] > 0 else ("−" if st["mean"] < -1 and st["med"] < 0 else "·")
        out.append((sgn, f"과거 같은 전략·같은 경과일에 손익이 비슷했던(±{band:g}%p) {st['n']}건: 남은 기간 평균 {st['mean']:+.2f}% · "
                         f"중앙값 {st['med']:+.2f}% · 오른 비율 {st['up']:.0f}% · 시장 대비 평균 {st['mkt_mean']:+.2f}% "
                         f"(최악 {st['worst']:+.1f}% ~ 최고 {st['best']:+.1f}%)"))
    if f.get("foreign_days"):
        neg, nd = f["foreign_neg_days"], f["foreign_days"]
        sgn = "−" if neg >= max(1, nd * 0.6) else ("+" if neg <= nd * 0.3 else "·")
        out.append((sgn, f"외국인: 산 뒤 누적 {f['foreign_sum_eok']:+,.1f}억 · 최근 {nd}거래일 중 순매도 {neg}일 (매수 신호는 외국인 순매수였음)"
                    if info["strategy"].find("for") >= 0 else
                    f"외국인: 산 뒤 누적 {f['foreign_sum_eok']:+,.1f}억 · 최근 {nd}거래일 중 순매도 {neg}일"))
    if f.get("tv_ratio") is not None:
        sgn = "−" if f["tv_ratio"] < 50 else "·"
        out.append((sgn, f"거래대금: 최근 5일 평균 {f['tv_recent_eok']}억 — 신호 무렵({f['tv_signal_eok']}억)의 {f['tv_ratio']}%"))
    if f.get("gc_alive") is not None:
        out.append(("+" if f["gc_alive"] else "−",
                    f"이동평균: 20일선 {f['ma20']:,} {'>' if f['gc_alive'] else '<'} 60일선 {f['ma60']:,} "
                    f"({'골든크로스 유지' if f['gc_alive'] else '20일선이 60일선 아래로 — 신호가 깨짐'}) · 현재가는 20일선 대비 {f['vs_ma20']:+.1f}%"))
    if f.get("from_peak") is not None:
        out.append(("−" if f["from_peak"] <= -10 else "·", f"산 뒤 최고 종가 {f['peak_close']:,.0f}원 대비 {f['from_peak']:+.1f}%"))
    if f.get("today_chg") is not None and abs(f["today_chg"]) >= 3:
        out.append(("·", f"오늘 장중 {f['today_chg']:+.1f}% (어제 종가 {f['last_close']:,.0f}원 → {info['price']:,.0f}원)"))
    ep = info["entry_px"]
    if stop is not None or take is not None:
        sp = f"{ep * (1 + stop / 100):,.0f}원({stop:+g}%)" if stop is not None else "없음"
        tp = f"{ep * (1 + take / 100):,.0f}원({take:+g}%)" if take is not None else "없음"
        out.append(("·", f"손절선 {sp} · 익절선 {tp} — 매수가 {ep:,.0f}원 기준, 종가로 판정"))
    return [{"sign": s, "text": t} for s, t in out]


# ───────────────────────── Claude(구독) ─────────────────────────
def build_prompt(res):
    info, f, v = res["position"], res.get("facts", {}), res.get("verdict", {})
    lines = [
        "너는 내 국내주식 자동매매(천억이) 보조다. 내가 들고 있는 종목을 '매도 예정일까지 더 들고 갈지, 지금 팔지' 판단하는 데 도움이 되게 설명해 줘.",
        "판단은 내가 한다(투자 자문이 아니라 참고 설명). 한국어로, 짧고 분명하게.",
        "",
        f"[종목] {info['name']}({info['code']}) · 전략 {info['strategy']} · 신호일 {info['signal_date']} · 보유일 {info['holding']}일",
        f"[보유] {info['qty']}주 · 평균가 {info['avg_price']:,.0f}원 · 현재가 {info['price']:,.0f}원 ({res.get('actual_pct', 0):+.2f}%) · 시각 {info.get('snap_at', '')}",
        f"[전략 기준 손익] 진입일 시가 기준 {res.get('r_now', 0):+.2f}% · 경과 {res.get('k')}거래일 · 매도 예정 {res.get('exit_date')} (오늘 뒤로 {res.get('rest')}거래일)",
        f"[계산 판정] {v.get('label')} — {v.get('why')}",
        "[이유(계산)]",
    ]
    lines += [f"  {r['sign']} {r['text']}" for r in res.get("reasons", [])]
    g = res.get("groups", {})
    lines.append("[과거 같은 전략 남은 기간 결과 — 그룹별]")
    for k_, lab in (("all", "아직 보유 중 전체"), ("similar", "손익 비슷"), ("losing", "손실 중"), ("winning", "수익 중")):
        s = g.get(k_) or {}
        if s.get("n"):
            lines.append(f"  {lab}: {s['n']}건 · 평균 {s['mean']:+.2f}% · 중앙 {s['med']:+.2f}% · 오름 {s['up']:.0f}% · 시장대비 {s['mkt_mean']:+.2f}%")
    lines.append(f"[종목 자료] {json.dumps(f, ensure_ascii=False)}")
    lines += [
        "",
        "할 일:",
        f"1) 웹에서 '{info['name']}' 최근 며칠 뉴스·공시(특히 오늘 움직임의 이유, 유상증자·전환사채·임상·실적 등)를 확인하고 출처(사이트명·날짜)를 붙여라. 못 찾으면 못 찾았다고 써라.",
        "2) 위 숫자와 뉴스를 합쳐 형식대로 답하라:",
        "   - 한 줄 요약 (보유 쪽 / 매도 쪽 / 반반 중 어느 쪽 근거가 많은지)",
        "   - 숫자로 본 근거 3~5줄",
        "   - 뉴스·공시 1~3줄 (출처)",
        "   - 남은 기간 주의할 점 1~2줄",
        "3) 표본이 적거나 근거가 약하면 그렇다고 분명히 말하라. 확실하지 않은 것을 단정하지 마라.",
    ]
    return "\n".join(lines)


def find_claude():
    """claude 실행 파일 — 환경변수 CLAUDE_CLI → PATH → 흔한 설치 위치."""
    c = os.environ.get("CLAUDE_CLI")
    if c and os.path.exists(c):
        return c
    home = os.path.expanduser("~")
    for p in (os.path.join(home, ".local", "bin", "claude.exe"), os.path.join(home, ".local", "bin", "claude")):
        if os.path.exists(p):                        # 네이티브 설치(권장) 먼저
            return p
    for n in ("claude.exe", "claude"):
        p = shutil.which(n)
        if p and not p.lower().endswith((".cmd", ".bat")):
            return p
    for p in (shutil.which("claude.cmd"), os.path.join(os.environ.get("APPDATA", ""), "npm", "claude.cmd")):
        if p and os.path.exists(p):                  # npm 설치(.cmd) — 인자는 고정 문자열·질문은 stdin 이라 그대로 써도 됨
            return p
    return None


def claude_cmd(exe):
    cmd = [exe, "-p", "Read the request from stdin and answer it.", "--output-format", "json",
           "--allowedTools", "WebSearch,WebFetch", "--permission-mode", "dontAsk"]
    m = os.environ.get("HOLD_AI_MODEL")
    if m:
        cmd += ["--model", m]
    return cmd


def claude_env():
    """구독 로그인으로 돌게 — API 키 환경변수는 뺀다(-p 에선 키가 있으면 키를 쓴다 → API 과금)."""
    env = dict(os.environ)
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        env.pop(k, None)
    return env


def ask_claude(prompt, run=subprocess.run, timeout=AI_TIMEOUT):
    """→ {ok, text | msg}. 작업 폴더는 빈 폴더(프로젝트 설정·CLAUDE.md 를 안 읽게), 도구는 웹 검색만."""
    exe = find_claude()
    if not exe:
        return {"ok": False, "msg": "이 PC 에서 Claude Code(claude)를 찾지 못했습니다 — 설치·로그인 방법은 설명서 §151"}
    ws = _p("claude_ws")
    os.makedirs(ws, exist_ok=True)
    try:
        r = run(claude_cmd(exe), input=prompt.encode("utf-8"), capture_output=True, cwd=ws, env=claude_env(),
                timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        return {"ok": False, "msg": f"Claude 응답이 {timeout}초 안에 오지 않음"}
    except Exception as e:
        return {"ok": False, "msg": f"Claude 실행 실패: {type(e).__name__}: {str(e)[:200]}"}
    outs = (r.stdout or b"").decode("utf-8", "replace").strip()
    errs = (r.stderr or b"").decode("utf-8", "replace").strip()
    try:
        j = json.loads(outs.splitlines()[-1] if outs else "{}")
    except Exception:
        j = None
    if not isinstance(j, dict):
        return {"ok": False, "msg": (errs or outs or f"종료 코드 {r.returncode}")[:400]}
    if j.get("is_error") or r.returncode != 0:
        return {"ok": False, "msg": str(j.get("result") or errs or f"종료 코드 {r.returncode}")[:400]}
    text = "\n\n".join([str(x) for x in (j.get("earlier_results") or [])] + [str(j.get("result") or "")]).strip()
    return {"ok": bool(text), "text": text, "msg": "" if text else "빈 응답"}


# ───────────────────────── 계산 본체 ─────────────────────────
def _engine_trades(live, holding, df, last_date):
    """그 전략 엔진 백테스트(전체 신호) → [(entry_date, code, entry_price)]. 하루 한 번 캐시."""
    import live_config as LC
    import strategy_engine as SE
    eng_name = LC.engine_name(live)
    smap = {s.name: s for s in SE.ALL_STRATEGIES}
    eng = smap.get(eng_name) or smap.get(live)
    if eng is None:
        raise RuntimeError(f"전략 엔진을 찾지 못함: {live}")
    os.makedirs(OUT_DIR, exist_ok=True)
    tag = f"cache_{eng.name.replace(' ', '_')}_h{holding}_{last_date}.pkl"
    cp = _p(tag)
    if os.path.exists(cp):
        with open(cp, "rb") as fh:
            return pickle.load(fh)
    import copy
    s = copy.copy(eng)
    s.holding_days = holding
    trs = s.backtest(df.copy(), SE.DEFAULT_COSTS) or []    # [§158] None 이면 비용 계산(costs['total_pct'])에서 TypeError
    rows = [(str(t.entry_date), str(t.code).zfill(6), float(t.entry_price or 0)) for t in trs]
    for fn in os.listdir(OUT_DIR):                      # 같은 전략·보유일의 옛 캐시 정리
        if fn.startswith(f"cache_{eng.name.replace(' ', '_')}_h{holding}_") and fn != tag:
            try:
                os.remove(_p(fn))
            except OSError:
                pass
    with open(cp, "wb") as fh:
        pickle.dump(rows, fh)
    return rows


def compute(code, today=None, df=None, trades=None, info=None, rules=None, log=print):
    """보유 재점검 계산 → 결과 dict. df/trades/info/rules 는 시험용 주입."""
    import pandas as pd
    today = today or datetime.now().strftime("%Y%m%d")
    info = info or position_info(code)
    if not info:
        return {"ok": False, "msg": "본계좌 스냅샷·원장에서 이 종목을 찾지 못함(자동매매 보유만 점검 가능)"}
    stop, take = rules if rules is not None else exit_rules(info["strategy"])
    if df is None:
        from strategies.daily_loader import load_macro_daily
        log("[1] 일봉 로딩...")
        df = load_macro_daily()
    df = df.copy()
    df["date"] = df["date"].astype(str)
    df["code"] = df["code"].astype(str).str.zfill(6)
    dates = sorted(df["date"].unique())
    ei, ti, ds = day_index(dates, info["signal_date"], today)
    if ei is None:
        return {"ok": False, "msg": f"신호일 {info['signal_date']} 이 일봉 달력에 없음"}
    x = info["holding"] - 1
    k = max(0, ti - ei)
    exit_date = ds[ei + x] if ei + x < len(ds) else None
    if exit_date is None:                               # 달력 끝 뒤 — 거래일을 세어 만든다
        try:
            import market_calendar as MC
            hol = MC.load_holidays()
        except Exception:
            hol = set()
        d, need = datetime.strptime(ds[-1], "%Y%m%d"), ei + x - (len(ds) - 1)
        from datetime import timedelta
        while need > 0:
            d += timedelta(days=1)
            if d.weekday() < 5 and d.strftime("%Y%m%d") not in hol:
                need -= 1
        exit_date = d.strftime("%Y%m%d")
    rest = x - k
    g = df[df["code"] == code].sort_values("date")
    facts = stock_facts(g, info, ei, ti, ds) if len(g) else {}
    entry_open = facts.get("entry_open") or info["avg_price"]
    r_now = (info["price"] / entry_open - 1) * 100 if entry_open else 0.0
    actual = (info["price"] / info["avg_price"] - 1) * 100 if info["avg_price"] else 0.0
    res = {"ok": True, "at": _now(), "today": today, "position": info, "stop": stop, "take": take,
           "k": k, "x": x, "rest": rest, "exit_date": exit_date, "r_now": round(r_now, 2), "actual_pct": round(actual, 2),
           "facts": facts, "data_last": dates[-1]}
    if rest <= 0:
        res["verdict"] = {"label": "오늘 매도 예정", "why": "보유일이 다 됨 — 프로그램이 오늘 매도합니다"}
        res["groups"] = {}
        res["reasons"] = reasons(info, facts, {}, 0, 0, exit_date, stop, take, r_now)
        return res
    log("[2] 과거 매매 경로...")
    if trades is None:
        trades = _engine_trades(info["strategy"], info["holding"], df[df["date"] >= "20180101"], dates[-1])
    dd = df.drop_duplicates(["date", "code"], keep="last")
    piv_c = dd.pivot(index="date", columns="code", values="close").reindex(dates)
    piv_o = dd.pivot(index="date", columns="code", values="open").reindex(dates)
    del dd
    need = {c for _, c, _ in trades}
    C = {c: piv_c[c].to_numpy(float) for c in need if c in piv_c.columns}
    O = {c: piv_o[c].to_numpy(float) for c in need if c in piv_o.columns}
    didx = {d: i for i, d in enumerate(dates)}
    M = piv_c.to_numpy(float)
    _mc = {}

    def mkt(a, b):
        if (a, b) not in _mc:
            with np.errstate(all="ignore"):
                r = (M[b] / M[a] - 1) * 100
            r = r[np.isfinite(r)]
            _mc[(a, b)] = float(np.median(np.clip(r, -30, 30))) if len(r) else 0.0
        return _mc[(a, b)]
    rows = collect(trades, C, O, didx, k, x, stop, take, mkt)
    band, sim = similar(rows, r_now)
    groups = {"all": group_stats(rows), "similar": group_stats(sim), "band": band,
              "losing": group_stats([r for r in rows if r[0] < 0]), "winning": group_stats([r for r in rows if r[0] >= 0])}
    lab, why = verdict(groups["similar"])
    res.update({"groups": groups, "verdict": {"label": lab, "why": why}, "n_hist": len(trades),
                "reasons": reasons(info, facts, groups["similar"], band, rest, exit_date, stop, take, r_now)})
    return res


def main():
    ap = argparse.ArgumentParser(description="본계좌 보유 재점검(주문 없음)")
    ap.add_argument("--code", required=True)
    ap.add_argument("--ai", action="store_true", help="계산 뒤 Claude Code(구독)로 설명 받기")
    ap.add_argument("--ai-only", action="store_true", help="오늘 계산이 있으면 Claude 설명만")
    a = ap.parse_args()
    os.chdir(HERE)
    code = str(a.code).zfill(6)
    old = load_result(code) or {}
    res = old if (a.ai_only and old.get("ok") and old.get("today") == datetime.now().strftime("%Y%m%d")) else None
    if res is None:
        t0 = time.time()
        save_result(code, dict(old, stage="계산 중", stage_at=_now()))
        try:
            res = compute(code)
        except Exception as e:
            res = {"ok": False, "msg": f"계산 오류: {type(e).__name__}: {str(e)[:300]}"}
        res["sec"] = round(time.time() - t0, 1)
        if old.get("ai") and old.get("today") == res.get("today"):
            res["ai_prev"] = old["ai"]
    res["prompt"] = build_prompt(res) if res.get("ok") else ""
    if (a.ai or a.ai_only) and res.get("ok"):
        save_result(code, dict(res, stage="Claude 답변 기다리는 중", stage_at=_now()))
        r = ask_claude(res["prompt"])
        res["ai"] = dict(r, at=_now())
    res.pop("stage", None)
    save_result(code, res)
    print(json.dumps({k: res.get(k) for k in ("ok", "msg", "verdict", "sec")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
