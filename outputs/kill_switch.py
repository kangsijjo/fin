# -*- coding: utf-8 -*-
"""
kill_switch.py — 계좌 단위 신규매수 차단 스위치 (3층 안전장치의 3층).
(2026-08-27 신설)

배경
  1·2층은 '시장이 나쁜 것'을 다루고, 이 층은 **우리 쪽이 고장난 것**을 다룬다.
  2026-08 한 달에만 이런 일이 있었다 — 전부 사람이 눈치채기 전까지 방치됐다.
    · bat 손상으로 KIS 트레이더가 3일간 로그도 없이 무실행
    · KIS 계좌가 12일간 전 주문 거부(40910000) — 만기 초과 보유 방치
    · 재시도 안전장치가 7월 도입 이후 한 번도 작동하지 않음
  watchdog 은 **알리기만 했고 멈추지는 않았다.** 이 모듈이 그 공백을 메운다.

설계 원칙
  ① **매도는 절대 막지 않는다.** 만기청산·손절·서킷브레이커는 그대로 집행한다.
     손실이 커지는 국면에서 청산까지 멈추면 위험이 오히려 커진다. 막는 것은 신규매수뿐.
  ② **해제는 사람만.** 자동 해제가 있으면 '고장난 채로 재개'가 가능해진다.
     원인을 사람이 확인했다는 사실 자체가 해제 조건이다.
  ③ **임계 최적화가 필요 없는 조건만 넣는다.** 무실행·주문불가·청산실패는
     "몇 %가 최적인가"를 물을 필요가 없다 — 발생 자체가 사고다.
  ④ **읽기 실패는 fail-open(매매 진행) + 시끄럽게 알림.** 파일 글리치로 매매가
     조용히 멈추면 이 모듈이 막으려던 바로 그 실패 유형을 새로 만드는 셈이다.
     단, 침묵하지 않도록 반드시 경보한다.

  ⑤ **[2026-12-10] 계좌별로 따로 건다**(kiwoom 키움 모의 · kis KIS 모의 · real 키움 본계좌 · all 전체).
     종전엔 스위치가 하나라 키움 **모의**계좌의 주문 거부 판정으로 **본계좌** 매수까지 멈췄다
     (12-10 오전 매수 누락). 이제 사고가 난 계좌만 멈춘다. all(사람이 거는 전체 정지)은 모두에 걸린다.
     옛 상태 파일(계좌 구분 없는 한 덩어리)은 all 로 읽는다.

사용
  트레이더:  if kill_switch.buy_blocked("키움 안C", "kiwoom"): return   # 매수만 건너뛰고 나머지 단계는 계속
             (guard_buy 는 하위호환용 — 차단 시 SystemExit 이라 뒤 단계까지 끊긴다)
  watchdog:  from kill_switch import engage;     engage("no_run", "...", account="kis")
  사람:      python kill_switch.py status
             python kill_switch.py release "원인 확인함"            # 걸린 것 전부 해제
             python kill_switch.py release kiwoom "원인 확인함"     # 그 계좌만
             python kill_switch.py engage manual "점검" real        # 그 계좌만 수동 정지(계좌 생략 = all)
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

_HERE = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(_HERE, "db", "kill_switch.json")

# 임계 최적화가 필요 없는 조건만. "발생 자체가 사고"인 것들.
REASONS = {
    "no_run":        "트레이더가 여러 거래일 연속 실행되지 않음",
    "order_blocked": "계좌가 주문을 거부(계좌 단위 오류)",
    "exit_failed":   "만기/손절 청산이 반복 실패",
    "manual":        "사람이 직접 정지",
}

# [2026-12-10] 계좌별 스위치. all = 전체(모든 계좌에 걸림).
ACCOUNTS = {
    "kiwoom": "키움 모의(안C)",
    "kis":    "KIS 모의(안D)",
    "real":   "키움 본계좌",
    "all":    "전체 계좌",
}


def _read():
    """상태 로드. (state|None, error|None) — 파일 없음은 정상(미발동)."""
    if not os.path.exists(STATE_PATH):
        return None, None
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f), None
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"


def _write(state):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_PATH)      # 원자적 교체 — 반쯤 쓰인 상태 파일 방지


def _accounts(st):
    """상태 → {계좌: 항목}. 옛 형식(계좌 구분 없음)은 all 로 읽는다."""
    if not st:
        return {}
    if isinstance(st.get("accounts"), dict):
        return {k: dict(v) for k, v in st["accounts"].items() if isinstance(v, dict)}
    if "engaged" in st or "released_at" in st:
        return {"all": dict(st)}
    return {}


def _save(acc):
    _write({"accounts": acc})


def _tag(entry, account):
    e = dict(entry or {})
    e["account"] = account
    e["account_label"] = ACCOUNTS.get(account, account)
    return e


def status(account=None):
    """(engaged: bool, state: dict|None, read_error: str|None)

    account 지정: 그 계좌 또는 all 이 걸려 있으면 True(걸린 항목을 돌려줌). 아니면 그 계좌 항목 —
      released_at 은 그 계좌와 all 해제 중 **늦은 쪽**(워치독이 '해제 이전 증거는 무시'에 씀).
    account 생략: 어느 계좌든 걸려 있으면 True(첫 항목), state['engaged_accounts'] 에 전부.
    """
    st, err = _read()
    if err:
        return False, None, err          # 읽기 실패 = fail-open
    acc = _accounts(st)
    if account:
        for k in (account, "all"):
            if acc.get(k, {}).get("engaged"):
                return True, _tag(acc[k], k), None
        e = _tag(acc.get(account), account)
        rel = max(str(acc.get(account, {}).get("released_at") or ""),
                  str(acc.get("all", {}).get("released_at") or ""))
        if rel:
            e["released_at"] = rel
        return False, e, None
    on = [k for k in ACCOUNTS if acc.get(k, {}).get("engaged")]
    if on:
        e = _tag(acc[on[0]], on[0])
        e["engaged_accounts"] = on
        return True, e, None
    e = _tag(acc.get("all"), "all")
    rel = max([str(v.get("released_at") or "") for v in acc.values()] or [""])
    if rel:
        e["released_at"] = rel
    return False, e, None


def engaged_list():
    """걸려 있는 [(계좌, 항목)] — 읽기 실패면 []."""
    st, err = _read()
    if err:
        return []
    acc = _accounts(st)
    return [(k, _tag(acc[k], k)) for k in ACCOUNTS if acc.get(k, {}).get("engaged")]


def engage(reason: str, detail: str = "", notify: bool = True, account: str = "all") -> bool:
    """그 계좌 스위치를 건다. 이미 걸려 있으면 아무것도 하지 않는다(알림 스팸 방지).
    반환: 이번 호출로 새로 걸렸으면 True."""
    st, err = _read()
    acc = {} if err else _accounts(st)
    if acc.get(account, {}).get("engaged"):
        return False
    acc[account] = {
        "engaged": True,
        "reason": reason,
        "reason_text": REASONS.get(reason, reason),
        "detail": detail,
        "engaged_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    _save(acc)
    lbl = ACCOUNTS.get(account, account)
    rel = "release" if account == "all" else f"release {account}"
    msg = (f"🚨 [신규매수 정지 — {lbl}] {acc[account]['reason_text']}\n"
           f"  {detail}\n"
           f"  · {'모든 계좌' if account == 'all' else lbl + '만'} 신규 매수를 막습니다. "
           f"매도·만기청산·손절은 계속 집행됩니다.\n"
           f"  · 원인 확인 후 해제: python kill_switch.py {rel} \"확인 내용\"")
    print(msg)
    if notify:
        try:
            import notifier
            notifier.safe_send(msg)
        except Exception:
            pass
    return True


def release(note: str = "", notify: bool = True, account=None) -> bool:
    """사람이 해제. account 생략 = 걸린 것 전부. 반환: 실제로 하나라도 해제했으면 True."""
    st, err = _read()
    acc = {} if err else _accounts(st)
    keys = [account] if account else [k for k in ACCOUNTS if acc.get(k, {}).get("engaged")]
    keys = [k for k in keys if acc.get(k, {}).get("engaged")]
    if not keys:
        print("[kill_switch] 이미 해제 상태입니다." + (f" ({ACCOUNTS.get(account, account)})" if account else ""))
        return False
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines = []
    for k in keys:
        prev = dict(acc[k])
        acc[k] = {"engaged": False, "released_at": now, "release_note": note, "prev": prev}
        lines.append(f"  · {ACCOUNTS.get(k, k)}: {prev.get('reason_text', '?')} ({prev.get('engaged_at', '?')})")
    _save(acc)
    msg = ("✅ [신규매수 재개] 정지 해제\n" + "\n".join(lines) + f"\n  해제 메모: {note or '(없음)'}")
    print(msg)
    if notify:
        try:
            import notifier
            notifier.safe_send(msg)
        except Exception:
            pass
    return True


def buy_blocked(account_label: str = "", account=None) -> bool:
    """매수 진입점에서 호출. 걸려 있으면 안내를 찍고 True — 호출부는 매수만 return 한다.

    account: kiwoom / kis / real — 그 계좌나 all 이 걸렸을 때만 막는다. 생략하면 어느 계좌든(옛 동작).

    [2026-11-20 신설] guard_buy 의 sys.exit(0) 은 '매수만 막는다'는 설계와 달리
    **같은 실행의 뒤 단계까지 끊었다.** 실측(11-19): 키움 daily-pm 이 만기 매도 3건 뒤
    매수 단계에서 종료 → watchdog 완료 마커 '오후 모드 완료'가 안 찍혀 "완주 흔적 없음"
    오경보, 체결 묶음 알림(flush_fills)도 생략. 오전 경로였다면 익절 지정가 발주
    (cmd_place_targets)까지 빠진다. 반환값 방식이면 매수만 건너뛰고 나머지는 그대로 돈다.

    읽기 실패는 종전과 같이 fail-open(False) + 경보.
    """
    on, st, err = status(account)
    if err:
        # fail-open: 상태를 못 읽었다고 매매를 멈추지는 않는다. 다만 침묵하지 않는다.
        warn = (f"⚠ [kill_switch] 상태 파일을 읽지 못했습니다({err}) — "
                f"매매는 그대로 진행합니다. db/kill_switch.json 확인 요망.")
        print(warn)
        try:
            import notifier
            notifier.safe_send(warn)
        except Exception:
            pass
        return False
    if not on:
        return False
    k = st.get("account", "all")
    rel = "release" if k == "all" else f"release {k}"
    print(f"\n[kill_switch] 신규매수 정지 상태({st.get('account_label', k)}) — {account_label} 매수를 건너뜁니다"
          f"(매도·익절·잔고 갱신은 계속).")
    print(f"  사유: {st.get('reason_text','?')} / {st.get('detail','')}")
    print(f"  발동: {st.get('engaged_at','?')}")
    print(f"  해제: python kill_switch.py {rel} \"확인 내용\"")
    return True


def guard_buy(account_label: str = "", account=None):
    """[하위호환] 걸려 있으면 프로세스를 정상 종료(exit 0)한다. 트레이더는 buy_blocked 를 쓴다.

    exit 0 인 이유: 이것은 '실패'가 아니라 **의도된 정지**다. exit 1 로 끝내면
    bat 재시도 루프가 5분 뒤 또 시도하고, 작업 스케줄러도 실패로 기록해
    '고장'과 '의도된 정지'가 로그에서 구분되지 않는다.
    """
    if buy_blocked(account_label, account):
        sys.exit(0)


def _cli():
    argv = sys.argv[1:]
    cmd = (argv[0] if argv else "status").lower()
    if cmd == "status":
        st, err = _read()
        if err:
            print(f"[kill_switch] 상태 파일 읽기 실패: {err} (매매는 진행됨 — fail-open)")
            return 2
        acc = _accounts(st)
        on = [k for k in ACCOUNTS if acc.get(k, {}).get("engaged")]
        if not on:
            print("[kill_switch] 정상 — 모든 계좌 신규매수 허용")
        else:
            print("[kill_switch] 🚨 신규매수 정지 중")
        for k, lbl in ACCOUNTS.items():
            e = acc.get(k)
            if not e:
                continue
            if e.get("engaged"):
                print(f"  [{lbl}] 정지 — {e.get('reason_text')} ({e.get('engaged_at')})\n      {e.get('detail', '')}")
            elif e.get("released_at"):
                print(f"  [{lbl}] 허용 — 마지막 해제 {e['released_at']}  메모: {e.get('release_note', '')}")
        return 1 if on else 0
    if cmd == "engage":
        reason = argv[1] if len(argv) > 1 else "manual"
        detail = argv[2] if len(argv) > 2 else "수동 정지"
        account = argv[3] if len(argv) > 3 and argv[3] in ACCOUNTS else "all"
        engage(reason, detail, account=account)
        return 0
    if cmd == "release":
        rest = argv[1:]
        account = rest.pop(0) if rest and rest[0] in ACCOUNTS else None
        release(rest[0] if rest else "", account=account)
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(_cli())
