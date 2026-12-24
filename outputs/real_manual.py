# -*- coding: utf-8 -*-
"""
real_manual.py — [§138 2026-12-18] 본계좌 '직접 매매' 기록 — 사용자가 HTS·MTS 에서 직접 판 것 · 자동 매수 주문을 취소한 것.

왜
  본계좌 원장(kiwoom_positions.csv)은 잔고를 보고 스스로 정리되지만(§96), 직접 판 가격·손익은 주문 기록에 없어
  매매 내역·성과에서 빠졌다. 또 자동매매 종목을 직접 판 뒤 같은 종목을 직접 다시 사면 원장 복구 규칙(④ '프로그램 매수
  기록이 마지막 매도보다 뒤')이 그 종목을 자동매매 몫으로 되살려 만기에 팔 수 있었다. 취소한 매수 주문도 '성공 매수'로
  남아 같은 빈틈이 있었다.

무엇을
  manual_trades.csv(db/kiwoom_real) 한 곳에 사건을 쌓는다 — kind: sell(직접 매도) · buy_cancel(자동 매수 주문 취소)
    source: auto(키움 주문체결내역 kt00007 자동 대조 — kiwoom_trader 잔고 조회 때) · manual(대시보드 입력)
  sell → 그 날짜 주문 기록(orders_YYYYMMDD.csv)에 '성공 매도' 한 줄(order_type 직접 매도) — 매매 내역·성과·원장 복구가 본다.
         원장 수량은 다음 잔고 조회의 원장 정리(§96 ①②)가 잔고에 맞춘다(여기서 직접 줄이지 않음 — 일부만 판 경우도 잔고가 정답).
  buy_cancel → 그 날짜 주문 기록에 'buy_cancel' 한 줄 + 원장: 한 주도 안 샀으면 그 종목 줄을 지움, 일부만 샀으면 산 수량으로.
         kiwoom_trader._held_buy_map 이 취소된 매수를 '성공 매수'로 보지 않는다(복구 빈틈 막음).
         같은 날 같은 종목 재매수는 그대로 막는다(취소한 데는 이유가 있다고 봄 — 칸만 비워 다른 신호가 들어오게).
  삭제(대시보드 '지우기'): 그 사건과 그것이 더한 주문 기록 줄을 지운다(원장은 잔고 정리가 다시 맞춤).
         키움 주문번호가 있는 기록(자동 대조)을 지우면 그 key 를 manual_ignored.json 에 남겨 다음 자동 대조가 다시 넣지 않는다.
  수정(대시보드 '수정', [§140 2026-12-19]): update(key, 새 값) — 지우고 새 값으로 다시 기록(주문 기록 줄도 새 값으로).
         키움 주문번호·원주문번호·시각은 그대로 둬서 key 가 같으면 자동 대조가 같은 체결을 또 넣지 않는다. 출처는 '수정됨'(edited).
"""
import csv
import json
import os
import re
from datetime import datetime

import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
DIR = os.path.join(HERE, "db", "kiwoom_real")
FIELDS = ["key", "date", "time", "kind", "code", "name", "qty", "price", "filled", "order_no", "orig_no",
          "source", "note", "recorded", "strategy"]          # [§156] strategy — 직접 매수 편입 기록용(옛 줄은 빈칸)
ORDER_FIELDS = ["time", "side", "code", "name", "strategy", "qty", "price", "order_type", "ok", "order_no", "msg"]
MARK = "[직접]"                       # 이 모듈이 주문 기록에 더한 줄 표시(msg 앞) — 삭제 때 이것만 지움
KINDS = {"sell": "직접 매도", "buy_cancel": "매수 주문 취소", "adopt": "직접 매수 편입"}   # [§156] adopt


def _p(name):
    return os.path.join(DIR, name)


def load():
    p = _p("manual_trades.csv")
    if not os.path.exists(p):
        return []
    try:
        df = pd.read_csv(p, dtype=str, encoding="utf-8-sig").fillna("")
        return df.to_dict("records")
    except Exception:
        return []


def _write_all(rows):
    os.makedirs(DIR, exist_ok=True)
    p = _p("manual_trades.csv")
    with open(p + ".tmp", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)
    os.replace(p + ".tmp", p)


