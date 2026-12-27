"""
dart_detail.py — 공시 규모·방식별 주가 반응 (2단계) [§163]

  python dart_detail.py            # 상세 받기(이어서) → 분석
  python dart_detail.py fetch      # 상세만 받기
  python dart_detail.py analyze    # 받은 것으로 분석만 (dart_event_study.py 를 먼저 돌려 events.csv.gz 가 있어야 함)

1단계(dart_event_study)에서 반응이 뚜렷하고 건수가 많은 '자금조달·자사주' 공시만 골라,
DART 주요사항보고서 구조화 API 로 금액·주식 수·방식을 받아 '규모(시가총액 대비)'와 '방식'에 따라 반응이 어떻게 다른지 본다.

  유형              API                     규모                                방식
  유상증자          piicDecsn               신주 수 / 증자 전 주식 수            증자방식(주주배정·제3자배정·일반공모)
  전환사채 발행     cvbdIsDecsn             권면총액 / 시가총액                  발행방법(사모·공모)
  신주인수권부사채  bdwtIsDecsn             권면총액 / 시가총액                  발행방법
  자사주 취득       tsstkAqDecsn            취득예정금액 / 시가총액              취득방법·목적
  자사주 신탁계약   tsstkAqTrctrCnsDecsn    계약금액 / 시가총액                  목적
받기: 해당 공시를 낸 회사(corp_code)마다 API 한 번(2018-01-01~오늘) → db/dart_detail/<API>.csv (응답 열 그대로, rcept_no 중복 제거).
      진행은 db/dart_detail/_state.json. DART 하루 한도(status 020)면 멈추고 다음에 이어 받는다.
분석: events.csv.gz(1단계 공시별 수익률)와 rcept_no 로 잇고(없으면 회사+접수일) → db/dart_study/detail_<유형>.csv, report2.md.
      응답 열 이름은 후보 목록에서 찾는다 — 못 찾으면 report2.md 에 실제 열 목록을 남겨 맞출 수 있게 한다.
"""
import glob
import json
import os
import sys
import time
from datetime import date

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
DETAIL_DIR = os.path.join(HERE, "db", "dart_detail")
STUDY_DIR = os.path.join(HERE, "db", "dart_study")
DART_BASE = "https://opendart.fss.or.kr/api"
GAP = 0.12
BGN = "20180101"

# 유형(1단계 category) → API, 규모 계산, 나눠 볼 기준들
_FDPP = {"fdpp_fclt": "시설자금", "fdpp_bsninh": "영업양수", "fdpp_op": "운영자금", "fdpp_dtrp": "채무상환",
         "fdpp_ocsa": "타법인증권 취득", "fdpp_etc": "기타"}


def _m_piic(x):
    x = str(x).replace(" ", "")
    if "제3자" in x:
        return "제3자배정"
    if "주주" in x:
        return "주주배정(실권주 공모 포함)"
    if "공모" in x:
        return "일반공모"
    return x or "(빈칸)"


def _m_aq(x):
    x = str(x).replace(" ", "")
    if "장외" in x:
        return "장외 직접취득(특정인)"
    if "공개매수" in x:
        return "공개매수"
    if "신탁" in x:
        return "신탁"
    if "장내" in x or "시장" in x:
        return "장내 매수"
    return "기타"


def _m_pp(x):
    x = str(x).replace(" ", "")
    return "소각 목적 포함" if "소각" in x else ("(빈칸)" if not x else "주가안정·주주가치 등")


SPECS = {
    "유상증자": {"api": "piicDecsn", "cats": ["유상증자"],
             "num": ["nstk_ostk_cnt"], "den": ["bfic_tisstk_ostk"], "den_is_mcap": False,
             "groups": [("방식", "ic_mthn", _m_piic), ("자금 용도(가장 큰 것)", "fdpp", None)], "size_label": "신주/기존주식(%)"},
    "전환사채 발행": {"api": "cvbdIsDecsn", "cats": ["전환사채 발행"],
                "num": ["bd_fta"], "den": [], "den_is_mcap": True,
                "groups": [("발행방법", "bdis_mthn", None), ("자금 용도(가장 큰 것)", "fdpp", None), ("리픽싱 하한", "refix", None)],
                "size_label": "권면총액/시총(%)"},
    "신주인수권부사채 발행": {"api": "bdwtIsDecsn", "cats": ["신주인수권부사채 발행"],
                    "num": ["bd_fta"], "den": [], "den_is_mcap": True,
                    "groups": [("발행방법", "bdis_mthn", None), ("자금 용도(가장 큰 것)", "fdpp", None)], "size_label": "권면총액/시총(%)"},
    "자사주 취득": {"api": "tsstkAqDecsn", "cats": ["자사주 취득"],
               "num": ["aqpln_prc_ostk", "aqpln_prc"], "den": [], "den_is_mcap": True,
               "groups": [("취득방법", "aq_mth", _m_aq), ("목적", "aq_pp", _m_pp)], "size_label": "취득예정금액/시총(%)"},
    "자사주 신탁계약": {"api": "tsstkAqTrctrCnsDecsn", "cats": ["자사주 취득"],
                 "num": ["ctr_prc"], "den": [], "den_is_mcap": True,
                 "groups": [("목적", "ctr_pp", _m_pp)], "size_label": "계약금액/시총(%)"},
}
JOIN_DAYS = 5      # 회사가 같고 접수일이 ±5일 안이면 같은 건으로 본다(거래소 공시 → 다음 날 주요사항보고서 등)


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


