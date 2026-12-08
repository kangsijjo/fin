# -*- coding: utf-8 -*-
"""
unify_market.py — 코스닥·코스피를 '국내 전체' 하나의 일봉 유니버스로 합친다(백업 → 합치기 → 재학습 → 재현 → 되돌리기). (2026-12-07)

왜
  지금까지 매매 유니버스는 코스닥(macro_data/daily)뿐이었고 코스피는 비교용으로 macro_data/daily_kospi 에 따로 있었다.
  사용자 결정(12-07): 코스닥·코스피를 구분하지 않고 하나로 학습·매매한다.
  일봉을 읽는 곳(전략 엔진·라이브 신호·KIS 손절 가격·상한가 제외·대시보드 가격·강도/AI 학습 …)이 모두
  macro_data/daily 하나만 보므로, **폴더를 실제로 합치면** 코드를 곳곳에서 고치지 않아도 전부 국내 전체가 된다.
  (폴더를 둘로 두고 읽을 때 합치면 한 곳만 빠져도 '코스피 종목만 손절 가격을 못 찾는' 식의 조용한 사고가 난다.)

순서(사용자 결정: 재학습·재현으로 확인한 뒤 적용, 나쁘면 되돌림)
  1) python unify_market.py merge      코스피 빈 날짜 채움 → 백업 → daily 에 합침 → 표시 파일(_UNIFIED.json)
                                        이후 매일 수집(pykrx_collector)이 코스피도 같은 파일에 받는다.
  2) python unify_market.py retrain    강도 v2(학습표가 있는 전략 전부) → 개선 AI → 재현(국내 전체) → 텔레그램 요약
  3) 대시보드 백테스트 탭 '계좌 재현'으로 결과 확인 — 다음 18:30 신호부터 국내 전체로 매매한다.
     결과가 나쁘면: python unify_market.py rollback   (일봉·강도 v2·개선 AI·피처 캐시를 합치기 전으로)
  python unify_market.py status       지금 상태

백업(merge 때 한 번): macro_data/_unify_backup/<시각>/
  daily_kosdaq/ (합치기 전 daily 의 CSV·휴장 표시) · daily_kospi/ (옮김) · strength_v2/ · ai_model/ · strength_feat.pkl
안전
  · 파일마다 임시파일 → os.replace(원자적 쓰기). 중간에 죽어도 다시 merge 하면 이어서(이미 합친 날은 코스피 종목이 있어 건너뜀).
  · 코스피가 빈 날이 남아 있으면 합치지 않는다(--allow-missing 으로만 강행) — 날짜마다 시장 구성이 달라지면
    신고가·이동평균 같은 지표가 조용히 틀어진다.
  · 장중(08:30~15:40)엔 merge·retrain 을 거부한다(KRX 대량 조회·CPU 가 실매매·틱 수집을 방해).
"""
import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime

import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

DAILY_DIR = os.path.join(HERE, "macro_data", "daily")
KOSPI_DIR = os.path.join(HERE, "macro_data", "daily_kospi")
BACKUP_ROOT = os.path.join(HERE, "macro_data", "_unify_backup")
STRENGTH_DIR = os.path.join(HERE, "db", "strength_v2")
AI_DIR = os.path.join(HERE, "db", "ai_model")
FEAT_CACHE = os.path.join(HERE, "db", "period_bt", "strength_feat.pkl")
MARKER_NAME = "_UNIFIED.json"
RENAME = {"거래대금": "trading_value", "등락률": "change_pct"}     # 2018~ 옛 코스닥 파일의 한글 열 → 지금 이름
TRADING_HOURS = ("0830", "1540")


def marker_path(daily_dir=None):
    return os.path.join(daily_dir or DAILY_DIR, MARKER_NAME)