IGNORED = "manual_ignored.json"       # 지운 자동 기록 key — 자동 대조가 다시 넣지 않게


def _ignored():
    try:
        with open(_p(IGNORED), encoding="utf-8") as f:
            return set(json.load(f))
    except Exception:
        return set()


def _ignore(key):
    s = _ignored() | {key}
    os.makedirs(DIR, exist_ok=True)
    with open(_p(IGNORED) + ".tmp", "w", encoding="utf-8") as f:
        json.dump(sorted(s), f, ensure_ascii=False)
    os.replace(_p(IGNORED) + ".tmp", _p(IGNORED))


def _program_sold(date, code):
    """[§144] 그날 주문 기록에 이 프로그램의 매도(직접 기록 줄 제외)가 있나."""
    p = _orders_path(date)
    if not os.path.exists(p):
        return False
    try:
        df = pd.read_csv(p, dtype=str).fillna("")
    except Exception:
        return False
    df = df[(df.get("side", "") == "sell") & ~df.get("msg", pd.Series("", index=df.index)).astype(str).str.startswith(MARK)]
    return bool((df["code"].astype(str).str.zfill(6) == str(code).zfill(6)).any())


# ── [§144] 실제 체결가 · 금액 수동 조정 ────────────────────────────────────────
FILLS = "fills.json"              # 이 프로그램 주문의 키움 체결(주문체결내역 kt00007) {orders: {주문번호: {...}}, dates: [...]}
ADJUST = "price_adjust.json"      # 사용자가 조정한 매수 금액 {주문 key: {amount, qty, note, at, orig_price, orig_qty}}


def _norm_no(v):
    return str(v or "").replace(".0", "").strip().lstrip("0")


def order_key(date, row):
    """주문 기록 한 줄의 key — 주문번호가 있으면 '날짜#번호', 없으면 '날짜#시각#종목#구분'."""
    no = _norm_no(row.get("order_no"))
    if no:
        return f"{date}#{no}"
    return f"{date}#{row.get('time', '')}#{str(row.get('code', '')).zfill(6)}#{row.get('side', '')}"