def fetch_corp(get, key, api, corp_code, end, sleep=time.sleep):
    params = {"crtfc_key": key, "corp_code": corp_code, "bgn_de": BGN, "end_de": end}
    for attempt in range(3):
        sleep(GAP)
        try:
            j = get(f"{DART_BASE}/{api}.json", params=params, timeout=20).json()
            break
        except Exception as e:
            if attempt == 2:
                raise RuntimeError(f"{api} {corp_code}: {e}")
            sleep(2 * (attempt + 1))
    st = str(j.get("status", ""))
    if st == "013":
        return []
    if st == "020":
        raise QuotaExceeded(j.get("message", "요청 제한 초과"))
    if st != "000":
        raise RuntimeError(f"{api} {corp_code}: status={st} {j.get('message')}")
    return j.get("list") or []


def _csv(api):
    return os.path.join(DETAIL_DIR, f"{api}.csv")


def save_detail(api, rows):
    if not rows:
        return
    new = pd.DataFrame(rows).astype(str)
    p = _csv(api)
    if os.path.exists(p):
        old = pd.read_csv(p, dtype=str, encoding="utf-8-sig").fillna("")
        new = pd.concat([old, new], ignore_index=True)
    new = new.drop_duplicates("rcept_no", keep="last") if "rcept_no" in new else new
    os.makedirs(DETAIL_DIR, exist_ok=True)
    new.to_csv(p + ".tmp", index=False, encoding="utf-8-sig")
    os.replace(p + ".tmp", p)