def read_marker(daily_dir=None):
    try:
        with open(marker_path(daily_dir), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _write_marker(info, daily_dir=None):
    p = marker_path(daily_dir)
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        json.dump(info, f, ensure_ascii=False, indent=1)
    os.replace(p + ".tmp", p)


def _dates(d):
    """폴더 → ({거래일: csv 경로}, {휴장 표시 날짜})"""
    csv, hol = {}, set()
    for p in glob.glob(os.path.join(d, "*.csv")):
        b = os.path.basename(p)[:-4]
        if b.isdigit() and len(b) == 8:
            csv[b] = p
    for p in glob.glob(os.path.join(d, "*.csv.holiday")):
        b = os.path.basename(p)[:8]
        if b.isdigit():
            hol.add(b)
    return csv, hol


def _read(p):
    df = pd.read_csv(p, encoding="utf-8-sig", dtype={"code": str})
    df["code"] = df["code"].astype(str).str.zfill(6)
    return df.rename(columns={k: v for k, v in RENAME.items() if k in df.columns and v not in df.columns})


def _merge_frames(k, p):
    """코스닥 + 코스피 → 한 표(열은 코스닥 순서 + 코스피에만 있는 열). 같은 코드가 겹치면 코스닥 쪽을 남긴다."""
    cols = list(k.columns) + [c for c in p.columns if c not in k.columns]
    out = pd.concat([k, p], ignore_index=True)[cols]
    dup = int(out.duplicated("code").sum())
    if dup:
        out = out.drop_duplicates("code", keep="first")
    return out, dup


def plan(daily_dir=None, kospi_dir=None):
    """합칠 날짜 계획 → dict(todo, done, missing_kospi, kospi_only, holiday)"""
    kd, kh = _dates(daily_dir or DAILY_DIR)
    pd_, ph = _dates(kospi_dir or KOSPI_DIR)
    todo = [d for d in sorted(kd) if d in pd_]
    missing = [d for d in sorted(kd) if d not in pd_]     # 코스피 휴장 표시만 있는 날도 포함 — 스로틀 오판일 가능성
    kospi_only = sorted(d for d in pd_ if d not in kd and d not in kh)
    return {"todo": todo, "missing_kospi": missing, "kospi_only": kospi_only,
            "n_kosdaq_days": len(kd), "n_kospi_days": len(pd_)}


def _in_trading_hours(now=None):
    now = now or datetime.now()
    hm = now.strftime("%H%M")
    return now.weekday() < 5 and TRADING_HOURS[0] <= hm < TRADING_HOURS[1]


def _notify(msg):
    try:
        import notifier
        notifier.safe_send(msg)
    except Exception:
        pass


def fill_kospi_gaps(first, last, log=print):
    """backfill_kospi_daily 로 코스피 빈 날짜만 받는다(이미 있는 날은 건너뜀)."""
    cmd = [sys.executable, "-u", os.path.join(HERE, "backfill_kospi_daily.py"), "--start", first, "--end", last,
           "--for-unify"]
    log(f"[merge] 코스피 빈 날짜 채우기: {first} ~ {last}")
    return subprocess.call(cmd, cwd=HERE)


def backup(stamp, daily_dir=None, kospi_dir=None, log=print):
    """합치기 전 상태를 통째로 남긴다 → 백업 폴더 경로."""
    daily_dir, kospi_dir = daily_dir or DAILY_DIR, kospi_dir or KOSPI_DIR
    root = os.path.join(BACKUP_ROOT, stamp)
    bk = os.path.join(root, "daily_kosdaq")
    os.makedirs(bk, exist_ok=True)
    n = 0
    for p in glob.glob(os.path.join(daily_dir, "*.csv")) + glob.glob(os.path.join(daily_dir, "*.csv.holiday")):
        shutil.copy2(p, os.path.join(bk, os.path.basename(p)))
        n += 1
    log(f"[backup] 코스닥 일봉 {n:,}개 → {bk}")
    for src, name in ((STRENGTH_DIR, "strength_v2"), (AI_DIR, "ai_model")):
        if os.path.isdir(src):
            shutil.copytree(src, os.path.join(root, name), dirs_exist_ok=True)
            log(f"[backup] {src} → {name}/")
    if os.path.exists(FEAT_CACHE):
        shutil.copy2(FEAT_CACHE, os.path.join(root, "strength_feat.pkl"))
        log("[backup] 강도 피처 캐시")
    return root


def merge(allow_missing=False, dry_run=False, fill=True, daily_dir=None, kospi_dir=None, log=print, now=None):
    """→ (ok, 요약 dict)"""
    daily_dir, kospi_dir = daily_dir or DAILY_DIR, kospi_dir or KOSPI_DIR
    mk = read_marker(daily_dir)
    if mk and mk.get("state") in ("merged", "retrained"):
        return False, {"why": f"이미 합쳐져 있음({mk.get('merged_at')}) — status 로 확인"}
    if not dry_run and _in_trading_hours(now):
        return False, {"why": "장중(평일 08:30~15:40)엔 합치지 않습니다 — 장 마감 뒤에 실행하세요"}
    kd, _ = _dates(daily_dir)
    if not kd:
        return False, {"why": f"{daily_dir} 에 일봉이 없음"}
    if fill and not dry_run and os.path.isdir(kospi_dir):
        fill_kospi_gaps(min(kd), max(kd), log=log)
    if not os.path.isdir(kospi_dir):
        return False, {"why": f"{kospi_dir} 가 없음 — 코스피 일봉이 필요합니다"}
    P = plan(daily_dir, kospi_dir)
    log(f"[merge] 코스닥 {P['n_kosdaq_days']:,}일 · 코스피 {P['n_kospi_days']:,}일 → 합칠 날 {len(P['todo']):,}일"
        f" · 코스피 빈 날 {len(P['missing_kospi'])}일 · 코스피에만 있는 날 {len(P['kospi_only'])}일")
    if P["missing_kospi"] and not allow_missing:
        return False, {"why": f"코스피 일봉이 빈 날 {len(P['missing_kospi'])}일 — 예: {', '.join(P['missing_kospi'][:8])}. "
                              "backfill_kospi_daily.py 를 다시 돌려 채운 뒤 merge(정말 빈 채로 합치려면 --allow-missing)",
                       "missing": P["missing_kospi"]}
    if dry_run:
        return True, {"dry_run": True, **{k: (len(v) if isinstance(v, list) else v) for k, v in P.items()}}

    if mk and mk.get("state") == "merging" and os.path.isdir(os.path.join(mk.get("backup") or "", "daily_kosdaq")):
        root = mk["backup"]                           # 중간에 멈춘 합치기 — 백업은 처음 것 그대로(반쯤 합친 파일을 백업하면 안 됨)
        log(f"[merge] 이어서 합치기 — 백업 {root}")
    else:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        root = backup(stamp, daily_dir, kospi_dir, log=log)
        _write_marker({"state": "merging", "started": datetime.now().strftime("%Y-%m-%d %H:%M"), "backup": root},
                      daily_dir)

    kcodes = set()
    n_rows_k = n_rows_p = n_dup = 0
    for i, d in enumerate(P["todo"]):
        kpath = os.path.join(daily_dir, f"{d}.csv")
        k = _read(kpath)
        p = _read(os.path.join(kospi_dir, f"{d}.csv"))
        kcodes |= set(p["code"])
        if set(p["code"]) and set(p["code"]) <= set(k["code"]):
            continue                                  # 이미 합친 날(중간에 멈췄다가 다시 돌린 경우)
        out, dup = _merge_frames(k, p)
        n_rows_k += len(k)
        n_rows_p += len(p)
        n_dup += dup
        tmp = kpath + ".tmp"
        out.to_csv(tmp, index=False, encoding="utf-8-sig")
        os.replace(tmp, kpath)
        if (i + 1) % 200 == 0:
            log(f"  {i + 1:,}/{len(P['todo']):,}일 합침")
    for f in ("_daily_cache.pkl", "_daily_cache.sig.json"):          # 로더 캐시 — 다음 읽기 때 국내 전체로 다시 만든다
        try:
            os.remove(os.path.join(daily_dir, f))
        except OSError:
            pass
    try:                                                               # 거래대금 순위 같은 피처가 유니버스에 따라 달라진다 → 처음부터
        os.remove(FEAT_CACHE)
    except OSError:
        pass
    shutil.move(kospi_dir, os.path.join(root, "daily_kospi"))          # 이제 아무도 읽지 않게(되돌릴 때 다시 옮김)
    with open(os.path.join(root, "kospi_codes.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(sorted(kcodes)))
    info = {"state": "merged", "merged_at": datetime.now().strftime("%Y-%m-%d %H:%M"), "backup": root,
            "days": len(P["todo"]), "rows_kosdaq": n_rows_k, "rows_kospi": n_rows_p, "dup_codes": n_dup,
            "missing_kospi": P["missing_kospi"][:50]}
    _write_marker(info, daily_dir)
    log(f"[merge] 완료 — {info['days']:,}일 · 코스닥 {n_rows_k:,}행 + 코스피 {n_rows_p:,}행"
        + (f" · 겹친 코드 {n_dup}" if n_dup else "") + f" · 백업 {root}")
    _notify(f"🇰🇷 [국내 전체 통합] 일봉 합치기 완료 — {info['days']:,}일 · 코스피 {n_rows_p:,}행 추가. "
            "다음: python unify_market.py retrain")
    return True, info


def _engines_to_retrain():
    import strength_model as SM
    have = sorted(os.path.basename(p)[:-len("_train.pkl")] for p in glob.glob(os.path.join(STRENGTH_DIR, "*_train.pkl")))
    try:
        conf = SM.configured_engines()
    except Exception:
        conf = []
    return sorted(set(have) | set(conf))


def _run(args, log_path, log=print):
    log(f"[retrain] $ python {' '.join(args)}")
    with open(log_path, "a", encoding="utf-8", errors="replace") as lf:
        lf.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} python {' '.join(args)}\n")
        lf.flush()
        return subprocess.call([sys.executable, "-u"] + args, cwd=HERE, stdout=lf, stderr=subprocess.STDOUT,
                               env=dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8"))


def retrain(log=print, now=None, skip_replay=False):
    mk = read_marker()
    if not mk or mk.get("state") not in ("merged", "retrained"):
        return False, {"why": "아직 합치지 않았습니다 — 먼저 python unify_market.py merge"}
    if _in_trading_hours(now):
        return False, {"why": "장중(평일 08:30~15:40)엔 재학습하지 않습니다 — 장 마감 뒤에 실행하세요"}
    os.makedirs(os.path.join(HERE, "logs"), exist_ok=True)
    lp = os.path.join(HERE, "logs", "unify_retrain.log")
    engs = _engines_to_retrain()
    log(f"[retrain] 강도 v2 학습 {len(engs)}개 전략(국내 전체) — 로그 {lp}")
    mk.update(state="merged", retrain_started=datetime.now().strftime("%Y-%m-%d %H:%M"))
    _write_marker(mk)
    steps = [("강도 v2", ["strength_model.py", "--train", ",".join(engs)]),
             ("개선 AI", ["ai_model.py", "--train"])]
    if not skip_replay:
        steps.append(("재현", ["universe_replay.py"]))
    res = {}
    for name, args in steps:
        t0 = datetime.now()
        rc = _run(args, lp, log=log)
        res[name] = {"rc": rc, "min": round((datetime.now() - t0).total_seconds() / 60, 1)}
        log(f"[retrain] {name}: {'완료' if rc == 0 else '실패(rc=' + str(rc) + ')'} ({res[name]['min']}분)")
    ok = all(v["rc"] == 0 for v in res.values())
    mk.update(state="retrained" if ok else "merged", retrain_finished=datetime.now().strftime("%Y-%m-%d %H:%M"),
              retrain=res, engines=engs)
    _write_marker(mk)
    _notify("🇰🇷 [국내 전체 통합] 재학습 " + ("완료" if ok else "일부 실패") + " — "
            + " / ".join(f"{k} {'✅' if v['rc'] == 0 else '⚠'} {v['min']}분" for k, v in res.items())
            + replay_summary_text()
            + "\n→ 대시보드 백테스트 탭 '계좌 재현'으로 확인. 나쁘면 python unify_market.py rollback")
    return ok, res


def replay_summary_text():
    try:
        with open(os.path.join(HERE, "results", "universe_replay_latest.json"), encoding="utf-8") as f:
            R = json.load(f)
        rows = [r for r in R.get("summary") or [] if r.get("모드", "account") == "account"]
        return "\n재현(계좌 설정): " + " · ".join(f"{r['계좌']} {r['수익률%']:+.1f}%" for r in rows)
    except Exception:
        return ""


def rollback(log=print, daily_dir=None):
    """합치기 전으로: 일봉(합친 뒤 새로 받은 날은 코스닥 종목만 남김)·코스피 폴더·강도 v2·개선 AI·피처 캐시."""
    daily_dir = daily_dir or DAILY_DIR
    mk = read_marker(daily_dir)
    if not mk or not mk.get("backup"):
        return False, {"why": "합친 기록(_UNIFIED.json)이 없습니다 — 되돌릴 것이 없음"}
    root = mk["backup"]
    bk = os.path.join(root, "daily_kosdaq")
    if not os.path.isdir(bk):
        return False, {"why": f"백업이 없습니다: {bk}"}
    try:
        kcodes = set(open(os.path.join(root, "kospi_codes.txt"), encoding="utf-8").read().split())
    except Exception:
        kcodes = set()
    kdir_bk = os.path.join(root, "daily_kospi")
    # 1) 합친 뒤 새로 받은 날: 코스피 종목은 daily_kospi 로, 코스닥 종목만 daily 에
    have_bk = {os.path.basename(p) for p in glob.glob(os.path.join(bk, "*"))}
    n_new = 0
    for p in sorted(glob.glob(os.path.join(daily_dir, "*.csv"))):
        b = os.path.basename(p)
        if b in have_bk or not b[:8].isdigit():
            continue
        df = _read(p)
        isk = df["code"].isin(kcodes)
        if isk.any() and os.path.isdir(kdir_bk):
            df[isk].to_csv(os.path.join(kdir_bk, b), index=False, encoding="utf-8-sig")
        df[~isk].to_csv(p + ".tmp", index=False, encoding="utf-8-sig")
        os.replace(p + ".tmp", p)
        n_new += 1
    # 2) 합치기 전 파일 되돌리기
    n = 0
    for p in glob.glob(os.path.join(bk, "*")):
        shutil.copy2(p, os.path.join(daily_dir, os.path.basename(p)))
        n += 1
    for f in ("_daily_cache.pkl", "_daily_cache.sig.json"):
        try:
            os.remove(os.path.join(daily_dir, f))
        except OSError:
            pass
    # 3) 코스피 폴더·모델·캐시
    if os.path.isdir(kdir_bk) and not os.path.exists(KOSPI_DIR):
        shutil.move(kdir_bk, KOSPI_DIR)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    for name, dst in (("strength_v2", STRENGTH_DIR), ("ai_model", AI_DIR)):
        src = os.path.join(root, name)
        if os.path.isdir(src):
            if os.path.isdir(dst):
                shutil.move(dst, os.path.join(root, f"{name}_unified_{stamp}"))   # 통합 뒤 학습분도 지우지 않고 남김
            shutil.copytree(src, dst)
    if os.path.exists(os.path.join(root, "strength_feat.pkl")):
        shutil.copy2(os.path.join(root, "strength_feat.pkl"), FEAT_CACHE)
    os.replace(marker_path(daily_dir), os.path.join(root, f"_UNIFIED_rolled_back_{stamp}.json"))
    log(f"[rollback] 완료 — 일봉 {n:,}개 복원 · 합친 뒤 받은 날 {n_new}일은 코스닥 종목만 남김 · 모델 복원")
    _notify(f"↩ [국내 전체 통합] 되돌림 완료 — 코스닥 전용으로 복귀(일봉 {n:,}개·강도 v2·개선 AI 복원)")
    return True, {"restored": n, "post_merge_days": n_new}


def status():
    mk = read_marker()
    kd, _ = _dates(DAILY_DIR)
    out = {"state": (mk or {}).get("state") or "코스닥 전용(아직 안 합침)", "marker": mk,
           "daily": {"days": len(kd), "first": min(kd) if kd else None, "last": max(kd) if kd else None},
           "kospi_dir": os.path.isdir(KOSPI_DIR)}
    return out


def main():
    ap = argparse.ArgumentParser(description="코스닥·코스피를 국내 전체 하나로 합치기")
    ap.add_argument("cmd", choices=("status", "merge", "retrain", "rollback"))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--allow-missing", action="store_true")
    ap.add_argument("--no-fill", action="store_true", help="코스피 빈 날짜를 받지 않고 바로 합침")
    ap.add_argument("--skip-replay", action="store_true")
    a = ap.parse_args()
    os.chdir(HERE)
    if a.cmd == "status":
        print(json.dumps(status(), ensure_ascii=False, indent=1))
        return 0
    if a.cmd == "merge":
        ok, info = merge(allow_missing=a.allow_missing, dry_run=a.dry_run, fill=not a.no_fill)
    elif a.cmd == "retrain":
        ok, info = retrain(skip_replay=a.skip_replay)
    else:
        ok, info = rollback()
    print(json.dumps(info, ensure_ascii=False, indent=1, default=str)[:3000])
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