def _read_json(name, default):
    try:
        with open(_p(name), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _write_json(name, obj):
    os.makedirs(DIR, exist_ok=True)
    with open(_p(name) + ".tmp", "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(_p(name) + ".tmp", _p(name))


def load_fills():
    d = _read_json(FILLS, {})
    return {"orders": d.get("orders") or {}, "dates": d.get("dates") or []}


def save_fills(day, rows, program_nos):
    """한 날짜의 주문체결내역 → 이 프로그램 주문의 체결(수량·평균가)을 저장. 그 날짜는 '확인함'으로 남긴다."""
    d = load_fills()
    for r in rows:
        no = _norm_no(r.get("ord_no"))
        nm = f"{r.get('io_tp_nm', '')} {r.get('mdfy_cncl', '')}"
        if not no or no not in program_nos or "취소" in nm or "정정" in nm:
            continue
        q, px = _num(r.get("cntr_qty")), _num(r.get("cntr_uv"))
        if q > 0 and px > 0:
            d["orders"][no] = {"date": day, "side": "sell" if "매도" in nm else "buy",
                               "code": re.sub(r"\D", "", str(r.get("stk_cd", "")))[-6:].zfill(6), "qty": q, "price": px}
    d["dates"] = sorted(set(d["dates"]) | {day})
    _write_json(FILLS, d)


PRINCIPAL = "principal.json"      # [§150] 사용자가 넣은 투자 원금 {amount, date(YYYYMMDD), note, at}


def get_principal():
    p = _read_json(PRINCIPAL, None)
    return p if isinstance(p, dict) and int(p.get("amount") or 0) > 0 and len(str(p.get("date", ""))) == 8 else None


def set_principal(amount, date, note=""):
    """투자 원금 저장 → (됨?, 문구). date 는 'YYYYMMDD' 또는 'YYYY-MM-DD'. 이 날 뒤의 키움 입출금만 더하고 뺀다."""
    try:
        amount = int(float(str(amount).replace(",", "")))
    except Exception:
        return False, "금액은 숫자"
    d = re.sub(r"\D", "", str(date or ""))
    if amount <= 0:
        return False, "금액은 0보다 커야 합니다"
    if len(d) != 8:
        return False, "기준일은 YYYYMMDD"
    try:
        datetime.strptime(d, "%Y%m%d")
    except ValueError:
        return False, "기준일이 날짜가 아닙니다"
    _write_json(PRINCIPAL, {"amount": amount, "date": d, "note": str(note or "")[:200],
                            "at": datetime.now().strftime("%Y-%m-%d %H:%M")})
    return True, f"투자 원금 {amount:,}원 · 기준일 {d[:4]}-{d[4:6]}-{d[6:]}"


def clear_principal():
    p = _p(PRINCIPAL)
    if not os.path.exists(p):
        return False, "넣은 원금이 없습니다"
    os.remove(p)
    return True, "원금 지움 — 키움 입출금 내역으로 계산"


def load_adjust():
    return _read_json(ADJUST, {})


def set_adjust(key, amount, qty=None, note="", orig_price=None, orig_qty=None):
    """매수 금액 조정 저장 → (됨?, 문구). amount = 그 매수 주문 전체 금액(원), qty = 바꿀 수량(없으면 그대로)."""
    key = str(key or "").strip()
    if not key:
        return False, "어떤 매수인지 모릅니다"
    try:
        amount = int(float(str(amount).replace(",", "")))
        qty = None if qty in (None, "") else int(float(str(qty).replace(",", "")))
    except Exception:
        return False, "금액·수량은 숫자"
    if amount <= 0 or (qty is not None and qty <= 0):
        return False, "금액·수량은 0보다 커야 합니다"
    a = load_adjust()
    old = a.get(key) or {}
    a[key] = {"amount": amount, "qty": qty, "note": str(note or "")[:200], "at": datetime.now().strftime("%Y-%m-%d %H:%M"),
              "orig_price": old.get("orig_price", orig_price), "orig_qty": old.get("orig_qty", orig_qty)}
    _write_json(ADJUST, a)
    return True, f"매수 금액 조정 {amount:,}원" + (f" · {qty}주" if qty else "")


def clear_adjust(key):
    a = load_adjust()
    if key not in a:
        return False, "조정한 적 없는 매수입니다"
    a.pop(key)
    _write_json(ADJUST, a)
    return True, "조정 해제 — 원래 금액으로"


def make_key(ev):
    if ev.get("order_no"):
        return f"{ev['kind']}#{ev['order_no']}"
    return f"{ev['kind']}#{ev['date']}#{ev['code']}#{ev.get('qty', '')}#{ev.get('price', '')}#{ev.get('time', '')}"


def _orders_path(date):
    return _p(f"orders_{date}.csv")


def _append_order(date, row):
    path = _orders_path(date)
    new = not os.path.exists(path)
    os.makedirs(DIR, exist_ok=True)
    with open(path, "a", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=ORDER_FIELDS, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerow(row)


def _ledger_path():
    return _p("kiwoom_positions.csv")


def _ledger_fix_cancel(code, filled):
    """매수 취소 → 원장: 한 주도 안 샀으면 그 종목 줄 삭제, 일부만 샀으면 산 수량으로(tmp → 교체)."""
    p = _ledger_path()
    if not os.path.exists(p):
        return False
    df = pd.read_csv(p, dtype=str, encoding="utf-8-sig").fillna("")
    df["code"] = df["code"].astype(str).str.zfill(6)
    m = df["code"] == code
    if not m.any():
        return False
    if int(filled or 0) <= 0:
        df = df[~m]
    else:
        df.loc[m, "qty"] = str(int(filled))
    df.to_csv(p + ".tmp", index=False, encoding="utf-8-sig")
    os.replace(p + ".tmp", p)
    return True


def _strategy_of(code, date):
    """그 종목의 자동매매 전략(원장 → 그날 이전 마지막 매수 기록) — 주문 기록 줄에 같이 적어 성과가 전략별로 묶이게."""
    try:
        df = pd.read_csv(_ledger_path(), dtype=str, encoding="utf-8-sig").fillna("")
        r = df[df["code"].astype(str).str.zfill(6) == code]
        if len(r):
            return str(r.iloc[0].get("strategy", ""))
    except Exception:
        pass
    import glob
    for f in sorted(glob.glob(_p("orders_*.csv")), reverse=True):
        if os.path.basename(f)[7:15] > date:
            continue
        try:
            o = pd.read_csv(f, dtype={"code": str})
        except Exception:
            continue
        b = o[(o.get("side") == "buy") & (o["code"].astype(str).str.zfill(6) == code)]
        if len(b):
            return str(b.iloc[-1].get("strategy", "") or "")
    return ""


def validate(ev):
    """사건 검사 → (정리된 사건, 오류 문구)."""
    kind = str(ev.get("kind", ""))
    if kind == "adopt":
        return None, "직접 매수 편입은 보유 종목 표의 '구분'에서 전략을 고르세요"
    if kind not in KINDS:
        return None, "종류는 직접 매도(sell) / 매수 주문 취소(buy_cancel)"
    date = re.sub(r"\D", "", str(ev.get("date", "")))
    if not re.fullmatch(r"20\d{6}", date):
        return None, "날짜는 YYYYMMDD"
    code = re.sub(r"\D", "", str(ev.get("code", "")))
    if not code or len(code) > 6:
        return None, "종목코드 6자리"
    code = code.zfill(6)
    try:
        qty = int(float(ev.get("qty") or 0))
        price = int(float(ev.get("price") or 0))
        filled = int(float(ev.get("filled") or 0))
    except (TypeError, ValueError):
        return None, "수량·가격은 숫자"
    if kind == "sell" and (qty <= 0 or price <= 0):
        return None, "직접 매도는 수량·매도 가격이 필요합니다"
    if kind == "buy_cancel" and (qty < 0 or filled < 0):
        return None, "수량은 0 이상"
    t = re.sub(r"\D", "", str(ev.get("time") or ""))[:6]       # 키움 '093000' · 입력 '09:30' → '09:30:00'(주문 기록과 같은 꼴 — 시간순 정렬이 맞게)
    t = f"{t[:2]}:{t[2:4]}:{t[4:6] or '00'}" if len(t) >= 4 else ""
    out = {"kind": kind, "date": date, "time": t, "code": code,
           "name": str(ev.get("name") or "")[:40], "qty": qty, "price": price, "filled": filled,
           "order_no": re.sub(r"\D", "", str(ev.get("order_no") or "")), "orig_no": re.sub(r"\D", "", str(ev.get("orig_no") or "")),
           "source": ev.get("source") if ev.get("source") in ("auto", "edited") else "manual",
           "note": str(ev.get("note") or "")[:200]}
    out["key"] = make_key(out)
    return out, ""


def record(ev):
    """사건 하나 기록(같은 key 면 건너뜀) → (기록됨?, 문구)."""
    e, err = validate(ev)
    if err:
        return False, err
    rows = load()
    if any(r.get("key") == e["key"] for r in rows):
        return False, "이미 기록됨"
    if e["source"] == "auto" and e["key"] in _ignored():
        return False, "지운 자동 기록 — 다시 넣지 않음"
    if e["kind"] == "sell":                                      # [§144] 같은 매도를 두 번 세지 않게
        if e["source"] != "auto" and _program_sold(e["date"], e["code"]):
            return False, ("이 날 프로그램이 이 종목을 판 기록이 이미 있습니다 — 금액이 틀리면 매매 내역에서 [조정]하거나, "
                           "잔고 조회 때 키움 체결가로 자동으로 맞춰집니다")
        if e["source"] == "auto" and any(r.get("kind") == "sell" and r.get("date") == e["date"] and r.get("code") == e["code"]
                                         and str(r.get("qty")) == str(e["qty"]) and not r.get("order_no") for r in rows):
            return False, "같은 매도를 이미 수동으로 기록함 — 건너뜀"
    e["recorded"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    strat = _strategy_of(e["code"], e["date"])
    src = {"auto": "자동 대조", "edited": "수정"}.get(e["source"], "수동 입력")
    if e["kind"] == "sell":
        _append_order(e["date"], {"time": e["time"] or "23:59:00", "side": "sell", "code": e["code"], "name": e["name"],
                                  "strategy": strat, "qty": e["qty"], "price": e["price"], "order_type": "직접 매도",
                                  "ok": True, "order_no": e["order_no"], "msg": f"{MARK} 직접 매도({src}) {e['note']}".strip()})
    else:
        _append_order(e["date"], {"time": e["time"] or "23:59:00", "side": "buy_cancel", "code": e["code"], "name": e["name"],
                                  "strategy": strat, "qty": e["qty"], "price": 0, "order_type": "매수 취소",
                                  "ok": True, "order_no": e["orig_no"] or e["order_no"],
                                  "msg": f"{MARK} 매수 주문 취소({src}) 체결 {e['filled']}주 {e['note']}".strip()})
        _ledger_fix_cancel(e["code"], e["filled"])
    rows.append(e)
    _write_all(rows)
    return True, f"{KINDS[e['kind']]} 기록: {e['code']} {e['name']} {e['qty']}주" + (f" @ {e['price']:,}" if e["price"] else "")


def delete(key, _for_update=False):
    """사건과 그것이 더한 주문 기록 줄 삭제 → (지움?, 문구). 원장은 다음 잔고 정리가 잔고에 다시 맞춘다.
    키움 주문번호가 있는 기록이면 key 를 무시 목록에 남겨 자동 대조가 다시 넣지 않게 한다(수정 중엔 안 남김)."""
    rows = load()
    hit = [r for r in rows if r.get("key") == key]
    if not hit:
        return False, "그런 기록이 없습니다"
    e = hit[0]
    if e.get("kind") == "adopt":                                 # [§156] 편입 기록 지우기 = 편입 되돌리기
        return unadopt(e["code"])
    path = _orders_path(e["date"])
    if os.path.exists(path):
        try:
            o = pd.read_csv(path, dtype=str, encoding="utf-8-sig").fillna("")
            side = "sell" if e["kind"] == "sell" else "buy_cancel"
            m = ((o["side"] == side) & (o["code"].astype(str).str.zfill(6) == e["code"])
                 & o["msg"].astype(str).str.startswith(MARK)
                 & (o["qty"].astype(str).str.replace(r"\.0$", "", regex=True) == str(e["qty"])))
            idx = list(o[m].index)
            if idx:
                o = o.drop(idx[-1:])
                o.to_csv(path + ".tmp", index=False, encoding="utf-8-sig")
                os.replace(path + ".tmp", path)
        except Exception:
            pass
    _write_all([r for r in rows if r.get("key") != key])
    if not _for_update and (e.get("order_no") or e.get("source") in ("auto", "edited")):
        _ignore(key)
    return True, f"삭제: {KINDS.get(e['kind'], e['kind'])} {e['code']} {e.get('name', '')}"


def update(key, ev):
    """[§140] 기록 수정 → (고침?, 문구). 새 값을 먼저 검사하고, 통과하면 옛 기록(주문 기록 줄 포함)을 지우고 새 값으로 다시 기록.
    키움 주문번호·원주문번호·시각은 옛 값을 유지(자동 대조가 같은 체결을 또 넣지 않게). 종목이 그대로면 종목명도 유지."""
    rows = load()
    hit = [r for r in rows if r.get("key") == key]
    if not hit:
        return False, "그런 기록이 없습니다"
    old = hit[0]
    if old.get("kind") == "adopt":
        return False, "직접 매수 편입은 수정할 수 없습니다 — 되돌린 뒤 다시 고르세요"
    new = {k: ev.get(k, old.get(k)) for k in ("kind", "date", "code", "qty", "price", "filled", "note")}
    new.update({"time": old.get("time", ""), "order_no": old.get("order_no", ""), "orig_no": old.get("orig_no", ""),
                "source": "edited" if old.get("source") in ("auto", "edited") else "manual"})
    new["name"] = old.get("name", "") if str(new["code"]).strip().zfill(6) == str(old.get("code", "")).zfill(6) else ""
    e, err = validate(new)
    if err:
        return False, err
    if e["key"] != key and any(r.get("key") == e["key"] for r in rows):
        return False, "같은 기록이 이미 있습니다"
    same = all(str(e[k]) == str(old.get(k, "")) for k in ("kind", "date", "code", "qty", "price", "filled", "note"))
    if same:
        return False, "바뀐 내용이 없습니다"
    delete(key, _for_update=True)
    ok, msg = record(new)
    if not ok:                                   # 드문 실패 — 옛 기록을 되돌린다
        record({**old, "source": old.get("source")})
        return False, msg
    return True, "수정 — " + msg


# ── [§156 2026-12-23] 직접 산 종목을 자동매매로 편입 ─────────────────────────────────────────────────────────
#   사용자가 매매 예고를 보고 HTS 에서 직접 산 종목 → 보유 종목 표 '구분'에서 전략을 고르면 프로그램 몫이 된다.
#   · 원장(kiwoom_positions.csv)에 한 줄: 매수가 = 잔고 매입평균(실체결), 수량 = 지금 잔고 전부,
#     signal_date = 실제 매수일의 '전 거래일'(→ 진입일 = 실제 매수일, 만기 = 매수일부터 그 전략 보유일째, 사용자 선택).
#   · 그날 주문 기록에 '성공 매수' 한 줄(order_type 직접 매수 편입, msg [직접]…) — 매매 내역·전략별 성과·원장 복구(④)가 본다.
#   · 이후는 프로그램 종목과 똑같이: 보유일 만기·손절·익절 자동 매도, 전략 칸 1개 사용.
#   · 되돌리기(unadopt): 원장 줄·주문 기록 줄·편입 기록을 지움 → 다시 '직접 보유'.
#   자동매매 몫이 섞인 종목(이미 원장에 있음)은 편입 대상이 아니다(그 종목은 매도일에 직접 산 몫까지 판다 — 기존 규칙).
LEDGER_FIELDS = ["code", "entry_px", "strategy", "signal_date", "holding_days", "qty"]


def _snapshot_pos(code):
    try:
        with open(_p("snapshot.json"), encoding="utf-8") as f:
            s = json.load(f)
    except Exception:
        return None
    return next((p for p in s.get("positions") or [] if str(p.get("code", "")).zfill(6) == code), None)


def _ledger_df():
    p = _ledger_path()
    if not os.path.exists(p):
        return pd.DataFrame(columns=LEDGER_FIELDS)
    df = pd.read_csv(p, dtype=str, encoding="utf-8-sig").fillna("")
    df["code"] = df["code"].astype(str).str.zfill(6)
    return df


def _ledger_save(df):
    p = _ledger_path()
    cols = [c for c in LEDGER_FIELDS if c in df.columns] + [c for c in df.columns if c not in LEDGER_FIELDS]
    df[cols].to_csv(p + ".tmp", index=False, encoding="utf-8-sig")
    os.replace(p + ".tmp", p)


def adopt(code, strategy, date, holding, today=None):
    """직접 산 보유 종목을 자동매매로 편입 → (됨?, 문구)."""
    code = re.sub(r"\D", "", str(code or "")).zfill(6)
    date = re.sub(r"\D", "", str(date or ""))
    today = today or datetime.now().strftime("%Y%m%d")
    strategy = str(strategy or "").strip()
    if not strategy:
        return False, "전략을 고르세요"
    if not re.fullmatch(r"20\d{6}", date):
        return False, "매수일은 YYYYMMDD"
    if date > today:
        return False, "매수일이 오늘보다 뒤입니다"
    try:
        import market_calendar as MC
        d0 = datetime.strptime(date, "%Y%m%d").date()
        if not MC.is_trading_day(d0):
            return False, f"{date} 은 거래일이 아닙니다"
        sig = MC.prev_trading_day(d0).strftime("%Y%m%d")
    except ValueError:
        return False, "매수일이 날짜가 아닙니다"
    led = _ledger_df()
    if (led["code"] == code).any():
        return False, "이미 자동매매 종목입니다(원장에 있음)"
    p = _snapshot_pos(code)
    if not p or int(float(p.get("qty") or 0)) <= 0:
        return False, "잔고 스냅샷에 이 종목이 없습니다 — [🔎 본계좌 잔고] 뒤 다시"
    if float(p.get("bot_qty") or 0) > 0:
        return False, "자동매매 몫이 섞인 종목은 편입하지 않습니다"
    qty = int(float(p.get("qty") or 0))
    price = float(p.get("avg_price") or 0)
    if price <= 0:
        return False, "매입평균을 알 수 없습니다"
    try:
        holding = int(holding)
    except (TypeError, ValueError):
        holding = 20
    name = str(p.get("name", ""))[:40]
    rows = load()
    e = {"key": f"adopt#{date}#{code}#{datetime.now():%H%M%S}", "date": date, "time": "09:00:00", "kind": "adopt",
         "code": code, "name": name, "qty": qty, "price": int(round(price)), "filled": qty, "order_no": "", "orig_no": "",
         "source": "manual", "note": f"{strategy} · 보유 {holding}일(매수일 포함)", "strategy": strategy,
         "recorded": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    _append_order(date, {"time": "09:00:00", "side": "buy", "code": code, "name": name, "strategy": strategy, "qty": qty,
                         "price": price, "order_type": "직접 매수 편입", "ok": True, "order_no": "",
                         "msg": f"{MARK} 직접 매수 편입 — {strategy} · 보유 {holding}일(매수일 포함)"})
    led = pd.concat([led, pd.DataFrame([{"code": code, "entry_px": str(price), "strategy": strategy, "signal_date": sig,
                                         "holding_days": str(holding), "qty": str(qty)}])], ignore_index=True)
    _ledger_save(led)
    rows.append(e)
    _write_all(rows)
    return True, f"편입: {name}({code}) {qty:,}주 @ {price:,.0f} → {strategy} · 매수일 {date} · 보유 {holding}일"


def unadopt(code):
    """편입 되돌리기 → (됨?, 문구). 원장 줄(그 전략일 때만)·주문 기록 줄·편입 기록을 지운다."""
    code = re.sub(r"\D", "", str(code or "")).zfill(6)
    rows = load()
    hit = [r for r in rows if r.get("kind") == "adopt" and str(r.get("code", "")).zfill(6) == code]
    if not hit:
        return False, "편입한 종목이 아닙니다(프로그램이 산 종목은 되돌릴 수 없음)"
    e = hit[-1]
    led0 = _ledger_df()
    if not (led0["code"] == code).any():
        return False, "이미 팔려서 끝난 매매입니다 — 되돌리면 매매 내역이 틀어져 그대로 둡니다"
    path = _orders_path(e["date"])
    if os.path.exists(path):
        try:
            o = pd.read_csv(path, dtype=str, encoding="utf-8-sig").fillna("")
            m = ((o["side"] == "buy") & (o["code"].astype(str).str.zfill(6) == code)
                 & o["msg"].astype(str).str.startswith(f"{MARK} 직접 매수 편입"))
            idx = list(o[m].index)
            if idx:
                o = o.drop(idx[-1:])
                o.to_csv(path + ".tmp", index=False, encoding="utf-8-sig")
                os.replace(path + ".tmp", path)
        except Exception:
            pass
    led = _ledger_df()
    m = (led["code"] == code) & (led.get("strategy", "") == str(e.get("strategy", "")))
    if m.any():
        _ledger_save(led[~m])
    _write_all([r for r in rows if r.get("key") != e.get("key")])
    return True, f"되돌림: {e.get('name', '')}({code}) — 다시 '직접 보유'"


def adopted():
    """편입한 종목 {code: 기록} — 원장에 아직 있는 것만(팔려서 원장에서 빠졌으면 끝난 매매)."""
    led = _ledger_df()
    have = set(led["code"]) if len(led) else set()
    return {str(r.get("code", "")).zfill(6): r for r in load()
            if r.get("kind") == "adopt" and str(r.get("code", "")).zfill(6) in have}


def canceled_buy_orders():
    """취소돼 '한 주도 안 산' 자동 매수 → {(날짜, 종목)} · {주문번호} — kiwoom_trader._held_buy_map 이 빼고 본다."""
    keys, nos = set(), set()
    for r in load():
        if r.get("kind") == "buy_cancel" and int(float(r.get("filled") or 0)) <= 0:
            keys.add((str(r.get("date")), str(r.get("code")).zfill(6)))
            for k in ("orig_no", "order_no"):
                if r.get(k):
                    nos.add(str(r[k]).lstrip("0"))
    return keys, nos


# ── 자동 대조(키움 kt00007 주문체결내역) ──────────────────────────────────────────
def _num(x):
    try:
        return int(float(str(x).replace(",", "").replace("+", "").strip() or 0))
    except (TypeError, ValueError):
        return 0


def classify(rows, program_nos, program_sell_codes, ours, date, day_over=False):
    """한 날짜의 주문체결내역 → 기록할 사건 목록.
    day_over: 그날 장이 끝났으면 True — [§143] 이 프로그램 매수 지정가가 다 안 채워지고 장 마감으로 사라진 몫을
              '매수 취소(미체결 만료)'로 기록(전일 종가+6호가 상한 때문에 생김). 사용자가 취소·정정한 주문은 그쪽 줄로 처리.
    program_nos: 이 프로그램이 낸 주문번호(앞 0 뺀 문자열) · program_sell_codes: 그날 프로그램이 판 종목(주문번호가 비었을 때 대비)
    ours: 자동매매 종목(원장 · 프로그램 매수 기록) — 직접만 산 종목의 매매는 기록하지 않는다."""
    by_no = {str(r.get("ord_no", "")).lstrip("0"): r for r in rows}
    out = []
    for r in rows:
        nm = f"{r.get('io_tp_nm', '')} {r.get('mdfy_cncl', '')} {r.get('trde_tp', '')}"
        code = re.sub(r"\D", "", str(r.get("stk_cd", "")))[-6:].zfill(6)
        no = str(r.get("ord_no", "")).lstrip("0")
        ori = str(r.get("ori_ord", "")).lstrip("0")
        is_cancel = "취소" in nm
        is_sell = "매도" in nm
        is_buy = "매수" in nm and not is_sell
        if is_cancel and is_buy and ori and ori in program_nos:
            orig = by_no.get(ori) or {}
            out.append({"kind": "buy_cancel", "date": date, "time": str(r.get("ord_tm", "") or "")[:8], "code": code,
                        "name": str(r.get("stk_nm", "") or ""), "qty": _num(r.get("cnfm_qty") or r.get("ord_qty")),
                        "price": 0, "filled": _num(orig.get("cntr_qty")), "order_no": no, "orig_no": ori, "source": "auto",
                        "note": "키움 주문체결내역"})
        elif (day_over and is_buy and not is_cancel and "정정" not in nm and no and no in program_nos
              and _num(r.get("ord_qty")) > _num(r.get("cntr_qty"))
              and not any(str(x.get("ori_ord", "")).lstrip("0") == no for x in rows)):
            out.append({"kind": "buy_cancel", "date": date, "time": str(r.get("ord_tm", "") or "")[:8], "code": code,
                        "name": str(r.get("stk_nm", "") or ""), "qty": _num(r.get("ord_qty")) - _num(r.get("cntr_qty")),
                        "price": 0, "filled": _num(r.get("cntr_qty")), "order_no": no, "orig_no": no, "source": "auto",
                        "note": "미체결 만료(지정가 상한 위에서 장 마감)"})
        elif (is_sell and not is_cancel and "정정" not in nm and _num(r.get("cntr_qty")) > 0 and no
              and no not in program_nos and code not in program_sell_codes and code in ours):
            out.append({"kind": "sell", "date": date, "time": str(r.get("ord_tm", "") or "")[:8], "code": code,
                        "name": str(r.get("stk_nm", "") or ""), "qty": _num(r.get("cntr_qty")), "price": _num(r.get("cntr_uv")),
                        "order_no": no, "source": "auto", "note": "키움 주문체결내역"})
    return out


def save_probe(rows):
    """첫 원문 몇 줄을 남겨 필드 값(주문구분·정정취소 표기)을 사람이 확인할 수 있게."""
    p = _p("manual_probe.json")
    if rows and not os.path.exists(p):
        os.makedirs(DIR, exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(rows[:20], f, ensure_ascii=False, indent=1)


def recent(n=40):
    rows = sorted(load(), key=lambda r: (r.get("date", ""), r.get("time", ""), r.get("recorded", "")), reverse=True)
    return rows[:n]