def load_state():
    try:
        with open(os.path.join(DETAIL_DIR, "_state.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(st):
    os.makedirs(DETAIL_DIR, exist_ok=True)
    p = os.path.join(DETAIL_DIR, "_state.json")
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        json.dump(st, f)
    os.replace(p + ".tmp", p)


def targets(ev):
    """→ {api: [corp_code…]} — 해당 유형 공시를 낸 회사들."""
    out = {}
    for sp in SPECS.values():
        cc = ev.loc[ev["category"].isin(sp["cats"]), "corp_code"].dropna().astype(str)
        out.setdefault(sp["api"], set()).update(c.zfill(8) for c in cc if c and c != "nan")
    return {k: sorted(v) for k, v in out.items()}


def run_fetch(ev, get=None, key=None, today=None, sleep=time.sleep, log=print):
    if get is None:
        import requests
        get = requests.get
    key = key or _key()
    end = (today or date.today()).strftime("%Y%m%d")
    st = load_state()
    for api, corps in targets(ev).items():
        done = set(st.get(api, []))
        todo = [c for c in corps if c not in done]
        log(f"[detail] {api}: 회사 {len(corps)}곳 중 남은 {len(todo)}곳")
        buf = []
        for i, c in enumerate(todo, 1):
            try:
                buf += fetch_corp(get, key, api, c, end, sleep=sleep)
            except QuotaExceeded as ex:
                save_detail(api, buf)
                st[api] = sorted(done)
                save_state(st)
                log(f"[detail] 하루 한도 도달({ex}) — 다음 실행 때 이어 받음")
                return "quota"
            except Exception as ex:
                log(f"  {ex}")
                continue
            done.add(c)
            if i % 100 == 0:
                save_detail(api, buf)
                buf = []
                st[api] = sorted(done)
                save_state(st)
        save_detail(api, buf)
        st[api] = sorted(done)
        save_state(st)
    log("[detail] 받기 완료")
    return "done"


# ───────────────────────── 분석 ─────────────────────────
def _num(s):
    return pd.to_numeric(s.astype(str).str.replace(",", "").str.strip().replace({"-": "", "": None}), errors="coerce")


def _pick(df, cands):
    for c in cands:
        if c in df.columns:
            return c
    return None


def build_corr_map(disc):
    """정정 공시 접수번호 → 그 정정이 고친 원공시 접수번호.
    DART 주요사항보고서 API 는 정정이 있으면 **마지막 정정본의 접수번호**로 돌려준다(원공시는 events 에 있고 정정은 뺐다)
    → 같은 회사·같은 정규화 제목에서 바로 앞의 원공시로 잇는다. (§165: 이것 없이 유상증자 2,918건 중 1,246건만 이어짐)"""
    import dart_event_study as DS
    if disc is None or disc.empty:
        return {}
    nm = disc["report_nm"].map(DS.normalize)
    d = disc.assign(norm=[x[0] for x in nm], corr=[x[1] for x in nm])[["corp_code", "norm", "rcept_no", "corr"]]
    d = d.sort_values(["corp_code", "norm", "rcept_no"])
    d["orig"] = d["rcept_no"].where(~d["corr"])
    d["orig"] = d.groupby(["corp_code", "norm"])["orig"].ffill()
    m = d[d["corr"] & d["orig"].notna()]
    return dict(zip(m["rcept_no"].astype(str), m["orig"].astype(str)))


def join_detail(ev, det, corr_map=None):
    """events ↔ 상세: ① rcept_no 같음 ② 회사 같고 접수일 ±JOIN_DAYS 일 안에서 가장 가까운 것.
    ②가 필요한 이유(§165): 같은 유상증자를 거래소 공시(접수번호 8·9로 시작)와 금감원 주요사항보고서(0)로 따로 내고,
    주요사항보고서는 '다음 날까지' 내면 돼 날짜가 하루 이틀 어긋난다 — 1차엔 4,581건 중 1,169건만 이어졌다."""
    det = det.copy()
    det["rcept_no"] = det["rcept_no"].astype(str)
    if corr_map:
        det["rcept_no"] = det["rcept_no"].map(lambda r: corr_map.get(r, r))
        det = det.drop_duplicates("rcept_no", keep="last")
    a = ev.merge(det, on="rcept_no", how="inner", suffixes=("", "_d"))
    rest = ev[~ev["rcept_no"].isin(a["rcept_no"])]
    if len(rest) and "corp_code" in det:
        d2 = det.drop(columns=["rcept_no"]).assign(_cc=det["corp_code"].astype(str).str.zfill(8),
                                                   _dt=pd.to_datetime(det["rcept_no"].str[:8], format="%Y%m%d", errors="coerce"))
        d2 = d2.drop(columns=[c for c in ("corp_code",) if c in d2])
        r2 = rest.assign(_cc=rest["corp_code"].astype(str).str.zfill(8),
                         _de=pd.to_datetime(rest["date"].astype(str), format="%Y%m%d", errors="coerce"),
                         _k=rest["rcept_no"])
        b = r2.merge(d2, on="_cc", how="inner", suffixes=("", "_d"))
        if len(b):
            b["_gap"] = (b["_dt"] - b["_de"]).dt.days.abs()
            b = b[b["_gap"] <= JOIN_DAYS].sort_values(["_k", "_gap"]).drop_duplicates("_k")
            a = pd.concat([a, b.drop(columns=["_cc", "_dt", "_de", "_k", "_gap"])], ignore_index=True)
    return a


def _group_series(j, col, fn):
    """나눠 볼 기준 → 문자열 Series (없으면 None)."""
    if col == "fdpp":
        cols = [c for c in _FDPP if c in j]
        if not cols:
            return None
        v = pd.concat([_num(j[c]).fillna(0) for c in cols], axis=1)
        v.columns = cols
        lab = v.idxmax(axis=1).map(_FDPP)
        return lab.where(v.max(axis=1) > 0, "(빈칸)")
    if col == "refix":
        if "act_mktprcfl_cvprc_lwtrsprc" not in j or "cv_prc" not in j:
            return None
        r = _num(j["act_mktprcfl_cvprc_lwtrsprc"]) / _num(j["cv_prc"])
        return pd.cut(r, [0, 0.705, 0.805, 0.995, 10], labels=["70% 까지", "~80%", "~99%", "리픽싱 없음(100%)"]).astype(str).replace("nan", "(빈칸)")
    if col not in j:
        return None
    s = j[col].astype(str)
    return s.map(fn) if fn else s.str.replace(r"\s+", "", regex=True).replace("", "(빈칸)")


def analyze_one(name, sp, ev, mcap, corr_map=None):
    import dart_event_study as DS
    p = _csv(sp["api"])
    if not os.path.exists(p):
        return None, f"{name}: 상세 파일 없음"
    det = pd.read_csv(p, dtype=str, encoding="utf-8-sig").fillna("")
    sub = ev[ev["category"].isin(sp["cats"])]
    j = join_detail(sub, det, corr_map)
    if j.empty:
        return None, f"{name}: 이어진 공시 0건"
    num_c = _pick(j, sp["num"])
    if num_c is None:
        return None, f"{name}: 규모 열을 못 찾음 — 실제 열: {', '.join(det.columns[:60])}"
    if sp["den_is_mcap"]:
        j = j.merge(mcap, on=["code", "base_date"], how="left")
        den = _num(j["market_cap"])
    else:
        den_c = _pick(j, sp["den"])
        den = _num(j[den_c]) if den_c else pd.Series(np.nan, index=j.index)
    num = _num(j[num_c])
    j["size_pct"] = (num / den * 100).where((den > 0) & (num > 0))
    out = []
    ok = j["size_pct"].notna()
    if ok.sum() >= 50:
        q = pd.qcut(j.loc[ok, "size_pct"], 5, duplicates="drop")
        for b, g in j[ok].groupby(q, observed=True):
            out.append({"구분": f"규모 {b.left:.2f}~{b.right:.2f}%", **DS._summ(g).to_dict()})
    used = []
    for label, col, fn in sp.get("groups", []):
        gs = _group_series(j, col, fn)
        if gs is None:
            continue
        used.append(label)
        for k, g in j.groupby(gs):
            if len(g) >= 20:
                out.append({"구분": f"{label}: {k}", **DS._summ(g).to_dict()})
    out.append({"구분": "전체(이어진 것)", **DS._summ(j).to_dict()})
    tab = pd.DataFrame(out)
    note = f"{name}: 공시 {len(sub):,}건 중 상세 이어짐 {len(j):,}건 · 규모 열 {num_c} · 나눈 기준 {', '.join(used) or '-'} · 규모 계산됨 {int(ok.sum()):,}건"
    return tab, note


def run_analyze(ev=None, mcap=None, corr_map=None, log=print):
    if ev is None:
        ev = pd.read_csv(os.path.join(STUDY_DIR, "events.csv.gz"), dtype={"code": str, "date": str, "base_date": str,
                                                                          "rcept_no": str, "corp_code": str})
    if "corp_code" not in ev:
        raise RuntimeError("events.csv.gz 에 corp_code 가 없음 — dart_event_study.py 를 먼저 다시 돌리세요(§163)")
    if mcap is None:
        from strategies.daily_loader import load_macro_daily
        px = load_macro_daily()[["code", "date", "market_cap"]]
        mcap = px.assign(code=px["code"].astype(str).str.zfill(6), base_date=px["date"].astype(str))[["code", "base_date", "market_cap"]]
    if corr_map is None:
        import dart_event_study as DS
        corr_map = build_corr_map(DS.load_disclosures())
    cols = ["구분", "n", "ex_gap_mean", "ex_d5_mean", "ex_buy15_mean", "ex_buy15_med", "win_buy15",
            "buy15_1st_half", "buy15_2nd_half", "t_buy15"]
    lines = ["# 공시 규모·방식별 주가 반응 (2단계, 시장 대비 %)", "",
             "buy15 = 다음 날 시가 매수 → 15거래일째 종가. 평균은 오른쪽 치우침이 있어 **중앙값·승률**을 함께 볼 것.",
             "주의: 정정이 있으면 금액·방식은 마지막 정정본 값이다(원공시 시점보다 나중 정보가 조금 섞임).", ""]
    os.makedirs(STUDY_DIR, exist_ok=True)
    for name, sp in SPECS.items():
        tab, note = analyze_one(name, sp, ev, mcap, corr_map)
        log(note)
        lines += [f"## {name}", "", note, ""]
        if tab is None:
            continue
        tab.to_csv(os.path.join(STUDY_DIR, f"detail_{name.replace(' ', '_')}.csv"), index=False, encoding="utf-8-sig")
        lines += ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
        for _, r in tab.iterrows():
            lines.append("| " + " | ".join("" if pd.isna(r.get(c)) else (f"{int(r[c]):,}" if c == "n" else str(r.get(c))) for c in cols) + " |")
        lines.append("")
    md = "\n".join(lines)
    with open(os.path.join(STUDY_DIR, "report2.md"), "w", encoding="utf-8") as f:
        f.write(md)
    log(md)
    return md


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv else "all"
    try:
        if cmd in ("fetch", "all"):
            import dart_event_study as DS
            ev = DS.build_events(DS.load_disclosures())
            r = run_fetch(ev)
            if r == "quota" or cmd == "fetch":
                return 0
        if cmd in ("analyze", "all"):
            if "--force" not in argv:
                try:
                    import market_calendar as MC
                    if MC.heavy_start_blocked():
                        print(f"[skip] 무거운 작업 시간 제한 — {MC.heavy_hours_text()} (강행: --force)")
                        return 0
                except Exception:
                    pass
            run_analyze()
        return 0
    except Exception as e:
        print(f"[ERROR] {type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
