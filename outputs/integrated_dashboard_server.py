"""
integrated_dashboard_server.py -- v3
6 tabs: overview / cheonok / mock-account / backtest+compare / ai-model / data+logs

Run : python integrated_dashboard_server.py [port]
Open: http://localhost:5050
"""

import sys, os, re, sqlite3, json
from pathlib import Path
from datetime import datetime, timedelta

try:
    from flask import Flask, jsonify, request, session, redirect, Response
except ImportError:
    print("pip install flask"); sys.exit(1)
try:
    import pandas as pd
    import numpy as np
except ImportError:
    print("pip install pandas numpy"); sys.exit(1)

app = Flask(__name__)

# ── numpy / pandas 타입 JSON 직렬화 지원 (Flask 3.x) ──────────────────────────
try:
    from flask.json.provider import DefaultJSONProvider
    class _NpProvider(DefaultJSONProvider):
        def default(self, o):
            if isinstance(o, np.integer):  return int(o)
            if isinstance(o, np.floating): return float(o)
            if isinstance(o, np.ndarray):  return o.tolist()
            if isinstance(o, np.bool_):    return bool(o)
            return super().default(o)
    app.json_provider_class = _NpProvider
    app.json = _NpProvider(app)
except ImportError:
    # Flask < 2.2 fallback
    import json as _json
    class _NpEncoder(_json.JSONEncoder):
        def default(self, o):
            if isinstance(o, np.integer):  return int(o)
            if isinstance(o, np.floating): return float(o)
            if isinstance(o, np.ndarray):  return o.tolist()
            return super().default(o)
    app.json_encoder = _NpEncoder  # type: ignore

# ── paths ──────────────────────────────────────────────────────────────────────
def _port_from_argv(default=5050):
    """실행 인자로 포트 지정 — **숫자가 아닌 인자는 무시**한다.

    [2026-08-30] 종전엔 int(sys.argv[1]) 를 그대로 했다. 그래서 argv 가 있는
    환경(pytest 등)에서는 **import 만 해도 ValueError 로 죽었다** — 모듈이
    자기가 __main__ 이라고 가정한 것. daily_audit 의 import 부수효과와 같은 부류.
    """
    for a in sys.argv[1:]:
        if a.isdigit():
            return int(a)
    return default


PORT        = _port_from_argv()
BASE        = Path(__file__).parent
AI_DIR      = BASE.parent / "Stock_AI_Project"
DB_PATH     = AI_DIR / "data" / "stock.db"
LOG_DIR     = BASE / "logs"           # 실제 로그 위치: C:\fin\outputs\logs\
RESULTS_DIR = BASE / "results"
KIWOOM_DIR  = BASE / "db" / "kiwoom"

# ── 원격 접속 인증 (2026-08-30 신설) ─────────────────────────────────────────
# 배경: 대시보드는 host="0.0.0.0" 으로 떠 있는데 인증이 하나도 없었다. 잔고,
# 보유종목, 매매이력, 로그가 그대로 보인다. Tailscale 로 집 밖에서 보게 되면서
# 이대로 두면 안 된다.
#
# 설계 원칙
#   · 로컬(같은 PC)은 종전대로 무인증 — 대시보드 버튼과 자동화가 그대로 동작해야 한다.
#   · 비밀번호 미설정 = 원격 접속 **차단**(fail-closed). 실수로 열리는 쪽이 아니라
#     실수로 막히는 쪽으로 기운다.
#   · 비밀번호는 .env 의 DASH_PASSWORD 에서만 읽는다 — 코드에도 git 에도 값이 없다.
#   · 세션 키는 db/ 에 보관해 서버를 재시작해도 폰에서 다시 로그인하지 않게 한다.
import hmac as _hmac
import secrets as _secrets
import time as _time


def _load_dotenv(path=None):
    """.env 를 os.environ 으로 — kis_trader 와 같은 방식(추가 의존성 없음)."""
    p = path or (BASE / ".env")
    try:
        if not os.path.exists(p):
            return
        with open(p, encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                # 인라인 주석은 '공백 뒤 #' 부터만 제거 — 값 안의 '#' 보존
                for _i, _ch in enumerate(v):
                    if _ch == "#" and (_i == 0 or v[_i - 1] in " 	"):
                        v = v[:_i]
                        break
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    except Exception:
        pass


_load_dotenv()
DASH_PASSWORD = os.environ.get("DASH_PASSWORD", "").strip()
_LOCAL_ADDRS = ("127.0.0.1", "::1")
_PUBLIC_PATHS = ("/login", "/favicon.ico")
_LOGIN_FAILS = {"n": 0, "until": 0.0}


def _dash_secret_key():
    """세션 서명 키 — db/ 에 보관(gitignore 대상)해 재시작해도 로그인이 유지된다."""
    p = BASE / "db" / "dashboard_secret.txt"
    try:
        if p.exists():
            k = p.read_text(encoding="utf-8").strip()
            if len(k) >= 32:
                return k
        p.parent.mkdir(parents=True, exist_ok=True)
        k = _secrets.token_hex(32)
        p.write_text(k, encoding="utf-8")
        return k
    except Exception:
        return _secrets.token_hex(32)      # 저장 실패해도 동작(재시작 시 재로그인)


app.secret_key = _dash_secret_key()
app.permanent_session_lifetime = timedelta(days=30)
# 타 사이트발 요청에는 세션 쿠키가 실리지 않게(Lax) — CSRF 4번째 겹. JS 에서 쿠키 접근 금지.
app.config.update(SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_HTTPONLY=True)


def _via_proxy(req):
    """프록시를 거쳐 왔는가 — remote_addr 을 믿을 수 없다는 신호.

    Cloudflare Tunnel/ngrok 류는 PC 안에서 127.0.0.1 로 프록시한다. 그러면
    remote_addr 이 **로컬로 찍혀** '로컬만 허용' 가드가 통째로 무력화된다.
    Tailscale 은 100.x.x.x 로 그대로 오므로 해당 없음. 앞으로 터널을 붙이더라도
    이 가드가 조용히 뚫리지 않도록 헤더 존재만으로 원격 취급한다.
    """
    return any(req.headers.get(h) for h in
               ("X-Forwarded-For", "X-Real-IP", "Forwarded", "CF-Connecting-IP"))


def _is_local(req):
    return (req.remote_addr in _LOCAL_ADDRS) and not _via_proxy(req)


# [§146 2026-12-21] 폰(Tailscale)에서 조작 허용 — 사용자 선택: 추가 비밀번호 없이, 로그인한 Tailscale 기기면 PC 와 똑같이.
#   종전: 원격은 '보기만'(설정 저장·버튼 실행·본계좌 조작은 같은 PC 에서만).
#   허용 조건(전부): ① Tailscale 주소(100.64.0.0/10 · fd7a:115c:a1e0::/48 — 내 tailnet 기기만 오는 대역)
#   ② 대시보드 비밀번호로 로그인한 세션 ③ 프록시 헤더 없음(터널의 '가짜 주소' 차단) ④ CSRF 겹(커스텀 헤더 등)은 그대로.
#   끄려면 .env 에 DASH_REMOTE_ACT=0. 폰에서 본계좌 돈이 움직이는 작업을 하면 텔레그램으로 알린다(내가 한 게 맞는지 확인용).
import ipaddress as _ipaddress
_TAILNET_NETS = (_ipaddress.ip_network("100.64.0.0/10"), _ipaddress.ip_network("fd7a:115c:a1e0::/48"))


def _is_tailnet(addr):
    try:
        ip = _ipaddress.ip_address(str(addr or "").split("%")[0])
    except ValueError:
        return False
    return any(ip.version == n.version and ip in n for n in _TAILNET_NETS)


def _remote_act_on():
    return os.environ.get("DASH_REMOTE_ACT", "1").strip() != "0"


def _pw_tag():
    """지금 비밀번호의 짧은 지문(세션에 저장) — .env 의 DASH_PASSWORD 를 바꾸면 옛 로그인은 조작 불가(보기는 그대로)."""
    import hashlib
    return hashlib.sha256(("dash:" + DASH_PASSWORD).encode("utf-8")).hexdigest()[:16]


def _can_act(req):
    """조작(설정 저장·버튼 실행·본계좌) 허용 — 같은 PC, 또는 로그인한 Tailscale 기기(§146).
    로그인 때의 비밀번호 지문이 지금 비밀번호와 같아야 한다(비밀번호를 바꾸면 기존 폰 로그인으로는 조작 못 함)."""
    if _is_local(req):
        return True
    return (_remote_act_on() and bool(DASH_PASSWORD) and not _via_proxy(req)
            and _is_tailnet(req.remote_addr) and session.get("ok") is True and session.get("pwh") == _pw_tag())


def _remote_notice(req, what):
    """§146 폰에서 본계좌 작업을 했을 때 텔레그램 한 줄(같은 PC 면 안 보냄). 실패해도 작업은 그대로."""
    if _is_local(req):
        return
    try:
        import notifier
        notifier.safe_send(f"📱 폰(원격 {req.remote_addr})에서 본계좌 작업: {what} — 직접 하신 게 아니면 .env 의 DASH_PASSWORD 를 바꾸고 대시보드를 재시작하세요")
    except Exception:
        pass


# 상태를 바꾸는 POST 가 '대시보드 페이지 자신'에서 왔는지 확인한다.
_ACTION_HEADER = "X-Dashboard-Action"


def _same_origin_action(req):
    """CSRF 방어 — 세 겹이고 각각 단독으로도 충분하다.

    배경(2026-09-04, 외부 평가에서 지적 → 재현 확인): /api/run 은 remote_addr 이
    127.0.0.1 이면 통과했다. 그런데 사용자가 악성 페이지를 열어두면 그 페이지의 JS 가
      fetch("http://127.0.0.1:5050/api/run/kiwoom_buy", {method:"POST", mode:"no-cors"})
    를 보낼 수 있고, 브라우저 입장에서 이건 **내 PC 에서 나가는 요청**이라 remote_addr 이
    127.0.0.1 로 찍힌다. 가드를 통과해 kiwoom_trader.py buy 가 실행된다. 응답은 못 읽지만
    주문은 이미 나갔다. 같은 날 붙인 인증 계층도 로컬은 면제라 소용이 없다.
    (Flask 테스트 클라이언트 재현: 타 출처 POST → 400 '알 수 없는 작업' = 실행기 도달)

    ① 커스텀 헤더 필수 — 타 출처는 이 헤더를 붙일 수 없다. no-cors 모드와 HTML form 은
       커스텀 헤더 자체가 불가능하고, 일반 fetch 는 preflight 를 거치는데 우리는 CORS 를
       허용하지 않으므로 브라우저가 막는다. **값은 비밀이 아니어도 된다** — 방어의 핵심은
       값이 아니라 '커스텀 헤더가 존재한다'는 사실이다(시크릿 토큰은 관리 부담만 늘린다).
    ② Origin 이 있으면 우리 호스트와 같아야 한다.
    ③ Sec-Fetch-Site 가 있으면 same-origin 이어야 한다.
    """
    if req.headers.get(_ACTION_HEADER) != "1":
        return False
    origin = req.headers.get("Origin")
    if origin:
        from urllib.parse import urlparse
        if urlparse(origin).netloc != req.host:
            return False
    sfs = req.headers.get("Sec-Fetch-Site")
    if sfs and sfs not in ("same-origin", "none"):
        return False
    return True


def _page(title, body, code=200):
    html = ("<!doctype html><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>{title}</title>"
            "<style>body{font-family:system-ui,-apple-system,'Malgun Gothic',sans-serif;"
            "background:#0f1115;color:#e6e6e6;display:flex;min-height:100vh;margin:0;"
            "align-items:center;justify-content:center}"
            ".c{max-width:22rem;width:90%;text-align:center}"
            "h1{font-size:1.1rem;margin:0 0 .8rem}p{color:#9aa0a6;font-size:.85rem;line-height:1.6}"
            "input{width:100%;padding:.7rem;margin:.6rem 0;border-radius:.4rem;border:1px solid #333;"
            "background:#191c22;color:#e6e6e6;font-size:1rem;box-sizing:border-box}"
            "button{width:100%;padding:.7rem;border:0;border-radius:.4rem;background:#2b6cb0;"
            "color:#fff;font-size:1rem;cursor:pointer}"
            ".e{color:#ff6b6b;font-size:.85rem;min-height:1.2rem}</style>"
            f"<div class=c>{body}</div>")
    return Response(html, code, mimetype="text/html; charset=utf-8")


@app.before_request
def _require_auth():
    if _is_local(request):
        return None                                   # 같은 PC — 종전과 동일
    if request.path in _PUBLIC_PATHS:
        return None
    if not DASH_PASSWORD:
        return _page("설정 필요",
                     "<h1>원격 접속이 설정되지 않았습니다</h1>"
                     f"<p>{BASE / '.env'} 에 <b>DASH_PASSWORD=원하는비밀번호</b> 를 "
                     "추가하고 대시보드를 재시작하세요.</p>", 403)
    if session.get("ok") is True:
        return None
    return redirect("/login")


@app.route("/login", methods=["GET", "POST"])
def dash_login():
    if _is_local(request):
        return redirect("/")
    if not DASH_PASSWORD:
        return _page("설정 필요", "<h1>원격 접속이 설정되지 않았습니다</h1>", 403)

    err = ""
    now = _time.time()
    if now < _LOGIN_FAILS["until"]:
        wait = int(_LOGIN_FAILS["until"] - now)
        return _page("잠김", f"<h1>잠시 잠겼습니다</h1><p>{wait}초 후 다시 시도하세요.</p>", 429)

    if request.method == "POST":
        # compare_digest — 맞는 글자 수에 따라 응답시간이 달라지지 않게 한다
        if _hmac.compare_digest(request.form.get("pw") or "", DASH_PASSWORD):
            session["ok"] = True
            session["pwh"] = _pw_tag()          # [§146] 비밀번호를 바꾸면 폰의 '조작' 권한이 끊기게
            session.permanent = True
            _LOGIN_FAILS["n"] = 0
            return redirect("/")
        _LOGIN_FAILS["n"] += 1
        if _LOGIN_FAILS["n"] >= 10:                   # 무차별 대입 완화
            _LOGIN_FAILS["until"] = now + 300
            _LOGIN_FAILS["n"] = 0
        _time.sleep(0.5)
        err = "비밀번호가 맞지 않습니다."

    return _page("천억이", "<h1>천억이 대시보드</h1>"
                 f"<div class=e>{err}</div>"
                 "<form method=post><input type=password name=pw placeholder='비밀번호' "
                 "autofocus autocomplete='current-password'>"
                 "<button type=submit>들어가기</button></form>")


KIS_DIR     = BASE / "db" / "kis"
MACRO_DAILY = BASE / "macro_data" / "daily"

PAPER_CSV       = BASE / "paper_signals.csv"
KIS_SIGNALS_CSV = BASE / "kis_paper_signals.csv"


def _sig_view_csv():
    """[§157] 화면의 '활성 신호·오늘 신호'가 볼 파일 — 키움 모의(안C)를 끝냈으면 본계좌 신호(db/kiwoom_real/signals.csv)."""
    try:
        import retired as _RT
        if _RT.is_retired("kiwoom"):
            return BASE / "db" / "kiwoom_real" / "signals.csv"
    except Exception:
        pass
    return PAPER_CSV
STRENGTH_LOG_CSV = BASE / "db" / "signal_strength_log.csv"
CUT_MONITOR_CSV  = BASE / "db" / "strength_cut_monitor.csv"   # 전략별임계 모니터(Phase 1)
INTRADAY_CACHE  = BASE / "db" / "kiwoom" / "intraday_cache.json"
HISTORY_CSV = BASE / "trades_history_v3.csv"
MODEL_JSON  = BASE / "ai_data" / "meta_model_v4.json"
FEAT_CSV    = BASE / "ai_data" / "meta_model_v4.features.csv"

import glob as _glob

def _latest_log(pattern: str) -> Path:
    """logs/ 디렉토리에서 날짜별 로그 중 가장 최신 파일 반환."""
    files = sorted(_glob.glob(str(LOG_DIR / pattern)))
    return Path(files[-1]) if files else LOG_DIR / f"_missing_{pattern.replace('*','X')}"
PER_SLOT    = 3_000_000

_META_COLS = {"date","code","strategy","entry_date","exit_date","net_pct","gross_pct"}


# ── helpers ────────────────────────────────────────────────────────────────────
def safe_db(query, params=()):
    if not DB_PATH.exists():
        return []
    try:
        conn = sqlite3.connect(DB_PATH.as_uri()+"?mode=ro", uri=True, timeout=3)
        rows = conn.execute(query, params).fetchall()
        conn.close()
        return rows
    except Exception:
        return []


def _log_encoding(path, sample=65536):
    """로그 파일의 인코딩을 '파일 선두'에서 판정한다.

    [2026-07-21 한글깨짐 수정] 종전엔 tail 로 잘라낸 바이트 조각에 대고 utf-8→cp949
    순으로 시도했는데, 조각의 시작이 문자 중간이면 **양쪽 다 실패**해 최후 폴백인
    `utf-8 errors=replace` 가 파일 전체를 물음표로 만들었다(실측: collect 45KB 로그가
    한글 22자 / 깨짐문자 4,502개). 파일 선두는 항상 문자 경계이므로 여기서 판정하면
    조각 경계와 무관하게 정확하다. 판정 후엔 조각을 그 인코딩으로 replace 디코드 —
    깨지는 건 경계의 한두 글자뿐이다.
    """
    try:
        with open(path, "rb") as f:
            head = f.read(sample)
    except Exception:
        return "utf-8"
    if not head:
        return "utf-8"
    for cut in (0, 1, 2, 3):        # 샘플 끝에서 잘린 멀티바이트 문자 무시
        try:
            head[:len(head) - cut].decode("utf-8")
            return "utf-8"
        except UnicodeDecodeError:
            continue
    return "cp949"                  # utf-8 로 성립 불가 → 레거시 cp949 로그


def _decode_log(raw: bytes, path) -> str:
    """tail 바이트 조각 → 문자열 (파일 선두 기준 인코딩으로 안전 디코드)."""
    return raw.decode(_log_encoding(path), errors="replace")


def tail_log(path, n=60):
    """로그 파일 마지막 n줄을 문자열로 반환 (JS textContent 호환)."""
    if not Path(path).exists():
        return ""
    try:
        raw = Path(path).read_bytes()[-20000:]
        return "\n".join(_decode_log(raw, path).strip().splitlines()[-n:])
    except Exception:
        return ""


def calc_mdd(values):
    """Max drawdown (%) from equity value list. Returns negative float."""
    if len(values) < 2:
        return 0.0
    peak = values[0]; mdd = 0.0
    for v in values:
        peak = max(peak, v)
        mdd = min(mdd, (v - peak) / peak * 100)
    return round(mdd, 2)


def calc_sharpe(net_pcts):
    """Trade-level Sharpe (mean/std). Returns 0 if insufficient data."""
    if len(net_pcts) < 5:
        return 0.0
    arr = np.array(net_pcts, dtype=float)
    std = arr.std()
    return round(float(arr.mean() / std), 3) if std > 0 else 0.0


def _norm_sent(v):
    if v is None: return "neutral"
    try:
        s = float(v)
        return "positive" if s > 0.2 else ("negative" if s < -0.2 else "neutral")
    except (ValueError, TypeError):
        s = str(v).lower()
        return "positive" if "pos" in s else ("negative" if "neg" in s else "neutral")


def _latest_price(code):
    """Look up today's close from macro_data/daily CSV."""
    today = datetime.today()
    for delta in range(5):
        d = (today - timedelta(days=delta)).strftime("%Y%m%d")
        p = MACRO_DAILY / f"{d}.csv"
        if not p.exists():
            continue
        try:
            df = pd.read_csv(p, dtype={"code": str})
            df["code"] = df["code"].str.zfill(6)
            row = df[df["code"] == str(code).zfill(6)]
            if len(row):
                return float(row["close"].iloc[0]), d
        except Exception:
            pass
    return None, None


# ── 1. data freshness ──────────────────────────────────────────────────────────
def get_freshness():
    issues = []
    # (테이블, 쿼리, 최대허용일) — 주기에 맞춘 임계. 일일수집=5~6, 뉴스=7, 신용잔고=주1회라 10.
    checks = [
        ("korea_stocks",     "SELECT MAX(date) FROM korea_stocks", 5),
        ("supply_demand",    "SELECT MAX(date) FROM supply_demand", 5),
        ("usa_stocks",       "SELECT MAX(date) FROM usa_stocks", 6),
        ("macro_indicators", "SELECT MAX(date) FROM macro_indicators", 6),
        ("credit_balance",   "SELECT MAX(date) FROM credit_balance", 10),   # 주1회(토) kiwoom_weekly — 한 주 누락 시만 경고
        ("news",             "SELECT MAX(pubDate) FROM news", 6),
        # [2026-10-26 §77] 워치독은 보는데 대시보드 버튼 깜빡임엔 없던 3개(달력일 기준 — 주말 포함 여유)
        ("korea_indicators", "SELECT MAX(date) FROM korea_indicators", 5),
        ("program_trading",  "SELECT MAX(date) FROM program_trading", 5),
        ("foreign_ratio",    "SELECT MAX(date) FROM foreign_ratio", 6),
    ]
    for name, q, max_days in checks:
        rows = safe_db(q)
        if rows and rows[0][0]:
            latest = str(rows[0][0])[:10]
            try:
                fmt = "%Y-%m-%d" if "-" in latest else "%Y%m%d"
                dt = datetime.strptime(latest, fmt)
                age = (datetime.now() - dt).days
                if age > max_days:
                    issues.append({"table": name, "latest": latest, "age_days": age})
            except Exception:
                pass
        else:
            issues.append({"table": name, "latest": "없음", "age_days": 9999})
    return issues


def get_health():
    """조용한 실패 종합 점검 — 상단 배너용. 테이블 정체(freshness) + 신호 정체를 한데 모은다.
    오늘 세션에서 고친 버그들(2개월 0신호, 테이블 정체)이 전부 '에러 없이 조용히' 굴러갔기에,
    이상 징후를 대시보드 맨 위에서 바로 보이게 한다."""
    import fresh_fix as FF
    issues = []
    for f in get_freshness():
        # [§92] 표 이름만으론 어느 버튼인지 몰랐다 → 한글 이름 + fix(누르면 데이터+로그 탭의 그 버튼으로 이동·강조)
        issues.append({"sev": "warn",
                       "msg": f"{FF.label(f['table'])} {f['age_days']}일 정체(최신 {f['latest']})",
                       "fix": FF.fix(f["table"])})
    # 신호 정체 — 지금 쌓이는 신호 파일(본계좌·가상매매, §157)의 최신 signal_date 가 오래됐으면 신호생성/데이터 이상 신호.
    try:
        import signal_sources as SS
        last = SS.latest_date(SS.active(str(BASE)))
        if last:
            age = (datetime.now() - datetime.strptime(last, "%Y%m%d")).days
            if age >= 7:
                issues.append({"sev": "err",
                               "msg": f"신호 {age}일째 없음(최신 {last}) — 본계좌·가상매매 신호/로더 점검",
                               "fix": {"sig": True, "button": "·".join(FF.SIGNAL_BUTTONS), "note": ""}})
    except Exception:
        pass
    return issues


# ── 슬롯 구성 (kiwoom_trader.py 와 동기화) ─────────────────────────────────────
# [2026-10-21] live_config 단일 출처 — _slot_status 가 호출될 때마다 다시 읽는다
def _kw_slot_conf():
    import live_config as LC
    A = LC.account("kiwoom")
    if A.get("slot_mode") == "pool":                 # [§75] 칸 없음 — 전략별 상한 없음(전체 10)
        return {k: LC.SLOTS_TOTAL for k in A["priority"]}, list(A["priority"])
    return dict(A["slots"]), list(A["priority"])


def _ledger_slot_counts(ledger_csv, slot_keys):
    """진입가 원장(실보유) 기준 전략별 사용 슬롯 수(2026-07-12).

    [수정 배경] 종전엔 신호 CSV 의 '만기 미도래 신호 수'를 슬롯 사용으로 셌는데,
    신호 CSV 는 매수 여부와 무관한 모든 신호의 누적이라 rsi_reversal 211/4 같은
    무의미한 카운트가 됐음(실측). 원장은 매수 시 기록·매도 시 삭제·prune 정리라
    실보유와 일치한다."""
    used = {k: 0 for k in slot_keys}
    try:
        p = Path(ledger_csv)
        if p.exists():
            df = pd.read_csv(p, dtype=str).fillna("")
            for s in df.get("strategy", pd.Series(dtype=str)):
                if s in used:
                    used[s] += 1
    except Exception:
        pass
    return used


def _slot_status(paper_df=None):
    """전략별 슬롯 사용 현황 — 키움 진입가 원장(실보유) 기준(2026-07-12 전환).

    paper_df 인자는 하위호환용으로 무시(과거 신호CSV 기준 카운트는 오표시였음)."""
    _maxs, _prio = _kw_slot_conf()
    used = _ledger_slot_counts(KIWOOM_DIR / "kiwoom_positions.csv", _maxs)
    slots = []
    for strat in _prio:
        mx = _maxs[strat]
        cu = used.get(strat, 0)
        slots.append({
            "strategy": strat,
            "max": mx,
            "used": cu,
            "free": max(0, mx - cu),
        })
    return slots


# ── 2. cheonok (trading system) ────────────────────────────────────────────────
def get_cheonok():
    out = {
        "active_count": 0, "total_signals": 0, "signals": [],
        "equity": {"labels": [], "values": []},
        "win_rate": 0, "avg_return": 0, "trade_count": 0,
        "final_capital": PER_SLOT, "mdd": 0, "sharpe": 0,
        "strategy_stats": [],
        "slot_status": [],      # 전략별 슬롯 현황 (v2 추가)
        "strategy_perf": [],    # 전략별 실제 매매 손익 (paper_signals 기준)
    }
    _sv = _sig_view_csv()
    out["signals_file"] = str(_sv.relative_to(BASE)) if str(_sv).startswith(str(BASE)) else str(_sv)
    if _sv.exists():
        try:
            df = pd.read_csv(_sv, dtype={"code": str})
            df["code"] = df["code"].str.zfill(6)
            today_int = int(datetime.today().strftime("%Y%m%d"))  # 20260619 형식 — int 비교
            active = df[df["target_exit_date"] >= today_int] if "target_exit_date" in df.columns else df
            out["active_count"] = int(len(active))
            out["total_signals"] = int(len(df))

            # 전략별 슬롯 현황
            out["slot_status"] = _slot_status(df)

            # Active signals with estimated P&L
            sigs = []
            for _, r in active.head(30).iterrows():
                s = {c: (str(r[c]) if not isinstance(r[c], float) or not np.isnan(r[c]) else "") for c in active.columns}
                ep = float(r.get("entry_price_close", 0) or 0)
                if ep > 0:
                    curr, curr_date = _latest_price(str(r["code"]))
                    if curr:
                        s["curr_price"] = curr
                        s["curr_date"] = curr_date
                        s["est_pct"] = round((curr / ep - 1) * 100 - 0.33, 2)
                    else:
                        s["curr_price"] = ""; s["curr_date"] = ""; s["est_pct"] = ""
                else:
                    s["curr_price"] = ""; s["curr_date"] = ""; s["est_pct"] = ""
                sigs.append(s)
            out["signals"] = sigs
        except Exception as e:
            out["signals_error"] = str(e)[:80]

    if HISTORY_CSV.exists():
        try:
            hist = pd.read_csv(HISTORY_CSV)
            if "net_pct" in hist.columns:
                done = hist.dropna(subset=["net_pct"])
                date_col = next((c for c in ["exit_date","date"] if c in hist.columns), hist.columns[0])
                done = done.sort_values(date_col)
                cap = PER_SLOT; eq_labels = []; eq_vals = [PER_SLOT]
                for _, r in done.iterrows():
                    cap += PER_SLOT * float(r["net_pct"]) / 100
                    eq_labels.append(str(r[date_col])[:8])
                    eq_vals.append(round(cap))
                out["equity"] = {"labels": eq_labels[-120:], "values": eq_vals[-120:]}
                out["win_rate"]      = round(float((done["net_pct"] > 0).mean()) * 100, 1)
                out["avg_return"]    = round(float(done["net_pct"].mean()), 2)
                out["trade_count"]   = int(len(done))
                out["final_capital"] = int(eq_vals[-1]) if eq_vals else PER_SLOT
                out["mdd"]           = calc_mdd(eq_vals)
                out["sharpe"]        = calc_sharpe(done["net_pct"].tolist())
                if "strategy" in done.columns:
                    strat = (done.groupby("strategy")["net_pct"]
                             .agg(count="count", win=lambda x: float((x>0).mean()), avg="mean")
                             .reset_index().sort_values("count", ascending=False))
                    out["strategy_stats"] = [
                        {"strategy": str(r["strategy"]), "count": int(r["count"]),
                         "win": round(float(r["win"]), 3), "avg": round(float(r["avg"]), 3)}
                        for _, r in strat.head(10).iterrows()
                    ]
        except Exception as e:
            out["equity_error"] = str(e)[:80]
    return out


# ── 3. backtest trades (results/trades_AB_*.csv) ───────────────────────────────
def get_backtest_trades(date_from="", date_to=""):
    out = {"source": "", "total": 0, "trades": [], "stats": {}}
    if not RESULTS_DIR.exists():
        out["error"] = "results/ not found"; return out
    # exit_compare 우선 (profit_target_test 결과), 없으면 기존 trades_* 파일
    files = sorted(RESULTS_DIR.glob("exit_compare_*.csv"))
    if not files:
        files = sorted(RESULTS_DIR.glob("trades_AB_*.csv"))
    if not files:
        files = sorted(RESULTS_DIR.glob("trades_*.csv"))
    if not files:
        out["error"] = "No exit_compare_*.csv or trades_*.csv in results/"; return out
    latest = files[-1]
    out["source"] = latest.name
    try:
        df = pd.read_csv(latest, dtype={"stock_code": str})
        if "entry_time" in df.columns:
            df["entry_date"] = df["entry_time"].astype(str).str[:10]
        elif "entry_date" not in df.columns:
            df["entry_date"] = ""
        if date_from:
            df = df[df["entry_date"] >= date_from]
        if date_to:
            df = df[df["entry_date"] <= date_to]
        out["total"] = int(len(df))
        if "net_pct" in df.columns:
            done = df.dropna(subset=["net_pct"])
            cap = PER_SLOT; eq_vals = [PER_SLOT]
            for _, r in done.sort_values("entry_date").iterrows():
                cap += PER_SLOT * float(r["net_pct"]) / 100
                eq_vals.append(round(cap))
            out["stats"] = {
                "total": int(len(done)),
                "win_rate": round(float((done["net_pct"] > 0).mean()) * 100, 1),
                "avg_return": round(float(done["net_pct"].mean()), 2),
                "mdd": calc_mdd(eq_vals),
                "sharpe": calc_sharpe(done["net_pct"].tolist()),
            }
        # return up to 500 trades
        recs = []
        for _, r in df.head(500).iterrows():
            rec = {}
            for c in df.columns:
                v = r[c]
                rec[c] = "" if (isinstance(v, float) and np.isnan(v)) else (round(float(v), 4) if isinstance(v, float) else str(v) if not isinstance(v, (int, str)) else v)
            recs.append(rec)
        out["trades"] = recs
    except Exception as e:
        out["error"] = str(e)[:120]
    return out




# ── 3b. strategy_engine compare table (strategy_compare_*.csv) ─────────────────
def get_strategy_compare():
    """results/strategy_compare_*.csv 중 가장 최신 파일을 로드."""
    out = {"source": "", "rows": [], "updated": ""}
    if not RESULTS_DIR.exists():
        return out
    # strategy_lab 사례처럼 대용량 형제 파일(_trades_) 오선택을 예방.
    files = sorted(f for f in RESULTS_DIR.glob("strategy_compare_*.csv")
                   if "_trades_" not in f.name)
    if not files:
        return out
    latest = files[-1]
    out["source"] = latest.name
    out["updated"] = latest.name.replace("strategy_compare_", "").replace(".csv", "")
    try:
        df = pd.read_csv(latest)
        df = df.where(pd.notnull(df), None)
        out["rows"] = df.to_dict("records")
    except Exception as e:
        out["error"] = str(e)[:80]
    return out


def get_strategy_full():
    """[2026-10-12] 전체 전략 과거 백테스트(진짜 지표) — strategy_engine.py --full 산출
    results/strategy_full_YYYYMMDD.csv 최신본. 이름이 정확히 날짜형인 파일만 고른다
    (구 '전략별 비교'는 strategy_compare_xover_*.csv 같은 실험 파일이 정렬상 최신으로 잡혀
    2행짜리 표가 떠 있었다)."""
    import re as _re
    out = {"rows": [], "updated": "", "source": ""}
    if not RESULTS_DIR.exists():
        return out
    files = sorted(f for f in RESULTS_DIR.glob("strategy_full_*.csv")
                   if _re.fullmatch(r"strategy_full_\d{8}\.csv", f.name))
    if not files:
        return out
    latest = files[-1]
    out["source"] = latest.name
    out["updated"] = latest.name[len("strategy_full_"):-4]
    try:
        df = pd.read_csv(latest, encoding="utf-8-sig",
                         dtype={"period_start": str, "period_end": str, "oos_cutoff": str})
        df = df.astype(object).where(pd.notnull(df), None)
        out["rows"] = df.to_dict("records")
        if len(df) and "period_start" in df.columns:
            # 미계산 행(NaN)이 섞이면 CSV 에 '20180614.0' 처럼 실수로 저장된다 → '.0' 제거
            _d = lambda col: [str(r).split(".")[0] for r in df.get(col, pd.Series(dtype=object)).tolist() if r]
            ps, pe, oc = _d("period_start"), _d("period_end"), _d("oos_cutoff")
            out["period"] = f"{min(ps)}~{max(pe)}" if ps and pe else ""
            out["oos_cutoff"] = max(oc) if oc else ""
    except Exception as e:
        out["error"] = str(e)[:80]
    return out


def get_strategy_lab():
    """전략 랩 — strategy_lab.py 가 만든 forward(OOS) 전략별 성과. results/strategy_lab_*.csv 최신본."""
    out = {"rows": [], "updated": ""}
    # ★ glob "strategy_lab_*.csv" 는 요약본(strategy_lab_YYYYMMDD.csv, 48행)뿐 아니라
    #   거래내역(strategy_lab_trades_YYYYMMDD.csv, 25만행/12MB)까지 잡고,
    #   정렬상 trades 파일이 뒤로 가 files[-1] 로 선택돼 25만행이 통째로 브라우저에 전송→
    #   DOM 폭발(렌더러 수 GB) 버그가 있었다. trades 파일을 제외한다.
    files = sorted(f for f in RESULTS_DIR.glob("strategy_lab_*.csv")
                   if "_trades_" not in f.name)
    if not files:
        return out
    latest = files[-1]
    out["updated"] = latest.name.replace("strategy_lab_", "").replace(".csv", "")
    try:
        df = pd.read_csv(latest)
        df = df.where(pd.notnull(df), None)
        out["rows"] = df.to_dict("records")
    except Exception as e:
        out["error"] = str(e)[:80]
    return out

# ── 4. kiwoom mock account ─────────────────────────────────────────────────────
_DAILY_CLOSE_CACHE = {}


def _px_map_loader(date_str, cols, cache):
    """macro_data/daily/{date}.csv → {code: 가격}. 성공 파싱만 캐시(2026-07-12).

    [수정] 기존엔 '파일 없음'도 빈 dict 로 영구 캐시 — 상시 구동 서버가 15:21~15:50
    (당일 CSV 생성 전) 사이 한 번이라도 조회하면, 파일이 생긴 뒤에도 그날 매도의
    실현손익 종가보정이 재시작 전까지 영영 안 되던 버그."""
    date_str = str(date_str)
    if not date_str:
        return {}
    if date_str in cache:
        return cache[date_str]
    p = BASE / "macro_data" / "daily" / f"{date_str}.csv"
    if not p.exists():
        return {}   # 아직 미생성 — 캐시하지 않음(생기면 다음 호출에 반영)
    try:
        d = pd.read_csv(p, dtype={"code": str}, encoding="utf-8-sig")
        d["code"] = d["code"].astype(str).str.zfill(6)
        col = next((c for c in cols if c in d.columns), None)
        if col is None:
            return {}
        m = {k: v for k, v in zip(d["code"], pd.to_numeric(d[col], errors="coerce"))}
        cache[date_str] = m   # 성공 파싱만 캐시
        return m
    except Exception:
        return {}   # 부분 쓰기 중 파싱 실패 가능 — 캐시하지 않음


_DAILY_OPEN_CACHE = {}


def _daily_close_map(date_str):
    return _px_map_loader(date_str, ("close", "종가"), _DAILY_CLOSE_CACHE)


def _daily_open_map(date_str):
    return _px_map_loader(date_str, ("open", "시가"), _DAILY_OPEN_CACHE)


def _attach_realized_pnl(combined, sell_px_mode="close"):
    """매도 행에 실현손익(pnl 금액·pnl_pct %)을 FIFO 매칭으로 계산해 붙인다.

    주문로그엔 매입가가 없어 같은 code 의 직전 매수 가격과 시간순 FIFO 매칭한다.
    sell_px_mode:
      "close"(키움): 매도 price 가 0 이면 매도일 종가로 보정(15:21 마감 동시호가 ≈ 종가).
      "open"(KIS, 2026-07-12): KIS 매도행의 price 는 '전일 종가'(참조가)라 그대로 쓰면
        전일종가→당일시가 갭이 통째로 빠짐(특히 stop 매도는 갭하락 지속이 많아 손실이
        체계적으로 과소 표시) — 실체결(09:01 시장가)에 가까운 '매도일 시가'를 우선 사용.
    실패(ok=False) 행은 체결 안 됐으므로 제외. 매수행·미매칭 매도는 pnl 공란.
    (대시보드 표시 전용 — 매매 로직과 무관)
    """
    try:
        df = combined.copy()
        df["pnl"] = ""
        df["pnl_pct"] = ""
        s = df.assign(_d=df["date"].astype(str), _t=df.get("time", "").astype(str)) \
              .sort_values(["_d", "_t"])
        lots = {}        # code -> [[price, qty_remaining], ...]
        upd = {}         # original_index -> (pnl_amt, pnl_pct, eff_sell_price)
        for idx, r in s.iterrows():
            ok = str(r.get("ok", "")).strip().lower() not in ("false", "0", "")
            side = str(r.get("side", "")).strip().lower()
            code = str(r.get("code", "")).zfill(6)
            try:
                qty = int(float(r.get("qty", 0) or 0))
                price = float(r.get("price", 0) or 0)
            except Exception:
                continue
            if not ok or qty <= 0:
                continue
            if side == "buy":
                if price > 0:
                    lots.setdefault(code, []).append([price, qty])
            elif side == "buy_cancel":     # [§138] 취소된 매수 수량은 가장 최근 매수에서 뺀다
                rem, q = qty, lots.get(code, [])
                while rem > 0 and q:
                    take = min(rem, q[-1][1])
                    q[-1][1] -= take
                    rem -= take
                    if q[-1][1] <= 0:
                        q.pop()
            elif side == "sell":
                if sell_px_mode == "open":
                    d8 = r.get("date", "")
                    _o = float(_daily_open_map(d8).get(code, 0) or 0)
                    eff = (_o if _o == _o and _o > 0 else 0) \
                        or float(_daily_close_map(d8).get(code, 0) or 0) or price
                else:
                    eff = price if price > 0 else float(_daily_close_map(r.get("date", "")).get(code, 0) or 0)
                rem, cost, matched = qty, 0.0, 0
                q = lots.get(code, [])
                while rem > 0 and q:
                    lot = q[0]
                    take = min(rem, lot[1])
                    cost += take * lot[0]
                    matched += take
                    lot[1] -= take
                    rem -= take
                    if lot[1] <= 0:
                        q.pop(0)
                if matched > 0 and eff > 0:
                    avg = cost / matched
                    upd[idx] = (int(round((eff - avg) * matched)),
                                round((eff / avg - 1) * 100, 2) if avg > 0 else 0,
                                int(round(eff)))
        for idx, (a, p, ep) in upd.items():
            df.at[idx, "pnl"] = a
            df.at[idx, "pnl_pct"] = p
            df.at[idx, "price"] = ep   # 0 으로 기록됐던 매도 표시가도 실제 종가로 보정
        return df
    except Exception:
        return combined


def _signal_strength_index(account_prefix, acct=None):
    """signal_strength_log.csv → {(code, strategy): [(signal_date, 점수)] 정렬}.

    account_prefix: 'kiwoom' | 'kis' | 'real_kiwoom' (강도로그 account 열이 'kiwoom_안C'/'KIS_안D'/'real_kiwoom').
    [§111 2026-12-09] acct(live_config 계좌)를 주면 **트레이더가 실제로 매수 판정에 쓰는 점수**로 — 전략마다 설정한 방식
    (v2 → score_v2, 없으면 v1 / AI → score_ai / v1 → score_ic). 종전엔 늘 score_ic(옛 v1 강도)를 보여 줘서
    '기준 4 인데 3.54 를 샀다'처럼 보였다(실제 판정은 v2 6.02). 방식은 지금 설정 기준(예전 매매는 그때 설정과 다를 수 있음)."""
    idx = {}
    path = BASE / "db" / "signal_strength_log.csv"
    if not path.exists():
        return idx
    try:
        df = pd.read_csv(path, dtype={"code": str}, encoding="utf-8-sig")
        if "account" in df.columns:
            df = df[df["account"].astype(str).str.lower().str.startswith(account_prefix)]
        df["code"] = df["code"].astype(str).str.zfill(6)
        df["signal_date"] = df["signal_date"].astype(str).str.replace("-", "", regex=False)
        df["score_ic"] = pd.to_numeric(df["score_ic"], errors="coerce")
        if acct:
            try:
                import live_config as LC
                A = LC.account(acct)
                ver = df["strategy"].astype(str).map(lambda st: A["score_by"].get(st, A.get("strength_version", "v2")))
                if "score_v2" in df.columns:
                    _v2 = pd.to_numeric(df["score_v2"], errors="coerce")
                    df["score_ic"] = df["score_ic"].where(~((ver == "v2") & _v2.notna()), _v2)
                _ai = pd.to_numeric(df["score_ai"], errors="coerce") if "score_ai" in df.columns else float("nan")
                df["score_ic"] = df["score_ic"].where(ver != "ai", _ai)
            except Exception:
                pass
        for _, r in df.iterrows():
            if pd.isna(r["score_ic"]):
                continue
            idx.setdefault((r["code"], str(r.get("strategy", ""))), []) \
               .append((r["signal_date"], round(float(r["score_ic"]), 2)))
        for k in idx:
            idx[k].sort()
    except Exception:
        pass
    return idx


def _pick_strength(idx, code, strategy, ref_date):
    """(code, strategy)의 신호 중 ref_date(진입/주문일) 이전 최신 강도. 없으면 코드 전체 폴백."""
    code = str(code or "").zfill(6)
    lst = idx.get((code, str(strategy or "")))
    if not lst:   # 전략 불일치 시 같은 코드의 아무 전략이나(재신호 등)
        cand = [v for (c, _s), vs in idx.items() if c == code for v in vs]
        lst = sorted(cand) if cand else None
    if not lst:
        return None
    ref = str(ref_date or "").replace("-", "")[:8]
    picked = None
    for sd, sc in lst:
        if not ref or sd <= ref:
            picked = sc
        else:
            break
    return picked if picked is not None else lst[-1][1]


def _real_fix_prices(combined, bd):
    """[§144] 본계좌 주문 기록의 price 는 '신호 종가'(매수)·0(시장가 매도)이라 실제와 다르다 → 표시용으로 바로잡는다.
    우선순위: 사용자 조정(매수, price_adjust.json) > 키움 체결가(fills.json, 주문번호) > 매수일 잔고 평균(slippage_log.csv) > 기록값.
    수량은 바꾸지 않는다(덜 채워진 몫은 '미체결 만료' 매수 취소 줄이 뺀다) — 조정에서 수량을 넣은 경우만 바꾼다.
    붙이는 열: _key(주문 key) · _src(체결/잔고 평균/조정/기록) · _orig(원래 기록 단가) · _adj(조정 메모·시각)."""
    try:
        import real_manual as RM
        fills = RM.load_fills()["orders"]
        adj = RM.load_adjust()
    except Exception:
        return combined
    slip = {}
    try:
        sl = pd.read_csv(Path(bd) / "slippage_log.csv", dtype=str).fillna("")
        for _, r in sl.iterrows():
            v = float(r.get("fill_avg") or 0)
            if v > 0:
                slip[(str(r.get("code", "")).zfill(6), str(r.get("buy_date", "")))] = v
    except Exception:
        pass
    df = combined.copy()
    for c in ("_key", "_src", "_orig", "_adj"):
        df[c] = ""
    for i, r in df.iterrows():
        side = str(r.get("side", "")).lower()
        if side not in ("buy", "sell"):
            continue
        d, code = str(r.get("date", "")), str(r.get("code", "")).zfill(6)
        key = RM.order_key(d, r)
        try:
            px = float(r.get("price") or 0)
        except (TypeError, ValueError):
            px = 0.0
        src, new = "기록", px
        f = fills.get(RM._norm_no(r.get("order_no")))
        if f and f.get("side") == side and float(f.get("price") or 0) > 0 and str(f.get("code", "")).zfill(6) == code:
            new, src = float(f["price"]), "체결"
        elif side == "buy" and slip.get((code, d)):
            new, src = slip[(code, d)], "잔고 평균"
        a = adj.get(key) if side == "buy" else None
        if a:
            q0 = int(float(r.get("qty") or 0) or 0)
            q = int(a.get("qty") or 0) or q0
            if q > 0:
                df.at[i, "qty"] = q
                df.at[i, "_adj"] = (f"{a.get('at', '')} 조정 · 조정 전 {src} {int(round(new)):,}원×{q0:,}주 = {int(round(new * q0)):,}원"
                                    + (f" · {a['note']}" if a.get("note") else ""))
                new, src = float(a["amount"]) / q, "조정"
        df.at[i, "price"] = new
        df.at[i, "_key"], df.at[i, "_src"], df.at[i, "_orig"] = key, src, int(round(px))
    return df


def _round_trip_trades(combined, strength_idx):
    """주문로그를 라운드트립(매수→매도)으로 묶어 한 종목 진입·청산을 한 줄로(2026-07-13).

    FIFO 로 매수 로트와 매도를 매칭(_attach_realized_pnl 과 동일 규약). 매도가는 이미
    보정된 값(combined 은 _attach_realized_pnl 적용본). 미청산 매수는 매도열 공란(보유중).
    tp_sell(익절 '발주')은 제외 — 실제 체결은 별도 'sell' 합성행으로 들어옴.
    반환: 최신순 dict 리스트(code,name,strategy,score_ic,buy_date,buy_time,buy_price,
          sell_date,sell_time,sell_price,qty,pnl,pnl_pct,reason,open)."""
    from collections import deque
    out = []
    try:
        df = combined.copy()
        df["_d"] = df.get("date", "").astype(str)
        df["_t"] = df.get("time", "").astype(str)
        df = df.sort_values(["_d", "_t"])
        lots = {}   # code -> deque of buy lot dicts
        for _, r in df.iterrows():
            ok = str(r.get("ok", "")).strip().lower() not in ("false", "0", "")
            if not ok:
                continue
            side = str(r.get("side", "")).lower()
            code = str(r.get("code", "")).zfill(6)
            try:
                qty = int(float(r.get("qty", 0) or 0)); price = float(r.get("price", 0) or 0)
            except (TypeError, ValueError):
                continue
            if side == "buy":
                if qty <= 0:
                    continue
                sc = _pick_strength(strength_idx, code, r.get("strategy", ""), r.get("date", "")) \
                    if strength_idx else None
                lots.setdefault(code, deque()).append({
                    "code": code, "name": str(r.get("name", "") or ""),
                    "strategy": str(r.get("strategy", "") or ""), "score_ic": sc,
                    "buy_date": str(r.get("date", "")), "buy_time": str(r.get("time", "")),
                    "buy_price": int(round(price)), "qty": qty,
                    "buy_key": str(r.get("_key", "") or ""), "buy_src": str(r.get("_src", "") or ""),   # [§144] 본계좌 금액 출처·조정
                    "buy_adj": str(r.get("_adj", "") or ""), "buy_order_qty": qty, "buy_exact": price})
            elif side == "buy_cancel":     # [§138] 취소된 매수 → 그 수량만큼 최근 매수 로트를 줄임(다 취소면 '보유중'에서 사라짐)
                rem, q = qty, lots.get(code)
                while rem > 0 and q:
                    take = min(rem, q[-1]["qty"])
                    q[-1]["qty"] -= take
                    rem -= take
                    if q[-1]["qty"] <= 0:
                        q.pop()
            elif side == "sell":   # tp_sell(발주)은 제외
                rem = qty
                q = lots.get(code)
                while rem > 0 and q:
                    lot = q[0]
                    take = min(rem, lot["qty"])
                    bp, sp = lot["buy_price"], int(round(price))
                    bx = float(lot.get("buy_exact") or bp)      # [§144] 조정 금액 ÷ 수량은 소수 — 손익은 정확한 값으로
                    out.append({
                        "code": code, "name": lot["name"], "strategy": lot["strategy"],
                        "score_ic": lot["score_ic"], **{k: lot[k] for k in ("buy_key", "buy_src", "buy_adj", "buy_order_qty", "buy_exact")},
                        "sell_src": str(r.get("_src", "") or ""),
                        "buy_date": lot["buy_date"], "buy_time": lot["buy_time"], "buy_price": bp,
                        "sell_date": str(r.get("date", "")), "sell_time": str(r.get("time", "")),
                        "sell_price": sp, "qty": take,
                        "pnl": int(round((sp - bx) * take)) if (bx > 0 and sp > 0) else "",
                        "pnl_pct": round((sp / bx - 1) * 100, 2) if bx > 0 else "",
                        "reason": str(r.get("reason", "") or r.get("msg", "") or ""),
                        "open": False})
                    lot["qty"] -= take; rem -= take
                    if lot["qty"] <= 0:
                        q.popleft()
        # 남은 매수 로트 = 보유중(매도열 공란)
        for code, q in lots.items():
            for lot in q:
                out.append({
                    "code": code, "name": lot["name"], "strategy": lot["strategy"],
                    "score_ic": lot["score_ic"], **{k: lot[k] for k in ("buy_key", "buy_src", "buy_adj", "buy_order_qty", "buy_exact")},
                    "buy_date": lot["buy_date"], "buy_time": lot["buy_time"], "buy_price": lot["buy_price"],
                    "sell_date": "", "sell_time": "", "sell_price": "", "qty": lot["qty"],
                    "pnl": "", "pnl_pct": "", "reason": "보유중", "open": True})
    except Exception:
        return out
    # 최신순: 청산건은 매도일, 보유건은 매수일 기준
    out.sort(key=lambda t: (t["sell_date"] or t["buy_date"], t["sell_time"] or t["buy_time"]),
             reverse=True)
    return out


def _strategy_perf(combined, positions):
    """전략별 성과(2026-07-13) — 실현(청산 매도행 pnl) + 미실현(현 보유 pnl) 분리 집계.

    combined: _attach_realized_pnl 적용된 주문 DataFrame(strategy·side·pnl·pnl_pct 보유)
    positions: 보유 포지션 리스트(strategy·pnl·pnl_pct 병합됨)
    반환: [{strategy, closed_n, win_pct, avg_pct, realized_pnl, open_n, unreal_pnl}] pnl 내림차순.
    ※ 실현손익은 FIFO 추정치(브로커 정산 정확값 아님) — 표시용.
    """
    perf = {}

    def _row(s):
        return perf.setdefault(str(s or "기타"), {
            "strategy": str(s or "기타"), "closed_n": 0, "wins": 0,
            "sum_pct": 0.0, "realized_pnl": 0, "open_n": 0, "unreal_pnl": 0})

    try:
        if combined is not None and len(combined):
            sells = combined[combined["side"].astype(str).str.lower().isin(("sell", "tp_sell"))]
            for _, r in sells.iterrows():
                pnl = r.get("pnl", "")
                if pnl == "" or pnl is None:      # 미체결/미매칭 매도는 실현손익 없음
                    continue
                try:
                    pnl = int(float(pnl)); pct = float(r.get("pnl_pct", 0) or 0)
                except (TypeError, ValueError):
                    continue
                d = _row(r.get("strategy", ""))
                d["closed_n"] += 1
                d["wins"] += 1 if pnl > 0 else 0
                d["sum_pct"] += pct
                d["realized_pnl"] += pnl
    except Exception:
        pass

    try:
        for p in (positions or []):
            d = _row(p.get("strategy", ""))
            d["open_n"] += 1
            try:
                d["unreal_pnl"] += int(float(p.get("pnl", 0) or 0))
            except (TypeError, ValueError):
                pass
    except Exception:
        pass

    out = []
    for d in perf.values():
        n = d["closed_n"]
        out.append({
            "strategy": d["strategy"],
            "closed_n": n,
            "win_pct": round(d["wins"] / n * 100, 1) if n else None,
            "avg_pct": round(d["sum_pct"] / n, 2) if n else None,
            "realized_pnl": d["realized_pnl"],
            "open_n": d["open_n"],
            "unreal_pnl": d["unreal_pnl"],
        })
    out.sort(key=lambda r: -(r["realized_pnl"] + r["unreal_pnl"]))
    return out


def _strategy_pct(trades, positions):
    """[§150] 전략별 성과 — 금액과 무관하게 매매당 수익률(%)로만(적은 금액 매매가 성과를 덜/더 좌우하지 않게).
    끝난 매매(trades 의 pnl_pct): 건수·승률·평균·중앙값·누적(합계 = 매매마다 같은 돈을 넣었다고 본 값).
    보유 중(positions 의 pnl_pct): 건수·평균. 누적(합계) 높은 순. 맨 앞 '전체' 줄 포함."""
    import statistics as _st
    by, opn = {}, {}
    for t in trades or []:
        if t.get("open"):
            continue
        try:
            v = float(t.get("pnl_pct"))
        except (TypeError, ValueError):
            continue
        by.setdefault(str(t.get("strategy") or "기타"), []).append(v)
    for p in positions or []:
        try:
            v = float(p.get("pnl_pct"))
        except (TypeError, ValueError):
            continue
        opn.setdefault(str(p.get("strategy") or "기타"), []).append(v)

    def row(name, xs, os_):
        n = len(xs)
        return {"strategy": name, "n": n,
                "win_pct": round(sum(1 for x in xs if x > 0) / n * 100, 1) if n else None,
                "avg": round(sum(xs) / n, 2) if n else None, "med": round(_st.median(xs), 2) if n else None,
                "sum": round(sum(xs), 2) if n else None, "best": round(max(xs), 2) if n else None,
                "worst": round(min(xs), 2) if n else None,
                "open_n": len(os_), "open_avg": round(sum(os_) / len(os_), 2) if os_ else None}
    rows = [row(s, by.get(s, []), opn.get(s, [])) for s in set(by) | set(opn)]
    rows.sort(key=lambda r: (-(r["sum"] if r["sum"] is not None else -1e9), r["strategy"]))
    allx = [x for v in by.values() for x in v]
    allo = [x for v in opn.values() for x in v]
    return {"total": row("전체", allx, allo), "rows": rows}


def _net_pnl(qty, avg, cur, on=None):
    """[2026-10-30 §83] 미실현 손익 = 수익금(손해금) − 매매비용(매수 수수료 + 지금 판다면 매도 수수료 + 거래세).
    요율은 백테스트와 같은 표준값(수수료 0.015%·매도 연도의 코스닥 거래세, 슬리피지 제외 — 실제 가격이라).
    증권사 화면값은 계좌마다 달라(키움 모의는 자체 수수료 0.35%를 빼서 보여 줌, KIS 는 비용 미차감) 같은 기준으로 다시 계산한다.
    → {gross, cost, net, pct} (계산 불가면 None)"""
    try:
        q, a, c = float(qty or 0), float(avg or 0), float(cur or 0)
        if q <= 0 or a <= 0 or c <= 0:
            return None
        import strategy_engine as E
        fee = float(E.DEFAULT_COSTS.get("fee_pct", 0.015)) / 100
        tby = E.DEFAULT_COSTS.get("tax_by_year") or {}
        tax = float(tby.get(str(on or datetime.now().year)[:4], E.DEFAULT_COSTS.get("tax_pct", 0.20))) / 100
        buy_amt, sell_amt = q * a, q * c
        gross = sell_amt - buy_amt
        cost = buy_amt * fee + sell_amt * (fee + tax)
        net = gross - cost
        return {"gross": int(round(gross)), "cost": int(round(cost)), "net": int(round(net)),
                "pct": round(net / buy_amt * 100, 2)}
    except Exception:
        return None


def _apply_net_pnl(positions, snapshot):
    """포지션마다 pnl/pnl_pct 를 비용 차감 값으로 바꾸고(원래 증권사 값은 broker_pnl 로 보존), 잔고 요약에 합계."""
    tot_g = tot_c = tot_n = 0
    ok = 0
    for p in positions:
        r = _net_pnl(p.get("qty"), p.get("avg_price"), p.get("cur_price"))
        p["broker_pnl"], p["broker_pnl_pct"] = p.get("pnl"), p.get("pnl_pct")
        if r is None:
            p["pnl"], p["pnl_pct"], p["pnl_gross"], p["pnl_cost"] = None, None, None, None
            continue
        p["pnl"], p["pnl_pct"], p["pnl_gross"], p["pnl_cost"] = r["net"], r["pct"], r["gross"], r["cost"]
        tot_g += r["gross"]; tot_c += r["cost"]; tot_n += r["net"]; ok += 1
    if isinstance(snapshot, dict):
        snapshot["eval_pnl_net"] = tot_n if ok else None
        snapshot["eval_pnl_gross"] = tot_g if ok else None
        snapshot["eval_cost"] = tot_c if ok else None
        snapshot["eval_pnl_missing"] = len(positions) - ok
    return positions


def get_kiwoom_mock(date_from="", date_to="", base_dir=None, acct="kiwoom", sidx_prefix="kiwoom"):
    """키움 계좌 화면 데이터. [§96] base_dir/acct/sidx_prefix 로 본계좌(db/kiwoom_real, kiwoom_real, real_kiwoom)도 같은 함수."""
    bd = base_dir or KIWOOM_DIR
    out = {"snapshot": {}, "equity": [], "orders": [], "order_total": 0, "positions": []}
    snap_path = bd / "snapshot.json"
    if snap_path.exists():
        try:
            out["snapshot"] = json.loads(snap_path.read_text(encoding="utf-8"))
            # 보유 포지션 표용 — 스냅샷 positions 를 그대로 노출(fillMock 이 mock.positions 로 읽음).
            # 평가금액(evlt_amt)=수량×현재가, 손익(pnl, 원)도 함께 노출.
            out["positions"] = [
                {"code": p.get("code", ""), "name": p.get("name", ""),
                 "qty": p.get("qty", 0), "avg_price": p.get("avg_price", 0),
                 "cur_price": p.get("price", 0),
                 "evlt_amt": p.get("evlt_amt", (p.get("qty", 0) or 0) * (p.get("price", 0) or 0)),
                 "pnl": p.get("pnl", 0), "pnl_pct": p.get("pnl_pct", 0),
                 **({"bot": bool(p.get("bot")), "bot_qty": p.get("bot_qty", 0)} if "bot" in p else {})}
                for p in out["snapshot"].get("positions", [])
            ]
            _apply_net_pnl(out["positions"], out["snapshot"])      # [§83] 비용 차감 미실현 손익
        except Exception:
            pass
    eq_path = bd / "equity_history.csv"
    if eq_path.exists():
        try:
            out["equity"] = pd.read_csv(eq_path).tail(120).fillna("").to_dict("records")
        except Exception:
            pass
    if bd.exists():
        frames = []
        for f in sorted(bd.glob("orders_*.csv")):
            date_str = f.stem.replace("orders_", "")
            if date_from and date_str < date_from.replace("-",""):
                continue
            if date_to and date_str > date_to.replace("-",""):
                continue
            try:
                df = pd.read_csv(f, dtype={"code": str}, encoding="utf-8-sig")
                df["date"] = date_str
                frames.append(df)
            except Exception:
                pass
        if frames:
            combined = pd.concat(frames, ignore_index=True).fillna("")
            if acct == "kiwoom_real":                   # [§144] 주문 기록의 가격 → 실제 체결가 · 사용자 조정 금액
                combined = _real_fix_prices(combined, bd)
            combined = _attach_realized_pnl(combined)   # 매도행 실현손익(금액·%) 부여
            out["order_total"] = int(len(combined))
            out["orders"] = combined.tail(500).to_dict("records")
            # 보유 포지션에 전략·진입일 병합 — 스냅샷(kt00018)엔 없음 → 주문로그의
            # 해당 종목 '마지막 성공 매수'(ok=True)에서 가져온다(2026-07-02, 빈칸 수정).
            try:
                b = combined[combined["side"].astype(str).str.lower() == "buy"]
                b = b[b["ok"].astype(str).str.lower().isin(("true", "1"))]
                buy_map = {}
                for _, r in b.iterrows():   # 시간순 순회 → 뒤(최신)가 덮어씀
                    buy_map[str(r.get("code", "")).zfill(6)] = (
                        str(r.get("strategy", "") or ""), str(r.get("date", "") or ""))
                for p in out["positions"]:
                    st, dt = buy_map.get(str(p.get("code", "")).zfill(6), ("", ""))
                    if not p.get("strategy"):
                        p["strategy"] = st
                    if not p.get("entry_date"):
                        p["entry_date"] = dt
            except Exception:
                pass
            out["strategy_perf"] = _strategy_perf(combined, out["positions"])   # 전략별 실현+미실현
            _sidx = _signal_strength_index(sidx_prefix, acct)          # [§111] 매수 판정에 쓴 점수(전략별 방식)
            out["trades"] = _round_trip_trades(combined, _sidx)   # 라운드트립 매매내역(한 줄)
            out["trade_total"] = len(out["trades"])
            for p in out["positions"]:   # 보유 포지션 강도 부착
                p["score_ic"] = _pick_strength(_sidx, p.get("code"), p.get("strategy"), p.get("entry_date"))
    out["slot_status"] = (_kiwoom_slot_status() if acct == "kiwoom"   # 키움 모의투자 슬롯(진입/청산 조건 포함)
                          else _slot_status_detail(bd / "kiwoom_positions.csv", *_live_tables(acct)))
    return out


# ── 4b. KIS mock account (안D 포트폴리오) ─────────────────────────────────────
# ── 모의투자 슬롯 정의(전략별 슬롯수 + 진입/청산 조건) — 슬롯 클릭 드롭다운용 ──
# [2026-10-21] 구성은 live_config(대시보드 '모의매매 전략 설정') 단일 출처 → 요청마다 다시 읽는다(설정을 바꾸면
# 대시보드 재시작 없이 바로 반영). 아래는 '진입 조건 문구'의 바탕(강도 부분은 설정에서 붙인다).
_LIVE_BASE_LABEL = {
    "h52w_for3d_mkt": "52주신고가+외국인", "for_high20_mkt": "20일신고가+외국인", "gc_for3d": "골든크로스+외국인",
    "high_500d_filt": "500일 신고가+거래량", "high_52w_filt": "52주 신고가+거래량",
    "rsi_reversal": "RSI 과매도 반전", "rsi_vol": "RSI 과매도+거래량급증",
}
_LIVE_BASE_ENTRY = {
    "h52w_for3d_mkt": "52주 신고가 돌파 + 외국인 3일 연속 순매수 + 시장강세 게이트(전종목 평균등락 60일MA>0) + 거래대금 ≥ 30억",
    "for_high20_mkt": "20일 신고가(종가 ≥ 직전20일 최고) + 외국인 3일 연속 순매수 + 시장강세 게이트 + 거래대금 ≥ 30억",
    "gc_for3d": "골든크로스(MA20이 MA60 상향돌파) + 외국인 3일 연속 순매수 + 거래대금 ≥ 30억 (시장게이트 없음)",
    "high_500d_filt": "종가 > 직전 500영업일 최고가(약 2년 신고가) + 시장강세 게이트(전종목 평균등락 60일MA>0) + 당일 거래대금 ≥ 30일평균 ×1.5 + 거래대금 ≥ 30억",
    "high_52w_filt": "종가 > 직전 252영업일 신고가(52주 돌파) + 시장강세 게이트(전종목 평균등락 60일MA>0) + 당일 거래대금 ≥ 30일평균 ×1.5 + 거래대금 ≥ 30억",
    "rsi_reversal": "RSI(14) < 30 (과매도) + 거래대금 ≥ 10억",
    "rsi_vol": "RSI(14) < 30 + 당일 거래대금 > 20일평균 ×2.0(거래량 급증) + 거래대금 ≥ 10억",
}


def _live_tables(acct):
    """계좌의 현재 운용 구성 → (slots, labels, holds, entries, exits, stops%) — 설정에서 매번 만든다."""
    import live_config as LC
    A = LC.account(acct)
    base = _STRAT_BASE_INFO()
    slots = {ln: A["slots"][ln] for ln in A["priority"]}
    if A.get("slot_mode") == "pool":                 # [§75] 칸 없음 — 전략마다 전체 10칸까지 쓸 수 있음(표시용) · [§108] 본계좌는 최대 보유 수까지
        slots = {ln: int(A.get("max_hold") or LC.SLOTS_TOTAL) for ln in A["priority"]}
    labels, holds, entries, exits, stops = {}, {}, {}, {}, {}
    for ln in A["priority"]:
        d = base.get(ln) or {}
        labels[ln] = _LIVE_BASE_LABEL.get(ln) or d.get("title") or ln
        ent = _LIVE_BASE_ENTRY.get(ln) or " + ".join(d.get("buy") or []) or ln
        entries[ln] = ent + (" · 강도 필터 면제(강도순 정렬만)" if ln in A["exempt"]
                             else f" + 강도 ≥ {A['min_strength_by'].get(ln, A['min_strength']):g}"
                                  + ("(전략별)" if A['min_strength_by'].get(ln, A['min_strength']) != A['min_strength'] else ""))
        if ln in (A.get("skip_limitup") or ()):          # [§91]
            entries[ln] += " · 신호일 상한가 마감 종목 제외"
        holds[ln] = A["holding"][ln]
        st, tk = A["stop"].get(ln), A["take"].get(ln)
        stops[ln] = round(st * 100) if st is not None else ""
        parts = []
        _kw = acct in ("kiwoom", "kiwoom_real")         # [§96] 본계좌도 키움 트레이더 규칙
        if tk is not None:
            parts.append(f"익절 +{tk * 100:g}% " + ("장중 지정가(매일 아침 발주)" if _kw
                                                   else "(전일 종가 판정 → 다음날 시가 매도)"))
        if st is not None:
            parts.append(f"{st * 100:g}% 손절" + (" (15:21 평가손익 판정 → 마감 동시호가 매도)" if _kw
                                                  else "(전일 종가 판정 → 다음날 시가 매도)"))
        exits[ln] = " 또는 ".join(parts + [f"진입 {holds[ln]}영업일째 종가"]) + ("" if parts else " (손절·익절 없음)")
    return slots, labels, holds, entries, exits, stops


def _slot_status_detail(ledger_csv, slots, labels, holds, entries, exits, stops):
    """전략별 슬롯 현황(used/max) + 진입·청산 조건을 묶어 반환(슬롯 클릭 드롭다운용).

    [2026-07-12 이중 수정]
    ① 함수명 변경: 종전 이름이 _slot_status(라인 214)를 섀도잉해 get_cheonok 의
      1인자 호출이 항상 TypeError→빈 signals 로 삼켜졌음(활성신호 표 전면 소실).
    ② used 를 신호CSV('만기 미도래 신호 수' — 매수 여부 무관 누적이라 211/4 같은
      무의미 카운트) → 진입가 원장(실보유) 기준으로 교체."""
    used = _ledger_slot_counts(ledger_csv, slots)
    return [{
        "strategy": strat, "label": labels.get(strat, strat),
        "used": used.get(strat, 0), "max": slots[strat],
        "holding": holds.get(strat, ""), "stop_pct": stops.get(strat, ""),
        "entry": entries.get(strat, ""), "exit": exits.get(strat, ""),
    } for strat in slots]


def _kis_slot_status():
    return _slot_status_detail(KIS_DIR / "kis_positions.csv", *_live_tables("kis"))


def _kiwoom_slot_status():
    return _slot_status_detail(KIWOOM_DIR / "kiwoom_positions.csv", *_live_tables("kiwoom"))

def get_kis_mock(date_from="", date_to=""):
    out = {
        "snapshot": {},
        "positions": [],
        "orders": [],
        "order_total": 0,
        "slot_status": [],
        "signals_total": 0,
    }
    # 스냅샷 — kis_trader.py 가 db/kiwoom/kis_snapshot.json 에 기록(orders 와 같은 폴더). db/kis 아님.
    snap_path = KIWOOM_DIR / "kis_snapshot.json"
    if snap_path.exists():
        try:
            out["snapshot"] = json.loads(snap_path.read_text(encoding="utf-8"))
        except Exception:
            pass
    # 장중 손절 모니터(kis_trader stopcheck 가 15분마다 기록 — 읽기 전용)
    mon_path = KIWOOM_DIR / "kis_stop_monitor.json"
    if mon_path.exists():
        try:
            out["stop_monitor"] = json.loads(mon_path.read_text(encoding="utf-8"))
        except Exception:
            pass
    # 보유 포지션 — 키움과 동일하게 '스냅샷'을 단일 진실원천으로 사용(이름+금액 포함).
    # 전략/진입일은 kis_positions.csv(진입가 추적)에서 code 로 머지(보조정보).
    track = {}
    pos_path = KIS_DIR / "kis_positions.csv"
    if pos_path.exists():
        try:
            pos_df = pd.read_csv(pos_path, dtype={"code": str})
            pos_df["code"] = pos_df["code"].str.zfill(6)
            for _, r in pos_df.iterrows():
                track[str(r["code"]).zfill(6)] = {
                    "strategy": r.get("strategy", ""),
                    "entry_date": str(r.get("signal_date", "")),
                    "entry_px": float(r.get("entry_px", 0) or 0),
                }
        except Exception:
            pass
    snap_pos = (out.get("snapshot") or {}).get("positions") or []
    out["positions"] = [
        {"code": str(p.get("code", "")).zfill(6), "name": p.get("name", ""),
         "qty": p.get("qty", 0), "avg_price": p.get("avg_price", 0),
         "cur_price": p.get("price", 0),
         "evlt_amt": p.get("evlt_amt", (p.get("qty", 0) or 0) * (p.get("price", 0) or 0)),
         "pnl": p.get("pnl", 0), "pnl_pct": p.get("pnl_pct", 0),
         "strategy": track.get(str(p.get("code", "")).zfill(6), {}).get("strategy", ""),
         "entry_date": track.get(str(p.get("code", "")).zfill(6), {}).get("entry_date", "")}
        for p in snap_pos
    ]
    # [§83] KIS 옛 스냅샷은 매입평균이 0(소수 문자열 변환 버그, kis_trader._to_int 수정) — 원장 진입가로 대체
    for p in out["positions"]:
        if not float(p.get("avg_price") or 0):
            ep = track.get(p["code"], {}).get("entry_px", 0)
            if ep:
                p["avg_price"], p["avg_from_ledger"] = ep, True
    _apply_net_pnl(out["positions"], out["snapshot"])          # [§83] 비용 차감 미실현 손익
    # 주문 로그 (kis_orders_*.csv)
    if KIWOOM_DIR.exists():
        frames = []
        for f in sorted(KIWOOM_DIR.glob("kis_orders_*.csv")):
            date_str = f.stem.replace("kis_orders_", "")
            if date_from and date_str < date_from.replace("-", ""):
                continue
            if date_to and date_str > date_to.replace("-", ""):
                continue
            try:
                df = pd.read_csv(f, dtype={"code": str}, encoding="utf-8-sig")
                df["date"] = date_str
                frames.append(df)
            except Exception:
                pass
        if frames:
            combined = pd.concat(frames, ignore_index=True).fillna("")
            # KIS 매도행 price 는 '전일 종가' 참조가 — 매도일 시가 기준으로 갭 반영(2026-07-12)
            combined = _attach_realized_pnl(combined, sell_px_mode="open")
            out["order_total"] = int(len(combined))
            out["orders"] = combined.tail(500).to_dict("records")
            out["strategy_perf"] = _strategy_perf(combined, out.get("positions", []))   # 전략별 실현+미실현
            _sidx = _signal_strength_index("kis", "kis")              # [§111] 매수 판정에 쓴 점수
            out["trades"] = _round_trip_trades(combined, _sidx)   # 라운드트립 매매내역(한 줄)
            out["trade_total"] = len(out["trades"])
            for p in out.get("positions", []):   # 보유 포지션 강도 부착
                p["score_ic"] = _pick_strength(_sidx, p.get("code"), p.get("strategy"), p.get("entry_date"))
    # 슬롯 현황 + 신호 수
    out["slot_status"] = _kis_slot_status()
    if KIS_SIGNALS_CSV.exists():
        try:
            out["signals_total"] = int(len(pd.read_csv(KIS_SIGNALS_CSV)))
        except Exception:
            pass
    return out


# ── 4c. 신호 강도 백데이터 (signal_strength_log.csv) ──────────────────────────
def get_ai_paper():
    """AI/강도 가상매매 실행 결과(ai_paper_trader.py 산출 JSON) — 표시 전용."""
    p = BASE / "db" / "ai_paper_result.json"
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        return {"error": str(e)[:200]}


def get_cut_monitor(limit=200):
    """전략별 임계 '모니터 전용' 집계(strength_cut_monitor.py 산출)를 요약해 반환.

    [2026-10-30 §82] v2·지금 설정 기준: 현행 vs 기준 ±0.5 vs 필터 없음(계좌 재현 / [신호 전체]) — **매매에는 개입하지 않고**
    '그 규칙이었으면 무엇을 샀고 얼마였을까'만 비교한다(시스템_설명서 §39).
    """
    out = {"rules": [], "rows": [], "by_strategy": [], "daily": [],
           "generated": "", "days": 0, "note": ""}
    if not CUT_MONITOR_CSV.exists():
        out["note"] = "아직 집계 없음 — strength_cut_monitor.py 를 한 번 실행하세요."
        return out
    try:
        df = pd.read_csv(CUT_MONITOR_CSV, dtype={"code": str, "signal_date": str,
                                                 "entry_date": str, "exit_date": str},
                         encoding="utf-8-sig")
    except Exception as e:
        out["error"] = str(e)[:200]
        return out
    if df.empty:
        out["note"] = "집계 결과가 비어 있습니다."
        return out
    df["code"] = df["code"].astype(str).str.zfill(6)
    df["net_pct"] = pd.to_numeric(df["net_pct"], errors="coerce")
    df["done"] = pd.to_numeric(df["done"], errors="coerce").fillna(0).astype(int)
    out["generated"] = datetime.fromtimestamp(CUT_MONITOR_CSV.stat().st_mtime
                                              ).strftime("%Y-%m-%d %H:%M")
    out["days"] = int(df["signal_date"].nunique())
    out["span"] = f"{df['signal_date'].min()}~{df['signal_date'].max()}"

    for rule, g in df.groupby("rule", sort=False):
        d = g[g["done"] == 1]
        # 누적 수익: 슬롯 10분할 가정(라이브와 동일) — 매매당 자본의 1/10 을 태운다
        cum = float(np.prod([1 + v / 1000.0 for v in d["net_pct"].dropna()]) - 1) * 100
        out["rules"].append({
            "rule": rule,
            "n": int(len(g)), "done": int(len(d)), "open": int((g["done"] == 0).sum()),
            "avg": round(float(d["net_pct"].mean()), 2) if len(d) else None,
            "med": round(float(d["net_pct"].median()), 2) if len(d) else None,
            "win": round(float((d["net_pct"] > 0).mean() * 100), 1) if len(d) else None,
            "worst": round(float(d["net_pct"].min()), 2) if len(d) else None,
            "cum": round(cum, 2) if len(d) else None,
            "kiwoom": int((g["acct"] == "kiwoom").sum()),
            "kis": int((g["acct"] == "kis").sum()),
            "strats": int(g["strategy"].nunique()),
        })

    dd = df[df["done"] == 1]
    if len(dd):
        for (rule, strat), g in dd.groupby(["rule", "strategy"]):
            out["by_strategy"].append({
                "rule": rule, "strategy": strat, "n": int(len(g)),
                "avg": round(float(g["net_pct"].mean()), 2),
                "win": round(float((g["net_pct"] > 0).mean() * 100), 1)})
    for sd, g in df.groupby("signal_date"):
        row = {"date": sd}
        for rule in df["rule"].unique():
            row[rule] = int((g["rule"] == rule).sum())
        out["daily"].append(row)
    out["daily"] = out["daily"][-30:]

    cols = ["rule", "signal_date", "entry_date", "acct", "strategy", "code", "name",
            "score", "entry_price", "exit_date", "net_pct", "why", "done"]
    cols = [c for c in cols if c in df.columns]
    out["rows"] = (df.sort_values(["signal_date", "rule"], ascending=[False, True])
                     .head(limit)[cols].fillna("").to_dict("records"))
    return out


def get_strength(limit=300):
    """
    strength_logger.py 가 누적한 신호 강도 원천값을 요약+최근기록으로 반환.
    실거래와 무관(슬롯 균등분배). '이 강도면 이렇게' 사후검증용 데이터.
    """
    out = {"rows": [], "total": 0, "summary": {}, "by_strategy": []}
    if not STRENGTH_LOG_CSV.exists():
        return out
    try:
        df = pd.read_csv(STRENGTH_LOG_CSV, dtype={"code": str}, encoding="utf-8-sig")
    except Exception as e:
        out["error"] = str(e)[:200]
        return out
    if df.empty:
        return out
    df["code"] = df["code"].astype(str).str.zfill(6)
    for c in ("score_ic", "score_tv", "slot_rank", "entry_close", "n_factors", "ai_prob", "score_ai"):
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")

    n = int(len(df))
    scored = int(df["score_ic"].notna().sum()) if "score_ic" in df.columns else 0
    out["total"] = n
    out["summary"] = {
        "total": n,
        "accounts": int(df["account"].nunique()) if "account" in df.columns else 0,
        "strategies": int(df["strategy"].nunique()) if "strategy" in df.columns else 0,
        "avg_score_ic": (round(float(df["score_ic"].mean()), 2)
                         if scored else None),
        "scored_pct": (int(round(100.0 * scored / n)) if n else 0),
        "last_date": (str(df["signal_date"].astype(str).max())
                      if "signal_date" in df.columns else ""),
    }
    # 전략별 집계
    if "strategy" in df.columns:
        try:
            g = df.groupby("strategy").agg(
                n=("code", "size"),
                avg_ic=("score_ic", "mean"),
                avg_tv=("score_tv", "mean"),
            ).reset_index().sort_values("n", ascending=False)
            out["by_strategy"] = [
                {"strategy": r["strategy"], "n": int(r["n"]),
                 "avg_ic": (round(float(r["avg_ic"]), 2) if pd.notna(r["avg_ic"]) else None),
                 "avg_tv": (round(float(r["avg_tv"]), 1) if pd.notna(r["avg_tv"]) else None)}
                for _, r in g.iterrows()
            ]
        except Exception:
            pass
    # ── 강도 가상매매 검증 — 실현수익(paper_audit_result.csv, done만)과 (signal_date,code)
    #    조인해 '이 강도 구간이면 실제 이렇게 됐다'를 집계. 실거래 아님(사후검증, 2026-07-02).
    try:
        pa_path = BASE / "paper_audit_result.csv"
        if pa_path.exists() and "score_ic" in df.columns:
            pa = pd.read_csv(pa_path, dtype={"code": str}, encoding="utf-8-sig")
            pa = pa[pa["status"].astype(str) == "done"]
            pa["code"] = pa["code"].astype(str).str.zfill(6)
            pa["signal_date"] = pa["signal_date"].astype(str).str.replace("-", "")
            pa["net_pct"] = pd.to_numeric(pa["net_pct"], errors="coerce")
            sl = df[df["score_ic"].notna()].copy()
            sl["signal_date"] = sl["signal_date"].astype(str).str.replace("-", "")
            j = sl.merge(pa[["signal_date", "code", "net_pct"]],
                         on=["signal_date", "code"], how="inner").dropna(subset=["net_pct"])
            if len(j):
                buckets = []
                for label, lo, hi in [("6 이상", 6.0, None), ("5~6", 5.0, 6.0), ("5 미만", None, 5.0)]:
                    m = j["score_ic"] >= lo if lo is not None else j["score_ic"].notna()
                    if hi is not None:
                        m &= j["score_ic"] < hi
                    g = j[m]
                    if len(g):
                        buckets.append({
                            "label": label, "n": int(len(g)),
                            "avg_net": round(float(g["net_pct"].mean()), 2),
                            "win": round(float((g["net_pct"] > 0).mean() * 100), 1),
                        })
                out["virtual"] = {"done_total": int(len(j)), "buckets": buckets}

            # AI 가상매매 검증 — AI 점수 구간별 실현 성과.
            # [§85] 개선 AI(score_ai, 11-02 신호부터) 완료 표본이 9건 이상이면 그것으로, 그 전엔 옛 AI 확률(ai_prob)로.
            _aic = "ai_prob"
            if "score_ai" in df.columns:
                _sa = df[df["score_ai"].notna()].copy()
                _sa["signal_date"] = _sa["signal_date"].astype(str).str.replace("-", "")
                if len(_sa.merge(pa[["signal_date", "code", "net_pct"]], on=["signal_date", "code"],
                                 how="inner").dropna(subset=["net_pct"])) >= 9:
                    _aic = "score_ai"
            if _aic in df.columns:
                sa = df[pd.to_numeric(df[_aic], errors="coerce").notna()].copy()
                sa[_aic] = pd.to_numeric(sa[_aic], errors="coerce")
                sa["signal_date"] = sa["signal_date"].astype(str).str.replace("-", "")
                ja = sa.merge(pa[["signal_date", "code", "net_pct"]],
                              on=["signal_date", "code"], how="inner").dropna(subset=["net_pct"])
                out["virtual_ai"] = {"done_total": int(len(ja)), "metric": _aic,
                                     "logged_total": int(len(sa)), "buckets": [],
                                     "new_logged": int(df["score_ai"].notna().sum()) if "score_ai" in df.columns else 0}
                if len(ja) >= 9:   # 3분위 최소 표본
                    try:
                        ja["q"] = pd.qcut(ja[_aic], 3, labels=False, duplicates="drop")
                        bks = []
                        for qi, lab in [(2, "상위⅓"), (1, "중위⅓"), (0, "하위⅓")]:
                            g = ja[ja["q"] == qi]
                            if len(g):
                                bks.append({
                                    "label": f"{lab} ({g[_aic].min():.2f}~{g[_aic].max():.2f})",
                                    "n": int(len(g)),
                                    "avg_net": round(float(g["net_pct"].mean()), 2),
                                    "win": round(float((g["net_pct"] > 0).mean() * 100), 1),
                                })
                        out["virtual_ai"]["buckets"] = bks
                    except Exception:
                        pass
    except Exception:
        pass

    # 최근 기록 (신호일 내림차순 → 같은 날은 계좌/전략/강도순위 오름차순)
    sort_cols = [c for c in ("signal_date", "account", "strategy", "slot_rank")
                 if c in df.columns]
    asc = [False] + [True] * (len(sort_cols) - 1)
    try:
        df2 = df.sort_values(sort_cols, ascending=asc).head(limit)
    except Exception:
        df2 = df.tail(limit)
    out["rows"] = df2.drop(columns=["factors_json"], errors="ignore").fillna("").to_dict("records")
    return out


# ── 5. paper vs backtest comparison ───────────────────────────────────────────
def get_paper_vs_bt():
    out = {"paper": {}, "bt": {}, "drift": {}}
    audit_csv = BASE / "paper_audit_result.csv"
    if audit_csv.exists():
        try:
            df = pd.read_csv(audit_csv)
            done = df[df["status"] == "done"].dropna(subset=["net_pct"])
            if len(done):
                out["paper"] = {
                    "count": int(len(done)),
                    "win_rate": round(float((done["net_pct"] > 0).mean()) * 100, 1),
                    "avg_return": round(float(done["net_pct"].mean()), 2),
                    "sharpe": calc_sharpe(done["net_pct"].tolist()),
                }
        except Exception:
            pass
    if HISTORY_CSV.exists():
        try:
            hist = pd.read_csv(HISTORY_CSV)
            done = hist.dropna(subset=["net_pct"])
            out["bt"] = {
                "count": int(len(done)),
                "win_rate": round(float((done["net_pct"] > 0).mean()) * 100, 1),
                "avg_return": round(float(done["net_pct"].mean()), 2),
                "sharpe": calc_sharpe(done["net_pct"].tolist()),
            }
        except Exception:
            pass
    p, b = out["paper"], out["bt"]
    if p and b:
        out["drift"] = {
            "win_rate": round(p.get("win_rate",0) - b.get("win_rate",0), 1),
            "avg_return": round(p.get("avg_return",0) - b.get("avg_return",0), 2),
            "sharpe": round(p.get("sharpe",0) - b.get("sharpe",0), 3),
        }
    return out


# ── 무거운 재계산 방지 캐시 ──────────────────────────────────────────────────────
# 5분 자동새로고침마다 trades_history_v3.csv(6MB+)를 2회 읽고 IC 를 전부 재계산하던
# 것을 mtime 기준 1회로 줄인다. CSV 가 바뀔 때(주간 학습/데이터셋 재생성)만 갱신.
_TRADES_CACHE = {"mtime": None, "df": None}
_SCORER_CACHE = {"mtime": None, "obj": None}


def _trades_mtime():
    try:
        return HISTORY_CSV.stat().st_mtime
    except Exception:
        return None


def _load_trades_cached():
    mt = _trades_mtime()
    if _TRADES_CACHE["df"] is None or _TRADES_CACHE["mtime"] != mt:
        _TRADES_CACHE["df"] = pd.read_csv(HISTORY_CSV)
        _TRADES_CACHE["mtime"] = mt
    return _TRADES_CACHE["df"]


def _get_scorer_cached():
    mt = _trades_mtime()
    if _SCORER_CACHE["obj"] is None or _SCORER_CACHE["mtime"] != mt:
        if str(BASE) not in sys.path:
            sys.path.insert(0, str(BASE))
        from factor_scorer import FactorScorer
        _SCORER_CACHE["obj"] = FactorScorer()
        _SCORER_CACHE["mtime"] = mt
    return _SCORER_CACHE["obj"]


# ── 6. AI project status ───────────────────────────────────────────────────────
def get_ai_registry(limit=24):
    """ai_model_registry.csv (옛 ai_trainer_v4 가 학습마다 1행 기록 — §85 로 학습 중단, 기록 보존) → 표(최신순).
    rows_new = 개선 AI(ai_model) 학습 기록."""
    out = {"rows": [], "total": 0, "rows_new": _ai_new_registry(limit)}
    path = BASE / "ai_data" / "ai_model_registry.csv"
    if not path.exists():
        return out
    try:
        df = pd.read_csv(path)
    except Exception as e:
        out["error"] = str(e)[:200]
        return out
    if df.empty:
        return out
    out["total"] = int(len(df))
    out["rows"] = df.tail(limit).iloc[::-1].fillna("").to_dict("records")   # 최신순
    return out


def _ai_new_registry(limit=24):
    """[§85] 개선 AI 학습 기록(db/ai_model/registry.csv) — 최신순."""
    p = BASE / "db" / "ai_model" / "registry.csv"
    if not p.exists():
        return []
    try:
        return pd.read_csv(p, encoding="utf-8-sig").tail(limit).iloc[::-1].fillna("").to_dict("records")
    except Exception:
        return []


def _next_weekly(weekday, hh, mm, now=None):
    """다음 (요일 0=월, 시:분) 시각 문자열."""
    now = now or datetime.now()
    d = now.replace(hour=hh, minute=mm, second=0, microsecond=0) + timedelta(days=(weekday - now.weekday()) % 7)
    if d <= now:
        d += timedelta(days=7)
    return d.strftime("%m-%d(%a) %H:%M").replace("Mon", "월").replace("Tue", "화").replace("Wed", "수") \
        .replace("Thu", "목").replace("Fri", "금").replace("Sat", "토").replace("Sun", "일")


def _tail_text(p, n=6000):
    try:
        b = p.read_bytes()[-n:]
        return _decode_log(b, p)
    except Exception:
        return ""


def get_ai_jobs_status(now=None):
    """[§89] 데이터+로그 탭 'AI·탐색 작업 상태' — 일요일 AI 파이프라인 · 개선 AI 학습 · 백테스트 뒤 학습 · 토요일 촘촘 탐색 · 강도 v2.
    각 행: {name, when, status(ok|run|fail|stale|none), detail, took, next, log}. 읽기 전용(파일만 봄)."""
    now = now or datetime.now()
    fin_logs = BASE.parent / "logs"
    rows = []
    fmt = lambda ts: datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")   # noqa: E731

    def age_days(ts):
        return (now.timestamp() - ts) / 86400

    # 1) 일요일 AI 파이프라인
    r = {"name": "일요일 AI 파이프라인(수집→데이터셋→강도 v2→개선 AI)", "next": _next_weekly(6, 3, 0, now), "status": "none",
         "when": "-", "detail": "기록 없음", "took": "", "log": ""}
    logs = sorted(fin_logs.glob("ai_pipeline_*.log"))
    if logs:
        lp = logs[-1]
        t = _tail_text(lp, 20000)
        r["log"] = str(lp)
        try:
            st = datetime.strptime(lp.stem.replace("ai_pipeline_", ""), "%Y%m%d_%H%M")
            r["when"] = st.strftime("%m-%d %H:%M")
            r["took"] = f"{int((lp.stat().st_mtime - st.timestamp()) // 60)}분"
        except Exception:
            r["when"] = fmt(lp.stat().st_mtime)
        warns = [ln.strip() for ln in t.splitlines() if "[WARN]" in ln][-3:]
        if "AI pipeline DONE" in t:
            r["status"], r["detail"] = ("ok", "완료" + (f" · 경고 {len(warns)}건: " + " / ".join(w[-80:] for w in warns) if warns else ""))
        elif "FAILED at step" in t:
            m_ = re.search(r'FAILED at step "?([\w-]+)', t)
            r["status"], r["detail"] = "fail", f"실패 — 단계 {m_.group(1) if m_ else '?'} (이후 단계 건너뜀)"
        elif "SKIP" in t[-500:]:
            r["status"], r["detail"] = "ok", "건너뜀(다른 실행이 진행 중이었음)"
        elif age_days(lp.stat().st_mtime) < 0.25:
            r["status"], r["detail"] = "run", "진행 중"
        else:
            r["status"], r["detail"] = "fail", "끝 표시 없이 멈춤(강제 종료·전원?)"
        if r["status"] == "ok" and age_days(lp.stat().st_mtime) > 8:
            r["status"], r["detail"] = "stale", r["detail"] + " · 8일 넘게 안 돎"
    rows.append(r)

    # 2) 개선 AI 학습(일요일 [9] · 설정 저장 · 수동)
    r = {"name": "개선 AI 학습", "next": _next_weekly(6, 3, 0, now) + " (파이프라인 [9])", "status": "none",
         "when": "-", "detail": "모델 없음", "took": "", "log": str(BASE / "db" / "ai_model")}
    lock = BASE / "db" / "ai_model" / "train.lock"
    try:
        reg = pd.read_csv(BASE / "db" / "ai_model" / "registry.csv", encoding="utf-8-sig")
        last = reg.iloc[-1]
        tr = datetime.strptime(str(last["trained"]), "%Y-%m-%d %H:%M")
        r["when"] = tr.strftime("%m-%d %H:%M")
        r["detail"] = (f"{int(last['n_engines'])}전략 {int(last['n_train']):,}건 · 검증 AI {last['top2_ai']} vs v2 {last['top2_v2']}%p"
                       f" · 전략 {last['engines_better']} · 해 {last['years_better']}")
        r["status"] = "stale" if (now - tr).days > 8 else "ok"
        if r["status"] == "stale":
            r["detail"] += " · 8일 넘게 학습 안 됨"
    except Exception:
        pass
    if lock.exists() and age_days(lock.stat().st_mtime) < 0.125:
        r["status"], r["detail"] = "run", f"학습 중(시작 {fmt(lock.stat().st_mtime)}) · 이전: {r['detail']}"
    rows.append(r)

    # 3) 백테스트 뒤 AI 학습(§86)
    r = {"name": "백테스트 뒤 AI 학습(새 전략 반영)", "next": "기간 백테스트가 끝날 때(새 전략이 있을 때만)", "status": "none",
         "when": "-", "detail": "아직 없음", "took": "", "log": str(BASE / "logs" / "run_ai_learn.log")}
    try:
        jobs = sorted(_PBT_DIR.glob("pbt_*.json"), key=lambda p_: p_.stat().st_mtime)
        for jp in reversed(jobs[-10:]):
            d_ = json.loads(jp.read_text(encoding="utf-8"))
            al = d_.get("ai_learn")
            if al is None:
                continue
            if not al.get("started"):
                if r["status"] == "none":                    # 가장 최근 백테스트는 학습할 게 없었음 → 더 앞의 실제 학습도 찾아 함께 보여 줌
                    r["when"] = str(d_.get("finished") or "")[5:16]
                    r["status"], r["detail"] = "ok", f"학습 안 함 — {al.get('why', '')}"
                    skip_note = r["detail"]
                continue
            if r["status"] == "none":
                r["when"] = str(d_.get("finished") or "")[5:16]
                skip_note = ""
            lp = BASE / "logs" / "run_ai_learn.log"
            t = _tail_text(lp, 4000) if lp.exists() else ""
            last = next((ln for ln in reversed(t.splitlines()) if ln.startswith("{")), "")
            if last:
                try:
                    j_ = json.loads(last)
                    if j_.get("ok"):
                        v_ = j_.get("validation") or {}
                        r["status"] = "ok"
                        r["detail"] = (f"새 전략 {len(j_.get('learned') or [])}개 학습 → {j_.get('engines')}전략"
                                       + (f" · 검증 AI {v_.get('ai')} vs v2 {v_.get('v2')}%p" if v_ else ""))
                    elif j_.get("busy"):
                        r["status"], r["detail"] = "ok", "다른 학습이 진행 중이라 건너뜀"
                    else:
                        r["status"], r["detail"] = "fail", f"실패 — {str(j_.get('why'))[:120]}"
                    r["took"] = f"{int((lp.stat().st_mtime - jp.stat().st_mtime) // 60)}분" if lp.exists() else ""
                except Exception:
                    r["status"], r["detail"] = "fail", "결과를 읽지 못함 — 로그 확인"
            elif not lp.exists():
                if age_days(jp.stat().st_mtime) < 0.25:
                    r["status"], r["detail"] = "run", f"학습표 만들기·학습 준비 중(새 전략 {al.get('n_new')}개)"
                else:
                    # [2026-12-07] 오래된 로그가 정리돼 지워진 것 — 종전엔 '끝 표시 없음 → 실패'로 떠
                    #   11-04 의 정상 학습이 12-07 에 빨간 '실패'로 보였다(실패가 아니라 기록이 없을 뿐).
                    r["status"] = "ok" if skip_note else "none"
                    r["detail"] = "기록 정리됨 — 로그가 지워져 결과 확인 불가"
            elif age_days(lp.stat().st_mtime) < 0.25:
                r["status"], r["detail"] = "run", f"학습표 만들기·학습 중(새 전략 {al.get('n_new')}개)"
            else:
                r["status"], r["detail"] = "fail", "끝 표시 없음 — 로그 확인"
            if skip_note:
                r["detail"] = f"{skip_note} · 마지막 실제 학습 {str(d_.get('finished') or '')[5:16]}: {r['detail']}"
            break
    except Exception:
        pass
    rows.append(r)

    # 4) 토요일 촘촘 탐색(§87·88)
    r = {"name": "토요일 강도·손절·익절 촘촘 탐색", "next": _next_weekly(5, 2, 0, now), "status": "none",
         "when": "-", "detail": "결과 없음", "took": "", "log": ""}
    sl = sorted(fin_logs.glob("setting_sweep_*.log"))
    swj = BASE / "db" / "setting_sweep.json"
    if swj.exists():
        try:
            sw = json.loads(swj.read_text(encoding="utf-8"))
            E_ = sw.get("engines") or {}
            nerr = sum(1 for v in E_.values() if v.get("error"))
            nrec = sum(1 for v in E_.values() for f in (v.get("families") or {}).values()
                       if isinstance(f, dict) and f.get("status") == "권장")
            r["when"] = str(sw.get("generated") or "")[5:16]
            r["took"] = f"{int((sw.get('sec') or 0) // 60)}분"
            r["detail"] = f"{len(E_)}전략{' · 촘촘' if sw.get('fine') else ''} · 권장 {nrec}건" + (f" · 실패 {nerr}전략" if nerr else "")
            r["status"] = "fail" if nerr and nerr == len(E_) else ("stale" if age_days(swj.stat().st_mtime) > 8 else "ok")
            if r["status"] == "stale":
                r["detail"] += " · 8일 넘게 안 돎"
        except Exception:
            r["status"], r["detail"] = "fail", "결과 파일을 읽지 못함"
    if sl:
        lp = sl[-1]
        r["log"] = str(lp)
        t = _tail_text(lp, 3000)
        if "setting sweep end" not in t and age_days(lp.stat().st_mtime) < 0.5:
            r["status"], r["detail"] = "run", f"진행 중(로그 {fmt(lp.stat().st_mtime)}) · 이전: {r['detail']}"
        elif re.search(r"setting sweep end rc=(?!0)\d+", t):
            r["status"], r["detail"] = "fail", "실패(rc≠0) — 로그 확인 · 이전 결과: " + r["detail"]
    rows.append(r)

    # 5) 강도 v2 주간 학습(파이프라인 [7])
    r = {"name": "강도 v2 학습(전략별)", "next": _next_weekly(6, 3, 0, now) + " (파이프라인 [7] · 수동 [강도 v2 학습])", "status": "none",
         "when": "-", "detail": "모델 없음", "took": "", "log": str(BASE / "db" / "strength_v2")}
    try:
        import strength_model as SM
        engs = SM.configured_engines()          # [§93] 모의계좌 + 강도매매 탭(v2) 전략
        ms = [(e_, (BASE / "db" / "strength_v2" / f"{e_}.json")) for e_ in engs]
        have = [(e_, p_.stat().st_mtime) for e_, p_ in ms if p_.exists()]
        miss = [e_ for e_, p_ in ms if not p_.exists()]
        if have:
            oldest = min(t_ for _, t_ in have)
            r["when"] = fmt(max(t_ for _, t_ in have))
            r["detail"] = f"쓰는 전략 {len(have)}/{len(engs)}개 모델 · 가장 오래된 것 {fmt(oldest)}" + (f" · 없음: {', '.join(miss)}" if miss else "")
            r["status"] = "stale" if age_days(oldest) > 8 else ("fail" if miss else "ok")
    except Exception:
        pass
    rows.append(r)

    # [§137] 합친 계좌 촘촘 탐색(본계좌 · 일요일 파이프라인 [12])
    r = {"name": "합친 계좌 촘촘 탐색(본계좌 · 보유×손절×익절 1%)", "next": _next_weekly(6, 3, 0, now) + " (파이프라인 [12])",
         "status": "none", "when": "-", "detail": "결과 없음", "took": "", "log": str(BASE / "logs" / "run_combo_exit_sweep.log")}
    try:
        rs = sorted((BASE / "results").glob("combo_exit_sweep_real_*.json"), key=lambda p_: p_.stat().st_mtime)
        if rs:
            d_ = json.loads(rs[-1].read_text(encoding="utf-8"))
            rows_ = d_.get("rows") or []
            n_adv = sum(1 for x in rows_ if x.get("status") == "권장")
            C_ = d_.get("combined") or {}
            r["when"] = str(d_.get("made") or "")[5:16]
            r["took"] = f"{int(d_.get('min') or 0)}분"
            r["detail"] = (f"{len(rows_)}전략 · {d_.get('slots')}칸 공유 · 권장 {n_adv}개 · 계좌 연 {((C_.get('cur') or {}).get('cagr'))}%"
                           f" → {((C_.get('final') or {}).get('cagr'))}%" + (f" · 해마다 {C_.get('wf_wins')}" if C_.get("wf_wins") else ""))
            r["status"] = "stale" if age_days(rs[-1].stat().st_mtime) > 8 else "ok"
        p_ = _RUN_PROCS.get("combo_exit_sweep")
        if p_ is not None and p_.poll() is None:
            r["status"], r["detail"] = "run", "진행 중 · 이전: " + r["detail"]
    except Exception:
        pass
    rows.append(r)
    return {"rows": rows, "now": now.strftime("%Y-%m-%d %H:%M")}


def get_ai_model_info():
    """[§85] 개선 AI 모델 요약 — 학습일·표본·전략별 검증·지표 중요도(분위표 ref 는 빼고)."""
    try:
        if str(BASE) not in sys.path:
            sys.path.insert(0, str(BASE))
        import ai_model as AIM
        m = AIM.meta_info()
    except Exception as e:
        return {"error": f"{type(e).__name__}: {str(e)[:120]}"}
    if not m:
        return {"missing": True}
    try:
        from factor_scorer import FEATURE_META
    except Exception:
        FEATURE_META = {}
    try:                                             # [§97] 가격·거래 피처 한글 이름
        from ai_features import LABELS as _PF_LABELS
    except Exception:
        _PF_LABELS = {}
    imp = sorted(((k, v) for k, v in (m.get("importance") or {}).items() if not k.startswith("e_")), key=lambda kv: -kv[1])
    tot = sum(v for _, v in imp) or 1.0
    age = None
    try:
        age = (datetime.now() - datetime.strptime(m.get("trained", ""), "%Y-%m-%d %H:%M")).days
    except Exception:
        pass
    return {"trained": m.get("trained"), "age_days": age, "data_max": m.get("data_max"), "n_total": m.get("n_total"),
            "engines": m.get("engines") or [], "n": m.get("n") or {}, "validation": m.get("validation"),
            "since": getattr(AIM, "SINCE", None),
            "ensemble": m.get("ensemble"),
            "importance": [{"feat": k, "label": (FEATURE_META.get(k) or (_PF_LABELS.get(k, k),))[0],
                            "share": round(v / tot * 100, 1)} for k, v in imp]}


def get_ai_status():
    out = {}
    db_info = {}
    if DB_PATH.exists():
        db_info["size_mb"] = round(DB_PATH.stat().st_size / 1_000_000, 1)
        for tbl, q in {
            "korea_stocks":    "SELECT COUNT(*), MAX(date) FROM korea_stocks",
            "usa_stocks":      "SELECT COUNT(*), MAX(date) FROM usa_stocks",
            "supply_demand":   "SELECT COUNT(*), MAX(date) FROM supply_demand",
            "macro_indicators":"SELECT COUNT(*), MAX(date) FROM macro_indicators",
            "credit_balance":  "SELECT COUNT(*), MAX(date) FROM credit_balance",
            "news":            "SELECT COUNT(*), MAX(pubDate) FROM news",
        }.items():
            rows = safe_db(q)
            db_info[tbl] = {"count": int(rows[0][0] or 0), "latest": str(rows[0][1] or "")} if rows and rows[0][0] else {"count": 0, "latest": ""}
        dart = safe_db("SELECT COUNT(*) FROM news WHERE source='DART'")
        db_info["news_dart"] = int(dart[0][0]) if dart else 0
    else:
        db_info["error"] = "stock.db not found"
    out["db"] = db_info

    model_info = {}
    if MODEL_JSON.exists():
        mtime = datetime.fromtimestamp(MODEL_JSON.stat().st_mtime)
        model_info["last_trained"] = mtime.strftime("%Y-%m-%d %H:%M")
        model_info["age_days"] = (datetime.now() - mtime).days
    if FEAT_CSV.exists():
        try: model_info["feature_count"] = int(len(pd.read_csv(FEAT_CSV)))
        except Exception: pass
    # [§85] 옛 'AUC' 칸(수집 로그 정규식)은 뺐다 — 옛 모델 기록은 레지스트리 표에 test AUC 로 남아 있다.
    out["model"] = model_info
    out["ai_model"] = get_ai_model_info()          # [§85] 개선 AI

    ic_info = {}
    try:
        if str(BASE) not in sys.path: sys.path.insert(0, str(BASE))
        from factor_scorer import FEATURE_META
        scorer = _get_scorer_cached()
        if scorer.ic_weights:
            sorted_w = sorted(scorer.ic_weights.items(), key=lambda x: abs(x[1]), reverse=True)
            ic_info["weights"] = [{"feat": f, "label": FEATURE_META.get(f,(f,))[0], "ic": round(v,4)} for f,v in sorted_w]
            ic_info["count"] = int(len(scorer.ic_weights))
        else:
            ic_info["error"] = "No IC weights"
    except Exception as e:
        ic_info["error"] = str(e)[:120]
    out["ic"] = ic_info

    week_ago = (datetime.now() - timedelta(days=7)).strftime("%Y%m%d")
    sent_rows = safe_db("SELECT sentiment, COUNT(*) FROM news WHERE pubDate >= ? GROUP BY sentiment", (week_ago,))
    if sent_rows:
        sentiment = {"positive": 0, "negative": 0, "neutral": 0}
        for raw_key, cnt in sent_rows:
            sentiment[_norm_sent(raw_key)] += cnt
        out["news"] = {"week_total": sum(sentiment.values()), "sentiment": sentiment}
    else:
        out["news"] = {"week_total": 0, "sentiment": {}}
    recent = safe_db("SELECT ticker, title, sentiment, pubDate, source FROM news ORDER BY pubDate DESC LIMIT 15")
    out["news"]["recent"] = [{"ticker": r[0] or "", "title": str(r[1] or "")[:65], "sentiment": _norm_sent(r[2]), "date": str(r[3] or "")[:10], "source": r[4] or ""} for r in recent]
    return out


def get_training_stats():
    out = {"available": False}
    if not HISTORY_CSV.exists():
        out["error"] = "trades_history_v3.csv not found"; return out
    try:
        df = _load_trades_cached()
        out["available"] = True
        out["total_rows"] = int(len(df))
        date_col = next((c for c in ["date","entry_date"] if c in df.columns), None)
        if date_col:
            out["date_min"] = str(df[date_col].min())
            out["date_max"] = str(df[date_col].max())
        feat_cols = [c for c in df.columns if c not in _META_COLS]
        out["feature_count"] = int(len(feat_cols))
        nan_rates = []
        for c in feat_cols:
            na_sum = int(df[c].isna().sum())
            nan_rates.append({"feat": c, "nan_pct": round(na_sum/len(df)*100,1), "filled": int(len(df)-na_sum)})
        nan_rates.sort(key=lambda x: x["nan_pct"], reverse=True)
        out["features"] = nan_rates
        if "strategy" in df.columns:
            sc = df["strategy"].value_counts().head(10)
            out["strategies"] = [{"name": str(k), "count": int(v)} for k,v in sc.items()]
    except Exception as e:
        out["error"] = str(e)[:120]
    return out


# ── AI scoring constants ────────────────────────────────────────────────────
# 추론 피처 순서 — feature_spec 단일 출처에서만 가져온다(2026-06-29 단일화).
#   사본을 두지 않는다: 사본은 반드시 표류하고, 표류한 사본은 조용한 오답을 만든다.
try:
    from feature_spec import FALLBACK_MODEL_ORDER as _AI_FEAT_ORDER
except Exception:
    # [2026-08-20] 하드코딩 사본을 제거했다. 종전 폴백은 정본(FALLBACK_MODEL_ORDER 32개)과
    # 이미 어긋난 24개였고(for_hold_ratio/for_ratio_chg20 누락 + 전략 원-핫 9개 중 3개만),
    # 하필 그 길이가 현재 학습 차원(24)과 같아 **차원은 맞는데 피처가 다른** 상태로 추론이
    # 통과할 수 있었다 — 차원 불일치는 예외로 드러나지만 이건 조용한 오답이 된다.
    # feature_spec 단일 출처를 못 읽으면 AI 점수를 포기하는 편이 안전하다.
    # (2026-06-29 단일화의 취지가 바로 이 사본 표류를 없애는 것이었다.)
    _AI_FEAT_ORDER = []
_AI_FEAT_LABELS = {
    "vix":           ("서프라이즈안정", +1),  # VIX 낮음=좋음
    "vix_chg_5d":    ("공포지수상승",     -1),
    "kospi_ret_20d": ("시장상승충",           +1),
    "sox_ret_5d":    ("반도체강세",           +1),
    "usdkrw_chg_5d": ("강달러압박",           -1),
    "for_net5_db":   ("외국인순매수",     +1),
    "ins_net5_db":   ("기관순매수",           +1),
    "for_5d":        ("외국인매수",           +1),
    "ins_5d":        ("기관매수",                 +1),
    "rsi14":         ("RSI과매수",                    -1),
    "atr_pct":       ("고변동성",                 -1),
    "vol_ratio":     ("거래량급증",           +1),
    "tv_ratio":      ("거래대금급증",     +1),
    "news_sent_7d":  ("뉴스긍정",                +1),
    "macd_hist_db":  ("MACD상승",                        +1),
    "bb_pct_db":     ("볼린저상단",          -1),
}
_ai_model_cache = [None, ""]   # [model, date_str]


def _load_ai_feat_order():
    """학습된 모델의 실제 피처 순서 — feature_spec 단일 출처에서 로드(없으면 폴백).
    추론 피처셋을 학습과 일치시켜 XGBoost feature_names·차원 불일치(→ 조용히 빈
    AI점수)를 막는다. feature_spec import 실패 시 _AI_FEAT_ORDER 로 폴백."""
    try:
        from feature_spec import load_model_feature_order
        return load_model_feature_order()
    except Exception:
        return list(_AI_FEAT_ORDER)


def _ai_score_signals(codes):
    """신호 종목 AI 대박확률 계산. 실패 시 빈 dict (graceful)."""
    if not codes:
        return {}
    try:
        import xgboost as xgb
        _use_xgb = True
    except ImportError:
        try:
            import joblib as _jl
            _use_xgb = False
        except ImportError:
            return {}

    today = datetime.today().strftime("%Y%m%d")
    model = _ai_model_cache[0]

    if _ai_model_cache[1] != today or model is None:
        if _use_xgb and MODEL_JSON.exists():
            try:
                m = xgb.Booster(); m.load_model(str(MODEL_JSON))
                _ai_model_cache[0], _ai_model_cache[1] = m, today
                model = m
            except Exception:
                return {}
        else:
            pkl_p = MODEL_JSON.with_suffix(".pkl")
            if not pkl_p.exists():
                return {}
            try:
                model = _jl.load(str(pkl_p))
                _ai_model_cache[0], _ai_model_cache[1] = model, today
            except Exception:
                return {}

    if model is None:
        return {}

    feat_order = _load_ai_feat_order()   # 학습된 실제 피처 순서(그룹탐색으로 가변)
    if not feat_order:
        # 피처 계약을 확정하지 못하면 추론하지 않는다 — 틀린 확률보다 빈 값이 낫다.
        return {}
    codes_q = ",".join(f"'{c}'" for c in codes)

    # ── OHLCV + 기술지표 계산 ─────────────────────────────────────────────
    rows = safe_db(
        f"SELECT date,code,close,high,low,volume,trading_value,market_cap "
        f"FROM korea_stocks WHERE code IN ({codes_q}) ORDER BY date"
    )
    if not rows:
        return {}
    df = pd.DataFrame(rows, columns=["date","code","close","high","low",
                                     "volume","trading_value","market_cap"])
    df["code"] = df["code"].astype(str).str.zfill(6)
    for col in ["close","high","low","volume","trading_value","market_cap"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.sort_values(["code","date"])

    delta = df.groupby("code")["close"].diff()
    gain, loss = delta.clip(lower=0), (-delta).clip(lower=0)
    ag = gain.groupby(df["code"]).transform(lambda x: x.ewm(alpha=1/14, adjust=False).mean())
    al = loss.groupby(df["code"]).transform(lambda x: x.ewm(alpha=1/14, adjust=False).mean())
    df["rsi14"] = 100 - 100 / (1 + ag / al.replace(0, np.nan))

    df["prev_c"] = df.groupby("code")["close"].shift(1)
    df["tr"] = np.maximum(df["high"]-df["low"],
                np.maximum((df["high"]-df["prev_c"]).abs(),(df["low"]-df["prev_c"]).abs()))
    atr = df.groupby("code")["tr"].transform(lambda x: x.ewm(alpha=1/14, adjust=False).mean())
    df["atr_pct"] = atr / df["close"].replace(0, np.nan) * 100

    vm20 = df.groupby("code")["volume"].transform(lambda x: x.shift(1).rolling(20,min_periods=10).mean())
    tm20 = df.groupby("code")["trading_value"].transform(lambda x: x.shift(1).rolling(20,min_periods=10).mean())
    df["vol_ratio"] = df["volume"] / vm20.replace(0, np.nan)
    df["tv_ratio"]  = df["trading_value"] / tm20.replace(0, np.nan)

    df["mcap_class"] = 3
    df.loc[df["market_cap"] >= 1e12, "mcap_class"] = 2
    df.loc[df["market_cap"] >= 1e13, "mcap_class"] = 1

    last_date = df["date"].max()
    ld = df[df["date"] == last_date].copy()
    ld["score_tv"] = ld["trading_value"].rank(ascending=False, method="min")
    score_map = ld.set_index("code")["score_tv"].to_dict()
    latest = df[df["date"] == last_date].set_index("code")

    # ── 수급 ─────────────────────────────────────────────────────────────
    ld_str = last_date[:10] if "-" in str(last_date) else f"{last_date[:4]}-{last_date[4:6]}-{last_date[6:]}"
    sd_rows = safe_db(
        f"SELECT code, SUM(foreign_net), SUM(inst_net) FROM supply_demand "
        f"WHERE code IN ({codes_q}) AND date >= date('{ld_str}','-7 days') GROUP BY code"
    )
    sd_map = {str(r[0]).zfill(6): (float(r[1] or 0), float(r[2] or 0)) for r in sd_rows}

    # ── 프로그램매매 5일 절단합 (factor_scorer prm_net_5d_raw 와 동일 정의, 2026-09-08) ─────
    # 신호일(ld_str) 이하 최근 5행, 음수 날은 0 절단, 5행 미만이면 결측. 테이블 없으면 safe_db 가 [] → NaN 유지.
    pt_rows = safe_db(
        f"SELECT ticker, prm_net_amt FROM ("
        f"  SELECT ticker, prm_net_amt, ROW_NUMBER() OVER (PARTITION BY ticker ORDER BY date DESC) rn "
        f"  FROM program_trading WHERE ticker IN ({codes_q}) AND date <= '{ld_str}' AND prm_net_amt IS NOT NULL"
        f") WHERE rn <= 5"
    )
    _pt_acc = {}
    for r in pt_rows or []:
        _pt_acc.setdefault(str(r[0]).zfill(6), []).append(float(r[1] or 0))
    pt_map = {c: sum(max(v, 0.0) for v in vs) for c, vs in _pt_acc.items() if len(vs) == 5}

    # ── 뉴스 ─────────────────────────────────────────────────────────────
    pw = (datetime.today()-timedelta(days=7)).strftime("%Y%m%d")
    nw_rows = safe_db(
        f"SELECT ticker, AVG(CAST(sentiment AS FLOAT)), COUNT(*) FROM news "
        f"WHERE ticker IN ({codes_q}) AND pubDate >= '{pw}' GROUP BY ticker"
    )
    nw_map = {str(r[0]).zfill(6): (float(r[1] or 0), int(r[2] or 0)) for r in nw_rows}

    # ── 매크로 ────────────────────────────────────────────────────────────
    mac_rows = safe_db(
        "SELECT indicator,close FROM macro_indicators "
        "WHERE date=(SELECT MAX(date) FROM macro_indicators)"
    )
    mac = {str(r[0]): float(r[1] or 0) for r in mac_rows}
    vix_val = mac.get("VIX", np.nan)

    def _mac_ret(ind, n):
        rs = safe_db(f"SELECT close FROM macro_indicators WHERE indicator='{ind}' "
                     f"ORDER BY date DESC LIMIT {n+1}")
        if len(rs) >= n+1:
            return (float(rs[0][0] or 0) / float(rs[n][0] or 1) - 1) * 100
        return 0.0

    vix_chg   = _mac_ret("VIX", 5)
    kospi_r20 = _mac_ret("KOSPI", 20)
    sox_r5    = _mac_ret("SOX", 5)
    usd_r5    = _mac_ret("USDKRW", 5)

    # ── 종목별 벡터 → 예측 ───────────────────────────────────────────────
    feat_vecs, code_list = [], []
    for code in [str(c).zfill(6) for c in codes]:
        if code not in latest.index:
            continue
        r = latest.loc[code]
        sd = sd_map.get(code, (np.nan, np.nan))
        nw = nw_map.get(code, (np.nan, 0))
        fv = {
            "rsi14":           float(r.get("rsi14", np.nan)),
            "atr_pct":         float(r.get("atr_pct", np.nan)),
            "vol_ratio":       float(r.get("vol_ratio", np.nan)),
            "tv_ratio":        float(r.get("tv_ratio", np.nan)),
            "for_5d":          np.nan,
            "ins_5d":          np.nan,
            "mcap_class":      float(r.get("mcap_class", 3)),
            "score_tv":        float(score_map.get(code, np.nan)),
            "news_sent_7d":    float(nw[0]),
            "news_cnt_7d":     float(nw[1]),
            "vix":             float(vix_val),
            "vix_chg_5d":      float(vix_chg),
            "sox_ret_5d":      float(sox_r5),
            "usdkrw_chg_5d":   float(usd_r5),
            "kospi_ret_20d":   float(kospi_r20),
            "for_net5_db":     float(sd[0]),
            "ins_net5_db":     float(sd[1]),
            "rsi_db":          float(r.get("rsi14", np.nan)),
            "macd_hist_db":    np.nan,
            "bb_pct_db":       np.nan,
            # 5일 절단합(백만원) / 당일 거래대금(원) — 학습 정의. 데이터·거래대금 없으면 NaN.
            "prm_net_5d_ratio": (pt_map[code] / float(r.get("trading_value"))
                                 if code in pt_map and float(r.get("trading_value") or 0) > 0
                                 else np.nan),
            "strat_h252_40":   0,
            "strat_h500_20":   0,
            "strat_h500_40_MKT": 1,
        }
        feat_vecs.append([fv.get(f, np.nan) for f in feat_order])
        code_list.append((code, fv))

    if not feat_vecs:
        return {}

    try:
        arr = np.array(feat_vecs, dtype=float)
        if _use_xgb:
            probs = model.predict(xgb.DMatrix(arr, feature_names=feat_order))
        else:
            probs = model.predict_proba(arr)[:, 1]
    except Exception:
        return {}

    results = {}
    for i, (code, fv) in enumerate(code_list):
        p = float(probs[i])
        pos, neg = [], []
        for feat, (label, direction) in _AI_FEAT_LABELS.items():
            val = fv.get(feat)
            if val is None or (isinstance(val, float) and (np.isnan(val) or val == 0)):
                continue
            if direction > 0 and val > 0:
                pos.append(label)
            elif direction < 0 and val > 0:
                neg.append(label)
        results[code] = {
            "bigwin_pct": round(p * 100, 1),
            "top_pos": pos[:2],
            "top_neg": neg[:2],
        }
    return results


def get_candidates():
    """
    매매 후보 종목:
      1. 오늘 신규 신호 (paper_signals.csv 에서 signal_date == today) → 내일 매수 예정
      2. 최근 랭킹 CSV 상위 종목 (오늘 없으면 최신 파일)
      3. 랭킹 종목 중 paper_signals.csv 에 이미 올라 있는 종목 표시
    """
    out = {"new_signals": [], "rankings": [], "rank_date": "", "new_signal_count": 0}
    today = datetime.today().strftime("%Y%m%d")

    # ── 기존 시그널 집합 (이미 신호 난 code 목록) ──
    existing_codes = set()
    _sv = _sig_view_csv()                          # [§157] 모의(안C)를 끝냈으면 본계좌 신호
    if _sv.exists():
        try:
            df = pd.read_csv(_sv, dtype={"code": str})
            df["code"] = df["code"].str.zfill(6)
            existing_codes = set(df["code"].tolist())
            # 오늘 신규 신호
            today_sigs = df[df["signal_date"].astype(str) == today]
            out["new_signal_count"] = int(len(today_sigs))
            out["new_signals"] = [
                {"code": str(r["code"]).zfill(6),
                 "name": str(r.get("name", "")),
                 "strategy": str(r.get("strategy", "") or ""),
                 "entry_price": float(r.get("entry_price_close", 0) or 0),
                 "target_exit": str(r.get("target_exit_date", "")),
                 "signal_date": str(r.get("signal_date", ""))}
                for _, r in today_sigs.iterrows()
            ]
            # AI 대박확률 보강 (모델 없으면 graceful skip)
            try:
                sig_codes = [s["code"] for s in out["new_signals"]]
                ai_scores = _ai_score_signals(sig_codes)
                for s in out["new_signals"]:
                    ai = ai_scores.get(s["code"], {})
                    s["ai_bigwin"] = ai.get("bigwin_pct")
                    s["ai_pos"] = ai.get("top_pos", [])
                    s["ai_neg"] = ai.get("top_neg", [])
            except Exception:
                pass
            # [§85] 개선 AI 점수(강도 기록 score_ai, 0~10) — 있으면 이것을 표시(옛 대박확률은 학습 중단된 모델)
            try:
                if out["new_signals"] and STRENGTH_LOG_CSV.exists():
                    _sl = pd.read_csv(STRENGTH_LOG_CSV, dtype={"code": str}, encoding="utf-8-sig",
                                      usecols=lambda c: c in ("signal_date", "code", "strategy", "score_ai"))
                    if "score_ai" in _sl.columns:
                        _sl = _sl[_sl["signal_date"].astype(str).str.replace("-", "") == today]
                        _sl["code"] = _sl["code"].astype(str).str.zfill(6)
                        _mp = {(c, st): v for c, st, v in zip(_sl["code"], _sl["strategy"].astype(str),
                                                              pd.to_numeric(_sl["score_ai"], errors="coerce")) if v == v}
                        for s_ in out["new_signals"]:
                            v = _mp.get((s_["code"], s_["strategy"]))
                            s_["score_ai"] = round(float(v), 2) if v is not None else None
            except Exception:
                pass
        except Exception as e:
            out["new_signals_error"] = str(e)[:60]

    # ── 최신 랭킹 CSV ──
    rank_dir = BASE / "data" / "rankings"
    if rank_dir.exists():
        rank_files = sorted(rank_dir.glob("*.csv"))
        if rank_files:
            latest_rank = rank_files[-1]
            out["rank_date"] = latest_rank.stem
            try:
                rdf = pd.read_csv(latest_rank, dtype={"code": str})
                rdf["code"] = rdf["code"].astype(str).str.zfill(6)
                # 각 종목에 "이미 신호" 여부 표시
                rows = []
                for _, r in rdf.head(30).iterrows():
                    code = str(r["code"]).zfill(6)
                    rows.append({
                        "rank": int(r.get("rank", 0)),
                        "code": code,
                        "name": str(r.get("name", "")),
                        "price": float(r.get("current_price", 0) or 0),
                        "change_pct": float(r.get("change_pct", 0) or 0),
                        "trading_value": int(r.get("trading_value", 0) or 0),
                        "in_signals": code in existing_codes,
                        "is_new_today": str(r.get("signal_date", "")) == today,
                    })
                out["rankings"] = rows
            except Exception as e:
                out["rank_error"] = str(e)[:60]
    return out


def get_file_meta():
    candidates = {
        "paper_signals.csv": PAPER_CSV, "trades_history_v3.csv": HISTORY_CSV,
        "meta_model_v4.json": MODEL_JSON, "meta_model_v4.features.csv": FEAT_CSV,
        "collect_*.log (최신)": _latest_log("collect_*.log"),
        "paper_*.log (최신)":   _latest_log("paper_*.log"),
        "db/kiwoom/snapshot.json": KIWOOM_DIR/"snapshot.json",
        "db/kiwoom/equity_history.csv": KIWOOM_DIR/"equity_history.csv",
    }
    out = []
    for label, p in candidates.items():
        if p.exists():
            st = p.stat()
            out.append({"name": label, "size_kb": round(st.st_size/1024,1), "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")})
        else:
            out.append({"name": label, "size_kb": 0, "mtime": "-"})
    return out


# ── 7. API routes ──────────────────────────────────────────────────────────────
def _json_safe(obj):
    """NaN/Inf → None 재귀 치환. 파이썬 json 은 NaN 을 'NaN' 으로 직렬화하는데
    이는 표준 JSON 이 아니라 브라우저 JSON.parse 가 거부 → 대시보드 전체 로드 실패.
    (PowerShell ConvertFrom-Json 은 허용해서 증상이 가려졌었음.)"""
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    if isinstance(obj, float):
        # NaN 은 자기 자신과 != , Inf 도 함께 걸러 null 로.
        if obj != obj or obj in (float("inf"), float("-inf")):
            return None
    return obj


@app.route("/api/all")
def api_all():
    df = request.args.get("date_from", "")
    dt = request.args.get("date_to", "")
    # 개별 getter 예외를 격리해 하나가 실패해도 전체 JSON 반환
    def _safe(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            import traceback
            print(f"[Dashboard] /api/all ERROR in {fn.__name__}: {e}", flush=True)
            traceback.print_exc()
            return {"error": str(e)[:200]}
    try:
        payload = {
            "ts":         datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "freshness":  _safe(get_freshness),
            "health":     _safe(get_health),
            "cheonok":    _safe(get_cheonok),
            "bt":         _safe(get_backtest_trades, df, dt),
            "sc":         _safe(get_strategy_compare),
            "lab":        _safe(get_strategy_lab),
            "sfull":      _safe(get_strategy_full),
            "mock":       _safe(get_kiwoom_mock, df, dt),
            "kis":        _safe(get_kis_mock, df, dt),
            "strength":   _safe(get_strength),
            "cutmon":     _safe(get_cut_monitor),
            "ai_paper":   _safe(get_ai_paper),
            "pvbt":       _safe(get_paper_vs_bt),
            "ai":         _safe(get_ai_status),
            "ai_registry": _safe(get_ai_registry),
            "ai_jobs":    _safe(get_ai_jobs_status),          # [§89] AI·탐색 작업 상태
            "train":      _safe(get_training_stats),
            "candidates": _safe(get_candidates),
            "files":      _safe(get_file_meta),
            "logs":       {"sch":  tail_log(_latest_log("collect_*.log"), 80),
                           "live": tail_log(_latest_log("paper_*.log"), 40)},
        }
        return jsonify(_json_safe(payload))
    except Exception as e:
        import traceback
        print(f"[Dashboard] /api/all FATAL: {e}", flush=True)
        traceback.print_exc()
        return jsonify({"error": str(e)[:300], "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}), 200

@app.route("/api/logs")
def api_logs():
    return jsonify({"sch": tail_log(_latest_log("collect_*.log"), 100),
                    "live": tail_log(_latest_log("paper_*.log"), 50)})


@app.route("/api/logfiles")
def api_logfiles():
    """logs/ 의 모든 .log 파일 목록(최신순) — 수동실행 run_*.log 포함."""
    out = []
    try:
        for p in LOG_DIR.glob("*.log"):
            try:
                st = p.stat()
                out.append({"name": p.name, "kb": round(st.st_size / 1024, 1),
                            "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%m-%d %H:%M")})
            except Exception:
                pass
        out.sort(key=lambda x: x["mtime"], reverse=True)
    except Exception as e:
        return jsonify({"files": [], "error": str(e)[:80]})
    return jsonify({"files": out})


ANALYSIS_DIR = BASE / "analysis"     # [§116] 분석 기록(날짜별 .md) — results/ 는 git 제외라 따로 둠


def _analysis_meta(p):
    """분석 기록 파일 → {name, title, summary, mtime, kb}. 제목 = 첫 '# ' 줄, 요약 = 첫 '> ' 줄."""
    title, summary = p.stem, ""
    try:
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines()[:40]:
            t = line.strip()
            if t.startswith("# ") and title == p.stem:
                title = t[2:].strip()
            elif t.startswith("> ") and not summary:
                summary = t[2:].strip()
            if title != p.stem and summary:
                break
    except Exception:
        pass
    st = p.stat()
    return {"name": p.name, "title": title, "summary": summary[:300], "kb": round(st.st_size / 1024, 1),
            "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")}


@app.route("/api/analysis_notes")
def api_analysis_notes():
    """[§116] 데이터+로그 탭 '분석 기록' — analysis/*.md 목록(파일명 = 날짜_주제, 최신순)."""
    try:
        files = sorted(ANALYSIS_DIR.glob("*.md"), key=lambda p: p.name, reverse=True)
        return jsonify({"notes": [_analysis_meta(p) for p in files]})
    except Exception as e:
        return jsonify({"notes": [], "error": str(e)[:80]})


@app.route("/api/analysis_note/<name>")
def api_analysis_note(name):
    """분석 기록 본문. 파일명만 허용(경로탈출 차단)."""
    if "/" in name or "\\" in name or ".." in name or not name.endswith(".md"):
        return jsonify({"name": name, "content": "", "error": "잘못된 파일명"}), 400
    p = ANALYSIS_DIR / name
    if not p.exists() or p.parent.resolve() != ANALYSIS_DIR.resolve():
        return jsonify({"name": name, "content": "", "error": "파일 없음"}), 404
    return jsonify({"name": name, "content": p.read_text(encoding="utf-8", errors="replace")[:300_000]})


@app.route("/api/logfile/<name>")
def api_logfile(name):
    """선택한 로그 파일의 '전체' 내용(최대 ~500KB). 경로탈출 차단."""
    # 파일명만 허용(디렉토리 구분자/.. 차단)
    if "/" in name or "\\" in name or ".." in name or not name.endswith(".log"):
        return jsonify({"name": name, "content": "", "error": "잘못된 파일명"}), 400
    p = LOG_DIR / name
    if not p.exists() or p.parent.resolve() != LOG_DIR.resolve():
        return jsonify({"name": name, "content": "", "error": "파일 없음"}), 404
    try:
        raw = p.read_bytes()
        truncated = len(raw) > 500_000
        raw = raw[-500_000:]
        # [2026-07-21] 조각 경계에서 양쪽 디코드가 실패해 전체가 물음표가 되던 버그 —
        # 파일 선두 기준으로 인코딩을 판정한 뒤 조각을 replace 디코드(_decode_log).
        txt = _decode_log(raw, p)
        if truncated:
            txt = "...(앞부분 생략 — 최근 500KB만 표시)...\n" + txt
        return jsonify({"name": name, "content": txt, "kb": round(p.stat().st_size / 1024, 1)})
    except Exception as e:
        return jsonify({"name": name, "content": "", "error": str(e)[:80]})

@app.route("/api/marketgrid")
def api_marketgrid():
    """장중시황 2x6 그리드(market_grid.py 생성, 키움 순위) — 코스피·코스닥별 6지표."""
    p = BASE / "db" / "kiwoom" / "market_grid.json"
    if not p.exists():
        return jsonify({"markets": {}, "updated": None})
    try:
        return jsonify(json.loads(p.read_text(encoding="utf-8")))
    except Exception as e:
        return jsonify({"markets": {}, "error": str(e)[:80]})


@app.route("/api/preview")
def api_preview():
    """장중 잠정 예비후보(intraday_preview.py 생성) — 정보용, 매매 트리거 아님."""
    p = BASE / "db" / "kiwoom" / "intraday_preview.json"
    if not p.exists():
        return jsonify({"items": [], "updated": None})
    try:
        return jsonify(json.loads(p.read_text(encoding="utf-8")))
    except Exception as e:
        return jsonify({"items": [], "error": str(e)[:80]})


@app.route("/api/intraday")
def api_intraday():
    """장중 시황 캐시 반환 — intraday_monitor.py 가 생성한 JSON 파일을 서빙."""
    if not INTRADAY_CACHE.exists():
        return jsonify({
            "error": "intraday_monitor.py 를 먼저 실행하세요 (또는 스케줄러 등록)",
            "data": None,
            "updated_at": None,
        })
    try:
        data = json.loads(INTRADAY_CACHE.read_text(encoding="utf-8"))
        return jsonify(data)
    except Exception as e:
        return jsonify({"error": str(e)[:80], "data": None})


@app.route("/api/intraday/refresh", methods=["POST"])
def api_intraday_refresh():
    """intraday_monitor.run() 즉시 실행 후 최신 캐시 반환."""
    if not _same_origin_action(request):          # CSRF 차단(2026-09-04)
        return jsonify({"error": "대시보드 페이지에서만 실행할 수 있습니다"}), 403
    try:
        import intraday_monitor
        intraday_monitor.run()
    except Exception as e:
        import traceback
        return jsonify({"error": str(e), "trace": traceback.format_exc()[-500:]}), 500
    if not INTRADAY_CACHE.exists():
        return jsonify({"error": "캐시 파일 없음", "data": None})
    try:
        data = json.loads(INTRADAY_CACHE.read_text(encoding="utf-8"))
        return jsonify(data)
    except Exception as e:
        return jsonify({"error": str(e)[:80]})


@app.route("/api/paper")
def api_paper():
    """Full paper_signals.csv list."""
    if not PAPER_CSV.exists():
        return jsonify({"total": 0, "rows": []})
    try:
        df = pd.read_csv(PAPER_CSV, dtype={"code": str})
        df["code"] = df["code"].str.zfill(6)
        rows = []
        for _, r in df.iterrows():
            rec = {}
            for c in df.columns:
                v = r[c]
                rec[c] = "" if (isinstance(v, float) and np.isnan(v)) else (str(v) if not isinstance(v, (int, str, float)) else v)
            rows.append(rec)
        return jsonify({"total": len(rows), "rows": rows})
    except Exception as e:
        return jsonify({"total": 0, "rows": [], "error": str(e)[:80]})


# ── 9. 수동 실행 API (dashboard.html 제어판용) ───────────────────────────────────
import subprocess as _sp

_VENV_PYTHON = str(BASE / ".venv" / "Scripts" / "python.exe")
if not Path(_VENV_PYTHON).exists():
    _VENV_PYTHON = sys.executable   # fallback — 현재 인터프리터

_NO_WIN = getattr(_sp, "CREATE_NO_WINDOW", 0x08000000)   # Windows 콘솔창 숨김

# Stock_AI_Project 수집기(개별 수동실행용) — 자체 venv + cwd 필요.
_STOCK_AI_DIR = BASE.parent / "Stock_AI_Project"
_STOCK_AI_PY  = str(_STOCK_AI_DIR / "venv" / "Scripts" / "python.exe")
if not Path(_STOCK_AI_PY).exists():
    _STOCK_AI_PY = _VENV_PYTHON   # fallback

_RUN_TASKS = {
    "live_signal":   [_VENV_PYTHON, str(BASE / "live_signal.py")],
    "paper_tracker": [_VENV_PYTHON, str(BASE / "paper_tracker.py")],
    "kiwoom_buy":    [_VENV_PYTHON, str(BASE / "kiwoom_trader.py"), "buy"],
    "kiwoom_sell":   [_VENV_PYTHON, str(BASE / "kiwoom_trader.py"), "sell"],
    "kiwoom_status": [_VENV_PYTHON, str(BASE / "kiwoom_trader.py"), "status"],
    "real_status":   [_VENV_PYTHON, str(BASE / "kiwoom_trader.py"), "status"],   # [§96] 본계좌 잔고 조회(연결 확인, 주문 없음)
    # [§109] 본계좌 수동 매수·매도 — 09:00·15:21 자동 실행이 실패했을 때 되살리기용(모의 '키움 매수/매도'와 같은 명령, 본계좌 프로필)
    "real_buy":      [_VENV_PYTHON, str(BASE / "kiwoom_trader.py"), "buy"],
    "real_sell":     [_VENV_PYTHON, str(BASE / "kiwoom_trader.py"), "sell"],
    # [§132] 본계좌 신호 재검증 — 장중에 바꾼 본계좌 설정으로 오늘 신호를 다시 만들고, 지금 [본계좌 매수]를 누르면 살 종목을
    #   주문 없이 계산 → 텔레그램. 확인 뒤 [본계좌 매수]. 주문·원장 변경 없음.
    "real_signal_check": [_VENV_PYTHON, str(BASE / "real_signal_check.py")],
    # [§110] 매매 예고 텔레그램(주문 없음) — 평소엔 작업 스케줄러가 15:10·20:30 자동(§154). 시간이 안 맞으면 스크립트가 이유를 남기고 끝냄
    "trade_plan_evening":  [_VENV_PYTHON, str(BASE / "trade_plan.py"), "evening"],
    "trade_plan_preclose": [_VENV_PYTHON, str(BASE / "trade_plan.py"), "preclose"],
    "kis_signal":    [_VENV_PYTHON, str(BASE / "kis_live_signal.py")],   # [§157] KIS 모의 종료 — 실행해도 바로 끝남(버튼 없음)
    # [§157] 가상매매(강도·AI) 신호 + 가상 장부 재계산 — 18:31 작업과 같은 순서(신호 → ai_paper_trader)
    "virtual_signal": [_VENV_PYTHON, str(BASE / "virtual_signal.py"), "--with-paper"],
    "kis_daily":     [_VENV_PYTHON, str(BASE / "kis_trader.py"), "daily"],
    "kis_status":    [_VENV_PYTHON, str(BASE / "kis_trader.py"), "status"],
    "recheck":       [_VENV_PYTHON, str(BASE / "recollect_guard.py")],   # 구 recheck_collector.py 이름변경 반영
    # ── 데이터 수집 / AI 학습 / 전략 랩 (2026-06-20 추가) ──
    "backfill":      ["powershell", "-ExecutionPolicy", "Bypass", "-File",
                      str(BASE.parent / "Stock_AI_Project" / "run_backfill.ps1")],   # Stock_AI 수집기 일괄(자체 cwd/venv)
    "ai_dataset":    [_VENV_PYTHON, str(BASE / "make_trades_history_v3.py")],        # AI 학습 데이터셋 생성
    "ai_train":      [_VENV_PYTHON, str(BASE / "ai_model.py"), "--train"],           # [§85] 개선 AI 재학습(옛 meta_model_v4 는 학습 중단)
    "strength_v2":   [_VENV_PYTHON, str(BASE / "strength_model.py"), "--train"],     # [§93] 강도 v2 재학습(모의계좌 + 강도매매 탭 전략)
    "setting_sweep": [_VENV_PYTHON, str(BASE / "setting_sweep.py"), "--fine"],       # [§87·88] 강도·손절·익절 촘촘 탐색(1~2시간)
    "ai_pipeline":   ["cmd", "/c", str(BASE / "run_ai_pipeline.bat"), "auto"],       # 주1회 경량 AI 갱신(수집→데이터셋→학습, 게이팅)
    "strategy_lab":  [_VENV_PYTHON, str(BASE / "strategy_lab.py")],                  # 전략 랩 forward 집계
    "strategy_full": [_VENV_PYTHON, str(BASE / "strategy_engine.py"), "--full"],     # 전 전략 과거 백테스트(진짜 지표, 20~30분)
    "preview":       [_VENV_PYTHON, str(BASE / "intraday_preview.py")],              # 장중 잠정 예비후보
    "market_grid":   [_VENV_PYTHON, str(BASE / "market_grid.py")],                   # 장중시황 2x6 그리드(키움)
    "daily_summary": [_VENV_PYTHON, str(BASE / "daily_summary.py")],                  # 텔레그램 하루요약 수동 전송
    "watchdog":      [_VENV_PYTHON, str(BASE / "watchdog.py")],                       # 조용한 실패 감지 → 텔레그램(수동 점검)
    "kis_stopcheck": [_VENV_PYTHON, str(BASE / "kis_trader.py"), "stopcheck"],        # KIS 장중 손절 모니터
    # ── 개별 데이터 수집기 (정체분만 콕 집어 수동수집 — Stock_AI venv/cwd) ──
    "supply_demand": [_STOCK_AI_PY, "-m", "src.collector.supply_demand"],            # 외국인/기관 수급(KIS)
    "macro":         [_STOCK_AI_PY, "-m", "src.collector.macro"],                    # 거시지표(NASDAQ/VIX/환율)
    "credit":        [_STOCK_AI_PY, "-m", "src.collector.kiwoom_extra",
                      "--backfill", "--since", "{SINCE45}", "--force"],              # 신용/대차(키움) — 날짜는 누를 때 계산
                      # --force: 수집기의 '주말 전용' 가드 우회 — 수동 버튼은 사용자가 시점을
                      # 직접 고르는 것이므로 평일에도 동작(2026-07-06). 매매창(09:00~05·15:20~30)
                      # 밖 실행 권장은 버튼 안내 그대로 유지.
    "after_market":  [_VENV_PYTHON, str(BASE / "after_market.py")],                  # 시간외 등락률 → stock.db 누적
    # ── [2026-10-26 §77] 워치독이 감시하는데 수동 버튼이 없던 데이터 4종(스케줄러와 같은 명령) ──
    "indicators":    [_STOCK_AI_PY, "run_pipeline.py", "--step", "indicators"],        # 기술지표(korea_indicators) 전 섹터 재계산(45~90분)
    "program":       [_STOCK_AI_PY, "-m", "src.collector.kiwoom_program",
                      "--since", "{SINCE30}", "--force"],                            # 프로그램매매(키움 ka90013) 30일 공백
    "foreign_ratio": [_STOCK_AI_PY, "foreign_ratio_collector.py", "--backfill"],     # 외국인 지분율(KRX) 미수집 날짜
    "news":          [_STOCK_AI_PY, "-m", "src.processor.news", "historical", "all"],  # 뉴스/공시(DART) 전 섹터
    # ── [2026-12-07] 6/30~ 계좌 재현(국내 전체) — 백테스트 탭 패널. 코스닥/코스피 비교 작업(①②)은 통합 결정으로 없앰 ──
    "universe_replay": [_VENV_PYTHON, str(BASE / "universe_replay.py")],               # 6/30~ 계좌 규칙 재현
    # [2026-12-08] 개선 AI 학습 방법 비교(같은 날 순위·최근 가중·실제 규칙 정답) — 모델은 안 바꾸고 결과만(1~2시간)
    "ai_experiment": [_VENV_PYTHON, str(BASE / "ai_experiment.py")],
    # [§117] 날 단위 변형만(날 단위 피처·목표) — 지금 AI·강도 v2 와 같은 날 효과 + ③ 칸 시뮬(3칸·점수≥5)로 비교
    "ai_experiment_day": [_VENV_PYTHON, str(BASE / "ai_experiment.py"), "--variants", "dayfeat,daytgt,stratmom,daymom"],   # [§123] +전략 컨디션
    # [§107] 같은 실험을 다른 씨앗(100~102)·더 긴 기간(2019~)·최근 12개월로 — 첫 결과가 운인지 확인
    "ai_experiment_alt": [_VENV_PYTHON, str(BASE / "ai_experiment.py"), "--seed-base", "100", "--from", "2019",
                          "--recent-months", "12"],
    # [2026-12-08] '전략별 곡선' 탭 — 모든 전략 × (강도 v2 / 개선 AI) 최대 N종목 자본 곡선(기간·종목 수는 화면에서)
    "strategy_curves": [_VENV_PYTHON, str(BASE / "strategy_curves.py")],
    # [§112] 본계좌 전략마다 보유일 × 손절 × 익절 함께 탐색(지금 기준 점수·칸 수 그대로, 해마다 검증) — 결과만, 설정은 안 바꿈
    "real_exit_sweep": [_VENV_PYTHON, str(BASE / "real_exit_sweep.py")],
    # [§137] 합친 계좌 촘촘 탐색 — 전략마다 보유 5~25일 × 손절 −30~−1% × 익절 +1~+30%(1%). 기본 = 본계좌 설정,
    #   names·slots 를 주면 백테스트 탭에서 고른 전략. 결과·분석 기록·AI 실험 'sweep' 정답만, 설정은 안 바꿈.
    "combo_exit_sweep": [_VENV_PYTHON, str(BASE / "combo_exit_sweep.py")],
    # [§118] 모든 전략 보유일 × 손절 × 익절 추천 → db/exit_reco.json(본계좌 설정에서 전략 고르면 요약) — 몇 시간, 토요일 13:00 자동
    "exit_reco": [_VENV_PYTHON, str(BASE / "real_exit_sweep.py"), "--all"],
    # [§119] 갭 필터 검증 — 아침 시가가 전날 종가보다 크게 다르면 안 사는 규칙이 도움이 되나(본계좌 전략, 수 분)
    "gap_check": [_VENV_PYTHON, str(BASE / "gap_check.py")],
}

# [2026-10-26 §77] 증권사 API 키를 쓰는 수집 — 매매가 도는 시간(장전 예열·09:00 매수·15:05 손절·15:21 만기)에 누르면
# 같은 키로 동시에 호출돼 서로 실패한다(10-22 07:14 신용 버튼 → 09:02~09:15 '네트워크 실패' 146건, 키움 토큰 재발급은
# 트레이더 토큰도 무효로 만들 수 있음). 이 시간엔 버튼을 막고 이유를 알려 준다.
# [§96] market_grid·real_status 추가 — 키움 데이터키(=실서버 키)를 쓰는데, 같은 키로 본계좌 자동매매가 09:00·15:21 에 돈다
# [2026-12-07] ai_pipeline 추가 — 2단계 수집(run_backfill)이 KIS 모의 키로 수급을 부른다. 12-07 14:26 에 눌려
#   15:05 손절·15:21 만기 매도와 겹칠 뻔했다(개별 '수급' 버튼은 막히는데 파이프라인 버튼은 열려 있던 구멍).
_BROKER_TASKS = {"backfill", "supply_demand", "credit", "program", "after_market", "recheck", "market_grid", "real_status",
                 "ai_pipeline", "real_buy", "real_sell", "real_signal_check"}
_RUN_ENV = {"real_status": {"KIWOOM_PROFILE": "real"},   # [§96] 작업별 환경변수(본계좌 프로필)
            "real_buy": {"KIWOOM_PROFILE": "real"}, "real_sell": {"KIWOOM_PROFILE": "real"},
            "real_signal_check": {"KIWOOM_PROFILE": "real"}}   # [§132] 스크립트가 신호 단계엔 프로필을 빼고, 예정 계산에만 씀
# [§109] 본계좌 작업은 서로 동시에 안 돈다(같은 원장·같은 키) · 주문 버튼은 정규장(거래일 09:00~15:30)에만 —
#   자동매매 시간(08:40~09:25·15:00~15:45, _TRADE_WINDOWS)도 막히므로 실제로 누를 수 있는 건 09:25~15:00.
_REAL_TASKS = {"real_status", "real_buy", "real_sell", "real_signal_check"}
_REAL_ORDER_TASKS = {"real_buy", "real_sell"}
_REAL_HOURS_TASKS = _REAL_ORDER_TASKS | {"real_signal_check"}   # [§132] 정규장에만 — 재검증은 '지금 살 종목'을 보는 것이라 장중에만 뜻이 있다
_REAL_ORDER_HOURS = ("0900", "1530")
_TRADE_WINDOWS = (("0840", "0925"), ("1500", "1545"))
# [2026-12-07] 계좌 재현 — 오래 걸리고(10~20분) 일봉 전체를 메모리에 올린다. 거래일 08:30~18:45 엔
#   08:30 KRX 수집·장중 매매·15:50 일봉 수집·18:30 신호 생성과 겹치므로 막는다.
_HEAVY_TASKS = {"universe_replay", "ai_experiment", "ai_experiment_alt", "ai_experiment_day", "strategy_curves",
                "real_exit_sweep", "exit_reco", "gap_check", "combo_exit_sweep"}
from market_calendar import HEAVY_WINDOW as _HEAVY_WINDOW   # [§134] 스크립트와 같은 값
# [§129·§130 2026-12-18] 무거운 작업은 모두 PC 안 파일만 읽는다(증권사·KRX 접속 없음 — 결과는 매매와 무관한 파일에만 씀).
#   그래서 막을 것은 '시작'이 매매·수집의 바쁜 순간과 겹치는 것뿐이다. 시작 직후 1~2분이 일봉 전체(500만 행)를 읽는 가장 무거운 때다.
#   거래일 시작 허용: 09:30~15:00(09:00 매수·첫 점검 뒤 ~ 15:10 매도 예고 전) · 16:30~18:00(15:50 일봉 수집 뒤 ~ 18:10 애프터마켓 전)
#   막음: 08:30~09:30 · 15:00~16:30(매도·일봉 파일 쓰는 중 — 반쯤 쓴 파일을 읽을 수 있음) · 18:00~18:45(신호 생성)
#   이미 돌던 작업은 매도·신호 시간에도 계속 돈다 — 낮은 우선순위 + 램 32GB(12-18 증설)라 매매가 밀리지 않는다.
#   실제 걸린 시간(24GB PC): 갭 검증 1분 · 보유·손익 탐색 5분 · 계좌 재현 4분 · AI 실험 54~59분 · 전 전략 추천 114분.
from market_calendar import HEAVY_DAY_OK as _DAY_OK_WINDOWS   # [§134] 스크립트와 같은 값(한 곳에서 정의)
# [§129] 무거운 작업은 '낮은 우선순위'로 — 같은 PC의 매수·매도·수집이 CPU를 먼저 쓴다(저녁에도 해 없음)
_LOW_PRI = getattr(_sp, "BELOW_NORMAL_PRIORITY_CLASS", 0)


def _trade_window_block(task, now=None):
    """매매 시간대면 막는 이유 문구, 아니면 ''."""
    if task not in _BROKER_TASKS:
        return ""
    now = now or datetime.now()
    try:
        from market_calendar import is_trading_day
        td = is_trading_day(now)
    except Exception:
        td = now.weekday() < 5
    hm = now.strftime("%H%M")
    for a, b in _TRADE_WINDOWS:
        if td and a <= hm < b:
            return (f"지금({now:%H:%M})은 자동매매가 증권사 API 를 쓰는 시간({a[:2]}:{a[2:]}~{b[:2]}:{b[2:]})이라 "
                    f"막았습니다 — 같은 키로 동시에 부르면 매매와 수집이 서로 실패합니다. 이 시간이 지난 뒤 다시 누르세요.")
    return ""


def _real_order_block(task, now=None):
    """[§109] 본계좌 주문 버튼 — 거래일 정규장(09:00~15:30) 밖이면 막는 이유 문구, 아니면 ''.
    장 밖 주문은 거부되거나 다음 장 시작에 엉뚱한 가격으로 나갈 수 있다."""
    if task not in _REAL_HOURS_TASKS:
        return ""
    now = now or datetime.now()
    try:
        from market_calendar import is_trading_day
        td = is_trading_day(now)
    except Exception:
        td = now.weekday() < 5
    a, b = _REAL_ORDER_HOURS
    if not td or not (a <= now.strftime("%H%M") < b):
        return (f"본계좌 매수·매도·신호 재검증 버튼은 거래일 정규장({a[:2]}:{a[2:]}~{b[:2]}:{b[2:]})에만 됩니다 — 지금({now:%m-%d %H:%M})은 "
                f"장이 아니라 막았습니다. 놓친 매도는 다음 거래일 자동 실행이 만기·손절 대상으로 다시 잡습니다.")
    return ""


def _heavy_window_block(task, now=None):
    """[2026-12-07] 무거운 검증 작업 — 거래일 08:30~18:45 중 허용 시간(_DAY_OK_WINDOWS, §130) 밖이면 막는 이유 문구, 아니면 ''."""
    if task not in _HEAVY_TASKS:
        return ""
    now = now or datetime.now()
    try:
        from market_calendar import is_trading_day
        td = is_trading_day(now)
    except Exception:
        td = now.weekday() < 5
    a, b = _HEAVY_WINDOW
    hm = now.strftime("%H%M")
    if td and a <= hm < b:
        if any(x <= hm < y for x, y in _DAY_OK_WINDOWS):
            return ""
        ws = " · ".join(f"{x[:2]}:{x[2:]}~{y[:2]}:{y[2:]}" for x, y in _DAY_OK_WINDOWS)
        return (f"지금({now:%H:%M})은 거래일 매수·매도·일봉 수집·신호 생성 시간이라 막았습니다. 거래일 낮에는 {ws}에 "
                f"시작할 수 있고, {b[:2]}:{b[2:]} 이후나 휴일엔 언제든 됩니다.")
    return ""


def _resolve_cmd(cmd, now=None):
    """명령 안 날짜 자리표시자를 '누른 시점' 기준으로 채움(종전엔 대시보드 시작 시각으로 고정돼 며칠 켜 두면 밀렸다)."""
    now = now or datetime.now()
    rep = {"{SINCE45}": (now - timedelta(days=45)).strftime("%Y-%m-%d"),
           "{SINCE30}": (now - timedelta(days=30)).strftime("%Y-%m-%d")}
    return [rep.get(x, x) for x in cmd]

# 작업별 cwd (미지정 시 outputs). Stock_AI 수집기는 프로젝트 루트에서 실행해야 -m 임포트가 됨.
_RUN_CWD = {
    "supply_demand": str(_STOCK_AI_DIR),
    "macro":         str(_STOCK_AI_DIR),
    "credit":        str(_STOCK_AI_DIR),
    "indicators":    str(_STOCK_AI_DIR),
    "program":       str(_STOCK_AI_DIR),
    "foreign_ratio": str(_STOCK_AI_DIR),
    "news":          str(_STOCK_AI_DIR),
}

_RUN_PROCS: dict = {}   # task -> 마지막 Popen. 중복실행 가드용(2026-07-17).
# ai_data/ 산출물(historical_features·trades_history·meta_model)을 공유하는 작업군 —
# 동시 실행 시 학습이 재작성 중인 파일을 읽는 오염 발생(12:44 실사례) → 상호배제.
_AI_GROUP = {"ai_dataset", "ai_train", "ai_pipeline", "setting_sweep", "strength_v2", "ai_experiment",
             "ai_experiment_alt", "ai_experiment_day", "strategy_curves", "real_exit_sweep",
             "exit_reco", "gap_check", "combo_exit_sweep"}   # [§87] 설정 탐색 · [§93] v2(학습표 공유)도 배타 · [§104] 학습 실험


@app.after_request
def _security_headers(resp):
    """[2026-09-04] CORS 와일드카드 제거 — CSRF 의 문을 닫는다.

    종전엔 "dashboard.html(file://)에서 fetch 가능하도록" Access-Control-Allow-Origin: *
    를 붙였다. 그런데 / 가 HTML 을 직접 서빙하므로 file:// 경로는 이미 쓰이지 않는다.
    남은 효과는 하나 — **아무 사이트의 JS 가 이 서버의 응답을 읽을 수 있게** 해주는 것.
    잔고·보유종목·매매이력이 그 대상이었다. 헤더를 붙이지 않으면 브라우저가 타 출처
    요청을 막아준다. 같은 출처(대시보드 페이지 자신)는 CORS 와 무관하게 동작한다.
    """
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    return resp


# [§148] 끝낸 모의계좌의 매매·잔고 작업 — 버튼은 없앴고, 직접 호출해도 막는다(신호 생성 kis_signal 은 그대로)
_RETIRED_TASKS = {"kiwoom_buy", "kiwoom_sell", "kiwoom_status", "kis_daily", "kis_status", "kis_stopcheck"}


@app.route("/api/run/<task>", methods=["POST", "OPTIONS"])
def api_run(task):
    """수동 실행 엔드포인트 — 이 PC 또는 로그인한 Tailscale 기기(§146)."""
    if request.method == "OPTIONS":
        return "", 204
    # 타 사이트 페이지가 내 브라우저를 통해 보내는 요청 차단 — _same_origin_action 주석 참고.
    if not _same_origin_action(request):
        return jsonify({"ok": False,
                        "msg": "대시보드 페이지에서만 실행할 수 있습니다(CSRF 차단)"}), 403
    # 프록시 경유면 remote_addr 을 믿을 수 없다 — _via_proxy 주석 참고.
    # [§146] 원격은 로그인한 Tailscale 기기만(그 밖의 원격·터널 경유는 여전히 막음).
    if not _can_act(request):
        return jsonify({"ok": False, "msg": "이 PC 또는 로그인한 Tailscale 기기(폰)에서만 할 수 있습니다"}), 403
    if task in _RETIRED_TASKS:                        # [§148] 끝낸 모의계좌의 매매·잔고 작업
        return jsonify({"ok": False, "msg": "모의계좌(키움 안C·KIS 안D) 자동매매는 2026-12-21 에 그만뒀습니다(§148)"}), 410
    if task.startswith("real"):                       # [§146] 폰에서 본계좌 버튼(매수·신호 재검증 등) → 텔레그램 한 줄
        _remote_notice(request, f"버튼 {task}")

    # 스케줄러 재시작
    if task == "scheduler_restart":
        # [2026-10-27] 종전엔 Stock_AI_Project/run_scheduler.bat 를 그냥 띄워 **돌던 스케줄러는 그대로 두고 하나 더** 켰다
        # (같은 수집이 두 번, 키움 키 동시 사용). → 부팅 작업과 같은 start_scheduler.bat: 옛 스케줄러를 먼저 끄고 새로 켬.
        bat = BASE / "start_scheduler.bat"
        if bat.exists():
            try:
                _sp.Popen(["cmd", "/c", str(bat)], cwd=str(BASE), creationflags=_NO_WIN)
                return jsonify({"ok": True, "msg": "스케줄러 재시작(옛 스케줄러 종료 후 새로 시작) — 진행 중이던 수집이 있으면 끊기고, "
                                                   "다음 예정 시각부터 다시 돕니다"})
            except Exception as e:
                return jsonify({"ok": False, "msg": str(e)})
        return jsonify({"ok": False, "msg": "start_scheduler.bat 없음"})

    if task not in _RUN_TASKS:
        return jsonify({"ok": False, "msg": f"알 수 없는 작업: {task}"}), 400
    _blk = _real_order_block(task) or _trade_window_block(task) or _heavy_window_block(task)
    if _blk:
        return jsonify({"ok": False, "msg": _blk}), 423

    # ── 중복실행 가드(2026-07-17) ──
    # (a) 같은 작업이 도는 중이면 재시작 금지 — 로그("w") 덮어쓰기·이중실행 방지.
    # (b) AI 그룹은 상호배제 — 12:44 ai_dataset+ai_train 동시 실행으로 학습이
    #     재작성 중인 historical_features.csv 를 읽는 오염이 실제 발생(계약테스트 적발).
    prev = _RUN_PROCS.get(task)
    if prev is not None and prev.poll() is None:
        return jsonify({"ok": False,
                        "msg": f"{task} 이미 실행 중(PID {prev.pid}) — 완료 후 다시 시도"})
    if task in _HEAVY_TASKS:                       # [2026-12-07] 일봉 전체를 메모리에 올리는 작업 — 한 번에 하나만
        for other in _HEAVY_TASKS - {task}:
            p = _RUN_PROCS.get(other)
            if p is not None and p.poll() is None:
                return jsonify({"ok": False, "msg": f"{other} 실행 중(PID {p.pid}) — 끝난 뒤 실행하세요"})
    if task in _REAL_TASKS:                        # [§109] 본계좌 작업끼리 동시 실행 금지
        for other in _REAL_TASKS - {task}:
            p = _RUN_PROCS.get(other)
            if p is not None and p.poll() is None:
                return jsonify({"ok": False, "msg": f"본계좌 {other} 실행 중(PID {p.pid}) — 끝난 뒤 다시"})
    if task in _AI_GROUP:
        for other in _AI_GROUP - {task}:
            p = _RUN_PROCS.get(other)
            if p is not None and p.poll() is None:
                return jsonify({"ok": False,
                                "msg": f"AI 상호배제: {other} 실행 중(PID {p.pid}) — "
                                       f"ai_data 파일 동시 접근 방지, 완료 후 실행"})

    try:
        # 출력은 로그 파일로 (PIPE 미소비 시 긴 작업이 버퍼 차서 멈추는 것 방지).
        log_dir = BASE / "logs"
        log_dir.mkdir(exist_ok=True)
        logf = open(log_dir / f"run_{task}.log", "w", encoding="utf-8", errors="replace")
        cmd = list(_RUN_TASKS[task])
        if task == "universe_replay":              # [2026-12-07] 재현 보유 한도 — [12-08] 빈칸 = 기본 3, 0 = 계좌 설정 그대로
            mh = (request.args.get("max_hold") or "").strip()
            if mh:
                if not mh.isdigit() or not 0 <= int(mh) <= 20:
                    logf.close()
                    return jsonify({"ok": False, "msg": "최대 보유 종목 수는 0~20 사이 숫자(0 = 계좌 설정 그대로)"}), 400
                cmd += ["--max-hold", mh]
        if task == "combo_exit_sweep" and (request.args.get("names") or "").strip():   # [§137] 백테스트 탭 — 고른 전략·칸
            nm_ = [x.strip() for x in request.args.get("names", "").split(",") if x.strip()]
            sl_ = (request.args.get("slots") or "3").strip()
            import strategy_engine as _SE
            known_ = {s_.name for s_ in _SE.ALL_STRATEGIES}
            if (len(nm_) < 2 or len(nm_) > 12 or not all(re.fullmatch(r"[A-Za-z0-9_]+", x) for x in nm_)
                    or (known_ and not set(nm_) <= known_) or not sl_.isdigit() or not 1 <= int(sl_) <= 20):
                logf.close()
                return jsonify({"ok": False, "msg": "전략 2~12개(엔진 이름)와 칸 수(1~20)를 확인하세요"}), 400
            cmd += ["--names", ",".join(nm_), "--slots", sl_]
        if task == "strategy_curves":              # [2026-12-08] 전략별 곡선 — 기간(YYYYMMDD) 필수 · 종목 수 1~20(빈칸 = 3)
            st_, en_ = (request.args.get("start") or "").strip(), (request.args.get("end") or "").strip()
            sl_ = (request.args.get("slots") or "3").strip()
            if not (re.fullmatch(r"\d{8}", st_) and re.fullmatch(r"\d{8}", en_) and st_ < en_
                    and sl_.isdigit() and 1 <= int(sl_) <= 20):
                logf.close()
                return jsonify({"ok": False, "msg": "기간(시작 < 끝, YYYYMMDD)과 최대 종목 수(1~20)를 확인하세요"}), 400
            cmd += ["--start", st_, "--end", en_, "--slots", sl_]
        proc = _sp.Popen(
            _resolve_cmd(cmd), cwd=_RUN_CWD.get(task, str(BASE)),
            stdout=logf, stderr=_sp.STDOUT,
            creationflags=_NO_WIN | (_LOW_PRI if task in _HEAVY_TASKS else 0),   # [§129] 무거운 작업은 낮은 우선순위
            # [§93] 파이썬 출력을 바로 로그에 · [§96] 작업별 환경 — 본계좌 프로필은 그 작업에만(다른 작업엔 절대 안 샘)
            env=dict({k: v for k, v in os.environ.items() if k != "KIWOOM_PROFILE"},
                     PYTHONUNBUFFERED="1", **_RUN_ENV.get(task, {})),
        )
        _RUN_PROCS[task] = proc
        return jsonify({"ok": True, "msg": f"시작됨 (PID {proc.pid}) → logs/run_{task}.log 에 기록"})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)})


# ── 9a. 6/30~ 계좌 재현 · 국내 전체 통합 상태 (2026-12-07) ──────────────────────────
UNIFY_MARKER = MACRO_DAILY / "_UNIFIED.json"          # unify_market.py merge 가 남김(되돌리면 사라짐)


def _read_json_safe(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8")) if Path(path).exists() else None
    except Exception as e:
        return {"error": f"{Path(path).name} 읽기 실패: {e}"}


def _daily_range(folder):
    """일봉 폴더의 (첫 날, 마지막 날, 일수) — 파일 이름만 본다."""
    try:
        ds = sorted(f[:8] for f in os.listdir(folder) if f[:8].isdigit() and f.endswith(".csv"))
    except Exception:
        ds = []
    return {"first": ds[0] if ds else "", "last": ds[-1] if ds else "", "n": len(ds)}


def get_universe_status():
    """[2026-12-07] 백테스트 탭 '계좌 재현' — 일봉 범위 · 국내 전체 통합 상태 · 작업 상태 · 최신 재현 결과."""
    tasks = {}
    for t in ("universe_replay",):
        p = _RUN_PROCS.get(t)
        lp = BASE / "logs" / f"run_{t}.log"
        tail = ""
        if lp.exists():
            try:
                lines = [x for x in lp.read_text(encoding="utf-8", errors="replace").splitlines() if x.strip()]
                tail = "\n".join(lines[-3:])
            except Exception:
                pass
        tasks[t] = {"running": p is not None and p.poll() is None, "pid": p.pid if p is not None else None,
                    "log_tail": tail[-600:],
                    "log_mtime": datetime.fromtimestamp(lp.stat().st_mtime).strftime("%m-%d %H:%M") if lp.exists() else "",
                    "blocked": _heavy_window_block(t)}
    return {"daily": _daily_range(MACRO_DAILY), "unify": _read_json_safe(UNIFY_MARKER), "tasks": tasks,
            "replay": _read_json_safe(RESULTS_DIR / "universe_replay_latest.json")}


@app.route("/api/stratcurves")
def api_stratcurves():
    """[2026-12-08] 전략별 곡선 탭 — 저장된 결과 목록 · 작업 상태 · (start·end·slots 를 주면) 그 결과."""
    try:
        import strategy_curves as SCV
        p = _RUN_PROCS.get("strategy_curves")
        lp = BASE / "logs" / "run_strategy_curves.log"
        tail = ""
        if lp.exists():
            try:
                tail = "\n".join([x for x in lp.read_text(encoding="utf-8", errors="replace").splitlines() if x.strip()][-3:])
            except Exception:
                pass
        out = {"runs": SCV.list_runs(), "daily": _daily_range(MACRO_DAILY),
               "task": {"running": p is not None and p.poll() is None, "log_tail": tail[-600:],
                        "blocked": _heavy_window_block("strategy_curves")}}
        st_, en_, sl_ = (request.args.get(k) or "" for k in ("start", "end", "slots"))
        if re.fullmatch(r"\d{8}", st_) and re.fullmatch(r"\d{8}", en_) and sl_.isdigit():
            out["result"] = SCV.load_run(st_, en_, int(sl_))
        return jsonify(out)
    except Exception as e:
        return jsonify({"error": f"{type(e).__name__}: {str(e)[:200]}"})


@app.route("/api/stratcurves/trades")
def api_stratcurves_trades():
    """[§135] 전략별 곡선 — 한 전략의 실제로 산 매매(강도 v2 / 개선 AI). 카드를 눌러 크게 볼 때만 읽는다."""
    try:
        import strategy_curves as SCV
        st_, en_, sl_, name = (request.args.get(k) or "" for k in ("start", "end", "slots", "strategy"))
        if not (re.fullmatch(r"\d{8}", st_) and re.fullmatch(r"\d{8}", en_) and sl_.isdigit() and name):
            return jsonify({"ok": False, "msg": "기간·종목 수·전략을 확인하세요"}), 400
        d = SCV.load_trades(st_, en_, int(sl_))
        if d is None:
            return jsonify({"ok": False, "msg": "이 결과는 매매 내역을 저장하기 전 계산입니다 — [이 기간 계산]을 다시 누르면 보입니다"})
        if name not in d:
            return jsonify({"ok": False, "msg": "이 전략의 매매 내역이 없습니다"})
        return jsonify({"ok": True, "strategy": name, "trades": d[name]})
    except Exception as e:
        return jsonify({"ok": False, "msg": f"{type(e).__name__}: {str(e)[:200]}"})


@app.route("/api/universe")
def api_universe():
    try:
        return jsonify(get_universe_status())
    except Exception as e:
        return jsonify({"error": str(e)[:200]})


# ── 9b. 기간 백테스트 테스트기 (2026-10-18) ─────────────────────────────────────
# period_backtest.py 를 **별도 프로세스**로 돌린다(일봉 0.8GB 를 서버에 올리지 않는다).
# 진행·결과는 db/period_bt/{job}.json 에 실시간 기록 → 화면이 3초마다 /api/pbt/status 로 읽는다.
# 상태를 바꾸는 POST(점검·실행)는 /api/run 과 같은 규칙: CSRF 커스텀 헤더 + 로컬 전용.
_PBT_DIR = BASE / "db" / "period_bt"
_PBT_PROC = {"proc": None, "job": None}
_PBT_JOB_RE = re.compile(r"pbt_\d{8}_\d{6}")
_DATE_RE = re.compile(r"\d{8}")


def _pbt_names():
    import strategy_engine as _E
    return [s.name for s in _E.ALL_STRATEGIES]


def _pbt_parse(req):
    """요청 본문 검증 → (start, end, names, luck, strength) 또는 (None, 오류문구).
    strength: 강도 비교 임계 목록(예 [4.0, 5.0, 5.7]) — period_backtest.parse_strength 로 검증(0~10, 최대 5개)."""
    b = req.get_json(silent=True) or {}
    start, end = str(b.get("start", "")), str(b.get("end", ""))
    if not (_DATE_RE.fullmatch(start) and _DATE_RE.fullmatch(end)):
        return None, "날짜는 YYYYMMDD 8자리여야 합니다"
    names = b.get("names") or []
    if not isinstance(names, list) or not names:
        return None, "전략을 하나 이상 고르세요"
    valid = set(_pbt_names())
    bad = [n for n in names if n not in valid]
    if bad:
        return None, f"알 수 없는 전략: {', '.join(map(str, bad[:5]))}"
    try:
        import period_backtest as P
        strength = P.parse_strength(b.get("strength", ""))
        stop, take = P.parse_exits(b.get("stop"), b.get("take"))      # [2026-10-21] 손절·익절
    except (ValueError, TypeError) as e:
        return None, str(e)
    mode = str(b.get("exit_mode") or "close")
    if mode not in ("close", "intraday"):
        return None, "판정 방식은 close / intraday"
    sv = str(b.get("strength_version") or "v2")
    if sv not in ("v1", "v2", "ai"):
        return None, "강도 방식은 v1 / v2 / ai"
    ex = (["--stop", f"{stop:g}"] if stop is not None else []) + (["--take", f"{take:g}"] if take is not None else [])
    if ex:
        ex += ["--exit-mode", mode]
    if strength and sv in ("v2", "ai"):          # [§85] ai = 개선 AI(해마다 풀링 학습)
        ex += ["--strength-version", sv]
    elif strength:                                   # [§82] 기본이 v2 가 됐으니 v1 은 명시해서 넘긴다
        ex += ["--strength-version", "v1"]
    if b.get("skip_limitup") is True:                # [§91] 신호일 상한가 마감 신호 제외(모든 줄)
        ex += ["--skip-limitup"]
    sl = str(b.get("slots") if b.get("slots") not in (None, "") else "3").strip()   # [12-08] 최대 보유(기본 3)
    if not sl.isdigit() or not 1 <= int(sl) <= 20:
        return None, "최대 보유 종목 수는 1~20"
    ex += ["--slots", sl]
    return (start, end, names, bool(b.get("luck")), strength, ex), None


@app.route("/api/pbt/meta")
def api_pbt_meta():
    """전략 목록(워밍업·필요 데이터) + 프리셋 + 가격 데이터 범위 + 마지막 작업."""
    import period_backtest as P
    import strategy_engine as E
    cal = P.trading_calendar()
    live = E.live_map()                    # [§79] 지금 설정 기준(종전: 10-18 고정 표라 전략을 바꾸면 ★ 가 틀렸다)
    try:
        import virtual_config as VC
        _use = VC.strategy_usage()
        uses = {k: VC.usage_text(v) for k, v in _use.items()}
        vuses = {k: VC.usage_text(v, "virtual") for k, v in _use.items()}
    except Exception:
        uses, vuses = {}, {}
    import strategy_explain as X
    strategies = [{"name": s.name, "live": live.get(s.name, ""), "uses": uses.get(s.name, ""),
                   "virtual": vuses.get(s.name, ""), "warmup": P.warmup_days(s),
                   "needs": [P._AUX_LABEL[k] for k in P.aux_needs(s)],
                   "desc": X.explain(s)} for s in E.ALL_STRATEGIES]
    top10 = []
    try:
        sf = get_strategy_full()
        rows = [r for r in sf.get("rows", []) if r.get("real_cagr_pct") is not None]
        top10 = [r["strategy"] for r in sorted(rows, key=lambda r: -float(r["real_cagr_pct"]))[:10]]
    except Exception:
        pass
    cov = None
    try:
        cov = json.load(open(P.COVERAGE_JSON, encoding="utf-8"))
    except Exception:
        pass
    jobs = sorted(_PBT_DIR.glob("pbt_*.json"), key=lambda p: p.stat().st_mtime) if _PBT_DIR.exists() else []
    p = _PBT_PROC["proc"]
    return jsonify({"strategies": strategies,
                    "presets": {"live": [s["name"] for s in strategies if s["live"]],
                                "top10": top10, "all": [s["name"] for s in strategies]},
                    "data": [cal[0], cal[-1]] if cal else None, "coverage": cov,
                    "common_rules": X.COMMON_RULES,
                    "last_job": jobs[-1].stem if jobs else None,
                    "running": _PBT_PROC["job"] if (p is not None and p.poll() is None) else None})


_STRAT_INFO_CACHE = {}


def _STRAT_BASE_INFO():
    """엔진 55전략 + 라이브 이름 별칭 + 옛 이름 설명(서버 기동 후 1회 생성·캐시). 운용 규칙은 build_strategy_info 가 붙인다."""
    if _STRAT_INFO_CACHE:
        return _STRAT_INFO_CACHE
    import strategy_engine as E
    import strategy_explain as X
    info = {}
    for s in list(E.ALL_STRATEGIES) + list(X.legacy_strategies().values()):
        d = X.explain(s)
        if d:
            info[s.name] = dict(d, engine=s.name)
    for live_name, eng in X.LIVE_ALIAS.items():
        if eng in info:
            info[live_name] = dict(info[eng], engine=eng)
    for n, note in X.RETIRED.items():
        if n in info:
            info[n] = dict(info[n], retired=note)
    info["probe_fill"] = {"title": "장전 탐침 체결분(전략 아님)", "idea": "08:5X 동시호가 주문이 받아지는지 시험한 주문이 실제로 체결된 것",
                          "buy": [], "sell": ["원장에 즉시 만기로 등록 — 다음 매도 시각에 정리"], "data": [], "caution": []}
    _STRAT_INFO_CACHE.update(info)
    return _STRAT_INFO_CACHE


def build_strategy_info():
    """전 탭 마우스오버 설명용 {이름: 설명} — 기본 설명 + **지금** 설정된 모의매매 규칙(계좌·슬롯·사는/파는 조건).
    (2026-10-19 신설, 10-21 설정 기능과 연결: 운용 규칙은 요청마다 live_config 에서)"""
    import live_config as LC
    info = {k: dict(v) for k, v in _STRAT_BASE_INFO().items()}
    for acct, lab in (("kiwoom", "키움"), ("kis", "KIS")):
        slots, labels, holds, entries, exits, stops = _live_tables(acct)
        for n, k in slots.items():
            if n not in info:
                info[n] = {"title": n, "buy": [], "sell": [], "data": [], "caution": []}
            L = {"account": lab, "slots": k, "label": labels.get(n, n),
                 "entry": entries.get(n, ""), "exit": exits.get(n, ""),
                 "stop": stops.get(n) if stops.get(n) != "" else None}
            info[n].setdefault("live", L)           # 첫 계좌(하위호환)
            info[n].setdefault("lives", []).append(L)   # [§79] 두 계좌 모두 운용이면 둘 다
            info[n].pop("retired", None)            # 다시 운용하면 '운용 종료' 표시는 뗀다
    # [2026-10-27 §79] 어디에 쓰이는지 전부(모의계좌 + AI·강도 가상) — 엔진 이름·라이브 이름 둘 다에 붙인다
    try:
        import virtual_config as VC
        for eng, uses in VC.strategy_usage().items():
            for key in {eng, LC.live_name(eng)}:
                if key not in info:
                    info[key] = {"title": key, "buy": [], "sell": [], "data": [], "caution": []}
                info[key]["uses"] = uses
                if key != LC.live_name(eng) and info.get(LC.live_name(eng), {}).get("lives"):
                    info[key]["lives"] = info[LC.live_name(eng)]["lives"]
                    info[key]["live"] = info[LC.live_name(eng)]["live"]
    except Exception:
        pass
    return info


@app.route("/api/strategy_info")
def api_strategy_info():
    try:
        info = build_strategy_info()
        # 한글 표기(슬롯 라벨 등) → 전략 이름: 영문 이름이 안 보이는 칸에서도 설명이 뜨게
        al = {v: k for a in ("kiwoom", "kis") for k, v in _live_tables(a)[1].items() if k in info}
        al.update({v: k for k, v in _LIVE_BASE_LABEL.items() if k in info and v not in al})
        return jsonify({"ok": True, "info": info, "aliases": al})
    except Exception as e:
        return jsonify({"ok": False, "msg": f"{type(e).__name__}: {str(e)[:150]}", "info": {}})


@app.route("/api/pbt/check", methods=["POST"])
def api_pbt_check():
    if not _same_origin_action(request):
        return jsonify({"ok": False, "msg": "대시보드 페이지에서만 실행할 수 있습니다(CSRF 차단)"}), 403
    if not _can_act(request):
        return jsonify({"ok": False, "msg": "이 PC 또는 로그인한 Tailscale 기기(폰)에서만 할 수 있습니다"}), 403
    parsed, err = _pbt_parse(request)
    if err:
        return jsonify({"ok": False, "msg": err}), 400
    start, end, names, luck, strength, ex_arg = parsed
    st_arg = (["--strength", ",".join(f"{v:g}" for v in strength)] if strength else []) + ex_arg
    cmd = [_VENV_PYTHON, str(BASE / "period_backtest.py"), "--check", "--start", start,
           "--end", end, "--names", ",".join(names)] + (["--luck"] if luck else []) + st_arg
    try:
        r = _sp.run(cmd, cwd=str(BASE), capture_output=True, timeout=180, creationflags=_NO_WIN)
        out = r.stdout.decode("utf-8", errors="replace")
        line = next((l for l in out.splitlines() if l.startswith("PBT_CHECK ")), None)
        if not line:
            err_txt = r.stderr.decode("utf-8", errors="replace").strip().splitlines()[-1:] or ["출력 없음"]
            return jsonify({"ok": False, "msg": f"점검 실패: {err_txt[0][:150]}"}), 500
        d = json.loads(line[len("PBT_CHECK "):])
        d["msg"] = "점검 완료"
        return jsonify(d)
    except _sp.TimeoutExpired:
        return jsonify({"ok": False, "msg": "점검 시간 초과(180초)"}), 504
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)[:150]}), 500


@app.route("/api/pbt/run", methods=["POST"])
def api_pbt_run():
    if not _same_origin_action(request):
        return jsonify({"ok": False, "msg": "대시보드 페이지에서만 실행할 수 있습니다(CSRF 차단)"}), 403
    if not _can_act(request):
        return jsonify({"ok": False, "msg": "이 PC 또는 로그인한 Tailscale 기기(폰)에서만 할 수 있습니다"}), 403
    parsed, err = _pbt_parse(request)
    if err:
        return jsonify({"ok": False, "msg": err}), 400
    start, end, names, luck, strength, ex_arg = parsed
    st_arg = (["--strength", ",".join(f"{v:g}" for v in strength)] if strength else []) + ex_arg
    p = _PBT_PROC["proc"]
    if p is not None and p.poll() is None:
        return jsonify({"ok": False, "msg": f"이미 실행 중({_PBT_PROC['job']}) — 끝난 뒤 다시 시도",
                        "job": _PBT_PROC["job"]}), 409
    job = datetime.now().strftime("pbt_%Y%m%d_%H%M%S")
    cmd = [_VENV_PYTHON, str(BASE / "period_backtest.py"), "--start", start, "--end", end,
           "--names", ",".join(names), "--job", job] + (["--luck"] if luck else []) + st_arg
    try:
        (BASE / "logs").mkdir(exist_ok=True)
        logf = open(BASE / "logs" / "run_period_backtest.log", "w", encoding="utf-8", errors="replace")
        _PBT_PROC["proc"] = _sp.Popen(cmd, cwd=str(BASE), stdout=logf, stderr=_sp.STDOUT,
                                      creationflags=_NO_WIN)
        _PBT_PROC["job"] = job
        return jsonify({"ok": True, "job": job, "msg": f"시작됨 — {len(names)}전략"
                        + (f" × 강도 {len(strength) + 1}줄" if strength else "")})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)[:150]}), 500


# ── 9d. 모의매매 전략 설정 (2026-10-21) ─────────────────────────────────────────
# 계좌별 전략(최대 4)·슬롯(합 10)·강도 기준·전략별 강도 면제·손절·익절을 대시보드에서 바꾼다.
# 저장 = live_config.save(검증·백업·이력). 거래일 08:30~09:30·15:00~15:40 은 잠금(§131 — 장중 09:30~15:00 은 저장 가능). 화면은 두 번 확인하고, 서버는 confirm=2 를 요구.
# 정기 신호(18:30)가 지났거나 휴장일이면 저장 직후 regen_signals.py 로 오늘 신호를 다시 만든다 → 다음 거래일 09:00 부터 새 방식.
_LC_REGEN = {"proc": None}
_LAG_NOTE = {
    "credit": "신용잔고는 1~2거래일 늦게 공개 — 이 판은 실매매 신호가 안 나옴(백테스트는 당일 값을 써 낙관적). 실매매는 _lag2 / _wait2 판을 고르세요",
    "short": "공매도 비중은 다음날 공표 — 이 판은 실매매 신호가 안 나옴. 실매매는 _lag2 / _wait2 판을 고르세요",
    "individual": "개인 순매수는 18:30 신호 때 KRX 에서 바로 받아 씀(못 받으면 그날은 건너뜀)",
}


def _lc_engine_list():
    import strategy_engine as E
    import period_backtest as P
    import live_config as LC
    base = _STRAT_BASE_INFO()
    out = []
    for s in E.ALL_STRATEGIES:
        v = vars(s)
        hold = int(v.get("holding_days") or v.get("holding") or 20)
        needs = P.aux_needs(s)
        out.append({"engine": s.name, "live": LC.live_name(s.name), "title": (base.get(s.name) or {}).get("title", s.name),
                    "holding": hold, "needs": [P._AUX_LABEL[k] for k in needs],
                    "note": (f"공개 지연 {v.get('data_lag')}거래일 반영판 — 실매매에서도 신호가 나옴(백테스트와 같은 정보)"
                             if v.get("data_lag") else " / ".join(_LAG_NOTE[k] for k in needs if k in _LAG_NOTE))})
    return out


def _lc_view(cfg):
    import live_config as LC
    view = {"updated": cfg.get("updated"), "note": cfg.get("note"), "fallback": cfg.get("_fallback"), "accounts": {}}
    for a in LC.ALL_ACCOUNTS:                       # [§96] 본계좌 칸 포함(설정 저장 전이면 짝 모의계좌 값 + mirror 표시)
        A = cfg["accounts"].get(a)
        if not A:
            continue
        view["accounts"][a] = {"label": LC.ACCOUNT_LABEL[a], "min_strength": A["min_strength"],
                               "slot_mode": A.get("slot_mode", "slots"),
                               "strength_version": A.get("strength_version", "v2"),
                               "strategies": [dict(x, live=LC.live_name(x["engine"])) for x in A["strategies"]]}
        if a in LC.REAL_ACCOUNTS:
            view["accounts"][a].update(daily_loss_limit=A.get("daily_loss_limit"),
                                       loss_action=A.get("loss_action", "halt"), mirror=bool(A.get("_mirror")),
                                       max_hold=A.get("max_hold"),                   # [§108] 최대 보유 종목 수(비우면 기본)
                                       min_ai=LC.min_ai_of(A))                       # [§96.9] AI 기본 기준
    return view


@app.route("/api/live_config")
def api_live_config():
    import live_config as LC
    locked, why = LC.is_locked()
    hist = []
    try:
        with open(LC.history_path(), encoding="utf-8") as f:
            hist = [json.loads(l) for l in f.readlines()[-10:] if l.strip()][::-1]
    except Exception:
        pass
    p = _LC_REGEN["proc"]
    v2 = {}
    try:
        import strength_model as SM
        for f in (Path(SM.MODEL_DIR).glob("*.json") if Path(SM.MODEL_DIR).exists() else []):
            m = SM.load_model(f.stem)
            if m:
                v2[f.stem] = {"trained": m.get("trained"), "n": m.get("n"), "n_ic": len(m.get("ic", {}))}
    except Exception:
        pass
    return jsonify({"ok": True, "config": _lc_view(LC.load()), "engines": _lc_engine_list(), "v2_models": v2,
                    "locked": locked, "lock_msg": why, "regen_after_save": LC.needs_regen(),
                    "regen_running": bool(p is not None and p.poll() is None),
                    "slots_total": LC.SLOTS_TOTAL, "max_strategies": LC.MAX_STRATEGIES, "history": hist,
                    "loss_actions": LC.LOSS_ACTIONS, "loss_limit_range": list(LC.LOSS_LIMIT_RANGE),   # [§96]
                    **_ai_model_engines(),                                                             # [§96.7]
                    **_exit_reco(),                                                                    # [§118]
                    "combo_reco": _combo_reco()})                                                      # [§142]


def _combo_reco():
    """[§142] 합친 계좌 촘촘 탐색(본계좌, db/combo_exit_reco.json + 그 원본 결과) → 전략 위 마우스 설명용 요약.
    {made, slots, years, combined:{cur, final, wf_wins, wf_pick, wf_cur}, rules:{engine: {status, cur, cur_stats, best, best_stats, wins, top, live}}}"""
    try:
        with open(BASE / "db" / "combo_exit_reco.json", encoding="utf-8") as f:
            reco = json.load(f)
    except Exception:
        return {}
    out = {"made": reco.get("made"), "slots": reco.get("slots"), "rules": {}, "combined": {}, "years": []}
    full = {}
    try:
        with open(BASE / "results" / str(reco.get("source") or ""), encoding="utf-8") as f:
            full = json.load(f)
    except Exception:
        pass
    rows = {r.get("engine"): r for r in full.get("rows") or []}
    for eng, rule in (reco.get("rules") or {}).items():
        r = rows.get(eng) or {}
        cs, bs = r.get("cur_stats") or {}, r.get("best_stats") or {}
        out["rules"][eng] = {
            "status": rule.get("status"), "wins": rule.get("wins"), "live": rule.get("live"),
            "best": [rule.get("holding"), rule.get("stop"), rule.get("take")], "cur": r.get("cur"),
            "cur_stats": {k: cs.get(k) for k in ("cagr", "mdd", "n_year")} if cs else None,
            "best_stats": {k: bs.get(k) for k in ("cagr", "mdd", "n_year")} if bs else None,
            "top": [t.get("key") for t in (r.get("top") or [])[:3]]}
    c = full.get("combined") or {}
    out["combined"] = {"cur": (c.get("cur") or {}).get("cagr"), "final": (c.get("final") or {}).get("cagr"),
                       "cur_mdd": (c.get("cur") or {}).get("mdd"), "final_mdd": (c.get("final") or {}).get("mdd"),
                       "wf_wins": c.get("wf_wins"), "wf_pick": c.get("wf_pick"), "wf_cur": c.get("wf_cur")}
    out["years"] = full.get("years") or []
    return out


def _exit_reco():
    """[§118] 전 전략 보유일·손절·익절 추천(db/exit_reco.json — real_exit_sweep --all, 토요일 13:00) → {live: 요약}."""
    try:
        with open(BASE / "db" / "exit_reco.json", encoding="utf-8") as f:
            d = json.load(f)
        return {"exit_reco": d.get("strategies") or {}, "exit_reco_updated": d.get("updated"),
                "exit_reco_method": d.get("method")}                       # [§175] 방법 자체 승률(동전 던지기 대비)
    except Exception:
        return {"exit_reco": {}, "exit_reco_updated": None, "exit_reco_method": None}


def _ai_model_engines():
    """[§96.7] 개선 AI 모델에 들어 있는 전략·학습 시각 — 본계좌가 'AI매매'를 고를 때 표시용."""
    try:
        import ai_model as AIM
        m = AIM.meta_info() or {}
        return {"ai_engines": list(m.get("engines") or []), "ai_trained": m.get("trained")}
    except Exception:
        return {"ai_engines": [], "ai_trained": None}


def _lc_from_request(b):
    """요청 본문 → 저장용 설정(모의계좌 보유일은 엔진 값으로 강제 — 화면 값은 믿지 않는다. 본계좌는 화면 값, 비우면 엔진 값).
    [§96] 본계좌 칸은 요청에 있을 때만(화면에서 안 건드렸으면 빠짐 → 저장 안 함 = 계속 짝 모의계좌를 따름)."""
    import live_config as LC
    hold = {e["engine"]: e["holding"] for e in _lc_engine_list()}
    acc = (b or {}).get("accounts") or {}
    new = {"accounts": {}}
    for a in LC.ALL_ACCOUNTS:
        if a in LC.REAL_ACCOUNTS and not isinstance(acc.get(a), dict):
            continue
        A = acc.get(a) or {}
        rows = []
        for x in (A.get("strategies") or [])[:LC.MAX_STRATEGIES + 1]:
            def num(v):
                if v is None or v == "":
                    return None
                return float(v)
            e = str(x.get("engine", ""))
            rows.append({"engine": e, "slots": int(x.get("slots") or 0), "exempt": bool(x.get("exempt")),
                         "stop": num(x.get("stop")), "take": num(x.get("take")), "holding": hold.get(e, 20),
                         "min_strength": num(x.get("min_strength")),       # [§71] 전략별 강도 기준(비우면 계좌 기본)
                         "skip_limitup": bool(x.get("skip_limitup", False))})   # [§91] 상한가 마감 신호 제외
            if a in LC.REAL_ACCOUNTS:               # [§96.6] 본계좌 전략 총액 상한(원) — 비우면 없음
                c = num(x.get("cap"))
                rows[-1]["cap"] = None if c is None else int(c)
                h = num(x.get("holding"))           # [2026-12-04] 본계좌만 보유일 직접 지정(비우면 엔진 기본, 1~120은 validate 가 검사)
                if h is not None:
                    rows[-1]["holding"] = int(h)
                rows[-1]["score"] = str(x.get("score") or "") or None    # [§96.9] 전략별 점수 방식(비우면 계좌 기본)
        new["accounts"][a] = {"min_strength": float(A.get("min_strength", 5.7)),
                              "slot_mode": str(A.get("slot_mode") or "slots"),
                              "strength_version": str(A.get("strength_version") or "v2"), "strategies": rows}
        if a in LC.REAL_ACCOUNTS:                   # [§96] 일일 손실 한도(원, 비우면 끔)·도달 시 동작
            dl = A.get("daily_loss_limit")
            new["accounts"][a]["daily_loss_limit"] = None if dl in (None, "") else int(float(dl))
            new["accounts"][a]["loss_action"] = str(A.get("loss_action") or "halt")
            mh = A.get("max_hold")                  # [§108] 최대 보유 종목 수(비우면 기본)
            new["accounts"][a]["max_hold"] = None if mh in (None, "") else int(float(mh))
            mi = A.get("min_ai")                    # [§96.9] AI 기본 기준(비우면 5.0)
            new["accounts"][a]["min_ai"] = None if mi in (None, "") else float(mi)
    return new


@app.route("/api/live_config/preview", methods=["POST"])
def api_live_config_preview():
    if not _same_origin_action(request):
        return jsonify({"ok": False, "msg": "대시보드 페이지에서만 실행할 수 있습니다(CSRF 차단)"}), 403
    if not _can_act(request):
        return jsonify({"ok": False, "msg": "이 PC 또는 로그인한 Tailscale 기기(폰)에서만 할 수 있습니다"}), 403
    import live_config as LC
    try:
        new = _lc_from_request(request.get_json(silent=True))
    except (TypeError, ValueError) as e:
        return jsonify({"ok": False, "errors": [f"입력 값 오류: {e}"]}), 400
    errs = LC.validate(new, {e["engine"] for e in _lc_engine_list()})
    cur = LC.load()
    changes = [] if errs else LC.diff(cur, new)
    locked, why = LC.is_locked()
    regen = LC.needs_regen()
    try:
        ov = [w["msg"] for w in _ov_check({a: [s["engine"] for s in new["accounts"][a]["strategies"]] for a in LC.ACCOUNTS})["warnings"]
              if w["level"] == "warn"]
    except Exception:
        ov = []
    return jsonify({"ok": not errs, "errors": errs, "changes": changes, "locked": locked, "lock_msg": why, "overlap": ov,
                    "effective": ("저장 즉시 오늘 신호를 새 설정으로 다시 만듭니다 → 다음 거래일 09:00 매수부터 새 방식"
                                  if regen else "오늘 18:30 정기 신호부터 새 설정 → 다음 거래일 09:00 매수부터 새 방식")})


@app.route("/api/live_config", methods=["POST"])
def api_live_config_save():
    if not _same_origin_action(request):
        return jsonify({"ok": False, "msg": "대시보드 페이지에서만 실행할 수 있습니다(CSRF 차단)"}), 403
    if not _can_act(request):
        return jsonify({"ok": False, "msg": "이 PC 또는 로그인한 Tailscale 기기(폰)에서만 할 수 있습니다"}), 403
    import live_config as LC
    b = request.get_json(silent=True) or {}
    if b.get("confirm") != 2:
        return jsonify({"ok": False, "msg": "두 번 확인이 필요합니다"}), 400
    locked, why = LC.is_locked()
    if locked:
        return jsonify({"ok": False, "msg": why}), 423
    try:
        new = _lc_from_request(b)
        cfg, changes = LC.save(new, note=str(b.get("note", ""))[:200],
                               engine_names={e["engine"] for e in _lc_engine_list()})
    except (TypeError, ValueError) as e:
        return jsonify({"ok": False, "msg": str(e)[:400]}), 400
    regen = LC.needs_regen()
    msg = "저장됨 — 오늘 18:30 신호부터 새 설정, 다음 거래일 09:00 매수부터 적용"
    try:                                           # [§131] 장중 저장 — 이미 가진 종목에 오늘 바로 걸리는 값 안내
        from market_calendar import is_trading_day
        if is_trading_day(datetime.now()) and datetime.now().strftime("%H%M") < "1500":
            msg += (" · 보유 종목의 손절 기준·일일 손실 한도는 오늘 15:21 매도(모의 손절 점검은 다음 15분 점검)부터 새 값 — "
                    "보유일은 산 날 기준 그대로, 오늘 걸어 둔 익절 지정가는 내일부터 새 값")
    except Exception:
        pass
    # 강도 v2 를 쓰는 계좌의 전략 중 모델이 없는 것은 학습(전략당 1~3분). 재생성이 필요하면 regen_signals 가 먼저 학습한다.
    try:
        import strength_model as SM
        _full = LC.load()                           # [§96] 본계좌(저장 안 했으면 짝 모의계좌 값)까지
        v2_missing = sorted({s["engine"] for a in LC.ALL_ACCOUNTS if _full["accounts"].get(a)      # [§96.9] 전략별 방식
                             for s in _full["accounts"][a]["strategies"]
                             if LC.score_of(_full["accounts"][a], s) == "v2" and not SM.load_model(s["engine"])})
    except Exception:
        v2_missing = []
    if v2_missing and not regen:
        (BASE / "logs").mkdir(exist_ok=True)
        _sp.Popen([_VENV_PYTHON, str(BASE / "strength_model.py"), "--train", ",".join(v2_missing)], cwd=str(BASE),
                  stdout=open(BASE / "logs" / "run_strength_v2_train.log", "w", encoding="utf-8", errors="replace"),
                  stderr=_sp.STDOUT, creationflags=_NO_WIN)
        msg += f" · 강도 v2 모델 학습 시작({', '.join(v2_missing)} — 끝나기 전 신호는 v1 점수로 대체)"
    try:      # [§96.7] 본계좌가 개선 AI 인데 AI 모델에 없는 전략 → AI 재학습(가상매매 AI 포트 저장과 같은 처리)
        _ae = set(_ai_model_engines()["ai_engines"])
        _R = _full["accounts"].get("kiwoom_real") or {}
        ai_miss = sorted({s["engine"] for s in _R.get("strategies", []) if LC.score_of(_R, s) == "ai"} - _ae)   # [§96.9]
    except Exception:
        ai_miss = []
    if ai_miss:            # 재학습 전 신호의 AI 점수가 비어도 09:00 매수 직전 재확인(verify_strength)이 다시 채점한다
        (BASE / "logs").mkdir(exist_ok=True)
        _sp.Popen([_VENV_PYTHON, str(BASE / "ai_model.py"), "--train"], cwd=str(BASE),
                  stdout=open(BASE / "logs" / "run_ai_model_train.log", "w", encoding="utf-8", errors="replace"),
                  stderr=_sp.STDOUT, creationflags=_NO_WIN)
        msg += f" · 개선 AI 재학습 시작({', '.join(ai_miss)} 포함 — 끝나기 전 신호는 AI 점수 없음)"
    if regen:
        p = _LC_REGEN["proc"]
        if p is None or p.poll() is not None:
            (BASE / "logs").mkdir(exist_ok=True)
            logf = open(BASE / "logs" / "run_regen_signals.log", "w", encoding="utf-8", errors="replace")
            _LC_REGEN["proc"] = _sp.Popen([_VENV_PYTHON, str(BASE / "regen_signals.py")], cwd=str(BASE),
                                          stdout=logf, stderr=_sp.STDOUT, creationflags=_NO_WIN)
        msg = "저장됨 — 오늘 신호를 새 설정으로 다시 만드는 중(1~3분) → 다음 거래일 09:00 매수부터 적용"
    try:
        import notifier
        notifier.safe_send(("💰🛠 [전략 설정 변경 — 본계좌 포함]\n" if any("본계좌" in c for c in changes)
                            else "🛠 [모의매매 전략 설정 변경]\n")
                           + ("\n".join("· " + c for c in changes) or "· 변경 없음") + "\n" + msg)
    except Exception:
        pass
    return jsonify({"ok": True, "msg": msg, "changes": changes, "config": _lc_view(cfg), "regen": regen})


# ══ 2026-11-02 §96 키움 본계좌(실계좌) — 💰 본계좌 탭 ══════════════════════════════════════════
# 모드(드라이런/실주문/끔)·신규매수 정지·잔고·드라이런 기록·매매내역. 상태를 바꾸는 POST 는 로컬 + CSRF 헤더 + 두 번 확인.
# 실주문은 사람이 이 화면에서 켤 때만(프로그램·스케줄러는 모드를 바꾸지 않는다). 처음 켜려면 본계좌 연결(스냅샷)이 한 번은 있어야 한다.
REAL_DIR = BASE / "db" / "kiwoom_real"


def _real_dryrun_rows(days=5):
    rows = []
    for f in sorted(REAL_DIR.glob("dryrun_*.csv"))[-days:][::-1]:
        try:
            d = f.stem.replace("dryrun_", "")
            df = pd.read_csv(f, dtype={"code": str}, encoding="utf-8-sig").fillna("")
            for r in df.to_dict("records")[::-1]:
                r["date"] = d
                rows.append(r)
        except Exception:
            pass
    return rows[:200]


def _real_perf(snap, cf, today=None, principal=None):
    """[§121] 본계좌 투자 원금·현재 평가(자동매매 기준)·누적 수익률.
    [§150] principal(사용자가 넣은 원금 {amount, date}) 이 있으면 원금 = 그 금액 + 기준일 '뒤'의 키움 입출금,
    투자 시작일 = 기준일. (키움 입출금 내역에 실제 입금이 안 보여서 — 12-21 확인)
    원금 = 입금 − 출금(키움 입출금 내역, cashflow.json). 현재 평가 = 총평가 − 직접 보유 종목의 평가손익
    (= 주문가능(100% 현금, 정산 전 매도 대금 포함) + 자동매매 보유 평가 + 직접 보유는 산 값 그대로) → 직접 산 종목의 오르내림은 빼고 자동매매 성과만.
    투자 시작일 = 10만 원 이상 첫 입금일(소액 시험 입금은 날짜에서 뺌)."""
    if principal and snap:
        base = str(principal["date"])
        later = [z for z in ((cf or {}).get("items") or []) if str(z.get("date", "")) > base]
        items = [{"date": base, "amount": int(principal["amount"])}] + later
        invested = sum(int(z["amount"]) for z in items)
        if invested <= 0:
            return None
        manual = 0.0
        for p in snap.get("positions") or []:
            q = float(p.get("qty") or 0)
            mq = q - float(p.get("bot_qty") if p.get("bot_qty") is not None else q)
            if q > 0 and mq > 0:
                manual += float(p.get("pnl") or 0) * mq / q
        value = float(snap.get("total_eval") or 0) - manual
        profit = value - invested
        try:
            days = (datetime.strptime(today or datetime.now().strftime("%Y%m%d"), "%Y%m%d") - datetime.strptime(base, "%Y%m%d")).days
        except Exception:
            days = None
        return {"invested": int(invested), "first": base, "start": base, "days": days, "source": "manual",
                "principal": {"amount": int(principal["amount"]), "date": base, "note": principal.get("note", ""),
                              "at": principal.get("at", "")},
                "value": int(round(value)), "profit": int(round(profit)), "pct": round(profit / invested * 100, 2),
                "manual_pnl": int(round(manual)), "n_flows": len(later), "fetched": (cf or {}).get("fetched"),
                "flows": [{"date": z["date"], "amount": int(z["amount"])} for z in items[-12:]]}
    if not snap or not cf or not cf.get("items"):
        return None
    items = cf["items"]
    invested = sum(int(z["amount"]) for z in items)
    if invested <= 0:
        return None
    big = [z for z in items if int(z["amount"]) >= 100_000]
    start = (big or items)[0]["date"]
    manual = 0.0
    for p in snap.get("positions") or []:
        q = float(p.get("qty") or 0)
        mq = q - float(p.get("bot_qty") if p.get("bot_qty") is not None else q)
        if q > 0 and mq > 0:
            manual += float(p.get("pnl") or 0) * mq / q
    value = float(snap.get("total_eval") or 0) - manual
    profit = value - invested
    try:
        days = (datetime.strptime(today or datetime.now().strftime("%Y%m%d"), "%Y%m%d") - datetime.strptime(start, "%Y%m%d")).days
    except Exception:
        days = None
    return {"invested": int(invested), "first": items[0]["date"], "start": start, "days": days,
            "value": int(round(value)), "profit": int(round(profit)), "pct": round(profit / invested * 100, 2),
            "manual_pnl": int(round(manual)), "n_flows": len(items), "fetched": cf.get("fetched"),
            "flows": [{"date": z["date"], "amount": int(z["amount"])} for z in items[-12:]]}


def _real_missed(days=30):
    """[§122] 본계좌 — 강도는 통과했는데 칸이 차서 못 산 신호(db/kiwoom_real/missed_YYYYMMDD.csv, 최근 days 개 파일)
    + 신호 종가 대비 최근 종가(macro_data/daily 최신) 수익률 — '샀으면 어땠을까'를 보려고."""
    files = sorted(REAL_DIR.glob("missed_*.csv"))[-days:]
    if not files:
        return {"rows": [], "last_date": None}
    last = None
    close = {}
    try:
        dl = sorted((BASE / "macro_data" / "daily").glob("*.csv"))
        if dl:
            last = dl[-1].stem
            d = pd.read_csv(dl[-1], dtype={"code": str}, encoding="utf-8-sig")
            d["code"] = d["code"].astype(str).str.zfill(6)
            col = next((c for c in d.columns if c in ("close", "종가")), None)
            if col:
                close = dict(zip(d["code"], pd.to_numeric(d[col], errors="coerce")))
    except Exception:
        pass
    rows = []
    for f in reversed(files):
        try:
            df = pd.read_csv(f, dtype={"code": str, "date": str, "signal_date": str}, encoding="utf-8-sig").fillna("")
        except Exception:
            continue
        for r in df.to_dict("records"):
            c = str(r.get("code", "")).zfill(6)
            c0 = float(r.get("close") or 0)
            cn = close.get(c)
            r["code"] = c
            r["last_close"] = None if cn is None or pd.isna(cn) else float(cn)
            r["ret_pct"] = round((r["last_close"] / c0 - 1) * 100, 2) if (r["last_close"] and c0 > 0) else None
            rows.append(r)
    return {"rows": rows[:80], "last_date": last}


def get_kiwoom_real():
    import real_account as RA
    import live_config as LC
    import kill_switch as KS
    out = get_kiwoom_mock(base_dir=REAL_DIR, acct="kiwoom_real", sidx_prefix="real_kiwoom")
    snap = out.get("snapshot") or {}
    out["connected"] = snap.get("profile") == "real"
    out["mode"] = RA.mode_info()
    out["mode_history"] = RA.mode_history(8)
    on, st = RA.halt_status()
    out["halt"] = dict(st or {}, on=on)
    kon, kst, kerr = KS.status("real")          # [2026-12-10] 본계좌 스위치(+전체)만 — 모의계좌 정지는 무관
    out["kill_switch"] = {"on": kon, "reason": (kst or {}).get("reason_text"), "at": (kst or {}).get("engaged_at"),
                          "account": (kst or {}).get("account"), "error": kerr}
    lc, _ = RA.read_json("loss_check.json")
    out["loss_check"] = lc or {}
    out["missed"] = _real_missed()                                       # [§122] 칸이 차서 못 산 신호
    try:                                                                 # [§156] 편입한 종목 — 다음 잔고 조회 전에도 자동매매로 보이게
        import real_manual as RM
        _ad = RM.adopted()
        _led = {str(c).zfill(6): r for c, r in RM._ledger_df().set_index("code").iterrows()} if _ad else {}
        for p in out.get("positions") or []:
            c = str(p.get("code", "")).zfill(6)
            if c in _ad:
                p["adopted"] = {"date": _ad[c].get("date"), "strategy": _ad[c].get("strategy")}
                if not p.get("bot") and c in _led:
                    p["bot"], p["bot_qty"], p["strategy"] = True, int(float(_led[c].get("qty") or p.get("qty") or 0)), _ad[c].get("strategy")
    except Exception as e:
        print(f"[real] 편입 표시 실패: {e}")
    try:                                                                 # [§138] 직접 매매 기록(자동 대조 + 수동)
        import real_manual as RM
        out["manual"] = {"rows": RM.recent(40), "probe": (REAL_DIR / "manual_probe.json").exists()}
    except Exception as e:
        out["manual"] = {"rows": [], "error": f"{type(e).__name__}: {str(e)[:120]}"}
    cf, _ = RA.read_json("cashflow.json")                              # [§121] 투자 원금·누적 수익률
    try:
        import real_manual as RM
        _pr = RM.get_principal()                                         # [§150] 직접 넣은 원금
    except Exception:
        _pr = None
    out["perf"] = _real_perf(snap, cf, principal=_pr)
    out["strat_pct"] = _strategy_pct(out.get("trades") or [], out.get("positions") or [])   # [§150] 퍼센트 기준 성과
    out["perf_fetched"] = (cf or {}).get("fetched")
    A = LC.account("kiwoom_real")
    out["config"] = {"daily_loss_limit": A.get("daily_loss_limit"), "loss_action": A.get("loss_action"),
                     "loss_action_label": LC.LOSS_ACTIONS.get(A.get("loss_action"), ""),
                     "mirror": A.get("mirror"), "fallback": A.get("fallback"),
                     "strategies": A["priority"], "slot_mode": A["slot_mode"], "cap": A.get("cap") or {},   # [§96.6]
                     "max_hold": A.get("max_hold"),                                                      # [§108]
                     "score": A.get("strength_version", "v2"),                                           # [§96.7]
                     "score_label": LC.REAL_SCORE_VERSIONS.get(A.get("strength_version", "v2"), ""),
                     "min_strength": A.get("min_strength"), "min_ai": A.get("min_ai"),                  # [§96.9]
                     "score_by": A.get("score_by") or {},
                     "min_by": A.get("min_strength_by") or {},
                     "rules": {s: {"holding": (A.get("holding") or {}).get(s) or 20,                       # [§156] 편입 안내용
                                   "stop": (A.get("stop") or {}).get(s), "take": (A.get("take") or {}).get(s)}
                               for s in (A.get("priority") or [])}}
    out["dryrun"] = _real_dryrun_rows()
    try:
        led = pd.read_csv(REAL_DIR / "kiwoom_positions.csv", dtype=str) if (REAL_DIR / "kiwoom_positions.csv").exists() else None
        out["bot_positions"] = 0 if led is None else int(len(led))
    except Exception:
        out["bot_positions"] = None
    out["ever_ran"] = any(LOG_DIR.glob("real_kiwoom_*.log"))
    out["log"] = tail_log(LOG_DIR / f"real_kiwoom_{datetime.now():%Y%m%d}.log", 40)
    out["status_log"] = tail_log(LOG_DIR / "run_real_status.log", 25)
    return out


@app.route("/api/real")
def api_real():
    try:
        return jsonify(_json_safe({"ok": True, **get_kiwoom_real()}))
    except Exception as e:
        return jsonify({"ok": False, "msg": f"{type(e).__name__}: {str(e)[:200]}"}), 500


def _real_guard(req):
    if not _same_origin_action(req):
        return jsonify({"ok": False, "msg": "대시보드 페이지에서만 실행할 수 있습니다(CSRF 차단)"}), 403
    if not _can_act(req):
        return jsonify({"ok": False, "msg": "이 PC 또는 로그인한 Tailscale 기기(폰)에서만 할 수 있습니다"}), 403
    _remote_notice(req, req.path)
    return None


@app.route("/api/real/mode", methods=["POST"])
def api_real_mode():
    """본계좌 모드 변경 — confirm=2(두 번 확인) 필수. 실주문(live)은 본계좌 연결(스냅샷)이 한 번은 확인된 뒤에만."""
    g = _real_guard(request)
    if g:
        return g
    import real_account as RA
    b = request.get_json(silent=True) or {}
    mode = str(b.get("mode", ""))
    if mode not in RA.MODES:
        return jsonify({"ok": False, "msg": "모드는 dryrun / live / off"}), 400
    if b.get("confirm") != 2:
        return jsonify({"ok": False, "msg": "두 번 확인이 필요합니다"}), 400
    if mode == "live":
        try:
            snap = json.loads((REAL_DIR / "snapshot.json").read_text(encoding="utf-8"))
        except Exception:
            snap = {}
        if snap.get("profile") != "real":
            return jsonify({"ok": False, "msg": "본계좌 연결이 아직 확인되지 않았습니다 — 드라이런을 한 번 이상 돌리거나 "
                                                "[본계좌 잔고 조회] 버튼으로 잔고가 보이는지 먼저 확인하세요"}), 409
    rec = RA.set_mode(mode, note=str(b.get("note", ""))[:200], who="dashboard")
    return jsonify({"ok": True, "mode": RA.mode_info(), "msg": f"모드: {RA.MODES[mode]}",
                    "changed_at": rec.get("changed_at")})


_FLOW_PROC: dict = {}   # [§152] 수급맵 수동 수집


@app.route("/api/flow")
def api_flow():
    """[§152] 실시간 수급맵 최신 판(db/flow/latest.json) — 조회 전용."""
    import flow_map as FM
    d = FM.load_latest() or {}
    age = None
    try:
        age = round((datetime.now() - datetime.strptime(d.get("at", ""), "%Y-%m-%d %H:%M")).total_seconds() / 60, 1)
    except Exception:
        pass
    p = _FLOW_PROC.get("p")
    return jsonify({"ok": bool(d), "data": d, "age_min": age, "running": bool(p and p.poll() is None),
                    "in_window": FM.in_window()})


@app.route("/api/flow/series")
def api_flow_series():
    import flow_map as FM
    code = str(request.args.get("code", "")).zfill(6)
    day = str(request.args.get("date", "")) or datetime.now().strftime("%Y%m%d")
    if not code.isdigit() or not day.isdigit():
        return jsonify({"ok": False, "msg": "코드·날짜가 이상합니다"}), 400
    return jsonify({"ok": True, "code": code, "series": FM.day_series(code, day)})


@app.route("/api/flow/run", methods=["POST"])
def api_flow_run():
    """[§152] 수급맵 지금 한 번 수집(조회 전용 — 주문 없음)."""
    if not _same_origin_action(request):
        return jsonify({"ok": False, "msg": "대시보드 페이지에서만 실행할 수 있습니다(CSRF 차단)"}), 403
    if not _can_act(request):
        return jsonify({"ok": False, "msg": "이 PC 또는 로그인한 Tailscale 기기(폰)에서만 할 수 있습니다"}), 403
    p = _FLOW_PROC.get("p")
    if p and p.poll() is None:
        return jsonify({"ok": False, "msg": "이미 수집 중입니다"}), 409
    logf = open(str(BASE / "logs" / "flow_manual.log"), "w", encoding="utf-8")
    _FLOW_PROC["p"] = _sp.Popen([_VENV_PYTHON if os.path.exists(_VENV_PYTHON) else sys.executable,
                                 str(BASE / "flow_map.py"), "--force"], cwd=str(BASE), stdout=logf,
                                stderr=_sp.STDOUT, creationflags=_NO_WIN)
    return jsonify({"ok": True, "msg": "수집 시작(30초~1분)"})


_HR_PROCS: dict = {}   # [§151] 보유 재점검 code -> Popen


def _hr_running(code):
    p = _HR_PROCS.get(code)
    return bool(p and p.poll() is None)


@app.route("/api/real/reassess", methods=["GET", "POST"])
def api_real_reassess():
    """[§151] 본계좌 보유 재점검(주문 없음). GET ?code= → 마지막 결과·진행 상태.
    POST {code, ai} → hold_reassess.py 를 따로 실행(일봉 전체를 읽는 계산이라 대시보드 프로세스 밖에서).
    ai=true 면 계산 뒤 PC 의 Claude Code(claude -p, 구독 로그인)로 설명·뉴스 확인."""
    import hold_reassess as HR
    if request.method == "GET":
        code = str(request.args.get("code", "")).zfill(6)
        r = HR.load_result(code) or {}
        return jsonify({"ok": True, "result": r, "running": _hr_running(code), "claude": bool(HR.find_claude())})
    if not _same_origin_action(request):
        return jsonify({"ok": False, "msg": "대시보드 페이지에서만 실행할 수 있습니다(CSRF 차단)"}), 403
    if not _can_act(request):
        return jsonify({"ok": False, "msg": "이 PC 또는 로그인한 Tailscale 기기(폰)에서만 할 수 있습니다"}), 403
    b = request.get_json(silent=True) or {}
    code = str(b.get("code", "")).strip().zfill(6)
    if not code.isdigit() or len(code) != 6:
        return jsonify({"ok": False, "msg": "종목코드가 이상합니다"}), 400
    if not HR.position_info(code, real_dir=str(REAL_DIR)):
        return jsonify({"ok": False, "msg": "본계좌 자동매매 보유 종목만 점검할 수 있습니다"}), 400
    if _hr_running(code):
        return jsonify({"ok": False, "msg": "이미 계산 중입니다 — 잠시 뒤 결과가 보입니다"}), 409
    ai = bool(b.get("ai"))
    old = HR.load_result(code) or {}
    ai_only = ai and old.get("ok") and old.get("today") == datetime.now().strftime("%Y%m%d") and not b.get("recompute")
    if not ai_only:
        try:
            import market_calendar as MC
            if MC.heavy_start_blocked():
                return jsonify({"ok": False, "msg": "지금은 매매·수집 시간이라 무거운 계산을 시작하지 않습니다 — "
                                                    + MC.heavy_hours_text()}), 409
        except Exception:
            pass
    if ai and not HR.find_claude():
        return jsonify({"ok": False, "msg": "이 PC 에서 Claude Code(claude)를 찾지 못했습니다 — 설치·로그인 방법은 설명서 §151. "
                                            "그동안은 [질문 복사]로 Claude 앱에 붙여 넣어 물어볼 수 있습니다"}), 400
    cmd = [_VENV_PYTHON if os.path.exists(_VENV_PYTHON) else sys.executable, str(BASE / "hold_reassess.py"), "--code", code]
    if ai:
        cmd.append("--ai-only" if ai_only else "--ai")
    logf = open(str(BASE / "logs" / f"hold_reassess_{code}.log"), "w", encoding="utf-8")
    _HR_PROCS[code] = _sp.Popen(cmd, cwd=str(BASE), stdout=logf, stderr=_sp.STDOUT, creationflags=_NO_WIN)
    return jsonify({"ok": True, "msg": "Claude 에게 묻는 중(보통 1~3분)" if ai_only else
                    ("계산 + Claude 설명 시작(몇 분)" if ai else "계산 시작(보통 1분 안팎)")})


@app.route("/api/real/adopt", methods=["POST"])
def api_real_adopt():
    """[§156] 직접 산 보유 종목을 자동매매로 편입 {code, strategy, date} / 되돌리기 {code, undo:true}.
    편입하면 그 전략 규칙(보유일·손절·익절)으로 프로그램이 자동 매도하고 전략 칸 1개를 쓴다. 주문은 내지 않는다."""
    g = _real_guard(request)
    if g:
        return g
    import real_manual as RM
    import live_config as LC
    b = request.get_json(silent=True) or {}
    code = str(b.get("code", "")).strip()
    if b.get("undo"):
        ok, msg = RM.unadopt(code)
        return jsonify({"ok": ok, "msg": msg}), (200 if ok else 400)
    A = LC.account("kiwoom_real")
    strat = str(b.get("strategy", "")).strip()
    if strat not in (A.get("priority") or []):
        return jsonify({"ok": False, "msg": "본계좌에서 쓰는 전략만 고를 수 있습니다"}), 400
    hold = (A.get("holding") or {}).get(strat) or 20
    ok, msg = RM.adopt(code, strat, b.get("date"), hold)
    return jsonify({"ok": ok, "msg": msg}), (200 if ok else 400)


@app.route("/api/real/principal", methods=["POST"])
def api_real_principal():
    """[§150] 본계좌 투자 원금 직접 입력 — {amount, date, note?} 또는 {clear: true}. 누적 수익률 계산용(주문 무관)."""
    g = _real_guard(request)
    if g:
        return g
    import real_manual as RM
    b = request.get_json(silent=True) or {}
    ok, msg = RM.clear_principal() if b.get("clear") else RM.set_principal(b.get("amount"), b.get("date"), b.get("note", ""))
    return jsonify({"ok": ok, "msg": msg}), (200 if ok else 400)


@app.route("/api/real/adjust", methods=["POST"])
def api_real_adjust():
    """[§144] 본계좌 매수 금액 수동 조정 — {key, amount, qty?, note?} 또는 {key, clear: true}. 표시·성과 계산용(주문·원장 안 바꿈)."""
    g = _real_guard(request)
    if g:
        return g
    import real_manual as RM
    b = request.get_json(silent=True) or {}
    key = str(b.get("key", ""))
    if b.get("clear"):
        ok, msg = RM.clear_adjust(key)
    else:
        ok, msg = RM.set_adjust(key, b.get("amount"), b.get("qty"), b.get("note", ""), b.get("orig_price"), b.get("orig_qty"))
    return jsonify({"ok": ok, "msg": msg}), (200 if ok else 400)


@app.route("/api/real/manual", methods=["POST"])
def api_real_manual():
    """[§138] 본계좌 직접 매매 기록 — action=add(직접 매도·매수 주문 취소 입력) / delete(자동 대조가 틀렸을 때 지움)."""
    g = _real_guard(request)
    if g:
        return g
    import real_manual as RM
    b = request.get_json(silent=True) or {}
    act = str(b.get("action", ""))
    if act == "add":
        ev = dict(b.get("ev") or {})
        ev["source"] = "manual"
        ok, msg = RM.record(ev)
        return jsonify({"ok": ok, "msg": msg}), (200 if ok else 400)
    if act == "delete":
        ok, msg = RM.delete(str(b.get("key", "")))
        return jsonify({"ok": ok, "msg": msg}), (200 if ok else 404)
    if act == "update":                                                  # [§140] 기록 수정
        ok, msg = RM.update(str(b.get("key", "")), dict(b.get("ev") or {}))
        return jsonify({"ok": ok, "msg": msg}), (200 if ok else 400)
    return jsonify({"ok": False, "msg": "action 은 add / delete / update"}), 400


@app.route("/api/real/halt", methods=["POST"])
def api_real_halt():
    """본계좌 신규 매수 정지/재개 — release 는 confirm=2, engage(지금 정지)는 confirm=1 이면 충분(안전한 쪽)."""
    g = _real_guard(request)
    if g:
        return g
    import real_account as RA
    b = request.get_json(silent=True) or {}
    act = str(b.get("action", ""))
    note = str(b.get("note", ""))[:200]
    if act == "release":
        if b.get("confirm") != 2:
            return jsonify({"ok": False, "msg": "두 번 확인이 필요합니다"}), 400
        ok = RA.halt_release(note or "대시보드에서 재개")
        return jsonify({"ok": True, "changed": ok, "msg": "신규 매수 재개" if ok else "이미 정지 상태가 아닙니다"})
    if act == "engage":
        if not b.get("confirm"):
            return jsonify({"ok": False, "msg": "확인이 필요합니다"}), 400
        ok = RA.halt_engage("manual", note or "대시보드에서 직접 정지")
        return jsonify({"ok": True, "changed": ok, "msg": "신규 매수 정지(매도는 계속)" if ok else "이미 정지 중입니다"})
    return jsonify({"ok": False, "msg": "action 은 release / engage"}), 400


# ══ 2026-10-22 AI·강도 가상매매 전략 설정(§68) — 강도매매 탭. 실계좌와 별개 파일(db/virtual_config.json) ══
# 저장 = virtual_config.save(검증·백업·적용일 이력). 장중 잠금 없음(주문이 없는 장부 시뮬). 화면은 두 번 확인, 서버는 confirm=2.
def _vc_live_names():
    import live_config as LC
    out = set()
    for a in LC.ACCOUNTS:
        out |= set(LC.account(a)["priority"])
    return out


@app.route("/api/virtual_config")
def api_virtual_config():
    import live_config as LC
    import virtual_config as VC
    cfg = VC.load()
    hist = cfg.get("history") or []
    today = datetime.now().strftime("%Y%m%d")
    active, pending = VC.state(today)
    src = pending or (active if active and not active.get("legacy") else None)
    draft = (src or {}).get("portfolios") or VC.default_portfolios()
    v2 = {}
    try:
        import strength_model as SM
        for f in (Path(SM.MODEL_DIR).glob("*.json") if Path(SM.MODEL_DIR).exists() else []):
            m = SM.load_model(f.stem)
            if m:
                v2[f.stem] = {"trained": m.get("trained"), "n": m.get("n"), "n_ic": len(m.get("ic", {}))}
    except Exception:
        pass
    ai_eng, ai_tr = [], None
    try:                                  # [§85] 개선 AI 모델에 들어 있는 전략(없는 전략은 AI 점수 없음)
        import ai_model as AIM
        _am = AIM.meta_info() or {}
        ai_eng, ai_tr = list(_am.get("engines") or []), _am.get("trained")
    except Exception:
        pass
    view = lambda e: None if not e else {"effective": e["effective"], "saved": e.get("saved"), "legacy": bool(e.get("legacy")),
                                         "desc": VC.describe_legacy(e) if e.get("legacy") else "",
                                         "portfolios": e.get("portfolios")}
    hist_v = [{"effective": e["effective"], "saved": e.get("saved"), "legacy": bool(e.get("legacy")),
               "desc": VC.describe_legacy(e) if e.get("legacy") else " / ".join(
                   f"{VC.LABEL[p]}: " + ", ".join(f"{s['engine']}({s['slots']})" for s in e["portfolios"][p]["strategies"])
                   for p in VC.PORTFOLIOS)} for e in sorted(hist, key=lambda x: x["effective"], reverse=True)[:8]]
    return jsonify({"ok": True, "active": view(active), "pending": view(pending), "draft": draft,
                    "fallback": cfg.get("_fallback"), "engines": _lc_engine_list(),
                    "live_names": sorted(_vc_live_names()), "aliases": LC.ALIAS, "v2_models": v2,
                    "ai_engines": ai_eng, "ai_trained": ai_tr,
                    "effective": VC.effective_date(), "slots_total": VC.SLOTS_TOTAL,
                    "default_slots": VC.DEFAULT_SLOTS, "slot_max": VC.SLOT_MAX,
                    "max_strategies": VC.MAX_STRATEGIES, "labels": VC.LABEL, "history": hist_v,
                    "capital0": _ap_capital0(),                                                         # [§149]
                    "legacy_now": VC.describe_legacy(VC.legacy_snapshot()) if not hist else ""})


def _vc_effective_msg(eff):
    return f"{eff[:4]}-{eff[4:6]}-{eff[6:]} 신호부터 새 설정 (그 전 기록·이미 산 종목은 종전 규칙 그대로)"


def _ap_capital0():
    """[§149] 강도·AI 가상매매 시작 돈(ai_paper_trader.CAPITAL0)."""
    try:
        import ai_paper_trader as AP
        return AP.CAPITAL0
    except Exception:
        return None


@app.route("/api/virtual_config/preview", methods=["POST"])
def api_virtual_config_preview():
    if not _same_origin_action(request):
        return jsonify({"ok": False, "msg": "대시보드 페이지에서만 실행할 수 있습니다(CSRF 차단)"}), 403
    if not _can_act(request):
        return jsonify({"ok": False, "msg": "이 PC 또는 로그인한 Tailscale 기기(폰)에서만 할 수 있습니다"}), 403
    import virtual_config as VC
    hold = {e["engine"]: e["holding"] for e in _lc_engine_list()}
    try:
        new = VC.clean((request.get_json(silent=True) or {}).get("portfolios"), hold)
    except (TypeError, ValueError) as e:
        return jsonify({"ok": False, "errors": [f"입력 값 오류: {e}"]}), 400
    errs = VC.validate(new, set(hold))
    eff = VC.effective_date()
    changes = []
    if not errs:
        prev = VC.entry_for(VC.load().get("history") or [], eff)
        changes = VC.diff(None if (prev is None or prev.get("legacy")) else prev["portfolios"], new)
    try:
        ov = [w["msg"] for w in _ov_check({p: [s["engine"] for s in new[p]["strategies"]] for p in VC.PORTFOLIOS})["warnings"]
              if set(w["places"]) & set(VC.PORTFOLIOS)]
    except Exception:
        ov = []
    return jsonify({"ok": not errs, "errors": errs, "changes": changes, "effective": _vc_effective_msg(eff), "overlap": ov})


@app.route("/api/virtual_config", methods=["POST"])
def api_virtual_config_save():
    if not _same_origin_action(request):
        return jsonify({"ok": False, "msg": "대시보드 페이지에서만 실행할 수 있습니다(CSRF 차단)"}), 403
    if not _can_act(request):
        return jsonify({"ok": False, "msg": "이 PC 또는 로그인한 Tailscale 기기(폰)에서만 할 수 있습니다"}), 403
    import virtual_config as VC
    b = request.get_json(silent=True) or {}
    if b.get("confirm") != 2:
        return jsonify({"ok": False, "msg": "두 번 확인이 필요합니다"}), 400
    hold = {e["engine"]: e["holding"] for e in _lc_engine_list()}
    try:
        new = VC.clean(b.get("portfolios"), hold)
        cfg, changes, eff = VC.save(new, note=str(b.get("note", ""))[:200], engine_names=set(hold))
    except (TypeError, ValueError) as e:
        return jsonify({"ok": False, "msg": str(e)[:400]}), 400
    msg = "저장됨 — " + _vc_effective_msg(eff)
    try:      # 강도 v2 를 고른 강도 포트의 전략 중 모델이 없는 것은 학습(전략당 1~3분, 없으면 v1 점수로 대체)
        import strength_model as SM
        miss = sorted({s["engine"] for s in new["strength"]["strategies"]
                       if new["strength"].get("strength_version") == "v2" and not SM.load_model(s["engine"])})
    except Exception:
        miss = []
    if miss:
        (BASE / "logs").mkdir(exist_ok=True)
        _sp.Popen([_VENV_PYTHON, str(BASE / "strength_model.py"), "--train", ",".join(miss)], cwd=str(BASE),
                  stdout=open(BASE / "logs" / "run_strength_v2_train.log", "w", encoding="utf-8", errors="replace"),
                  stderr=_sp.STDOUT, creationflags=_NO_WIN)
        msg += f" · 강도 v2 모델 학습 시작({', '.join(miss)})"
    try:      # [§85] AI 포트 전략 중 개선 AI 모델에 없는 것 → 재학습(학습표가 없으면 만들어서, 수 분)
        import ai_model as AIM
        _ae = set((AIM.meta_info() or {}).get("engines") or [])
        ai_miss = sorted({s["engine"] for s in new["ai"]["strategies"]} - _ae)
    except Exception:
        ai_miss = []
    if ai_miss:
        (BASE / "logs").mkdir(exist_ok=True)
        _sp.Popen([_VENV_PYTHON, str(BASE / "ai_model.py"), "--train"], cwd=str(BASE),
                  stdout=open(BASE / "logs" / "run_ai_model_train.log", "w", encoding="utf-8", errors="replace"),
                  stderr=_sp.STDOUT, creationflags=_NO_WIN)
        msg += f" · 개선 AI 재학습 시작({', '.join(ai_miss)} 포함)"
    try:
        import notifier
        notifier.safe_send("🧪 [AI·강도 가상매매 설정 변경]\n" + ("\n".join("· " + c for c in changes) or "· 변경 없음")
                           + "\n" + msg)
    except Exception:
        pass
    return jsonify({"ok": True, "msg": msg, "changes": changes})


# ══ 2026-10-23 전략 겹침 경고(§72) — 모의계좌·AI·강도 가상 설정 화면 공통. 표 = db/strategy_overlap.json(주간 갱신) ══
def _ov_saved_places():
    """저장된 설정 기준 4곳의 전략(엔진 이름) — 화면에서 한쪽만 편집 중일 때 다른 쪽 값으로 씀."""
    import live_config as LC
    import virtual_config as VC
    cfg = LC.load()
    out = {a: [s["engine"] for s in cfg["accounts"][a]["strategies"]] for a in LC.ACCOUNTS}
    act, pend = VC.state()
    e = pend or act
    if e and not e.get("legacy"):
        for p in VC.PORTFOLIOS:
            out[p] = [s["engine"] for s in e["portfolios"][p]["strategies"]]
    return out


def _ov_check(places):
    import strategy_overlap as SO
    m = SO.load()
    full = _ov_saved_places()
    full.update({k: list(v) for k, v in (places or {}).items() if k in SO.PLACES and isinstance(v, list)})
    return {"warnings": SO.warnings(full, m) if m else [], "available": bool(m),
            "generated": (m or {}).get("generated"), "window": (m or {}).get("window")}


@app.route("/api/strategy_overlap/check")
def api_strategy_overlap_check():
    """읽기 전용 — places(JSON: {kiwoom|kis|ai|strength: [엔진…]})에 없는 곳은 저장된 설정으로 채워 겹침 경고를 돌려준다."""
    try:
        places = json.loads(request.args.get("places") or "{}")
    except Exception:
        places = {}
    try:
        return jsonify({"ok": True, **_ov_check(places)})
    except Exception as e:
        return jsonify({"ok": False, "warnings": [], "available": False, "msg": str(e)[:200]})


_RECO_CACHE = {"key": None, "ev": None}


def _reco_eval():
    """[§86] 백테스트 종합 평가(strategy_reco.evaluate) — 근거 파일이 그대로면 재사용."""
    import strategy_reco as SR
    try:
        fs = list(_PBT_DIR.glob("pbt_*.json")) + list((_PBT_DIR / "archive").glob("pbt_*.json"))
        full = sorted((BASE / "results").glob("strategy_full_*.csv"))
        swp = BASE / "db" / "setting_sweep.json"                       # [§88] 설정 탐색 결과도 근거
        key = (len(fs), max((f.stat().st_mtime for f in fs), default=0), full[-1].name if full else "",
               swp.stat().st_mtime if swp.exists() else 0)
    except Exception:
        key = None
    if key is not None and _RECO_CACHE["key"] == key and _RECO_CACHE["ev"] is not None:
        return _RECO_CACHE["ev"]
    ev = SR.evaluate()
    _RECO_CACHE.update(key=key, ev=ev)
    return ev


_SWEEP_CACHE = {"mt": None, "d": None}


def _sweep_data():
    """[§87] db/setting_sweep.json(주간 강도·손절·익절 탐색) — 파일이 바뀌면 다시 읽음."""
    p = BASE / "db" / "setting_sweep.json"
    try:
        mt = p.stat().st_mtime
    except OSError:
        return None
    if _SWEEP_CACHE["mt"] != mt:
        try:
            _SWEEP_CACHE.update(mt=mt, d=json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            return _SWEEP_CACHE["d"]
    return _SWEEP_CACHE["d"]


def _place_family():
    """자리별 강도 방식(저장된 설정 기준): 모의계좌 = 계좌 strength_version, AI 포트 = ai, 강도 포트 = 그 포트 방식."""
    out = {"ai": "ai", "kiwoom": "v2", "kis": "v2", "strength": "v2"}
    try:
        import live_config as LC
        cfg = LC.load()
        for a in LC.ACCOUNTS:
            out[a] = cfg["accounts"][a].get("strength_version") or "v2"
    except Exception:
        pass
    try:
        import virtual_config as VC
        act, pend = VC.state()
        e = pend or act
        if e and not e.get("legacy"):
            out["strength"] = e["portfolios"]["strength"].get("strength_version") or "v2"
    except Exception:
        pass
    return out


def _sweep_advice(sw, engine, place, fam):
    """그 전략·자리의 탐색 결과 요약(없으면 None)."""
    if not sw:
        return None
    E_ = (sw.get("engines") or {}).get(engine)
    if not E_:
        return {"missing": True}
    if E_.get("error"):
        return {"error": E_["error"]}
    if fam not in ("v2", "ai"):
        return {"note": f"강도 {fam} 는 탐색하지 않음(v2·AI 만)"}
    f = (E_.get("families") or {}).get(fam) or {}
    if f.get("error") or not f.get("best"):
        return {"error": f.get("error") or "결과 없음", "family": fam}
    cur = next((c for c in E_.get("current") or [] if c.get("place") == place and c.get("family") == fam), None)
    return {"family": fam, "status": f.get("status"), "best": f.get("best"), "best_stats": f.get("best_stats"),
            "base_stats": f.get("base_stats"), "wins": f.get("wins"), "oos_pick": f.get("oos_pick"),
            "oos_base": f.get("oos_base"), "plateau": f.get("plateau"),
            "current": ({k: cur.get(k) for k in ("th", "stop", "take")} | {"lu": bool(cur.get("lu")), "stats": cur.get("stats")})
                       if cur else None,                     # [§91] lu = 상한가 마감 신호 제외(옛 탐색 결과엔 없음 → False)
            "updated": E_.get("updated")}


_PERF_PLACES = (("kiwoom", "키움 모의(종료)"), ("kis", "KIS 모의(종료)"), ("kiwoom_real", "본계좌"),
                ("ai", "AI 가상"), ("strength", "강도 가상"), ("disc", "공시 가상"),
                ("replay_v2", "재현·강도 v2"), ("replay_ai", "재현·개선 AI"))
# [2026-12-08] 재현(universe_replay, 국내 전체)은 선정 방식별로 칸을 나눈다 — 강도 v2 순 / 개선 AI 순.
#   '계좌 설정' 재현은 규칙이 같은 방식의 칸으로(세 계좌가 다 강도 v2 면 = 재현·강도 v2). 섞여 있으면(본계좌 일부 전략만 AI 등)
#   '재현·계좌 설정' 칸을 따로 붙인다. 거래대금 순(비교용)은 천억이 탭에 싣지 않음.
_REPLAY_ACCT = ("replay_acct", "재현·계좌 설정")
_REPLAY_ENS = ("replay_ens", "재현·v2+AI 평균")      # [2026-12-08] 두 점수 평균으로 고른 재현 — 결과에 있을 때만 칸


def _replay_place_map(rp):
    """재현 결과 → {모드: 천억이 칸}. mode_notes 에 빠진(계좌 설정과 같은) 방식이 있으면 계좌 설정 매매를 그 칸으로."""
    m = {"v2": "replay_v2", "ai": "replay_ai", "ens": _REPLAY_ENS[0]}
    notes = (rp or {}).get("mode_notes") or {}
    m["account"] = "replay_v2" if "v2" in notes else "replay_ai" if "ai" in notes else _REPLAY_ACCT[0]
    return m


def _perf_cell():
    return {"n": 0, "wins": 0, "sum_pct": 0.0, "pnl": 0, "open_n": 0, "open_sum": 0.0, "open_k": 0}


def _perf_out(c):
    n, k = c["n"], c["open_k"]
    return {"n": n, "win_pct": round(c["wins"] / n * 100, 1) if n else None,
            "avg_pct": round(c["sum_pct"] / n, 2) if n else None, "pnl": int(c["pnl"]),
            "open_n": c["open_n"], "open_avg_pct": round(c["open_sum"] / k, 2) if k else None}


def _num_or_none(v):
    try:
        x = float(v)
        return round(x, 2) if x == x else None
    except (TypeError, ValueError):
        return None


def _paper_scores(pl, t):
    """[§193] 가상매매 한 줄 → 펼침 표 점수. 강도·공시 가상은 score 가 곧 강도, AI 가상은 strength(강도) + ai_score(AI 확률).
    옛 결과(strength 없음)의 AI 가상은 강도 칸이 비고 AI 확률만."""
    st = _num_or_none(t.get("strength"))
    if pl == "ai":
        return {"score": st, "ai_score": _num_or_none(t.get("score"))}
    return {"score": st if st is not None else _num_or_none(t.get("score"))}


def get_strategy_perf_all(date_from="", date_to="", trades_for=""):
    """[§98] 전략 × 매매처 성과 — 진입일이 [date_from, date_to] 인 매매만(빈칸 = 전체).
    [2026-12-07] 재현 2칸(universe_replay_latest.json — 3계좌 합, 가정 매매라 '합계'엔 안 넣음) ·
    trades_for=엔진 이름이면 그 전략의 매매 한 줄씩(모든 매매처)도 'trades' 로 돌려준다(천억이 탭 펼침 목록).
    모의·본계좌: 주문 로그 FIFO 왕복 매매, 수익률·손익은 매매비용(수수료·거래세) 뺀 값(_net_pnl — 가상매매와 같은 기준).
    보유: 지금 잔고(비용 뺀 평가 %), 본계좌는 프로그램이 산 종목만. 가상: ai_paper_result.json(비용 0.33% 뺀 값).
    전략 이름은 엔진 이름으로 맞춘다(라이브 별칭 → 엔진)."""
    import live_config as LC
    lo = str(date_from or "").replace("-", "")[:8]
    hi = str(date_to or "").replace("-", "")[:8]
    inr = lambda d: bool(d) and (not lo or str(d)[:8] >= lo) and (not hi or str(d)[:8] <= hi)   # noqa: E731
    cells, notes = {}, {}
    want = (LC.engine_name(str(trades_for).strip()) or str(trades_for).strip()) if trades_for else ""
    items = []

    def eng_of(s):
        return LC.engine_name(str(s or "").strip()) or "기타"

    def cell(eng, pl):
        return cells.setdefault(eng_of(eng), {}).setdefault(pl, _perf_cell())

    def item(pl, eng, **kw):
        if want and eng_of(eng) == want:
            items.append(dict({"place": pl}, **kw))

    def from_account(pl, data, bot_only=False):
        for t in data.get("trades") or []:
            if t.get("open") or not inr(t.get("buy_date")):
                continue
            r = _net_pnl(t.get("qty"), t.get("buy_price"), t.get("sell_price"), on=t.get("sell_date"))
            if r is None:
                continue
            c = cell(t.get("strategy"), pl)
            c["n"] += 1
            c["wins"] += 1 if r["net"] > 0 else 0
            c["sum_pct"] += r["pct"]
            c["pnl"] += r["net"]
            item(pl, t.get("strategy"), code=t.get("code", ""), name=t.get("name", ""), buy_date=t.get("buy_date"),
                 buy_price=t.get("buy_price"), qty=t.get("qty"), sell_date=t.get("sell_date"),
                 sell_price=t.get("sell_price"), pct=round(r["pct"], 2), pnl=int(r["net"]),
                 status=t.get("reason") or "청산", score=_num_or_none(t.get("score_ic")))   # [§193] 매수 판정 점수
        if want:                                 # 보유 중인 로트(주문 로그) — 평가 %는 잔고에서
            pp = {str(p.get("code", "")).zfill(6): p.get("pnl_pct") for p in data.get("positions") or [] if p.get("code")}
            for t in data.get("trades") or []:
                if not t.get("open") or ((lo or hi) and not inr(t.get("buy_date"))):
                    continue
                item(pl, t.get("strategy"), code=t.get("code", ""), name=t.get("name", ""),
                     buy_date=t.get("buy_date"), buy_price=t.get("buy_price"), qty=t.get("qty"),
                     sell_date="", sell_price="", pct=pp.get(str(t.get("code", "")).zfill(6)), pnl="",
                     status="보유중", score=_num_or_none(t.get("score_ic")))
        for p in data.get("positions") or []:
            if bot_only and not p.get("bot"):
                continue
            if (lo or hi) and not inr(p.get("entry_date")):
                continue
            c = cell(p.get("strategy"), pl)
            c["open_n"] += 1
            if p.get("pnl_pct") is not None:
                c["open_sum"] += float(p["pnl_pct"]); c["open_k"] += 1

    for pl, fn in (("kiwoom", lambda: get_kiwoom_mock()), ("kis", lambda: get_kis_mock()),
                   ("kiwoom_real", lambda: get_kiwoom_mock(base_dir=REAL_DIR, acct="kiwoom_real",
                                                           sidx_prefix="real_kiwoom"))):
        try:
            from_account(pl, fn(), bot_only=(pl == "kiwoom_real"))
        except Exception as e:
            notes[pl] = f"읽기 실패: {type(e).__name__}"
    try:                                         # 본계좌 드라이런 — 실현 성과 없음, '냈을 매수' 건수만
        import real_account as RA
        mode = RA.get_mode()
        notes.setdefault("kiwoom_real", {"live": "실주문", "dryrun": "드라이런 — 실주문 성과 없음(냈을 매수 건수는 칸 아래)",
                                         "off": "꺼짐"}.get(mode, mode))
        for f in sorted(REAL_DIR.glob("dryrun_*.csv")):
            d = f.stem.replace("dryrun_", "")
            if not inr(d):
                continue
            try:
                df = pd.read_csv(f, dtype=str, encoding="utf-8-sig").fillna("")
            except Exception:
                continue
            for s in df[df["side"] == "buy"]["strategy"]:
                c = cell(s, "kiwoom_real")
                c["dry"] = c.get("dry", 0) + 1
    except Exception:
        pass
    ap = get_ai_paper()
    for pl in ("ai", "strength", "disc"):          # [§180] 공시 가상
        P = ((ap or {}).get("portfolios") or {}).get(pl) or {}
        for t in P.get("trades") or []:
            if not inr(t.get("entry_date")):
                continue
            try:
                v = float(t.get("net_pct"))
            except (TypeError, ValueError):
                continue
            c = cell(t.get("strategy"), pl)
            c["n"] += 1
            c["wins"] += 1 if v > 0 else 0
            c["sum_pct"] += v
            c["pnl"] += int(float(t.get("pnl") or 0))
            item(pl, t.get("strategy"), code=t.get("code", ""), name=t.get("name", ""), buy_date=t.get("entry_date"),
                 buy_price=t.get("entry_px"), qty=t.get("qty", ""), sell_date=t.get("exit_date"),
                 sell_price=t.get("exit_px"), pct=round(v, 2), pnl=int(float(t.get("pnl") or 0)),
                 status=t.get("reason") or "청산", **_paper_scores(pl, t))
        for p in P.get("positions") or []:
            if (lo or hi) and not inr(p.get("entry_date")):
                continue
            c = cell(p.get("strategy"), pl)
            c["open_n"] += 1
            if p.get("pnl_pct") is not None:
                c["open_sum"] += float(p["pnl_pct"]); c["open_k"] += 1
            item(pl, p.get("strategy"), code=p.get("code", ""), name=p.get("name", ""), buy_date=p.get("entry_date"),
                 buy_price=p.get("entry_px", ""), qty=p.get("qty", ""), sell_date="", sell_price="",
                 pct=p.get("pnl_pct"), pnl="", status="보유중", **_paper_scores(pl, p))
    # [2026-12-07] 6/30~ 계좌 규칙 재현(universe_replay) — 3계좌 합, 국내 전체
    rp = None
    try:
        f = RESULTS_DIR / "universe_replay_latest.json"
        rp = json.loads(f.read_text(encoding="utf-8")) if f.exists() else None
    except Exception as e:
        notes["replay_v2"] = notes["replay_ai"] = f"읽기 실패: {type(e).__name__}"
    pmap = _replay_place_map(rp)
    used_pl = set()
    for t in (rp or {}).get("trades") or []:
        pl = pmap.get(t.get("모드", "account"))
        if not pl:                                       # 거래대금 순(비교용)은 싣지 않음
            continue
        if t.get("유니버스") not in (None, "국내 전체"):   # 통합 전 결과 파일의 '코스닥만' 줄은 버림
            continue
        used_pl.add(pl)
        if not inr(t.get("매수일")):
            continue
        try:
            v = float(t.get("수익률%"))
        except (TypeError, ValueError):
            continue
        c = cell(t.get("전략"), pl)
        opened = t.get("청산사유") == "보유중(평가)"
        if opened:
            c["open_n"] += 1; c["open_sum"] += v; c["open_k"] += 1
        else:
            c["n"] += 1
            c["wins"] += 1 if v > 0 else 0
            c["sum_pct"] += v
            c["pnl"] += int(float(t.get("손익(원)") or 0))
        item(pl, t.get("전략"), code=t.get("종목코드", ""), name=t.get("종목명", ""), buy_date=t.get("매수일"),
             buy_price=t.get("매수가"), qty=t.get("수량"), sell_date=t.get("매도일") or "",
             sell_price=t.get("매도가") if not opened else "", pct=v,
             pnl=int(float(t.get("손익(원)") or 0)), status=("보유중" if opened else t.get("청산사유") or "청산"),
             account=t.get("계좌", ""), score=_num_or_none(t.get("점수")),
             selection=t.get("선정") or (rp or {}).get("selection") or "거래대금 순")
    if rp:
        tail = (f" · {rp.get('universe') or '국내 전체'}" + (f" · 계좌마다 최대 {rp['max_hold']}종목" if rp.get("max_hold") else "")
                + f" · 6/30~ 지금 계좌 규칙({rp.get('generated', '')}) · 3계좌 합 — 가정 매매라 합계 제외")
        ml = rp.get("mode_labels") or {}
        acct = ml.get("account") or "계좌 설정"
        for pl, lab in (("replay_v2", "강도 v2 점수 순"), ("replay_ai", "개선 AI 점수 순"),
                        (_REPLAY_ENS[0], "강도 v2·개선 AI 점수 평균 순"), (_REPLAY_ACCT[0], acct)):
            if pmap["account"] == pl and pl != _REPLAY_ACCT[0]:
                lab += f" (= {acct})"
            notes.setdefault(pl, f"선정: {lab}{tail}")
    else:
        notes.setdefault("replay_v2", "아직 없음 — 백테스트 탭 6/30~ 계좌 재현")
        notes.setdefault("replay_ai", notes["replay_v2"])
    if ap:
        notes.setdefault("ai", f"가상(1천만원·{ap.get('start', '')}~, 갱신 {ap.get('updated', '')})")
        notes.setdefault("strength", notes["ai"])
        notes.setdefault("disc", notes["ai"] + " · 강도 가상 + 공시 규칙(§180)")
    try:
        import virtual_config as VC
        usage = VC.strategy_usage()
    except Exception:
        usage = {}
    rows = []
    for e in sorted(set(cells) | set(usage)):
        cs = {pl: dict(_perf_out(c), **({"dry": c["dry"]} if c.get("dry") else {})) for pl, c in cells.get(e, {}).items()}
        tot = _perf_cell()
        for pl, c in cells.get(e, {}).items():
            if pl == "replay" or pl.startswith("replay_"):   # 재현은 가정 매매 — 실제·가상 매매 합계에 섞지 않는다
                continue
            for k in ("n", "wins", "sum_pct", "pnl", "open_n", "open_sum", "open_k"):
                tot[k] += c[k]
        rows.append({"engine": e, "cells": cs, "total": _perf_out(tot),
                     "uses": [{"place": u["place"], "label": u["label"], "slots": u.get("slots")} for u in usage.get(e, [])]})
    rows.sort(key=lambda r: (-(r["total"]["n"] + r["total"]["open_n"]), r["engine"]))
    pls = list(_PERF_PLACES) + [x for x in (_REPLAY_ENS, _REPLAY_ACCT) if x[0] in used_pl]
    out = {"places": [{"key": k, "label": lab, "note": notes.get(k, "")} for k, lab in pls],
           "rows": rows, "from": lo, "to": hi}
    if want:
        items.sort(key=lambda x: (str(x.get("buy_date") or ""), str(x.get("sell_date") or "99999999")), reverse=True)
        out["trades"] = items
        out["engine"] = want
    return out


@app.route("/api/strategy_perf_all")
def api_strategy_perf_all():
    """[§98] 읽기 전용 — 천억이 탭 '전략별 성과(모든 매매)'. ?trades=엔진 이면 그 전략 매매 목록도(2026-12-07)."""
    try:
        return jsonify({"ok": True, **get_strategy_perf_all(request.args.get("from", ""), request.args.get("to", ""),
                                                            request.args.get("trades", ""))})
    except Exception as e:
        return jsonify({"ok": False, "msg": f"{type(e).__name__}: {str(e)[:200]}"})


@app.route("/api/strategy_reco")
def api_strategy_reco():
    """[§86] 읽기 전용 — places(JSON: {kiwoom|kis|ai|strength: [지금 고른 엔진…]}) 마다 안 고른 좋은 전략 추천."""
    import strategy_reco as SR
    try:
        places = json.loads(request.args.get("places") or "{}")
    except Exception:
        places = {}
    try:
        ev = _reco_eval()
        names = {e["engine"] for e in _lc_engine_list()}
        sw, fams = _sweep_data(), _place_family()
        try:                                     # [§98] 지금 고른 전략도 '다른 곳에서 쓰는지' 표시
            import virtual_config as VC
            _usage = VC.strategy_usage()
        except Exception:
            _usage = {}
        out = {}
        for pl, sel in places.items():
            if pl not in ("kiwoom", "kis", "ai", "strength"):
                continue
            sel = [x for x in (sel or []) if isinstance(x, str)]
            rec, info = SR.recommend(pl, sel, engines=names, ev=ev)
            for r in rec:
                r["advice"] = _sweep_advice(sw, r["engine"], pl, fams.get(pl, "v2"))
            se = []
            for e in sel:
                a_ = ev[0].get(e)
                se.append({"engine": e, "score": round(a_["score"] * 100) if a_ else None,
                           "cagr": round(a_["cagr"], 1) if a_ and a_["cagr"] is not None else None,
                           "advice": _sweep_advice(sw, e, pl, fams.get(pl, "v2")),
                           "used_elsewhere": [{"place": u["place"], "label": u["label"], "slots": u.get("slots"),
                                               "pending": bool(u.get("pending"))}
                                              for u in _usage.get(e, []) if u["place"] != pl]})
            out[pl] = {"recos": rec, "selected": se, "family": fams.get(pl, "v2")}
        return jsonify({"ok": True, "places": out, "info": ev[1], "min_score": round(SR.MIN_SCORE * 100),
                        "sweep": ({"generated": sw.get("generated"), "from_year": sw.get("from_year"), "rule": sw.get("rule"),
                                   "fine": bool(sw.get("fine"))}
                                  if sw else None)})
    except Exception as e:
        return jsonify({"ok": False, "msg": f"{type(e).__name__}: {str(e)[:200]}"})


@app.route("/api/pbt/jobs")
def api_pbt_jobs():
    """지난 기간 백테스트 기록(최신순) — 요약만. 전체 결과는 /api/pbt/status?job= 로 연다. (2026-10-19)"""
    out = []
    files = sorted(_PBT_DIR.glob("pbt_*.json"), key=lambda p: p.stat().st_mtime, reverse=True) if _PBT_DIR.exists() else []
    for p in files:
        if not _PBT_JOB_RE.fullmatch(p.stem):
            continue
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue                                   # 쓰는 중이거나 깨진 파일
        prm = d.get("params") or {}
        rs = [r for r in d.get("results") or [] if r.get("cagr") is not None]
        base = [r for r in rs if r.get("strength_min") is None] or rs
        top = sorted(base, key=lambda r: -float(r["cagr"]))[:5]
        lk = d.get("luck") or {}
        out.append({
            "job": p.stem, "status": d.get("status"), "started": d.get("started"),
            "finished": d.get("finished"), "elapsed_sec": d.get("elapsed_sec"),
            "start": prm.get("start"), "end": prm.get("eff_end") or prm.get("end"),
            "names": prm.get("names") or [], "strength": prm.get("strength") or [], "luck": bool(prm.get("luck")),
            "stop": prm.get("stop"), "take": prm.get("take"), "exit_mode": prm.get("exit_mode"),
            "strength_version": prm.get("strength_version"), "skip_limitup": bool(prm.get("skip_limitup")),
            "slots": prm.get("slots"), "rank": prm.get("rank"),
            "market_cagr": (d.get("market") or {}).get("cagr"),
            "n_results": len(d.get("results") or []), "n_warn": len(d.get("warnings") or []),
            "error": d.get("error"),
            "top": [{"strategy": r["strategy"], "cagr": r.get("cagr"), "mdd": r.get("mdd"),
                     "sharpe": r.get("sharpe"), "n_trades": r.get("n_trades"), "total_ret": r.get("total_ret")}
                    for r in top],
            "luck_sum": {k: lk.get(k) for k in ("spa_cash", "pbo", "dsr", "best")} if "pbo" in lk else None,
        })
    return jsonify({"ok": True, "jobs": out})


@app.route("/api/pbt/status")
def api_pbt_status():
    job = request.args.get("job", "")
    if not _PBT_JOB_RE.fullmatch(job):
        return jsonify({"ok": False, "msg": "잘못된 작업 ID"}), 400
    path = _PBT_DIR / f"{job}.json"
    p = _PBT_PROC["proc"]
    alive = p is not None and p.poll() is None and _PBT_PROC["job"] == job
    if not path.exists():
        return jsonify({"ok": True, "job": job, "status": "starting" if alive else "missing"})
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return jsonify({"ok": True, "job": job, "status": "running"})   # 쓰는 중(원자적 교체 직전)
    if d.get("status") == "running" and not alive and _PBT_PROC["job"] == job and p is not None:
        d["status"] = "error"
        d["error"] = "실행 프로세스가 비정상 종료됨 — logs/run_period_backtest.log 확인"
    d["ok"] = True
    return jsonify(d)


@app.route("/api/pbt/trades")
def api_pbt_trades():
    """[§135] 기간 백테스트 한 줄(전략 또는 '전략 ≥강도')에서 실제로 산 매매 — 줄 이름을 누를 때만 읽는다."""
    job, row = request.args.get("job", ""), request.args.get("row", "")
    if not _PBT_JOB_RE.fullmatch(job):
        return jsonify({"ok": False, "msg": "잘못된 작업 ID"}), 400
    for path in (_PBT_DIR / "trades" / f"{job}.json", _PBT_DIR / "archive" / "trades" / f"{job}.json"):
        if path.exists():
            try:
                d = json.loads(path.read_text(encoding="utf-8"))
            except Exception as e:
                return jsonify({"ok": False, "msg": f"내역 읽기 실패: {type(e).__name__}"})
            if row not in d:
                return jsonify({"ok": False, "msg": "이 줄의 매매 내역이 없습니다"})
            return jsonify({"ok": True, "row": row, "trades": d[row]})
    return jsonify({"ok": False, "msg": "이 계산은 매매 내역을 저장하기 전 결과입니다 — 같은 조건으로 다시 계산하면 보입니다"})


# ── 9c. 부족한 데이터 수동 수집 (2026-10-18) ─────────────────────────────────────
# 테스트기 점검에서 '데이터 부족'이 나오면 그 구간을 버튼으로 수집한다.
# 실제 수집은 collect_aux.py(별도 프로세스)가 기존 수집기를 기간 인자로 부른다 — 명령은 그 표(KINDS)에서만 만든다.
# 동시 1건(KRX 스로틀·키움 키 공유). 상태는 db/period_bt/collect_{kind}.json.
_COLLECT_PROC = {"proc": None, "kind": None}
_COLLECT_STALE_SEC = 90          # 실행기가 5초마다 상태를 쓴다 — 이보다 오래 안 바뀌면 중단된 것


def _collect_state(C, kind):
    path = Path(C.state_path(kind))
    if not path.exists():
        return None
    try:
        st = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"status": "running"}                    # 원자적 교체 직전
    p = _COLLECT_PROC["proc"]
    alive = p is not None and p.poll() is None and _COLLECT_PROC["kind"] == kind
    if st.get("status") == "running" and not alive and _time.time() - path.stat().st_mtime > _COLLECT_STALE_SEC:
        st["status"] = "stale"
        st["error"] = f"실행기가 멈췄습니다(대시보드 재시작·PC 종료 등) — logs/collect_{kind}.log 확인 후 다시 수집"
    return st


@app.route("/api/pbt/collect_status")
def api_pbt_collect_status():
    import collect_aux as C
    kinds = [{"kind": k, "label": v["label"], "src": v["src"], "eta": v["eta"], "range": v["range"],
              "aux": v["aux"], "state": _collect_state(C, k)} for k, v in C.KINDS.items()]
    cov = None
    try:
        import period_backtest as P
        cov = json.load(open(P.COVERAGE_JSON, encoding="utf-8")).get("items")
    except Exception:
        pass
    p = _COLLECT_PROC["proc"]
    running = _COLLECT_PROC["kind"] if (p is not None and p.poll() is None) else None
    if not running:                       # collect_all.bat 처럼 대시보드 밖에서 돈 수집
        try:
            if _time.time() - os.path.getmtime(C.LOCK_PATH) < C.LOCK_STALE_SEC:
                running = "external"
        except OSError:
            pass
    return jsonify({"ok": True, "kinds": kinds, "aux_to_kind": C.AUX_TO_KIND, "coverage": cov,
                    "all": _collect_state(C, "all"), "plan_note": f"개인·공매도 = 가격 데이터 시작일부터, "
                    f"신용 = {C.CREDIT_SINCE} 부터 · 빈 날만", "running": running})


@app.route("/api/pbt/collect", methods=["POST"])
def api_pbt_collect():
    if not _same_origin_action(request):
        return jsonify({"ok": False, "msg": "대시보드 페이지에서만 실행할 수 있습니다(CSRF 차단)"}), 403
    if not _can_act(request):
        return jsonify({"ok": False, "msg": "이 PC 또는 로그인한 Tailscale 기기(폰)에서만 할 수 있습니다"}), 403
    import collect_aux as C
    b = request.get_json(silent=True) or {}
    kind, start, end = str(b.get("kind", "")), str(b.get("start", "")), str(b.get("end", ""))
    if kind != "all" and kind not in C.KINDS:
        return jsonify({"ok": False, "msg": f"알 수 없는 수집 종류: {kind[:30]}"}), 400
    if kind != "all" and (not (_DATE_RE.fullmatch(start) and _DATE_RE.fullmatch(end)) or start > end):
        return jsonify({"ok": False, "msg": "날짜는 YYYYMMDD 8자리, 시작 ≤ 종료"}), 400
    p = _COLLECT_PROC["proc"]
    if p is not None and p.poll() is None:
        return jsonify({"ok": False, "msg": f"이미 수집 중({_COLLECT_PROC['kind']}) — 끝난 뒤 다시 시도",
                        "kind": _COLLECT_PROC["kind"]}), 409
    # collect_all.bat 로 돌고 있는 수집도 막는다 — 실행기가 5초마다 자물쇠 파일을 갱신
    try:
        if _time.time() - os.path.getmtime(C.LOCK_PATH) < C.LOCK_STALE_SEC:
            return jsonify({"ok": False, "msg": "다른 수집(collect_all.bat 등)이 실행 중 — 끝난 뒤 다시 시도"}), 409
    except OSError:
        pass
    cmd = [_VENV_PYTHON, str(BASE / "collect_aux.py"), "--kind", kind]
    if kind != "all":
        cmd += ["--start", start, "--end", end]
    try:
        (BASE / "logs").mkdir(exist_ok=True)
        logf = open(BASE / "logs" / "run_collect_aux.log", "w", encoding="utf-8", errors="replace")
        _COLLECT_PROC["proc"] = _sp.Popen(cmd, cwd=str(BASE), stdout=logf, stderr=_sp.STDOUT,
                                          creationflags=_NO_WIN)
        _COLLECT_PROC["kind"] = kind
        lab = "부족분 한 번에" if kind == "all" else C.KINDS[kind]["label"]
        return jsonify({"ok": True, "kind": kind, "msg": f"{lab} 수집 시작"})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)[:150]}), 500


# ── 10. HTML ───────────────────────────────────────────────────────────────────

HTML = """\
<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<title>천억이 대시보드 v4</title>
<style>
@import url('https://cdn.jsdelivr.net/gh/orioncactus/pretendard/dist/web/static/pretendard.css');
*{box-sizing:border-box;margin:0;padding:0;font-family:'Pretendard',system-ui,sans-serif;}
body{background:#0b0f19;color:#e2e8f0;font-size:14px;line-height:1.5;}
a{color:#60a5fa;text-decoration:none;transition:color .2s}
a:hover{color:#93c5fd}
/* 제어판 버튼 */
.runbtn{background:#1e293b;border:1px solid #334155;color:#f8fafc;padding:6px 14px;border-radius:6px;cursor:pointer;font-size:13px;font-weight:500;transition:all .2s;box-shadow:0 1px 2px rgba(0,0,0,.1)}
.runbtn:hover{background:#2dd4bf;border-color:#14b8a6;color:#042f2e;transform:translateY(-1px)}
.runbtn.danger{border-color:#7f1d1d;color:#fca5a5}
.runbtn.danger:hover{background:#ef4444;border-color:#b91c1c;color:#fff}
.runbtn.stale{background:#450a0a;border-color:#dc2626;color:#fca5a5;animation:stalepulse 1.6s ease-in-out infinite}
.runbtn.stale::before{content:"\\26A0 ";color:#ef4444}
@keyframes stalepulse{0%,100%{box-shadow:0 0 2px 0 #dc2626}50%{box-shadow:0 0 10px 2px #dc2626}}
.runbtn.fix-focus{outline:3px solid #fbbf24;outline-offset:3px}
.fix-link{color:#fbbf24;text-decoration:underline;cursor:pointer;margin-left:4px;white-space:nowrap}
/* header */
header{background:rgba(15,23,42,.85);backdrop-filter:blur(8px);padding:12px 20px;display:flex;justify-content:space-between;align-items:center;border-bottom:1px solid #1e293b;position:sticky;top:0;z-index:20;box-shadow:0 4px 6px -1px rgba(0,0,0,.1)}
header h1{font-size:18px;font-weight:700;letter-spacing:-.02em;color:#f8fafc}
#ts{font-size:12px;color:#94a3b8}
button#btn-refresh{background:#3b82f6;border:none;color:#fff;padding:6px 14px;border-radius:6px;font-weight:600;transition:background .2s;cursor:pointer}
button#btn-refresh:hover{background:#2563eb}
/* freshness banner */
#freshness-banner{padding:6px 20px;font-size:13px;font-weight:500}
.fresh-ok{color:#10b981}.fresh-warn{color:#f59e0b}.fresh-err{color:#ef4444;font-weight:700}
/* tabs */
.tabs{display:flex;gap:8px;border-bottom:1px solid #1e293b;background:#0f172a;padding:8px 20px 0}
.tab{padding:10px 16px;cursor:pointer;font-size:14px;font-weight:600;color:#64748b;border-bottom:3px solid transparent;border-radius:6px 6px 0 0;transition:all .2s;margin-bottom:-1px;white-space:nowrap}
.tab:hover{color:#e2e8f0;background:#1e293b}
.tab.active{color:#38bdf8;border-bottom-color:#38bdf8;background:#1e293b}
/* tab content */
.tab-content{display:none;padding:24px 20px;animation:fadeIn .3s ease}
@keyframes fadeIn{from{opacity:0;transform:translateY(5px)}to{opacity:1;transform:translateY(0)}}
.tab-content.active{display:block}
/* cards / sections */
.section{background:#111827;border:1px solid #1f2937;border-radius:12px;padding:20px;margin-bottom:20px;box-shadow:0 4px 6px -1px rgba(0,0,0,.1)}
.section h2{font-size:14px;font-weight:700;color:#9ca3af;margin-bottom:16px;text-transform:uppercase;letter-spacing:1px;display:flex;align-items:center}
/* stat boxes */
.stats-row{display:flex;flex-wrap:wrap;gap:16px}
.stat{background:#1f2937;border:1px solid #374151;border-radius:10px;padding:16px;min-width:130px;flex:1;box-shadow:inset 0 1px 0 rgba(255,255,255,.05);transition:transform .2s}
.stat:hover{transform:translateY(-2px)}
.stat .v{font-size:24px;font-weight:800;letter-spacing:-.02em;color:#f8fafc;line-height:1.2}
.stat .l{font-size:12px;font-weight:500;color:#9ca3af;margin-top:6px;text-transform:uppercase;letter-spacing:.5px}
/* colors */
.pos{color:#10b981}.neg{color:#ef4444}.neu{color:#cbd5e1}
/* tables */
table{width:100%;border-collapse:separate;border-spacing:0;font-size:13px}
th{text-align:left;color:#9ca3af;font-weight:600;padding:10px 12px;border-bottom:2px solid #374151;background:#111827;position:sticky;top:0;font-size:12px;text-transform:uppercase;letter-spacing:.5px}
td{padding:12px;border-bottom:1px solid #1f2937;color:#e2e8f0;transition:background .2s}
tbody tr:hover td{background:#1f2937;box-shadow:inset 2px 0 0 #38bdf8}
.r{text-align:right}
/* 모의투자 슬롯 아코디언 */
.slotitem{background:#1f2937;border:1px solid #374151;border-radius:8px;margin-bottom:8px;overflow:hidden;transition:all .2s;width:100%}
.slotitem:hover{border-color:#4b5563}
.slothead{display:flex;align-items:center;gap:12px;padding:12px 16px;cursor:pointer;user-select:none;background:#111827}
.slothead:hover{background:#1f2937}
.slotname{flex:1;font-weight:700;color:#e2e8f0}
.caret{color:#9ca3af;font-size:14px;transition:transform .2s}
.slotbody{display:none;padding:0 16px 16px;font-size:13px;color:#cbd5e1;line-height:1.7;border-top:1px solid #374151;background:#111827}
.slotbody.open{display:block;padding-top:12px}
/* 로그 드롭다운 */
details.logdrop>summary{cursor:pointer;font-size:14px;font-weight:700;color:#9ca3af;text-transform:uppercase;letter-spacing:1px;list-style:none;padding:6px 0;transition:color .2s}
details.logdrop>summary:hover{color:#e2e8f0}
details.logdrop>summary::-webkit-details-marker{display:none}
details.logdrop>summary::before{content:"\\25B8  ";color:#38bdf8;margin-right:6px}
details.logdrop[open]>summary::before{content:"\\25BE  "}
/* 정렬 가능한 표 헤더 */
th.sortable{cursor:pointer;user-select:none;transition:color .2s}
table.tbl-click thead th{cursor:pointer;user-select:none}
.sort-mark{color:#38bdf8}
th.sortable:hover{color:#38bdf8}
/* 표 필터(2026-08-09) — initTableFilter 가 표 위에 자동 삽입 */
.tblfilter-wrap{display:flex;align-items:center;gap:8px;margin:2px 0 8px}
input.tblfilter{flex:0 1 280px;background:#0f172a;color:#e2e8f0;border:1px solid #334155;
  border-radius:6px;padding:5px 10px;font-size:12px;font-family:inherit}
input.tblfilter:focus{outline:none;border-color:#38bdf8}
.tblfilter-cnt{font-size:11px;color:#64748b}
.tblfilter-cnt.hit{color:#38bdf8}
/* log pre */
pre.logbox{background:#0b0f19;border:1px solid #1f2937;border-radius:8px;padding:16px;font-size:12px;font-family:'JetBrains Mono',monospace;line-height:1.6;white-space:pre-wrap;word-break:break-all;max-height:480px;overflow-y:auto;color:#a1a1aa;box-shadow:inset 0 2px 4px rgba(0,0,0,.2)}
/* file table */
.file-ok{color:#10b981}.file-warn{color:#f59e0b}.file-err{color:#ef4444}
/* error box */
.err-box{background:rgba(239,68,68,.1);border:1px solid rgba(239,68,68,.3);border-radius:8px;padding:12px 16px;color:#fca5a5;font-size:13px;margin:8px 0;display:flex;align-items:center;gap:8px}
.err-box::before{content:"\\26A0";font-size:16px}
/* intraday */
.intra-price{font-size:22px;font-weight:800;letter-spacing:-.02em}
/* custom scrollbar */
::-webkit-scrollbar{width:8px;height:8px}
::-webkit-scrollbar-track{background:#0f172a}
::-webkit-scrollbar-thumb{background:#334155;border-radius:4px}
::-webkit-scrollbar-thumb:hover{background:#475569}

/* 2026-10-19 섹션 접기/펴기 + 전략 마우스오버 설명 */
.section > .sec-head{cursor:pointer;user-select:none}
.section > .sec-head .sec-caret{display:inline-block;width:16px;color:#64748b;font-size:12px;transition:transform .15s}
.section.sec-collapsed > .sec-head .sec-caret{transform:rotate(-90deg)}
.section.sec-collapsed > :not(.sec-head){display:none !important}
.section.sec-collapsed{padding-top:12px;padding-bottom:12px}
.section.sec-collapsed > .sec-head{margin-bottom:0}
.sec-bar{display:flex;justify-content:flex-end;gap:6px;margin:-6px 0 8px}
.sec-bar button{background:#1f2937;color:#cbd5e1;border:1px solid #334155;border-radius:6px;padding:2px 10px;font-size:12px;cursor:pointer}
.strat-hot{text-decoration:underline dotted #60a5fa;text-underline-offset:3px;cursor:help}
</style>
</head>
<body>

<header>
  <h1>&#x1F4B9; &#xCC9C;&#xC5B5;&#xC774; &#xB300;&#xC2DC;&#xBCF4;&#xB4DC;</h1>
  <div style="display:flex;align-items:center;gap:12px">
    <span id="ts" style="color:#8b949e;font-size:12px">&#xB85C;&#xB529;&#xC911;...</span>
    <button id="btn-refresh" onclick="load()">&#x21BB; &#xAC31;&#xC2E0;</button>
  </div>
</header>
<div id="freshness-banner"></div>

<div class="tabs">
  <div class="tab active"  onclick="showTab('overview')">&#x1F4CA; &#xAC1C;&#xC694;</div>
  <div class="tab"         onclick="showTab('cheonok')">&#x1F4CC; &#xCC9C;&#xC5B5;&#xC774;</div>
  <div class="tab"         onclick="showTab('real')">&#x1F4B0; &#xBCF8;&#xACC4;&#xC88C;</div>
  <div class="tab"         onclick="showTab('flowmap')">&#x1F4CA; 수급맵</div>
  <div class="tab"         onclick="showTab('strength')">&#x1F4AA; &#xAC15;&#xB3C4;&#xB9E4;&#xB9E4;</div>
  <div class="tab"         onclick="showTab('disc')">📢 공시매매</div>
  <div class="tab"         onclick="showTab('cutmon')">&#x1F9EA; &#xC784;&#xACC4;&#xBAA8;&#xB2C8;&#xD130;</div>
  <div class="tab"         onclick="showTab('backtest')">&#x1F4C8; &#xBC31;&#xD14C;&#xC2A4;&#xD2B8;</div>
  <div class="tab"         onclick="showTab('stratcurve')">&#x1F4C9; 전략별 곡선</div>
  <div class="tab"         onclick="showTab('aimodel')">&#x1F916; AI&#xBAA8;&#xB378;</div>
  <div class="tab"         onclick="showTab('datalogs')">&#x1F4DC; &#xB370;&#xC774;&#xD130;+&#xB85C;&#xADF8;</div>
</div>

<!-- ===== 개요 ===== -->
<div id="tab-overview" class="tab-content active">
  <div class="section">
    <h2>&#xC8FC;&#xC694; &#xD30C;&#xC77C; &#xD604;&#xD669;</h2>
    <table><thead><tr>
      <th>&#xD30C;&#xC77C;</th><th class="r">&#xD06C;&#xAE30;</th><th>&#xC218;&#xC815;&#xC2DC;&#xAC01;</th><th>&#xC0C1;&#xD0DC;</th>
    </tr></thead>
    <tbody id="dl-files"></tbody>
    </table>
  </div>
  <div class="section">
    <h2>&#xCC9C;&#xC5B5;&#xC774; &#xC131;&#xACFC; (&#xBC31;&#xD14;&#xC2A4;&#xD2B8; &#xD3BC;&#xD3EC;)</h2>
    <div class="stats-row">
      <div class="stat"><div class="v pos" id="ov-cap">-</div><div class="l">&#xCD5C;&#xC885; &#xC790;&#xBCF8;</div></div>
      <div class="stat"><div class="v" id="ov-wr">-</div><div class="l">&#xC2B9;&#xB960;</div></div>
      <div class="stat"><div class="v neg" id="ov-mdd">-</div><div class="l">MDD</div></div>
      <div class="stat"><div class="v" id="ov-sharpe">-</div><div class="l">&#xC0E4;&#xD504;</div></div>
      <div class="stat"><div class="v" id="ov-trades">-</div><div class="l">&#xCD1D; &#xAC70;&#xB798;</div></div>
      <div class="stat"><div class="v" id="ov-active">-</div><div class="l">&#xD65C;&#xC131; &#xC2E0;&#xD638;</div></div>
    </div>
  </div>
  <div class="section">
    <h2>&#xC2DC;&#xC2A4;&#xD15C; &#xC0C1;&#xD0DC;</h2>
    <div class="stats-row">
      <div class="stat"><div class="v" id="ov-dbsize">-</div><div class="l">DB &#xD06C;&#xAE30;</div></div>
      <div class="stat"><div class="v" id="ov-model">-</div><div class="l">&#xBAA8;&#xB378; &#xD559;&#xC2B5;&#xC77C;</div></div>
      <div class="stat"><div class="v" id="ov-news7">-</div><div class="l">&#xB274;&#xC2A4;(7&#xC77C;)</div></div>
      <div class="stat"><div class="v pos" id="ov-newsig">-</div><div class="l">&#xC624;&#xB298; &#xC2E0;&#xADDC;&#xC2E0;&#xD638;</div></div>
    </div>
  </div>
  <div class="section">
    <h2>&#xC624;&#xB298; &#xB9E4;&#xB9E4; &#xD6C4;&#xBCF4;</h2>
    <table><thead><tr>
      <th>&#xC885;&#xBAA9;&#xCF54;&#xB4DC;</th><th>&#xC885;&#xBAA9;&#xBA85;</th><th>&#xC804;&#xB7B5;</th>
      <th class="r">&#xC2E0;&#xD638;&#xC77C;</th><th class="r">진입가</th><th class="r" title="개선 AI 점수(0~10, 5=그 전략 보통) — 없으면 옛 대박확률(회색 %)">AI 점수</th>
    </tr></thead>
    <tbody id="ov-cand"><tr><td colspan="6" style="color:#8b949e;text-align:center">&#xB370;&#xC774;&#xD130; &#xB85C;&#xB529;&#xC911;...</td></tr></tbody>
    </table>
  </div>
</div>

<!-- ===== 천억이 ===== -->
<div id="tab-cheonok" class="tab-content">
  <div class="section">
    <h2>📊 전략별 성과 — 모든 매매 <span style="color:#8b949e;font-size:11px;font-weight:400">— 키움·KIS 모의 · 본계좌 · AI·강도 가상매매를 한 표로(진입일 기준). 칸 머리글 한 번 클릭 = 정렬(그 칸 평균 수익률)</span></h2>
    <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;font-size:12px;margin-bottom:6px">
      진입일 <input type="date" id="chp-from" style="background:#0d1117;color:#e5e7eb;border:1px solid #30363d;border-radius:4px;padding:2px 4px">
      ~ <input type="date" id="chp-to" style="background:#0d1117;color:#e5e7eb;border:1px solid #30363d;border-radius:4px;padding:2px 4px">
      <button class="runbtn" style="padding:0 8px" onclick="chPerfLoad()">조회</button>
      <button class="runbtn" style="padding:0 8px" onclick="document.getElementById('chp-from').value='';document.getElementById('chp-to').value='';chPerfLoad()">전체</button>
      <span id="chp-info" style="color:#64748b"></span>
    </div>
    <div style="overflow-x:auto"><table style="font-size:12px"><thead id="chp-head"></thead>
      <tbody id="ch-perf"><tr><td style="color:#8b949e;text-align:center">불러오는 중…</td></tr></tbody></table></div>
    <div style="font-size:11px;color:#64748b;margin-top:4px">칸 = 완료 건수 · 승률 · 평균 수익률(매매비용 뺀 값) / 손익(원) / 보유 수(평균 평가 %). 모의·본계좌는 실제 체결가 기준(FIFO), 가상은 1천만원 가상 계좌라 손익(원) 크기는 계좌끼리 비교하지 마세요 — 비교는 수익률로. 📍 = 지금 그 전략을 쓰는 곳. <b>재현</b> 2칸 = 백테스트 탭 ③(6/30~ 지금 설정·3계좌 합·강도/AI 미사용) 가정 매매라 합계엔 안 넣음. <b>전략 이름 클릭</b> = 모든 매매처 매매내역 펼치기.</div>
  </div>
  <div class="section">
    <h2>&#xB204;&#xC801; &#xC131;&#xACFC; (trades_history_v3.csv)</h2>
    <div class="stats-row">
      <div class="stat"><div class="v" id="ch-trades">-</div><div class="l">&#xCD1D; &#xAC70;&#xB798;</div></div>
      <div class="stat"><div class="v" id="ch-wr">-</div><div class="l">&#xC2B9;&#xB960;</div></div>
      <div class="stat"><div class="v" id="ch-avg">-</div><div class="l">&#xD3C9;&#xADE0;&#xC218;&#xC775;%</div></div>
      <div class="stat"><div class="v neg" id="ch-mdd">-</div><div class="l">MDD</div></div>
      <div class="stat"><div class="v" id="ch-sharpe">-</div><div class="l">&#xC0E4;&#xD504;</div></div>
      <div class="stat"><div class="v pos" id="ch-cap">-</div><div class="l">&#xCD5C;&#xC885;&#xC790;&#xBCF8;</div></div>
    </div>
  </div>
  <div class="section">
    <h2>&#xD65C;&#xC131; &#xC2E0;&#xD638; <span id="ch-sig-file" style="color:#8b949e;font-size:12px;font-weight:400"></span></h2>
    <div id="ch-active-info" style="color:#8b949e;font-size:13px;margin-bottom:8px"></div>
    <table><thead><tr>
      <th>&#xC885;&#xBAA9;</th><th>&#xC804;&#xB7B5;</th><th class="r">&#xC2E0;&#xD638;&#xC77C;</th>
      <th class="r">&#xC9C4;&#xC785;&#xAC00;</th><th class="r">&#xBAA9;&#xD45C;&#xCCAD;&#xC0B0;&#xC77C;</th><th class="r">&#xD604;&#xC7AC;%</th>
    </tr></thead>
    <tbody id="ch-signals"><tr><td colspan="6" style="color:#8b949e;text-align:center">&#xD65C;&#xC131; &#xC2E0;&#xD638; &#xC5C6;&#xC74C;</td></tr></tbody>
    </table>
  </div>
</div>

<!-- ===== 모의계좌 ===== -->
<!-- ===== 💰 본계좌 (2026-11-02 §96) — 실제 돈. 실주문은 아래 스위치를 사용자가 직접 켤 때만 ===== -->
<div id="tab-real" class="tab-content">
  <div class="section">
    <h2>💰 키움 본계좌 자동매매 <span style="color:#8b949e;font-size:11px;font-weight:400">— 모의(안C)와 같은 매매 로직을 본계좌 전용 설정으로. 실주문은 아래에서 직접 켤 때만(두 번 확인), 그 전엔 드라이런(주문 안 냄)</span></h2>
    <div id="real-mode"><span style="color:#64748b;font-size:12px">불러오는 중…</span></div>
  </div>
  <div class="section" id="lc-real-sec">
    <h2>🛠 본계좌 전용 설정 <span style="color:#8b949e;font-size:11px;font-weight:400">— 전략·칸·강도·손절·익절 + 일일 손실 한도. 저장은 모의계좌 설정과 같은 규칙(장중 잠금·두 번 확인)</span></h2>
    <div id="lc-real"><span style="color:#64748b;font-size:12px">불러오는 중…</span></div>
  </div>
  <div class="section">
    <h2>본계좌 잔고 <span id="real-bal-note" style="color:#8b949e;font-size:11px;font-weight:400"></span></h2>
    <div class="stats-row" id="real-bal"></div>
  </div>
  <div class="section">
    <h2>본계좌 슬롯 <span style="color:#8b949e;font-size:11px;font-weight:400">— 프로그램이 산 종목만 칸을 차지(직접 산 종목은 제외)</span></h2>
    <div class="stats-row" id="real-slots"></div>
  </div>
  <div class="section">
    <h2>본계좌 보유 종목 <span style="color:#8b949e;font-size:11px;font-weight:400">— '자동매매' 표시만 프로그램이 사고팝니다. '직접 보유'는 절대 건드리지 않음</span></h2>
    <table><thead><tr>
      <th>종목</th><th>구분</th><th class="r">수량(자동매매분)</th><th class="r">평균단가</th><th class="r">현재가</th><th class="r">평가금액</th><th class="r">손익(원)</th><th class="r">손익률</th><th></th>
    </tr></thead>
    <tbody id="real-pos"><tr><td colspan="9" style="color:#8b949e;text-align:center">스냅샷 없음</td></tr></tbody>
    </table>
    <div id="real-reassess" style="margin-top:12px"></div>
  </div>
  <div class="section">
    <h2>🈵 칸이 차서 못 산 신호 <span id="real-missed-note" style="color:#8b949e;font-size:11px;font-weight:400">— 강도는 통과했는데 빈 칸이 없어 차례가 오지 않은 신호(최근 30일) · '이후'는 신호 종가 대비 최근 종가 (§122)</span></h2>
    <table><thead><tr>
      <th>매수일</th><th>전략</th><th>종목</th><th class="r" title="트레이더가 판정에 쓴 점수(전략 설정: v2 또는 AI)">판정점수</th><th class="r">신호 종가</th><th class="r">최근 종가</th><th class="r">이후</th><th>사유</th>
    </tr></thead>
    <tbody id="real-missed"><tr><td colspan="8" style="color:#8b949e;text-align:center">기록 없음</td></tr></tbody>
    </table>
  </div>
  <div class="section">
    <h2>✍️ 직접 매매 기록 <span style="color:#8b949e;font-size:11px;font-weight:400">— 자동매매 종목을 직접 판 것 · 자동 매수 주문을 취소한 것. 잔고 조회 때(15:40 등) 키움 주문체결내역으로 자동 기록되고, 빠졌거나 틀리면 여기서 넣고 지웁니다 (§138)</span></h2>
    <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;font-size:12px;margin-bottom:8px">
      <select id="rm-kind" onchange="rmKind()"><option value="sell">직접 매도</option><option value="buy_cancel">매수 주문 취소</option></select>
      <input id="rm-date" placeholder="날짜 YYYYMMDD" style="width:110px">
      <input id="rm-code" placeholder="종목코드" style="width:80px">
      <input id="rm-qty" placeholder="수량" style="width:70px" title="직접 매도: 판 수량 / 매수 취소: 취소한 수량">
      <input id="rm-price" placeholder="매도 가격" style="width:90px">
      <input id="rm-filled" placeholder="체결된 수량" style="width:90px;display:none" title="취소 전에 일부라도 체결됐으면 그 수량(없으면 0)">
      <input id="rm-note" placeholder="메모(선택)" style="width:160px">
      <button id="rm-btn" class="runbtn" style="border-color:#f59e0b;color:#fcd34d" onclick="rmAdd()">기록</button>
      <button id="rm-cancel" class="runbtn" style="display:none" onclick="rmEditCancel()">수정 취소</button>
      <span id="rm-msg"></span>
    </div>
    <table><thead><tr>
      <th>날짜</th><th>구분</th><th>종목</th><th class="r">수량</th><th class="r">가격</th><th>출처</th><th>메모</th><th></th>
    </tr></thead>
    <tbody id="real-manual"><tr><td colspan="8" style="color:#8b949e;text-align:center">기록 없음</td></tr></tbody>
    </table>
    <div style="color:#64748b;font-size:11px;margin-top:4px">[수정] = 그 기록을 위 칸에 불러와 고친 뒤 [수정 저장](매매 내역 줄도 새 값으로) · 지운 자동 기록은 다음 자동 대조가 다시 넣지 않음 · 직접 매도 → 매매 내역·성과에 들어가고, 같은 종목을 나중에 직접 다시 사도 자동매매가 자기 종목으로 착각하지 않습니다 · 매수 취소 → 그 매수는 없던 것으로(칸이 비어 다른 신호가 들어갈 수 있음, 같은 종목은 오늘 다시 사지 않음) · 지우면 그 기록과 매매 내역 줄만 지워지고 보유 목록은 다음 잔고 조회 때 잔고에 맞춰집니다</div>
  </div>
  <div class="section">
    <h2>드라이런 기록 <span style="color:#8b949e;font-size:11px;font-weight:400">— 실주문이었다면 냈을 주문(최근 5거래일). 실제로는 아무 주문도 나가지 않았습니다</span></h2>
    <table><thead><tr>
      <th class="r">날짜</th><th class="r">시각</th><th>구분</th><th>종목</th><th>전략</th><th class="r">수량</th><th class="r">가격</th><th>내용</th>
    </tr></thead>
    <tbody id="real-dry"><tr><td colspan="8" style="color:#8b949e;text-align:center">기록 없음</td></tr></tbody>
    </table>
  </div>
  <div class="section">
    <h2>본계좌 매매내역 <span id="real-ord-cnt" style="color:#8b949e;font-size:11px;font-weight:400"></span></h2>
    <div id="real-cum" style="font-size:13px;color:#cbd5e1;margin:-4px 0 8px"></div>
    <table><thead><tr>
      <th>종목</th><th class="r">매수시간</th><th class="r">매도시각</th><th>전략</th><th class="r" title="매수 판정에 실제로 쓴 점수 — 전략 설정에 따라 v2(강도 v2) 또는 AI 점수. 최소 강도 기준과 이 값을 비교해 매수합니다">판정점수</th>
      <th class="r">수량</th><th class="r">매수가격</th><th class="r">매도가격</th><th class="r">손익(원)</th><th class="r">손익률</th><th>사유</th>
    </tr></thead>
    <tbody id="real-orders"><tr><td colspan="11" style="color:#8b949e;text-align:center">매매내역 없음</td></tr></tbody>
    </table>
  </div>
  <div class="section">
    <h2>본계좌 전략별 성과 <span style="color:#8b949e;font-size:11px;font-weight:400">— 금액과 무관하게 매매당 손익률(%)로만 · 누적 = 합계(매매마다 같은 돈을 넣었다고 본 값) · 누적 높은 순 (§150)</span></h2>
    <table><thead><tr><th>전략</th><th class="r">끝난 매매</th><th class="r">승률</th><th class="r">누적(합계)</th><th class="r">평균</th><th class="r">중앙값</th><th class="r">최고 / 최저</th><th class="r">보유 중</th><th class="r">보유 평균</th></tr></thead>
    <tbody id="real-stratpct"><tr><td colspan="9" style="color:#8b949e;text-align:center">-</td></tr></tbody></table>
  </div>
  <div class="section">
    <h2>오늘 본계좌 실행 기록 <span style="color:#8b949e;font-size:11px;font-weight:400">— logs/real_kiwoom_YYYYMMDD.log 끝부분</span></h2>
    <pre id="real-log" style="max-height:320px;overflow:auto;font-size:11px;color:#cbd5e1;background:#0b1220;padding:8px;border-radius:6px;white-space:pre-wrap">-</pre>
  </div>
</div>

<!-- ===== 강도매매 ===== -->
<!-- ===== [§152] 실시간 수급맵 (조회 전용) ===== -->
<div id="tab-flowmap" class="tab-content">
  <div class="section">
    <h2>📊 실시간 수급맵 <span id="fm-at" style="color:#8b949e;font-size:11px;font-weight:400"></span>
      <button class="runbtn" style="margin-left:8px" onclick="fmRun()">지금 수집</button></h2>
    <div style="font-size:12px;color:#94a3b8;margin-bottom:8px">장중 2분마다 키움에서 받음(주문 없음). 외국인 = 거래소 잠정(하루 몇 번 갱신) · <b>외국계 창구 포함</b> = 창구 추정까지 더한 값(더 자주 바뀜) · 기관 = 거래소 잠정 · 프로그램 = 실시간에 가장 가까움. 모두 장중 추정·잠정이며 확정치는 장 마감 뒤 일봉에 들어옵니다. 단위 억 원.</div>
    <div class="stats-row" id="fm-totals"></div>
  </div>
  <div class="section">
    <h2>보유 종목 수급 <span style="color:#8b949e;font-size:11px;font-weight:400">— 본계좌 자동매매 보유 · 외국인+기관 매도가 몰리고 프로그램도 순매도면 텔레그램(⚠️ 주의 ≥ max(5억, 거래대금 10%) · 🚨 경고 ≥ max(20억, 20%))</span></h2>
    <div id="fm-holds"></div>
  </div>
  <div class="section">
    <h2>종목 수급 순위 <span style="color:#8b949e;font-size:11px;font-weight:400">— 종목을 누르면 오늘 장중 흐름</span></h2>
    <div id="fm-series" style="margin-bottom:10px"></div>
    <div id="fm-ranks" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(420px,1fr));gap:12px"></div>
  </div>
  <div class="section">
    <h2>업종별 수급 <span style="color:#8b949e;font-size:11px;font-weight:400">— 거래소 업종 기준(외국인·기관·개인 순매수, 억 원)</span></h2>
    <div id="fm-sect" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(420px,1fr));gap:12px"></div>
  </div>
</div>

<div id="tab-strength" class="tab-content">
  <div class="section" id="vc-strength-sec">
    <h2>🧪 AI·강도 가상매매 전략 설정 <span style="color:#8b949e;font-size:11px;font-weight:400">— 아래 '가상매매 실행' 두 포트폴리오의 전략·슬롯·기준·손절·익절을 골라 다음 거래일 신호부터 적용 (두 번 확인 · 실계좌 무관)</span></h2>
    <div id="vc-strength"><span style="color:#64748b;font-size:12px">불러오는 중…</span></div>
  </div>
  <div class="section">
    <h2>신호 강도 백데이터 <span style="color:#8b949e;font-size:12px;font-weight:400">&mdash; 실거래는 슬롯 균등분배(강도 무관). 여기는 "이 강도면 이렇게 매매했을 것"을 사후 검증하기 위한 누적 기록</span></h2>
    <div class="stats-row" id="st-summary"></div>
  </div>
  <div class="section">
    <h2>전략별 강도 요약</h2>
    <table><thead><tr>
      <th>전략</th><th class="r">기록수</th><th class="r">평균 강도(score_ic)</th><th class="r">평균 거래대금순위</th>
    </tr></thead>
    <tbody id="st-bystrat"><tr><td colspan="4" style="color:#8b949e;text-align:center">데이터 없음</td></tr></tbody>
    </table>
  </div>
  <div class="section">
    <h2>강도 가상매매 검증 <span style="color:#8b949e;font-size:12px;font-weight:400">&mdash; 강도 구간별 '실현된' 성과(paper 실측과 조인, 완료 매매만). 실거래 아님 &middot; 키움 매수는 2026-07-02부터 강도 6 미만 스킵</span></h2>
    <div class="stats-row" id="st-virtual"><div style="color:#8b949e;font-size:13px">로딩중...</div></div>
  </div>
  <div class="section">
    <h2>AI 가상매매 검증 <span style="color:#8b949e;font-size:12px;font-weight:400">&mdash; AI 점수 분위별 실현 성과(완료 매매만). 실매매 미개입 &middot; 개선 AI(score_ai, 0~10)는 2026-11-02 신호부터 기록 &mdash; 완료 9건이 쌓이기 전까지는 옛 AI 확률(ai_prob, 학습 중단된 대박 확률 모델)로 표시</span></h2>
    <div class="stats-row" id="st-virtual-ai"><div style="color:#8b949e;font-size:13px">로딩중...</div></div>
  </div>
  <div class="section">
    <h2>가상매매 실행 — AI vs 강도 포트폴리오 <span id="ap-ts" style="color:#8b949e;font-size:12px;font-weight:400"></span></h2>
    <div style="color:#8b949e;font-size:12px;margin-bottom:8px">순수 장부 시뮬(브로커 미사용) &middot; 칸 = 설정의 전략 칸 합(전략마다 기본·최대 3칸, 전략 최대 10개 · 종전 규칙 구간은 10칸) &middot; 시작 2,000만(남은 현금 ÷ 남은 빈 칸) &middot; 06-30~ &middot; 매일 18:31 재계산 &middot; 진입=신호일 종가 / 청산=만기 종가(익절·손절 없음 — 선별 효과만 분리)</div>
    <div class="stats-row" id="ap-stats"><div style="color:#8b949e;font-size:13px">로딩중...</div></div>
    <div style="color:#c9d1d9;font-size:13px;margin:12px 0 4px">보유 중</div>
    <table style="margin-top:2px"><thead><tr>
      <th>포트폴리오</th><th>종목</th><th>전략</th><th class="r">진입일</th><th class="r">점수</th><th class="r">평가손익률</th>
    </tr></thead>
    <tbody id="ap-pos"><tr><td colspan="6" style="color:#8b949e;text-align:center">보유 없음</td></tr></tbody>
    </table>
    <div style="color:#c9d1d9;font-size:13px;margin:16px 0 4px">전략별 성과 (완료 거래)</div>
    <div id="ap-bystrat" style="color:#8b949e;font-size:13px">데이터 없음</div>
    <div style="color:#c9d1d9;font-size:13px;margin:16px 0 4px">완료 매매내역 (클릭해서 펼치기) <span style="color:#8b949e;font-size:11px">· 열 제목 클릭 = 오름차순 ▲(다시 클릭 = 내림차순 ▼)</span></div>
    <div id="ap-trades" style="color:#8b949e;font-size:13px">완료 거래 없음</div>
  </div>
  <div class="section">
    <h2>강도 기록 (최근 300건) <span style="color:#8b949e;font-size:11px;font-weight:400">&mdash; 열 제목 클릭 = 오름차순 ▲(다시 클릭 = 내림차순 ▼)</span></h2>
    <div style="color:#8b949e;font-size:12px;margin-bottom:8px">강도(IC)=IC가중 통합 팩터점수(0~10, 높을수록 강함) · 거래대금순위=당일 전체순위(1=최대) · 슬롯순위=같은 전략 내 강도 우선순위(1=최강)</div>
    <table><thead><tr id="st-head">
      <th class="r sortable">신호일</th><th class="sortable">계좌</th><th class="sortable">전략</th><th class="sortable">종목</th>
      <th class="r sortable">진입가</th><th class="r sortable">강도(IC)</th><th class="r sortable" title="개선 AI 점수(0~10) — 11-02 전 신호는 옛 AI 확률(회색 %, 정렬에선 맨 뒤)">AI</th><th class="r sortable">거래대금순위</th><th class="r sortable">슬롯순위</th><th class="sortable">시장</th>
    </tr></thead>
    <tbody id="st-rows"><tr><td colspan="10" style="color:#8b949e;text-align:center">강도 기록 없음 &mdash; 다음 신호생성(18:30) 때 첫 데이터 누적</td></tr></tbody>
    </table>
  </div>
  <!-- [§148 2026-12-21] 모의계좌(키움 안C · KIS 안D) 자동매매 종료 — 옛 '모의계좌' 탭 내용을 읽기 전용 기록으로 옮김 -->
  <details class="section" id="mock-archive">
    <summary style="cursor:pointer;font-size:15px;font-weight:700;color:#e2e8f0">🗄 지난 모의계좌 기록(종료 2026-12-21) <span style="color:#8b949e;font-size:11px;font-weight:400">— 키움 안C(모의투자 기간 만료)·KIS 안D 자동매매를 그만둠. 매매 내역·전략별 성과는 그대로 남겨 둔 읽기 전용 기록 · 눌러서 펼치기</span></summary>
    <div style="color:#94a3b8;font-size:12px;margin:8px 0">이제 운영: 💰 본계좌 · 💪 강도매매 · 🤖 AI매매(위 가상매매). 모의계좌 매매·잔고 작업은 멈췄고(§148), 증권사 쪽 모의 보유 종목은 따로 정리되지 않은 채 남아 있을 수 있습니다.</div>


  <!-- 두 계좌 같은 순서: 잔고 → 보유 포지션 → 매매내역 → 전략별 성과(§83, §148) -->
  <!-- Kiwoom -->
  <div style="margin:18px 0 6px;padding:6px 12px;border-left:4px solid #38bdf8;background:rgba(56,189,248,.06);color:#e2e8f0;font-weight:700;font-size:15px">🏦 키움 안C</div>
  <div class="section">
    <h2>키움 잔고 <span style="color:#8b949e;font-size:11px;font-weight:400">— 마지막으로 읽은 값</span></h2>
    <div class="stats-row" id="mock-bal"></div>
  </div>
  <div class="section">
    <h2>키움 보유 포지션(종료 시점)</h2>
    <table><thead><tr>
      <th>&#xC885;&#xBAA9;</th><th>&#xC804;&#xB7B5;</th><th class="r" title="매수 판정에 실제로 쓴 점수 — 전략 설정에 따라 v2(강도 v2) 또는 AI 점수. 최소 강도 기준과 이 값을 비교해 매수합니다">판정점수</th><th class="r">&#xC218;&#xB7C9;</th>
      <th class="r">&#xD3C9;&#xADE0;&#xB2E8;&#xAC00;</th><th class="r">&#xD604;&#xC7AC;&#xAC00;</th><th class="r">&#xD3C9;&#xAC00;&#xAE08;&#xC561;</th><th class="r" title="수익금(손해금) − 매매비용(매수·매도 수수료 + 거래세)">손익(원·비용 차감)</th><th class="r">손익률</th><th class="r">진입일</th>
    </tr></thead>
    <tbody id="mock-pos"><tr><td colspan="10" style="color:#8b949e;text-align:center">&#xBCF4;&#xC720; &#xD3EC;&#xC9C0;&#xC158; &#xC5C6;&#xC74C;</td></tr></tbody>
    </table>
  </div>
  <div class="section">
    <h2>키움 매매내역 <span id="mock-ord-cnt" style="color:#8b949e;font-size:11px;font-weight:400"></span></h2>
    <table><thead><tr>
      <th>종목</th><th class="r">매수시간</th><th class="r">매도시각</th><th>전략</th><th class="r" title="매수 판정에 실제로 쓴 점수 — 전략 설정에 따라 v2(강도 v2) 또는 AI 점수. 최소 강도 기준과 이 값을 비교해 매수합니다">판정점수</th>
      <th class="r">수량</th><th class="r">매수가격</th><th class="r">매도가격</th><th class="r">손익(원)</th><th class="r">손익률</th><th>사유</th>
    </tr></thead>
    <tbody id="mock-orders"><tr><td colspan="11" style="color:#8b949e;text-align:center">매매내역 없음</td></tr></tbody>
    </table>
  </div>
  <div class="section">
    <h2>키움 전략별 성과 <span style="color:#8b949e;font-size:11px;font-weight:400">&mdash; 실현(청산·FIFO 추정) + 미실현(보유) 분리 · 표본 작아 건수 병기</span></h2>
    <table><thead><tr>
      <th>전략</th><th class="r">청산</th><th class="r">승률</th><th class="r">평균%</th><th class="r">실현손익</th><th class="r">보유</th><th class="r">미실현손익</th>
    </tr></thead>
    <tbody id="mock-stratperf"><tr><td colspan="7" style="color:#8b949e;text-align:center">데이터 없음</td></tr></tbody>
    </table>
  </div>
  <!-- KIS -->
  <div style="margin:18px 0 6px;padding:6px 12px;border-left:4px solid #38bdf8;background:rgba(56,189,248,.06);color:#e2e8f0;font-weight:700;font-size:15px">🏦 KIS 안D</div>
  <div class="section">
    <h2>KIS 잔고 <span style="color:#8b949e;font-size:11px;font-weight:400">— 마지막으로 읽은 값</span></h2>
    <div class="stats-row" id="kis-bal"></div>
  </div>
  <div class="section">
    <h2>KIS 보유 포지션(종료 시점)</h2>
    <table><thead><tr>
      <th>&#xC885;&#xBAA9;</th><th>&#xC804;&#xB7B5;</th><th class="r" title="매수 판정에 실제로 쓴 점수 — 전략 설정에 따라 v2(강도 v2) 또는 AI 점수. 최소 강도 기준과 이 값을 비교해 매수합니다">판정점수</th><th class="r">&#xC218;&#xB7C9;</th>
      <th class="r">&#xD3C9;&#xADE0;&#xB2E8;&#xAC00;</th><th class="r">&#xD604;&#xC7AC;&#xAC00;</th><th class="r">&#xD3C9;&#xAC00;&#xAE08;&#xC561;</th><th class="r" title="수익금(손해금) − 매매비용(매수·매도 수수료 + 거래세)">손익(원·비용 차감)</th><th class="r">손익률</th><th class="r">진입일</th>
    </tr></thead>
    <tbody id="kis-pos"><tr><td colspan="10" style="color:#8b949e;text-align:center">&#xBCF4;&#xC720; &#xD3EC;&#xC9C0;&#xC158; &#xC5C6;&#xC74C;</td></tr></tbody>
    </table>
  </div>
  <div class="section">
    <h2>KIS 매매내역 <span id="kis-ord-cnt" style="color:#8b949e;font-size:11px;font-weight:400"></span></h2>
    <table><thead><tr>
      <th>종목</th><th class="r">매수시간</th><th class="r">매도시각</th><th>전략</th><th class="r" title="매수 판정에 실제로 쓴 점수 — 전략 설정에 따라 v2(강도 v2) 또는 AI 점수. 최소 강도 기준과 이 값을 비교해 매수합니다">판정점수</th>
      <th class="r">수량</th><th class="r">매수가격</th><th class="r">매도가격</th><th class="r">손익(원)</th><th class="r">손익률</th><th>사유</th>
    </tr></thead>
    <tbody id="kis-orders"><tr><td colspan="11" style="color:#8b949e;text-align:center">매매내역 없음</td></tr></tbody>
    </table>
  </div>
  <div class="section">
    <h2>KIS 전략별 성과 <span style="color:#8b949e;font-size:11px;font-weight:400">&mdash; 실현(청산·FIFO 추정) + 미실현(보유) 분리 · 표본 작아 건수 병기</span></h2>
    <table><thead><tr>
      <th>전략</th><th class="r">청산</th><th class="r">승률</th><th class="r">평균%</th><th class="r">실현손익</th><th class="r">보유</th><th class="r">미실현손익</th>
    </tr></thead>
    <tbody id="kis-stratperf"><tr><td colspan="7" style="color:#8b949e;text-align:center">데이터 없음</td></tr></tbody>
    </table>
  </div>
  </details>
</div>

<!-- ===== [§180] 공시매매(공시 가상매매) — 강도 가상매매와 같은 설정·계산 + 공시 규칙 ===== -->
<div id="tab-disc" class="tab-content">
  <div class="section">
    <h2>📢 공시 점수 규칙 <span style="color:#8b949e;font-size:11px;font-weight:400">— 주문 없는 장부 시뮬 · 설정(전략·칸·기준·손절·익절·보유일)은 💪 강도매매 탭의 '강도 가상매매'와 같음 — 거기서 바꾸면 여기도 바뀜</span></h2>
    <table data-nosort><thead><tr><th>언제</th><th>공시(원공시만 · 정정·자회사 제외)</th><th class="r">공시 점수</th><th>하는 일</th><th>근거</th></tr></thead><tbody>
      <tr><td>매수 전<br><span style="color:#64748b;font-size:11px">신호일까지 7일</span></td><td>유상증자 · 결정 철회 · 전환청구권 행사</td><td class="r neg" style="font-weight:700">−1</td><td>사지 않음</td><td style="color:#94a3b8;font-size:12px">본계좌 전략 매매 평균 −0.95~−1.76% · 승률 39~45% (기준 +0.80% · 51%) — 본계좌 §167과 같음</td></tr>
      <tr><td>매수 전</td><td>자사주 취득</td><td class="r pos" style="font-weight:700">+1</td><td>같은 날 신호 중 맨 앞 · 강도 기준 면제(칸은 그대로)</td><td style="color:#94a3b8;font-size:12px">전략 매매 평균 +5.70% · 승률 63%</td></tr>
      <tr><td>보유 중<br><span style="color:#64748b;font-size:11px">산 다음 날~</span></td><td>전환청구권 행사 · 결정 철회</td><td class="r neg" style="font-weight:700">−1</td><td>다음 거래일 종가에 매도(만기 전이라도)</td><td style="color:#94a3b8;font-size:12px">다음 날 종가 매도, 공시 없던 매매로 같은 날 판 효과를 빼고도 +1.3 / +2.7%p (§178) — 본계좌 §179와 같음 · 최대주주 변경은 종가 매도 기준 미달로 뺌(§181)</td></tr>
      <tr><td>보유 중</td><td>자사주 취득</td><td class="r pos" style="font-weight:700">+1</td><td>만기를 10거래일 늦춤(한 번)</td><td style="color:#94a3b8;font-size:12px">+1.2%p지만 중앙값 ≈0 — 약한 근거라 <b>여기(가상)에서만</b> 시험 · 본계좌는 기록만</td></tr>
    </tbody></table>
    <div style="color:#64748b;font-size:12px;margin-top:8px;line-height:1.6">왜 '강도 + n점'이 아니라 규칙인가: 공시를 강도 v2 에 더해 해마다 그 이전 해로만 학습해 봤더니 59개 전략 중 17개만 나아졌다(우연 기대 ≈ 20개 · 상위 30% 차이 −0.006%p). 공시가 있는 매매가 1~3%뿐이라 점수 순위를 거의 못 움직인다. 효과가 큰 드문 사건은 '빼기·먼저 사기·팔기·더 들기' 규칙일 때 제 효과가 난다 (§178).</div>
  </div>
  <div class="section">
    <h2>공시 가상매매 실행 — 공시 vs 강도 <span id="dp-ts" style="color:#8b949e;font-size:12px;font-weight:400"></span></h2>
    <div style="color:#8b949e;font-size:12px;margin-bottom:8px">계산은 강도 가상매매와 똑같음(시작 2,000만 · 06-30~ · 남은 현금 ÷ 남은 빈 칸 · 진입 = 신호일 종가 · 왕복 0.33% · 매일 18:31 재계산) — 공시 규칙만 더함. 두 장부의 차이 = 공시 규칙의 효과</div>
    <div class="stats-row" id="dp-stats"><div style="color:#8b949e;font-size:13px">로딩중...</div></div>
    <div style="color:#c9d1d9;font-size:13px;margin:12px 0 4px">보유 중</div>
    <table style="margin-top:2px"><thead><tr>
      <th>종목</th><th>전략</th><th class="r">진입일</th><th class="r">강도 점수</th><th class="r">공시 점수</th><th class="r">연장</th><th class="r">평가손익률</th>
    </tr></thead>
    <tbody id="dp-pos"><tr><td colspan="7" style="color:#8b949e;text-align:center">보유 없음</td></tr></tbody>
    </table>
    <div style="color:#c9d1d9;font-size:13px;margin:16px 0 4px">전략별 성과 (완료 거래) — 공시 vs 강도</div>
    <div id="dp-bystrat" style="color:#8b949e;font-size:13px">데이터 없음</div>
    <div style="color:#c9d1d9;font-size:13px;margin:16px 0 4px">공시가 바꾼 매매 (최근 400건)</div>
    <div id="dp-log" style="color:#8b949e;font-size:13px">없음</div>
    <div style="color:#c9d1d9;font-size:13px;margin:16px 0 4px">완료 매매내역 (클릭해서 펼치기)</div>
    <div id="dp-trades" style="color:#8b949e;font-size:13px">완료 거래 없음</div>
  </div>
</div>

<!-- ===== 임계 모니터 (Phase 1, 모니터 전용) ===== -->
<div id="tab-cutmon" class="tab-content">
  <div class="section">
    <h2>강도 기준 모니터 (v2 · 지금 설정) <span style="color:#f0883e;font-size:12px;font-weight:700">— 모니터 전용 · 실거래에 개입하지 않음</span></h2>
    <div style="color:#8b949e;font-size:12px;margin-bottom:10px;line-height:1.7">
      지금 계좌 설정(강도 v2 점수·전략별 기준·면제·칸·손절·익절)을 그대로 쓰고, <b>기준을 0.5 낮췄다면 / 높였다면 / 아예 안 걸었다면</b>
      무엇을 사서 얼마였을지 매일 기록한다(2026-10-22 v2 기록부터, 설명서 §82 — 종전 판은 v1·옛 6전략 기준이라 지금 계좌와 무관했다).
      <br>두 가지로 본다: <b>계좌 재현</b>(칸·같은 종목 중복 금지 — 실제로 샀을 것) / <b>[신호 전체]</b>(칸 무시 — 기준을 넘은 신호 전부).
      칸이 꽉 차 있으면 계좌 재현은 기준이 달라도 같은 종목을 사서 차이가 안 난다 → 기준 자체가 좋은 신호를 골라내는지는 [신호 전체]로 본다.
      <br>판단 기준: <b>평균 net% 와 누적을 나눠 본다.</b> 표본이 몇 주~몇 달 쌓여야 의미가 있다 — 그 전엔 백테스트 탭 '강도 비교(v2)'를 참고.
    </div>
    <div style="color:#8b949e;font-size:12px" id="cm-meta"></div>
  </div>
  <div class="section">
    <h2>&#xADDC;&#xCE59;&#xBCC4; &#xBE44;&#xAD50;</h2>
    <table><thead><tr>
      <th>&#xADDC;&#xCE59;</th><th class="r">&#xB9E4;&#xC218;</th><th class="r">&#xC644;&#xB8CC;</th><th class="r">&#xBCF4;&#xC720;&#xC911;</th>
      <th class="r">&#xD3C9;&#xADE0; net%</th><th class="r">&#xC911;&#xC559;</th><th class="r">&#xB204;&#xC801;(10&#xBD84;&#xD560;)</th>
      <th class="r">&#xCD5C;&#xC545;</th><th class="r">&#xD0A4;&#xC6C0;</th><th class="r">KIS</th><th class="r">&#xC804;&#xB7B5;&#xC218;</th>
    </tr></thead>
    <tbody id="cm-rules"><tr><td colspan="11" style="color:#8b949e;text-align:center">&#xC9D1;&#xACC4; &#xC5C6;&#xC74C;</td></tr></tbody>
    </table>
  </div>
  <div class="section">
    <h2>&#xADDC;&#xCE59;&times;&#xC804;&#xB7B5; &#xC131;&#xACFC; <span style="color:#8b949e;font-size:12px;font-weight:400">&mdash; &#xC644;&#xB8CC; &#xB9E4;&#xB9E4;&#xB9CC;</span></h2>
    <div id="cm-bystrat" style="color:#8b949e;font-size:13px">&#xB370;&#xC774;&#xD130; &#xC5C6;&#xC74C;</div>
  </div>
  <div class="section">
    <h2>&#xC77C;&#xC790;&#xBCC4; &#xB9E4;&#xC218; &#xAC74;&#xC218; <span style="color:#8b949e;font-size:12px;font-weight:400">&mdash; &#xCD5C;&#xADFC; 30&#xC77C;</span></h2>
    <div id="cm-daily" style="color:#8b949e;font-size:13px">&#xB370;&#xC774;&#xD130; &#xC5C6;&#xC74C;</div>
  </div>
  <div class="section">
    <h2>&#xAC00;&#xC0C1; &#xB9E4;&#xB9E4; &#xB0B4;&#xC5ED; <span style="color:#8b949e;font-size:12px;font-weight:400">&mdash; &#xCD5C;&#xADFC; 200&#xAC74;</span></h2>
    <table><thead><tr>
      <th>&#xADDC;&#xCE59;</th><th class="r">&#xC2E0;&#xD638;&#xC77C;</th><th class="r">&#xC9C4;&#xC785;&#xC77C;</th><th>&#xACC4;&#xC88C;</th><th>&#xC804;&#xB7B5;</th>
      <th>&#xC885;&#xBAA9;</th><th class="r">&#xAC15;&#xB3C4;</th><th class="r">&#xC9C4;&#xC785;&#xAC00;</th><th class="r">&#xCCAD;&#xC0B0;&#xC77C;</th>
      <th class="r">net%</th><th>&#xC0AC;&#xC720;</th>
    </tr></thead>
    <tbody id="cm-rows"><tr><td colspan="11" style="color:#8b949e;text-align:center">&#xB0B4;&#xC5ED; &#xC5C6;&#xC74C;</td></tr></tbody>
    </table>
  </div>
</div>

<!-- ===== 백테스트 ===== -->
<div id="tab-backtest" class="tab-content">
  <div class="section" id="pbt-sec">
    <h2>기간 백테스트 테스트기 <span style="color:#8b949e;font-size:11px;font-weight:400">— 기간·전략을 골라 바로 계산 · 전략마다 최대 3종목(기본) 단독·같은 날은 점수 높은 순 · 데이터 부족은 실행 전 점검(대시보드+텔레그램)</span></h2>
    <div style="display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-bottom:10px">
      <label style="font-size:13px;color:#cbd5e1">시작 <input type="date" id="pbt-start" style="background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:6px;padding:4px 6px"></label>
      <label style="font-size:13px;color:#cbd5e1">종료 <input type="date" id="pbt-end" style="background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:6px;padding:4px 6px"></label>
      <span style="font-size:12px;color:#64748b" id="pbt-range"></span>
      <span style="flex:1"></span>
      <label style="font-size:13px;color:#cbd5e1"><span class="pbt-tip" data-tip="강도 비교(선택)|쉼표로 여러 값: 예 4, 5, 5.7 → 전략마다 [강도 없음] + [≥4] [≥5] [≥5.7] 줄이 나란히 나옴|강도 줄은 그날 후보를 강도 높은 순으로 담음(모의매매와 같은 규칙) · 0 = 거르지 않고 강도순으로만 담기|강도는 신호마다 그날 데이터로 다시 계산 — 가중치는 해마다 그 이전 매매로만 학습(미래 미사용)|처음 한 번은 수 분, 같은 날 다시 돌리면 저장분 사용">강도 비교</span>
        <input type="text" id="pbt-strength" placeholder="예: 4, 5, 5.7" style="width:110px;background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:6px;padding:4px 6px"></label>
      <select id="pbt-sver" title="강도 방식 — v1: 라이브 6전략 공통 가중치(종전) / v2: 전략마다 자기 과거 매매로 학습(§62) / 개선 AI: 같은 전략·같은 날 안 수익 순위를 배우는 풀링 모델(§85, 0~10·5=보통, 해마다 그 이전 매매로만 학습)" style="background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:6px;padding:4px 6px;font-size:12px">
        <option value="v2" selected>강도 v2(전략별)</option><option value="ai">개선 AI(0~10)</option><option value="v1">강도 v1(공통·예전 방식)</option></select>
      <label style="font-size:13px;color:#cbd5e1" title="[12-08] 전략마다 동시에 들고 있을 최대 종목 수(기본 3). 차 있으면 매도로 빌 때까지 새로 안 삼. 같은 날 신호가 많으면 전략 설정 점수(강도 v2 / 개선 AI, 해마다 그 이전 매매로만 학습) 높은 순으로 끊음">최대 보유
        <input type="number" id="pbt-slots" value="3" min="1" max="20" step="1" style="width:52px;background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:6px;padding:4px 6px">종목</label>
      <label style="font-size:13px;color:#cbd5e1"><span class="pbt-tip" data-tip="손절·익절(선택)|비우면 없음(만기에만 팖) · 모든 전략·강도 줄에 같은 규칙|손절은 음수(예 -10), 익절은 양수(예 20) — 진입가(다음날 시가) 기준|판정 '종가 기준' = 그날 종가가 선을 넘으면 다음날 시가에 팖(KIS 모의매매 손절과 같음, 보수적)|'장중 도달' = 그날 저가·고가가 닿으면 그 가격에 팖(키움 익절 지정가와 비슷, 시가부터 넘어 열리면 시가)">손절 %</span>
        <input type="number" id="pbt-stop" placeholder="없음" step="1" min="-50" max="-1" style="width:66px;background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:6px;padding:4px 6px"></label>
      <label style="font-size:13px;color:#cbd5e1">익절 %
        <input type="number" id="pbt-take" placeholder="없음" step="1" min="1" max="300" style="width:66px;background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:6px;padding:4px 6px"></label>
      <select id="pbt-exitmode" title="손절·익절 판정 방식" style="background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:6px;padding:4px 6px;font-size:12px">
        <option value="close">종가 기준(다음날 시가)</option><option value="intraday">장중 도달(그 가격)</option></select>
      <label style="font-size:13px;color:#cbd5e1" title="신호일에 상한가로 마감(등락률 ≥ +29.5%)한 종목의 신호를 빼고 계산 — 모든 줄에 같은 규칙. 모의매매 설정의 전략별 '상한가 제외'와 같은 거르개(§91)"><input type="checkbox" id="pbt-lu"> 상한가 마감 신호 제외</label>
      <label style="font-size:13px;color:#cbd5e1" title="전략 5개 이상·거래일 80일 이상일 때 SPA·PBO·DSR 수행(1~2분 추가)"><input type="checkbox" id="pbt-luck"> 운 검정(SPA·PBO)</label>
    </div>
    <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-bottom:8px">
      <span style="font-size:12px;color:#94a3b8">전략:</span>
      <button class="runbtn" id="pbt-live-btn" onclick="pbtSel('live')">★ 라이브</button>
      <button class="runbtn" onclick="pbtSel('top10')">상위 10개</button>
      <button class="runbtn" onclick="pbtSel('all')">전체</button>
      <button class="runbtn" onclick="pbtSel('none')">선택 해제</button>
      <span id="pbt-count" style="font-size:12px;color:#94a3b8"></span>
      <span style="flex:1"></span>
      <button class="runbtn" onclick="pbtCheck()">데이터 점검</button>
      <button class="runbtn" style="background:#2563eb;color:#fff" onclick="pbtRun()">실행</button>
      <button class="runbtn" style="border-color:#059669;color:#6ee7b7" title="[§137] 고른 전략(2~12개)을 한 계좌로 합쳐(예수금 하나 · 위 '최대 종목' 칸 공유) 전략마다 보유 5~25일 × 손절 −30~−1% × 익절 +1~+30%(1% 간격)를 다 계산 — 2021년부터 해마다 검증해 '권장/지금 유지'. 기간 칸과 무관(2021~ 전체). 전략 수에 따라 20분~수 시간. 결과는 📒 분석 기록(데이터+로그 탭)·텔레그램" onclick="pbtComboSweep()">🧺 촘촘 탐색</button>
    </div>
    <div id="pbt-list" style="display:grid;grid-template-columns:repeat(auto-fill,minmax(190px,1fr));gap:2px 10px;max-height:190px;overflow:auto;padding:8px;background:#0f172a;border:1px solid #1e293b;border-radius:8px;font-size:12px"></div>
    <details id="pbt-colbox" style="margin-top:10px;background:#0f172a;border:1px solid #1e293b;border-radius:8px;padding:6px 10px" ontoggle="if(this.open) pbtColLoad()">
      <summary style="cursor:pointer;font-size:13px;color:#cbd5e1">&#x1F4E5; 데이터 현황 · 수동 수집 <span id="pbt-colsum" style="color:#64748b;font-size:12px"></span></summary>
      <div id="pbt-col" style="margin-top:8px;overflow-x:auto"></div>
    </details>
    <details id="pbt-histbox" style="margin-top:8px;background:#0f172a;border:1px solid #1e293b;border-radius:8px;padding:6px 10px" ontoggle="if(this.open) pbtHistLoad()">
      <summary style="cursor:pointer;font-size:13px;color:#cbd5e1">&#x1F4C2; 지난 계산 기록 <span id="pbt-histsum" style="color:#64748b;font-size:12px"></span></summary>
      <div id="pbt-hist" style="margin-top:8px"></div>
    </details>
    <div id="pbt-warn" style="margin-top:10px"></div>
    <div id="pbt-prog" style="margin-top:8px;font-size:12px;color:#94a3b8"></div>
    <div id="pbt-res" style="margin-top:8px;overflow-x:auto"></div>
    <div id="pbt-trades" style="margin-top:10px"></div>
    <div id="pbt-luckbox" style="margin-top:10px"></div>
  </div>
  <div class="section" id="uni-sec">
    <h2>6/30~ 계좌 재현 — 국내 전체(코스피+코스닥) <span id="uni-meta" style="color:#8b949e;font-size:11px;font-weight:400"></span></h2>
    <div style="font-size:12px;color:#94a3b8;margin:4px 0 10px;line-height:1.6">
      지금 계좌 설정 그대로 <b>6/30부터 매매했다면</b>을 하루씩 재현합니다(매매에는 영향 없음). 유니버스는 일봉 그대로 —
      코스닥·코스피를 구분하지 않는 <b>국내 전체</b>입니다(unify_market.py 로 합친 뒤).<br>
      <b style="color:#fbbf24">선정 방식</b>: 한 번에 여러 방식으로 돌립니다 — <b>계좌 설정</b>(각 계좌의 강도 v2·개선 AI 판단·기준 그대로 = 라이브와 같은 판단) ·
      <b>강도 v2 순</b> · <b>개선 AI 순</b> · <b>강도 v2+AI 평균 순</b>(두 점수 평균) · <b>거래대금 순</b>(점수 없이, 비교용). 계좌 설정과 같은 결과가 나오는 방식은 자동으로 뺍니다 ·
      점수는 워크포워드(해마다 그 이전 매매로 학습) · 손절은 종가 기준 · 왕복 0.33% — 실제 계좌 성적과 다를 수 있습니다.
      거래일엔 09:30~15:00 · 16:30~18:00 · 18:45 뒤에 시작할 수 있습니다(매수·매도·일봉 수집·신호 생성 시간은 막음).
    </div>
    <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-bottom:8px">
      <button class="runbtn" style="background:#2563eb;color:#fff" onclick="uniRun('universe_replay','6/30~ 계좌 재현',this)">6/30~ 계좌 재현(10~20분)</button>
      <label style="font-size:12px;color:#94a3b8" title="계좌마다 이 수만큼 차 있으면 매도로 빌 때까지 새로 안 삽니다(돈도 이 칸 수로 나눔). 같은 날 후보가 많으면 전략을 가리지 않고 점수 높은 순. 기본 3 · 0 = 계좌 설정(10종목) 그대로">최대 보유
        <input id="uni-maxhold" type="number" min="0" max="20" value="3" placeholder="3" style="width:60px;background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:6px;padding:2px 6px;font-size:12px">종목</label>
      <button class="runbtn" onclick="uniLoad(true)">새로고침</button>
      <span id="uni-run-status" style="font-size:12px"></span>
    </div>
    <div id="uni-data" style="font-size:12px;color:#cbd5e1;margin-bottom:6px"></div>
    <div id="uni-tasks" style="font-size:12px;margin-bottom:10px"></div>
    <h3 style="font-size:14px;color:#e2e8f0;margin:12px 0 6px">요약 <span id="uni-rep-meta" style="color:#64748b;font-size:11px;font-weight:400"></span></h3>
    <div style="margin:0 0 6px;font-size:12px;color:#94a3b8">보기:
      <select id="uni-f-sel" onchange="uniReplayDraw()" title="선정 방식 — 요약·자산 곡선·전략별·매매내역에 모두 적용" style="background:#422006;color:#fbbf24;border:1px solid #92400e;border-radius:6px;padding:3px 6px;font-size:12px"></select>
      <span style="color:#64748b">· 맨 오른쪽 칸에서 선정 방식끼리 수익률을 비교</span></div>
    <div id="uni-sum" style="overflow-x:auto"></div>
    <div id="uni-chart" style="display:grid;grid-template-columns:repeat(auto-fill,minmax(330px,1fr));gap:10px;margin-top:8px"></div>
    <div style="margin:10px 0 4px;font-size:12px;color:#64748b">전략별 손익 곡선(강도 v2 vs 개선 AI)은 <a href="#" onclick="showTab('stratcurve');return false" style="color:#38bdf8">📉 전략별 곡선</a> 탭으로 옮김 — 모든 전략·원하는 기간</div>
    <details style="margin-top:10px;background:#0f172a;border:1px solid #1e293b;border-radius:8px;padding:6px 10px">
      <summary style="cursor:pointer;font-size:13px;color:#cbd5e1">전략별 성적</summary>
      <div id="uni-strat" style="margin-top:8px;overflow-x:auto"></div>
    </details>
    <details open style="margin-top:8px;background:#0f172a;border:1px solid #1e293b;border-radius:8px;padding:6px 10px">
      <summary style="cursor:pointer;font-size:13px;color:#cbd5e1">매매내역 <span id="uni-tr-count" style="color:#64748b;font-size:12px"></span></summary>
      <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin:8px 0">
        <select id="uni-f-acc" onchange="uniTrades()" style="background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:6px;padding:3px 6px;font-size:12px"></select>
        <input id="uni-f-q" oninput="uniTrades()" placeholder="종목·전략 검색" style="width:130px;background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:6px;padding:3px 6px;font-size:12px">
      </div>
      <div style="overflow-x:auto;max-height:520px;overflow-y:auto"><table><thead><tr>
        <th>계좌</th><th>선정</th><th>종목</th><th>전략</th><th class="r">점수</th><th class="r">매수일</th><th class="r">매수가</th><th class="r">수량</th>
        <th class="r">매도일</th><th class="r">매도가</th><th>사유</th><th class="r">보유일</th><th class="r">수익률%</th><th class="r">손익(원)</th>
      </tr></thead><tbody id="uni-trades-rows"><tr><td colspan="14" style="color:#8b949e;text-align:center">계좌 재현을 돌리면 여기에 나옵니다</td></tr></tbody></table></div>
    </details>
  </div>
  <div class="section">
    <h2>&#xBC31;&#xD14C;&#xC2A4;&#xD2B8; &#xC694;&#xC57D; &mdash; <span id="bt-src" style="color:#58a6ff;font-weight:400"></span></h2>
    <div class="stats-row" id="bt-stats">
      <div style="color:#8b949e;font-size:13px">&#xB370;&#xC774;&#xD130; &#xB85C;&#xB529;&#xC911;...</div>
    </div>
  </div>
  <div class="section">
    <h2>전체 전략 과거 백테스트 — 최대 3종목·점수 순 자본곡선 기준 <span id="sfull-meta" style="color:#8b949e;font-size:11px;font-weight:400"></span>
      <button class="runbtn" style="margin-left:8px" onclick="runTask('strategy_full','전체 전략 백테스트')">다시 계산(20~30분)</button></h2>
    <div style="font-size:12px;color:#94a3b8;margin:4px 0 10px;line-height:1.6">
      <b>신호 평균%</b> = 신호가 뜬 매매 전체의 평균 · <b>슬롯 실매매%</b> = 칸(기본 3종목)이 실제로 산 매매(같은 날은 전략 설정 점수 높은 순 — 강도 v2 / 개선 AI, 워크포워드)의 평균 —
      두 값이 다르면 자본곡선은 슬롯 쪽을 따른다(예: rsi_reversal 신호 +0.71% / 실매매 −1.62% → 자본 −100%).
      CAGR·MDD·샤프는 일별 평가(MTM) 자본곡선. <b>최근2년</b> = 표본외 구간(과거에만 좋았던 전략 판별).<br>
      ⚠ 엔진 가정: 한 전략이 칸(기본 3종목)을 단독 사용, 보유일 만기 청산(라이브의 KIS 손절·키움 익절 미반영), 비용 왕복 ≈0.33%(매도 연도 실제 거래세).
      라이브 포트(전략 혼합 4/4/2·강도 정렬)와 같지 않다 — 전략 간 '상대 비교'용. ★ = 라이브 운용 중. 매주 일요일 AI 파이프라인 뒤 자동 갱신.
    </div>
    <div style="overflow-x:auto"><table><thead><tr>
      <th>전략</th><th class="r">매매수</th><th class="r">승률</th><th class="r">신호 평균%</th>
      <th class="r">슬롯 실매매%</th><th class="r">CAGR%</th><th class="r">MDD%</th><th class="r">샤프</th>
      <th class="r">과거 평균%</th><th class="r">최근2년 평균%</th><th class="r">최근2년 CAGR%</th><th class="r">보유일</th>
    </tr></thead>
    <tbody id="sfull-rows"><tr><td colspan="12" style="color:#8b949e;text-align:center">'다시 계산' 버튼 또는 python strategy_engine.py --full</td></tr></tbody>
    </table></div>
  </div>
  <div class="section">
    <h2>&#xAC70;&#xB798; &#xB0B4;&#xC5ED; (&#xCD5C;&#xC2E0; 500&#xAC74;)</h2>
    <table><thead><tr>
      <th>&#xC885;&#xBAA9;</th><th>&#xC804;&#xB7B5;</th><th class="r">&#xC9C4;&#xC785;&#xC77C;</th>
      <th class="r">&#xCCAD;&#xC0B0;&#xC77C;</th><th class="r">net%</th><th class="r">gross%</th>
    </tr></thead>
    <tbody id="bt-rows"><tr><td colspan="6" style="color:#8b949e;text-align:center">&#xB370;&#xC774;&#xD130; &#xB85C;&#xB529;&#xC911;...</td></tr></tbody>
    </table>
  </div>
  <div class="section">
    <h2>전략 랩 — 백테스트 vs forward 실측 (갭 = forward − 백테스트 = 낙관편향 크기)</h2>
    <table><thead><tr>
      <th>전략</th><th class="r">BT수</th><th class="r">BT평균%</th>
      <th class="r">FWD수</th><th class="r">FWD평균%</th>
      <th class="r">갭%p</th><th class="r">슬롯수익%</th><th class="r">슬롯MDD%</th>
    </tr></thead>
    <tbody id="lab-rows"><tr><td colspan="8" style="color:#8b949e;text-align:center">strategy_lab.py &#xB204;&#xC801; &#xB300;&#xAE30; &mdash; &#xCD08;&#xAE30;&#xC5D4; &#xD45C;&#xBCF8; &#xC801;&#xC74C;</td></tr></tbody>
    </table>
  </div>
</div>

<!-- ===== AI 모델 ===== -->
<div id="tab-stratcurve" class="tab-content">
  <div class="section">
    <h2>전략별 곡선 — 모든 전략: <span style="color:#38bdf8">● 강도 v2</span> vs <span style="color:#f472b6">● 개선 AI</span>
      <span style="color:#8b949e;font-size:11px;font-weight:400">— 전략마다 자본 1,000만 원 · 최대 N종목(기본 3, 차 있으면 매도 전까지 안 삼) · 같은 날 후보는 그 점수 높은 순 · 워크포워드(미래 정보 없음) · 국내 전체</span></h2>
    <div style="display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-bottom:8px">
      <label style="font-size:13px;color:#cbd5e1">시작 <input type="date" id="sc-start" style="background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:6px;padding:4px 6px"></label>
      <label style="font-size:13px;color:#cbd5e1">끝 <input type="date" id="sc-end" style="background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:6px;padding:4px 6px"></label>
      <label style="font-size:13px;color:#cbd5e1">최대 종목 <input type="number" id="sc-slots" value="3" min="1" max="20" style="width:52px;background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:6px;padding:4px 6px"></label>
      <button class="runbtn" onclick="scLoad()">보기</button>
      <button class="runbtn" id="sc-runbtn" style="background:#2563eb;color:#fff" onclick="scRun(this)" title="이 기간·종목 수로 모든 전략을 강도 v2 / 개선 AI 순으로 계산(20~60분 · 거래일엔 09:30~15:00·16:30~18:00·18:45 뒤, 휴일 언제든)">이 기간 계산</button>
      <span id="sc-daily" style="font-size:12px;color:#64748b"></span>
    </div>
    <div id="sc-status" style="font-size:12px;margin-bottom:6px"></div>
    <div id="sc-runs" style="font-size:12px;margin-bottom:8px"></div>
    <div id="sc-sum" style="font-size:13px;margin-bottom:6px"></div>
    <div id="sc-tools" style="display:none;font-size:12px;color:#94a3b8;margin-bottom:6px">정렬
      <select id="sc-sort" onchange="scDraw()" style="background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:6px;padding:2px 6px;font-size:12px">
        <option value="best">더 나은 쪽 수익률</option><option value="v2">강도 v2 수익률</option><option value="ai">개선 AI 수익률</option>
        <option value="diff">AI − v2 차이</option><option value="name">이름</option></select>
      <input id="sc-q" oninput="scDraw()" placeholder="전략 이름 찾기" style="margin-left:6px;width:150px;background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:6px;padding:2px 6px;font-size:12px">
      <span id="sc-meta" style="color:#64748b"></span></div>
    <div id="sc-grid" style="display:grid;grid-template-columns:repeat(auto-fill,minmax(270px,1fr));gap:10px"></div>
    <div id="sc-modal" onclick="if(event.target===this)scClose()" style="display:none;position:fixed;inset:0;background:rgba(2,6,23,.78);z-index:9999;align-items:center;justify-content:center">
      <div style="background:#0f172a;border:1px solid #334155;border-radius:10px;padding:14px 16px;width:min(1100px,94vw);max-height:94vh;overflow:auto">
        <div style="display:flex;align-items:center;gap:10px;margin-bottom:6px"><b id="sc-modal-title" style="color:#e2e8f0;font-size:15px"></b>
          <span id="sc-modal-read" style="font-size:12px;color:#94a3b8"></span>
          <button class="runbtn" style="margin-left:auto" onclick="scClose()">닫기 ✕</button></div>
        <div id="sc-modal-body"></div>
        <div id="sc-modal-stats" style="margin-top:8px;overflow-x:auto"></div>
        <div id="sc-modal-trades" style="margin-top:12px"></div>
      </div>
    </div>
  </div>
</div>

<div id="tab-aimodel" class="tab-content">
  <div id="ai-err-box" style="display:none" class="err-box"></div>
  <div class="section">
    <h2>개선 AI 모델 <span style="color:#8b949e;font-size:12px;font-weight:400">&mdash; 같은 전략·같은 <b>날</b> 안 '수익 순위'(§107 — 12-08 까지는 같은 달)와 이익 확률을 배우는 풀링 XGBoost(§85) · 점수 0~10(5 = 그 전략 과거 신호 중 보통) · 쓰는 곳: AI 가상매매 순위(11-02 신호부터)·기간 백테스트 [개선 AI] · 모의계좌 매매에는 아직 안 씀</span></h2>
    <div class="stats-row">
      <div class="stat"><div class="v" id="ai-date">-</div><div class="l">마지막 학습</div></div>
      <div class="stat"><div class="v" id="ai-age">-</div><div class="l">경과일</div></div>
      <div class="stat"><div class="v" id="ai-n">-</div><div class="l">학습 매매(전략 수)</div></div>
      <div class="stat" title="워크포워드 검증: 같은 날 후보(3개↑) 중 점수 상위 2개 평균 − 그날 후보 평균, 전략 평균(%p)"><div class="v" id="ai-lift">-</div><div class="l">같은 날 상위 2개 효과 · AI vs 강도 v2</div></div>
      <div class="stat"><div class="v" id="ai-better">-</div><div class="l">v2 보다 나은 전략 · 해</div></div>
    </div>
    <div id="ai-note" style="font-size:12px;color:#94a3b8;margin-top:6px"></div>
  </div>
  <div class="section">
    <h2>워크포워드 검증 <span style="color:#8b949e;font-size:12px;font-weight:400">&mdash; 해마다 그 이전에 청산이 끝난 매매로만 학습 → 그 해 신호 채점(미래 미사용) · 같은 표본에서 강도 v2 와 비교 · 매주 학습 때 다시 계산</span></h2>
    <table><thead><tr>
      <th>전략</th><th class="r" title="같은 날 후보 중 AI 점수 상위 2개 평균 − 그날 후보 평균">AI 상위 2개</th><th class="r">v2 상위 2개</th><th class="r">차이</th>
      <th class="r" title="그날 후보 안에서 점수 순위와 수익 순위의 상관(평균)">AI 순위상관</th><th class="r">v2 순위상관</th><th class="r" title="후보 3개 이상인 날 수">날짜 수</th><th class="r">학습 매매</th>
    </tr></thead>
    <tbody id="ai-val-eng"><tr><td colspan="8" style="color:#8b949e;text-align:center">로딩중...</td></tr></tbody>
    </table>
    <div id="ai-val-year" style="font-size:12px;color:#cbd5e1;margin-top:8px"></div>
  </div>
  <div class="section">
    <h2>지표 중요도 <span style="color:#8b949e;font-size:12px;font-weight:400">&mdash; 모델이 나눌 때 많이 쓴 지표(이득 기준, 전략 더미 제외). 방향(좋다/나쁘다)은 전략·구간마다 다를 수 있음 · 시장 공통 지표·뉴스는 일부러 뺌</span></h2>
    <table><thead><tr><th>지표</th><th>설명</th><th class="r">비중</th><th></th></tr></thead>
    <tbody id="ai-imp"><tr><td colspan="4" style="color:#8b949e">로딩중...</td></tr></tbody>
    </table>
  </div>
  <div class="section">
    <h2>학습 기록 <span style="color:#8b949e;font-size:12px;font-weight:400">&mdash; 개선 AI 학습마다 한 줄(최신순) · 일요일 AI 파이프라인 [9] 자동 · 수동은 데이터+로그 탭 'AI 학습'</span></h2>
    <table><thead><tr>
      <th class="r">학습</th><th class="r">데이터 끝</th><th class="r">전략</th><th class="r">학습 매매</th><th class="r">AI 상위 2개</th><th class="r">v2 상위 2개</th><th class="r">AI 순위상관</th><th class="r">전략 · 해 우위</th>
    </tr></thead>
    <tbody id="ai-reg2-rows"><tr><td colspan="8" style="color:#8b949e;text-align:center">아직 기록 없음</td></tr></tbody>
    </table>
  </div>
  <div class="section">
    <details class="logdrop">
      <summary>옛 AI 모델(meta_model_v4 · 대박 확률) — 학습 중단, 기록 보존</summary>
      <div style="font-size:12px;color:#94a3b8;margin:6px 0;line-height:1.6">2026-10-30 점검(§84): 목표가 '순수익 10% 이상'이라 변동성 큰 종목을 찾는 잣대가 됐고, 같은 날 후보 고르기 실력이 없었음(AUC 0.606 중 0.597 이 '전략 이름' 효과, 지금 쓰는 전략 대부분이 학습에 없음). 파일은 그대로 두고 강도 기록의 ai_prob(옛 AI 확률)도 비교용으로 계속 남김. 아래 'test AUC·스프레드'는 전략이 섞인 효과라 실력 지표가 아님.</div>
      <div class="stats-row">
        <div class="stat"><div class="v" id="ai-old-date">-</div><div class="l">마지막 학습</div></div>
        <div class="stat"><div class="v" id="ai-fc">-</div><div class="l">피처 수</div></div>
      </div>
      <table style="margin-top:8px"><thead><tr>
        <th class="r">학습일</th><th>엔진</th><th>선택 지표그룹</th><th class="r">피처</th>
        <th class="r">test AUC</th><th class="r">스프레드%p</th><th class="r">CV best</th><th class="r">train/test</th>
      </tr></thead>
      <tbody id="ai-reg-rows"><tr><td colspan="8" style="color:#8b949e;text-align:center">기록 없음</td></tr></tbody>
      </table>
    </details>
  </div>
  <div class="section">
    <details class="logdrop">
      <summary>강도 v1 IC 가중치(공통·예전 방식) — 참고</summary>
      <table style="margin-top:8px"><thead><tr>
        <th>피처</th><th>설명</th><th class="r">IC</th><th>바</th>
      </tr></thead>
      <tbody id="ai-ic"><tr><td colspan="4" style="color:#8b949e">로딩중...</td></tr></tbody>
      </table>
    </details>
  </div>
  <div class="section">
    <h2>DB &#xD604;&#xD669; (stock.db)</h2>
    <div id="ai-db-info" style="font-size:13px;color:#8b949e"></div>
    <table style="margin-top:8px"><thead><tr>
      <th>&#xD14C;&#xC774;&#xBE14;</th><th class="r">&#xD589; &#xC218;</th><th class="r">&#xCD5C;&#xC2E0; &#xB0A0;&#xC9DC;</th>
    </tr></thead>
    <tbody id="ai-db-rows"><tr><td colspan="3" style="color:#8b949e">&#xB85C;&#xB529;&#xC911;...</td></tr></tbody>
    </table>
  </div>
  <div class="section">
    <h2>&#xB274;&#xC2A4; &#xAC10;&#xC131; (7&#xC77C;)</h2>
    <div class="stats-row">
      <div class="stat"><div class="v pos" id="ai-news-pos">-</div><div class="l">&#xAE34;&#xC815;</div></div>
      <div class="stat"><div class="v neg" id="ai-news-neg">-</div><div class="l">&#xBD80;&#xC815;</div></div>
      <div class="stat"><div class="v" id="ai-news-neu">-</div><div class="l">&#xC911;&#xB9BD;</div></div>
      <div class="stat"><div class="v" id="ai-news-tot">-</div><div class="l">&#xD569;&#xACC4;</div></div>
    </div>
    <table style="margin-top:12px"><thead><tr>
      <th>&#xC885;&#xBAA9;</th><th>&#xC81C;&#xBAA9;</th><th>&#xAC10;&#xC131;</th><th class="r">&#xB0A0;&#xC9DC;</th><th>&#xC18C;&#xC2A4;</th>
    </tr></thead>
    <tbody id="ai-news-rows"></tbody>
    </table>
  </div>
</div>

<!-- ===== 데이터+로그 ===== -->
<div id="tab-datalogs" class="tab-content">
  <div class="section">
    <h2>&#xC218;&#xB3D9; &#xC2E4;&#xD589; (&#xC81C;&#xC5B4;&#xD310;)</h2>
    <div style="color:#8b949e;font-size:12px;margin-bottom:6px">정체된 데이터가 있으면 해당 버튼이 &#xF85149;빨갛게 깜빡입니다 &mdash; 그 버튼을 누르세요.</div>
    <div id="fix-list" style="font-size:12px;margin-bottom:6px"></div>
    <div style="display:flex;flex-direction:column;gap:8px">
      <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center">
        <span style="color:#8b949e;font-size:12px;min-width:72px">데이터수집</span>
        <button class="runbtn" data-fresh="korea_stocks,usa_stocks,macro_indicators,supply_demand,news" onclick="runTask('backfill','전체 수집(backfill)')">전체 수집</button>
        <button class="runbtn" data-fresh="supply_demand" onclick="runTask('supply_demand','수급 수집')">수급</button>
        <button class="runbtn" data-fresh="macro_indicators" onclick="runTask('macro','거시지표 수집')">거시지표</button>
        <button class="runbtn" data-fresh="credit_balance" onclick="runTask('credit','신용/대차 수집')">신용/대차</button>
        <button class="runbtn" data-fresh="program_trading" onclick="runTask('program','프로그램매매 수집(최근 30일 공백)')">프로그램매매</button>
        <button class="runbtn" data-fresh="korea_indicators" onclick="runTask('indicators','기술지표 재계산(45~90분)')">기술지표</button>
        <button class="runbtn" data-fresh="foreign_ratio" onclick="runTask('foreign_ratio','외국인 지분율 수집')">외국인 지분율</button>
        <button class="runbtn" data-fresh="news" onclick="runTask('news','뉴스/공시 수집')">뉴스/공시</button>
        <button class="runbtn" onclick="runTask('after_market','시간외 등락률 수집')">시간외</button>
        <button class="runbtn" onclick="runTask('recheck','데이터 재검증')">재검증</button>
        <button class="runbtn" title="백테스트용 보조 데이터(가격·외국인·기관 → 개인 순매수 → 공매도 → 신용) 빈 날만, 끝나면 텔레그램 보고 — 백테스트 탭의 '부족분 한 번에 수집'과 같음" onclick="pbtCollect('all')">보조데이터 부족분</button>
      </div>
      <div style="color:#64748b;font-size:11px;margin:-2px 0 2px 78px">증권사 키를 쓰는 수집(전체·수급·신용/대차·프로그램매매·시간외·재검증·AI 파이프라인)과 본계좌 버튼은 거래일 08:40~09:25·15:00~15:45 엔 막힙니다(자동매매와 키 충돌) · 본계좌 매수·매도는 정규장 안(실제로 09:25~15:00)에만</div>
      <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center">
        <span style="color:#8b949e;font-size:12px;min-width:72px">신호·매매</span>
        <button class="runbtn" data-sig="1" title="[§157] 본계좌 신호 감지 — 평소엔 거래일 18:30 자동. 본계좌 설정 전략으로 오늘 신호를 만들어 db/kiwoom_real/signals.csv 에(주문 없음). 키움 모의(안C)는 끝나서 모의 신호는 안 만듦" onclick="runTask('live_signal','본계좌 신호 감지')">본계좌 신호</button>
        <button class="runbtn" data-sig="1" title="[§157] 강도·AI 가상매매 전략 전부의 오늘 신호(db/virtual_signals.csv) → 가상 장부 다시 계산. 평소엔 거래일 18:31 자동(주문 없음)" onclick="runTask('virtual_signal','가상매매 신호·재계산')">가상매매 신호·재계산</button>
        <span style="color:#fca5a5;font-size:12px;margin-left:8px">본계좌</span>
        <button class="runbtn" style="border-color:#f59e0b;color:#fcd34d" title="[§132] 본계좌 신호 재검증(주문 없음) — 장중에 본계좌 전략 설정을 바꿨을 때 먼저 누르세요. ① 지금 본계좌 설정으로 오늘 신호(전 거래일 종가 기준)를 다시 만들고(이미 있는 신호는 그대로, 새 전략·빠진 신호만 추가 · 모의계좌 신호는 안 건드림) ② 지금 [본계좌 매수]를 누르면 살 종목·수량·금액을 계산해 텔레그램과 로그로 보여 줍니다(1~3분). 확인 뒤 [본계좌 매수]. 거래일 09:25~15:00" onclick="realRunTask('real_signal_check','본계좌 신호 재검증')">본계좌 신호 재검증</button>
        <button class="runbtn" style="border-color:#ef4444;color:#fca5a5" title="[§109] 본계좌 매수 — 09:00 자동 매수가 실패했을 때. 오늘 신호 중 아직 안 산 종목만(오늘 산 종목은 다시 안 삼), 주문가능 현금 ÷ 남은 빈 칸, 지정가 = 전일 종가 +6호가(그보다 오른 종목은 미체결로 남음, §143). 매수 전 일일 손실 한도 점검. 거래일 09:25~15:00 에만(자동매매 시간·장 밖은 막힘). 모드가 실주문이면 실제 돈" onclick="realRunTask('real_buy','본계좌 매수')">본계좌 매수</button>
        <button class="runbtn" style="border-color:#ef4444;color:#fca5a5" title="[§109] 본계좌 매도 — 15:21 자동 매도가 실패했을 때. 만기·손절·급락 대상만 시장가(오늘 판 종목은 다시 안 팜, 프로그램이 산 종목만). 거래일 09:25~15:00 에만. 모드가 실주문이면 실제 돈" onclick="realRunTask('real_sell','본계좌 매도')">본계좌 매도</button>
        <button class="runbtn" style="border-color:#7f1d1d" title="본계좌 잔고 조회(주문 없음) — 본계좌 탭 [본계좌 잔고 조회]와 같음" onclick="realRunTask('real_status','본계좌 잔고',5000)">본계좌 잔고</button>
        <button class="runbtn" style="border-color:#38bdf8" title="[§110] 내일 아침 매매 예고 → 텔레그램(주문 없음) — 본계좌·키움 모의·KIS 모의 각자 지금 잔고·빈 칸·점수 순으로 내일 09:00 에 살 종목(+KIS 09:01 손절 매도). 평소엔 거래일 20:30 자동(애프터마켓 20:00 마감 뒤, §154) · 16:00 뒤에만 · 본계좌 지정가는 오늘 정규장 종가 +6호가, 애프터 가격은 참고" onclick="runTask('trade_plan_evening','내일 매매 예고')">내일 매매 예고</button>
        <button class="runbtn" style="border-color:#38bdf8" title="[§110] 마감 전 매매 예고 → 텔레그램(주문 없음) — ① 오늘 15:21 매도(만기·손절·급락)·빈 칸 보조 매수 ② 내일 살 예비 후보(장중 기준). 평소엔 거래일 15:10 자동 · 09:00~15:17 에만" onclick="runTask('trade_plan_preclose','마감 전 매매 예고')">마감 전 예고</button>
      </div>
      <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center">
        <span style="color:#8b949e;font-size:12px;min-width:72px">AI·분석·장중</span>
        <button class="runbtn" onclick="runTask('ai_pipeline','AI 파이프라인(수집→학습)')">AI 파이프라인</button>
        <button class="runbtn" onclick="runTask('ai_dataset','AI 학습 데이터셋')">AI 데이터셋</button>
        <button class="runbtn" title="개선 AI 재학습 + 해마다 검증(수 분) — 평소엔 일요일 AI 파이프라인이 자동" onclick="runTask('ai_train','개선 AI 학습')">AI 학습</button>
        <button class="runbtn" title="개선 AI 를 더 잘 가르칠 방법 비교 — 같은 날 순위 목표 · 최근 해 가중 · 실제 계좌 규칙(보유일·손절·익절) 정답 · 셋 함께 · [§117] 날 단위 피처·목표를 지금 AI·강도 v2·평균과 해마다 워크포워드로 나란히(약 1시간 · 거래일엔 09:30~15:00·16:30~18:00·18:45 뒤). 모델은 바꾸지 않음 — 결과는 텔레그램 + db/ai_model/experiment.json" onclick="runTask('ai_experiment','AI 학습 실험')">AI 학습 실험</button>
        <button class="runbtn" title="[§107] 같은 실험을 다른 씨앗(100~102)·더 긴 기간(2019~)·최근 12개월로 — 첫 결과가 운이었는지 확인(약 1시간 · 거래일엔 09:30~15:00·16:30~18:00·18:45 뒤). 지금 AI(같은 날 순위)와 예전(같은 달 순위)·최근 가중·실제 규칙 정답을 비교" onclick="runTask('ai_experiment_alt','AI 학습 실험(다른 씨앗·기간)')">실험 재확인</button>
        <button class="runbtn" title="[§117] 날 단위 실험 — 2~3칸 계좌는 '같은 날 누구'보다 '오늘 살 날인가'가 성적을 정한다(분석 기록 12-10). 지금 AI 에 날 단위 피처(그날 신호 수)를 더한 것 · 목표를 같은 해 순위로 바꾼 것 · [§123] 전략 컨디션(그 전략의 최근 90·180일 성적, 신호일 전에 끝난 매매만) · 둘을 합친 것을 지금 AI·강도 v2 와 비교. 같은 날 효과 + 칸 시뮬(3칸·점수≥5, 전략마다 해별 수익)으로 판정(약 1시간 · 거래일엔 09:30~15:00·16:30~18:00·18:45 뒤). 모델은 바꾸지 않음 — 결과는 텔레그램 + db/ai_model/experiment.json" onclick="runTask('ai_experiment_day','AI 날 단위·전략 컨디션 실험')">날 단위·컨디션 실험</button>
        <button class="runbtn" title="강도 v2 재학습 — 모의계좌 두 계좌 + 강도매매 탭 전략(전략당 1~3분). 학습할 매매가 모자라면 기존 학습표·모델을 그대로 둠 · 평소엔 일요일 AI 파이프라인 [7]이 자동. 끝난 뒤 [AI 학습]을 누르면 개선 AI 도 새 학습표로 학습" onclick="runTask('strength_v2','강도 v2 학습')">강도 v2 학습</button>
        <button class="runbtn" title="고른 전략 + 추천 전략마다 강도×손절×익절 촘촘 탐색(강도 0.1·손절 1%p·익절 2%p) + 해마다 검증(1~2시간) → 설정 화면 '🎯 권장' — 평소엔 토요일 02:00 자동(StockAI\\SettingSweep)" onclick="runTask('setting_sweep','강도·손절·익절 탐색')">설정 탐색</button>
        <button class="runbtn" style="border-color:#7f1d1d" title="[§112] 본계좌 전략마다 보유일 × 손절 × 익절을 함께 탐색 — 지금 점수 방식·기준 점수·칸 수 그대로, 2021년부터 해마다 검증(약 5분 · 거래일엔 09:30~15:00·16:30~18:00·18:45 뒤). 결과만 보여 주고 설정은 안 바꿈 → results/real_exit_sweep_날짜.json" onclick="runTask('real_exit_sweep','본계좌 보유일·손절·익절 탐색')">본계좌 보유·손익 탐색</button>
        <button class="runbtn" style="border-color:#059669" title="[§137] 합친 계좌 촘촘 탐색(본계좌) — 본계좌 전략들이 예수금 하나·최대 보유 수를 나눠 쓰는 계좌에서, 전략마다 보유 5~25일 × 손절 없음·−30~−1% × 익절 +1~+30%·없음(1% 간격, 약 2만 조합)을 다 계산. 이웃 평균·해마다 검증으로 고르고 '권장/지금 유지' 판정(약 20~60분 · 거래일엔 09:30~15:00·16:30~18:00·18:45 뒤). 일요일 파이프라인 [12] 자동. 결과는 📒 분석 기록 · 텔레그램 · AI 실험 '탐색 추천 규칙 정답'. 설정은 안 바꿈" onclick="runTask('combo_exit_sweep','합친 계좌 촘촘 탐색(본계좌)')">합친 계좌 촘촘 탐색</button>
        <button class="runbtn" style="border-color:#7f1d1d" title="[§118] 모든 전략의 보유일 × 손절 × 익절 추천을 다시 계산 — 본계좌에 있는 전략은 지금 설정, 없는 전략은 본계좌 기본값(3칸·기준 점수). 약 2시간 걸림(거래일엔 09:30~15:00·16:30~18:00·18:45 뒤), 토요일 13:00 자동. 결과는 본계좌 설정에서 전략을 고르면 요약으로 보임(db/exit_reco.json) — 설정은 안 바꿈" onclick="runTask('exit_reco','전 전략 보유·손익 추천')">전 전략 보유·손익 추천</button>
        <button class="runbtn" title="[§119] 갭 필터 검증 — 신호는 전날 15:30 종가로 정해지고 다음날 09:00 시가에 산다. 그 사이(애프터마켓·밤사이) 크게 빠지거나 오른 종목을 거르면 나아지나? 본계좌 전략으로 하락·상승갭 규칙들을 해마다 칸 시뮬로 비교(약 1분 · 거래일엔 09:30~15:00·16:30~18:00·18:45 뒤) → results/gap_check_날짜.json. 설정은 안 바꿈" onclick="runTask('gap_check','갭 필터 검증')">갭 필터 검증</button>
        <button class="runbtn" onclick="runTask('strategy_lab','전략 랩')">전략 랩</button>
        <button class="runbtn" onclick="runTask('paper_tracker','페이퍼 추적')">페이퍼 추적</button>
        <button class="runbtn" onclick="runTask('preview','장중 예비후보')">장중예비</button>
        <button class="runbtn" onclick="runTask('daily_summary','텔레그램 하루요약')">텔레그램요약</button>
        <button class="runbtn" onclick="runTask('watchdog','시스템 점검(워치독)')">시스템 점검</button>
        <button class="runbtn danger" onclick="runTask('scheduler_restart','스케줄러 재시작')">스케줄러 재시작</button>
      </div>
    </div>
    <div id="run-status" style="margin-top:10px;color:#8b949e;font-size:13px">&#xBC84;&#xD2BC;&#xC744; &#xB204;&#xB974;&#xBA74; &#xD574;&#xB2F9; &#xC791;&#xC5C5;&#xC774; &#xBC31;&#xADF8;&#xB77C;&#xC6B4;&#xB4DC;&#xB85C; &#xC2E4;&#xD589;&#xB429;&#xB2C8;&#xB2E4; (&#xB85C;&#xADF8;: logs/ &#xD3F4;&#xB354;).</div>
  </div>
  <div class="section">
    <h2>AI·탐색 작업 상태 <span style="color:#8b949e;font-size:12px;font-weight:400">&mdash; 일요일 AI 파이프라인 · 개선 AI 학습 · 백테스트 뒤 학습 · 토요일 촘촘 탐색 · 강도 v2 — 마지막 실행·결과·다음 예정 (§89) · 실패·8일 넘게 안 돎은 빨강/노랑</span></h2>
    <table><thead><tr><th>작업</th><th>상태</th><th class="r">마지막</th><th class="r">걸린 시간</th><th>내용</th><th class="r">다음 예정</th></tr></thead>
    <tbody id="ai-jobs-rows"><tr><td colspan="6" style="color:#8b949e;text-align:center">로딩중...</td></tr></tbody></table>
    <div id="ai-jobs-note" style="font-size:11px;color:#64748b;margin-top:6px"></div>
  </div>
  <div class="section">
    <h2>📒 분석 기록 <span style="color:#8b949e;font-size:12px;font-weight:400">&mdash; Claude 와 함께 한 점검·분석 결과(analysis/날짜_주제.md) · 줄을 누르면 본문 (§116)</span>
      <button class="runbtn" style="padding:4px 10px;margin-left:6px;font-size:12px" onclick="loadAnalysisNotes()">새로고침</button></h2>
    <table><thead><tr><th style="width:130px">날짜</th><th>제목</th><th>요약</th></tr></thead>
    <tbody id="an-rows"><tr><td colspan="3" style="color:#8b949e;text-align:center">로딩중...</td></tr></tbody></table>
    <pre class="logbox" id="an-body" style="margin-top:10px;display:none;white-space:pre-wrap"></pre>
  </div>
  <div class="section">
    <details class="logdrop">
      <summary>수집 로그 (collect_*.log)</summary>
      <pre class="logbox" id="log-sch" style="margin-top:10px">로딩중...</pre>
    </details>
  </div>
  <div class="section">
    <details class="logdrop">
      <summary>페이퍼 로그 (paper_*.log)</summary>
      <pre class="logbox" id="log-live" style="margin-top:10px">로딩중...</pre>
    </details>
  </div>
  <div class="section">
    <h2>전체 로그 보기
      <select id="logfile-select" onchange="loadLogFile()" style="margin-left:8px;background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:6px;padding:6px 10px;font-size:13px"></select>
      <button class="runbtn" style="padding:6px 12px; margin-left: 4px;" onclick="refreshLogFiles()">목록 새로고침</button>
      <button class="runbtn" style="padding:6px 12px; margin-left: 4px;" onclick="loadLogFile()">불러오기</button>
      <span id="logfile-info" style="color:#8b949e;font-size:12px;margin-left:8px"></span>
    </h2>
    <pre class="logbox" id="logfile-content" style="max-height:600px; margin-top: 10px;">파일을 선택하세요.</pre>
  </div>
</div>

<!-- [2026-12-08] 장중시황 탭은 사용자 요청으로 없앰(지수·키움 순위 그리드·잠정 예비후보) — API 는 남겨 둠 -->

<script>
// ── helpers ──
function fmt(n){return Number(n||0).toLocaleString()}
function pct(n){const v=Number(n||0);return (v>=0?'+':'')+v.toFixed(2)+'%'}
function clr(n){return Number(n||0)>=0?'pos':'neg'}
function safe(v,fallback='-'){return (v===null||v===undefined||v==='')?fallback:v}
function fmtB(n){const v=Number(n||0);if(v>=1e8)return (v/1e8).toFixed(1)+'억';if(v>=1e4)return (v/1e4).toFixed(0)+'만';return fmt(v)}

function showTab(id){
  document.querySelectorAll('.tab').forEach((t,i)=>t.classList.toggle('active',['overview','cheonok','real','flowmap','strength','disc','cutmon','backtest','stratcurve','aimodel','datalogs'][i]===id));
  document.querySelectorAll('.tab-content').forEach(t=>t.classList.toggle('active',t.id==='tab-'+id));
  if(id==='backtest' && typeof pbtInit==='function') pbtInit();   // 기간 백테스트 테스트기(2026-10-18) — 처음 열 때 1회 로드
  if(id==='backtest' && typeof uniLoad==='function') uniLoad();   // [2026-12-07] 국내 전체 확장 검증 — 열 때마다 새로
  if(id==='real' && typeof realLoad==='function') realLoad();     // [§96] 본계좌 — 열 때마다 새로
  if(typeof fmTab==='function') fmTab(id==='flowmap');              // [§152] 수급맵 — 열려 있는 동안 1분마다 새로
  if(id==='stratcurve' && typeof scLoad==='function') scLoad();   // [2026-12-08] 전략별 곡선 — 열 때마다 새로
  if((id==='real'||id==='mock') && typeof lcLockRefresh==='function') lcLockRefresh();   // [§108] 설정 잠금 상태 새로
}

// ── fill helpers ──
function setTxt(id,val){const el=document.getElementById(id);if(el)el.textContent=val}
function setHtml(id,html){const el=document.getElementById(id);if(el)el.innerHTML=html}
function setCls(id,cls){const el=document.getElementById(id);if(el){el.className=el.className.replace(/pos|neg|neu/g,'').trim();el.classList.add(cls)}}

function fillOverview(ch, ai, cand){
  if(!ch)return;
  const cap=Number(ch.final_capital||0);
  setTxt('ov-cap', cap>=1e8?(cap/1e8).toFixed(2)+'억':fmt(cap));
  setTxt('ov-wr', safe(ch.win_rate)+' %');
  setTxt('ov-mdd', safe(ch.mdd)+' %');
  setTxt('ov-sharpe', safe(ch.sharpe));
  setTxt('ov-trades', fmt(ch.trade_count));
  setTxt('ov-active', safe(ch.active_count,'0'));
  setTxt('ov-dbsize', (ai&&ai.db&&ai.db.size_mb||'?')+'MB');
  setTxt('ov-model', ai&&ai.ai_model&&ai.ai_model.trained?String(ai.ai_model.trained).slice(0,10):'-');   // [§85] 개선 AI 학습일
  setTxt('ov-news7', ai&&ai.news?safe(ai.news.week_total,'0'):'0');
  setTxt('ov-newsig', cand?safe(cand.new_signal_count,'0'):'0');
  // candidates table
  const rows=(cand&&cand.new_signals||cand&&cand.signals||[]);
  setHtml('ov-cand', rows.length?rows.map(r=>
    `<tr><td style="font-weight: 500;">${r.code||''}</td><td>${r.name||''}</td><td style="color:#9ca3af">${r.strategy||''}</td>
     <td class="r" style="color:#9ca3af">${String(r.signal_date||'').slice(0,8)}</td>
     <td class="r">${fmt(r.entry_price)}</td>
     <td class="r" style="font-weight: 600;">${r.score_ai!=null?Number(r.score_ai).toFixed(1):(r.ai_bigwin!=null?'<span style="color:#64748b">'+Number(r.ai_bigwin).toFixed(0)+'%</span>':(r.prob!=null?'<span style="color:#64748b">'+(Number(r.prob)*100).toFixed(1)+'%</span>':'-'))}</td></tr>`
  ).join(''):'<tr><td colspan="6" style="color:#9ca3af;text-align:center">&#xC624;&#xB298; &#xC2E0;&#xADDC; &#xD6C4;&#xBCF4; &#xC5C6;&#xC74C;</td></tr>');
}

// [§98] 전략 × 매매처 성과표
async function chPerfLoad(){
  const q=id=>(document.getElementById(id)||{}).value||'';
  let d; try{ d=await fetch(`/api/strategy_perf_all?from=${encodeURIComponent(q('chp-from'))}&to=${encodeURIComponent(q('chp-to'))}`).then(r=>r.json()); }
  catch(e){ setHtml('ch-perf','<tr><td style="color:#f87171">불러오기 실패</td></tr>'); return; }
  if(!d||!d.ok){ setHtml('ch-perf',`<tr><td style="color:#f87171">${(d&&d.msg)||'오류'}</td></tr>`); return; }
  const E=v=>String(v==null?'':v).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
  const sg=v=>v==null?'-':((v>=0?'+':'')+Number(v).toFixed(2)+'%');
  const col=v=>v==null?'#9ca3af':(v>=0?'#10b981':'#f87171');
  const PL=d.places||[];
  setHtml('chp-head',`<tr><th class="sortable">전략</th><th class="sortable">쓰는 곳</th>${PL.map(p=>`<th class="r sortable" title="${E(p.note)}">${E(p.label)}${p.note?'<div style="font-size:10px;font-weight:400;color:#64748b;white-space:normal;max-width:150px">'+E(p.note)+'</div>':''}</th>`).join('')}<th class="r sortable" title="모든 매매처 합(손익 원은 계좌 크기가 달라 합치지 않음)">합계</th></tr>`);
  const cellHtml=(c,showPnl)=>{
    if(!c) return '<td class="r" data-v="" style="color:#374151">-</td>';
    const top=c.n?`<b style="color:${col(c.avg_pct)}">${sg(c.avg_pct)}</b> <span style="color:#cbd5e1">${c.n}건 · 승 ${c.win_pct}%</span>`:'<span style="color:#64748b">완료 0</span>';
    const pnl=showPnl&&c.n?`<div style="color:${col(c.pnl)}">${c.pnl>=0?'+':''}${fmt(c.pnl)}원</div>`:'';
    const op=c.open_n?`<div style="color:#93c5fd">보유 ${c.open_n}${c.open_avg_pct!=null?' ('+sg(c.open_avg_pct)+')':''}</div>`:'';
    const dry=c.dry?`<div style="color:#fbbf24">드라이런 매수 ${c.dry}건</div>`:'';
    return `<td class="r" data-v="${c.n&&c.avg_pct!=null?c.avg_pct:''}" style="white-space:nowrap">${top}${pnl}${op}${dry}</td>`;
  };
  const rows=d.rows||[];
  setHtml('ch-perf',rows.length?rows.map(r=>{
    const uses=(r.uses||[]).map(u=>E(u.label)+(u.slots!=null&&u.slots!==''?' '+E(u.slots)+(typeof u.slots==='number'?'칸':''):'')).join(' · ');
    return `<tr data-eng="${E(r.engine)}"><td style="font-weight:600;cursor:pointer;white-space:nowrap" data-v="${E(r.engine)}" title="클릭 = 이 전략의 매매내역 펼치기/접기"
        onclick="chPerfToggle(this.closest('tr').dataset.eng)"><span class="chp-arrow" style="color:#64748b">▸</span> ${E(r.engine)}</td>
      <td style="font-size:11px;color:#fcd34d" data-v="${E(uses)}">${uses?'📍 '+uses:'<span style="color:#64748b">지금 안 씀</span>'}</td>
      ${PL.map(p=>cellHtml((r.cells||{})[p.key],true)).join('')}${cellHtml(r.total,false)}</tr>`;}).join('')
    :`<tr><td colspan="${PL.length+3}" style="color:#9ca3af;text-align:center">이 기간 매매 없음</td></tr>`);
  setTxt('chp-info', `${rows.length}전략 · ${d.from||d.to?(d.from||'처음')+' ~ '+(d.to||'오늘'):'전체 기간'} · 전략 이름 클릭 = 매매내역`);
  _chpPlaces=Object.fromEntries(PL.map(p=>[p.key,p.label]));
  _tblReapply(['ch-perf']);
  [..._chpOpen].forEach(e=>_chpDetail(e));          // 다시 그린 뒤에도 펼쳐 둔 전략은 그대로
}
// [2026-12-07] 천억이 탭 — 전략을 누르면 그 전략의 모든 매매처 매매내역을 표 아래로 펼친다
let _chpPlaces={}; const _chpOpen=new Set();
function _chpRow(eng){ const tb=document.getElementById('ch-perf'); return tb?[...tb.children].find(r=>r.dataset&&r.dataset.eng===eng):null; }
function _chpDet(eng){ const tb=document.getElementById('ch-perf'); return tb?[...tb.children].find(r=>r.dataset&&r.dataset.detailOf===eng):null; }
function chPerfToggle(eng){
  const ex=_chpDet(eng), row=_chpRow(eng);
  if(ex){ ex.remove(); _chpOpen.delete(eng); const a=row&&row.querySelector('.chp-arrow'); if(a) a.textContent='▸'; return; }
  _chpOpen.add(eng); _chpDetail(eng);
}
async function _chpDetail(eng){
  const row=_chpRow(eng); if(!row) return;
  let tr=_chpDet(eng);
  if(!tr){ tr=document.createElement('tr'); tr.dataset.detailOf=eng; tr.dataset.pin='1'; row.after(tr); }
  const a=row.querySelector('.chp-arrow'); if(a) a.textContent='▾';
  tr.innerHTML=`<td colspan="${row.children.length}" style="background:#0b1220;padding:6px 10px;color:#94a3b8">${eng} 매매내역 불러오는 중…</td>`;
  const q=id=>(document.getElementById(id)||{}).value||'';
  let d; try{ d=await fetch(`/api/strategy_perf_all?from=${encodeURIComponent(q('chp-from'))}&to=${encodeURIComponent(q('chp-to'))}&trades=${encodeURIComponent(eng)}`).then(r=>r.json()); }
  catch(e){ tr.firstChild.textContent='불러오기 실패: '+e.message; return; }
  if(!d||!d.ok){ tr.firstChild.textContent=(d&&d.msg)||'오류'; return; }
  tr._chpTrades=d.trades||[]; _chpRender(tr, eng, '');
}
function _chpRender(tr, eng, place){
  const E=v=>String(v==null?'':v).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
  const D=v=>v?String(v).replace(/^(\\d{4})(\\d{2})(\\d{2}).*$/,'$1-$2-$3'):'';
  const N=v=>(v===''||v==null||isNaN(Number(v)))?'-':Number(v).toLocaleString();
  const C=v=>(v===''||v==null||isNaN(Number(v)))?'#9ca3af':(Number(v)>=0?'#10b981':'#f87171');
  const all=tr._chpTrades||[]; const cnt={}; all.forEach(t=>{cnt[t.place]=(cnt[t.place]||0)+1;});
  const rows=place?all.filter(t=>t.place===place):all;
  const opts=`<option value="">매매처 전체 (${all.length})</option>`+Object.keys(cnt).map(k=>`<option value="${E(k)}"${k===place?' selected':''}>${E(_chpPlaces[k]||k)} (${cnt[k]})</option>`).join('');
  const body=rows.map(t=>`<tr><td style="white-space:nowrap">${E(_chpPlaces[t.place]||t.place)}${t.account?' <span style="color:#64748b">'+E(t.account)+'</span>':''}${t.selection?'<div style="font-size:10px;color:#fbbf24">'+E(String(t.selection).replace(/\\(.*\\)/,''))+'</div>':''}</td>
    <td>${E(t.name||'')} <span style="color:#64748b">${E(t.code||'')}</span></td>
    <td class="r">${D(t.buy_date)}</td><td class="r">${N(t.buy_price)}</td><td class="r">${N(t.qty)}</td>
    <td class="r">${D(t.sell_date)||'-'}</td><td class="r">${t.sell_price===''?'-':N(t.sell_price)}</td>
    <td class="r" style="color:${C(t.pct)};font-weight:600">${t.pct==null||t.pct===''?'-':((Number(t.pct)>=0?'+':'')+Number(t.pct).toFixed(2)+'%')}</td>
    <td class="r" style="color:${C(t.pnl)}">${t.pnl===''||t.pnl==null?'-':N(t.pnl)}</td>
    <td style="color:${t.status==='보유중'?'#93c5fd':'#cbd5e1'}">${E(t.status||'')}</td></tr>`).join('');
  tr.innerHTML=`<td colspan="${(_chpRow(eng)||{children:[1]}).children.length}" style="background:#0b1220;padding:6px 10px">
    <div style="display:flex;gap:8px;align-items:center;margin-bottom:4px;font-size:12px;color:#cbd5e1"><b>${E(eng)}</b> 매매내역
      <select onchange="_chpRender(this.closest('tr'),'${E(eng)}',this.value)" style="background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:4px;padding:1px 4px;font-size:12px">${opts}</select>
      <span style="color:#64748b">진입일 기준 · 수익률은 매매비용 뺀 값 · 재현 = 가정 매매</span>
      <button class="runbtn" style="padding:0 6px;margin-left:auto" onclick="chPerfToggle('${E(eng)}')">접기</button></div>
    <div style="max-height:360px;overflow:auto"><table style="font-size:12px;width:100%"><thead><tr><th>매매처</th><th>종목</th><th class="r">매수일</th><th class="r">매수가</th><th class="r">수량</th>
      <th class="r">매도일</th><th class="r">매도가</th><th class="r">수익률</th><th class="r">손익(원)</th><th>상태·사유</th></tr></thead>
      <tbody>${body||'<tr><td colspan="10" style="color:#9ca3af;text-align:center">매매 없음</td></tr>'}</tbody></table></div></td>`;
}
// ── [2026-12-08] 전략 줄 클릭 → 그 전략 매매내역 펼침(천억이 탭과 같은 모양) ─────────────────────────
//   모의계좌(키움·KIS) 전략별 성과 · 강도매매 '전략별 강도 요약' · AI/강도 가상매매 전략별 · 재현 전략별.
//   매매내역은 천억이 탭과 같은 /api/strategy_perf_all?trades= (그 표의 매매처만 · 강도 요약은 모든 매매처),
//   재현은 이미 받은 재현 결과에서. 5분마다 표를 다시 그려도 펼친 줄은 다시 펼친다(_sdRestore).
const _sdOpen={};    // 상자 id -> Set(줄 키)
const _sdCache={};   // 전략 -> {at, trades}
const _SD_PLACE={kiwoom:'키움 모의(종료)',kis:'KIS 모의(종료)',kiwoom_real:'본계좌',ai:'AI 가상',strength:'강도 가상',disc:'공시 가상',
  replay:'재현',replay_v2:'재현·강도 v2',replay_ai:'재현·개선 AI',replay_ens:'재현·v2+AI 평균',replay_acct:'재현·계좌 설정'};   // 서버 _PERF_PLACES 와 같은 이름
const _sdEsc=v=>String(v==null?'':v).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function _sdCell(box, key, eng, place, inner, style){
  return `<td class="sd-cell" data-sd-box="${_sdEsc(box)}" data-sd-key="${_sdEsc(key)}" data-sd-eng="${_sdEsc(eng)}" data-sd-place="${_sdEsc(place)}" data-v="${_sdEsc(eng)}"
    onclick="sdToggle(this)" style="cursor:pointer;${style||''}" title="클릭: 이 전략 매매내역 펼치기/접기"><span class="sd-arrow" style="color:#64748b">▸</span> ${inner}</td>`;
}
function _sdDetailRow(td){
  const row=td.closest('tr'), nx=row&&row.nextElementSibling;
  return (nx&&nx.dataset&&nx.dataset.detailOf===td.dataset.sdKey)?nx:null;
}
function sdToggle(td){
  const box=td.dataset.sdBox, key=td.dataset.sdKey, set=_sdOpen[box]||(_sdOpen[box]=new Set());
  const ex=_sdDetailRow(td);
  if(ex){ ex.remove(); set.delete(key); const a=td.querySelector('.sd-arrow'); if(a) a.textContent='▸'; return; }
  set.add(key); _sdShow(td);
}
function sdClose(btn){
  const det=btn.closest('tr[data-detail-of]'); if(!det) return;
  const tb=det.parentNode, key=det.dataset.detailOf;
  const td=Array.from(tb.querySelectorAll(':scope > tr > td.sd-cell')).find(x=>x.dataset.sdKey===key);
  if(td) sdToggle(td); else det.remove();
}
function _sdRestore(box){
  const set=_sdOpen[box]; if(!set||!set.size) return;
  document.querySelectorAll(`td.sd-cell[data-sd-box="${box}"]`).forEach(td=>{ if(set.has(td.dataset.sdKey)&&!_sdDetailRow(td)) _sdShow(td); });
}
async function _sdTrades(eng){
  const c=_sdCache[eng]; if(c&&Date.now()-c.at<60000) return c.trades;
  const d=await fetch(`/api/strategy_perf_all?trades=${encodeURIComponent(eng)}`).then(r=>r.json());
  if(!d||!d.ok) throw new Error((d&&d.msg)||'오류');
  _sdCache[eng]={at:Date.now(), trades:d.trades||[]};
  return d.trades||[];
}
async function _sdShow(td){
  const row=td.closest('tr'); if(!row) return;
  const key=td.dataset.sdKey, eng=td.dataset.sdEng, place=td.dataset.sdPlace;
  row.dataset.eng=key;                       // 표를 정렬해도 펼친 줄이 이 줄 바로 아래로(_applyTblSort)
  let tr=_sdDetailRow(td);
  if(!tr){ tr=document.createElement('tr'); tr.dataset.detailOf=key; tr.dataset.pin='1'; row.after(tr); }
  const a=td.querySelector('.sd-arrow'); if(a) a.textContent='▾';
  const span=row.children.length;
  if(!tr.firstChild) tr.innerHTML=`<td colspan="${span}" style="background:#0b1220;padding:6px 10px;color:#94a3b8">${_sdEsc(eng)} 매매내역 불러오는 중…</td>`;
  let list;
  try{
    if(place==='replay-local'){
      const R=(_uni&&_uni.replay)||{}, [acc,mode]=(td.dataset.sdKey||'').split('|');
      list=(R.trades||[]).filter(t=>_uniKeep(t)&&t['전략']===eng&&t['계좌']===acc&&(t['모드']||'tv')===mode).map(t=>({
        place:'replay', account:t['계좌'], code:t['종목코드'], name:t['종목명'], buy_date:t['매수일'], buy_price:t['매수가'], qty:t['수량'],
        sell_date:t['매도일'], sell_price:t['매도가'], pct:t['수익률%'], pnl:t['손익(원)'], status:t['청산사유'], score:t['점수']}));
    } else {
      const all=await _sdTrades(eng);
      list=place?all.filter(t=>t.place===place):all;
    }
  }catch(e){ tr.innerHTML=`<td colspan="${span}" style="background:#0b1220;padding:6px 10px;color:#f87171">불러오기 실패: ${_sdEsc(e.message)}</td>`; return; }
  if(!tr.isConnected) return;
  list=list.slice().sort((x,y)=>String(y.buy_date||'').localeCompare(String(x.buy_date||'')));   // 최근 진입 먼저
  const D=v=>v?String(v).replace(/^(\\d{4})(\\d{2})(\\d{2}).*$/,'$1-$2-$3'):'';
  const N=v=>(v===''||v==null||isNaN(Number(v)))?'-':Number(v).toLocaleString();
  const C=v=>(v===''||v==null||isNaN(Number(v)))?'#9ca3af':(Number(v)>=0?'#10b981':'#f87171');
  const multi=new Set(list.map(t=>t.place)).size>1, hasScore=list.some(t=>(t.score!=null&&t.score!=='')||t.ai_score!=null);   // [§193]
  const SC=t=>(t.score==null||t.score===''?'-':Number(t.score).toFixed(2))+(t.ai_score!=null?` <span style="color:#a78bfa;font-size:11px">AI ${Number(t.ai_score).toFixed(2)}</span>`:'');
  const closed=list.filter(t=>t.pct!=null&&t.pct!==''&&t.status!=='보유중'&&t.status!=='보유중(평가)');
  const win=closed.length?Math.round(closed.filter(t=>Number(t.pct)>0).length/closed.length*100):null;
  const body=list.map(t=>`<tr>${multi?`<td style="white-space:nowrap">${_sdEsc((_chpPlaces||{})[t.place]||_SD_PLACE[t.place]||t.place)}${t.account?' <span style="color:#64748b">'+_sdEsc(t.account)+'</span>':''}</td>`:''}
    <td>${_sdEsc(t.name||'')} <span style="color:#64748b">${_sdEsc(t.code||'')}</span></td>${hasScore?`<td class="r" data-v="${t.score==null?'':t.score}">${SC(t)}</td>`:''}
    <td class="r">${D(t.buy_date)}</td><td class="r">${N(t.buy_price)}</td><td class="r">${N(t.qty)}</td>
    <td class="r">${D(t.sell_date)||'-'}</td><td class="r">${t.sell_price===''||t.sell_price==null?'-':N(t.sell_price)}</td>
    <td class="r" style="color:${C(t.pct)};font-weight:600" data-v="${t.pct==null?'':t.pct}">${t.pct==null||t.pct===''?'-':((Number(t.pct)>=0?'+':'')+Number(t.pct).toFixed(2)+'%')}</td>
    <td class="r" style="color:${C(t.pnl)}">${t.pnl===''||t.pnl==null?'-':N(t.pnl)}</td>
    <td style="color:${String(t.status||'').startsWith('보유중')?'#93c5fd':'#cbd5e1'}">${_sdEsc(t.status||'')}</td></tr>`).join('');
  const nc=8+(multi?1:0)+(hasScore?1:0);
  tr.innerHTML=`<td colspan="${span}" style="background:#0b1220;padding:6px 10px">
    <div style="display:flex;gap:8px;align-items:center;margin-bottom:4px;font-size:12px;color:#cbd5e1"><b>${_sdEsc(eng)}</b> 매매내역 ${list.length}건
      ${closed.length?`<span style="color:#94a3b8">· 청산 ${closed.length}건 승률 ${win}%</span>`:''}
      <span style="color:#64748b">최근 진입 먼저 · 수익률은 매매비용 뺀 값 · 머리글 클릭 = 정렬</span>
      <button class="runbtn" style="padding:0 6px;margin-left:auto" onclick="sdClose(this)">접기</button></div>
    <div style="max-height:360px;overflow:auto"><table style="font-size:12px;width:100%"><thead><tr>${multi?'<th>매매처</th>':''}<th>종목</th>${hasScore?'<th class="r" title="매수 때 강도 점수(계좌는 매수 판정에 쓴 점수 · AI 가상은 보라색 = AI 확률, 정렬은 강도 기준)">강도 점수</th>':''}<th class="r">매수일</th><th class="r">매수가</th><th class="r">수량</th>
      <th class="r">매도일</th><th class="r">매도가</th><th class="r">수익률</th><th class="r">손익(원)</th><th>상태·사유</th></tr></thead>
      <tbody>${body||`<tr><td colspan="${nc}" style="color:#9ca3af;text-align:center">매매 없음</td></tr>`}</tbody></table></div></td>`;
}

function fillCheonok(ch){
  if(!ch)return;
  chPerfLoad();
  setTxt('ch-trades', fmt(ch.trade_count));
  setTxt('ch-wr', safe(ch.win_rate)+' %');
  setTxt('ch-avg', pct(ch.avg_return));
  setTxt('ch-mdd', safe(ch.mdd)+' %');
  setTxt('ch-sharpe', safe(ch.sharpe));
  const cap=Number(ch.final_capital||0);
  setTxt('ch-cap', cap>=1e8?(cap/1e8).toFixed(2)+'억':fmt(cap));
  setTxt('ch-active-info', `활성 신호 ${safe(ch.active_count,'0')}건`);
  setTxt('ch-sig-file', ch.signals_file?`(${ch.signals_file})`:'');   // [§157] 모의 종료 뒤 본계좌 신호
  const sigs=ch.signals||[];
  setHtml('ch-signals', sigs.length?sigs.map(r=>
    `<tr><td style="font-weight: 500;">${r.code||''} ${r.name||''}</td><td style="color:#9ca3af;font-size:12px">${r.strategy||''}</td>
     <td class="r" style="color:#9ca3af">${String(r.signal_date||'').slice(0,8)}</td>
     <td class="r">${fmt(r.entry_price_close)}</td>
     <td class="r" style="color:#9ca3af">${String(r.target_exit_date||'').slice(0,8)}</td>
     <td class="r ${clr(r.est_pct)}" style="font-weight: 600;">${r.est_pct!=null?pct(r.est_pct):'-'}</td></tr>`
  ).join(''):'<tr><td colspan="6" style="color:#9ca3af;text-align:center">만료된 신호만 있거나 없음</td></tr>');
}

function fillSlots(elId, slots){
  const el=document.getElementById(elId);if(!el)return;
  if(!slots||!slots.length){el.innerHTML='<div style="color:#9ca3af;font-size:13px">슬롯 없음</div>';return;}
  el.innerHTML=slots.map(s=>{
    const used=s.used||0, mx=s.max||0;
    const dots='●'.repeat(Math.min(used,mx))+'○'.repeat(Math.max(0,mx-used));
    const stop=(s.stop_pct!==''&&s.stop_pct!=null)?`손절 ${s.stop_pct}%`:'손절 없음';
    return `<div class="slotitem">
      <div class="slothead" onclick="var b=this.parentNode.querySelector('.slotbody');b.classList.toggle('open');this.querySelector('.caret').textContent=b.classList.contains('open')?'▾':'▸'">
        <span class="slotname">${s.label||s.strategy||''} <span style="color:#9ca3af;font-size:12px;font-weight:normal;margin-left:6px">${s.strategy||''}</span></span>
        <span style="font-size:14px;font-weight:600;"><b class="${used?'pos':'neu'}">${used}/${mx}</b> <span style="color:#64748b;letter-spacing:2px;margin-left:4px">${dots}</span></span>
        <span class="caret">▸</span>
      </div>
      <div class="slotbody">
        <div><b style="color:#10b981">진입</b> &nbsp;${s.entry||'-'}</div>
        <div style="margin-top:6px"><b style="color:#ef4444">청산</b> &nbsp;${s.exit||'-'}</div>
        <div style="margin-top:8px;color:#94a3b8;background:rgba(255,255,255,0.03);padding:8px;border-radius:6px;">보유 ${s.holding||'?'}영업일 · ${stop} · 진입가=신호일 종가 / 실제 매수=다음 영업일 09시대</div>
      </div>
    </div>`;
  }).join('');
}

function fillBal(elId, snap){
  const el=document.getElementById(elId); if(!el) return;
  if(!snap || snap.deposit==null){ el.innerHTML='<div style="color:#9ca3af;font-size:13px">스냅샷 없음</div>'; return; }
  const npos=(snap.positions||[]).length;
  let h='';
  if(snap.total_eval!=null)
    h+=`<div class="stat"><div class="v">${fmt(snap.total_eval)}원</div><div class="l">총평가금액</div></div>`;
  h+=`<div class="stat"><div class="v" style="font-size:20px">${fmt(snap.deposit)}원</div><div class="l">예수금(정산완료)</div></div>`;
  if(snap.orderable!=null && snap.orderable!==snap.deposit)
    h+=`<div class="stat"><div class="v" style="font-size:20px">${fmt(snap.orderable)}원</div><div class="l">주문가능(D+2)</div></div>`;
  if(snap.eval_pnl_net!=null)        // [§83] 수익금(손해금) − 매매비용(매수·매도 수수료 + 거래세)
    h+=`<div class="stat pbt-tip" data-tip="${'미실현 손익(비용 차감)|가격 차이 '+fmt(snap.eval_pnl_gross)+'원 − 매매비용 '+fmt(snap.eval_cost)+'원(매수·매도 수수료 0.015% + 거래세)|증권사 화면 값: '+(snap.eval_pnl!=null?fmt(snap.eval_pnl)+'원':'-')+(snap.eval_pnl_missing?'|매입가를 몰라 뺀 종목 '+snap.eval_pnl_missing+'개':'')}"><div class="v ${clr(snap.eval_pnl_net)}" style="font-size:20px">${fmt(snap.eval_pnl_net)}원</div><div class="l">미실현 손익(비용 차감)</div></div>`;
  else if(snap.eval_pnl!=null)
    h+=`<div class="stat"><div class="v ${clr(snap.eval_pnl)}" style="font-size:20px">${fmt(snap.eval_pnl)}원</div><div class="l">평가손익(증권사)</div></div>`;
  h+=`<div class="stat"><div class="v">${npos}</div><div class="l">보유 종목</div></div>`;
  h+=`<div class="stat"><div class="v" style="font-size:14px">${snap.date||''} ${snap.time||''}</div><div class="l">스냅샷 기준</div></div>`;
  el.innerHTML=h;
}

function fillOrders(elId, cntId, trades, total, opt){
  const tb=document.getElementById(elId); if(!tb) return;
  const rows=(trades||[]).slice(0,80);
  const cnt=document.getElementById(cntId);
  if(cnt) cnt.textContent = total ? `(전체 ${fmt(total)}건 중 최근 ${rows.length})` : '';
  const dm=d=>{const s=String(d||'');return s.length>=8?s.slice(4,6)+'/'+s.slice(6,8):'';};
  tb.innerHTML = rows.length ? rows.map(t=>{
    const bt=(dm(t.buy_date)+' '+(t.buy_time||'').slice(0,5)).trim();
    const st=t.open?'<span style="color:#64748b;font-weight:600">보유중</span>'
                   :(dm(t.sell_date)+' '+(t.sell_time||'').slice(0,5)).trim();
    const hasPnl = !t.open && t.pnl!=='' && t.pnl!=null;
    const pnlAmt = hasPnl ? `<span class="${clr(t.pnl)}" style="font-weight:600">${fmt(t.pnl)}원</span>` : '';
    const pnlPct = hasPnl ? `<span class="${clr(t.pnl_pct)}" style="font-weight:600">${pct(t.pnl_pct)}</span>` : '';
    const sc=t.score_ic;
    return `<tr${t.open?' style="background:rgba(56,189,248,0.05)"':''}>
      <td style="font-weight:500">${t.name||''} <span style="color:#94a3b8;font-size:12px;font-weight:normal">${t.code||''}</span></td>
      <td class="r" style="font-size:12px;color:#cbd5e1">${bt}</td>
      <td class="r" style="font-size:12px;color:#cbd5e1">${st}</td>
      <td style="color:#94a3b8;font-size:12px">${t.strategy||''}</td>
      <td class="r">${sc!=null?(sc>=5.7?'<b style="color:#10b981">'+sc+'</b>':sc):''}</td>
      <td class="r">${fmt(t.qty)}</td>
      <td class="r">${(opt&&opt.adjust)?_rtBuyCell(t):fmt(t.buy_price)}</td>
      <td class="r"${(opt&&opt.adjust)&&t.sell_src?` title="매도가 출처: ${_lcEsc(t.sell_src==='체결'?'키움 체결가':t.sell_src==='기록'?'주문 기록(시장가 매도는 그날 종가로 대신)':t.sell_src)}"`:''}>${t.open?'':fmt(t.sell_price)}</td>
      <td class="r">${pnlAmt}</td>
      <td class="r">${pnlPct}</td>
      <td style="font-size:12px;color:#94a3b8">${t.reason||''}</td></tr>`;
  }).join('') : '<tr><td colspan="11" style="color:#9ca3af;text-align:center">매매내역 없음</td></tr>';
}

// [§144] 본계좌 매매 내역 — 매수 단가 칸: 금액(단가×수량)·출처, [조정] 으로 매수 금액 직접 고침(조정 표시)
const _RT_SRC={'체결':'키움 체결가(주문체결내역)','잔고 평균':'매수일 잔고 평균가(체결가 조회 전 임시)','기록':'주문 기록 값(신호 종가 — 실제와 다를 수 있음)','조정':'직접 조정한 금액'};
function _rtBuyCell(t){
  const amt=Math.round((Number(t.buy_exact)||Number(t.buy_price)||0)*(Number(t.buy_order_qty)||Number(t.qty)||0));
  const adj=t.buy_src==='조정', warn=t.buy_src==='기록';
  const tip=`매수 금액 ${fmt(amt)}원 (${fmt(t.buy_order_qty||t.qty)}주) · 출처: ${_RT_SRC[t.buy_src]||t.buy_src||'-'}${adj&&t.buy_adj?' · '+t.buy_adj:''}`;
  return `<span title="${_lcEsc(tip)}" style="cursor:help${warn?';color:#fbbf24':''}">${fmt(t.buy_price)}</span>`
    +(adj?` <span title="${_lcEsc(t.buy_adj||'')}" style="font-size:10px;color:#0f172a;background:#fbbf24;border-radius:4px;padding:0 4px;font-weight:700;cursor:help">조정</span>`:'')
    +`<div style="font-size:11px;color:#64748b">${fmt(amt)}원${t.buy_key?` <button class="runbtn" style="font-size:10px;padding:0 5px" data-k="${_lcEsc(t.buy_key)}" data-a="${amt}" data-q="${t.buy_order_qty||t.qty}" data-n="${_lcEsc(t.name||t.code||'')}" data-j="${adj?1:0}" onclick="rtAdjust(this.dataset)">조정</button>`:''}</div>`;
}
async function rtAdjust(D){
  const cur=Number(D.a)||0, q=Number(D.q)||0;
  const v=window.prompt(`${D.n} 매수 금액(원)을 입력하세요 — 지금 ${fmt(cur)}원 (${fmt(q)}주)\n· 수량도 바꾸려면 '금액/수량' (예: 1609920/344)\n· 메모는 뒤에 '#메모'${D.j==='1'?'\\n· 비우고 확인하면 조정 해제(원래 금액으로)':''}`, D.j==='1'?'':String(cur));
  if(v===null) return;
  const t=v.trim();
  let body;
  if(!t){ if(D.j!=='1') return; body={key:D.k, clear:true}; }
  else {
    const [main,note]=t.split('#'); const [am,qq]=main.split('/');
    const amount=Number(String(am||'').replace(/[^0-9.]/g,'')), qty=qq?Number(String(qq).replace(/[^0-9]/g,'')):null;
    if(!(amount>0)||(qq&&!(qty>0))){ alert('금액(과 수량)은 0보다 큰 숫자로'); return; }
    body={key:D.k, amount, qty, note:(note||'').trim(), orig_price:q?Math.round(cur/q):null, orig_qty:q};
  }
  const d=await _realPost('/api/real/adjust', body);
  if(!d.ok){ alert(d.msg||'실패'); return; }
  realLoad();
}
function fillStopMonitor(elId, tsId, mon){
  const tb=document.getElementById(elId); if(!tb) return;
  const items=(mon&&mon.items)||[];
  const ts=document.getElementById(tsId);
  if(ts) ts.textContent = mon&&mon.updated ? '('+mon.updated+')' : '';
  if(!items.length){
    tb.innerHTML='<tr><td colspan="5" style="color:#9ca3af;text-align:center">장중 15분마다 갱신 (보유 없음/장외)</td></tr>';
    return;
  }
  tb.innerHTML=items.map(x=>{
    const fired=x.room_pp<=0, imm=x.imminent;
    const badge=fired?'<span style="color:#ef4444;font-weight:bold;background:rgba(239,68,68,0.1);padding:4px 8px;border-radius:4px;">● 손절선도달(마감청산)</span>'
              :imm?'<span style="color:#f59e0b;font-weight:bold;background:rgba(245,158,11,0.1);padding:4px 8px;border-radius:4px;">▲ 임박</span>'
              :'<span style="color:#10b981">정상</span>';
    return `<tr>
      <td style="font-weight:500">${x.name||''} <span style="color:#94a3b8;font-size:12px;font-weight:normal">${x.code||''}</span></td>
      <td class="r ${clr(x.pnl_pct)}" style="font-weight:600">${(x.pnl_pct>=0?'+':'')+x.pnl_pct}%</td>
      <td class="r neg">${x.stop_pct}%</td>
      <td class="r ${x.room_pp<=3?'neg':'neu'}" style="font-weight:600">${x.room_pp}</td>
      <td>${badge}</td></tr>`;
  }).join('');
}

function fillStratPerf(elId, perf){
  const rows=perf||[];
  const place={'mock-stratperf':'kiwoom','kis-stratperf':'kis'}[elId]||'';
  setHtml(elId, rows.length?rows.map(r=>`<tr>
    ${_sdCell(elId, r.strategy||'', r.strategy||'', place, _sdEsc(r.strategy||''), 'color:#cbd5e1;font-weight:500')}
    <td class="r">${r.closed_n||0}</td>
    <td class="r" style="font-weight:600">${r.win_pct!=null?r.win_pct+'%':'-'}</td>
    <td class="r ${clr(r.avg_pct)}" style="font-weight:600">${r.avg_pct!=null?pct(r.avg_pct):'-'}</td>
    <td class="r ${clr(r.realized_pnl)}" style="font-weight:600">${fmt(r.realized_pnl)}원</td>
    <td class="r">${r.open_n||0}</td>
    <td class="r ${clr(r.unreal_pnl)}" style="font-weight:600">${fmt(r.unreal_pnl)}원</td></tr>`).join('')
    :'<tr><td colspan="7" style="color:#9ca3af;text-align:center">완료·보유 거래 없음</td></tr>');
  _sdRestore(elId);
}

function fillMock(mock, kis){
  if(mock&&!mock.error){
    fillBal('mock-bal', mock.snapshot);
    fillOrders('mock-orders','mock-ord-cnt', mock.trades, mock.trade_total);
    fillSlots('mock-slots', mock.slot_status||[]);
    fillStratPerf('mock-stratperf', mock.strategy_perf);
    const pos=mock.positions||[];
    setHtml('mock-pos', pos.length?pos.map(r=>{
      const ev=(r.evlt_amt!=null&&r.evlt_amt!=='')?r.evlt_amt:(Number(r.qty)||0)*(Number(r.cur_price||r.current_price)||0);
      return `<tr><td style="font-weight:500">${r.code||''} ${r.name||''}</td><td style="color:#94a3b8;font-size:12px">${r.strategy||''}</td>
       <td class="r">${r.score_ic!=null?(r.score_ic>=5.7?'<b style="color:#10b981">'+r.score_ic+'</b>':r.score_ic):'-'}</td>
       <td class="r">${fmt(r.qty)}</td><td class="r">${fmt(r.avg_price)}</td>
       <td class="r">${fmt(r.cur_price||r.current_price)}</td>
       <td class="r">${fmt(ev)}원</td>
       <td class="r ${clr(r.pnl)} pbt-tip" data-tip="${'비용 차감 손익|가격 차이 '+fmt(r.pnl_gross)+'원 − 매매비용 '+fmt(r.pnl_cost)+'원'+(r.broker_pnl!=null?'|증권사 화면 값: '+fmt(r.broker_pnl)+'원':'')+(r.avg_from_ledger?'|매입가는 원장 진입가로 대체':'')}" style="font-weight:600">${r.pnl==null?'-':fmt(r.pnl)+'원'}</td>
       <td class="r ${clr(r.pnl_pct)}" style="font-weight:600">${r.pnl_pct==null?'-':pct(r.pnl_pct)}</td>
       <td class="r" style="font-size:12px;color:#94a3b8">${String(r.entry_date||'').slice(0,10)}</td></tr>`;
    }).join(''):'<tr><td colspan="10" style="color:#9ca3af;text-align:center">보유 포지션 없음</td></tr>');
  }
  if(kis&&!kis.error){
    fillBal('kis-bal', kis.snapshot);
    fillStopMonitor('kis-stop-rows','kis-stop-ts', kis.stop_monitor);
    fillOrders('kis-orders','kis-ord-cnt', kis.trades, kis.trade_total);
    fillSlots('kis-slots', kis.slot_status||[]);
    fillStratPerf('kis-stratperf', kis.strategy_perf);
    const pos=kis.positions||[];
    setHtml('kis-pos', pos.length?pos.map(r=>{
      const ev=(r.evlt_amt!=null&&r.evlt_amt!=='')?r.evlt_amt:(Number(r.qty)||0)*(Number(r.cur_price||r.current_price)||0);
      return `<tr><td style="font-weight:500">${r.code||''} ${r.name||''}</td><td style="color:#94a3b8;font-size:12px">${r.strategy||''}</td>
       <td class="r">${r.score_ic!=null?(r.score_ic>=5.7?'<b style="color:#10b981">'+r.score_ic+'</b>':r.score_ic):'-'}</td>
       <td class="r">${fmt(r.qty)}</td><td class="r">${fmt(r.avg_price)}</td>
       <td class="r">${fmt(r.cur_price||r.current_price)}</td>
       <td class="r">${fmt(ev)}원</td>
       <td class="r ${clr(r.pnl)} pbt-tip" data-tip="${'비용 차감 손익|가격 차이 '+fmt(r.pnl_gross)+'원 − 매매비용 '+fmt(r.pnl_cost)+'원'+(r.broker_pnl!=null?'|증권사 화면 값: '+fmt(r.broker_pnl)+'원':'')+(r.avg_from_ledger?'|매입가는 원장 진입가로 대체':'')}" style="font-weight:600">${r.pnl==null?'-':fmt(r.pnl)+'원'}</td>
       <td class="r ${clr(r.pnl_pct)}" style="font-weight:600">${r.pnl_pct==null?'-':pct(r.pnl_pct)}</td>
       <td class="r" style="font-size:12px;color:#94a3b8">${String(r.entry_date||'').slice(0,10)}</td></tr>`;
    }).join(''):'<tr><td colspan="10" style="color:#9ca3af;text-align:center">보유 포지션 없음</td></tr>');
  }
}

// [§92] 정체 경고 → 어느 버튼인지: 상단 경고·이 탭 목록에 '[버튼]' 표시, 누르면 그 버튼으로 이동·강조(실행은 직접)
function _fixTxt(f){ return `데이터+로그 탭 [${f.button}] 버튼${f.note?'('+f.note+')':''}`; }
function _fixBtns(f){
  if(f.sig) return [...document.querySelectorAll('.runbtn[data-sig]')];
  const bs=[...document.querySelectorAll('.runbtn[data-fresh]')].filter(b=>(b.getAttribute('data-fresh')||'').split(',').includes(f.table));
  bs.sort((a,b)=>a.getAttribute('data-fresh').split(',').length-b.getAttribute('data-fresh').split(',').length);   // 가장 콕 집은 버튼
  return bs.slice(0,1);
}
function goFix(i){
  const h=((_lastData&&_lastData.health)||[])[i], f=h&&h.fix; if(!f) return;
  showTab('datalogs');
  const bs=_fixBtns(f); if(!bs.length) return;
  bs[0].scrollIntoView({behavior:'smooth',block:'center'});
  bs.forEach(b=>{ b.classList.add('fix-focus'); setTimeout(()=>b.classList.remove('fix-focus'),6000); });
}
function fillRunButtons(d){
  const fx=(d.health||[]).map((h,i)=>h.fix?`<div style="color:#fca5a5">⚠ ${h.msg} → <a href="#" class="fix-link" style="margin-left:0" onclick="goFix(${i});return false">[${h.fix.button}]</a> 버튼을 누르세요${h.fix.note?' <span style="color:#94a3b8">('+h.fix.note+')</span>':''}</div>`:'').join('');
  setHtml('fix-list', fx);
  const stale=new Set((d.freshness||[]).map(f=>f.table));
  const sigStale=(d.health||[]).some(h=>String(h.msg||'').indexOf('신호')>=0);
  document.querySelectorAll('.runbtn[data-fresh]').forEach(b=>{
    const tabs=(b.getAttribute('data-fresh')||'').split(',').filter(Boolean);
    b.classList.toggle('stale', tabs.some(t=>stale.has(t)));
  });
  document.querySelectorAll('.runbtn[data-sig]').forEach(b=>{
    b.classList.toggle('stale', sigStale);
  });
}

function fillCutMonitor(cm){
  if(!cm) return;
  if(cm.note||cm.error){
    setHtml('cm-meta','<span style="color:#f0883e">'+(cm.error||cm.note)+'</span>');
    return;
  }
  setHtml('cm-meta', `집계 ${cm.generated||'-'} · 신호일 ${cm.days||0}일 (${cm.span||'-'})`);

  const rules=cm.rules||[];
  // 현행을 기준으로 삼아 신규 규칙의 우열을 색으로 표시한다
  // [2026-10-30 §82] 계좌 재현 줄과 [신호 전체] 줄은 각자의 '현행'과 비교
  const _grp=r=>String(r.rule).startsWith('[신호 전체]');
  const _base=r=>rules.find(x=>String(x.rule).indexOf('현행')>=0&&_grp(x)===_grp(r));
  setHtml('cm-rules', rules.length? rules.map(r=>{
    const base=_base(r);
    const isBase=(base&&r.rule===base.rule);
    const d=(base&&r.avg!=null&&base.avg!=null&&!isBase)?(r.avg-base.avg):null;
    const dtxt=(d==null)?'':` <span class="${d>0?'pos':'neg'}" style="font-size:11px">(${d>0?'+':''}${d.toFixed(2)}%p)</span>`;
    return `<tr${isBase?' style="background:rgba(88,166,255,.07)"':''}>
      <td style="font-weight:600">${r.rule||''}${isBase?' <span style="color:#58a6ff;font-size:11px">기준</span>':''}</td>
      <td class="r">${fmt(r.n)}</td><td class="r">${fmt(r.done)}</td>
      <td class="r" style="color:#8b949e">${fmt(r.open)}</td>
      <td class="r ${clr(r.avg)}" style="font-weight:700">${r.avg!=null?pct(r.avg):'-'}${dtxt}</td>
      <td class="r ${clr(r.med)}">${r.med!=null?pct(r.med):'-'}</td>
      <td class="r ${clr(r.cum)}" style="font-weight:600">${r.cum!=null?pct(r.cum):'-'}</td>
      <td class="r neg">${r.worst!=null?pct(r.worst):'-'}</td>
      <td class="r">${fmt(r.kiwoom)}</td><td class="r">${fmt(r.kis)}</td>
      <td class="r">${fmt(r.strats)}</td></tr>`;
  }).join('') : '<tr><td colspan="11" style="color:#8b949e;text-align:center">집계 없음</td></tr>');

  const bs=cm.by_strategy||[];
  if(bs.length){
    const byRule={};
    bs.forEach(x=>{ (byRule[x.rule]=byRule[x.rule]||[]).push(x); });
    setHtml('cm-bystrat', Object.keys(byRule).map(k=>{
      const items=byRule[k].sort((a,b)=>b.n-a.n).map(x=>
        `<span style="display:inline-block;margin:2px 10px 2px 0">${x.strategy}
          <b class="${clr(x.avg)}">${pct(x.avg)}</b>
          <span style="color:#8b949e;font-size:11px">(${x.n}건)</span></span>`).join('');
      return `<div style="margin-bottom:8px"><span style="color:#c9d1d9;font-weight:600">${k}</span><br>${items}</div>`;
    }).join(''));
  }

  const dl=cm.daily||[];
  if(dl.length){
    const keys=rules.map(r=>r.rule);
    setHtml('cm-daily',
      '<table style="margin-top:4px"><thead><tr><th class="r">신호일</th>'+
      keys.map(k=>'<th class="r">'+k+'</th>').join('')+'</tr></thead><tbody>'+
      dl.slice().reverse().map(r=>'<tr><td class="r">'+r.date+'</td>'+
        keys.map(k=>'<td class="r">'+(r[k]||0)+'</td>').join('')+'</tr>').join('')+
      '</tbody></table>');
  }

  const rows=cm.rows||[];
  setHtml('cm-rows', rows.length? rows.map(r=>`<tr>
      <td style="font-size:12px">${r.rule||''}</td>
      <td class="r" style="font-size:12px">${r.signal_date||''}</td>
      <td class="r" style="font-size:12px">${r.entry_date||''}</td>
      <td style="font-size:12px;color:#94a3b8">${r.acct||''}</td>
      <td style="font-size:12px;color:#94a3b8">${r.strategy||''}</td>
      <td style="font-weight:500">${r.code||''} ${r.name||''}</td>
      <td class="r">${r.score!=null?r.score:'-'}</td>
      <td class="r">${fmt(r.entry_price)}</td>
      <td class="r" style="font-size:12px">${r.exit_date||''}</td>
      <td class="r ${clr(r.net_pct)}" style="font-weight:600">${r.net_pct!=null?pct(r.net_pct):'-'}</td>
      <td style="font-size:12px;color:${String(r.why)==='보유중'?'#8b949e':'#c9d1d9'}">${r.why||''}</td>
    </tr>`).join('') : '<tr><td colspan="11" style="color:#8b949e;text-align:center">내역 없음</td></tr>');
}

function fillStrength(st){
  if(!st){ return; }
  const s=st.summary||{};
  setHtml('st-summary', st.total ? `
    <div class="stat"><div class="v">${fmt(s.total)}</div><div class="l">총 기록 신호</div></div>
    <div class="stat"><div class="v" style="color:#38bdf8">${safe(s.avg_score_ic,'-')}</div><div class="l">평균 강도(IC)</div></div>
    <div class="stat"><div class="v">${safe(s.scored_pct,'0')}%</div><div class="l">채점 성공률</div></div>
    <div class="stat"><div class="v">${s.strategies||0}</div><div class="l">전략 수</div></div>
    <div class="stat"><div class="v">${s.accounts||0}</div><div class="l">계좌 수</div></div>
    <div class="stat"><div class="v" style="font-size:16px">${s.last_date||'-'}</div><div class="l">최근 기록일</div></div>
  ` : '<div style="color:#9ca3af;font-size:13px">강도 기록 없음 &mdash; 다음 신호생성(18:30) 때 첫 데이터가 누적됩니다.</div>');
  const bs=st.by_strategy||[];
  setHtml('st-bystrat', bs.length?bs.map(r=>
    `<tr>${_sdCell('st-bystrat', r.strategy||'', r.strategy||'', '', _sdEsc(r.strategy||''), 'font-weight:500')}<td class="r">${fmt(r.n)}</td>
     <td class="r" style="font-weight:600;color:#e2e8f0">${safe(r.avg_ic,'-')}</td><td class="r">${safe(r.avg_tv,'-')}</td></tr>`
  ).join(''):'<tr><td colspan="4" style="color:#9ca3af;text-align:center">데이터 없음</td></tr>');
  _sdRestore('st-bystrat');   // [2026-12-08] 전략 클릭 → 모든 매매처의 매매내역

  const vt=st.virtual;
  setHtml('st-virtual', (vt&&vt.buckets&&vt.buckets.length)?
    vt.buckets.map(b=>`
      <div class="stat" style="min-width:160px">
        <div class="v ${clr(b.avg_net)}">${pct(b.avg_net)}</div>
        <div class="l" style="margin-top:8px">강도 ${b.label}<br><span style="color:#64748b;font-size:11px;text-transform:none">${fmt(b.n)}건 평균 · 승률 ${b.win}%</span></div>
      </div>`).join('')
    +`<div class="stat"><div class="v" style="font-size:16px">${fmt(vt.done_total)}건</div><div class="l">완료 매매(조인 표본)</div></div>`
    :'<div style="color:#9ca3af;font-size:13px">아직 실현 표본 없음 — 신호가 보유기간을 마치고 paper_audit(일 09:00)이 돌면 누적됩니다.</div>');
  
  const va=st.virtual_ai;
  setHtml('st-virtual-ai', (va&&va.buckets&&va.buckets.length)?
    va.buckets.map(b=>`
      <div class="stat" style="min-width:180px">
        <div class="v ${clr(b.avg_net)}">${pct(b.avg_net)}</div>
        <div class="l" style="margin-top:8px">${va.metric==='score_ai'?'개선 AI 점수':'옛 AI 확률'} ${b.label}<br><span style="color:#64748b;font-size:11px;text-transform:none">${fmt(b.n)}건 · 승률 ${b.win}%</span></div>
      </div>`).join('')
    +`<div class="stat"><div class="v" style="font-size:16px">${fmt(va.done_total)}건</div><div class="l">완료 매매(조인 표본)</div></div>`
    :`<div style="color:#9ca3af;font-size:13px;line-height:1.6">${va?`${va.metric==='score_ai'?'개선 AI 점수':'옛 AI 확률'} 기록 ${fmt(va.logged_total)}건 누적 중 — 완료 매매 ${fmt(va.done_total)}건(9건 이상부터 분위 표시).<br>개선 AI 점수 기록 ${fmt(va.new_logged||0)}건 — 11-02 신호부터 쌓임(완료 9건부터 이 칸이 개선 AI 기준으로 바뀜).`:'AI 기록 없음'}</div>`);
  
  window._stRows = st.rows||[];
  renderStRows();
}

function fillAiPaper(ap){
  const el=document.getElementById('ap-stats'); if(!el) return;
  if(!ap||!ap.portfolios){ el.innerHTML='<div style="color:#9ca3af;font-size:13px">첫 실행 대기 — 18:31 신호 생성 후 생성됩니다 (수동: 제어판 없이 python ai_paper_trader.py)</div>'; return; }
  const ts=document.getElementById('ap-ts'); if(ts) ts.textContent='('+(ap.updated||'')+' 갱신)';
  const P=ap.portfolios;
  el.innerHTML=['ai','strength'].map(k=>{
    const p=P[k]; if(!p) return '';
    const nm=k==='ai'?'🤖 AI(11-02부터 개선 AI 점수 순 · 그 전은 옛 AI 확률 순)':'💪 강도(설정 기준 — 라이브 룰 쌍둥이)';
    return `<div class="stat" style="min-width:260px">
      <div class="v ${clr(p.ret_pct)}" style="display:flex;align-items:baseline;gap:8px">${fmt(p.equity)}원 <span style="font-size:14px;font-weight:600">(${pct(p.ret_pct)})</span></div>
      <div class="l" style="margin-top:8px">${nm}<br><span style="color:#64748b;font-size:11px;text-transform:none">보유 ${p.n_pos}${((ap.config||{}).slots||{})[k]?'/'+ap.config.slots[k]+'칸':''} · 완료 ${p.n_trades}건${p.win_pct!=null?' · 승률 '+p.win_pct+'%':''}${p.avg_net!=null?' · 평균 '+pct(p.avg_net):''}</span></div>
    </div>`;
  }).join('');
  const rows=[];
  ['ai','strength'].forEach(k=>{
    (P[k]&&P[k].positions||[]).slice(0,60).forEach(r=>rows.push({k,...r}));   // [§139] 칸이 10개보다 많을 수 있음
  });
  setHtml('ap-pos', rows.length?rows.map(r=>`<tr>
    <td style="font-weight:600;color:${r.k==='ai'?'#a78bfa':'#f87171'}">${r.k==='ai'?'🤖 AI':'💪 강도'}</td>
    <td style="font-weight:500">${r.code||''} ${r.name||''}</td>
    <td style="color:#94a3b8;font-size:12px">${r.strategy||''}</td>
    <td class="r" style="font-size:12px;color:#cbd5e1">${r.entry_date||''}</td>
    <td class="r" style="font-weight:600">${r.score!=null?r.score:''}</td>
    <td class="r ${clr(r.pnl_pct)}" style="font-weight:600">${pct(r.pnl_pct)}</td></tr>`).join('')
    :'<tr><td colspan="6" style="color:#9ca3af;text-align:center">보유 없음</td></tr>');

  const bsHtml=['ai','strength'].map(k=>{
    const p=P[k]; const bs=(p&&p.by_strategy)||[];
    if(!bs.length) return '';
    const label=k==='ai'?'🤖 AI':'💪 강도';
    // [2026-10-09 §44] 중앙값·최대기여일·그날 제외 평균 — 평균이 하루 이벤트에 좌우되는지 보이게.
    // 하루가 손익(절대값)의 50% 이상이고 2건 이상이면 ⚠. 구버전 JSON(필드 없음)은 '-' 표시.
    // [§150] 금액과 무관한 % 기준 — 누적(합계 = 매매마다 같은 돈을 넣었다고 본 값) 높은 순. 옛 결과(sum_net 없음)는 평균×건수
    const sumOf=s=>s.sum_net!=null?s.sum_net:(s.avg_net!=null?Math.round(s.avg_net*s.n*100)/100:null);
    const bs2=bs.slice().sort((a,b)=>(sumOf(b)??-1e9)-(sumOf(a)??-1e9));
    const allN=bs.reduce((a,s)=>a+(s.n||0),0), allSum=Math.round(bs.reduce((a,s)=>a+(sumOf(s)||0),0)*100)/100;
    const allWin=allN?Math.round(bs.reduce((a,s)=>a+(s.win_pct||0)*(s.n||0)/100,0)/allN*1000)/10:null;
    const tr=bs2.map(s=>{
      const conc=s.top_day_share!=null&&s.top_day_share>=50&&s.n>=2;
      const td=s.top_day?`${s.top_day.slice(4,6)}/${s.top_day.slice(6,8)}`:'';
      const topCell=s.top_day?`<span style="${conc?'color:#fbbf24;font-weight:700':'color:#94a3b8'}">${conc?'⚠ ':''}${td} · ${s.top_day_n}건 · ${s.top_day_share}%</span>`:'-';
      return `<tr>
      ${_sdCell('ap-bystrat', k+'|'+(s.strategy||''), s.strategy||'', k, _sdEsc(s.strategy||''), 'color:#cbd5e1;font-weight:500')}
      <td class="r">${s.n}</td>
      <td class="r" style="font-weight:600">${s.win_pct!=null?s.win_pct+'%':'-'}</td>
      <td class="r ${clr(sumOf(s))}" style="font-weight:700">${pct(sumOf(s))}</td>
      <td class="r ${clr(s.avg_net)}" style="font-weight:600">${pct(s.avg_net)}</td>
      <td class="r ${s.med_net!=null?clr(s.med_net):''}">${s.med_net!=null?pct(s.med_net):'-'}</td>
      <td class="r" style="font-size:12px">${topCell}</td>
      <td class="r ${s.avg_ex_top!=null?clr(s.avg_ex_top):''}">${s.avg_ex_top!=null?pct(s.avg_ex_top):'-'}</td>
      <td class="r" style="color:#64748b;font-size:12px">${fmt(s.pnl)}원</td></tr>`;}).join('');
    return `<div style="margin-bottom:16px;background:#1f2937;padding:16px;border-radius:10px;border:1px solid #374151">
      <div style="font-size:13px;font-weight:700;margin-bottom:12px;color:${k==='ai'?'#a78bfa':'#f87171'}">${label}
        <span style="font-weight:400;color:#cbd5e1;font-size:12px;margin-left:8px">끝난 매매 ${allN}건 · 누적수익률(합계) <b class="${clr(allSum)}">${pct(allSum)}</b>${allWin!=null?' · 승률 '+allWin+'%':''}</span></div>
      <table><thead><tr><th>전략</th><th class="r">완료</th><th class="r">승률</th><th class="r" title="금액과 무관하게 매매마다 같은 돈을 넣었다고 보고 손익률(%)을 더한 값(§150)">누적(합계)</th><th class="r">평균%</th><th class="r">중앙값%</th><th class="r" title="손익(절대값) 기여가 가장 큰 진입일 · 그날 건수 · 전체 손익 중 비중">최대기여일</th><th class="r">그날 제외 평균%</th><th class="r" title="참고용 — 성과 판단은 % 기준으로(§150)">실현손익(참고)</th></tr></thead>
      <tbody>${tr}</tbody></table>
      <div style="font-size:11px;color:#64748b;margin-top:8px">⚠ = 하루 진입분이 손익의 절반 이상 — 평균보다 중앙값·그날 제외 평균을 보세요 (§44)</div></div>`;
  }).join('');
  setHtml('ap-bystrat', bsHtml||'완료 거래 없음');
  _sdRestore('ap-bystrat');

  // [§95] 5분마다 다시 그려도 펼친 상태·정렬을 유지(정렬은 _tblReapply)
  const _apOpen=new Set(Array.from(document.querySelectorAll('#ap-trades details[open]')).map(x=>x.dataset.k));
  const trHtml=['ai','strength'].map(k=>{
    const p=P[k]; const tds=(p&&p.trades)||[];
    const label=k==='ai'?'🤖 AI':'💪 강도';
    if(!tds.length) return `<details style="margin-bottom:8px;background:#1f2937;padding:12px 16px;border-radius:8px"><summary style="cursor:pointer;color:#94a3b8">${label} — 완료 0건</summary></details>`;
    const body=tds.map(t=>`<tr>
      <td style="font-weight:500" data-v="${_lcEsc(t.name||t.code||'')}">${t.code||''} ${t.name||''}</td>
      <td style="color:#94a3b8;font-size:12px">${t.strategy||''}</td>
      <td class="r" style="font-size:12px;color:#cbd5e1">${t.entry_date||''}</td>
      <td class="r" style="font-size:12px;color:#cbd5e1">${t.exit_date||''}</td>
      <td class="r" style="font-weight:600">${t.score!=null?t.score:''}</td>
      <td class="r ${clr(t.net_pct)}" style="font-weight:600">${pct(t.net_pct)}</td>
      <td class="r ${clr(t.pnl)}" style="font-weight:600">${fmt(t.pnl)}원</td></tr>`).join('');
    return `<details data-k="${k}" ${_apOpen.has(k)?'open':''} style="margin-bottom:8px;background:#1f2937;padding:12px 16px;border-radius:8px"><summary style="cursor:pointer;color:#e2e8f0;font-weight:600">${label} — 완료 ${tds.length}건 <span style="font-weight:normal;color:#64748b;font-size:12px">(클릭)</span></summary>
      <table class="tbl-click" style="margin-top:12px"><thead><tr><th>종목</th><th>전략</th><th class="r">진입</th><th class="r">청산</th><th class="r">점수</th><th class="r">순수익%</th><th class="r">손익</th></tr></thead>
      <tbody id="ap-trades-${k}">${body}</tbody></table></details>`;
  }).join('');
  setHtml('ap-trades', trHtml||'완료 거래 없음');
  _tblReapply(['ap-trades-ai','ap-trades-strength']);
}

// [§180] 공시매매 탭 — 공시 가상매매(portfolios.disc)를 강도 가상매매(portfolios.strength)와 나란히
function fillDiscPaper(ap){
  const el=document.getElementById('dp-stats'); if(!el) return;
  const P=(ap&&ap.portfolios)||{}, D=P.disc, S=P.strength;
  if(!D){ el.innerHTML='<div style="color:#9ca3af;font-size:13px">첫 계산 대기 — 18:31 가상매매 재계산(또는 데이터+로그 탭 [가상매매 신호·재계산]) 뒤에 생깁니다</div>'; return; }
  const ts=document.getElementById('dp-ts'); if(ts) ts.textContent='('+(ap.updated||'')+' 갱신)';
  const card=(p,nm,c)=>p?`<div class="stat" style="min-width:250px">
      <div class="v ${clr(p.ret_pct)}" style="display:flex;align-items:baseline;gap:8px">${fmt(p.equity)}원 <span style="font-size:14px;font-weight:600">(${pct(p.ret_pct)})</span></div>
      <div class="l" style="margin-top:8px"><span style="color:${c}">${nm}</span><br><span style="color:#64748b;font-size:11px;text-transform:none">보유 ${p.n_pos} · 완료 ${p.n_trades}건${p.win_pct!=null?' · 승률 '+p.win_pct+'%':''}${p.avg_net!=null?' · 평균 '+pct(p.avg_net):''}</span></div></div>`:'';
  const dc=D.disc_counts||{}, dr=ap.disc_rules||{};
  const diff=(S&&D.ret_pct!=null&&S.ret_pct!=null)?Math.round((D.ret_pct-S.ret_pct)*100)/100:null;
  el.innerHTML=card(D,'📢 공시(강도 + 공시 규칙)','#fbbf24')+card(S,'💪 강도(비교 — 같은 설정)','#f87171')
    +`<div class="stat" style="min-width:160px"><div class="v ${clr(diff)}">${diff!=null?pct(diff):'-'}</div><div class="l" style="margin-top:8px">공시 − 강도(수익률 차)</div></div>`
    +`<div class="stat" style="min-width:230px"><div class="v" style="font-size:15px">안 삼 ${fmt(dc['안 삼']||0)} · 먼저 삼 ${fmt(dc['먼저 삼']||0)}<br>공시 매도 ${fmt(dc['공시 매도']||0)} · 보유 연장 ${fmt(dc['보유 연장']||0)}</div><div class="l" style="margin-top:8px">공시 규칙이 움직인 횟수${dr.n_events!=null?' · 읽은 공시 '+fmt(dr.n_events)+'건':''}</div></div>`;
  const ds=v=>v>0?'<span class="pos" style="font-weight:700">+1</span>':v<0?'<span class="neg" style="font-weight:700">−1</span>':'<span style="color:#64748b">0</span>';
  const md=v=>v?String(v).slice(4,6)+'/'+String(v).slice(6,8):'';
  const pos=(D.positions||[]);
  setHtml('dp-pos', pos.length?pos.map(r=>`<tr><td style="font-weight:500">${r.code||''} ${r.name||''}</td><td style="color:#94a3b8;font-size:12px">${r.strategy||''}</td>
    <td class="r" style="font-size:12px;color:#cbd5e1">${r.entry_date||''}</td><td class="r" style="font-weight:600">${r.score!=null?r.score:''}</td>
    <td class="r" data-v="${r.disc||0}">${ds(r.disc||0)}</td><td class="r" style="font-size:12px;color:#fbbf24">${r.ext?'자사주 '+md(r.ext)+' → +10일':''}</td>
    <td class="r ${clr(r.pnl_pct)}" style="font-weight:600">${pct(r.pnl_pct)}</td></tr>`).join('')
    :'<tr><td colspan="7" style="color:#9ca3af;text-align:center">보유 없음</td></tr>');
  const sumOf=s=>s.sum_net!=null?s.sum_net:(s.avg_net!=null?Math.round(s.avg_net*s.n*100)/100:null);
  const sb={}; ((S&&S.by_strategy)||[]).forEach(x=>sb[x.strategy]=x);
  const bs=(D.by_strategy||[]).slice().sort((a,b)=>(sumOf(b)??-1e9)-(sumOf(a)??-1e9));
  setHtml('dp-bystrat', bs.length?`<table><thead><tr><th>전략</th><th class="r">완료</th><th class="r">승률</th><th class="r">누적(합계)</th><th class="r">평균%</th><th class="r">중앙값%</th><th class="r" title="같은 설정의 강도 가상매매">강도 완료</th><th class="r">강도 누적</th><th class="r">강도 평균%</th></tr></thead><tbody id="dp-bystrat-rows">${bs.map(s=>{const t=sb[s.strategy]||{};return `<tr>
      ${_sdCell('dp-bystrat','disc|'+(s.strategy||''), s.strategy||'', 'disc', _sdEsc(s.strategy||''), 'color:#cbd5e1;font-weight:500')}
      <td class="r">${s.n}</td><td class="r">${s.win_pct!=null?s.win_pct+'%':'-'}</td><td class="r ${clr(sumOf(s))}" style="font-weight:700">${pct(sumOf(s))}</td>
      <td class="r ${clr(s.avg_net)}">${pct(s.avg_net)}</td><td class="r ${s.med_net!=null?clr(s.med_net):''}">${s.med_net!=null?pct(s.med_net):'-'}</td>
      <td class="r" style="color:#94a3b8">${t.n!=null?t.n:'-'}</td><td class="r ${t.n!=null?clr(sumOf(t)):''}">${t.n!=null?pct(sumOf(t)):'-'}</td><td class="r ${t.avg_net!=null?clr(t.avg_net):''}">${t.avg_net!=null?pct(t.avg_net):'-'}</td></tr>`;}).join('')}</tbody></table>`:'완료 거래 없음');
  _sdRestore('dp-bystrat');
  const L=D.disc_log||[];
  const ac=a=>String(a).startsWith('안 삼')||String(a).startsWith('공시 매도')?'#f87171':'#34d399';
  setHtml('dp-log', L.length?`<table><thead><tr><th class="r">날짜</th><th>한 일</th><th>종목</th><th>전략</th><th>공시</th><th class="r">공시일</th></tr></thead><tbody id="dp-log-rows">${L.map(x=>`<tr>
      <td class="r" style="font-size:12px">${x.date||''}</td><td style="color:${ac(x.action)};font-weight:600">${_sdEsc(x.action||'')}</td>
      <td>${x.code||''} ${_sdEsc(x.name||'')}</td><td style="color:#94a3b8;font-size:12px">${_sdEsc(x.strategy||'')}</td>
      <td style="font-size:12px">${_sdEsc(x.cats||'')}</td><td class="r" style="font-size:12px">${x.disc_date||''}</td></tr>`).join('')}</tbody></table>`:'아직 없음');
  const _dpOpen=!!document.querySelector('#dp-trades details[open]');
  const tds=D.trades||[];
  setHtml('dp-trades', tds.length?`<details ${_dpOpen?'open':''} style="margin-bottom:8px;background:#1f2937;padding:12px 16px;border-radius:8px"><summary style="cursor:pointer;color:#e2e8f0;font-weight:600">📢 공시 — 완료 ${tds.length}건 <span style="font-weight:normal;color:#64748b;font-size:12px">(클릭)</span></summary>
    <table class="tbl-click" style="margin-top:12px"><thead><tr><th>종목</th><th>전략</th><th class="r">진입</th><th class="r">청산</th><th class="r">강도 점수</th><th class="r">공시 점수</th><th>사유</th><th class="r">순수익%</th><th class="r">손익</th></tr></thead>
    <tbody id="dp-trades-rows">${tds.map(t=>`<tr><td style="font-weight:500" data-v="${_lcEsc(t.name||t.code||'')}">${t.code||''} ${t.name||''}</td><td style="color:#94a3b8;font-size:12px">${t.strategy||''}</td>
      <td class="r" style="font-size:12px;color:#cbd5e1">${t.entry_date||''}</td><td class="r" style="font-size:12px;color:#cbd5e1">${t.exit_date||''}</td>
      <td class="r" style="font-weight:600">${t.score!=null?t.score:''}</td><td class="r" data-v="${t.disc||0}">${ds(t.disc||0)}</td>
      <td style="font-size:12px;color:${String(t.reason||'').startsWith('공시')?'#f87171':String(t.reason||'').includes('연장')?'#fbbf24':'#94a3b8'}">${_sdEsc(t.reason||'')}</td>
      <td class="r ${clr(t.net_pct)}" style="font-weight:600">${pct(t.net_pct)}</td><td class="r ${clr(t.pnl)}" style="font-weight:600">${fmt(t.pnl)}원</td></tr>`).join('')}</tbody></table></details>`:'완료 거래 없음');
  _tblReapply(['dp-trades-rows','dp-log-rows','dp-bystrat-rows']);
}

// [§95] 정렬은 범용 '한 번 클릭' 정렬(SORTABLE_TBODIES 'st-rows')이 맡는다 — 종전 sortSt(첫 클릭 내림차순)와 이중이던 것을 통일
function renderStRows(){
  const rows=(window._stRows||[]).slice();
  setHtml('st-rows', rows.length?rows.map(r=>{
    const msv=String(r.market_strong);
    const ms=(msv==='True'||msv==='true')?'<span style="color:#10b981;background:rgba(16,185,129,0.1);padding:2px 6px;border-radius:4px;font-weight:600">강세</span>'
            :(msv==='False'||msv==='false')?'<span style="color:#94a3b8;background:rgba(148,163,184,0.1);padding:2px 6px;border-radius:4px">약세</span>':'';
    const ic=Number(r.score_ic);
    const icCls=(!isNaN(ic)&&ic>=6)?'pos':'';
    return `<tr>
      <td class="r" style="font-size:12px;color:#cbd5e1">${String(r.signal_date||'')}</td>
      <td style="font-size:12px;color:#cbd5e1">${r.account||''}</td>
      <td style="color:#94a3b8;font-size:12px">${r.strategy||''}</td>
      <td style="font-weight:500">${r.code||''} ${r.name||''}</td>
      <td class="r">${fmt(r.entry_close)}</td>
      <td class="r ${icCls}" style="font-weight:700;font-size:14px">${safe(r.score_ic,'-')}</td>
      <td class="r" style="font-weight:600" data-v="${(r.score_ai!=null&&r.score_ai!=='')?r.score_ai:''}" title="${(r.score_ai!=null&&r.score_ai!=='')?'개선 AI 점수(0~10, 5=그 전략 보통)':'옛 AI 확률(학습 중단된 대박 확률 모델)'}">${(r.score_ai!=null&&r.score_ai!=='')?Number(r.score_ai).toFixed(1):((r.ai_prob!=null&&r.ai_prob!=='')?'<span style="color:#64748b">'+(Number(r.ai_prob)*100).toFixed(1)+'%</span>':'-')}</td>
      <td class="r">${safe(r.score_tv,'-')}</td>
      <td class="r">${safe(r.slot_rank,'-')}</td>
      <td>${ms}</td></tr>`;
  }).join(''):'<tr><td colspan="10" style="color:#9ca3af;text-align:center">강도 기록 없음</td></tr>');
}

function fillBacktest(bt, sc){
  if(!bt){setHtml('bt-stats','<div class="err-box">백테스트 데이터 없음</div>');return;}
  if(bt.error){setHtml('bt-stats',`<div class="err-box">${bt.error}</div>`);return;}
  setTxt('bt-src', bt.source||'');
  const s=bt.stats;
  if(s&&s.total){
    setHtml('bt-stats',`
      <div class="stat"><div class="v">${fmt(s.total)}</div><div class="l">거래</div></div>
      <div class="stat"><div class="v">${safe(s.win_rate)} %</div><div class="l">승률</div></div>
      <div class="stat"><div class="v ${clr(s.avg_return)}">${pct(s.avg_return)}</div><div class="l">평균%</div></div>
      <div class="stat"><div class="v neg">${safe(s.mdd)} %</div><div class="l">MDD</div></div>
      <div class="stat"><div class="v">${safe(s.sharpe)}</div><div class="l">샤프</div></div>`);
  } else {
    setHtml('bt-stats','<div style="color:#9ca3af;font-size:13px">통계 없음 (net_pct 컬럼 필요)</div>');
  }
  const trades=bt.trades||[];
  setHtml('bt-rows', trades.length?trades.slice(0,500).map(r=>{
    if(r.mode!==undefined){
      const da=Number(r.delta_avg||0);
      return `<tr>
        <td style="font-weight:500">${r.strategy||r.stock_code||''}</td>
        <td style="font-size:11px;color:#94a3b8">${r.mode||''}</td>
        <td class="r" style="font-size:12px;color:#cbd5e1">${String(r.entry_date||'').slice(0,10)}</td>
        <td class="r" style="font-size:12px;color:#cbd5e1">${String(r.exit_date||'').slice(0,10)}</td>
        <td class="r ${clr(r.net_pct)}" style="font-weight:600">${pct(r.net_pct)}</td>
        <td class="r ${clr(r.gross_pct)}" style="font-weight:600">${pct(r.gross_pct)}</td></tr>`;
    }
    return `<tr>
      <td style="font-weight:500">${r.stock_code||r.code||''}</td>
      <td style="font-size:12px;color:#94a3b8">${r.strategy||''}</td>
      <td class="r" style="font-size:12px;color:#cbd5e1">${String(r.entry_date||r.entry_time||'').slice(0,10)}</td>
      <td class="r" style="font-size:12px;color:#cbd5e1">${String(r.exit_date||'').slice(0,10)}</td>
      <td class="r ${clr(r.net_pct)}" style="font-weight:600">${pct(r.net_pct)}</td>
      <td class="r ${clr(r.gross_pct)}" style="font-weight:600">${pct(r.gross_pct)}</td></tr>`;
  }).join(''):'<tr><td colspan="6" style="color:#9ca3af;text-align:center">거래 내역 없음</td></tr>');
  const scRows=((sc&&sc.rows)||[]).slice(0,200);
  setHtml('sc-rows', scRows.length?scRows.map(r=>{
    const da=Number(r.delta_avg||0);
    return `<tr>
      <td style="font-weight:500">${r.strategy||''}</td>
      <td style="font-size:11px;color:#94a3b8">${r.mode||''}</td>
      <td class="r">${r.n||r.trades||''}</td>
      <td class="r" style="font-weight:600">${Number(r.win_pct||0).toFixed(1)}%</td>
      <td class="r ${clr(r.avg_net)}" style="font-weight:600">${Number(r.avg_net||0).toFixed(2)}%</td>
      <td class="r">${Number(r.profit_factor||0).toFixed(2)}</td>
      <td class="r">${Number(r.sharpe||0).toFixed(2)}</td>
      <td class="r">${Number(r.avg_hold||0).toFixed(1)}d</td>
      <td class="r ${clr(da)}" style="font-weight:700">${da>=0?'+':''}${da.toFixed(2)}%p</td></tr>`;
  }).join(''):'<tr><td colspan="9" style="color:#9ca3af;text-align:center">strategy_engine.py 먼저 실행하세요</td></tr>');
}

// ── [2026-10-18] 기간 백테스트 테스트기 ─────────────────────────────────────────
let _pbtMeta=null, _pbtTimer=null, _pbtLastRes=null;
let _pbtHistAsc=false;      // [§95] 지난 계산 기록: false=최신순(기본) / true=오래된순
// ── 지표 설명(마우스를 올리면 뜸) — '|' 는 줄바꿈 (2026-10-18) ──
const _PBT_TIPS={
  strategy:'전략 이름을 누르면 어떤 조건으로 사고파는지 쉬운 말로 설명이 뜹니다|★ = 지금 모의매매에서 쓰는 전략|이름 옆 ℹ 참고 · ⚠ 경고(데이터·표본 부족) · ⛔ 오류 — 마우스를 올리면 이유와 결과를 읽는 법이 뜸',
  n:'기간 안에 신호가 난 매매 건수(칸이 다 차서 실제로 못 산 신호도 포함)|(미완료 N) = 종료일 뒤에 팔리는 매매',
  win:'끝난 매매 중 이익으로 끝난 비율|높아도 손실 한 번이 크면 전체는 마이너스일 수 있음',
  avg:'신호 전부를 샀다고 칠 때 한 건 평균 수익률(비용 포함)|칸 제약 없이 본 ’신호 자체의 실력’',
  slot:'칸(기본 3종목, 같은 날 점수 높은 순)에 실제로 담긴 매매만의 평균 수익률|자본곡선은 이 값을 따른다 — 신호 평균과 차이가 크면 ’고르는 순서’가 결과를 좌우한 것',
  tot:'기간 처음 대비 끝의 자산 증감률|예: 1,000만 원 → 1,300만 원이면 +30%',
  cagr:'CAGR = 연평균 수익률|기간 전체 수익을 ’매년 같은 비율로 불었다면 한 해 몇 %?’로 바꾼 값|예: 3년에 +33% → 연 약 +10%|기간 길이가 달라도 서로 비교할 수 있어 표를 이 값 순으로 정렬|은행 이자(연 3% 안팎)보다 낮으면 굳이 위험을 질 이유가 약함',
  mdd:'MDD = 최대 낙폭|기간 중 가장 높았던 잔고에서 가장 많이 떨어졌던 비율|예: 1,000만 원까지 갔다가 600만 원까지 떨어졌으면 −40%|’최악일 때 얼마나 아팠나’ — 0에 가까울수록 좋음|−50%면 원금 회복에 +100%가 필요',
  sharpe:'샤프 = 수익의 ’질’(흔들림 대비 수익)|하루하루 수익의 평균 ÷ 하루하루 흔들림(표준편차)을 1년 기준으로 환산(무위험수익 0 가정)|같은 수익이면 덜 출렁인 쪽이 높다|0 이하: 위험만 지고 못 벌었음 · 0.5 전후: 보통 · 1 이상: 좋음|운으로도 높게 나올 수 있어 아래 ’운 검정’과 함께 볼 것',
  vs:'이 전략 CAGR − 시장 CAGR(%p)|시장 = 일봉 유니버스(국내 전체) 전 종목을 똑같이 나눠 산 경우|+면 그냥 시장 전체를 산 것보다 나았다는 뜻',
  year:'그 해 1년 동안의 자산 증감률|해마다 부호가 바뀌면 특정 해의 운에 기댄 전략일 가능성'
};
function _pbtTipInit(){
  if(document.getElementById('pbt-tipbox')) return;
  const box=document.createElement('div'); box.id='pbt-tipbox';
  box.style.cssText='position:fixed;z-index:10001;display:none;max-width:340px;padding:8px 11px;background:#0b1220;border:1px solid #334155;border-radius:8px;color:#e2e8f0;font-size:12px;line-height:1.6;box-shadow:0 6px 18px rgba(0,0,0,.45);pointer-events:none';
  document.body.appendChild(box);
  document.addEventListener('mouseover',e=>{ const t=e.target.closest&&e.target.closest('.pbt-tip'); if(!t) return;
    const lines=String(t.getAttribute('data-tip')||'').split('|');
    box.innerHTML=lines.map((l,i)=>i===0?`<b>${_pbtEsc(l)}</b>`:`<div style="color:#cbd5e1">${_pbtEsc(l)}</div>`).join('');
    box.style.display='block'; const r=t.getBoundingClientRect();
    let x=Math.min(r.left, window.innerWidth-360), y=r.bottom+6; if(y+box.offsetHeight>window.innerHeight) y=r.top-box.offsetHeight-6;
    box.style.left=Math.max(6,x)+'px'; box.style.top=Math.max(6,y)+'px'; });
  document.addEventListener('mouseout',e=>{ const t=e.target.closest&&e.target.closest('.pbt-tip'); if(t) box.style.display='none'; });
}
// ── 전략 설명 팝업(전략 이름 / ⓘ 클릭) ──
function pbtExplain(name){
  const s=((_pbtMeta&&_pbtMeta.strategies)||[]).find(x=>x.name===name); if(!s) return;
  const d=s.desc||{}, li=a=>(a||[]).map(x=>`<li>${_pbtEsc(x)}</li>`).join('');
  const r=((_pbtLastRes&&_pbtLastRes.results)||[]).find(x=>x.strategy===name);
  const P=(_pbtLastRes&&_pbtLastRes.params)||{};
  const f=(v,k)=>v==null||isNaN(v)?'-':(v>0?'+':'')+Number(v).toFixed(k==null?1:k)+'%';
  const res=r&&r.cagr!=null?`<div style="margin-top:10px;padding:8px 10px;background:#0f172a;border-radius:6px;font-size:12px">
      <b>이번 백테스트</b> <span style="color:#64748b">${_pbtD(P.start)} ~ ${_pbtD(P.eff_end||P.end)}</span><br>
      매매 ${r.n_trades}건 · 승률 ${r.win==null?'-':r.win+'%'} · 신호 평균 ${f(r.avg_net,2)} · 슬롯 실매매 ${f(r.slot_avg,2)}<br>
      총수익 ${f(r.total_ret)} · <span class="pbt-tip" data-tip="${_pbtEsc(_PBT_TIPS.cagr)}">CAGR</span> <b>${f(r.cagr)}</b> ·
      <span class="pbt-tip" data-tip="${_pbtEsc(_PBT_TIPS.mdd)}">MDD</span> ${f(r.mdd)} ·
      <span class="pbt-tip" data-tip="${_pbtEsc(_PBT_TIPS.sharpe)}">샤프</span> ${r.sharpe==null?'-':Number(r.sharpe).toFixed(2)}<br>
      연도별: ${Object.entries(r.yearly||{}).map(([y,v])=>`${y} <span class="${clr(v)}">${f(v)}</span>`).join(' · ')}</div>`:'';
  let m=document.getElementById('pbt-modal');
  if(!m){ m=document.createElement('div'); m.id='pbt-modal';
    m.style.cssText='position:fixed;inset:0;z-index:9000;background:rgba(2,6,23,.65);display:flex;align-items:center;justify-content:center';
    m.addEventListener('click',e=>{ if(e.target===m) m.style.display='none'; });
    document.addEventListener('keydown',e=>{ if(e.key==='Escape'&&m) m.style.display='none'; });
    document.body.appendChild(m); }
  m.innerHTML=`<div style="width:min(620px,92vw);max-height:86vh;overflow:auto;background:#111827;border:1px solid #334155;border-radius:12px;padding:18px 20px;color:#e2e8f0;font-size:13px;line-height:1.7">
    <div style="display:flex;justify-content:space-between;align-items:start;gap:10px">
      <div><div style="font-size:16px;font-weight:700">${s.live?'<span style="color:#fbbf24">★ </span>':''}${_pbtEsc(d.title||name)}</div>
      <div style="color:#64748b;font-size:12px">${_pbtEsc(name)}${s.uses?' · 지금 사용 중: '+_pbtEsc(s.uses):''}</div></div>
      <button class="runbtn" onclick="document.getElementById('pbt-modal').style.display='none'">닫기 ✕</button></div>
    ${d.idea?`<div style="margin-top:10px;padding:8px 10px;background:rgba(37,99,235,.12);border-left:3px solid #2563eb;border-radius:4px">💡 ${_pbtEsc(d.idea)}</div>`:''}
    <div style="margin-top:10px"><b style="color:#10b981">살 때 — 아래를 모두 만족하는 날</b><ul style="margin:4px 0 0 18px">${li(d.buy)}</ul></div>
    <div style="margin-top:6px"><b style="color:#f87171">팔 때</b><ul style="margin:4px 0 0 18px">${li(d.sell)}</ul></div>
    <div style="margin-top:6px"><b style="color:#93c5fd">필요한 데이터</b> <span style="color:#cbd5e1">${_pbtEsc((d.data||[]).join(' · '))}</span>
      <span style="color:#64748b"> · 시작 전 과거 ${s.warmup}거래일 필요</span></div>
    ${(d.caution||[]).length?`<div style="margin-top:8px;padding:8px 10px;background:rgba(251,191,36,.08);border:1px solid #78350f;border-radius:6px;color:#fcd34d"><b>주의</b><ul style="margin:4px 0 0 18px">${li(d.caution)}</ul></div>`:''}
    ${res}
    <div style="margin-top:10px;color:#64748b;font-size:11px"><b>백테스트 공통 규칙</b> — ${_pbtEsc((_pbtMeta.common_rules||[]).join(' · '))}</div></div>`;
  m.style.display='flex';
}
const _pbtEsc=s=>String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const _pbtD=s=>s?`${s.slice(0,4)}-${s.slice(4,6)}-${s.slice(6,8)}`:'';
function _pbtCount(){ const n=document.querySelectorAll('#pbt-list input:checked').length; setTxt('pbt-count', `${n}개 선택`+(n>15?' · 많으면 수 분~수십 분':'')); }
// ── [2026-12-07] 6/30~ 계좌 재현(국내 전체) ─────────────────────────────────────────────
let _uni=null, _uniTimer=null;
const _uniEsc=v=>String(v==null?'':v).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const _uniN=(v,d=1)=>(v==null||v===''||isNaN(Number(v)))?'-':Number(v).toFixed(d);
const _uniC=v=>(v==null||isNaN(Number(v)))?'':(Number(v)>0?'color:#10b981':(Number(v)<0?'color:#ef4444':''));
const _uniD=d=>d?String(d).replace(/^(\\d{4})(\\d{2})(\\d{2})$/,'$1-$2-$3'):'';
const _UNI_TASK={universe_replay:'계좌 재현'};
// 통합 전에 만든 결과 파일엔 '코스닥만'·'국내 전체' 두 벌이 들어 있다 → 국내 전체(또는 구분 없는 새 결과)만
const _uniKeep=r=>!r||!r['유니버스']||r['유니버스']==='국내 전체';
function uniRun(task,label,btn){
  if(btn && !btn.dataset.armed){
    btn.dataset.armed='1'; btn.dataset.orig=btn.textContent;
    btn.textContent='한번 더 클릭=실행'; btn.style.background='#f59e0b'; btn.style.color='#0b0f19';
    setTimeout(()=>{ if(btn.dataset.armed){ delete btn.dataset.armed; btn.textContent=btn.dataset.orig; btn.style.background=''; btn.style.color=''; } },3000);
    return;
  }
  if(btn){ delete btn.dataset.armed; btn.textContent=btn.dataset.orig||btn.textContent; btn.style.background=''; btn.style.color=''; }
  const el=document.getElementById('uni-run-status');
  const mh=task==='universe_replay'?((document.getElementById('uni-maxhold')||{}).value||'').trim():'';
  fetch('/api/run/'+task+(mh?`?max_hold=${encodeURIComponent(mh)}`:''),{method:'POST',headers:{'X-Dashboard-Action':'1'}}).then(r=>r.json()).then(d=>{
    if(el) el.innerHTML=`<span style="${d.ok?'color:#10b981':'color:#ef4444'}">[${_uniEsc(label)}] ${_uniEsc(d.msg||(d.ok?'시작됨':'실패'))}</span>`;
    setTimeout(()=>uniLoad(true),1500);
  }).catch(e=>{ if(el) el.innerHTML=`<span style="color:#ef4444">[${_uniEsc(label)}] 오류: ${_uniEsc(e.message)}</span>`; });
}
async function uniLoad(force){
  try{ _uni=await fetch('/api/universe').then(r=>r.json()); }
  catch(e){ setHtml('uni-data',`<span style="color:#ef4444">불러오기 실패: ${_uniEsc(e.message)}</span>`); return; }
  if(_uni.error){ setHtml('uni-data',`<span style="color:#ef4444">${_uniEsc(_uni.error)}</span>`); return; }
  const q=_uni.daily||{}, U=_uni.unify;
  const ust=U&&!U.error?U.state:'';
  setHtml('uni-data',`일봉 ${_uniD(q.first)} ~ ${_uniD(q.last)} (${(q.n||0).toLocaleString()}일) · `+
    (ust==='retrained'?`<b style="color:#10b981">국내 전체(코스피+코스닥) — 합침 ${_uniEsc(U.merged_at||'')} · 재학습 ${_uniEsc(U.retrain_finished||'')}</b>`
     :ust==='merged'?`<b style="color:#f59e0b">국내 전체로 합침(${_uniEsc(U.merged_at||'')}) — 재학습 전: python unify_market.py retrain</b>`
     :ust==='merging'?`<b style="color:#f59e0b">합치는 중이거나 중간에 멈춤 — python unify_market.py merge 다시 실행</b>`
     :`<b style="color:#94a3b8">코스닥만(아직 통합 전) — python unify_market.py merge</b>`));
  const T=_uni.tasks||{}; let anyRun=false;
  setHtml('uni-tasks',Object.keys(_UNI_TASK).map(t=>{
    const x=T[t]||{}; if(x.running) anyRun=true;
    const st=x.running?`<span style="color:#38bdf8">⏳ 진행 중(PID ${x.pid})</span>`:(x.log_mtime?`<span style="color:#94a3b8">마지막 실행 ${_uniEsc(x.log_mtime)}</span>`:'<span style="color:#64748b">실행 기록 없음</span>');
    const tail=x.log_tail?`<div style="font-family:'JetBrains Mono',monospace;font-size:11px;color:#64748b;white-space:pre-wrap;margin:2px 0 4px 14px">${_uniEsc(x.log_tail)}</div>`:'';
    return `<div><b>${_UNI_TASK[t]}</b> ${st}${x.blocked&&!x.running?' <span style="color:#f59e0b">· 지금은 막힘(거래일엔 09:30~15:00·16:30~18:00·18:45 뒤)</span>':''}${tail}</div>`;
  }).join(''));
  uniReplay();
  clearTimeout(_uniTimer);
  if(anyRun) _uniTimer=setTimeout(()=>uniLoad(true),10000);   // 도는 동안만 10초마다
}
function uniReplay(){
  const R=_uni&&_uni.replay;
  if(!R||R.error||!(R.summary||[]).length){
    setHtml('uni-sum',`<div style="color:#8b949e;font-size:12px">${R&&R.error?_uniEsc(R.error):'아직 결과 없음 — ③ 6/30~ 계좌 재현을 누르세요'}</div>`);
    setHtml('uni-chart',''); setHtml('uni-strat',''); setHtml('uni-rep-meta',''); return;
  }
  const SEL=R.selection||'거래대금 순(강도 v2·개선 AI 미사용)';
  const VN={v1:'강도 v1',v2:'강도 v2',ai:'개선 AI',ens:'v2+AI 평균'};
  const pc=x=>Array.isArray(x)&&x[1]?Math.round(x[0]/x[1]*100)+'%':'-';
  let cov=R.coverage||{}; if(cov.all) cov=Object.fromEntries(Object.entries(cov.all).map(([v,c])=>[v,[(c['코스닥']||[0,0])[0]+(c['코스피']||[0,0])[0],(c['코스닥']||[0,0])[1]+(c['코스피']||[0,0])[1]]]));
  const covTxt=Object.entries(cov).filter(([v,c])=>Array.isArray(c)).map(([v,c])=>`${VN[v]||v} ${pc(c)}`).join(' · ');
  const modes=(R.modes&&R.modes.length)?R.modes.map(m=>(R.mode_labels||{})[m]||m):[SEL];
  setHtml('uni-rep-meta',`— ${_uniEsc(R.generated)} 계산 · ${_uniEsc(R.universe||'국내 전체')} · ${_uniD(R.start)}~ · 시작 ${Number(R.capital||0).toLocaleString()}원 · `+
    modes.map(m=>`<span style="background:#422006;color:#fbbf24;border-radius:4px;padding:1px 6px;margin-right:3px">${_uniEsc(m)}</span>`).join('')+
    `<span style="background:#1e3a8a;color:#bfdbfe;border-radius:4px;padding:1px 6px">${R.max_hold?`계좌마다 최대 ${R.max_hold}종목(차면 매도 전까지 매수 안 함)`:'보유 한도: 계좌 설정 그대로'}</span>`+
    (covTxt?`<div style="margin-top:3px">점수를 매긴 신호 비율 — ${covTxt}</div>`:'')+
    Object.entries(R.mode_notes||{}).map(([m,w])=>`<div style="margin-top:2px">· ${_uniEsc(VN[m]||m)} 순: ${_uniEsc(w)}</div>`).join('')+
    ((R.warnings||[]).length?`<div style="color:#f59e0b;margin-top:2px">⚠ ${(R.warnings||[]).slice(0,4).map(_uniEsc).join(' · ')}</div>`:''));
  const msel=document.getElementById('uni-f-sel');
  if(msel){ const ms=[...new Set((R.equity||[]).filter(_uniKeep).map(e=>e['모드']||'tv'))]; const cur=msel.value;
    msel.innerHTML=ms.map(m=>`<option value="${_uniEsc(m)}">선정: ${_uniEsc((R.mode_labels||{})[m]||(m==='tv'?SEL:m))}</option>`).join('');
    msel.value=ms.includes(cur)?cur:(ms.includes('account')?'account':ms[0]||''); }
  uniReplayDraw();
}
function uniReplayDraw(){
  const R=_uni&&_uni.replay; if(!R) return;
  const fs=(document.getElementById('uni-f-sel')||{}).value||'';
  const ML=R.mode_labels||{}, ms=(R.modes&&R.modes.length)?R.modes:[...new Set((R.summary||[]).map(r=>r['모드']||'tv'))];
  // 요약 — 계좌 한 줄(고른 선정 방식) + 선정 방식별 수익률 비교 칸
  const SA=(R.summary||[]).filter(_uniKeep);
  const S=SA.filter(r=>!fs||(r['모드']||'tv')===fs);
  const cmp=a=>ms.map(m=>{ const x=SA.find(r=>r['계좌']===a&&(r['모드']||'tv')===m); if(!x) return '';
      const lab=(ML[m]||m).replace(/\\(.*\\)/,'').replace(/ 순$/,'');
      return `<span style="${m===fs?'font-weight:700;':''}${_uniC(x['수익률%'])}">${_uniEsc(lab)} ${_uniN(x['수익률%'],1)}</span>`; }).filter(Boolean).join(' · ');
  setHtml('uni-sum',`<table><thead><tr><th>계좌</th><th class="r">최종자산</th><th class="r">수익률%</th><th class="r">MDD%</th>
    <th class="r">청산 매매</th><th class="r">승률%</th><th class="r">평균수익%</th><th class="r">보유중</th><th>선정 방식별 수익률%</th></tr></thead><tbody>`+
    S.map(r=>`<tr><td>${_uniEsc(r['계좌'])}</td><td class="r">${Number(r['최종자산']||0).toLocaleString()}</td>
      <td class="r" style="${_uniC(r['수익률%'])}">${_uniN(r['수익률%'],2)}</td><td class="r" style="color:#ef4444">${_uniN(r['MDD%'],2)}</td>
      <td class="r">${r['청산 매매']??'-'}</td><td class="r">${_uniN(r['승률%'])}</td><td class="r" style="${_uniC(r['평균수익%'])}">${_uniN(r['평균수익%'],2)}</td>
      <td class="r">${r['보유중']??'-'}</td>
      <td style="font-size:11px">${cmp(r['계좌'])}</td></tr>`).join('')+'</tbody></table>');
  // 계좌별 자산 곡선 — 위에서 고른 선정 방식
  const E=(R.equity||[]).filter(e=>_uniKeep(e)&&(!fs||(e['모드']||'tv')===fs)); const accs=[...new Set(E.map(e=>e['계좌']))];
  const COL={'국내 전체':'#10b981'};
  setHtml('uni-chart',accs.map(a=>{
    const rows=E.filter(e=>e['계좌']===a).map(e=>Object.assign({},e,{'유니버스':'국내 전체'})); const unis=['국내 전체'];
    const dates=[...new Set(rows.map(e=>e['날짜']))].sort(); if(dates.length<2) return '';
    const vals=rows.map(e=>Number(e['총자산'])); const lo=Math.min(...vals), hi=Math.max(...vals), span=(hi-lo)||1;
    const W=320,H=130,P=6, X=i=>P+i*(W-2*P)/(dates.length-1), Y=v=>H-P-(v-lo)*(H-2*P)/span;
    const di=Object.fromEntries(dates.map((d,i)=>[d,i]));
    const lines=unis.map(u=>{ const pts=rows.filter(e=>e['유니버스']===u).map(e=>`${X(di[e['날짜']]).toFixed(1)},${Y(Number(e['총자산'])).toFixed(1)}`).join(' ');
      return `<polyline fill="none" stroke="${COL[u]||'#eab308'}" stroke-width="1.6" points="${pts}"/>`; }).join('');
    const base=Number(R.capital||0); const yb=(base>=lo&&base<=hi)?`<line x1="${P}" x2="${W-P}" y1="${Y(base).toFixed(1)}" y2="${Y(base).toFixed(1)}" stroke="#334155" stroke-dasharray="3,3"/>`:'';
    const leg=unis.map(u=>{ const last=rows.filter(e=>e['유니버스']===u).slice(-1)[0]; const r=last?(Number(last['총자산'])/base-1)*100:0;
      return `<span style="color:${COL[u]||'#eab308'}">● ${_uniEsc(u)} ${r>=0?'+':''}${r.toFixed(1)}%</span>`; }).join(' &nbsp;');
    return `<div style="background:#0f172a;border:1px solid #1e293b;border-radius:8px;padding:8px"><div style="font-size:12px;color:#cbd5e1;margin-bottom:4px"><b>${_uniEsc(a)}</b> &nbsp;${leg}</div>
      <svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto">${yb}${lines}</svg>
      <div style="display:flex;justify-content:space-between;font-size:10px;color:#64748b"><span>${_uniD(dates[0])}</span><span>${_uniD(dates[dates.length-1])}</span></div></div>`;
  }).join(''));
  const B=(R.by_strategy||[]).filter(r=>_uniKeep(r)&&(!fs||(r['모드']?r['모드']===fs:r['선정']===ML[fs])));   // 예전 결과엔 '모드' 없음 → 라벨로
  setHtml('uni-strat',B.length?`<table><thead><tr><th>계좌</th><th>선정</th><th>전략</th><th class="r">매매</th><th class="r">승률%</th><th class="r">평균수익%</th><th class="r">손익합(원)</th></tr></thead><tbody>`+
    B.map(r=>`<tr><td>${_uniEsc(r['계좌'])}</td><td style="font-size:11px;color:#fbbf24">${_uniEsc(r['선정']||'')}</td>${_sdCell('uni-strat', r['계좌']+'|'+(r['모드']||Object.keys(ML).find(m=>ML[m]===r['선정'])||'tv')+'|'+r['전략'], r['전략'], 'replay-local', _uniEsc(r['전략']))}<td class="r">${r['매매']}</td><td class="r">${_uniN(r['승률%'])}</td>
      <td class="r" style="${_uniC(r['평균수익%'])}">${_uniN(r['평균수익%'],2)}</td><td class="r" style="${_uniC(r['손익합(원)'])}">${Number(r['손익합(원)']||0).toLocaleString()}</td></tr>`).join('')+'</tbody></table>'
    :'<div style="color:#8b949e;font-size:12px">매매 없음</div>');
  _sdRestore('uni-strat');   // [2026-12-08] 전략 클릭 → 그 계좌·선정 방식의 재현 매매내역
  const tr=(R.trades||[]).filter(_uniKeep);
  const fill=(id,lab,vals)=>{ const el=document.getElementById(id); if(!el) return; const cur=el.value;
    el.innerHTML=`<option value="">${lab} 전체</option>`+vals.map(v=>`<option value="${_uniEsc(v)}">${_uniEsc(v)}</option>`).join(''); el.value=vals.includes(cur)?cur:''; };
  fill('uni-f-acc','계좌',[...new Set(tr.map(t=>t['계좌']))]);
  uniTrades();
}

// ── [2026-12-08] 전략별 곡선 탭 — 모든 전략 × (강도 v2 / 개선 AI), 원하는 기간 · 최대 N종목 ────────────────
//   결과는 db/strategy_curves/{시작}_{끝}_s{N}.json. 그 기간 결과가 없으면 [이 기간 계산](strategy_curves.py).
const _SC_LINES=[{k:'v2',name:'강도 v2',color:'#38bdf8'},{k:'ai',name:'개선 AI',color:'#f472b6'}];
let _sc=null, _scRes=null, _scModal=null, _scTimer=null;
const _scPct=v=>(v==null||isNaN(Number(v)))?'-':(Number(v)>0?'+':'')+Number(v).toFixed(1)+'%';
const _scYmd=id=>((document.getElementById(id)||{}).value||'').split('-').join('');
function _scSetDate(id,ymd){ const el=document.getElementById(id); if(el&&ymd&&ymd.length===8) el.value=ymd.slice(0,4)+'-'+ymd.slice(4,6)+'-'+ymd.slice(6); }
function _scSlots(){ const v=parseInt((document.getElementById('sc-slots')||{}).value,10); return (v>=1&&v<=20)?v:3; }
function scPick(st,en,sl){ _scSetDate('sc-start',st); _scSetDate('sc-end',en); const e=document.getElementById('sc-slots'); if(e) e.value=sl; scLoad(); }
async function scLoad(){
  if(!_scYmd('sc-start')||!_scYmd('sc-end')){         // 처음: 가장 최근 결과, 없으면 최근 1년
    try{ const d0=await fetch('/api/stratcurves').then(r=>r.json()); const r0=(d0.runs||[])[0];
      if(r0){ _scSetDate('sc-start',r0.start); _scSetDate('sc-end',r0.end); const e=document.getElementById('sc-slots'); if(e) e.value=r0.slots||3; }
      else { const last=(d0.daily||{}).last||''; if(last){ _scSetDate('sc-end',last); _scSetDate('sc-start',String(Number(last.slice(0,4))-1)+last.slice(4)); } }
    }catch(e){}
  }
  const st=_scYmd('sc-start'), en=_scYmd('sc-end'), sl=_scSlots();
  try{ _sc=await fetch(`/api/stratcurves?start=${st}&end=${en}&slots=${sl}`).then(r=>r.json()); }
  catch(e){ setHtml('sc-status',`<span style="color:#ef4444">불러오기 실패: ${_uniEsc(e.message)}</span>`); return; }
  if(_sc.error){ setHtml('sc-status',`<span style="color:#ef4444">${_uniEsc(_sc.error)}</span>`); return; }
  const q=_sc.daily||{}; setHtml('sc-daily', q.first?`일봉 ${_uniD(q.first)} ~ ${_uniD(q.last)}`:'');
  const T=_sc.task||{};
  const runs=_sc.runs||[];
  setHtml('sc-runs', runs.length?'저장된 결과: '+runs.slice(0,12).map(r=>{ const cur=r.start===st&&r.end===en&&Number(r.slots)===sl;
      const col=r.status==='done'?'#cbd5e1':(r.status==='running'?'#fbbf24':'#f87171');
      return `<a href="#" onclick="scPick('${r.start}','${r.end}',${Number(r.slots)||3});return false" style="color:${col};${cur?'font-weight:700;text-decoration:underline':''}">${_uniD(r.start)}~${_uniD(r.eff_end||r.end)} · ${r.slots}종목${r.status==='done'?'':' ('+(r.status==='running'?'계산 중':'실패')+')'}</a>`; }).join(' &nbsp;|&nbsp; ')
    :'<span style="color:#64748b">저장된 결과 없음</span>');
  _scRes=_sc.result||null;
  const R=_scRes;
  let msg='';
  if(T.running) msg+=`<span style="color:#fbbf24">⏳ 계산 중 — ${_uniEsc((R&&R.status==='running'&&R.current)||'')}${R&&R.progress?' ('+R.progress[0]+'/'+R.progress[1]+')':''}</span> <span style="color:#64748b">${_uniEsc(T.log_tail||'').split('\\n').slice(-1)[0]||''}</span><br>`;
  else if(T.blocked) msg+=`<span style="color:#64748b">지금은 계산 못 함: ${_uniEsc(T.blocked)}</span><br>`;
  if(!R) msg+=`<span style="color:#fbbf24">이 기간(${_uniD(st)}~${_uniD(en)}) · 최대 ${sl}종목 결과가 없습니다 — [이 기간 계산]을 누르세요(모든 전략, 20~60분)</span>`;
  else if(R.status==='error') msg+=`<span style="color:#ef4444">실패: ${_uniEsc(R.error||'')}</span>`+(R.warnings||[]).filter(w=>w.level==='error').map(w=>`<br><span style="color:#f87171">· ${_uniEsc(w.msg)}</span>`).join('');
  else if(R.status==='done'){ const ws=(R.warnings||[]).filter(w=>w.level!=='info');
    msg+=`<span style="color:#64748b">${_uniEsc(R.rule||'')} · 계산 ${_uniEsc(R.finished||R.made||'')} (${R.elapsed_min}분)</span>`+
      (ws.length?`<details style="display:inline-block;margin-left:8px"><summary style="cursor:pointer;color:#fbbf24">⚠ 데이터 경고 ${ws.length}건</summary>${ws.map(w=>`<div style="color:#fbbf24">· ${_uniEsc(w.strategy?w.strategy+': ':'')}${_uniEsc(w.msg)}</div>`).join('')}</details>`:''); }
  setHtml('sc-status', msg);
  scDraw();
  clearTimeout(_scTimer);
  if(T.running){ _scTimer=setTimeout(()=>{ const t=document.getElementById('tab-stratcurve'); if(t&&t.classList.contains('active')) scLoad(); },8000); }
}
function scRun(btn){
  const st=_scYmd('sc-start'), en=_scYmd('sc-end'), sl=_scSlots();
  if(!st||!en||st>=en){ setHtml('sc-status','<span style="color:#ef4444">시작일이 끝일보다 앞서야 합니다</span>'); return; }
  if(btn && !btn.dataset.armed){
    btn.dataset.armed='1'; btn.dataset.orig=btn.textContent; btn.textContent='한번 더 클릭=계산'; btn.style.background='#f59e0b';
    setTimeout(()=>{ if(btn.dataset.armed){ delete btn.dataset.armed; btn.textContent=btn.dataset.orig; btn.style.background='#2563eb'; } },3000);
    return;
  }
  if(btn){ delete btn.dataset.armed; btn.textContent=btn.dataset.orig||btn.textContent; btn.style.background='#2563eb'; }
  fetch(`/api/run/strategy_curves?start=${st}&end=${en}&slots=${sl}`,{method:'POST',headers:{'X-Dashboard-Action':'1'}}).then(r=>r.json()).then(d=>{
    setHtml('sc-status',`<span style="${d.ok?'color:#10b981':'color:#ef4444'}">[전략별 곡선] ${_uniEsc(d.msg||(d.ok?'시작됨':'실패'))}</span>`);
    if(d.ok) setTimeout(scLoad,2000);
  }).catch(e=>setHtml('sc-status',`<span style="color:#ef4444">오류: ${_uniEsc(e.message)}</span>`));
}
function _scSvg(dates, S, big, mkt){
  const W=big?1040:300, H=big?420:120, PL=big?56:6, PR=big?14:6, PT=big?12:6, PB=big?26:6;
  const lines=_SC_LINES.filter(L=>S[L.k+'_curve']);
  const all=[0]; lines.forEach(L=>S[L.k+'_curve'].forEach(v=>all.push(v))); if(big&&mkt) mkt.forEach(v=>all.push(v));
  let lo=Math.min(...all), hi=Math.max(...all); if(hi===lo){ hi+=1; lo-=1; }
  const n=dates.length, X=i=>PL+(n>1?i*(W-PL-PR)/(n-1):0), Y=v=>PT+(hi-v)*(H-PT-PB)/(hi-lo);
  const pl=(arr,col,w,dash)=>`<polyline fill="none" stroke="${col}" stroke-width="${w}"${dash?' stroke-dasharray="4,3"':''} points="${arr.map((v,i)=>X(i).toFixed(1)+','+Y(v).toFixed(1)).join(' ')}"/>`;
  let g=`<line x1="${PL}" x2="${W-PR}" y1="${Y(0).toFixed(1)}" y2="${Y(0).toFixed(1)}" stroke="#475569" stroke-dasharray="3,3"/>`;
  if(big){
    [hi,(hi+lo)/2,lo].forEach(v=>{ g+=`<line x1="${PL}" x2="${W-PR}" y1="${Y(v).toFixed(1)}" y2="${Y(v).toFixed(1)}" stroke="#1e293b"/>`+
      `<text x="${PL-6}" y="${(Y(v)+4).toFixed(1)}" text-anchor="end" font-size="11" fill="#94a3b8">${_scPct(v)}</text>`; });
    g+=`<text x="${PL-6}" y="${(Y(0)+4).toFixed(1)}" text-anchor="end" font-size="11" fill="#cbd5e1">0</text>`;
    [0,Math.floor((n-1)/2),n-1].forEach((i,j)=>{ g+=`<text x="${X(i).toFixed(1)}" y="${H-6}" text-anchor="${['start','middle','end'][j]}" font-size="11" fill="#64748b">${_uniD(dates[i])}</text>`; });
    if(mkt) g+=pl(mkt,'#64748b',1.2,true);
  }
  lines.forEach(L=>{ g+=pl(S[L.k+'_curve'],L.color,big?2:1.6,false); });
  if(big) g+=`<line id="sc-modal-vline" x1="-10" x2="-10" y1="${PT}" y2="${H-PB}" stroke="#94a3b8" stroke-width="1"/>`+
    `<rect x="${PL}" y="${PT}" width="${W-PL-PR}" height="${H-PT-PB}" fill="transparent" onmousemove="scHover(event)" onmouseleave="scHover(null)"/>`;
  return `<svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;display:block" data-pl="${PL}" data-pr="${PR}" data-w="${W}">${g}</svg>`;
}
function _scLegend(S){
  return _SC_LINES.map(L=>{ const v=(S[L.k]||{}).ret; return `<span style="color:${L.color}">● ${L.name} <b style="color:${v>=0?'#10b981':'#f87171'}">${_scPct(v)}</b></span>`; }).join(' &nbsp;');
}
function scDraw(){
  const R=_scRes, box=document.getElementById('sc-grid'), tools=document.getElementById('sc-tools'); if(!box) return;
  if(!R||R.status!=='done'||!(R.dates||[]).length){ box.innerHTML=''; setHtml('sc-sum',''); if(tools) tools.style.display='none'; return; }
  if(tools) tools.style.display='';
  const S=R.summary||{}, n=(R.strategies||[]).filter(r=>!r.combined).length, mk=R.market||{};
  setHtml('sc-sum',`${_uniD(R.start)} ~ ${_uniD(R.eff_end||R.end)} · ${n}전략 · 최대 ${R.slots}종목 &nbsp;|&nbsp; `+
    `<span style="color:#38bdf8">강도 v2 가 더 나은 전략 <b>${(S.v2||{}).wins||0}</b>개 (평균 ${_scPct((S.v2||{}).avg_ret)})</span> · `+
    `<span style="color:#f472b6">개선 AI 가 더 나은 전략 <b>${(S.ai||{}).wins||0}</b>개 (평균 ${_scPct((S.ai||{}).avg_ret)})</span> · `+
    `<span style="color:#94a3b8">시장 ${_scPct(mk.total_ret)}</span>`);
  const q=((document.getElementById('sc-q')||{}).value||'').trim().toLowerCase(), so=(document.getElementById('sc-sort')||{}).value||'best';
  const key={best:r=>-Math.max(r.v2.ret,r.ai.ret), v2:r=>-r.v2.ret, ai:r=>-r.ai.ret, diff:r=>-(r.ai.ret-r.v2.ret)}[so];
  const comb=(R.strategies||[]).filter(r=>r.combined);                // [§136] 합친 계좌 카드는 맨 앞 고정(찾기·정렬과 무관)
  const rows=comb.concat((R.strategies||[]).filter(r=>!r.combined).filter(r=>!q||String(r.strategy).toLowerCase().includes(q)||String(r.live||'').toLowerCase().includes(q))
    .sort((a,b)=>key?(key(a)-key(b))||String(a.strategy).localeCompare(String(b.strategy)):String(a.strategy).localeCompare(String(b.strategy))));
  setHtml('sc-meta',` · ${rows.length-comb.length}/${n}전략 · 카드를 누르면 크게(시장 점선 포함) + 매매 내역`);
  box.innerHTML=rows.map(r=>`<div onclick="scOpen(this.dataset.st)" data-st="${_uniEsc(r.strategy)}" title="클릭: 크게 보기"
      style="cursor:zoom-in;background:#0f172a;border:1px solid ${r.combined?'#059669':'#1e293b'};border-radius:8px;padding:8px">
      <div style="font-size:12px;color:#e2e8f0;margin-bottom:2px"><b${r.combined?' style="color:#34d399"':''}>${_uniEsc(r.strategy)}</b>${r.live?` <span style="color:#fbbf24;font-size:10px">★ ${_uniEsc(r.live)}</span>`:''}${r.combined?`<div style="font-size:10px;color:#94a3b8">${_uniEsc((r.members||[]).join(' + '))} · 예수금 하나 · ${R.slots}칸 공유</div>`:''}</div>
      <div style="font-size:11px;margin-bottom:4px">${_scLegend(r)} <span style="color:#64748b">· 매매 ${r.v2.n}/${r.ai.n}</span></div>
      ${_scSvg(R.dates, r, false)}
      <div style="display:flex;justify-content:space-between;font-size:10px;color:#64748b"><span>${_uniD(R.dates[0])}</span><span>${_uniD(R.dates[R.dates.length-1])}</span></div></div>`).join('')
    ||'<div style="color:#8b949e;font-size:12px">맞는 전략 없음</div>';
}
function scOpen(st){
  const R=_scRes; if(!R) return; const r=(R.strategies||[]).find(x=>x.strategy===st); if(!r) return;
  const mkt=(R.market||{}).curve;
  _scModal={dates:R.dates, r, mkt};
  setHtml('sc-modal-title',`${_uniEsc(st)} <span style="font-weight:400;color:#94a3b8;font-size:12px">· ${_uniD(R.start)}~${_uniD(R.eff_end||R.end)} · 최대 ${R.slots}종목 · 누적 수익률</span> &nbsp;<span style="font-size:12px;font-weight:400">${_scLegend(r)} &nbsp;<span style="color:#94a3b8">┄ 시장 ${_scPct((R.market||{}).total_ret)}</span></span>`);
  setHtml('sc-modal-read','마우스를 올리면 그날 값');
  setHtml('sc-modal-body', _scSvg(R.dates, r, true, mkt));
  const F=[['수익률','ret',v=>_scPct(v)],['연환산(CAGR)','cagr',v=>_scPct(v)],['최대낙폭(MDD)','mdd',v=>_scPct(v)],['샤프','sharpe',v=>v==null?'-':Number(v).toFixed(2)],
           ['산 매매','n',v=>v==null?'-':v],['승률','win',v=>v==null?'-':Number(v).toFixed(1)+'%'],['평균 수익','avg',v=>_scPct(v)],['점수 매긴 신호','covered',v=>v==null?'-':Number(v).toFixed(0)+'%']];
  setHtml('sc-modal-stats',`<table><thead><tr><th></th>${F.map(f=>`<th class="r">${f[0]}</th>`).join('')}</tr></thead><tbody>`+
    _SC_LINES.map(L=>`<tr><td style="color:${L.color}">● ${L.name}</td>${F.map(f=>`<td class="r">${f[2]((r[L.k]||{})[f[1]])}</td>`).join('')}</tr>`).join('')+
    `</tbody></table><div style="color:#64748b;font-size:11px;margin-top:4px">${r.combined?`<b style="color:#34d399">합친 계좌</b>: ${_uniEsc((r.members||[]).join(' + '))} 가 1,000만 원 하나와 전체 ${R.slots}칸을 나눠 씀(본계좌 '칸 없음' 규칙) · 같은 날 후보는 전략 구분 없이 점수 높은 순 · 이미 든 종목은 다른 전략 신호여도 다시 안 삼 · 기준 점수 거르기 없음 · `:''}기간 안 신호 ${r.signals.toLocaleString()}건 중 최대 ${R.slots}종목만 삼 · 점수 못 매긴 신호(그 해 이전 학습 표본 부족)는 같은 날 순위에서 맨 뒤</div>`);
  const m=document.getElementById('sc-modal'); if(m) m.style.display='flex';
  setHtml('sc-modal-trades',''); scTrades('v2');                     // [§135]
}
function scClose(){ const m=document.getElementById('sc-modal'); if(m) m.style.display='none'; _scModal=null; }
// [§135] 실제로 산 매매 내역 표(전략별 곡선 · 기간 백테스트 공용) — 열 제목 클릭 정렬은 공용 정렬기가 처리
function _trHtml(rows, tbid){
  rows=rows||[];
  if(!rows.length) return '<div style="color:#8b949e;font-size:12px">이 기간에 산 매매가 없습니다</div>';
  const done=rows.filter(r=>!r.open), wins=done.filter(r=>r.ret>0).length;
  const pnl=rows.reduce((a,r)=>a+(Number(r.pnl)||0),0);
  const won=v=>v==null?'-':Number(v).toLocaleString();
  const dv=v=>(v==null||v==='')?'':v;
  const multi=new Set(rows.map(r=>r.strategy||'')).size>1;       // [§136] 합친 계좌면 전략 열
  const head=`<div style="font-size:12px;color:#cbd5e1;margin:4px 0">산 매매 <b>${rows.length}</b>건(끝난 매매 ${done.length} · 기간 끝 보유 ${rows.length-done.length}) · 승률 <b>${done.length?(wins/done.length*100).toFixed(1)+'%':'-'}</b> · 손익 합계 <b style="color:${pnl>=0?'#10b981':'#f87171'}">${pnl>=0?'+':''}${won(pnl)}원</b> <span style="color:#64748b">(전략마다 자본 1,000만 원 기준 · 투자금 = 그날 현금 ÷ 빈 칸)</span></div>`;
  const body=rows.map(r=>`<tr${r.open?' style="background:#0b1220"':''}>
    <td data-v="${dv(r.entry_date)}">${_uniD(r.entry_date)}</td>
    <td data-v="${_uniEsc(r.name||r.code)}">${_uniEsc(r.name||'')} <span style="color:#64748b">${_uniEsc(r.code)}</span></td>${multi?`<td data-v="${_uniEsc(r.strategy||'')}" style="color:#94a3b8">${_uniEsc(r.strategy||'')}</td>`:''}
    <td class="r" data-v="${dv(r.score)}">${r.score==null?'<span style="color:#64748b" title="그 해 이전 학습 표본이 모자라 점수를 못 매김">-</span>':Number(r.score).toFixed(1)}</td>
    <td class="r" data-v="${dv(r.entry_price)}">${won(r.entry_price)}</td>
    <td class="r" data-v="${dv(r.amount)}">${won(r.amount)}</td>
    <td data-v="${dv(r.exit_date)}">${_uniD(r.exit_date)}${r.open?' <span style="color:#64748b">(기간 뒤)</span>':''}</td>
    <td class="r" data-v="${dv(r.exit_price)}">${won(r.exit_price)}${r.open?'<span style="color:#64748b">*</span>':''}</td>
    <td class="r" data-v="${dv(r.ret)}" style="font-weight:600;color:${(r.ret||0)>=0?'#10b981':'#f87171'}">${_scPct(r.ret)}</td>
    <td class="r" data-v="${dv(r.pnl)}" style="color:${(r.pnl||0)>=0?'#10b981':'#f87171'}">${won(r.pnl)}</td>
    <td data-v="${_uniEsc(r.why)}" style="color:${r.open?'#fbbf24':'#94a3b8'}">${_uniEsc(r.why)}${r.hold?' · '+r.hold+'일':''}</td></tr>`).join('');
  return head+`<div style="max-height:420px;overflow:auto"><table class="tbl-click" style="font-size:12px"><thead><tr><th>매수일</th><th>종목</th>${multi?'<th>전략</th>':''}<th class="r">점수</th><th class="r">매수가</th><th class="r">투자금</th><th>매도일</th><th class="r">매도가</th><th class="r">수익률</th><th class="r">손익(원)</th><th>청산</th></tr></thead><tbody id="${tbid}">${body}</tbody></table></div>`+
    `<div style="font-size:11px;color:#64748b;margin-top:4px">수익률 = 비용(왕복 ≈0.33%) 뺀 값 · * 기간 끝까지 안 판 종목은 마지막 날 종가로 평가(비용 전) · 매수가 = 다음날 시가 · 칸이 차서 못 산 신호는 없음</div>`;
}
async function scTrades(kind){
  const M=_scModal, R=_scRes; if(!M||!R) return;
  M.kind=kind||M.kind||'v2';
  const tabs=_SC_LINES.map(L=>`<button class="runbtn" style="${M.kind===L.k?'background:'+L.color+';color:#0f172a;font-weight:700':''}" onclick="scTrades('${L.k}')">${L.name} 순</button>`).join(' ');
  if(!M.tr){
    setHtml('sc-modal-trades',`<b style="color:#e2e8f0;font-size:13px">📋 매매 내역</b> <span style="color:#94a3b8;font-size:12px">불러오는 중…</span>`);
    try{ M.tr=await fetch(`/api/stratcurves/trades?start=${R.start}&end=${R.end}&slots=${R.slots}&strategy=${encodeURIComponent(M.r.strategy)}`).then(r=>r.json()); }
    catch(e){ M.tr={ok:false,msg:e.message}; }
    if(_scModal!==M) return;                       // 그 사이 닫았거나 다른 카드를 열었음
  }
  if(!M.tr.ok){ setHtml('sc-modal-trades',`<b style="color:#e2e8f0;font-size:13px">📋 매매 내역</b> <span style="color:#fbbf24;font-size:12px">${_uniEsc(M.tr.msg||'')}</span>`); return; }
  setHtml('sc-modal-trades',`<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap"><b style="color:#e2e8f0;font-size:13px">📋 매매 내역</b> ${tabs} <span style="color:#64748b;font-size:11px">같은 날 후보가 많으면 이 점수 높은 순으로 최대 ${R.slots}종목</span></div>`+
    _trHtml((M.tr.trades||{})[M.kind],'sc-tr-rows'));
}
function scHover(ev){
  const M=_scModal, vl=document.getElementById('sc-modal-vline'); if(!M||!vl) return;
  if(!ev){ vl.setAttribute('x1',-10); vl.setAttribute('x2',-10); return; }
  const svg=ev.target.ownerSVGElement||ev.target; const rc=svg.getBoundingClientRect();
  const W=Number(svg.dataset.w), PL=Number(svg.dataset.pl), PR=Number(svg.dataset.pr), n=M.dates.length;
  const x=(ev.clientX-rc.left)*W/rc.width; const i=Math.max(0,Math.min(n-1,Math.round((x-PL)/((W-PL-PR)/Math.max(1,n-1)))));
  const xi=PL+i*(W-PL-PR)/Math.max(1,n-1); vl.setAttribute('x1',xi); vl.setAttribute('x2',xi);
  setHtml('sc-modal-read',`${_uniD(M.dates[i])} · `+_SC_LINES.map(L=>`<span style="color:${L.color}">${L.name} ${_scPct((M.r[L.k+'_curve']||[])[i])}</span>`).join(' · ')+
    (M.mkt?` · <span style="color:#94a3b8">시장 ${_scPct(M.mkt[i])}</span>`:''));
}
document.addEventListener('keydown',e=>{ if(e.key==='Escape') scClose(); });

function uniTrades(){
  const tr=((_uni&&_uni.replay&&_uni.replay.trades)||[]).filter(_uniKeep);
  const fa=(document.getElementById('uni-f-acc')||{}).value||'', fq=((document.getElementById('uni-f-q')||{}).value||'').trim().toLowerCase();
  const fs=(document.getElementById('uni-f-sel')||{}).value||'';
  const rows=tr.filter(t=>(!fs||(t['모드']||'tv')===fs)&&(!fa||t['계좌']===fa)&&
    (!fq||`${t['종목명']||''} ${t['종목코드']||''} ${t['전략']||''}`.toLowerCase().includes(fq)));
  setHtml('uni-tr-count',`${rows.length.toLocaleString()} / ${tr.length.toLocaleString()}건`);
  if(!tr.length) return;
  const SEL=(_uni&&_uni.replay&&_uni.replay.selection)||'거래대금 순';
  setHtml('uni-trades-rows',rows.map(t=>`<tr><td>${_uniEsc(t['계좌'])}</td><td style="font-size:11px;color:#fbbf24">${_uniEsc((t['선정']||SEL).replace(/\\(.*\\)/,''))}</td>
    <td>${_uniEsc(t['종목명']||'')} <span style="color:#64748b">${_uniEsc(t['종목코드'])}</span></td><td>${_uniEsc(t['전략'])}</td>
    <td class="r" data-v="${t['점수']??''}">${t['점수']==null?'<span style="color:#64748b">-</span>':_uniN(t['점수'],2)}</td>
    <td class="r">${_uniD(t['매수일'])}</td><td class="r">${Number(t['매수가']||0).toLocaleString()}</td><td class="r">${t['수량']}</td>
    <td class="r">${_uniD(t['매도일'])||'-'}</td><td class="r">${Number(t['매도가']||0).toLocaleString()}</td><td>${_uniEsc(t['청산사유'])}</td>
    <td class="r">${t['보유일']}</td><td class="r" style="${_uniC(t['수익률%'])}" data-v="${t['수익률%']}">${_uniN(t['수익률%'],2)}</td>
    <td class="r" style="${_uniC(t['손익(원)'])}" data-v="${t['손익(원)']}">${Number(t['손익(원)']||0).toLocaleString()}</td></tr>`).join('')||
    '<tr><td colspan="14" style="color:#8b949e;text-align:center">조건에 맞는 매매 없음</td></tr>');
}

async function pbtInit(){
  _pbtTipInit();
  if(_pbtMeta) return;
  try{ _pbtMeta=await fetch('/api/pbt/meta').then(r=>r.json()); }
  catch(e){ setHtml('pbt-warn',`<span style="color:#ef4444">테스트기 로드 실패: ${_pbtEsc(e.message)}</span>`); return; }
  const d=_pbtMeta.data;
  if(d){
    const e=_pbtD(d[1]); const s=String(Number(d[1].slice(0,4))-3)+d[1].slice(4);
    document.getElementById('pbt-end').value=e; document.getElementById('pbt-start').value=_pbtD(s<d[0]?d[0]:s);
    document.getElementById('pbt-start').min=_pbtD(d[0]); document.getElementById('pbt-end').max=e;
    setTxt('pbt-range', `가격 데이터 ${_pbtD(d[0])} ~ ${e}`);
  }
  setHtml('pbt-list', (_pbtMeta.strategies||[]).map(s=>{
    const tip=`과거 ${s.warmup}거래일 필요`+(s.needs.length?` · 필요 데이터: ${s.needs.join(', ')}`:'')+(s.uses?` · 지금 사용 중: ${s.uses}`:'');
    return `<label title="${_pbtEsc(tip)}" style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:${s.live?'#fbbf24':'#cbd5e1'}">
      <input type="checkbox" value="${_pbtEsc(s.name)}" onchange="_pbtCount()"> ${s.live?'★ ':''}${s.virtual?'🧪 ':''}${_pbtEsc(s.name)}
      <span onclick="event.preventDefault();event.stopPropagation();pbtExplain('${_pbtEsc(s.name)}')" style="color:#60a5fa;cursor:pointer" title="전략 설명">ⓘ</span></label>`;}).join(''));
  setTxt('pbt-live-btn', `★ 라이브 ${((_pbtMeta.presets||{}).live||[]).length}개`);
  pbtSel('live');
  const j=_pbtMeta.running||_pbtMeta.last_job; if(j) pbtPoll(j);
  pbtHistLoad(true);      // 지난 기록 건수만 먼저(목록은 펼칠 때)
}
function pbtSel(p){
  const set=new Set(p==='none'?[]:((_pbtMeta&&_pbtMeta.presets&&_pbtMeta.presets[p])||[]));
  if(p==='top10'&&!set.size){ setHtml('pbt-warn','<span style="color:#fbbf24">상위 10개는 전체 전략 백테스트([다시 계산]) 결과가 있어야 정해집니다</span>'); }
  document.querySelectorAll('#pbt-list input').forEach(i=>{ i.checked=set.has(i.value); }); _pbtCount();
}
function _pbtBody(){
  return {start:document.getElementById('pbt-start').value.replace(/-/g,''), end:document.getElementById('pbt-end').value.replace(/-/g,''),
          names:[...document.querySelectorAll('#pbt-list input:checked')].map(i=>i.value), luck:document.getElementById('pbt-luck').checked,
          strength:(document.getElementById('pbt-strength')||{}).value||'',
          stop:(document.getElementById('pbt-stop')||{}).value||'', take:(document.getElementById('pbt-take')||{}).value||'',
          exit_mode:(document.getElementById('pbt-exitmode')||{}).value||'close',
          strength_version:(document.getElementById('pbt-sver')||{}).value||'v1',
          skip_limitup:!!(document.getElementById('pbt-lu')||{}).checked,
          slots:(document.getElementById('pbt-slots')||{}).value||'3'};
}
async function _pbtPost(url){
  const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json','X-Dashboard-Action':'1'},body:JSON.stringify(_pbtBody())});
  let d={}; try{ d=await r.json(); }catch(e){ d={ok:false,msg:'응답 해석 실패 ('+r.status+')'}; }
  return d;
}
// [2026-10-22] 경고 문장 → '그래서 결과를 어떻게 읽나' 한 줄(옛 기록에도 적용)
function _pbtWarnMeaning(m){
  m=String(m||'');
  if(/강도를 매기지 못한/.test(m)&&!/짧은 기간/.test(m)) return '강도 v2는 해마다 그 이전 매매로만 학습하므로 첫 해들은 강도를 못 매김 — 강도 줄은 기본 줄보다 짧은 기간(뒤쪽 해들)만 본 결과';
  if(/표본 부족/.test(m)) return '매매 수가 적어 우연에 크게 좌우됨 — 숫자를 그대로 믿지 말 것';
  if(/과거 \\d+거래일이 필요/.test(m)) return '기간 초반엔 계산에 필요한 과거 가격이 없어 신호가 안 나옴 — 초반 성과는 현금 상태';
  if(/데이터는 .* 부터입니다/.test(m)) return '그 전 기간은 신호가 없어 현금 — 기간 전체 CAGR이 실제보다 낮게 보일 수 있음';
  if(/멈춰 있습니다/.test(m)) return '최근 구간은 신호가 없어 현금 — 수집 버튼으로 채운 뒤 다시 계산 권장';
  if(/데이터가 없습니다/.test(m)) return '필요한 보조 데이터가 없어 이 전략 결과는 거의 의미 없음';
  return '';
}
// [2026-10-27 §79] 전략이 지금 어디 쓰이는지 표시 — ★ 모의계좌(키움·KIS, 실제 주문) / 🧪 AI·강도 가상매매(주문 없음)
function _pbtBadge(x){
  if(!x||!(x.live||x.virtual)) return '';
  const t='지금 사용 중: '+(x.uses||x.live)+((x.live||'').includes('·')?' — ⚠ 키움·KIS 두 계좌가 같은 종목을 동시에 삼':'');
  return (x.live?`<span class="pbt-tip" data-tip="${_pbtEsc('★ 모의계좌 운용 중|'+t)}" style="color:#fbbf24">★</span>`:'')
       + (x.virtual?`<span class="pbt-tip" data-tip="${_pbtEsc('🧪 가상매매에서 사용 중(주문 없음)|'+t)}" style="font-size:11px">🧪</span>`:'')+' ';
}
function _pbtWarnHtml(ws, head){
  if(!ws||!ws.length) return head?`<div style="padding:8px 12px;border-radius:8px;background:rgba(16,185,129,.08);border:1px solid #065f46;color:#6ee7b7;font-size:13px">✓ ${head} — 데이터 부족 없음</div>`:'';
  const col={error:'#ef4444',warn:'#fbbf24',info:'#94a3b8'}, ic={error:'⛔',warn:'⚠',info:'ℹ'};
  const bad=ws.some(w=>w.level==='error'), seen=new Set();
  return `<div style="padding:8px 12px;border-radius:8px;background:${bad?'rgba(239,68,68,.08)':'rgba(251,191,36,.07)'};border:1px solid ${bad?'#7f1d1d':'#78350f'};font-size:13px;line-height:1.7">
    ${head?`<div style="font-weight:700;margin-bottom:2px">${head}</div>`:''}
    ${ws.map(w=>{
      // 같은 부족 구간(여러 전략이 같은 데이터를 씀)은 버튼을 한 번만 — 2026-10-18 수동 수집
      let btn=''; const c=w.collect;
      if(c){ const key=c.aux+c.start+c.end; if(!seen.has(key)){ seen.add(key);
        btn=` <button class="runbtn" style="padding:1px 8px;font-size:11px" onclick="pbtColFromWarn('${_pbtEsc(c.aux)}','${_pbtEsc(c.start)}','${_pbtEsc(c.end)}')">&#x1F4E5; 이 구간 수집</button>`; } }
      return `<div style="color:${col[w.level]||'#cbd5e1'}">${ic[w.level]||''} ${w.strategy?`<b>${_pbtEsc(w.strategy)}</b>: `:''}${_pbtEsc(w.msg)}${btn}</div>`;}).join('')}</div>`;
}
// ── 지난 계산 기록 (2026-10-19) — 기록마다 접었다 펴는 요약 + [표로 보기] [이 조건 불러오기] ──
let _pbtHist=[];
async function pbtHistLoad(silent){
  try{ const d=await fetch('/api/pbt/jobs').then(r=>r.json()); _pbtHist=(d&&d.jobs)||[]; }
  catch(e){ if(!silent) setHtml('pbt-hist',`<span style="color:#ef4444">기록 로드 실패: ${_pbtEsc(e.message)}</span>`); return; }
  setTxt('pbt-histsum', _pbtHist.length?`— ${_pbtHist.length}건 (최근 200건 보관)`:'— 아직 없음');
  if(silent) return;
  const f=(v,k)=>v==null||isNaN(v)?'-':(v>0?'+':'')+Number(v).toFixed(k==null?1:k)+'%';
  const st={done:'완료',running:'계산 중',error:'실패'};
  const _hl=_pbtHistAsc?_pbtHist.slice().reverse():_pbtHist;
  setHtml('pbt-hist', _pbtHist.length?`<div style="margin-bottom:6px"><button class="runbtn" onclick="pbtHistOrder()" title="눌러서 순서 바꾸기">↕ ${_pbtHistAsc?'오래된순 ▲':'최신순 ▼'}</button></div>`+_hl.map(j=>{
    const t=j.top&&j.top[0];
    const head=`<b style="color:#e2e8f0">${_pbtEsc((j.started||'').slice(0,16))}</b>
      <span style="color:#94a3b8"> · ${_pbtD(j.start)} ~ ${_pbtD(j.end)} · ${j.names.length}전략${j.strength.length?' · 강도'+(j.strength_version==='v2'?'v2 ':j.strength_version==='ai'?'AI ':' ')+j.strength.join('/'):''}${j.stop!=null?' · 손절 '+j.stop+'%':''}${j.take!=null?' · 익절 +'+j.take+'%':''}${j.skip_limitup?' · 상한가 제외':''}${j.luck?' · 운검정':''} · ${j.slots?'최대 '+j.slots+'종목':'10칸(예전)'}</span>
      <span style="color:${j.status==='done'?'#10b981':j.status==='error'?'#ef4444':'#38bdf8'}"> · ${st[j.status]||_pbtEsc(j.status)}</span>
      ${t?`<span style="color:#cbd5e1"> · 1위 ${_pbtEsc(t.strategy)} <span class="${clr(t.cagr)}">${f(t.cagr)}</span></span>`:''}`;
    const rows=(j.top||[]).map((r,k)=>`<tr><td>${k+1}</td><td>${_pbtEsc(r.strategy)}</td><td class="r">${r.n_trades??'-'}</td>
      <td class="r ${clr(r.total_ret)}">${f(r.total_ret)}</td><td class="r ${clr(r.cagr)}" style="font-weight:700">${f(r.cagr)}</td>
      <td class="r neg">${f(r.mdd)}</td><td class="r">${r.sharpe==null?'-':Number(r.sharpe).toFixed(2)}</td></tr>`).join('');
    const L=j.luck_sum;
    return `<details class="pbt-hjob" style="border-top:1px solid #1e293b;padding:5px 0">
      <summary style="cursor:pointer;font-size:12px;line-height:1.7">${head}</summary>
      <div style="padding:6px 0 4px 14px;font-size:12px">
        ${j.error?`<div style="color:#ef4444">${_pbtEsc(j.error)}</div>`:''}
        ${rows?`<table style="font-size:12px;width:auto"><thead><tr><th>#</th><th>전략 (기본 줄 상위 5)</th><th class="r">매매수</th><th class="r">총수익</th>
          <th class="r"><span class="pbt-tip" data-tip="${_pbtEsc(_PBT_TIPS.cagr)}">CAGR</span></th><th class="r"><span class="pbt-tip" data-tip="${_pbtEsc(_PBT_TIPS.mdd)}">MDD</span></th>
          <th class="r"><span class="pbt-tip" data-tip="${_pbtEsc(_PBT_TIPS.sharpe)}">샤프</span></th></tr></thead><tbody>${rows}</tbody></table>`:'<span style="color:#64748b">결과 없음</span>'}
        <div style="color:#94a3b8;margin-top:4px">시장 CAGR ${f(j.market_cagr)} · 결과 ${j.n_results}줄 · 경고 ${j.n_warn}건${j.elapsed_sec!=null?' · '+j.elapsed_sec+'초':''}${L?` · 운 검정: SPA(현금) p=${L.spa_cash??'-'} · PBO ${L.pbo??'-'} · DSR ${L.dsr??'-'}`:''}</div>
        <div style="color:#64748b;margin-top:2px">전략: ${_pbtEsc(j.names.slice(0,12).join(', '))}${j.names.length>12?` 외 ${j.names.length-12}개`:''}</div>
        <div style="margin-top:6px;display:flex;gap:6px;flex-wrap:wrap">
          <button class="runbtn" onclick="pbtHistOpen('${_pbtEsc(j.job)}')">📊 전체 결과 표로 보기</button>
          <button class="runbtn" onclick="pbtHistReuse('${_pbtEsc(j.job)}')">↺ 이 조건 불러오기</button>
          <span style="color:#475569;align-self:center">${_pbtEsc(j.job)}</span></div>
      </div></details>`; }).join('') : '<span style="color:#64748b;font-size:12px">아직 계산한 기록이 없습니다</span>');
}
function pbtHistOrder(){ _pbtHistAsc=!_pbtHistAsc; pbtHistLoad(); }
function pbtHistOpen(job){
  clearTimeout(_pbtTimer); pbtPoll(job);
  const el=document.getElementById('pbt-prog'); if(el) el.scrollIntoView({behavior:'smooth',block:'start'});
}
function pbtHistReuse(job){
  const j=_pbtHist.find(x=>x.job===job); if(!j) return;
  const s=document.getElementById('pbt-start'), e=document.getElementById('pbt-end');
  if(s&&j.start) s.value=_pbtD(j.start);
  if(e&&j.end) e.value=_pbtD(j.end);
  const want=new Set(j.names), have=new Set();
  document.querySelectorAll('#pbt-list input').forEach(i=>{ i.checked=want.has(i.value); if(i.checked) have.add(i.value); });
  const miss=j.names.filter(n=>!have.has(n)).length;
  const st=document.getElementById('pbt-strength'); if(st) st.value=(j.strength||[]).join(', ');
  const sp=document.getElementById('pbt-stop'); if(sp) sp.value=j.stop==null?'':j.stop;
  const tk=document.getElementById('pbt-take'); if(tk) tk.value=j.take==null?'':j.take;
  const em=document.getElementById('pbt-exitmode'); if(em) em.value=j.exit_mode||'close';
  const sv=document.getElementById('pbt-sver'); if(sv) sv.value=j.strength_version||'v2';
  const lk=document.getElementById('pbt-luck'); if(lk) lk.checked=!!j.luck;
  const lu=document.getElementById('pbt-lu'); if(lu) lu.checked=!!j.skip_limitup;
  const sl=document.getElementById('pbt-slots'); if(sl) sl.value=j.slots||10;   // [12-08] 예전 계산(칸 정보 없음) = 10칸
  _pbtCount();
  setHtml('pbt-warn', `<span style="color:#38bdf8;font-size:13px">↺ ${_pbtEsc(job)} 의 조건을 불러왔습니다${miss?` (지금은 없는 전략 ${miss}개 제외)`:''} — [데이터 점검]·[실행]으로 다시 계산</span>`);
  const sec=document.getElementById('pbt-sec'); if(sec) sec.scrollIntoView({behavior:'smooth',block:'start'});
}
// ── 부족한 데이터 수동 수집 (2026-10-18) ──
let _pbtCol=null, _pbtColTimer=null;
async function pbtColLoad(){
  clearTimeout(_pbtColTimer);
  try{ _pbtCol=await fetch('/api/pbt/collect_status').then(r=>r.json()); }
  catch(e){ setHtml('pbt-col',`<span style="color:#ef4444">수집 현황 로드 실패: ${_pbtEsc(e.message)}</span>`); return; }
  pbtColRender();
  if(_pbtCol.running) _pbtColTimer=setTimeout(pbtColLoad,3000);
}
function pbtColRender(){
  const C=_pbtCol||{}, cov=C.coverage||{}, inp='background:#111827;color:#e2e8f0;border:1px solid #334155;border-radius:6px;padding:2px 4px';
  const lab={foreign:'외국인',inst:'기관',individual:'개인',credit:'신용',short:'공매도'};
  const stTxt=s=>{ if(!s) return '<span style="color:#64748b">-</span>';
    const t=(s.tail||[]).slice(-1)[0]||'';
    if(s.status==='running') return `<span style="color:#38bdf8">수집 중 ${s.elapsed_sec!=null?Math.round(s.elapsed_sec/60)+'분':''}</span> <span style="color:#64748b">${_pbtEsc(t)}</span>`;
    if(s.status==='done') return `<span style="color:#10b981">✓ 완료 ${_pbtEsc(s.finished||'')}</span> <span style="color:#64748b">(${_pbtD(s.start)}~${_pbtD(s.end)})</span>`;
    return `<span style="color:#ef4444">${s.status==='stale'?'중단됨':'실패'} ${_pbtEsc(s.error||('rc='+s.rc))}</span> <span style="color:#64748b">${_pbtEsc(t)}</span>`; };
  const rows=(C.kinds||[]).map(k=>{
    const now=k.aux.map(a=>{ const c=cov[a]; return `${lab[a]||a} ${c?_pbtD(c[0])+' ~ '+_pbtD(c[1]):'<span style="color:#ef4444">없음</span>'}`; }).join('<br>');
    const busy=!!C.running;
    return `<tr><td style="font-weight:600;white-space:nowrap">${_pbtEsc(k.label)}<div style="color:#64748b;font-weight:400;font-size:11px">${_pbtEsc(k.src)}</div></td>
      <td style="white-space:nowrap;font-size:12px">${cov&&Object.keys(cov).length?now:'<span style="color:#64748b">[데이터 점검]을 한 번 누르면 계산됩니다</span>'}</td>
      <td style="white-space:nowrap"><input type="date" id="pbtc-s-${k.kind}" style="${inp}">${k.range?` ~ <input type="date" id="pbtc-e-${k.kind}" style="${inp}">`:''}</td>
      <td><button class="runbtn" ${busy?'disabled style="opacity:.5"':''} onclick="pbtCollect('${k.kind}')">수집</button></td>
      <td style="font-size:12px;max-width:360px">${stTxt(k.state)}<div style="color:#64748b;font-size:11px">${_pbtEsc(k.eta)}</div></td></tr>`; }).join('');
  // 부족분 한 번에 (collect_all.bat 과 같은 작업) — 단계별 완료/미완료
  const A=C.all, ic={done:'✅',partial:'⚠',failed:'❌',skipped:'⏭',running:'⏳',pending:'·'};
  const stepTxt=s=>{ const m=s.missing_n; let b='';
    if(s.status==='done') b='빠진 날 0'; else if(m!=null&&s.status!=='pending'&&s.status!=='running') b=`${m}/${s.n_days}거래일 미완료${s.ranges?': '+s.ranges:''}`;
    return `<div>${ic[s.status]||''} <b>${_pbtEsc(s.label)}</b> <span style="color:#64748b">${s.start&&s.kind!=='flow'?_pbtD(s.start)+'~'+_pbtD(s.end):''}</span> ${_pbtEsc(b)}${s.note?` <span style="color:#94a3b8">· ${_pbtEsc(s.note)}</span>`:''}</div>`; };
  const allBox=`<div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:8px">
    <button class="runbtn" style="background:#2563eb;color:#fff;${C.running?'opacity:.5':''}" ${C.running?'disabled':''} onclick="pbtCollect('all')">&#x1F4E5; 부족분 한 번에 수집</button>
    <span style="font-size:12px;color:#94a3b8">${_pbtEsc(C.plan_note||'')} · 끝나면 텔레그램으로 완료/미완료 보고 · PC 에서 <code>collect_all.bat</code> 더블클릭도 같은 작업</span></div>`+
    (A?`<div style="font-size:12px;line-height:1.7;padding:6px 10px;background:#111827;border-radius:6px;margin-bottom:8px">
      <div style="color:#cbd5e1">${A.status==='running'?`⏳ 진행 중 — ${_pbtEsc(A.current||'')} ${A.elapsed_sec!=null?Math.round(A.elapsed_sec/60)+'분':''}`:A.status==='stale'?'<span style="color:#ef4444">중단됨</span>':_pbtEsc(A.summary||'')} <span style="color:#64748b">${_pbtEsc(A.started||'')}</span></div>
      ${(A.steps||[]).map(stepTxt).join('')}
      ${A.status==='running'&&(A.tail||[]).length?`<div style="color:#64748b">${_pbtEsc(A.tail.slice(-1)[0])}</div>`:''}</div>`:'');
  // 입력칸 값 유지(3초 폴링으로 다시 그려도 지우지 않음)
  const keep={}; document.querySelectorAll('#pbt-col input').forEach(i=>keep[i.id]=i.value);
  setHtml('pbt-col', allBox+`<table style="width:100%;font-size:13px"><thead><tr><th>데이터</th><th>지금 있는 구간</th><th>수집할 기간</th><th></th><th>상태 · 소요</th></tr></thead><tbody>${rows}</tbody></table>
    <div style="font-size:11px;color:#64748b;margin-top:6px">한 번에 한 종류만 수집합니다(KRX 차단·키움 키 충돌 방지). 끝나면 텔레그램으로 알리고, 데이터 구간을 다시 계산합니다 — 그다음 [데이터 점검]을 다시 누르세요. 이미 있는 날은 건너뜁니다.</div>`);
  Object.entries(keep).forEach(([id,v])=>{ const e=document.getElementById(id); if(e&&v) e.value=v; });
  setTxt('pbt-colsum', C.running?`— 수집 중: ${C.running}`:'');
}
async function pbtColFromWarn(aux,s,e){
  const box=document.getElementById('pbt-colbox'); box.open=true;
  if(!_pbtCol) await pbtColLoad();
  const kind=(_pbtCol&&_pbtCol.aux_to_kind||{})[aux]; if(!kind) return;
  const si=document.getElementById('pbtc-s-'+kind), ei=document.getElementById('pbtc-e-'+kind);
  if(si) si.value=_pbtD(s); if(ei) ei.value=_pbtD(e);
  box.scrollIntoView({behavior:'smooth',block:'center'});
  pbtCollect(kind);
}
async function pbtCollect(kind){
  if(kind==='all'){
    if(!confirm('부족한 데이터를 한 번에 수집할까요?\\n가격·외국인·기관 → 개인 순매수 → 공매도 → 신용잔고 순서, 빈 날만 받습니다.\\n신용은 수 시간 걸릴 수 있고, 장중(08:30~16:00)이면 신용만 건너뜁니다.\\n끝나면 텔레그램으로 완료/미완료를 보냅니다.')) return;
    const r=await fetch('/api/pbt/collect',{method:'POST',headers:{'Content-Type':'application/json','X-Dashboard-Action':'1'},body:JSON.stringify({kind:'all'})});
    let d={}; try{ d=await r.json(); }catch(x){ d={ok:false,msg:'응답 해석 실패 ('+r.status+')'}; }
    if(!d.ok) alert(d.msg||'수집 시작 실패');
    return pbtColLoad();
  }
  const k=((_pbtCol&&_pbtCol.kinds)||[]).find(x=>x.kind===kind); if(!k) return;
  // flow(가격·외국인·기관)는 기간을 안 쓰므로 비워도 오늘로 채운다
  const s=(document.getElementById('pbtc-s-'+kind)||{}).value||(kind==='flow'?new Date().toISOString().slice(0,10):''), ei=document.getElementById('pbtc-e-'+kind);
  const e=ei?(ei.value||''):s;
  if(!s||(k.range&&!e)){ alert('수집할 기간을 입력하세요'); return; }
  if(k.range&&s>e){ alert('시작일이 종료일보다 늦습니다'); return; }
  if(!confirm(`${k.label} 수집을 시작할까요?\n기간: ${s}${k.range?' ~ '+e:' 이후'}\n${k.eta}`)) return;
  const r=await fetch('/api/pbt/collect',{method:'POST',headers:{'Content-Type':'application/json','X-Dashboard-Action':'1'},
    body:JSON.stringify({kind, start:s.replace(/-/g,''), end:(e||s).replace(/-/g,'')})});
  let d={}; try{ d=await r.json(); }catch(x){ d={ok:false,msg:'응답 해석 실패 ('+r.status+')'}; }
  if(!d.ok) alert(d.msg||'수집 시작 실패');
  pbtColLoad();
}
async function pbtCheck(){
  setHtml('pbt-warn','<span style="color:#38bdf8;font-size:13px">데이터 점검 중… (처음엔 10~20초)</span>');
  const d=await _pbtPost('/api/pbt/check');
  if(d.ok===false&&!d.warnings){ setHtml('pbt-warn',`<span style="color:#ef4444">${_pbtEsc(d.msg||'점검 실패')}</span>`); return; }
  setHtml('pbt-warn', _pbtWarnHtml(d.warnings, `데이터 점검 — 거래일 ${d.n_days}일`+(d.ok?'':' (실행 불가)')));
}
async function pbtRun(){
  const b=_pbtBody(); if(!b.names.length){ setHtml('pbt-warn','<span style="color:#ef4444">전략을 하나 이상 고르세요</span>'); return; }
  setHtml('pbt-prog','<span style="color:#38bdf8">실행 요청 중…</span>');
  const d=await _pbtPost('/api/pbt/run');
  if(!d.ok){ setHtml('pbt-prog',`<span style="color:#ef4444">${_pbtEsc(d.msg||'실행 실패')}</span>`); if(d.job) pbtPoll(d.job); return; }
  setHtml('pbt-res',''); setHtml('pbt-luckbox',''); pbtPoll(d.job);
}
// [§137] 고른 전략으로 합친 계좌 촘촘 탐색(combo_exit_sweep.py --names … --slots …)
async function pbtComboSweep(){
  const names=[...document.querySelectorAll('#pbt-list input:checked')].map(i=>i.value);
  const sl=parseInt((document.getElementById('pbt-slots')||{}).value,10)||3;
  if(names.length<2||names.length>12){ setHtml('pbt-prog','<span style="color:#ef4444">촘촘 탐색은 전략 2~12개를 고르세요(한 계좌로 합침)</span>'); return; }
  if(!window.confirm(`고른 전략 ${names.length}개를 한 계좌(${sl}칸 공유)로 합쳐 전략마다 보유 5~25일 × 손절 −30~−1% × 익절 +1~+30%를 다 계산합니다.\n\n전략 ${names.length}개 × 약 2만 조합 — 20분~수 시간 걸릴 수 있습니다. 설정은 바꾸지 않습니다.\n\n시작할까요?`)) return;
  setHtml('pbt-prog','<span style="color:#38bdf8">촘촘 탐색 시작 요청 중…</span>');
  try{
    const d=await fetch(`/api/run/combo_exit_sweep?names=${encodeURIComponent(names.join(','))}&slots=${sl}`,{method:'POST',headers:{'X-Dashboard-Action':'1'}}).then(r=>r.json());
    setHtml('pbt-prog',`<span style="${d.ok?'color:#10b981':'color:#ef4444'}">[🧺 촘촘 탐색] ${_pbtEsc(d.msg||(d.ok?'시작됨':'실패'))}</span>`+(d.ok?' <span style="color:#64748b">— 끝나면 텔레그램 · 결과는 데이터+로그 탭 📒 분석 기록</span>':''));
  }catch(e){ setHtml('pbt-prog',`<span style="color:#ef4444">오류: ${_pbtEsc(e.message)}</span>`); }
}
// [§135] 기간 백테스트 한 줄의 매매 내역 — 줄 끝 📋 를 누르면 결과 표 아래에
async function pbtTrades(row){
  const d=_pbtLastRes; if(!d||!d.job) return;
  setHtml('pbt-trades',`<b style="color:#e2e8f0;font-size:13px">📋 ${_pbtEsc(row)} 매매 내역</b> <span style="color:#94a3b8;font-size:12px">불러오는 중…</span>`);
  let t; try{ t=await fetch(`/api/pbt/trades?job=${encodeURIComponent(d.job)}&row=${encodeURIComponent(row)}`).then(r=>r.json()); }
  catch(e){ t={ok:false,msg:e.message}; }
  const close=`<button class="runbtn" style="margin-left:8px" onclick="setHtml('pbt-trades','')">닫기 ✕</button>`;
  if(!t.ok){ setHtml('pbt-trades',`<b style="color:#e2e8f0;font-size:13px">📋 ${_pbtEsc(row)} 매매 내역</b> <span style="color:#fbbf24;font-size:12px">${_pbtEsc(t.msg||'')}</span>${close}`); return; }
  const p=d.params||{};
  setHtml('pbt-trades',`<div style="background:#0f172a;border:1px solid #1e293b;border-radius:8px;padding:8px 12px"><div style="display:flex;align-items:center;gap:8px"><b style="color:#e2e8f0;font-size:13px">📋 ${_pbtEsc(row)} 매매 내역</b> <span style="color:#64748b;font-size:12px">${_pbtD(p.start)} ~ ${_pbtD(p.eff_end||p.end)} · ${_pbtEsc(p.rank||'')}</span>${close}</div>`+_trHtml(t.trades,'pbt-tr-rows')+'</div>');
  const el=document.getElementById('pbt-trades'); if(el&&el.scrollIntoView) el.scrollIntoView({behavior:'smooth',block:'nearest'});
}
async function pbtPoll(job){
  clearTimeout(_pbtTimer);
  let d; try{ d=await fetch('/api/pbt/status?job='+encodeURIComponent(job)).then(r=>r.json()); }catch(e){ _pbtTimer=setTimeout(()=>pbtPoll(job),5000); return; }
  pbtRender(d);
  if(['running','starting'].includes(d.status)) _pbtTimer=setTimeout(()=>pbtPoll(job),3000);
  else if(d.status==='done'||d.status==='error'){ const hb=document.getElementById('pbt-histbox'); pbtHistLoad(!(hb&&hb.open)); }
}
function pbtRender(d){
  const p=d.params||{}, pr=d.progress||[0,0];
  const pct=pr[1]?Math.round(pr[0]/pr[1]*100):0;
  const stat={running:'계산 중',starting:'시작 중',done:'완료',error:'실패',missing:'결과 없음'}[d.status]||d.status;
  setHtml('pbt-prog', `<div style="display:flex;gap:10px;align-items:center">
    <b style="color:${d.status==='done'?'#10b981':d.status==='error'?'#ef4444':'#38bdf8'}">${stat}</b>
    <span>${p.start?_pbtD(p.start)+' ~ '+_pbtD(p.eff_end||p.end):''} · ${pr[0]}/${pr[1]}전략${d.current?' · '+_pbtEsc(d.current):''}${d.elapsed_sec!=null?' · '+d.elapsed_sec+'초':''}</span>
    <div style="flex:1;max-width:260px;height:6px;background:#1e293b;border-radius:3px"><div style="width:${pct}%;height:6px;background:#2563eb;border-radius:3px"></div></div>
    <span style="color:#64748b">${_pbtEsc(d.job||'')}</span></div>`+(d.error?`<div style="color:#ef4444;margin-top:4px">${_pbtEsc(d.error)}</div>`:''));
  if(d.warnings&&d.warnings.length) setHtml('pbt-warn', _pbtWarnHtml(d.warnings,'데이터·표본 경고 (텔레그램에도 전송됨)'));
  let rs=(d.results||[]).slice().sort((a,b)=>(b.cagr==null?-1e9:b.cagr)-(a.cagr==null?-1e9:a.cagr));
  if((p.strength||[]).length){   // 강도 비교: 기본 줄 CAGR 순 + 그 아래에 같은 전략의 강도 줄(낮은 임계부터)
    const base=rs.filter(r=>r.strength_min==null), sub={};
    rs.filter(r=>r.strength_min!=null).forEach(r=>{ (sub[r.base]=sub[r.base]||[]).push(r); });
    rs=base.flatMap(b=>[b,...(sub[b.strategy]||[]).sort((x,y)=>x.strength_min-y.strength_min)]);
  }
  const comb=rs.filter(r=>r.combined); rs=rs.filter(r=>!r.combined);   // [§136] 합친 계좌 줄은 시장 줄 아래 고정
  if(!rs.length&&!d.market){ setHtml('pbt-res',''); return; }
  const years=[...new Set([...(d.market?Object.keys(d.market.yearly||{}):[]),...rs.flatMap(r=>Object.keys(r.yearly||{}))])].sort();
  const f=(v,k)=>v==null||isNaN(v)?'-':(v>0?'+':'')+Number(v).toFixed(k==null?2:k)+'%';
  const c=v=>v==null?'':clr(v);
  // [2026-10-22] 줄마다 경고 표시 — 수준별 아이콘(⛔ 오류/⚠ 경고/ℹ 참고) + 마우스 올리면 이유·뜻(전략 설명 팝업에 가리지 않게 pbt-tip 사용).
  //   강도 관련 경고는 강도 줄(└ 강도 ≥x)에, 나머지는 전략 줄에 붙인다.
  const wmap={}; (d.warnings||[]).forEach(w=>{ if(!w.strategy) return;
    const strength=w.row==='strength'||/강도 줄/.test(w.msg||'');
    const k=strength?'S:'+w.strategy:w.strategy; (wmap[k]=wmap[k]||[]).push(w); });
  const _wMark=ws=>{ if(!ws||!ws.length) return '';
    const lv=ws.some(w=>w.level==='error')?'error':ws.some(w=>w.level==='warn')?'warn':'info';
    const ic={error:'⛔',warn:'⚠',info:'ℹ'}[lv], col={error:'#ef4444',warn:'#fbbf24',info:'#60a5fa'}[lv];
    const head={error:'⛔ 오류 — 이 줄 결과를 믿기 어려움',warn:'⚠ 경고 — 데이터·표본이 모자라 결과가 덜 믿을 만함',info:'ℹ 참고 — 결과를 읽을 때 알아둘 점'}[lv];
    const lines=ws.map(w=>'· '+w.msg+(_pbtWarnMeaning(w.msg)?' → '+_pbtWarnMeaning(w.msg):''));
    return ` <span class="pbt-tip" data-tip="${_pbtEsc([head,...lines].join('|').replace(/"/g,"'"))}" style="color:${col};cursor:help">${ic}</span>`; };
  // ★ 는 '지금' 운용 중인 전략 기준(작업 파일의 live 는 실행 당시 값이라 교체 후엔 틀릴 수 있다)
  const _live=n=>{ const x=((_pbtMeta&&_pbtMeta.strategies)||[]).find(z=>z.name===n); return x?x.live:''; };
  const _star=n=>_pbtBadge(((_pbtMeta&&_pbtMeta.strategies)||[]).find(z=>z.name===n));
  // [§95] 머리글 클릭 정렬 — 칸마다 data-v(정렬값). 시장 줄은 맨 위 고정(data-pin). 강도 줄엔 어느 전략인지(정렬하면 기본 줄과 떨어지므로)
  const dv=v=>(v==null||v===''||(typeof v==='number'&&isNaN(v)))?'':v;
  const row=(r,isM)=>`<tr${(isM||r.combined)?' data-pin="1"':''}${r.combined?' style="background:rgba(16,185,129,0.07)"':''}${r.strength_min!=null?' style="background:#0b1220;font-size:12px"':(!isM&&_live(r.strategy)?' style="background:rgba(251,191,36,0.06)"':'')}${isM?' style="background:#111827;font-style:italic"':''}>
    <td style="font-weight:500" data-v="${_pbtEsc(isM?'':(r.strength_min!=null?(r.base||'')+' '+String(r.strength_min).padStart(5,'0'):r.strategy))}">${r.strength_min!=null?`<span style="color:#64748b;padding-left:14px">└ 강도 ≥${r.strength_min}</span> <span style="color:#475569;font-size:11px">${_pbtEsc(r.base||'')}</span> <span style="color:#64748b;font-size:11px" title="이 전략 신호 중 강도 기준을 넘은 비율">(통과 ${r.pass_pct??'-'}%)</span>${_wMark([...(wmap['S:'+r.base]||[]),...(wmap[r.strategy]||[])])}`:
      `${!isM&&!r.combined?_star(r.strategy):''}${isM?_pbtEsc(r.name):r.combined?`<b style="color:#34d399" title="${_pbtEsc((r.members||[]).join(' + '))} — 1,000만 원 하나와 전체 ${p.slots||''}칸을 나눠 씀(본계좌 칸 없음 규칙). 같은 날 후보는 전략 구분 없이 점수 높은 순, 이미 든 종목은 다시 안 삼">${_pbtEsc(r.strategy)}</b> <span style="color:#64748b;font-size:11px">${(r.members||[]).length}전략 · ${p.slots||''}칸 공유</span>`:`<a href="javascript:void(0)" onclick="pbtExplain('${_pbtEsc(r.strategy)}')" style="color:#93c5fd;text-decoration:underline dotted" title="눌러서 전략 설명 보기">${_pbtEsc(r.strategy)}</a>`}`}${r.strength_min==null?_wMark(wmap[r.strategy]):''}${r.error?` <span style="color:#ef4444" title="${_pbtEsc(r.error)}">오류</span>`:''}${!isM&&!r.error&&d.has_trades?` <a href="javascript:void(0)" onclick="pbtTrades(this.dataset.row)" data-row="${_pbtEsc(r.strategy)}" title="이 줄에서 실제로 산 매매 내역(아래에 표)" style="text-decoration:none">📋</a>`:''}</td>
    <td class="r" style="color:#94a3b8" data-v="${isM?'':dv(r.n_trades)}">${isM?'-':(r.n_trades??'-')}${!isM&&r.n_open?`<span style="font-size:10px" title="기간 안에 신호가 났지만 종료일 뒤에 청산되는 매매 — 신호 평균·승률에서 제외, 자본곡선에선 실제로 보유 중인 것만 종료일 종가로 평가"> (미완료 ${r.n_open})</span>`:''}</td>
    <td class="r" data-v="${isM?'':dv(r.win)}">${isM||r.win==null?'-':r.win.toFixed(1)+'%'}</td>
    <td class="r ${c(r.avg_net)}" data-v="${isM?'':dv(r.avg_net)}">${isM?'-':f(r.avg_net)}</td>
    <td class="r ${c(r.slot_avg)}" style="font-weight:600" data-v="${isM?'':dv(r.slot_avg)}">${isM?'-':f(r.slot_avg)}</td>
    <td class="r ${c(r.total_ret)}" data-v="${dv(r.total_ret)}">${f(r.total_ret,1)}</td>
    <td class="r ${c(r.cagr)}" style="font-weight:800" data-v="${dv(r.cagr)}">${f(r.cagr,1)}</td>
    <td class="r neg" data-v="${dv(r.mdd)}">${f(r.mdd,1)}</td>
    <td class="r" data-v="${dv(r.sharpe)}">${r.sharpe==null?'-':Number(r.sharpe).toFixed(2)}</td>
    <td class="r ${c(r.vs_mkt)}" data-v="${isM?'':dv(r.vs_mkt)}">${isM?'기준':f(r.vs_mkt,1)+'p'}</td>
    ${years.map(y=>`<td class="r ${c((r.yearly||{})[y])}" data-v="${dv((r.yearly||{})[y])}">${f((r.yearly||{})[y],1)}</td>`).join('')}</tr>`;
  const th=(k,lab)=>`<th class="r"><span class="pbt-tip" data-tip="${_pbtEsc(_PBT_TIPS[k])}">${lab}</span></th>`;
  if(_pbtLastRes&&_pbtLastRes.job!==d.job){ delete _tblSort['pbt-res-rows']; setHtml('pbt-trades',''); }   // [§135] 다른 계산이면 내역도 닫음   // [§95] 다른 계산을 열면 정렬 초기화(열 구성이 다를 수 있음)
  _pbtLastRes=d;
  setHtml('pbt-res', `<div style="font-size:11px;color:#64748b;margin-bottom:4px">열 제목 클릭 = 오름차순 ▲(다시 클릭 = 내림차순 ▼) · 시장 줄은 맨 위 고정</div><table class="tbl-click"><thead><tr><th><span class="pbt-tip" data-tip="${_pbtEsc(_PBT_TIPS.strategy)}">전략</span></th>${th('n','매매수')}${th('win','승률')}${th('avg','신호 평균')}${th('slot','슬롯 실매매')}
    ${th('tot','총수익')}${th('cagr','CAGR')}${th('mdd','MDD')}${th('sharpe','샤프')}${th('vs','시장 대비')}${years.map(y=>`<th class="r"><span class="pbt-tip" data-tip="${_pbtEsc(_PBT_TIPS.year)}">${y}</span></th>`).join('')}</tr></thead>
    <tbody id="pbt-res-rows">${d.market?row(d.market,true):''}${comb.map(r=>row(r,false)).join('')}${rs.map(r=>row(r,false)).join('')}</tbody></table>
    <div style="font-size:11px;color:#64748b;margin-top:6px">${p.slots?`전략마다 <b>${_pbtEsc(p.rank||('최대 '+p.slots+'종목'))}</b> 단독`:'전략마다 10슬롯 단독(예전 계산)'} · 다음날 시가 진입·보유일 만기${(p.stop!=null||p.take!=null)?'':'·손절/익절 없음'}·비용 왕복 ≈0.33%(연도별 거래세) · 상한가 시초가 미체결 · 상폐·정지는 마지막 거래가 청산 · 분할·병합 낀 신호 제외 · 일별 평가(MTM) · 시장 = 일봉 유니버스(국내 전체) 동일가중 · 연도별은 기간 안 각 해의 자본 증감${(p.strength||[]).length?` · <b>강도 줄(${_pbtEsc(p.strength_version||'v1')})</b> = 강도 기준 넘은 신호만, 강도 높은 순으로 담음(기본 줄은 기준 없이 전략 설정 점수 순)`:''}${(p.stop!=null||p.take!=null)?` · <b>청산</b>: ${p.stop!=null?'손절 '+p.stop+'%':''}${p.stop!=null&&p.take!=null?' / ':''}${p.take!=null?'익절 +'+p.take+'%':''} (${p.exit_mode==='intraday'?'장중 도달 → 그 가격':'종가 판정 → 다음날 시가'})`:''}${p.skip_limitup?' · <b>신호일 상한가 마감 신호 제외</b>(모든 줄)':''}</div>
    ${d.strength_info&&Object.keys(d.strength_info).length?`<div style="font-size:11px;color:#64748b;margin-top:3px">강도 ${_pbtEsc(p.strength_version||'v1')} 가중치(워크포워드) — ${
      p.strength_version==='v2'||p.strength_version==='ai'
        ? Object.entries(d.strength_info).map(([n,yy])=>`<b>${_pbtEsc(n)}</b>: `+Object.entries(yy||{}).map(([y,v])=>v.skipped||!v.n_ic?`${y} 채점 안 함`:(p.strength_version==='ai'?`${y} 학습 ${Number(v.n_train).toLocaleString()}건`:`${y} 지표 ${v.n_ic}개`)).join(', ')).join(' · ')
        : Object.entries(d.strength_info).map(([y,v])=>v.skipped?`${y}: 학습 ${v.n_train}건 부족 → 채점 안 함`:`${y}: ${y}년 이전 매매 ${Number(v.n_train).toLocaleString()}건으로 학습(${_pbtEsc((v.top||[]).join(', '))})`).join(' · ')}</div>`:''}`);
  _tblReapply(['pbt-res-rows']);
  const L=d.luck;
  if(L&&!L.error&&L.pbo!=null){
    const pass=(L.spa_cash!=null&&L.spa_cash<0.05)||(L.dsr!=null&&L.dsr>=0.95);
    setHtml('pbt-luckbox', `<div style="padding:10px 14px;border-radius:8px;background:#0f172a;border:1px solid #1e293b;font-size:13px;line-height:1.8">
      <b>운 검정</b> <span style="color:#64748b">(${L.n}전략 · ${L.T}거래일)</span> —
      <b style="color:${pass?'#10b981':'#fbbf24'}">${pass?'1등이 운이 아닐 근거 있음':'1등을 운과 구분할 수 없음'}</b><br>
      SPA p값: 현금 대비 <b>${L.spa_cash??'-'}</b> · 시장 대비 <b>${L.spa_market??'-'}</b> (0.05 미만이면 '이기는 전략이 있다') ·
      StepM 우월: ${(L.stepm_cash||[]).length?_pbtEsc(L.stepm_cash.join(', ')):'없음'}<br>
      PBO <b>${L.pbo}</b> (앞 절반 1등이 뒤 절반 하위로 떨어지는 비율, 0.5=동전던지기) · 앞 1등의 뒤 샤프&lt;0 확률 ${L.is_best_oos_neg}<br>
      DSR(${_pbtEsc(L.best)}, 연샤프 ${L.best_sharpe}) <b>${L.dsr}</b> — 고른 전략 수만큼 '운만으로' 나올 최대 연샤프 ${L.luck_max_sharpe} (0.95 이상이어야 유의)<br>
      <span style="color:#64748b;font-size:12px">※ 다른 결과를 보고 골라낸 전략들이면 실제 시도 수는 더 많다 — 그만큼 DSR·SPA 는 낙관적이다(55전략 기준 결과는 메모 §52)</span>
      ${L.spa_error?`<br><span style="color:#ef4444">${_pbtEsc(L.spa_error)}</span>`:''}</div>`);
  } else if(L&&L.error){ setHtml('pbt-luckbox',`<span style="color:#ef4444">운 검정 실패: ${_pbtEsc(L.error)}</span>`); }
  else setHtml('pbt-luckbox','');
}

// [2026-10-12] 전체 전략 과거 백테스트(strategy_engine --full) — CAGR 내림차순, ★ 라이브
function fillStrategyFull(sf){
  const rows=(sf&&sf.rows)||[];
  const n=v=>(v===null||v===undefined||v==='')?null:Number(v);
  const f=(v,d)=>{const x=n(v);return x===null||isNaN(x)?'-':(x>0?'+':'')+x.toFixed(d===undefined?2:d)+'%';};
  const c=v=>{const x=n(v);return x===null||isNaN(x)?'':clr(x);};
  const done=rows.filter(r=>n(r.n_trades)!==null).length;
  const _dv=v=>{const x=n(v);return x===null||isNaN(x)?'':x;};   // [§95] 정렬값(빈칸은 맨 뒤)
  const _sl=(rows.find(r=>r.slots)||{}).slots;   // [12-08] 칸 수(예전 결과엔 없음 = 10칸·거래대금 순)
  setHtml('sfull-meta', sf&&sf.updated?`— ${sf.updated} 계산 · 기간 ${sf.period||'-'} · 최근2년 기준 ${sf.oos_cutoff||'-'}~ · ${done}/${rows.length}전략`+
    (_sl?` · 최대 ${_sl}종목·같은 날 점수 높은 순`:' · <span style="color:#fbbf24">10칸·거래대금 순(예전 계산 — [다시 계산]하면 최대 3종목·점수 순)</span>')+
    (done<rows.length?' <span style="color:#fbbf24">(미계산 '+(rows.length-done)+'개 — 다시 계산 필요)</span>':''):'');
  setHtml('sfull-rows', rows.length?rows.map(r=>{
    if(n(r.n_trades)===null) return `<tr><td style="color:#94a3b8" data-v="${r.strategy}">${r.live?'★ ':''}${r.strategy}</td><td colspan="11" style="color:#64748b;font-size:12px">${r.error||'미계산'}</td></tr>`;
    const live=r.live?`<span title="${r.live}" style="color:#fbbf24">★ </span>`:'';
    const gap=n(r.slot_avg_net)!==null&&n(r.avg_net)!==null&&(n(r.avg_net)-n(r.slot_avg_net))>=1;
    return `<tr${r.live?' style="background:rgba(251,191,36,0.06)"':''}>
      <td style="font-weight:500" data-v="${r.strategy}">${live}${r.strategy}${r.live?`<div style="font-size:10px;color:#94a3b8">${r.live}</div>`:''}</td>
      <td class="r" style="color:#94a3b8" data-v="${_dv(r.n_trades)}">${Number(r.n_trades).toLocaleString()}</td>
      <td class="r" data-v="${_dv(r.win_rate)}">${n(r.win_rate)!==null?Number(r.win_rate).toFixed(1)+'%':'-'}</td>
      <td class="r ${c(r.avg_net)}" data-v="${_dv(r.avg_net)}">${f(r.avg_net)}</td>
      <td class="r ${c(r.slot_avg_net)}" style="font-weight:600${gap?';text-decoration:underline dotted':''}" title="${gap?'신호 평균보다 1%p 이상 낮음 — 슬롯이 사는 매매가 더 나쁘다':''}" data-v="${_dv(r.slot_avg_net)}">${f(r.slot_avg_net)}</td>
      <td class="r ${c(r.real_cagr_pct)}" style="font-weight:800" data-v="${_dv(r.real_cagr_pct)}">${f(r.real_cagr_pct,1)}</td>
      <td class="r neg" data-v="${_dv(r.real_mdd_pct)}">${f(r.real_mdd_pct,1)}</td>
      <td class="r" data-v="${_dv(r.real_sharpe)}">${n(r.real_sharpe)!==null?Number(r.real_sharpe).toFixed(2):'-'}</td>
      <td class="r ${c(r.is_avg_net)}" data-v="${_dv(r.is_avg_net)}">${f(r.is_avg_net)}</td>
      <td class="r ${c(r.oos_avg_net)}" style="font-weight:600" data-v="${_dv(r.oos_avg_net)}">${f(r.oos_avg_net)}</td>
      <td class="r ${c(r.oos_cagr_pct)}" data-v="${_dv(r.oos_cagr_pct)}">${f(r.oos_cagr_pct,1)}</td>
      <td class="r" style="color:#94a3b8" data-v="${_dv(r.avg_hold)}">${n(r.avg_hold)!==null?Number(r.avg_hold).toFixed(0)+'d':'-'}</td></tr>`;
  }).join(''):'<tr><td colspan="12" style="color:#9ca3af;text-align:center">[다시 계산] 버튼 또는 python strategy_engine.py --full</td></tr>');
}

function fillLab(lab){
  const rows=((lab&&lab.rows)||[]).slice(0,200);
  setHtml('lab-rows', rows.length?rows.map(r=>
    `<tr>
      <td style="font-weight:500">${r.strategy||''}</td>
      <td class="r" style="color:#94a3b8">${r.bt_n||0}</td>
      <td class="r ${clr(r.bt_avg_net)}" style="font-weight:600">${Number(r.bt_avg_net||0).toFixed(2)}%</td>
      <td class="r">${r.fwd_n||0}</td>
      <td class="r ${clr(r.fwd_avg_net)}" style="font-weight:600">${r.fwd_n?Number(r.fwd_avg_net||0).toFixed(2)+'%':'-'}</td>
      <td class="r ${clr(r.gap_avg_net)}" style="font-weight:800;font-size:14px">${r.gap_avg_net!=null?((r.gap_avg_net>=0?'+':'')+Number(r.gap_avg_net).toFixed(2)+'%p'):'-'}</td>
      <td class="r ${clr(r.slot_total_ret)}" style="font-weight:600">${Number(r.slot_total_ret||0).toFixed(1)}%</td>
      <td class="r neg" style="font-weight:600">${Number(r.slot_mdd||0).toFixed(1)}%</td></tr>`
  ).join(''):'<tr><td colspan="8" style="color:#9ca3af;text-align:center">strategy_lab.py 실행 대기 (BT는 즉시, FWD/갭은 누적)</td></tr>');
}

// [§89] AI·탐색 작업 상태 — 데이터+로그 탭
function fillAIJobs(J){
  const rows=(J&&J.rows)||[];
  const badge={ok:['✅ 정상','#10b981'],run:['⏳ 진행 중','#38bdf8'],fail:['❌ 실패','#ef4444'],stale:['⚠ 오래됨','#fbbf24'],none:['— 없음','#64748b']};
  setHtml('ai-jobs-rows', rows.length?rows.map(r=>{ const b=badge[r.status]||badge.none;
    return `<tr><td style="font-weight:500">${_lcEsc(r.name)}</td>
      <td style="color:${b[1]};font-weight:600;white-space:nowrap">${b[0]}</td>
      <td class="r" style="font-size:12px;color:#cbd5e1">${_lcEsc(r.when||'-')}</td>
      <td class="r" style="font-size:12px;color:#94a3b8">${_lcEsc(r.took||'')}</td>
      <td style="font-size:12px;color:#cbd5e1"${r.log?` title="로그·위치: ${_lcEsc(r.log)}"`:''}>${_lcEsc(r.detail||'')}</td>
      <td class="r" style="font-size:12px;color:#94a3b8">${_lcEsc(r.next||'')}</td></tr>`;}).join('')
    :'<tr><td colspan="6" style="color:#9ca3af;text-align:center">상태를 읽지 못함</td></tr>');
  const bad=rows.filter(r=>r.status==='fail'||r.status==='stale').length;
  setHtml('ai-jobs-note', `${J&&J.now?'확인 '+_lcEsc(J.now)+' · ':''}내용 칸에 마우스를 올리면 로그 위치 · 실패하면 텔레그램(워치독)도 옴${bad?` · <span style="color:#fbbf24">점검 필요 ${bad}건</span>`:''}`);
}
function fillAIRegistry(reg){
  const rn=(reg&&reg.rows_new)||[];          // [§85] 개선 AI 학습 기록
  const n2=v=>(v===''||v==null)?'-':Number(v).toFixed(2);
  setHtml('ai-reg2-rows', rn.length?rn.map(r=>`<tr>
      <td class="r" style="font-size:12px;color:#cbd5e1">${r.trained||''}</td>
      <td class="r" style="font-size:12px;color:#94a3b8">${r.data_max||''}</td>
      <td class="r">${r.n_engines||''}</td><td class="r">${fmt(r.n_train)}</td>
      <td class="r ${clr(r.top2_ai)}" style="font-weight:700">${n2(r.top2_ai)}</td>
      <td class="r ${clr(r.top2_v2)}">${n2(r.top2_v2)}</td>
      <td class="r">${(r.dayic_ai===''||r.dayic_ai==null)?'-':Number(r.dayic_ai).toFixed(3)}</td>
      <td class="r" style="font-size:12px">${r.engines_better||'-'} · ${r.years_better||'-'}</td></tr>`).join('')
    :'<tr><td colspan="8" style="color:#9ca3af;text-align:center">아직 기록 없음 — python ai_model.py --train (일요일 AI 파이프라인이 자동)</td></tr>');
  const rows=(reg&&reg.rows)||[];
  setHtml('ai-reg-rows', rows.length?rows.map(r=>{
    const grp=String(r.groups||'').replace(/\\|/g,', ');
    const sp=r.spread_pp;
    const spc=(sp!==''&&sp!=null)?(Number(sp)>=3?'pos':(Number(sp)<0?'neg':'')):'';
    return `<tr>
      <td class="r" style="font-size:12px;color:#cbd5e1">${r.run_date||''}</td>
      <td style="font-size:12px;color:#94a3b8">${r.engine||''}</td>
      <td style="font-size:12px;color:#cbd5e1">${grp||'-'}</td>
      <td class="r" style="font-weight:500">${r.n_features||''}</td>
      <td class="r" style="font-weight:600;color:#38bdf8">${(r.test_auc!==''&&r.test_auc!=null)?Number(r.test_auc).toFixed(3):'-'}</td>
      <td class="r ${spc}" style="font-weight:700">${(sp!==''&&sp!=null)?((Number(sp)>=0?'+':'')+Number(sp).toFixed(2)):'-'}</td>
      <td class="r" style="font-weight:600">${(r.cv_best!==''&&r.cv_best!=null)?Number(r.cv_best).toFixed(2):'-'}</td>
      <td class="r" style="font-size:12px;color:#94a3b8">${fmt(r.train_n)}/${fmt(r.test_n)}</td></tr>`;
  }).join(''):'<tr><td colspan="8" style="color:#9ca3af;text-align:center">아직 기록 없음 &mdash; 다음 AI 학습 때부터 쌓입니다</td></tr>');
}

function fillAI(ai){
  const errBox=document.getElementById('ai-err-box');
  if(!ai){errBox.style.display='flex';errBox.textContent='AI 데이터 없음';return;}
  if(ai.error){errBox.style.display='flex';errBox.textContent='API 오류: '+ai.error;return;}
  errBox.style.display='none';
  const m=ai.model||{};                      // 옛 모델(접힌 칸)
  setTxt('ai-old-date', safe(m.last_trained,'-').slice(0,16));
  setTxt('ai-fc', safe(m.feature_count,'-'));
  const A=ai.ai_model||{};                   // [§85] 개선 AI
  const sg=v=>v==null?'-':((v>=0?'+':'')+Number(v).toFixed(2));
  if(A.missing||A.error){
    setTxt('ai-date','-'); setTxt('ai-age','-'); setTxt('ai-n','-'); setTxt('ai-lift','-'); setTxt('ai-better','-');
    setHtml('ai-note', `<span style="color:#fbbf24">${A.error?'개선 AI 읽기 실패: '+A.error:'개선 AI 모델 없음 — 데이터+로그 탭 [AI 학습] 또는 python ai_model.py --train'}</span>`);
    setHtml('ai-val-eng','<tr><td colspan="8" style="color:#9ca3af;text-align:center">모델 없음</td></tr>');
    setHtml('ai-imp','<tr><td colspan="4" style="color:#9ca3af">모델 없음</td></tr>');
  } else {
    const V=A.validation||{}, O=V.overall||{};
    setTxt('ai-date', safe(A.trained,'-'));
    setTxt('ai-age', A.age_days!=null?A.age_days+'일':'-');
    setTxt('ai-n', `${fmt(A.n_total)} (${(A.engines||[]).length})`);
    setHtml('ai-lift', O.ai!=null?`<span class="${clr(O.ai)}">${sg(O.ai)}</span> <span style="font-size:13px;color:#94a3b8">vs ${sg(O.v2)}%p</span>`:'-');
    setTxt('ai-better', O.engines_better?`${O.engines_better} · ${O.years_better}`:'-');
    setHtml('ai-note', `데이터 끝 ${_pbtD(A.data_max||'')} · AI 가상매매는 ${A.since?_pbtD(A.since):'-'} 신호부터 이 점수로 순위 · 점수는 그 전략 과거 신호 대비 분위라 전략끼리 비교 가능 · 모델에 없는 전략은 점수 없음(강도 v2/v1 은 그대로)`
      +(V.from?` · 검증 ${V.from}~${V.to}년, 전략·날짜 ${fmt(V.n_cells)}칸`:''));
    const E=(V.engines||[]);
    setHtml('ai-val-eng', E.length?E.map(r=>{const d=(r.ai!=null&&r.v2!=null)?r.ai-r.v2:null; return `<tr>
      <td style="font-weight:500">${r.engine}</td>
      <td class="r ${clr(r.ai)}" style="font-weight:700">${sg(r.ai)}</td><td class="r ${clr(r.v2)}">${sg(r.v2)}</td>
      <td class="r ${clr(d)}" style="font-weight:600">${sg(d)}</td>
      <td class="r">${r.ai_ic==null?'-':Number(r.ai_ic).toFixed(3)}</td><td class="r">${r.v2_ic==null?'-':Number(r.v2_ic).toFixed(3)}</td>
      <td class="r" style="color:#94a3b8">${fmt(r.n)}</td><td class="r" style="color:#94a3b8">${fmt((A.n||{})[r.engine])}</td></tr>`;}).join('')
      :'<tr><td colspan="8" style="color:#9ca3af;text-align:center">검증 결과 없음(학습 때 --no-validate)</td></tr>');
    const Y=(V.years||[]);
    setHtml('ai-val-year', Y.length?'해별 상위 2개 효과(AI / v2, %p): '+Y.map(y=>`<b>${y.Y}</b> <span class="${clr(y.ai)}">${sg(y.ai)}</span> / <span class="${clr(y.v2)}">${sg(y.v2)}</span>`).join(' · '):'');
    const I=(A.importance||[]);
    setHtml('ai-imp', I.length?I.map(w=>`<tr><td style="font-family:'JetBrains Mono',monospace;font-size:13px;color:#93c5fd">${w.feat}</td>
      <td style="color:#cbd5e1;font-size:12px">${w.label||''}</td><td class="r" style="font-weight:600">${Number(w.share).toFixed(1)}%</td>
      <td><div style="display:inline-block;width:${Math.round(w.share*4)}px;height:8px;background:#38bdf8;border-radius:4px"></div></td></tr>`).join('')
      :'<tr><td colspan="4" style="color:#9ca3af">중요도 없음</td></tr>');
  }
  const ic=ai.ic||{};
  if(ic.weights&&ic.weights.length){
    setHtml('ai-ic', ic.weights.map(w=>{
      const bar=Math.round(Math.abs(w.ic)*100);
      const barHtml=`<div style="display:inline-block;width:${bar}px;height:8px;background:${w.ic>=0?'#10b981':'#ef4444'};border-radius:4px;box-shadow:0 1px 2px rgba(0,0,0,0.2)"></div>`;
      return `<tr><td style="font-family:'JetBrains Mono',monospace;font-size:13px;color:#93c5fd">${w.feat}</td>
        <td style="color:#cbd5e1;font-size:12px">${w.label||''}</td>
        <td class="r ${clr(w.ic)}" style="font-weight:600;font-size:14px">${w.ic>=0?'+':''}${w.ic}</td>
        <td>${barHtml}</td></tr>`;
    }).join(''));
  } else {
    setHtml('ai-ic',`<tr><td colspan="4" style="color:#ef4444">${ic.error||'IC 가중치 없음 — scipy 설치 필요: pip install scipy'}</td></tr>`);
  }
  const db=ai.db||{};
  setTxt('ai-db-info', db.size_mb?`stock.db: ${db.size_mb} MB`:(db.error||'DB 없음'));
  const dbTables=['korea_stocks','usa_stocks','supply_demand','macro_indicators','credit_balance','news'];
  setHtml('ai-db-rows', dbTables.map(t=>{
    const info=db[t]||{};
    return `<tr><td style="font-weight:500">${t}</td><td class="r">${fmt(info.count)}</td><td class="r" style="font-size:12px;color:#94a3b8">${safe(info.latest,'-')}</td></tr>`;
  }).join(''));
  const news=ai.news||{};
  const sent=news.sentiment||{};
  setTxt('ai-news-pos', safe(sent.positive,'0'));
  setTxt('ai-news-neg', safe(sent.negative,'0'));
  setTxt('ai-news-neu', safe(sent.neutral,'0'));
  setTxt('ai-news-tot', safe(news.week_total,'0'));
  setHtml('ai-news-rows', (news.recent||[]).map(r=>{
    const sc=r.sentiment||'';
    const cls=sc==='positive'?'pos':sc==='negative'?'neg':'neu';
    const bgCls=sc==='positive'?'rgba(16,185,129,0.1)':sc==='negative'?'rgba(239,68,68,0.1)':'rgba(148,163,184,0.1)';
    return `<tr><td style="font-size:12px;font-weight:600;color:#93c5fd">${r.ticker||''}</td>
      <td style="font-size:13px;color:#e2e8f0;line-height:1.4">${r.title||''}</td>
      <td class="${cls}" style="font-size:12px;font-weight:600;"><span style="background:${bgCls};padding:2px 8px;border-radius:4px">${sc}</span></td>
      <td class="r" style="font-size:12px;color:#94a3b8">${r.date||''}</td>
      <td style="font-size:12px;color:#94a3b8">${r.source||''}</td></tr>`;
  }).join(''));
}

// [§116] 분석 기록 — 데이터+로그 탭
function loadAnalysisNotes(){
  return fetch('/api/analysis_notes').then(r=>r.json()).then(d=>{
    const ns=d.notes||[];
    setHtml('an-rows', ns.length?ns.map(n=>`<tr style="cursor:pointer" onclick="openAnalysisNote('${encodeURIComponent(n.name)}')" title="${_lcEsc(n.name)} · ${n.kb}KB">
      <td style="font-size:12px;color:#cbd5e1;white-space:nowrap">${_lcEsc(n.mtime)}</td>
      <td style="font-weight:600">${_lcEsc(n.title)}</td>
      <td style="font-size:12px;color:#94a3b8">${_lcEsc(n.summary||'')}</td></tr>`).join('')
      :'<tr><td colspan="3" style="color:#9ca3af;text-align:center">아직 기록 없음 (analysis/*.md)</td></tr>');
  }).catch(()=>setHtml('an-rows','<tr><td colspan="3" style="color:#ef4444;text-align:center">목록을 읽지 못함</td></tr>'));
}
function openAnalysisNote(enc){
  const el=document.getElementById('an-body'); if(!el) return;
  if(el.dataset.open===enc && el.style.display!=='none'){ el.style.display='none'; return; }
  el.dataset.open=enc; el.style.display=''; el.textContent='불러오는 중...';
  fetch('/api/analysis_note/'+enc).then(r=>r.json()).then(d=>{ el.textContent=d.content||('(빈 파일)'+(d.error?' '+d.error:'')); el.scrollTop=0; })
    .catch(e=>{ el.textContent='로드 실패: '+e.message; });
}
function refreshLogFiles(keepSel){
  return fetch('/api/logfiles').then(r=>r.json()).then(d=>{
    const sel=document.getElementById('logfile-select'); if(!sel) return d;
    const cur=keepSel||sel.value;
    sel.innerHTML=(d.files||[]).map(f=>`<option value="${f.name}">${f.name} (${f.kb}KB · ${f.mtime})</option>`).join('');
    if(cur && [...sel.options].some(o=>o.value===cur)) sel.value=cur;
    return d;
  }).catch(()=>{});
}
function loadLogFile(){
  const sel=document.getElementById('logfile-select'); if(!sel||!sel.value) return;
  const el=document.getElementById('logfile-content'), info=document.getElementById('logfile-info');
  if(el) el.textContent='불러오는 중...';
  fetch('/api/logfile/'+encodeURIComponent(sel.value)).then(r=>r.json()).then(d=>{
    if(el){ el.textContent=d.content||('(빈 파일)'+(d.error?' '+d.error:'')); el.scrollTop=el.scrollHeight; }
    if(info) info.textContent=d.kb?d.kb+'KB':'';
  }).catch(e=>{ if(el) el.textContent='로드 실패: '+e.message; });
}

// 주의: 브라우저 confirm() 모달은 '추가 대화상자 표시 차단'(반복 시 크롬/엣지가 제안)에
// 걸리면 아무것도 안 띄우고 즉시 false 를 반환 → 버튼이 죽은 것처럼 보인다
// (2026-07-17 실사례: 수동키 무반응 신고 — 서버 로그엔 요청 자체가 없었음).
// 모달 없이 버튼을 3초간 '한번 더 클릭' 상태로 무장시키는 방식으로 교체.
const _armTimers={};
function runTask(task, label, reloadMs){
  const btn=(typeof event!=='undefined'&&event)?event.target:null;
  if(btn && !btn.dataset.armed){
    btn.dataset.armed='1'; btn.dataset.orig=btn.textContent;
    btn.textContent='한번 더 클릭=실행'; btn.style.background='#f59e0b'; btn.style.color='#0b0f19';
    _armTimers[task]=setTimeout(()=>{ delete btn.dataset.armed;
      btn.textContent=btn.dataset.orig; btn.style.background=''; btn.style.color=''; },3000);
    return;
  }
  if(btn){ clearTimeout(_armTimers[task]); delete btn.dataset.armed;
    btn.textContent=btn.dataset.orig||btn.textContent; btn.style.background=''; btn.style.color=''; }
  const el=document.getElementById('run-status');
  if(el) el.innerHTML=`<span style="color:#38bdf8">${label} 시작 요청 중...</span>`;
  fetch('/api/run/'+task,{method:'POST',headers:{'X-Dashboard-Action':'1'}}).then(r=>r.json()).then(d=>{
    if(el) el.innerHTML=`<span style="${d.ok?'color:#10b981':'color:#ef4444'}">[${label}] ${d.msg||(d.ok?'시작됨':'실패')}</span> <span style="color:#64748b;font-size:11px">(${new Date().toLocaleTimeString()})</span>`;
    if(d.ok){ setTimeout(()=>{ refreshLogFiles('run_'+task+'.log').then(()=>loadLogFile()); }, 2000); }
    if(reloadMs && d.ok){ if(el) el.innerHTML+=` <span style="color:#94a3b8">— ${(reloadMs/1000)}초 후 갱신</span>`; setTimeout(()=>load(), reloadMs); }
  }).catch(e=>{ if(el) el.innerHTML=`<span style="color:#ef4444">[${label}] 오류: ${e.message}</span>`; });
}

// [§109] 본계좌 수동 실행 — 지금 모드(실주문/드라이런/꺼짐)를 읽어 확인창에 보여 주고, 확인해야 보낸다(두 번 클릭 대신 확인창).
async function realRunTask(task, label, reloadMs){
  const el=document.getElementById('run-status');
  let m=null;
  try{ const R=await fetch('/api/real').then(r=>r.json()); m=(R&&R.mode)||null; }catch(e){}
  const mode=(m&&m.mode)||'?';
  if(task!=='real_status'){
    if(mode==='off'){ if(el) el.innerHTML=`<span style="color:#ef4444">[${label}] 본계좌 모드가 '꺼짐'이라 실행해도 아무것도 안 합니다 — 본계좌 탭에서 모드를 먼저 켜세요</span>`; return; }
    const what=task==='real_signal_check'
      ?'· 주문은 내지 않습니다\\n· 지금 본계좌 설정으로 오늘 신호를 다시 만들고(새 전략·빠진 신호만 추가)\\n· 지금 [본계좌 매수]를 누르면 살 종목을 계산해 텔레그램·로그로 보여 줍니다(1~3분)\\n· 확인 뒤 [본계좌 매수]를 누르세요'
      :task==='real_buy'
      ?'· 오늘 신호 중 아직 안 산 종목만 삽니다(오늘 이미 산 종목은 다시 안 삼)\\n· 금액 = 주문가능 현금 ÷ 남은 빈 칸, 지정가 = 전일 종가 +6호가\\n· 지금 가격이 그보다 높으면 체결 안 되고 미체결로 남음(내려오면 체결, 장 마감 때 자동 취소)\\n· 매수 전 일일 손실 한도 점검'
      :'· 만기·손절·급락 대상만 시장가로 팝니다(프로그램이 산 종목만, 오늘 판 종목은 다시 안 팜)';
    const head=mode==='live'?'⚠ 본계좌 [실주문 중] — 실제 돈으로 주문합니다.':(mode==='dryrun'?'본계좌 [드라이런] — 주문은 안 내고 냈을 주문만 기록합니다.':'본계좌 모드를 읽지 못했습니다(주문은 모드대로).');
    if(!window.confirm(head+'\\n\\n['+label+']\\n'+what+'\\n\\n계속할까요?')) { if(el) el.innerHTML=`<span style="color:#94a3b8">[${label}] 취소함</span>`; return; }
  }
  if(el) el.innerHTML=`<span style="color:#38bdf8">${label} 시작 요청 중...</span>`;
  try{
    const d=await fetch('/api/run/'+task,{method:'POST',headers:{'X-Dashboard-Action':'1'}}).then(r=>r.json());
    if(el) el.innerHTML=`<span style="${d.ok?'color:#10b981':'color:#ef4444'}">[${label}${task==='real_status'?'':' · '+((m&&m.label)||mode)}] ${d.msg||(d.ok?'시작됨':'실패')}</span> <span style="color:#64748b;font-size:11px">(${new Date().toLocaleTimeString()})</span>`;
    if(d.ok){ setTimeout(()=>{ refreshLogFiles('run_'+task+'.log').then(()=>loadLogFile()); }, 2000); }
    if(reloadMs && d.ok) setTimeout(()=>load(), reloadMs);
  }catch(e){ if(el) el.innerHTML=`<span style="color:#ef4444">[${label}] 오류: ${e.message}</span>`; }
}

function fillLogs(logs, files){
  const schEl=document.getElementById('log-sch');
  const liveEl=document.getElementById('log-live');
  if(schEl) schEl.textContent=(logs&&logs.sch)||'(수집 로그 없음)';
  if(liveEl) liveEl.textContent=(logs&&logs.live)||'(페이퍼 로그 없음)';
  setHtml('dl-files', (files||[]).map(f=>{
    const ok=f.exists===true||f.exists===undefined;
    const cls=ok?'file-ok':'file-err';
    return `<tr>
      <td style="font-family:'JetBrains Mono',monospace;font-size:13px;color:#93c5fd">${f.name||''}</td>
      <td class="r" style="color:#94a3b8;font-weight:500">${f.size_kb||f.size_mb||'?'}${f.size_mb?'MB':'KB'}</td>
      <td style="font-size:12px;color:#cbd5e1">${f.mtime||''}</td>
      <td class="${cls}" style="font-size:14px;font-weight:800">${ok?'✓':'✗'}</td></tr>`;
  }).join('')||'<tr><td colspan="4" style="color:#9ca3af;text-align:center">파일 목록 없음</td></tr>');
}

let _lastData=null;
async function load(){
  const ts=document.getElementById('ts');
  if(ts)ts.textContent='갱신 중...';
  let d=null;
  try{ d=await fetch('/api/all').then(r=>r.json()); }
  catch(e){ if(ts)ts.textContent='로드 실패: '+e.message; return; }
  _lastData=d;
  if(ts)ts.textContent=d.ts||new Date().toLocaleString();
  const fb=document.getElementById('freshness-banner');
  if(fb){
    const hs=(d.health||[]);
    if(hs.length){
      const hasErr=hs.some(h=>h.sev==='err');
      fb.innerHTML='<div class="'+(hasErr?'fresh-err':'fresh-warn')+'" style="display:flex;align-items:center;gap:8px;background:'+(hasErr?'rgba(239,68,68,0.1)':'rgba(245,158,11,0.1)')+';padding:8px 20px;border-bottom:1px solid '+(hasErr?'rgba(239,68,68,0.3)':'rgba(245,158,11,0.3)')+'"><span style="font-size:16px">⚠</span> 점검 필요: '
        +hs.map((h,i)=>h.msg+(h.fix?`<a href="#" class="fix-link" title="데이터+로그 탭의 그 버튼으로 이동해 강조합니다(실행은 직접 누르세요)" onclick="goFix(${i});return false">→ ${_fixTxt(h.fix)}</a>`:'')).join(' &nbsp;|&nbsp; ')+'</div>';
    } else {
      fb.innerHTML='<div class="fresh-ok" style="display:flex;align-items:center;gap:8px;background:rgba(16,185,129,0.1);padding:8px 20px;border-bottom:1px solid rgba(16,185,129,0.3)"><span style="font-size:16px">✓</span> 시스템 정상 (테이블·신호 이상 없음)</div>';
    }
  }
  const _r=(fn,...a)=>{try{fn(...a);}catch(e){console.error('[dashboard] render 오류 ('+fn.name+'):',e);}};
  _r(fillOverview, d.cheonok, d.ai, d.candidates);
  _r(fillCheonok, d.cheonok);
  _r(fillMock, d.mock, d.kis);
  _r(fillStrength, d.strength);
  _r(fillCutMonitor, d.cutmon);
  _r(fillAiPaper, d.ai_paper);
  _r(fillDiscPaper, d.ai_paper);   // [§180] 공시매매 탭
  _r(fillRunButtons, d);
  _r(fillBacktest, d.bt, d.sc);
  _r(fillLab, d.lab);
  _r(fillStrategyFull, d.sfull);
  _r(fillAI, d.ai);
  _r(fillAIRegistry, d.ai_registry);
  _r(fillAIJobs, d.ai_jobs);
  _r(fillLogs, d.logs, d.files);
  if(typeof realLoad==='function') realLoad();      // [§96] 본계좌 탭도 같은 주기로
}

// ── 표 정렬(헤더 클릭) ─────────────────────────────────────────────────────
// [2026-11-02 §95] 더블클릭 → **한 번 클릭**으로 통일(첫 클릭 오름차순 ▲, 다시 클릭 내림차순 ▼). 강도 기록 표의 별도 정렬(sortSt)도 이걸로 합침.
//   나중에 그려지는 표(완료 매매내역·기간 백테스트 결과)는 DYN_SORT_TBODIES — 그린 뒤 _tblReapply 로 정렬을 다시 건다.
//   정렬값: 칸에 data-v 가 있으면 그 값(숫자면 수치), 없으면 보이는 글자. data-pin 줄(예: 시장 기준 줄)은 맨 위 고정.
// [2026-08-09 신설] 천억이 활성신호 / 모의계좌 매매내역·보유포지션 표를 정렬 가능하게.
// 강도매매 표(sortSt)는 컬럼마다 onclick 을 배선하는 방식이라 표가 늘 때마다 손이 가서,
// 여기서는 '헤더 위치(index)로 DOM 행을 정렬'하는 범용 방식을 쓴다 — 새 표가 생겨도
// 아래 목록에 id 만 추가하면 된다.
// 대시보드는 5분마다 자동 재렌더(innerHTML 교체)되므로 MutationObserver 로 정렬을
// 다시 적용한다. 재적용이 또 관찰을 부르는 무한루프는 _tblSorting 플래그로 차단.
// 정렬·필터 대상 표(각 탭 주요 표). 새 표는 여기에 id 만 추가하면 된다.
const SORTABLE_TBODIES = [
  'ov-cand',                        // 개요: 오늘의 후보
  'ch-signals',                     // 천억이: 활성 신호
  'mock-pos','mock-orders','mock-stratperf',   // 모의계좌(키움)
  'kis-pos','kis-orders','kis-stratperf',      // 모의계좌(KIS)
  'st-rows','st-bystrat','ap-pos',  // 강도매매
  'sc-rows','bt-rows','lab-rows',   // 전략/백테스트/전략랩
  'sfull-rows',                     // [§95] 백테스트: 전체 전략 과거 백테스트
  'dl-files',                       // 데이터+로그: 파일 목록
];
const DYN_SORT_TBODIES = ['ap-trades-ai','ap-trades-strength','dp-trades-rows','dp-log-rows','dp-bystrat-rows','pbt-res-rows','ch-perf','uni-trades-rows'];   // [§95] 나중에 그려지는 표(정렬만) · [§98] 천억이 전략별 성과
// [2026-12-08] 위 목록에 없는 표도 **모두** 머리글 클릭 정렬(재현 요약·전략별·AI 기록·장중 지수·매매내역 펼침 표 …).
//   제외: 줄에 입력칸·선택칸이 있는 표(전략 순서·설정 편집 — 줄 순서가 곧 값) · <table data-nosort> · 머리글(thead) 없는 표.
//   id 없는 표는 '가장 가까운 id 있는 상자 + 그 안의 몇 번째 표'로 이름을 붙여, 다시 그려져도 정렬을 다시 건다.
function _tbSortable(tb){
  if(!tb||tb.tagName!=='TBODY') return false;
  if(tb.id&&(SORTABLE_TBODIES.includes(tb.id)||DYN_SORT_TBODIES.includes(tb.id))) return true;
  const tbl=tb.parentNode;
  if(!tbl||tbl.tagName!=='TABLE'||tbl.hasAttribute('data-nosort')||!tbl.tHead) return false;
  return !tb.querySelector('input,select,textarea');
}
function _tbId(tb){
  if(tb.id) return tb.id;
  const tbl=tb.parentNode, host=tbl.parentNode&&tbl.parentNode.closest?tbl.parentNode.closest('[id]'):null;
  const k=Array.prototype.indexOf.call((host||document).querySelectorAll('table'), tbl);
  tb.id=`autosort-${host?host.id:'doc'}-${k}`;
  return tb.id;
}
function _tbFind(id){
  let tb=document.getElementById(id);
  if(tb||!id.startsWith('autosort-')) return tb;
  const j=id.lastIndexOf('-'), hid=id.slice(9,j), k=Number(id.slice(j+1));
  const host=hid==='doc'?document:document.getElementById(hid); if(!host) return null;
  const tbl=host.querySelectorAll('table')[k]; tb=tbl&&tbl.tBodies[0];
  if(!tb||tb.id) return null;
  tb.id=id; return tb;
}
const _tblSort = {};      // tbodyId -> {idx, asc}
const _tblFilter = {};    // tbodyId -> 소문자 검색어
let _tblSorting = false;

function _cellKey(td){
  const dv=(td&&td.dataset)?td.dataset.v:undefined;      // [§95] 칸에 적은 정렬값 우선(글자에 아이콘·괄호가 섞인 칸)
  if(dv!==undefined){ const x=Number(dv); return (dv!==''&&!isNaN(x))?{n:x,s:dv}:{n:null,s:dv}; }
  const t=(td?td.textContent:'').trim();
  if(!t||t==='-') return {n:null,s:''};
  // "1,234" "+5.20%" "-12,345원" "6.11" 같은 표기를 숫자로 인식(빈칸·기호 제거)
  const c=t.replace(/[,\\s원주%]/g,'').replace(/^\\+/,'');
  const n=Number(c);
  return (c!==''&&!isNaN(n))?{n:n,s:t}:{n:null,s:t};
}

function _applyTblSort(id){
  const st=_tblSort[id]; if(!st) return;
  const tb=_tbFind(id); if(!tb) return;
  const rows=Array.from(tb.children).filter(r=>r.tagName==='TR'&&r.children.length>st.idx&&!r.dataset.pin);
  if(rows.length<2) return;   // '데이터 없음' 안내행(colspan)은 자동 제외됨
  const orig=rows.slice();
  rows.sort((a,b)=>{
    const A=_cellKey(a.children[st.idx]), B=_cellKey(b.children[st.idx]);
    let c;
    if(A.n!==null&&B.n!==null) c=A.n-B.n;                 // 숫자는 수치 비교
    else if(A.n!==null) return -1;                         // 숫자는 늘 빈값·글자보다 앞(오름·내림 무관 — [§95] 내림차순에서 빈칸이 맨 위로 오던 것 수정)
    else if(B.n!==null) return 1;
    else if(!A.s!==!B.s) return A.s?-1:1;                  // 빈칸은 늘 맨 뒤
    else c=A.s.localeCompare(B.s,'ko');                    // 한글 사전순
    return st.asc?c:-c;
  });
  // 이미 정렬된 상태면 DOM 을 건드리지 않는다 — MutationObserver 콜백은 '비동기'라
  // 아래 _tblSorting 플래그만으로는 재귀를 막지 못한다(플래그가 false 로 돌아간 뒤
  // 콜백이 실행 → 다시 정렬 → 또 콜백 … 무한루프로 탭이 멈춤. 2026-08-09 실측).
  // 순서 변화가 없으면 변이도 없으므로 이 조건이 루프의 종료점이 된다.
  if(rows.every((r,i)=>r===orig[i])) return;
  _tblSorting=true;
  rows.forEach(r=>tb.appendChild(r));
  // [2026-12-07] 펼침 행(천억이 탭 전략 매매내역)은 정렬 뒤에도 자기 전략 바로 아래로
  Array.from(tb.children).filter(r=>r.dataset&&r.dataset.detailOf).forEach(d=>{
    const p=Array.from(tb.children).find(r=>r.dataset&&r.dataset.eng===d.dataset.detailOf); if(p) p.after(d); });
  _tblSorting=false;
}

function _markTblHeaders(tbl,id){
  // [§95] 머리글 안의 설명(마우스오버 span 등)을 지우지 않게 ▲▼ 는 작은 span 으로 붙였다 뗀다
  const st=_tblSort[id];
  tbl.querySelectorAll('thead th').forEach((th,i)=>{
    let m=th.querySelector('.sort-mark');
    const want=(st&&st.idx===i)?(st.asc?' ▲':' ▼'):'';
    if(!m&&!want) return;
    if(!m){ m=document.createElement('span'); m.className='sort-mark'; th.appendChild(m); }
    if(m.textContent!==want) m.textContent=want;   // 같은 글자를 다시 쓰면 변이 감시가 또 돈다
  });
}

function _tblClick(th){
  const tbl=th.closest('table'); const tb=tbl?tbl.tBodies[0]:null;
  if(!_tbSortable(tb)) return;
  const id=_tbId(tb);
  const i=Array.prototype.indexOf.call(th.parentNode.children, th);
  const cur=_tblSort[id];
  _tblSort[id]=(cur&&cur.idx===i)?{idx:i,asc:!cur.asc}:{idx:i,asc:true};
  _markTblHeaders(tbl,id);
  _applyTblSort(id);
}
// 한 곳에서 받는다(위임) — 나중에 그려지는 표도 따로 배선할 필요 없음. 머리글 안 링크·버튼·입력은 그대로 둔다.
document.addEventListener('click',e=>{
  const t=e.target; if(!t||!t.closest) return;
  const th=t.closest('thead th'); if(!th || t.closest('a,button,input,select')) return;
  _tblClick(th);
});
// 표를 새로 그린 뒤 정렬·표시를 다시 건다(나중에 그려지는 표용)
function _tblReapply(ids){
  ids.forEach(id=>{ const tb=_tbFind(id); if(!tb||!_tblSort[id]) return;
    _markTblHeaders(tb.closest('table'),id); _applyTblSort(id); });
}
// [2026-12-08] 어느 표든 다시 그려지면(5분 자동 갱신·필터·펼침) 걸어 둔 정렬을 다시 건다 + 새 표 머리글에 손가락 커서·안내.
//   변이가 몰려도 한 번만(80ms 모아서). 정렬·표시는 바뀐 게 없으면 DOM 을 건드리지 않으므로 감시가 다시 돌지 않는다.
function _tblHints(){
  document.querySelectorAll('table').forEach(tbl=>{
    const th0=tbl.tHead&&tbl.tHead.querySelector('th'); if(!th0||th0.dataset.sh) return;
    if(!_tbSortable(tbl.tBodies[0])) return;
    tbl.tHead.querySelectorAll('th').forEach(th=>{ th.dataset.sh='1'; th.style.cursor='pointer';
      const hint='클릭: 오름차순 정렬 (한 번 더: 내림차순)';
      if(!(th.title||'').includes(hint)) th.title=(th.title?th.title+' · ':'')+hint; });
  });
}
// [2026-12-08] 지표 설명 — 대시보드 어디든 머리글·카드 이름이 CAGR / MDD / 샤프 이면 마우스를 올렸을 때 뜻을 보여 준다.
//   기간 백테스트의 설명(_PBT_TIPS)과 같은 문구·같은 말풍선(pbt-tip). 이미 설명이 붙은 곳은 건드리지 않는다.
//   정렬 안내(title)가 있던 머리글은 말풍선 끝 줄로 옮긴다(기본 툴팁과 두 개가 겹쳐 뜨지 않게).
const _METRIC_TIP_RULES=[[/CAGR/i,'cagr'],[/MDD|최대\\s*낙폭/i,'mdd'],[/샤프|sharpe/i,'sharpe']];
function _metricTips(){
  if(typeof _PBT_TIPS==='undefined') return;
  document.querySelectorAll('th, .stat .l').forEach(el=>{
    if(el.dataset.mt){                     // 정렬 안내가 나중에 붙었으면 말풍선으로 옮긴다
      if(el.title){ const t=el.getAttribute('data-tip')||''; if(!t.includes(el.title)) el.setAttribute('data-tip',t+'|'+el.title); el.removeAttribute('title'); }
      return; }
    if(el.classList.contains('pbt-tip')||el.querySelector('.pbt-tip')) return;
    const txt=(el.textContent||'').replace(/[▲▼]/g,'').trim(); if(!txt||txt.length>24) return;
    const hit=_METRIC_TIP_RULES.find(([re])=>re.test(txt)); if(!hit) return;
    el.dataset.mt='1';
    let tip=_PBT_TIPS[hit[1]]||''; if(!tip) return;
    if(/최근\\s*2년/.test(txt)) tip+='|이 칸은 최근 2년만으로 계산한 값(과거에만 좋았던 전략 가려내기)';
    if(/슬롯/.test(txt)) tip+='|이 칸은 칸 제약(같은 날 점수 높은 순)으로 실제 담긴 매매만의 자본곡선 기준';
    if(el.title){ tip+='|'+el.title; el.removeAttribute('title'); }
    el.classList.add('pbt-tip'); el.setAttribute('data-tip',tip);
  });
}
let _tblObsT=null;
function _tblWatchAll(){
  if(!window.MutationObserver||!document.body) return;
  new MutationObserver(()=>{
    if(_tblSorting||_tblObsT) return;
    _tblObsT=setTimeout(()=>{ _tblObsT=null;
      Object.keys(_tblSort).forEach(id=>{ const tb=_tbFind(id); if(!tb) return; _markTblHeaders(tb.closest('table'),id); _applyTblSort(id); });
      _tblHints();
      _metricTips();
    },80);
  }).observe(document.body,{childList:true,subtree:true});
  _tblHints();
  if(typeof _pbtTipInit==='function') _pbtTipInit();   // [2026-12-08] 말풍선은 백테스트 탭을 안 열어도 어디서나
  _metricTips();
}
if(document.readyState==='loading') document.addEventListener('DOMContentLoaded',_tblWatchAll); else _tblWatchAll();

// ── 필터: 표 위 검색창으로 행 숨기기(정렬과 독립적으로 동작) ──
function _applyTblFilter(id){
  const q=_tblFilter[id]||'';
  const tb=document.getElementById(id); if(!tb) return;
  let shown=0, total=0;
  Array.from(tb.children).forEach(r=>{
    if(r.tagName!=='TR') return;
    if(r.children.length<=1) return;          // '데이터 없음' 안내행(colspan)은 대상 아님
    total++;
    const hit=!q||r.textContent.toLowerCase().includes(q);
    r.style.display=hit?'':'none';            // 숨김만 — 정렬 로직은 그대로 유지됨
    if(hit) shown++;
  });
  const cnt=document.getElementById('cnt-'+id);
  if(cnt){
    if(!q){ cnt.textContent=total?`${total}행`:''; cnt.className='tblfilter-cnt'; }
    else { cnt.textContent=`${shown} / ${total}행 일치`;
           cnt.className='tblfilter-cnt'+(shown?' hit':''); }
  }
}

function initTableSort(){
  SORTABLE_TBODIES.forEach(id=>{
    const tb=document.getElementById(id); if(!tb) return;
    const tbl=tb.closest('table'); if(!tbl) return;

    // ① 머리글 클릭 정렬(처리는 위 document 클릭 위임) — 여기선 손가락 커서·안내만
    tbl.querySelectorAll('thead th').forEach(th=>{
      th.style.cursor='pointer';
      const hint='클릭: 오름차순 정렬 (한 번 더: 내림차순)';
      if(!(th.title||'').includes(hint)) th.title=(th.title?th.title+' · ':'')+hint;
    });

    // ② 표 위에 필터 입력창 자동 삽입(HTML 수정 없이 모든 대상 표에 동일 적용)
    if(!document.getElementById('flt-'+id)){
      const wrap=document.createElement('div');
      wrap.className='tblfilter-wrap';
      const inp=document.createElement('input');
      inp.type='search'; inp.className='tblfilter'; inp.id='flt-'+id;
      inp.placeholder='필터 — 종목·전략·사유 등 아무 글자';
      inp.autocomplete='off';
      const cnt=document.createElement('span');
      cnt.className='tblfilter-cnt'; cnt.id='cnt-'+id;
      wrap.appendChild(inp); wrap.appendChild(cnt);
      tbl.parentNode.insertBefore(wrap, tbl);
      inp.addEventListener('input',()=>{
        _tblFilter[id]=inp.value.trim().toLowerCase();
        _applyTblFilter(id);
      });
    }

    // ③ 자동 재렌더(5분) 후 정렬·필터 재적용
    new MutationObserver(()=>{
      if(_tblSorting) return;
      if(_tblSort[id]) _applyTblSort(id);
      _applyTblFilter(id);     // 필터는 표시 상태라 항상 재적용(행 수 표시 갱신 포함)
    }).observe(tb,{childList:true});
  });
}

// ══ 2026-10-21 모의매매 전략 설정 — 모의계좌 탭·강도매매 탭(같은 편집기) ══
let _lc=null, _lcDraft=null;
const _LC_BOX=['lc-mock'];   // [2026-10-22] 강도매매 탭은 AI·강도 가상매매 설정(vc-strength)으로 바뀜
const _lcEsc=v=>String(v==null?'':v).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
async function lcLoad(){
  try{ _lc=await fetch('/api/live_config').then(r=>r.json()); }
  catch(e){ _LC_BOX.forEach(id=>setHtml(id,`<span style="color:#ef4444">설정 로드 실패: ${_lcEsc(e.message)}</span>`)); return; }
  _lcDraft=JSON.parse(JSON.stringify(_lc.config.accounts));
  lcRender();
}
// [§108] 잠금(거래일 08:30~09:30·15:00~15:40, §131) 표시가 낮에 연 화면에 그대로 남아 저녁에도 저장 버튼이 꺼져 있던 문제 —
//   1분마다(화면이 보일 때) 잠금 상태만 다시 읽는다. 고치던 값(_lcDraft)은 그대로 둔다.
async function lcLockRefresh(){
  if(!_lc) return;
  try{ const d=await fetch('/api/live_config').then(r=>r.json());
    if(d&&d.ok&&(!!d.locked!==!!_lc.locked||d.lock_msg!==_lc.lock_msg)){ _lc.locked=d.locked; _lc.lock_msg=d.lock_msg; lcRender(); } }catch(e){}
}
setInterval(()=>{ if(document.visibilityState==='visible') lcLockRefresh(); }, 60_000);
document.addEventListener('visibilitychange',()=>{ if(document.visibilityState==='visible') lcLockRefresh(); });
function _lcEng(name){ return ((_lc&&_lc.engines)||[]).find(e=>e.engine===name)||{}; }
// [2026-10-23] 전략 고르기 목록은 알파벳순(대소문자 무시) — 엔진 정의 순서는 계열이 섞여 찾기 어려움
function _lcSorted(){ return ((_lc&&_lc.engines)||[]).slice().sort((x,y)=>x.engine.localeCompare(y.engine,'en',{sensitivity:'base',numeric:true})); }
function lcRender(){
  if(!_lc) return;
  const L=_lc, D=_lcDraft;
  const inp='background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:6px;padding:3px 5px';
  const opts=sel=>_lcSorted().map(e=>`<option value="${_lcEsc(e.engine)}"${e.engine===sel?' selected':''}>${_lcEsc(e.engine)} — ${_lcEsc(e.title)}</option>`).join('');
  const card=a=>{
    const A=D[a], tot=A.strategies.reduce((t,s)=>t+(Number(s.slots)||0),0);
    const _R=a==='kiwoom_real';
    const rows=A.strategies.map((s,i)=>{ const e=_lcEng(s.engine);
      const sv=_R?(s.score||A.strength_version||'v2'):(A.strength_version||'v2');      // [§96.9] 그 전략 점수 방식
      const dTh=(_R&&sv==='ai')?(A.min_ai??5):A.min_strength;                         // 비운 기준 칸이 쓰는 기본값
      const MTL={v2:'💪 강도매매(v2)',v1:'💪 강도매매(v1)',ai:'🤖 AI매매'};
      return `<tr>
        <td style="white-space:nowrap">${i+1}
          <button class="runbtn" style="padding:0 6px" title="위로(먼저 슬롯을 채움)" onclick="lcMove('${a}',${i},-1)">▲</button>
          <button class="runbtn" style="padding:0 6px" title="아래로" onclick="lcMove('${a}',${i},1)">▼</button></td>
        <td><select style="${inp};max-width:330px"${_R&&_lcComboTip(s,e)?` title="${_lcEsc(_lcComboTip(s,e))}"`:''} onchange="lcSet('${a}',${i},'engine',this.value)">${opts(s.engine)}</select>
          ${_R?_lcComboBadge(s,e):''}
          ${e.note?`<div style="color:#fbbf24;font-size:11px;max-width:340px">⚠ ${_lcEsc(e.note)}</div>`:''}
          ${sv==='v2'?((L.v2_models||{})[s.engine]?`<div style="color:#64748b;font-size:11px">v2 모델: ${_lcEsc(L.v2_models[s.engine].trained)} · 학습 ${L.v2_models[s.engine].n}건 · 지표 ${L.v2_models[s.engine].n_ic}개</div>`
            :'<div style="color:#fbbf24;font-size:11px">v2 모델 없음 — 저장하면 학습(1~3분), 그 전엔 v1 점수로 대체</div>'):''}
          ${_R?_lcRecoHtml(a,i,s,e):''}
          ${sv==='ai'?((L.ai_engines||[]).includes(s.engine)?`<div style="color:#64748b;font-size:11px">개선 AI 모델 포함(학습 ${_lcEsc(L.ai_trained||'')})</div>`
            :'<div style="color:#fbbf24;font-size:11px">개선 AI 모델에 없음 — 저장하면 AI 재학습(수 분), 그 전엔 점수 없음(면제가 아니면 안 삼)</div>'):''}</td>
        <td>${A.slot_mode==='pool'?'<span style="color:#64748b;font-size:11px" title="칸 없음 모드 — 전략별 칸 수는 쓰지 않음">공유</span>':`<input type="number" min="1" max="10" step="1" value="${s.slots}" style="${inp};width:52px" onchange="lcSet('${a}',${i},'slots',this.value)">`}</td>
        <td style="text-align:center"><input type="checkbox" ${s.exempt?'checked':''} onchange="lcSet('${a}',${i},'exempt',this.checked)" title="체크하면 강도 기준과 상관없이 삼(후보가 많으면 강도 높은 순)"></td>
        ${_R?`<td><select style="${inp};font-size:12px;font-weight:600;border-color:#fcd34d" title="[§96.9] 이 전략의 매매 방식 — 강도매매: 강도 점수로 거르고 고름 / AI매매: 개선 AI 점수(5 = 그 전략 평균)로. 바꾸면 오른쪽 점수 칸이 비워짐(척도가 달라서 — 새 방식 기준으로 다시 넣기)" onchange="lcSet('${a}',${i},'score',this.value)">
            ${['v2','v1','ai'].map(k=>`<option value="${k}"${sv===k?' selected':''}>${MTL[k]}</option>`).join('')}</select></td>`:''}
        <td>${s.exempt?'<span style="color:#64748b;font-size:11px">면제</span>':`<input type="number" min="0" max="10" step="0.1" placeholder="${_R?'비우면 ':'기본 '}${dTh}" value="${s.min_strength==null?'':s.min_strength}" style="${inp};width:70px${s.min_strength!=null?';border-color:#38bdf8':''}" title="이 전략 ${sv==='ai'?'AI':'강도'} 점수 기준(이 점수 이상만 삼) — 비우면 ${dTh}" onchange="lcSet('${a}',${i},'min_strength',this.value)">`}</td>
        <td><input type="number" step="1" min="-50" max="-1" placeholder="없음" value="${s.stop==null?'':s.stop}" style="${inp};width:64px" onchange="lcSet('${a}',${i},'stop',this.value)"></td>
        <td><input type="number" step="1" min="1" max="300" placeholder="없음" value="${s.take==null?'':s.take}" style="${inp};width:64px" onchange="lcSet('${a}',${i},'take',this.value)"></td>
        <td style="text-align:center"><input type="checkbox" ${s.skip_limitup?'checked':''} onchange="lcSet('${a}',${i},'skip_limitup',this.checked)" title="체크하면 신호일 상한가 마감 종목의 이 전략 신호는 사지 않음"></td>
        ${a==='kiwoom_real'?`<td><input type="number" min="100000" step="100000" placeholder="균등" value="${s.cap==null?'':s.cap}" style="${inp};width:110px${s.cap!=null?';border-color:#38bdf8':''}" title="이 전략에 넣을 총액 상한(원) — 비우면 주문가능금액 ÷ 남은 빈 칸(균등). 넣으면 (상한 − 이미 산 금액) ÷ 이 전략 남은 빈 칸" onchange="lcSet('${a}',${i},'cap',this.value)"></td>`:''}
        ${_R?`<td><input type="number" min="1" max="120" step="1" placeholder="${e.holding??20}" value="${s.holding??''}" style="${inp};width:56px${(s.holding!=null&&s.holding!==e.holding)?';border-color:#38bdf8':''}" title="본계좌 보유일(영업일, 진입일 포함) — 비우면 백테스트 기본 ${e.holding??20}일. 바꾸면 그 뒤 새로 사는 종목부터 적용(이미 산 종목은 산 때 보유일대로)" onchange="lcSet('${a}',${i},'holding',this.value)">일</td>`
          :`<td style="color:#94a3b8">${e.holding??s.holding}일</td>`}
        <td><button class="runbtn" style="padding:0 7px" title="빼기" onclick="lcDel('${a}',${i})">✕</button></td></tr>`; }).join('');
    const _kw=(a==='kiwoom'||a==='kiwoom_real');   // [§96] 본계좌도 키움 트레이더 규칙
    const stopSem=_kw?'15:21 평가손익 판정 → 마감 동시호가 매도':'전일 종가 판정 → 다음날 09:01 시가 매도';
    const takeSem=_kw?'매일 아침 장중 지정가(닿으면 그 가격)':'전일 종가 판정 → 다음날 09:01 시가 매도';
    const realRow=a!=='kiwoom_real'?'':`<div style="display:flex;gap:10px;align-items:center;margin-top:8px;flex-wrap:wrap;font-size:13px;color:#cbd5e1">
        <label title="프로그램이 산 종목들의 오늘 손익(전일 종가 대비, 오늘 산 건 매입가 대비)이 이 금액 이상 손실이면 신규 매수를 멈춥니다(매도는 계속) — 09:00·15:21 에 판정, 비우면 끔">일일 손실 한도
          <input type="number" min="${(L.loss_limit_range||[10000])[0]}" step="10000" placeholder="없음" value="${A.daily_loss_limit==null?'':A.daily_loss_limit}" style="${inp};width:120px" onchange="lcSetAcc('${a}','daily_loss_limit',this.value)">원</label>
        <select style="${inp};font-size:12px" title="한도에 닿았을 때" onchange="lcSetAcc('${a}','loss_action',this.value)">${Object.entries(L.loss_actions||{}).map(([k,v])=>`<option value="${k}"${(A.loss_action||'halt')===k?' selected':''}>${_lcEsc(v)}</option>`).join('')}</select>
        ${A.mirror?'<span style="color:#fbbf24;font-size:12px">아직 저장 전 — 키움 안C(모의) 설정을 그대로 따르는 중</span>':''}</div>`;
    return `<div style="flex:1;min-width:560px;background:#0f172a;border:1px solid #1e293b;border-radius:10px;padding:10px 12px">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
        <b style="font-size:14px">${_lcEsc(L.config.accounts[a].label)}</b>
        ${a==='kiwoom_real'?`<span style="font-size:12px;color:#fcd34d">매매 방식·점수는 전략마다 아래 표에서 고릅니다(점수 칸을 비우면 강도 ${A.min_strength} / AI ${A.min_ai??5})</span>`
        :`<label style="font-size:13px;color:#cbd5e1" title="전략별 칸을 비운 전략에 쓰는 기본값">기본 강도 기준 ≥
          <input type="number" min="0" max="10" step="0.1" value="${A.min_strength}" style="${inp};width:62px" onchange="lcSetAcc('${a}','min_strength',this.value)"></label>`}
        <select style="${inp};font-size:12px${a==='kiwoom_real'?';display:none':''}" title="v1: 라이브 6전략 공통 가중치(종전) / v2: 전략마다 자기 과거 매매로 학습(방향이 해마다 유지된 지표만·시장 지표 제외, §62). v2 권장 기준 5.5${a==='kiwoom_real'?' / 개선 AI(본계좌만): 강도매매 탭 AI 포트와 같은 점수(0~10, 5 = 그 전략 평균) — 11-02 부터 쓰여 실전 기록이 아직 짧음':''}" onchange="lcSetAcc('${a}','strength_version',this.value)">
          <option value="v1"${(A.strength_version||'v2')==='v1'?' selected':''}>${a==='kiwoom_real'?'💪 강도매매 — v1(공통·예전 방식)':'강도 v1(공통·예전 방식)'}</option>
          <option value="v2"${(A.strength_version||'v2')==='v2'?' selected':''}>${a==='kiwoom_real'?'💪 강도매매 — v2(전략별)':'강도 v2(전략별)'}</option>
          ${a==='kiwoom_real'?`<option value="ai"${A.strength_version==='ai'?' selected':''}>🤖 AI매매(개선 AI)</option>`:''}</select>
        <select style="${inp};font-size:12px" title="전략별 칸: 전략마다 칸 수를 나눠 줌(위 순서대로 채움) / 칸 없음: 고른 전략 중 조건을 넘은 신호를 전체 10종목까지, 같은 날 후보는 전략 안 순위(그 전략 과거 강도 중 상위 몇 %) 높은 순 — 백테스트(§74)에선 신호가 많은 전략이 칸을 먼저 차지해 대체로 불리했음" onchange="lcSetAcc('${a}','slot_mode',this.value)">
          <option value="slots"${(A.slot_mode||'slots')==='slots'?' selected':''}>전략별 칸</option>
          <option value="pool"${A.slot_mode==='pool'?' selected':''}>${a==='kiwoom_real'?'칸 없음(최대 보유 수까지)':'칸 없음(전체 10종목)'}</option></select>
        ${a==='kiwoom_real'?(()=>{ const mhN=(A.max_hold!=null)?Number(A.max_hold):(A.slot_mode==='pool'?L.slots_total:Math.min(L.slots_total,Math.max(1,tot)));
            const ok=A.slot_mode==='pool'||(tot>=1&&tot<=mhN);
            return `<label style="font-size:13px;color:#fcd34d;font-weight:600" title="[§108] 본계좌가 한 번에 들고 있을 최대 종목 수(1~${L.slots_total}) — 매수 금액 = 주문가능 현금 ÷ 남은 빈 칸. 칸 없음 모드는 이 수까지, 전략별 칸 모드는 전략 칸 합이 이 수 이하. 비우면 칸 없음 ${L.slots_total} / 전략별 칸은 칸 합">최대 보유
              <input type="number" min="1" max="${L.slots_total}" step="1" placeholder="${mhN}" value="${A.max_hold==null?'':A.max_hold}" style="${inp};width:52px;border-color:#fcd34d" onchange="lcSetAcc('${a}','max_hold',this.value)">종목</label>
              <span style="font-size:12px;color:${ok?'#10b981':'#ef4444'}">${A.slot_mode==='pool'?`칸 없음 · 최대 ${mhN}종목`:`전략 칸 합 ${tot} / 최대 ${mhN}`}</span>`; })()
          :(A.slot_mode==='pool'?`<span style="font-size:12px;color:#38bdf8">칸 없음 · 전체 ${L.slots_total}종목</span>`
          :`<span style="font-size:12px;color:${tot===L.slots_total?'#10b981':'#ef4444'}">슬롯 합 ${tot}/${L.slots_total}</span>`)}</div>
      <table style="font-size:12px;margin-top:6px;width:100%"><thead><tr><th>순서</th><th>전략</th><th>슬롯</th>
        <th title="기준과 상관없이 삼">${a==='kiwoom_real'?'':'강도 '}면제</th>${a==='kiwoom_real'?'<th title="[§96.9] 전략마다 강도매매 / AI매매">매매 방식</th><th title="그 매매 방식 점수가 이 값 이상인 신호만 삼 — 강도 5.7 과 AI 5 는 걸러지는 비율이 다름(AI 는 5 = 그 전략 평균)">점수(이상)</th>':'<th title="전략마다 다른 기준 — 비우면 위의 계좌 기본값">강도 기준</th>'}<th title="${_lcEsc(stopSem)}">손절 %</th><th title="${_lcEsc(takeSem)}">익절 %</th><th title="신호일에 상한가로 마감(등락률 ≥ +29.5%)한 종목의 이 전략 신호는 사지 않음 — 전략마다 효과가 갈려(§91 검증 — 좋아짐: 52주 신고가·외국인 계열·MACD / 나빠짐: 500일 신고가·신용·스토캐스틱) 전략별로 고름. 토요일 탐색이 해마다 검증해 권장/유지를 알려 줌(§91)">상한가 제외</th>${a==='kiwoom_real'?'<th title="전략 총액 상한(원) — 비우면 주문가능금액을 남은 빈 칸으로 균등, 넣으면 (상한 − 이미 산 금액) ÷ 이 전략 남은 빈 칸">금액 상한(원)</th>':''}<th>보유</th><th></th></tr></thead>
        <tbody>${rows}</tbody></table>
      <div style="display:flex;gap:8px;align-items:center;margin-top:6px;flex-wrap:wrap">
        ${A.strategies.length<L.max_strategies?`<button class="runbtn" onclick="lcAdd('${a}')">+ 전략 추가</button>`:`<span style="font-size:11px;color:#64748b">전략은 최대 ${L.max_strategies}개</span>`}
        <span style="font-size:11px;color:#64748b">손절: ${_lcEsc(stopSem)} · 익절: ${_lcEsc(takeSem)} · 보유일은 전략 정의대로</span></div>
      ${realRow}
      ${a==='kiwoom_real'?'':`<div class="reco-box" data-place="${a}" style="margin-top:8px">${_recoHtml[a]||''}</div>`}</div>`;
  };
  const hist=(L.history||[]).slice(0,5).map(h=>`<div>· <b>${_lcEsc(h.time)}</b> ${_lcEsc((h.changes||[]).join(' / ')||'변경 없음')}</div>`).join('');
  const html=`<div style="font-size:12px;color:#94a3b8;margin-bottom:8px">
      지금 설정: <b style="color:#e2e8f0">${_lcEsc(L.config.updated||'기본값(현행)')}</b>${L.config.fallback?` <span style="color:#ef4444">⚠ ${_lcEsc(L.config.fallback)}</span>`:''}
      · 적용: ${L.regen_after_save?'저장하면 오늘 신호를 새 설정으로 다시 만듦 → 다음 거래일 09:00 매수부터':'오늘 18:30 신호부터 → 다음 거래일 09:00 매수부터'}
      ${L.regen_running?' · <span style="color:#38bdf8">신호 다시 만드는 중…</span>':''}</div>
    ${L.locked?`<div style="padding:6px 10px;border-radius:6px;background:rgba(239,68,68,.08);border:1px solid #7f1d1d;color:#fca5a5;font-size:12px;margin-bottom:8px">🔒 ${_lcEsc(L.lock_msg)}</div>`:''}
    <div style="display:flex;gap:10px;flex-wrap:wrap">${card('kiwoom')}${card('kis')}</div>
    <div id="lc-ov" style="margin-top:8px">${_ovHtml.lc}</div>
    <div style="display:flex;gap:8px;align-items:center;margin-top:10px;flex-wrap:wrap">
      <button class="runbtn" style="background:#2563eb;color:#fff;${L.locked?'opacity:.5':''}" ${L.locked?'disabled':''} onclick="lcSave()">💾 변경 확인 후 저장</button>
      <button class="runbtn" onclick="lcLoad()">↺ 현재 설정 다시 불러오기</button>
      <span id="lc-msg" style="font-size:12px;color:#94a3b8"></span></div>
    <details style="margin-top:8px"><summary style="cursor:pointer;font-size:12px;color:#94a3b8">최근 변경 기록</summary>
      <div style="font-size:12px;color:#cbd5e1;margin-top:4px;line-height:1.7">${hist||'<span style="color:#64748b">아직 없음</span>'}</div></details>
    <div style="font-size:11px;color:#64748b;margin-top:6px">빠진 전략으로 이미 산 종목은 원래 보유일·손절·익절대로 만기까지 갑니다 · 거래일 08:30~09:30(매수)·15:00~15:40(매도)만 잠금 — 장중 09:30~15:00 저장 가능 · 바꿀 때 두 번 확인합니다 · 백테스트 탭 '기간 백테스트'로 먼저 확인해 보세요</div>`;
  _LC_BOX.forEach(id=>setHtml(id,html.replace('id="lc-msg"',`id="lc-msg-${id}"`)));
  if(D.kiwoom_real){   // [§96] 본계좌 탭의 전용 설정 칸 — 저장은 같은 흐름(한 번에 같이 저장)
    setHtml('lc-real', `${L.locked?`<div style="padding:6px 10px;border-radius:6px;background:rgba(239,68,68,.08);border:1px solid #7f1d1d;color:#fca5a5;font-size:12px;margin-bottom:8px">🔒 ${_lcEsc(L.lock_msg)}</div>`:''}
      <div style="display:flex;gap:10px;flex-wrap:wrap">${card('kiwoom_real')}</div>
      <div style="display:flex;gap:8px;align-items:center;margin-top:10px;flex-wrap:wrap">
        <button class="runbtn" style="background:#2563eb;color:#fff;${L.locked?'opacity:.5':''}" ${L.locked?'disabled':''} onclick="lcSave()">💾 변경 확인 후 저장</button>
        <button class="runbtn" onclick="lcLoad()">↺ 현재 설정 다시 불러오기</button>
        <span id="lc-msg-lc-real" style="font-size:12px;color:#94a3b8"></span></div>
      <div style="font-size:11px;color:#64748b;margin-top:6px">모의계좌 설정과 같은 저장(한 번에 같이 저장) · 본계좌 칸을 고치지 않으면 계속 키움 안C 설정을 따릅니다 · 이미 산 종목은 원래 보유일·손절·익절대로 · 거래일 08:30~09:30·15:00~15:40 잠금(장중 09:30~15:00 저장 가능)</div>`);
  }
  ovRefresh(); recoRefresh();
}
function _lcMsg(h){ _LC_BOX.concat(['lc-real']).forEach(id=>setHtml('lc-msg-'+id,h)); }
// [§142] 본계좌 — 전략 위에 마우스: 합친 계좌 촘촘 탐색(보유 5~25일 × 손절·익절 1% 간격)의 최적 값 · 지금 값 비교
function _lcComboRule(s,e){
  const C=(_lc&&_lc.combo_reco)||{}, R=C.rules||{};
  return R[s.engine]||Object.values(R).find(r=>r.live&&r.live===(e.live||s.engine))||null;
}
function _lcComboTip(s,e){
  const R=_lcComboRule(s,e); if(!R) return '';
  const C=_lc.combo_reco||{}, X=C.combined||{}, NL=String.fromCharCode(10);
  const pc=v=>v==null?'없음':((v>0?'+':'')+v+'%'), k3=k=>k?`보유 ${k[0]}일 · 손절 ${pc(k[1])} · 익절 ${pc(k[2])}`:'-';
  const st=S=>S?`연복리 ${pc(S.cagr)} · MDD ${pc(S.mdd)} · 한 해 ${S.n_year}건`:'-';
  const now=[s.holding,s.stop==null?null:s.stop,s.take==null?null:s.take];
  const same=R.best&&String(R.best)===String(now), diff=R.cur&&String(R.cur)!==String(now);
  const L=[`🧺 합친 계좌 촘촘 탐색 — ${s.engine} (${C.made||''} · ${C.slots||''}칸 · ${(C.years||[])[0]||''}~${(C.years||[]).slice(-1)[0]||''})`,
    `최적: ${k3(R.best)}${same?'  ← 지금 설정과 같음':''}`,
    `  ${st(R.best_stats)}`,
    `탐색 때 설정: ${k3(R.cur)}${diff?'  (지금 칸 값과 다름 — 탐색 뒤 바뀜)':''}`,
    `  ${st(R.cur_stats)}`,
    `판정: ${R.status||'-'} · 그 해 이전만 보고 골랐을 때 지금 설정을 이긴 해 ${R.wins||'-'} (5년 중 3년 이상이면 권장)`];
  if((R.top||[]).length>1) L.push('최적 근처 상위: '+R.top.map(k=>`${k[0]}일·${pc(k[1])}·${pc(k[2])}`).join(' / '));
  if(X.cur!=null) L.push(`계좌 전체(권장 전략만 바꿈): 연복리 ${pc(X.cur)} → ${pc(X.final)}, MDD ${pc(X.cur_mdd)} → ${pc(X.final_mdd)}`
    +(X.wf_wins?` · 미리 골랐다면 ${X.wf_wins}년 이김(누적 ${pc(X.wf_pick)} vs 지금 ${pc(X.wf_cur)})`:''));
  L.push('※ 최적 값은 지난 데이터에 맞춘 값이라 앞으로 그만큼 나온다는 보장은 없음 — 판정과 「미리 골랐다면」을 함께 보세요');
  return L.join(NL);
}
function _lcComboBadge(s,e){
  const R=_lcComboRule(s,e); if(!R||!R.best) return '';
  const pc=v=>v==null?'없음':((v>0?'+':'')+v+'%'), ok=R.status==='권장';
  return `<div style="font-size:11px;margin-top:2px;color:${ok?'#c4b5fd':'#94a3b8'};cursor:help" title="${_lcEsc(_lcComboTip(s,e))}">🧺 촘촘 탐색 최적 ${R.best[0]}일·${pc(R.best[1])}·${pc(R.best[2])} <span style="color:${ok?'#34d399':'#fbbf24'}">${_lcEsc(R.status||'')} ${_lcEsc(R.wins||'')}</span> <span style="color:#64748b">(마우스를 올리면 자세히)</span></div>`;
}
// [§118] 본계좌 — 고른 전략의 보유일·손절·익절 추천 요약(db/exit_reco.json, 토요일 13:00 전 전략 탐색)
function _lcRecoHtml(a,i,s,e){
  const R=((_lc&&_lc.exit_reco)||{})[e.live||s.engine];
  const pc=v=>v==null?'없음':((v>0?'+':'')+v+'%'), n1=v=>v==null?'-':((v>0?'+':'')+Number(v).toFixed(1)+'%'),
        n2=v=>v==null?'-':((v>0?'+':'')+Number(v).toFixed(2)+'%');
  const sty='font-size:11px;margin-top:3px;max-width:430px;line-height:1.5;padding:4px 6px;border-radius:6px;background:rgba(56,189,248,.06);border:1px solid #1e3a5f';
  if(!R) return `<div style="${sty};color:#64748b">🧭 보유일·손절·익절 추천 아직 없음 — 토요일 13:00 자동 계산(데이터+로그 [전 전략 보유·손익 추천])</div>`;
  const C=R.current||{}, B=R.best||{}, ok=R.status==='권장';
  const cond=`${R.slots}칸·${R.kind==='ai'?'AI':(R.kind||'v2')}${R.th!=null?'≥'+R.th:''}·${(R.years||[])[0]||''}~`;
  const P=R.period||'해', M=(_lc&&_lc.exit_reco_method)||null;   // [§175] 반기 검증 · 방법 자체 승률
  const mtx=M?`방법 자체 승률 ${M.share}% (95% ${M.lo95}~${M.hi95}%, ${M.verdict}) — 전 전략 ${M.tests}번 비교 합계, 50%면 동전 던지기`:'';
  const tip=`계산 조건: ${cond} (본계좌 ${R.in_account?'지금 설정':'기본값'}) · ${P}별 칸 시뮬 · 이웃 평균 최고 조합이 '그 ${P} 이전만 보고 골랐을 때' ${P==='반기'?'70%':'60%'} 이상 지금 설정을 이기고(동점 뺌) · 표본 밖 합계도 낫고 · 연복리 플러스여야 권장 · ${mtx?mtx+' · ':''}날 단위 평균 = 그날 후보 평균의 평균(2~3칸 계좌 성적은 이것을 따름, 분석 기록 12-10) · 계산 ${R.made||''}`;
  const head=ok?`<b style="color:#34d399">권장</b> 보유 ${B.hold}일 · 손절 ${pc(B.stop)} · 익절 ${pc(B.take)} <span style="color:#94a3b8">(연복리 ${n1(B.cagr)} · MDD ${n1(B.mdd)} · ${P}마다 ${_lcEsc(R.wins||'-')})</span>
      <button class="runbtn" style="padding:0 6px;font-size:11px;margin-left:4px" title="이 추천으로 보유일·손절·익절 칸을 채움(저장은 따로)" onclick="lcApplyReco('${a}',${i})">적용</button>`
    :`<b style="color:#fbbf24">${_lcEsc(R.status||'')}</b> — ${R.why?_lcEsc(R.why):'바꿀 근거 없음'}${R.kind==='점수 없음'?' · 점수 모델 없음(기준 없이 계산)':''}${B.hold!=null?` <span style="color:#94a3b8">(탐색 최고 ${B.hold}일·${pc(B.stop)}·${pc(B.take)}, ${P}마다 ${_lcEsc(R.wins||'-')})</span>`:''}`;
  const warn=(C.cagr!=null&&C.cagr<0)||(C.day_avg!=null&&C.day_avg<=0);
  return `<div style="${sty};color:#cbd5e1" title="${_lcEsc(tip)}">🧭 ${head}<br>
    <span style="color:${warn?'#fca5a5':'#94a3b8'}">기준 ${C.hold}일·${pc(C.stop)}·${pc(C.take)}: 연복리 ${n1(C.cagr)} · MDD ${n1(C.mdd)} · 날 단위 ${n2(C.day_avg)}${warn?' ⚠ 과거 기대값 0 이하':''}</span>
    <span style="color:#64748b"> · ${_lcEsc(cond)}</span>${M&&M.verdict!=='동전 던지기보다 나음'?`<br><span style="color:#64748b">ⓘ ${_lcEsc(mtx)} — 추천은 참고만</span>`:''}</div>`;
}
function lcApplyReco(a,i){
  const s=_lcDraft[a].strategies[i], e=_lcEng(s.engine), R=((_lc&&_lc.exit_reco)||{})[e.live||s.engine];
  if(!R||!R.best||R.best.hold==null) return;
  s.holding=R.best.hold; s.stop=R.best.stop; s.take=R.best.take; lcRender();
}
function lcSet(a,i,k,v){
  const s=_lcDraft[a].strategies[i];
  if(k==='slots') s.slots=parseInt(v||'0',10)||0;
  else if(k==='exempt'){ s.exempt=!!v; if(s.exempt) s.min_strength=null; }   // 면제면 전략별 기준은 의미 없음
  else if(k==='stop'||k==='take'||k==='min_strength'||k==='cap') s[k]=(v===''||v==null)?null:Number(v);   // [§96.6] cap = 본계좌 전략 총액 상한
  else if(k==='skip_limitup') s.skip_limitup=!!v;                              // [§91] 상한가 마감 신호 제외
  else if(k==='score'){ s.score=v||null; s.min_strength=null; }               // [§96.9] 본계좌 전략별 매매 방식 — 척도가 달라 점수 칸은 비움(다시 넣기)
  else if(k==='engine'){ s.engine=v; const e=_lcEng(v); s.holding=e.holding; }
  else if(k==='holding'){ const e=_lcEng(s.engine); s.holding=(v===''||v==null)?e.holding:(parseInt(v,10)||e.holding); }   // 본계좌 보유일(비우면 기본)
  lcRender();
}
function lcSetAcc(a,k,v){ _lcDraft[a][k]=(k==='min_strength')?Number(v):((k==='daily_loss_limit'||k==='min_ai'||k==='max_hold')?((v===''||v==null)?null:Number(v)):v); lcRender(); }
function lcMove(a,i,d){ const S=_lcDraft[a].strategies, j=i+d; if(j<0||j>=S.length) return; [S[i],S[j]]=[S[j],S[i]]; lcRender(); }
function lcDel(a,i){ const S=_lcDraft[a].strategies; if(S.length<=1){ alert('전략은 최소 1개'); return; } S.splice(i,1); lcRender(); }
function lcAdd(a){
  const S=_lcDraft[a].strategies, used=new Set(S.map(s=>s.engine));
  const e=_lcSorted().find(x=>!used.has(x.engine)); if(!e) return;
  S.push({engine:e.engine,slots:1,exempt:false,stop:null,take:null,min_strength:null,holding:e.holding}); lcRender();
}
function _lcStrip(A){ const x=JSON.parse(JSON.stringify(A||{})); delete x.mirror; delete x.label; return x; }
async function lcSave(){
  // [§96] 본계좌 칸을 안 고쳤고 아직 '안C 따라가기'면 보내지 않는다 → 저장 후에도 계속 안C 를 따름
  const accounts=JSON.parse(JSON.stringify(_lcDraft));
  const R0=((_lc&&_lc.config&&_lc.config.accounts)||{}).kiwoom_real;
  if(accounts.kiwoom_real&&R0&&R0.mirror&&JSON.stringify(_lcStrip(accounts.kiwoom_real))===JSON.stringify(_lcStrip(R0))) delete accounts.kiwoom_real;
  const post=async(url,extra)=>{ const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json','X-Dashboard-Action':'1'},
      body:JSON.stringify(Object.assign({accounts:accounts},extra||{}))}); let d={}; try{ d=await r.json(); }catch(e){ d={ok:false,msg:'응답 해석 실패 ('+r.status+')'}; } return d; };
  const pv=await post('/api/live_config/preview');
  if(!pv.ok){ alert('저장할 수 없습니다:\\n- '+(pv.errors||[pv.msg]).join('\\n- ')); return; }
  if(pv.locked){ alert(pv.lock_msg); return; }
  if(!(pv.changes||[]).length){ alert('바뀐 내용이 없습니다'); return; }
  // ① 첫 번째 확인 — 무엇이 바뀌는지
  const _ovTxt=(pv.overlap||[]).length?'\\n\\n⚠ 겹침 경고:\\n- '+pv.overlap.join('\\n- '):'';
  const _realTxt=(pv.changes||[]).some(c=>c.indexOf('본계좌')>=0)?'💰 본계좌(실제 돈) 설정 변경이 들어 있습니다.\\n\\n':'';
  if(!confirm('[1/2] '+_realTxt+'전략 설정을 이렇게 바꿉니다:\\n\\n- '+pv.changes.join('\\n- ')+_ovTxt+'\\n\\n적용 시점: '+pv.effective+'\\n\\n계속할까요?')) return;
  // ② 두 번째 확인 — 정말로
  if(!confirm('[2/2] 정말로 적용할까요?\\n\\n다음 거래일 09:00 매수부터 이 방식으로 매매합니다.\\n되돌리려면 다시 바꿔야 합니다.')) return;
  const d=await post('/api/live_config',{confirm:2});
  _lcMsg(d.ok?`<span style="color:#10b981">✓ ${_lcEsc(d.msg)}</span>`:`<span style="color:#ef4444">${_lcEsc(d.msg||'저장 실패')}</span>`);
  if(d.ok){ await lcLoad(); _lcMsg(`<span style="color:#10b981">✓ ${_lcEsc(d.msg)}</span>`); }
}

// ══ 2026-11-02 §96 💰 키움 본계좌 — 모드(드라이런/실주문/끔)·신규매수 정지·잔고·드라이런 기록 ══
let _real=null;
async function realLoad(){
  try{ _real=await fetch('/api/real').then(r=>r.json()); }
  catch(e){ setHtml('real-mode',`<span style="color:#ef4444">본계좌 정보 로드 실패: ${_lcEsc(e.message)}</span>`); return; }
  try{ realRender(); }catch(e){ console.error('[dashboard] realRender 오류',e); }
}
async function _realPost(url,body){
  const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json','X-Dashboard-Action':'1'},body:JSON.stringify(body)});
  let d={}; try{ d=await r.json(); }catch(e){ d={ok:false,msg:'응답 해석 실패 ('+r.status+')'}; } return d;
}
// [§138] 직접 매매 기록
// [§152] 실시간 수급맵
let _fmTimer=null;
function fmTab(on){ clearInterval(_fmTimer); _fmTimer=null; if(on){ fmLoad(); _fmTimer=setInterval(fmLoad,60000); } }
const _eok=v=>v==null?'-':((v>0?'+':'')+(v/100).toLocaleString(undefined,{maximumFractionDigits:1}));
function _fmSpark(pts,keys,cols,w,h){
  pts=(pts||[]).filter(p=>p); if(pts.length<2) return '<span style="color:#64748b;font-size:11px">흐름 자료 부족</span>';
  let lo=0,hi=0; pts.forEach(p=>keys.forEach(k=>{lo=Math.min(lo,p[k]||0);hi=Math.max(hi,p[k]||0);}));
  if(hi===lo){hi+=1;}
  const X=i=>(i/(pts.length-1))*(w-4)+2, Y=v=>h-2-((v-lo)/(hi-lo))*(h-4);
  const z=`<line x1="0" x2="${w}" y1="${Y(0)}" y2="${Y(0)}" stroke="#334155" stroke-dasharray="2,2"/>`;
  return `<svg width="${w}" height="${h}" style="vertical-align:middle">${z}${keys.map((k,j)=>`<polyline fill="none" stroke="${cols[j]}" stroke-width="1.5" points="${pts.map((p,i)=>X(i)+','+Y(p[k]||0)).join(' ')}"/>`).join('')}</svg>`;
}
function _fmRow(r){
  return `<tr style="cursor:pointer" onclick="fmSeries('${_lcEsc(r.code)}','${_lcEsc(r.name||'')}')"><td>${_lcEsc(r.name||'')} <span style="color:#64748b;font-size:11px">${_lcEsc(r.code)}</span></td>
    <td class="r ${clr(r.flu)}">${r.flu>0?'+':''}${(+r.flu||0).toFixed(2)}%</td>
    <td class="r ${clr(r.fw||r.f)}">${_eok(r.fw||r.f)}</td><td class="r ${clr(r.i)}">${_eok(r.i)}</td>
    <td class="r ${clr(r.p)}">${_eok(r.p)}</td><td class="r ${clr(r.fi)}" style="font-weight:600">${_eok(r.fi)}</td>
    <td class="r" style="color:#94a3b8">${r.ratio==null?'-':(r.ratio>0?'+':'')+r.ratio+'%'}</td></tr>`;
}
async function fmLoad(){
  let d; try{ d=await fetch('/api/flow').then(r=>r.json()); }catch(e){ return; }
  const D=d.data||{}, T=D.totals||{};
  setHtml('fm-at', D.at?`— ${_lcEsc(D.at)} 기준 (${d.age_min!=null?d.age_min+'분 전':''}) · ${D.n||0}종목 · 호출 ${D.calls||0}회 · ${D.sec||0}초${d.running?' · ⏳ 수집 중':''}${d.in_window?'':' · 장 시간 아님(자동 수집 09:02~15:34)'}`:(d.running?'— ⏳ 수집 중':'— 아직 자료 없음 · [지금 수집]을 누르거나 장중 자동 수집을 기다리세요'));
  if(!d.ok) return;
  const st=(v,l)=>`<div class="stat"><div class="v ${clr(v)}" style="font-size:18px">${_eok(v)}억</div><div class="l">${l}</div></div>`;
  setHtml('fm-totals', st(T.f,'외국인(잠정) 합계')+st(T.fw,'외국인(외국계 창구 포함)')+st(T.i,'기관(잠정) 합계')+st(T.p,'프로그램 합계'));
  const H=D.holdings||[], lv={0:'',1:'<b style="color:#fbbf24">⚠️ 주의</b>',2:'<b style="color:#ef4444">🚨 경고</b>'};
  setHtml('fm-holds', H.length?`<table><thead><tr><th>종목</th><th class="r">등락</th><th class="r">외국인(창구)</th><th class="r">기관</th><th class="r">프로그램</th><th class="r">외인+기관</th><th class="r">거래대금 대비</th><th>장중 흐름(외국인 주황·기관 파랑, 거래소 잠정)</th><th>상태</th></tr></thead><tbody>${H.map(r=>{
      const ch=Array.isArray(r.chart)?_fmSpark(r.chart,['f','i'],['#f59e0b','#38bdf8'],160,34):'<span style="color:#64748b;font-size:11px">'+_lcEsc((r.chart&&r.chart.error)||'-')+'</span>';
      return _fmRow(r).slice(0,-5)+(`<td>${ch}</td><td>${lv[r.level||0]||'<span style="color:#10b981">보통</span>'}</td></tr>`);
    }).join('')}</tbody></table>`:'<div style="color:#94a3b8">자동매매 보유 종목 없음</div>');
  const R=D.rank||{}, tbl=(k,t)=>`<div><div style="font-weight:600;margin-bottom:4px">${t}</div><table><thead><tr><th>종목</th><th class="r">등락</th><th class="r">외국인(창구)</th><th class="r">기관</th><th class="r">프로그램</th><th class="r">외인+기관</th><th class="r">거래대금 대비</th></tr></thead><tbody>${(R[k]||[]).slice(0,20).map(_fmRow).join('')||'<tr><td colspan="7" style="color:#64748b;text-align:center">없음</td></tr>'}</tbody></table></div>`;
  setHtml('fm-ranks', tbl('buy','🟢 외국인+기관 순매수 상위')+tbl('sell','🔴 외국인+기관 순매도 상위')+tbl('twin_buy','🤝 쌍끌이 매수(외국인·기관 둘 다 사는 중)')+tbl('twin_sell','⛔ 쌍끌이 매도')+tbl('prog_buy','⚙️ 프로그램 순매수 상위')+tbl('prog_sell','⚙️ 프로그램 순매도 상위'));
  const S=D.sectors||{}, sect=(k,t)=>`<div><div style="font-weight:600;margin-bottom:4px">${t}</div><table><thead><tr><th>업종</th><th class="r">외국인</th><th class="r">기관</th><th class="r">개인</th></tr></thead><tbody>${(S[k]||[]).map(x=>`<tr><td>${_lcEsc(x.name)}</td><td class="r ${clr(x.frgn)}">${x.frgn>0?'+':''}${x.frgn}</td><td class="r ${clr(x.inst)}">${x.inst>0?'+':''}${x.inst}</td><td class="r ${clr(x.ind)}">${x.ind>0?'+':''}${x.ind}</td></tr>`).join('')||'<tr><td colspan="4" style="color:#64748b;text-align:center">없음</td></tr>'}</tbody></table></div>`;
  setHtml('fm-sect', sect('kospi','코스피')+sect('kosdaq','코스닥'));
}
async function fmSeries(code,name){
  let d; try{ d=await fetch('/api/flow/series?code='+encodeURIComponent(code)).then(r=>r.json()); }catch(e){ return; }
  const S=d.series||[], last=S[S.length-1]||{};
  setHtml('fm-series', `<div style="padding:8px;background:#0b1220;border:1px solid #334155;border-radius:8px"><b>${_lcEsc(name)} ${_lcEsc(code)}</b> 오늘 장중(2분 스냅샷 ${S.length}개) — <span style="color:#f59e0b">외국인(잠정)</span> · <span style="color:#fb7185">외국계 창구 포함</span> · <span style="color:#38bdf8">기관</span> · <span style="color:#a78bfa">프로그램</span>
    <div style="margin-top:6px">${_fmSpark(S,['f','fw','i','p'],['#f59e0b','#fb7185','#38bdf8','#a78bfa'],560,90)}</div>
    <div style="font-size:12px;color:#94a3b8">마지막(${_lcEsc(last.tm||'-')}): 외국인 ${_eok(last.f)} · 창구 포함 ${_eok(last.fw)} · 기관 ${_eok(last.i)} · 프로그램 ${_eok(last.p)}억 <button class="runbtn" style="font-size:11px;padding:0 6px" onclick="setHtml('fm-series','')">닫기</button></div></div>`);
}
async function fmRun(){
  const r=await _realPost('/api/flow/run',{});
  if(!r.ok){ alert(r.msg||'실패'); return; }
  setTimeout(fmLoad,1500); setTimeout(fmLoad,30000); setTimeout(fmLoad,60000);
}
// [§151] 보유 재점검 — 과거 같은 전략 매매로 '남은 기간' 결과 + Claude(구독) 설명
let _hrCode=null, _hrTimer=null, _hrAuto={};
function hrOpen(code){ _hrCode=code; hrLoad(code); const el=document.getElementById('real-reassess'); if(el) el.scrollIntoView({behavior:'smooth',block:'nearest'}); }
async function hrLoad(code){
  let d; try{ d=await fetch('/api/real/reassess?code='+encodeURIComponent(code)).then(r=>r.json()); }catch(e){ return; }
  hrRender(code,d);
  clearTimeout(_hrTimer);
  if(d.running) _hrTimer=setTimeout(()=>hrLoad(code),4000);
}
async function hrRun(code,ai,recompute){
  const r=await _realPost('/api/real/reassess',{code:code,ai:!!ai,recompute:!!recompute});
  if(!r.ok){ alert(r.msg||'실패'); return; }
  setTimeout(()=>hrLoad(code),800);
}
function hrCopy(){
  const t=document.getElementById('hr-prompt'); if(!t) return;
  t.style.display='block'; t.select();
  let ok=false; try{ ok=document.execCommand('copy'); }catch(e){}
  if(navigator.clipboard&&window.isSecureContext){ navigator.clipboard.writeText(t.value).then(()=>alert('복사했습니다 — Claude 앱에 붙여 넣으세요')).catch(()=>{}); }
  else alert(ok?'복사했습니다 — Claude 앱에 붙여 넣으세요':'아래 칸의 글을 길게 눌러 전체 선택·복사하세요');
}
function hrRender(code,d){
  const R=(d&&d.result)||{}, run=d&&d.running, P=R.position||{}, V=R.verdict||{}, G=R.groups||{}, F=R.facts||{};
  const vc={'보유 유리':'#10b981','매도 유리':'#ef4444','중립':'#fbbf24','판단 어려움':'#94a3b8','오늘 매도 예정':'#38bdf8'}[V.label]||'#94a3b8';
  const p=v=>v==null?'-':((v>0?'+':'')+v+'%'), sg={'+':'<b style="color:#10b981">＋</b>','−':'<b style="color:#ef4444">－</b>','·':'<span style="color:#64748b">·</span>'};
  const head=`<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:8px">
    <b style="font-size:14px">🔍 보유 재점검 — ${_lcEsc(P.name||code)} <span style="color:#64748b">${_lcEsc(code)}</span></b>
    <button class="runbtn" onclick="hrRun('${code}',false,true)" ${run?'disabled':''}>다시 계산</button>
    <button class="runbtn" onclick="hrRun('${code}',true,false)" ${run?'disabled':''} title="PC 의 Claude Code(구독 로그인)로 설명·뉴스 확인 — API 과금 없음, 구독 사용량에서 차감">🤖 Claude에게 묻기${d&&d.claude?'':' (미설치)'}</button>
    <button class="runbtn" onclick="hrCopy()" ${R.prompt?'':'disabled'} title="Claude 앱(폰·PC)에 붙여 넣어 물어보기">질문 복사</button>
    <button class="runbtn" onclick="_hrCode=null;setHtml('real-reassess','')">닫기</button>
    ${run?`<span style="color:#fbbf24">⏳ ${_lcEsc(R.stage||'진행 중')}…</span>`:''}</div>`;
  if(!R.ok){
    setHtml('real-reassess', `<div class="section" style="background:#111827">${head}<div style="color:#94a3b8">${run?'계산 중입니다(보통 1분 안팎).':(R.msg?_lcEsc(R.msg):'아직 계산한 적이 없습니다 — [다시 계산]을 누르세요.')}</div></div>`);
    if(!run&&!R.msg&&!R.at&&!_hrAuto[code]){ _hrAuto[code]=1; hrRun(code,false,true); }   // 처음 열 때 한 번만 자동 계산
    return;
  }
  const grp=[['similar',`손익 비슷(±${G.band||'-'}%p)`],['all','아직 보유 중 전체'],['losing','그때 손실 중'],['winning','그때 수익 중']].map(([k,l])=>{
    const s=G[k]||{}; return s.n?`<tr><td>${l}</td><td class="r">${s.n}</td><td class="r ${clr(s.mean)}">${p(s.mean)}</td><td class="r ${clr(s.med)}">${p(s.med)}</td><td class="r">${s.up}%</td><td class="r ${clr(s.mkt_mean)}">${p(s.mkt_mean)}</td><td class="r" style="color:#94a3b8">${p(s.worst)} ~ ${p(s.best)}</td></tr>`:'';
  }).join('');
  const AI=R.ai||R.ai_prev;
  const ai=AI?(AI.ok?`<div style="margin-top:10px;padding:10px;background:#0b1220;border:1px solid #334155;border-radius:8px;white-space:pre-wrap;font-size:13px;line-height:1.55">${_lcEsc(AI.text)}<div style="color:#64748b;font-size:11px;margin-top:6px">🤖 Claude Code(구독) · ${_lcEsc(AI.at||'')}${R.ai?'':' · 이전 계산 때 답변'}</div></div>`
      :`<div style="margin-top:8px;color:#ef4444;font-size:12px">Claude 설명 실패: ${_lcEsc(AI.msg||'')}</div>`):'';
  setHtml('real-reassess', `<div class="section" style="background:#111827">${head}
    <div style="font-size:15px;margin-bottom:6px"><b style="color:${vc}">${_lcEsc(V.label||'')}</b> <span style="color:#94a3b8;font-size:12px">${_lcEsc(V.why||'')}</span></div>
    <div style="font-size:12px;color:#94a3b8;margin-bottom:8px">경과 ${R.k}거래일 · 매도 예정 ${String(R.exit_date||'').slice(4,6)}-${String(R.exit_date||'').slice(6)} (오늘 뒤로 ${R.rest}거래일) · 현재가 ${fmt(P.price)}원(${_lcEsc(P.snap_at||'')}) · 실제 ${p(R.actual_pct)} · 전략 기준 ${p(R.r_now)} · 계산 ${_lcEsc(R.at||'')}${R.sec?' ('+R.sec+'초)':''} · 일봉 ${_lcEsc(R.data_last||'')}까지</div>
    <div style="font-size:13px;line-height:1.7">${(R.reasons||[]).map(x=>`<div>${sg[x.sign]||'·'} ${_lcEsc(x.text)}</div>`).join('')}</div>
    ${grp?`<table style="margin-top:8px"><thead><tr><th>과거 같은 전략·같은 경과일</th><th class="r">건수</th><th class="r">남은 기간 평균</th><th class="r">중앙값</th><th class="r">오른 비율</th><th class="r">시장 대비</th><th class="r">최악 ~ 최고</th></tr></thead><tbody>${grp}</tbody></table>
    <div style="font-size:11px;color:#64748b;margin-top:4px">과거 = 이 전략 엔진의 모든 신호(점수 기준·칸 제한 없이), 진입일 시가 매수 · 본계좌 손절/익절/보유일 규칙 그대로 · '지금 판다'와 비교하면 0%가 기준선. 참고 계산이며 판단은 직접.</div>`:''}
    ${ai}
    <textarea id="hr-prompt" readonly style="display:none;width:100%;height:140px;margin-top:8px;font-size:11px;background:#0b1220;color:#cbd5e1;border:1px solid #334155">${_lcEsc(R.prompt||'')}</textarea>
  </div>`);
}
// [§156] 직접 산 종목 → 자동매매 편입 / 되돌리기
async function adoptPick(code,name,qty,sel){
  const s=sel.value; if(!s) return;
  const ru=((_real&&_real.config&&_real.config.rules)||{})[s]||{}, p=v=>v==null?'없음':((v*100>0?'+':'')+Math.round(v*1000)/10+'%');
  const t=new Date(), today=`${t.getFullYear()}${String(t.getMonth()+1).padStart(2,'0')}${String(t.getDate()).padStart(2,'0')}`;
  const d=window.prompt(`${name}(${code}) ${qty}주를 '${s}' 전략으로 편입합니다.\n실제로 산 날(YYYYMMDD)을 입력하세요 — 그날부터 보유일을 셉니다.`, today);
  if(d===null){ sel.value=''; return; }
  if(!window.confirm(`${name} ${qty}주 → ${s}\n· 매수일 ${d} 포함 ${ru.holding||20}거래일째에 프로그램이 자동 매도\n· 손절 ${p(ru.stop)} · 익절 ${p(ru.take)} (매입평균 기준)\n· ${s} 칸 1개 사용 · 전략별 성과에 포함\n편입할까요? (나중에 '되돌리기' 가능)`)){ sel.value=''; return; }
  const r=await _realPost('/api/real/adopt',{code:code,strategy:s,date:String(d).replace(/[^0-9]/g,'')});
  alert(r.msg||(r.ok?'편입했습니다':'실패')); realLoad();
}
async function adoptUndo(code,name){
  if(!window.confirm(`${name}(${code}) 편입을 되돌릴까요? 다시 '직접 보유'가 되고 프로그램이 팔지 않습니다.`)) return;
  const r=await _realPost('/api/real/adopt',{code:code,undo:true});
  alert(r.msg||(r.ok?'되돌렸습니다':'실패')); realLoad();
}
// [§150] 본계좌 투자 원금 직접 입력
async function realPrincipal(){
  const cur=(_real&&_real.perf&&_real.perf.principal)||{};
  const v=window.prompt(`투자 원금과 기준일을 '금액/YYYYMMDD' 로 입력하세요(예: 6140720/20261208).\\n기준일 뒤의 키움 입출금은 자동으로 더하고 뺍니다.\\n비우고 확인하면 직접 넣은 원금을 지웁니다.`,
    cur.amount?`${cur.amount}/${cur.date}`:'');
  if(v===null) return;
  const t=v.trim();
  let body;
  if(!t) body={clear:true};
  else { const [a,d]=t.split('/'); body={amount:String(a||'').replace(/[^0-9]/g,''), date:String(d||'').replace(/[^0-9]/g,'')}; }
  const r=await _realPost('/api/real/principal', body);
  if(!r.ok){ alert(r.msg||'실패'); return; }
  realLoad();
}
// [§150] 본계좌 — 매매 누적수익률·전략별 성과(퍼센트 기준, 금액 무관)
function realStratPct(SP){
  const T=(SP&&SP.total)||{}, rows=(SP&&SP.rows)||[], p=v=>v==null?'-':((v>0?'+':'')+v+'%');
  setHtml('real-cum', T.n?`끝난 매매 <b>${T.n}</b>건 · 누적수익률(합계) <b class="${clr(T.sum)}">${p(T.sum)}</b> · 승률 ${T.win_pct}% · 평균 <span class="${clr(T.avg)}">${p(T.avg)}</span> · 중앙값 ${p(T.med)}${T.open_n?` · 보유 중 ${T.open_n}종목 평균 <span class="${clr(T.open_avg)}">${p(T.open_avg)}</span>`:''}
    <span style="color:#64748b" title="금액과 무관하게 매매마다 같은 돈을 넣었다고 보고 손익률(%)을 더한 값 — 적은 금액으로 산 매매가 성과를 덜 반영되는 표본 왜곡을 피하려고(§150)">ⓘ</span>`:'');
  setHtml('real-stratpct', rows.length?rows.map(r=>`<tr><td style="color:#cbd5e1;font-weight:500">${_lcEsc(r.strategy)}</td>
    <td class="r">${r.n}</td><td class="r" style="font-weight:600">${r.win_pct!=null?r.win_pct+'%':'-'}</td>
    <td class="r ${r.sum!=null?clr(r.sum):''}" style="font-weight:700">${p(r.sum)}</td>
    <td class="r ${r.avg!=null?clr(r.avg):''}">${p(r.avg)}</td><td class="r ${r.med!=null?clr(r.med):''}">${p(r.med)}</td>
    <td class="r" style="font-size:12px;color:#94a3b8">${r.best!=null?p(r.best)+' / '+p(r.worst):'-'}</td>
    <td class="r">${r.open_n||0}</td><td class="r ${r.open_avg!=null?clr(r.open_avg):''}">${p(r.open_avg)}</td></tr>`).join('')
    :'<tr><td colspan="9" style="color:#8b949e;text-align:center">끝난 매매·보유 없음</td></tr>');
}
function rmKind(){
  const k=(document.getElementById('rm-kind')||{}).value;
  const pr=document.getElementById('rm-price'), fl=document.getElementById('rm-filled');
  if(pr) pr.style.display=k==='sell'?'':'none'; if(fl) fl.style.display=k==='buy_cancel'?'':'none';
}
let _rmRows=[], _rmEditKey=null;        // [§140] 수정 중인 기록 key
function _rmClear(){ ['rm-date','rm-code','rm-qty','rm-price','rm-filled','rm-note'].forEach(id=>{const e=document.getElementById(id); if(e) e.value='';}); }
function _rmMode(){
  const b=document.getElementById('rm-btn'), c=document.getElementById('rm-cancel');
  if(b){ b.textContent=_rmEditKey?'수정 저장':'기록'; b.style.borderColor=_rmEditKey?'#38bdf8':'#f59e0b'; b.style.color=_rmEditKey?'#7dd3fc':'#fcd34d'; }
  if(c) c.style.display=_rmEditKey?'':'none';
}
function rmEdit(key){
  const r=_rmRows.find(x=>x.key===key); if(!r) return;
  const set=(id,v)=>{const e=document.getElementById(id); if(e) e.value=(v==null?'':String(v));};
  set('rm-kind',r.kind); set('rm-date',r.date); set('rm-code',r.code); set('rm-qty',Number(r.qty)||'');
  set('rm-price',Number(r.price)||''); set('rm-filled',Number(r.filled)||0); set('rm-note',r.note||'');
  _rmEditKey=key; rmKind(); _rmMode();
  setHtml('rm-msg',`<span style="color:#38bdf8">✏️ ${_lcEsc(r.name||r.code)} 기록을 고치는 중 — 값을 바꾸고 [수정 저장]</span>`);
  const e=document.getElementById('rm-qty'); if(e) e.focus();
}
function rmEditCancel(){ _rmEditKey=null; _rmClear(); _rmMode(); setHtml('rm-msg',''); }
async function rmAdd(){
  const v=id=>((document.getElementById(id)||{}).value||'').trim();
  const kind=v('rm-kind'), ev={kind, date:v('rm-date')||new Date().toISOString().slice(0,10).replace(/-/g,''), code:v('rm-code'),
    qty:v('rm-qty'), price:kind==='sell'?v('rm-price'):0, filled:kind==='buy_cancel'?(v('rm-filled')||0):0, note:v('rm-note')};
  const what=kind==='sell'?`직접 매도 ${ev.code} ${ev.qty}주 @ ${ev.price}`:`매수 주문 취소 ${ev.code} ${ev.qty}주(체결 ${ev.filled}주)`;
  const editing=_rmEditKey;
  if(!window.confirm(editing?`이 기록을 ${ev.date} ${what} 으로 고칠까요?`:`${ev.date} ${what} 을(를) 기록할까요?`)) return;
  const d=await _realPost('/api/real/manual',editing?{action:'update',key:editing,ev}:{action:'add',ev});
  setHtml('rm-msg', d.ok?`<span style="color:#10b981">✓ ${_lcEsc(d.msg)}</span>`:`<span style="color:#ef4444">${_lcEsc(d.msg||'실패')}</span>`);
  if(d.ok){ _rmEditKey=null; _rmClear(); _rmMode(); realLoad(); }
}
async function rmDel(key){
  if(!window.confirm('이 기록을 지울까요? (매매 내역의 그 줄도 지워집니다)')) return;
  if(_rmEditKey===key) rmEditCancel();
  const d=await _realPost('/api/real/manual',{action:'delete',key});
  setHtml('rm-msg', d.ok?`<span style="color:#10b981">✓ ${_lcEsc(d.msg)}</span>`:`<span style="color:#ef4444">${_lcEsc(d.msg||'실패')}</span>`);
  if(d.ok) realLoad();
}
function rmRender(M){
  const rows=(M&&M.rows)||[]; _rmRows=rows; const d8=x=>x&&x.length===8?x.slice(0,4)+'-'+x.slice(4,6)+'-'+x.slice(6,8):(x||'');
  setHtml('real-manual', rows.length?rows.map(r=>`<tr><td>${d8(String(r.date||''))} <span style="color:#64748b">${_lcEsc(String(r.time||'').slice(0,5))}</span></td>
    <td>${r.kind==='sell'?'<b style="color:#ef4444">직접 매도</b>':r.kind==='adopt'?'<b style="color:#38bdf8">직접 매수 편입</b>':'<span style="color:#94a3b8">매수 주문 취소</span>'}</td>
    <td>${_lcEsc(r.name||'')} <span style="color:#64748b">${_lcEsc(r.code||'')}</span></td>
    <td class="r">${fmt(Number(r.qty)||0)}${r.kind==='buy_cancel'&&Number(r.filled)>0?` <span style="color:#64748b">(체결 ${fmt(Number(r.filled))})</span>`:''}</td>
    <td class="r">${Number(r.price)?fmt(Number(r.price)):'-'}</td>
    <td style="font-size:12px;color:${r.source==='auto'?'#38bdf8':r.source==='edited'?'#a78bfa':'#fbbf24'}">${r.source==='auto'?'자동 대조':r.source==='edited'?'자동 → 수정':'수동 입력'}</td>
    <td style="font-size:12px;color:#94a3b8">${_lcEsc(r.note||'')}</td>
    <td style="white-space:nowrap">${r.kind==='adopt'?'':`<button class="runbtn" style="font-size:11px;padding:1px 6px${_rmEditKey===r.key?';border-color:#38bdf8;color:#7dd3fc':''}" data-k="${_lcEsc(r.key||'')}" onclick="rmEdit(this.dataset.k)">수정</button>`}
      <button class="runbtn" style="font-size:11px;padding:1px 6px" data-k="${_lcEsc(r.key||'')}" onclick="rmDel(this.dataset.k)">지우기</button></td></tr>`).join('')
    :`<tr><td colspan="8" style="color:#8b949e;text-align:center">기록 없음${M&&M.error?' — '+_lcEsc(M.error):''}</td></tr>`);
}
function _realMsg(d){ setHtml('real-msg', d.ok?`<span style="color:#10b981">✓ ${_lcEsc(d.msg||'완료')}</span>`:`<span style="color:#ef4444">${_lcEsc(d.msg||'실패')}</span>`); }
function realRender(){
  const R=_real; if(!R) return;
  if(!R.ok){ setHtml('real-mode',`<span style="color:#ef4444">${_lcEsc(R.msg||'오류')}</span>`); return; }
  const M=R.mode||{}, H=R.halt||{}, K=R.kill_switch||{}, L=R.loss_check||{}, C=R.config||{}, S=R.snapshot||{};
  const live=M.mode==='live', dry=M.mode==='dryrun', off=M.mode==='off';
  const badge=live?'<span style="background:#7f1d1d;color:#fecaca;padding:4px 10px;border-radius:6px;font-weight:700">🔴 실주문 중 (실제 돈)</span>'
    :dry?'<span style="background:#1e3a5f;color:#bfdbfe;padding:4px 10px;border-radius:6px;font-weight:700">🧪 드라이런 (주문 안 냄)</span>'
    :'<span style="background:#334155;color:#cbd5e1;padding:4px 10px;border-radius:6px;font-weight:700">⏸ 꺼짐</span>';
  const conn=R.connected?`<span style="color:#10b981">✓ 본계좌 연결 확인됨 (잔고 ${_lcEsc((S.date||'')+' '+(S.time||''))})</span>`
    :'<span style="color:#fbbf24">⚠ 아직 본계좌 연결 확인 전 — [🔎 본계좌 잔고 조회]로 잔고가 보이는지 먼저 확인하세요(실주문은 그 뒤에만 켤 수 있음)</span>';
  const halt=H.on?`<div style="margin-top:8px;padding:8px 10px;border-radius:6px;background:rgba(239,68,68,.08);border:1px solid #7f1d1d;color:#fca5a5;font-size:13px">🛑 신규 매수 정지 중 — ${_lcEsc(H.reason_text||'')} ${_lcEsc(H.detail||'')} <span style="color:#94a3b8">(${_lcEsc(H.engaged_at||'')}${H.until?' · '+_lcEsc(H.until)+' 하루만':' · 직접 풀 때까지'})</span>
      <button class="runbtn" style="margin-left:8px" onclick="realHalt('release')">▶ 신규 매수 재개</button></div>`
    :`<div style="margin-top:8px;font-size:12px;color:#94a3b8">신규 매수: 정상 <button class="runbtn" style="margin-left:6px" onclick="realHalt('engage')">⏸ 신규 매수 정지(매도는 계속)</button></div>`;
  const ks=K.on?`<div style="margin-top:6px;color:#fca5a5;font-size:12px">⚠ 정지 스위치 작동 중(${K.account==='all'?'전체 계좌':'본계좌'}: ${_lcEsc(K.reason||'')}) — 본계좌 신규 매수 안 함(매도는 계속). 해제: python kill_switch.py release ${K.account==='all'?'':'real '}"확인 내용"</div>`:'';
  const lim=C.daily_loss_limit?`-${fmt(C.daily_loss_limit)}원 (${_lcEsc(C.loss_action_label||'')})`:'없음';
  const capTxt=Object.keys(C.cap||{}).length?Object.entries(C.cap).map(([k,v])=>_lcEsc(k)+' '+fmt(v)+'원').join(', ')+' (나머지 균등)':'없음(전부 균등)';
  const lc=L.time?`마지막 판정 ${_lcEsc(L.time)} · 프로그램 몫 오늘 손익 <b class="${clr(L.pnl)}">${fmt(L.pnl)}원</b> (종목 ${L.n||0}개)${L.hit?' → <b style="color:#ef4444">한도 도달</b>':''}`:'아직 판정 기록 없음(매매 실행 때 판정)';
  const hist=(R.mode_history||[]).slice(0,5).map(h=>`<div>· ${_lcEsc(h.changed_at)} ${_lcEsc(h.prev||'')} → <b>${_lcEsc(h.mode)}</b>${h.note?' — '+_lcEsc(h.note):''}</div>`).join('');
  const wMir=C.mirror?'<div style="margin-top:6px;color:#fbbf24;font-size:12px">ℹ 본계좌 설정을 아직 저장한 적 없음 — 지금은 키움 안C(모의) 설정을 그대로 따릅니다. 아래 칸에서 고치고 저장하면 그때부터 따로.</div>':'';
  const wFb=C.fallback?`<div style="margin-top:6px;color:#ef4444;font-size:12px">⛔ 설정 파일 문제로 기본값이 읽혔습니다 — 본계좌는 이 상태에서 새로 사지 않습니다: ${_lcEsc(C.fallback)}</div>`:'';
  const wRun=!R.ever_ran?'<div style="margin-top:6px;color:#fbbf24;font-size:12px">ℹ 본계좌 작업이 아직 한 번도 돌지 않았습니다 — 관리자 권한으로 register_tasks.bat 를 한 번 실행해 작업(평일 09:00·15:21·15:40)을 등록하세요.</div>':'';
  setHtml('real-mode', `<div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">${badge}
      <button class="runbtn" ${dry?'disabled style="opacity:.5"':''} onclick="realSetMode('dryrun')">🧪 드라이런</button>
      <button class="runbtn" style="background:#b91c1c;color:#fff;${live?'opacity:.5':''}" ${live?'disabled':''} onclick="realSetMode('live')">🔴 실주문 켜기</button>
      <button class="runbtn" ${off?'disabled style="opacity:.5"':''} onclick="realSetMode('off')">⏸ 끄기</button>
      <button class="runbtn" onclick="runRealStatus()" title="본계좌 잔고만 조회(주문 없음) — 앱키·계좌 연결 확인용. 매매 시간대(08:40~09:25·15:00~15:45)엔 막힘">🔎 본계좌 잔고 조회</button>
      <button class="runbtn" onclick="realLoad()" title="다시 불러오기">↺</button></div>
    <div style="margin-top:8px;font-size:12px">${conn}</div>
    <div style="margin-top:6px;font-size:12px;color:#cbd5e1">일일 손실 한도: <b>${lim}</b> · ${lc}</div>
    <div style="margin-top:4px;font-size:12px;color:#cbd5e1">매매 방식(전략별): <b>${_realScoreTxt(C)}</b> · 전략 총액 상한: <b>${capTxt}</b></div>
    ${halt}${ks}${wMir}${wFb}${wRun}
    <details style="margin-top:8px"><summary style="cursor:pointer;font-size:12px;color:#94a3b8">모드 변경 기록 · 동작 방식</summary>
      <div style="font-size:12px;color:#cbd5e1;margin-top:4px;line-height:1.7">${hist||'<span style="color:#64748b">아직 없음</span>'}
      <div style="margin-top:6px;color:#94a3b8">· 매수: 평일 09:00 — 지정가 = 전일 종가 +6호가(그 아래면 즉시 체결, 시가가 그 위면 미체결로 남았다가 마감 때 취소 · 미수 없음, §143) · 주문가능금액(100% 현금 기준)을 남은 빈 칸 수로 나눠 균등
      <br>· 매도: 15:21 만기·손절·서킷브레이커(마감 동시호가 시장가) · 익절은 매일 아침 지정가 — 프로그램이 산 수량만
      <br>· 직접 산 종목: 칸·매도·손절 계산에서 빠지고, 이미 가진 종목은 새로 사지 않음
      <br>· 일일 손실 한도: 09:00·15:21 에 프로그램 몫의 오늘 손익(전일 종가 대비)을 보고 넘으면 신규 매수 정지(매도는 계속)
      <br>· 텔레그램: 본계좌 알림은 [키움 본계좌]로 시작 · 드라이런 결과는 🧪</div></div></details>
    <div id="real-msg" style="margin-top:6px;font-size:12px"></div>`);
  // 잔고
  const bal=[];
  if(S.deposit!=null){
    bal.push(`<div class="stat"><div class="v" style="font-size:20px">${fmt(S.deposit)}원</div><div class="l">주문가능(100% 현금)</div></div>`);
    if(S.total_eval!=null) bal.push(`<div class="stat"><div class="v">${fmt(S.total_eval)}원</div><div class="l">총평가(직접 보유 포함)</div></div>`);
    if(S.own_eval!=null) bal.push(`<div class="stat"><div class="v" style="font-size:20px">${fmt(S.own_eval)}원</div><div class="l">자동매매 평가(${S.own_n||0}종목)</div></div>`);
    if(S.day_pnl!=null) bal.push(`<div class="stat"><div class="v ${clr(S.day_pnl)}" style="font-size:20px">${fmt(S.day_pnl)}원</div><div class="l">자동매매 오늘 손익</div></div>`);
    if(S.uncl) bal.push(`<div class="stat"><div class="v neg" style="font-size:20px">${fmt(S.uncl)}원</div><div class="l">현금 미수금(매수 중단)</div></div>`);
    bal.push(`<div class="stat"><div class="v" style="font-size:14px">${_lcEsc((S.date||'')+' '+(S.time||''))}</div><div class="l">스냅샷 기준</div></div>`);
  }
  // [§121] 투자 원금 · 현재 평가(자동매매 기준) · 투자일부터 누적 수익
  const P=R.perf, dd=x=>x?x.slice(0,4)+'-'+x.slice(4,6)+'-'+x.slice(6,8):'';
  if(P){
    const flows=(P.flows||[]).map(f=>`${dd(f.date)} ${f.amount>0?'입금':'출금'} ${fmt(Math.abs(f.amount))}원`).join('\\n');
    const man=P.source==='manual', pr=P.principal||{};
    bal.push(`<div class="stat" title="${man?`투자 원금 = 직접 넣은 원금 ${fmt(pr.amount)}원(기준일 ${dd(pr.date)}${pr.note?' · '+_lcEsc(pr.note):''}, ${_lcEsc(pr.at||'')} 입력) + 기준일 뒤 키움 입출금 ${P.n_flows}건`:`투자 원금 = 키움 입출금 내역의 입금 − 출금(이자·배당 제외) · ${P.n_flows}건`}\\n${_lcEsc(flows)}\\n조회 ${_lcEsc(P.fetched||'')}"><div class="v" style="font-size:20px">${fmt(P.invested)}원</div><div class="l">투자 원금(${man?'직접 입력 + 이후 입출금':'입금−출금'}) <button class="runbtn" style="font-size:10px;padding:0 5px" onclick="realPrincipal()">원금 설정</button></div></div>`);
    bal.push(`<div class="stat" title="총평가 − 직접 산 종목의 평가손익${P.manual_pnl?(' ('+fmt(P.manual_pnl)+'원)'):''} — 자동매매 성과만 보려고 직접 보유분은 산 값으로 침"><div class="v" style="font-size:20px">${fmt(P.value)}원</div><div class="l">현재 평가(자동매매 기준)</div></div>`);
    bal.push(`<div class="stat"><div class="v ${clr(P.profit)}" style="font-size:20px">${P.profit>0?'+':''}${fmt(P.profit)}원 <span style="font-size:14px">(${P.pct>0?'+':''}${P.pct}%)</span></div><div class="l">투자일 ${dd(P.start)}부터 ${P.days!=null?P.days+'일':''} 누적</div></div>`);
  } else if(S.deposit!=null){
    bal.push(`<div class="stat" title="키움 입출금 내역에 입금이 안 보이면 원금을 직접 넣으세요(§150)"><div class="v" style="font-size:13px;color:#9ca3af">원금을 알 수 없음</div><div class="l">투자 원금·누적 수익률 <button class="runbtn" style="font-size:10px;padding:0 5px" onclick="realPrincipal()">원금 설정</button></div></div>`);
  }
  setHtml('real-bal', bal.join('')||'<div style="color:#9ca3af;font-size:13px">아직 본계좌 스냅샷 없음 — [🔎 본계좌 잔고 조회] 또는 첫 실행 뒤 표시</div>');
  setHtml('real-bal-note', S.deposit_basis?'— 매수 예산 기준: '+_lcEsc(S.deposit_basis):'');
  fillSlots('real-slots', R.slot_status||[]);
  const pos=R.positions||[];
  // [§122] 칸이 차서 못 산 신호
  const MS=(R.missed||{}), mr=MS.rows||[], d8=x=>x&&x.length===8?x.slice(4,6)+'/'+x.slice(6,8):(x||'');
  setHtml('real-missed', mr.length?mr.map(r=>`<tr><td>${d8(String(r.date||''))}</td><td>${_lcEsc(r.strategy||'')}</td>
    <td>${_lcEsc(r.name||'')} <span style="color:#64748b">${_lcEsc(r.code||'')}</span></td>
    <td class="r">${r.score===''||r.score==null?'-':Number(r.score).toFixed(2)}</td><td class="r">${r.close?fmt(r.close):'-'}</td>
    <td class="r">${r.last_close?fmt(r.last_close):'-'}</td>
    <td class="r ${r.ret_pct==null?'':clr(r.ret_pct)}">${r.ret_pct==null?'-':((r.ret_pct>0?'+':'')+r.ret_pct+'%')}</td>
    <td style="font-size:12px;color:#94a3b8">${_lcEsc(r.why||'')}</td></tr>`).join('')
    :'<tr><td colspan="8" style="color:#8b949e;text-align:center">기록 없음 — 칸이 모자라 못 산 신호가 생기면 여기에 쌓입니다</td></tr>');
  rmRender(R.manual);                                                   // [§138]
  if(MS.last_date) setHtml('real-missed-note',`— 강도는 통과했는데 빈 칸이 없어 차례가 오지 않은 신호(최근 30일) · '이후' = 신호 종가 대비 ${d8(MS.last_date)} 종가 (§122)`);
  setHtml('real-pos', pos.length?pos.map(r=>{
    const ev=(r.evlt_amt!=null&&r.evlt_amt!=='')?r.evlt_amt:(Number(r.qty)||0)*(Number(r.cur_price)||0);
    const part=r.bot&&Number(r.bot_qty)!==Number(r.qty)?` <span style="color:#38bdf8">(자동 ${fmt(r.bot_qty)})</span>`:'';
    return `<tr><td style="font-weight:500">${_lcEsc(r.code)} ${_lcEsc(r.name)}</td>
      <td>${r.bot?'<b style="color:#38bdf8">자동매매</b>'+(r.strategy?' <span style="color:#94a3b8;font-size:11px">'+_lcEsc(r.strategy)+'</span>':'')
          +(r.adopted?` <span style="color:#fbbf24;font-size:11px" title="직접 산 것을 ${_lcEsc(String(r.adopted.date||''))} 매수로 편입(§156)">편입</span> <button class="runbtn" style="font-size:10px;padding:0 5px" onclick="adoptUndo('${_lcEsc(r.code)}','${_lcEsc(r.name)}')">되돌리기</button>`:'')
        :`<select style="font-size:12px" onchange="adoptPick('${_lcEsc(r.code)}','${_lcEsc(r.name)}',${Number(r.qty)||0},this)" title="매매 예고를 보고 직접 산 종목이면 전략을 고르세요 — 그 전략 규칙으로 프로그램이 자동 매도(§156)"><option value="">직접 보유</option>${((R.config||{}).strategies||[]).map(s=>`<option value="${_lcEsc(s)}">→ ${_lcEsc(s)}</option>`).join('')}</select>`}</td>
      <td class="r">${fmt(r.qty)}${part}</td><td class="r">${fmt(r.avg_price)}</td><td class="r">${fmt(r.cur_price)}</td><td class="r">${fmt(ev)}원</td>
      <td class="r ${clr(r.pnl)}" style="font-weight:600">${r.pnl==null?'-':fmt(r.pnl)+'원'}</td>
      <td class="r ${clr(r.pnl_pct)}" style="font-weight:600">${r.pnl_pct==null?'-':pct(r.pnl_pct)}</td>
      <td>${r.bot?`<button class="runbtn" style="font-size:11px;padding:1px 6px" onclick="hrOpen('${_lcEsc(r.code)}')" title="매도 예정일까지 더 들고 갈지 과거 같은 전략 매매로 따져 봄(주문 없음, §151)">보유 재점검</button>`:''}</td></tr>`;
  }).join(''):'<tr><td colspan="9" style="color:#9ca3af;text-align:center">보유 없음(또는 아직 스냅샷 없음)</td></tr>');
  if(_hrCode) hrLoad(_hrCode);
  const sideTxt={buy:'<b style="color:#10b981">매수</b>',sell:'<b style="color:#ef4444">매도</b>',tp_sell:'<span style="color:#fbbf24">익절 지정가</span>',buy_cancel:'<span style="color:#94a3b8">매수 취소</span>'};
  const dr=R.dryrun||[];
  setHtml('real-dry', dr.length?dr.slice(0,120).map(r=>`<tr><td class="r" style="font-size:12px">${_lcEsc(_vcD(String(r.date||'')))}</td>
      <td class="r" style="font-size:12px">${_lcEsc(String(r.time||'').slice(0,5))}</td><td>${sideTxt[r.side]||_lcEsc(r.side)}</td>
      <td>${_lcEsc(r.name)} <span style="color:#94a3b8;font-size:12px">${_lcEsc(r.code)}</span></td><td style="color:#94a3b8;font-size:12px">${_lcEsc(r.strategy)}</td>
      <td class="r">${fmt(r.qty)}</td><td class="r">${fmt(r.price)}</td><td style="font-size:12px;color:#94a3b8">${_lcEsc(r.msg)}</td></tr>`).join('')
    :'<tr><td colspan="8" style="color:#9ca3af;text-align:center">드라이런 기록 없음</td></tr>');
  fillOrders('real-orders','real-ord-cnt', R.trades, R.trade_total, {adjust:true});   // [§144] 매수 금액 출처·조정
  realStratPct(R.strat_pct);                                                           // [§150]
  const lg=document.getElementById('real-log');
  if(lg) lg.textContent=(R.log||'(오늘 본계좌 실행 기록 없음)')+(R.status_log?'\\n\\n[잔고 조회 버튼 기록]\\n'+R.status_log:'');
}
async function realSetMode(mode){
  const R=_real||{}, cur=(R.mode||{}).mode, C=R.config||{};
  let d;
  if(mode==='live'){
    if(!R.connected){ alert('본계좌 연결이 아직 확인되지 않았습니다.\\n[🔎 본계좌 잔고 조회]로 잔고가 보이는지 먼저 확인하세요.'); return; }
    const lim=C.daily_loss_limit?('-'+fmt(C.daily_loss_limit)+'원'):'없음(설정 권장)';
    if(!confirm('[1/2] 🔴 키움 본계좌 실주문을 켭니다.\\n\\n다음 매매 시각(평일 09:00 매수 · 15:21 매도)부터 실제 돈으로 주문합니다.'
      +'\\n· 전략: '+(C.strategies||[]).join(', ')+(C.mirror?' (본계좌 설정 저장 전 — 안C 설정을 따름)':'')
      +'\\n· 매매 방식(전략별): '+_realScoreTxt(C)
      +'\\n· 최대 보유: '+(C.max_hold||'기본')+'종목 — 주문가능금액(100% 현금)을 남은 빈 칸 수로 나눠 매수(지정가 = 전일 종가 +6호가)'
      +(Object.keys(C.cap||{}).length?'\\n· 전략 총액 상한: '+Object.entries(C.cap).map(([k,v])=>k+' '+fmt(v)+'원').join(', ')+' (나머지 전략은 균등)':'')
      +'\\n· 일일 손실 한도: '+lim
      +'\\n· 직접 산 종목은 건드리지 않음 · 계좌의 주문가능 현금 전부가 매수 예산'
      +'\\n· 장중(09:00 뒤)에 켜면 오늘 오후 보조 매수는 건너뛰고 다음 거래일 09:00 부터 삽니다\\n\\n계속할까요?')) return;
    const note=prompt('[2/2] 정말로 실주문을 켭니다. 확인을 위해 "실주문" 이라고 입력하세요(뒤에 메모를 붙여도 됩니다).','');
    if(note==null) return;
    if(note.indexOf('실주문')<0){ alert('"실주문" 이 입력되지 않아 취소했습니다.'); return; }
    d=await _realPost('/api/real/mode',{mode:'live',confirm:2,note:note});
  } else {
    const n=R.bot_positions||0;
    const warn=(cur==='live'&&n>0)?('\\n\\n⚠ 자동매매로 산 종목이 '+n+'개 있습니다. '+(mode==='dryrun'?'드라이런':'끄기')
      +'로 바꾸면 이 종목들의 만기·손절·익절 매도도 실제로 나가지 않습니다(직접 관리해야 함).\\n새로 사는 것만 멈추려면 취소하고 [신규 매수 정지]를 쓰세요.'):'';
    if(!confirm('[1/2] 본계좌 모드를 '+(mode==='dryrun'?'🧪 드라이런(주문 안 냄)':'⏸ 끄기(본계좌 매매·신호를 아예 안 돌림)')+' 로 바꿉니다.'+warn+'\\n\\n계속할까요?')) return;
    if(!confirm('[2/2] 정말로 바꿀까요?')) return;
    d=await _realPost('/api/real/mode',{mode:mode,confirm:2});
  }
  await realLoad(); _realMsg(d);
}
async function realHalt(act){
  let d;
  if(act==='release'){
    if(!confirm('[1/2] 본계좌 신규 매수를 다시 켭니다. 정지 사유를 확인하셨나요?')) return;
    if(!confirm('[2/2] 정말로 재개할까요? 다음 매매 시각부터 다시 삽니다.')) return;
    d=await _realPost('/api/real/halt',{action:'release',confirm:2});
  } else {
    if(!confirm('본계좌 신규 매수를 멈춥니다(만기·손절·익절 매도는 계속). 다시 사려면 [신규 매수 재개]를 눌러야 합니다. 계속할까요?')) return;
    d=await _realPost('/api/real/halt',{action:'engage',confirm:1});
  }
  await realLoad(); _realMsg(d);
}
async function runRealStatus(){
  let d={};
  try{ const r=await fetch('/api/run/real_status',{method:'POST',headers:{'X-Dashboard-Action':'1'}}); d=await r.json(); }
  catch(e){ d={ok:false,msg:e.message}; }
  setHtml('real-msg', d.ok?'<span style="color:#10b981">✓ 본계좌 잔고 조회 시작(주문 없음) — 20초 뒤 자동으로 다시 불러옵니다</span>'
                         :`<span style="color:#ef4444">${_lcEsc(d.msg||'실행 실패')}</span>`);
  if(d.ok) setTimeout(realLoad, 20000);
}

// ══ 2026-10-22 AI·강도 가상매매 전략 설정(§68) — 강도매매 탭. 모의계좌 설정과 같은 모양, 다른 파일(실계좌 무관) ══
let _vc=null, _vcDraft=null;
async function vcLoad(){
  try{ _vc=await fetch('/api/virtual_config').then(r=>r.json()); }
  catch(e){ setHtml('vc-strength',`<span style="color:#ef4444">설정 로드 실패: ${_lcEsc(e.message)}</span>`); return; }
  _vcDraft=JSON.parse(JSON.stringify(_vc.draft)); vcRender();
}
function _vcEng(n){ return ((_vc&&_vc.engines)||[]).find(e=>e.engine===n)||{}; }
function _vcSorted(){ return ((_vc&&_vc.engines)||[]).slice().sort((x,y)=>x.engine.localeCompare(y.engine,'en',{sensitivity:'base',numeric:true})); }
function _vcLive(eng){ const ln=(_vc.aliases||{})[eng]||eng; return (_vc.live_names||[]).includes(ln); }
function _vcD(s){ return s&&s.length===8?s.slice(0,4)+'-'+s.slice(4,6)+'-'+s.slice(6):(s||''); }
function vcRender(){
  if(!_vc) return;
  const V=_vc, D=_vcDraft;
  const inp='background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:6px;padding:3px 5px';
  const opts=sel=>_vcSorted().map(e=>`<option value="${_lcEsc(e.engine)}"${e.engine===sel?' selected':''}>${_lcEsc(e.engine)} — ${_lcEsc(e.title)}</option>`).join('');
  const card=p=>{
    const P=D[p], tot=P.strategies.reduce((t,s)=>t+(Number(s.slots)||0),0), isAI=p==='ai';
    const rows=P.strategies.map((s,i)=>{ const e=_vcEng(s.engine), live=_vcLive(s.engine);
      return `<tr>
        <td style="white-space:nowrap">${i+1}
          <button class="runbtn" style="padding:0 6px" onclick="vcMove('${p}',${i},-1)">▲</button>
          <button class="runbtn" style="padding:0 6px" onclick="vcMove('${p}',${i},1)">▼</button></td>
        <td><select style="${inp};max-width:330px" onchange="vcSet('${p}',${i},'engine',this.value)">${opts(s.engine)}</select>
          <div style="font-size:11px;color:${live?'#64748b':'#38bdf8'}">${live?'모의계좌 신호를 그대로 씀':'가상 전용 신호를 매일 18:31 새로 만듦(주문 없음)'}</div>
          ${e.note?`<div style="color:#fbbf24;font-size:11px;max-width:340px">⚠ ${_lcEsc(e.note)}</div>`:''}
          ${isAI?((V.ai_engines||[]).includes(s.engine)?`<div style="color:#64748b;font-size:11px">AI 모델 포함(학습 ${_lcEsc(V.ai_trained||'')})</div>`
            :'<div style="color:#fbbf24;font-size:11px">AI 모델에 없음 — 저장하면 AI 재학습(수 분), 그 전엔 점수 없음(면제가 아니면 안 삼)</div>'):''}
          ${(!isAI&&(P.strength_version||'v2')==='v2')?((V.v2_models||{})[s.engine]?`<div style="color:#64748b;font-size:11px">v2 모델: ${_lcEsc(V.v2_models[s.engine].trained)} · 학습 ${V.v2_models[s.engine].n}건</div>`
            :'<div style="color:#fbbf24;font-size:11px">v2 모델 없음 — 저장하면 학습(1~3분), 그 전엔 v1 점수로 대체</div>'):''}</td>
        <td>${P.slot_mode==='pool'?'<span style="color:#64748b;font-size:11px" title="칸 없음 모드 — 전략별 칸 수는 쓰지 않음">공유</span>':`<input type="number" min="1" max="${V.slot_max||10}" step="1" value="${s.slots}" style="${inp};width:52px" onchange="vcSet('${p}',${i},'slots',this.value)">`}</td>
        <td style="text-align:center"><input type="checkbox" ${s.exempt?'checked':''} onchange="vcSet('${p}',${i},'exempt',this.checked)" title="체크하면 기준과 상관없이 후보(후보가 많으면 순위 높은 순)"></td>
        <td>${s.exempt?'<span style="color:#64748b;font-size:11px">면제</span>':`<input type="number" min="0" max="10" step="0.1" placeholder="${P.min_score==null?'기본 없음':'기본 '+P.min_score}" value="${s.min_score==null?'':s.min_score}" style="${inp};width:70px${s.min_score!=null?';border-color:#38bdf8':''}" title="이 전략만의 기준 — 비우면 위의 기본 기준" onchange="vcSet('${p}',${i},'min_score',this.value)">`}</td>
        <td><input type="number" step="1" min="-50" max="-1" placeholder="없음" value="${s.stop==null?'':s.stop}" style="${inp};width:64px" onchange="vcSet('${p}',${i},'stop',this.value)"></td>
        <td><input type="number" step="1" min="1" max="300" placeholder="없음" value="${s.take==null?'':s.take}" style="${inp};width:64px" onchange="vcSet('${p}',${i},'take',this.value)"></td>
        <td style="text-align:center"><input type="checkbox" ${s.skip_limitup?'checked':''} onchange="vcSet('${p}',${i},'skip_limitup',this.checked)" title="체크하면 신호일 상한가 마감 종목의 이 전략 신호는 사지 않음"></td>
        <td style="color:#94a3b8">${e.holding??s.holding}일</td>
        <td><button class="runbtn" style="padding:0 7px" onclick="vcDel('${p}',${i})">✕</button></td></tr>`; }).join('');
    const thr=isAI
      ? `<label style="font-size:13px;color:#cbd5e1" title="개선 AI 점수(0~10, 5 = 그 전략 과거 신호 중 보통) 이 값 이상만 삼. 비우면 기준 없이 점수 높은 순 · 11-02 신호부터 적용(그 전 신호는 옛 AI 확률 순)">기본 AI 점수 기준 ≥
           <input type="number" min="0" max="10" step="0.1" placeholder="없음" value="${P.min_score==null?'':P.min_score}" style="${inp};width:68px" onchange="vcSetP('${p}','min_score',this.value)"></label>`
      : `<label style="font-size:13px;color:#cbd5e1" title="강도 점수(0~10) 이 값 이상만 삼. 비우면 기준 없이 강도 높은 순">기본 강도 기준 ≥
           <input type="number" min="0" max="10" step="0.1" placeholder="없음" value="${P.min_score==null?'':P.min_score}" style="${inp};width:62px" onchange="vcSetP('${p}','min_score',this.value)"></label>
         <select style="${inp};font-size:12px" onchange="vcSetP('${p}','strength_version',this.value)">
           <option value="v1"${(P.strength_version||'v2')==='v1'?' selected':''}>강도 v1(공통·예전 방식)</option>
           <option value="v2"${(P.strength_version||'v2')==='v2'?' selected':''}>강도 v2(전략별)</option></select>`;
    return `<div style="flex:1;min-width:560px;background:#0f172a;border:1px solid #1e293b;border-radius:10px;padding:10px 12px">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
        <b style="font-size:14px">${isAI?'🤖':'💪'} ${_lcEsc(V.labels[p])} <span style="font-size:11px;color:#64748b;font-weight:400">${isAI?'AI 점수 높은 순':'강도 높은 순'}</span></b>
        ${thr}
        <select style="${inp};font-size:12px" title="전략별 칸 / 칸 없음(조건 넘은 신호를 전체 10종목까지, 같은 날 후보는 ${isAI?'AI 점수(전략마다 0~10 으로 맞춘 값)':'전략 안 순위(강도 백분위)'} 높은 순)" onchange="vcSetP('${p}','slot_mode',this.value)">
          <option value="slots"${(P.slot_mode||'slots')==='slots'?' selected':''}>전략별 칸</option>
          <option value="pool"${P.slot_mode==='pool'?' selected':''}>칸 없음(전체 10종목)</option></select>
        ${P.slot_mode==='pool'?`<span style="font-size:12px;color:#38bdf8">칸 없음 · 전체 ${V.slots_total}종목</span>`
          :`<span style="font-size:12px;color:#10b981" title="[§139] 전략마다 칸을 따로 줌 — 전체 칸 = 칸 합. 돈은 ${Math.round((V.capital0||20000000)/1e4).toLocaleString()}만 하나를 남은 빈 칸으로 나눔(칸이 많을수록 한 종목 금액이 작아짐)">전체 ${tot}칸 (≈${Math.round((V.capital0||20000000)/1e4/Math.max(1,tot))}만 원/칸)</span>
           ${P.strategies.some(s=>Number(s.slots)!==(V.default_slots||4))?`<button class="runbtn" style="padding:0 6px;font-size:11px" onclick="vcAllSlots('${p}')">모두 ${V.default_slots||4}칸</button>`:''}`}</div>
      <table style="font-size:12px;margin-top:6px;width:100%"><thead><tr><th>순서</th><th>전략</th><th>슬롯</th>
        <th title="기준과 상관없이 후보">${isAI?'AI 기준 면제':'강도 면제'}</th><th title="전략마다 다른 기준 — 비우면 위의 기본 기준">${isAI?'AI 기준':'강도 기준'}</th><th title="매일 종가로 판정 → 그 종가에 청산">손절 %</th><th title="매일 종가로 판정 → 그 종가에 청산">익절 %</th><th title="신호일에 상한가로 마감(등락률 ≥ +29.5%)한 종목의 이 전략 신호는 사지 않음 — 전략마다 효과가 갈려(§91 검증 — 좋아짐: 52주 신고가·외국인 계열·MACD / 나빠짐: 500일 신고가·신용·스토캐스틱) 전략별로 고름. 토요일 탐색이 해마다 검증해 권장/유지를 알려 줌(§91)">상한가 제외</th><th>보유</th><th></th></tr></thead>
        <tbody>${rows}</tbody></table>
      <div style="display:flex;gap:8px;align-items:center;margin-top:6px;flex-wrap:wrap">
        ${P.strategies.length<V.max_strategies?`<button class="runbtn" onclick="vcAdd('${p}')">+ 전략 추가</button>`:`<span style="font-size:11px;color:#64748b">전략은 최대 ${V.max_strategies}개</span>`}
        <span style="font-size:11px;color:#64748b">순서는 표시용 — 같은 날 후보는 ${isAI?'AI 점수':'강도'} 높은 순으로 담고, 전략마다 슬롯 수까지</span></div>
      <div class="reco-box" data-place="${p}" style="margin-top:8px">${_recoHtml[p]||''}</div></div>`;
  };
  const now=V.active, pend=V.pending;
  const nowTxt=!now?`종전 규칙 — ${_lcEsc(V.legacy_now)}`:now.legacy?`종전 규칙 — ${_lcEsc(now.desc)}`:`${_vcD(now.effective)} 신호부터 적용 중인 설정(저장 ${_lcEsc(now.saved||'')})`;
  const hist=(V.history||[]).map(h=>`<div>· <b>${_vcD(h.effective)==='0000-00-00'?'처음':_vcD(h.effective)+' 신호부터'}</b> ${_lcEsc(h.desc)}</div>`).join('');
  setHtml('vc-strength', `<div style="font-size:12px;color:#94a3b8;margin-bottom:8px">
      지금: <b style="color:#e2e8f0">${nowTxt}</b>${pend?` · <span style="color:#38bdf8">예약: ${_vcD(pend.effective)} 신호부터 새 설정</span>`:''}
      ${V.fallback?` <span style="color:#ef4444">⚠ ${_lcEsc(V.fallback)}</span>`:''}
      · 저장하면 <b>${_vcD(V.effective)} 신호부터</b> 적용(그 전 기록·이미 산 종목은 그대로)</div>
    <div style="display:flex;gap:10px;flex-wrap:wrap">${card('ai')}${card('strength')}</div>
    <div id="vc-ov" style="margin-top:8px">${_ovHtml.vc}</div>
    <div style="display:flex;gap:8px;align-items:center;margin-top:10px;flex-wrap:wrap">
      <button class="runbtn" style="background:#2563eb;color:#fff" onclick="vcSave()">💾 변경 확인 후 저장</button>
      <button class="runbtn" onclick="vcLoad()">↺ 현재 설정 다시 불러오기</button>
      <span id="vc-msg" style="font-size:12px;color:#94a3b8"></span></div>
    <details style="margin-top:8px"><summary style="cursor:pointer;font-size:12px;color:#94a3b8">설정 이력(적용 신호일별)</summary>
      <div style="font-size:12px;color:#cbd5e1;margin-top:4px;line-height:1.7">${hist||'<span style="color:#64748b">아직 없음 — 지금은 종전 규칙</span>'}</div></details>
    <div style="font-size:11px;color:#64748b;margin-top:6px">가상매매는 주문이 없는 장부 시뮬입니다(신호일 종가 진입·왕복 0.33%) · 실제 모의계좌 설정은 🏦 모의계좌 탭 · AI 점수 = 개선 AI(§85, 같은 전략·같은 달 안 수익 순위 학습, 0~10·5=보통) — AI 모델에 없는 전략은 점수가 없어 면제가 아니면 안 삼(저장 후 'AI 학습' 또는 일요일 자동 학습으로 들어감)</div>`);
  ovRefresh(); recoRefresh();
}
// ══ 2026-10-23 전략 겹침 경고(§72) — 모의계좌·가상매매 편집 중인 값으로 바로 점검(서버 표: db/strategy_overlap.json) ══
let _ovT=null; const _ovHtml={lc:'',vc:''};
// ══ 2026-10-30 §86 전략 추천 — 지금까지 돌린 백테스트 종합(기간 백테스트 기록 전부 + 주간 전체) · 편집 중인 값 기준 ══
// [§96.9] 본계좌 전략별 점수 방식·기준 한 줄 — 예: gc_for3d 🤖AI ≥5 · macd_zx 💪강도 v2 ≥5.7
function _realScoreTxt(C){
  const L={v1:'💪강도 v1',v2:'💪강도 v2',ai:'🤖AI'}, by=C.score_by||{}, th=C.min_by||{};
  const ks=(C.strategies||Object.keys(by));
  return ks.length?ks.map(k=>`${k} ${L[by[k]||C.score]||by[k]||C.score} ≥${th[k]??'-'}`).join(' · '):((L[C.score]||C.score||'-'));
}
let _recoT=null; const _recoHtml={};
// [§98] 이 전략이 다른 곳(키움·KIS 모의·본계좌·AI·강도 가상)에서도 쓰이면 어디인지 배지로 — 같은 전략을 겹쳐 시험하지 않게
function _useBadge(uses){
  if(!uses||!uses.length) return '';
  const t=uses.map(u=>`${_lcEsc(u.label)}${u.slots!=null&&u.slots!==''?' '+_lcEsc(String(u.slots))+(typeof u.slots==='number'?'칸':''):''}${u.pending?'(예약)':''}`).join(' · ');
  return ` <span title="이미 쓰는 곳(저장된 설정 기준) — AI·강도 가상매매에 같은 전략을 두는 건 점수 방식만 다르게 비교하는 것" style="font-size:10px;font-weight:400;color:#fcd34d;background:rgba(252,211,77,.1);border:1px solid rgba(252,211,77,.35);border-radius:4px;padding:0 4px;white-space:nowrap">📍 ${t}</span>`;
}
function recoRefresh(){ clearTimeout(_recoT); _recoT=setTimeout(_recoRun,400); }
async function _recoRun(){
  const places={};
  if(typeof _lcDraft!=='undefined'&&_lcDraft){ ['kiwoom','kis'].forEach(a=>{ if(_lcDraft[a]) places[a]=_lcDraft[a].strategies.map(s=>s.engine); }); }
  if(typeof _vcDraft!=='undefined'&&_vcDraft){ ['ai','strength'].forEach(p=>{ if(_vcDraft[p]) places[p]=_vcDraft[p].strategies.map(s=>s.engine); }); }
  if(!Object.keys(places).length) return;
  let d; try{ d=await fetch('/api/strategy_reco?places='+encodeURIComponent(JSON.stringify(places))).then(r=>r.json()); }catch(e){ return; }
  Object.keys(places).forEach(pl=>{
    let h;
    if(!d||!d.ok){ h=`<div style="font-size:12px;color:#64748b">추천을 만들지 못했습니다${d&&d.msg?' — '+_lcEsc(d.msg):''}</div>`; }
    else{
      const P=(d.places||{})[pl]||{recos:[],selected:[]}, I=d.info||{};
      const isLc=pl==='kiwoom'||pl==='kis';
      const sg=v=>v==null?'-':((v>=0?'+':'')+Number(v).toFixed(1));
      const fam=P.family||'v2';
      const rows=(P.recos||[]).map(r=>{
        const A=r.advice;
        const preO=(A&&A.status==='권장')?{sv:fam,th:A.best.th,stop:A.best.stop,take:A.best.take,lu:A.best.lu}
                  :(A&&A.status==='유지')?{}:(r.best?{sv:r.best.sv,th:r.best.th,stop:r.best.stop,take:r.best.take,lu:!!r.best.lu}:{});
        const pre=JSON.stringify(preO).replace(/"/g,'&quot;');
        const warn=(r.overlap||[]).map(o=>`⚠ ${_lcEsc(o.engine)} 와 같은 날 같은 종목 ${o.same}%`);
        const aiTxt=(pl==='ai'||pl==='strength')&&r.ai?` · AI 고르기 효과 ${sg(r.ai.ai)}%p(v2 ${sg(r.ai.v2)})`:'';
        const aiMiss=pl==='ai'&&!r.in_ai_model?' · <span style="color:#fbbf24">AI 모델에 없음(추가해 저장하면 학습)</span>':'';
        return `<tr><td style="font-weight:600">${_lcEsc(r.engine)}${_useBadge(r.used_elsewhere)}</td>
          <td class="r" style="font-weight:700;color:${r.score>=80?'#10b981':'#93c5fd'}">${r.score}</td>
          <td style="font-size:11px;color:#cbd5e1">CAGR ${sg(r.cagr)}% · MDD ${r.mdd==null?'-':r.mdd+'%'} · 해 플러스 ${r.pos}% · 근거 ${r.n}건${aiTxt}${aiMiss}
            ${(A&&A.status)?_advHtml(A,fam):(r.best?`<div style="color:#38bdf8">권장(내 백테스트 실험): ${_lcEsc(r.best.text)} (점수 ${r.best.score}, CAGR ${sg(r.best.cagr)}%, ${r.best.n}회)</div>`:'')}
            ${warn.length?`<div style="color:#fcd34d">${warn.join(' · ')}</div>`:''}</td>
          <td><button class="runbtn" style="padding:0 8px" title="편집 중인 초안에 넣기(권장 설정 포함) — 저장은 위 '변경 확인 후 저장'(두 번 확인)" onclick="${isLc?'lcAddReco':'vcAddReco'}('${pl}','${_lcEsc(r.engine)}',this.dataset.pre)" data-pre="${pre}">+ 추가</button></td></tr>`;}).join('');
      const selTxt=(P.selected||[]).map(x=>`${_lcEsc(x.engine)} ${x.score==null?'-':x.score}${x.score!=null&&(x.score<50||(x.cagr!=null&&x.cagr<0))?'<span style="color:#f87171">(약함)</span>':''}${_useBadge(x.used_elsewhere)}`).join(' · ');
      const selAdv=(P.selected||[]).filter(x=>x.advice&&x.advice.status).map(x=>{
        const A=x.advice, pre=JSON.stringify({sv:fam,th:A.best.th,stop:A.best.stop,take:A.best.take,lu:A.best.lu}).replace(/"/g,'&quot;');
        const same=A.current&&A.current.th==A.best.th&&A.current.stop==A.best.stop&&A.current.take==A.best.take
                   &&(A.best.lu==null||!!A.current.lu===!!A.best.lu);           // [§91] 옛 탐색 결과(lu 없음)는 비교에서 뺌
        return `<tr><td style="font-weight:600;white-space:nowrap">${_lcEsc(x.engine)}</td><td style="font-size:11px">${_advHtml(A,fam)}</td>
          <td>${A.status==='권장'&&!same?`<button class="runbtn" style="padding:0 8px" title="초안의 그 전략 줄에 권장 강도·손절·익절(·상한가 제외)을 넣음 — 저장은 두 번 확인" onclick="${isLc?'lcApplyAdv':'vcApplyAdv'}('${pl}','${_lcEsc(x.engine)}',this.dataset.pre)" data-pre="${pre}">권장값 적용</button>`:(same?'<span style="color:#10b981;font-size:11px">지금 = 권장</span>':'')}</td></tr>`;}).join('');
      const sw=d.sweep;
      h=`<details ${rows?'open':''} style="background:rgba(56,189,248,.05);border:1px solid #1e3a5f;border-radius:6px;padding:5px 8px">
        <summary style="cursor:pointer;font-size:12px;color:#93c5fd"><b>💡 추천 전략</b> — 안 고른 전략 중 백테스트 종합 점수 ${d.min_score}↑·CAGR+·해 절반 이상 플러스 ${rows?((P.recos||[]).length+'개'):'— 지금은 조건을 넘는 전략 없음'}</summary>
        ${rows?`<table style="font-size:12px;width:100%;margin-top:4px"><thead><tr><th>전략</th><th class="r" title="0~100, 50=보통. 기록마다 그 실험 안 순위(CAGR 35%·샤프 25%·MDD 20%·해마다 플러스 20%)를 기간·최근성으로 가중 평균">점수</th><th>근거</th><th></th></tr></thead><tbody>${rows}</tbody></table>`:''}
        <div style="margin-top:6px;font-size:12px;color:#93c5fd"><b>🎯 지금 고른 전략의 강도·손절·익절</b> <span style="font-size:11px;color:#64748b">${sw?`— ${sw.fine?'주말 촘촘 탐색(강도 0.1·손절 1%p·익절 2%p, 주변 평균으로 고름)':'탐색'} ${_lcEsc(sw.generated||'')} · ${sw.from_year}년~ · 강도 ${fam==='ai'?'AI':fam} 기준`:'— 탐색 결과 없음(토요일 02:00 자동 또는 데이터+로그 탭 [설정 탐색])'}</span></div>
        ${selAdv?`<table style="font-size:12px;width:100%">${selAdv}</table>`:''}
        <div style="font-size:11px;color:#64748b;margin-top:4px">지금 고른 전략 점수: ${selTxt||'-'}<br>근거: 기간 백테스트 ${I.n_jobs||0}회 + 주간 전체(${_lcEsc(I.full||'없음')})${I.sweep?` + 설정 탐색 표본 밖 성적(${I.sweep.n}전략)`:''} · 최근·긴 기간일수록 무게↑, 10-24 전 계산 규칙 결과는 절반 · 과거 성적 순위라 운이 섞입니다(검토할 후보이지 보증 아님)</div></details>`;
    }
    _recoHtml[pl]=h;
    document.querySelectorAll(`.reco-box[data-place="${pl}"]`).forEach(el=>{ el.innerHTML=h; });
  });
}
function _recoPre(pre){ try{ return JSON.parse(pre||'{}'); }catch(e){ return {}; } }
// [§87] 강도·손절·익절 탐색 결과 한 줄 — 권장이면 값과 (지금 설정 / 기본) 비교, 유지면 그 이유
function _advHtml(A,fam){
  const sg=v=>v==null?'-':((v>=0?'+':'')+Number(v).toFixed(1));
  const thT=v=>v==null?'강도 기준 없음(순서만)':`강도 ${fam==='ai'?'AI':fam} ≥${v}`;
  const combo=b=>`${thT(b.th)} · ${b.stop==null?'손절 없음':'손절 '+b.stop+'%'} · ${b.take==null?'익절 없음':'익절 +'+b.take+'%'}${b.lu?' · 상한가 마감 신호 제외':''}`;
  const st=x=>x?`연 ${sg(x.cagr)}% / 해 MDD ${x.mdd}% / 해 ${x.n_year}건`:'-';
  const cur=A.current&&A.current.stats?` · 지금 설정(${combo(A.current)}) ${st(A.current.stats)}`:'';
  const chk=`해마다 검증 ${A.wins}(그 해 이전만 보고 고른 값이 기본보다 나았던 해) · 표본 밖 누적 ${sg(A.oos_pick)}% vs 기본 ${sg(A.oos_base)}%`;
  if(A.status==='권장')
    return `<div style="color:#34d399">🎯 권장: <b>${combo(A.best)}</b> → ${st(A.best_stats)} <span style="color:#94a3b8">(기본 ${st(A.base_stats)}${cur})</span><br><span style="color:#64748b">${chk}</span></div>`;
  return `<div style="color:#94a3b8">🎯 지금 방식 유지 — 바꿔도 나아진다는 근거가 약함 <span style="color:#64748b">(과거 최고: ${combo(A.best)} ${st(A.best_stats)} · 기본 ${st(A.base_stats)}${cur} · ${chk})</span></div>`;
}
function _advRow(S,P,isMock){
  const th=P.th==null?null:Number(P.th);
  if(th==null){ if(!S.exempt){ if(isMock) S.min_strength=0; else S.min_score=0; } }
  else { S.exempt=false; if(isMock) S.min_strength=th; else S.min_score=th; }
  S.stop=P.stop??null; S.take=P.take??null;
  if(P.lu!=null) S.skip_limitup=!!P.lu;          // [§91] 탐색이 상한가 축까지 본 결과일 때만(옛 결과는 그대로 둠)
}
function lcApplyAdv(a,engine,pre){
  const S=(_lcDraft[a].strategies||[]).find(s=>s.engine===engine); if(!S) return;
  _advRow(S,_recoPre(pre),true); lcRender();
  _lcMsg(`<span style="color:#38bdf8">${_lcEsc(engine)} 에 권장 강도·손절·익절을 넣었습니다 — '변경 확인 후 저장'(두 번 확인)</span>`);
}
function vcApplyAdv(p,engine,pre){
  const S=(_vcDraft[p].strategies||[]).find(s=>s.engine===engine); if(!S) return;
  _advRow(S,_recoPre(pre),false); vcRender();
  setHtml('vc-msg',`<span style="color:#38bdf8">${_lcEsc(engine)} 에 권장 강도·손절·익절을 넣었습니다 — '변경 확인 후 저장'(두 번 확인)</span>`);
}
function lcAddReco(a,engine,pre){
  const A=_lcDraft[a], S=A.strategies, L=_lc;
  if(S.some(s=>s.engine===engine)){ alert('이미 들어 있습니다'); return; }
  if(S.length>=L.max_strategies){ alert(`전략은 최대 ${L.max_strategies}개 — 하나를 빼고 추가하세요`); return; }
  const e=_lcEng(engine), P=_recoPre(pre);
  const same=P.sv===(A.strength_version||'v2');                          // 계좌 강도 방식과 같은 실험일 때만 기준을 옮김
  const th=same&&P.th!=null?P.th:(same&&('th' in P)&&P.th==null?0:null);  // [§87] 탐색 결과 '기준 없음' = 0(다 통과·순서만)
  S.push({engine:engine,slots:1,exempt:false,stop:P.stop??null,take:P.take??null,min_strength:th,holding:e.holding,skip_limitup:!!P.lu});
  lcRender(); _lcMsg(`<span style="color:#38bdf8">${_lcEsc(engine)} 를 초안에 넣었습니다 — 슬롯 수를 맞추고 '변경 확인 후 저장'</span>`);
}
function vcAddReco(p,engine,pre){
  const Pf=_vcDraft[p], S=Pf.strategies, V=_vc;
  if(S.some(s=>s.engine===engine)){ alert('이미 들어 있습니다'); return; }
  if(S.length>=V.max_strategies){ alert(`전략은 최대 ${V.max_strategies}개 — 하나를 빼고 추가하세요`); return; }
  const e=_vcEng(engine), P=_recoPre(pre);
  const want=p==='ai'?'ai':(Pf.strength_version||'v2');
  const th=P.sv===want?(P.th!=null?P.th:(('th' in P)?0:null)):null;
  S.push({engine:engine,slots:V.default_slots||4,exempt:false,stop:P.stop??null,take:P.take??null,min_score:th,holding:e.holding,skip_limitup:!!P.lu});
  vcRender(); setHtml('vc-msg',`<span style="color:#38bdf8">${_lcEsc(engine)} 를 초안에 넣었습니다(${V.default_slots||4}칸) — '변경 확인 후 저장'</span>`);
}
function ovRefresh(){ clearTimeout(_ovT); _ovT=setTimeout(_ovRun,250); }
async function _ovRun(){
  const places={};
  if(typeof _lcDraft!=='undefined'&&_lcDraft){ ['kiwoom','kis'].forEach(a=>{ if(_lcDraft[a]) places[a]=_lcDraft[a].strategies.map(s=>s.engine); }); }
  if(typeof _vcDraft!=='undefined'&&_vcDraft){ ['ai','strength'].forEach(p=>{ if(_vcDraft[p]) places[p]=_vcDraft[p].strategies.map(s=>s.engine); }); }
  let d; try{ d=await fetch('/api/strategy_overlap/check?places='+encodeURIComponent(JSON.stringify(places))).then(r=>r.json()); }catch(e){ return; }
  const box=keys=>{
    if(!d.available) return '<div style="font-size:12px;color:#64748b">겹침 표가 아직 없습니다 — 주간 AI 파이프라인이 만들거나 python strategy_overlap.py 로 만듭니다</div>';
    const ws=(d.warnings||[]).filter(w=>(w.places||[]).some(p=>keys.includes(p)));
    const basis=`기준: 최근 3년(${_vcD((d.window||[])[0])}~${_vcD((d.window||[])[1])}) 백테스트 신호 · 같은 날 같은 종목 50%↑ = 겹침 · 표 갱신 ${_lcEsc(d.generated||'')}`;
    if(!ws.length) return `<div style="padding:6px 10px;border-radius:6px;background:rgba(16,185,129,.07);border:1px solid #065f46;color:#6ee7b7;font-size:12px">✓ 겹치는 전략 없음 <span style="color:#64748b">· ${basis}</span></div>`;
    const nW=ws.filter(w=>w.level==='warn').length;
    return `<div style="padding:7px 10px;border-radius:6px;background:${nW?'rgba(251,191,36,.07)':'rgba(96,165,250,.06)'};border:1px solid ${nW?'#78350f':'#1e3a5f'};font-size:12px;line-height:1.7">
      <b style="color:${nW?'#fbbf24':'#93c5fd'}">${nW?'⚠':'ℹ'} 전략 겹침 점검 — 경고 ${nW}건 · 참고 ${ws.length-nW}건</b>
      ${ws.map(w=>`<div style="color:${w.level==='warn'?'#fcd34d':'#94a3b8'}">${w.level==='warn'?'⚠':'ℹ'} ${_lcEsc(w.msg)}</div>`).join('')}
      <div style="color:#64748b;font-size:11px">${basis} · 저장은 막지 않습니다(판단은 직접)</div></div>`;
  };
  _ovHtml.lc=box(['kiwoom','kis']); _ovHtml.vc=box(['ai','strength']);
  setHtml('lc-ov',_ovHtml.lc); setHtml('vc-ov',_ovHtml.vc);
}
function vcSet(p,i,k,v){
  const s=_vcDraft[p].strategies[i];
  if(k==='slots') s.slots=parseInt(v||'0',10)||0;
  else if(k==='exempt'){ s.exempt=!!v; if(s.exempt) s.min_score=null; }
  else if(k==='stop'||k==='take'||k==='min_score') s[k]=(v===''||v==null)?null:Number(v);
  else if(k==='skip_limitup') s.skip_limitup=!!v;                              // [§91] 상한가 마감 신호 제외
  else if(k==='engine'){ s.engine=v; const e=_vcEng(v); s.holding=e.holding; }
  vcRender();
}
function vcAllSlots(p){ const n=_vc.default_slots||4; _vcDraft[p].strategies.forEach(s=>{ s.slots=n; }); vcRender(); }   // [§139]
function vcSetP(p,k,v){ _vcDraft[p][k]=(k==='min_score')?((v===''||v==null)?null:Number(v)):v; vcRender(); }
function vcMove(p,i,d){ const S=_vcDraft[p].strategies, j=i+d; if(j<0||j>=S.length) return; [S[i],S[j]]=[S[j],S[i]]; vcRender(); }
function vcDel(p,i){ const S=_vcDraft[p].strategies; if(S.length<=1){ alert('전략은 최소 1개'); return; } S.splice(i,1); vcRender(); }
function vcAdd(p){
  const S=_vcDraft[p].strategies, used=new Set(S.map(s=>s.engine));
  const e=_vcSorted().find(x=>!used.has(x.engine)); if(!e) return;
  S.push({engine:e.engine,slots:_vc.default_slots||4,exempt:false,stop:null,take:null,min_score:null,holding:e.holding}); vcRender();   // [§139] 기본 4칸
}
async function vcSave(){
  const post=async(url,extra)=>{ const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json','X-Dashboard-Action':'1'},
      body:JSON.stringify(Object.assign({portfolios:_vcDraft},extra||{}))}); let d={}; try{ d=await r.json(); }catch(e){ d={ok:false,msg:'응답 해석 실패 ('+r.status+')'}; } return d; };
  const msg=h=>setHtml('vc-msg',h);
  const pv=await post('/api/virtual_config/preview');
  if(!pv.ok){ alert('저장할 수 없습니다:\\n- '+(pv.errors||[pv.msg]).join('\\n- ')); return; }
  if(!(pv.changes||[]).length){ alert('바뀐 내용이 없습니다'); return; }
  const _ovTxt=(pv.overlap||[]).length?'\\n\\n⚠ 겹침:\\n- '+pv.overlap.join('\\n- '):'';
  if(!confirm('[1/2] AI·강도 가상매매 설정을 이렇게 바꿉니다:\\n\\n- '+pv.changes.join('\\n- ')+_ovTxt+'\\n\\n적용: '+pv.effective+'\\n\\n계속할까요?')) return;
  if(!confirm('[2/2] 정말로 적용할까요?\\n\\n실제 모의계좌(키움·KIS) 매매는 바뀌지 않습니다.')) return;
  const d=await post('/api/virtual_config',{confirm:2});
  if(d.ok){ await vcLoad(); }
  msg(d.ok?`<span style="color:#10b981">✓ ${_lcEsc(d.msg)}</span>`:`<span style="color:#ef4444">${_lcEsc(d.msg||'저장 실패')}</span>`);
}

// ══ 2026-10-19 ① 섹션 접기/펴기(모든 탭) ② 전략 이름 마우스오버 설명(모든 탭) ══
// 저장 키 = 탭 + (섹션 id 또는 탭 안 순번) — 제목 글자는 데이터 로딩 후 바뀌는 칸이 있어 키로 안 쓴다
function _secKey(sec){ const tab=sec.closest('.tab-content');
  return 'sec:'+(tab?tab.id:'top')+':'+(sec.id||('i'+(sec.dataset.secIdx||'')));}
function _secSet(sec,col){ sec.classList.toggle('sec-collapsed',col); try{ localStorage.setItem(_secKey(sec),col?'1':'0'); }catch(e){} }
function _secInit(){
  document.querySelectorAll('.tab-content').forEach(tab=>tab.querySelectorAll('.section').forEach((sec,i)=>{ sec.dataset.secIdx=i; }));
  document.querySelectorAll('.section').forEach(sec=>{
    if(sec.dataset.secInit) return; sec.dataset.secInit='1';
    const head=sec.firstElementChild; if(!head||!/^H[1-4]$/.test(head.tagName)) return;   // 제목(h2)이 맨 위인 섹션만
    head.classList.add('sec-head');
    const c=document.createElement('span'); c.className='sec-caret'; c.textContent='▾'; head.insertBefore(c,head.firstChild);
    head.title='눌러서 접기/펴기';
    head.addEventListener('click',e=>{ if(e.target.closest('button,input,select,a,textarea,label,option')) return;
      _secSet(sec,!sec.classList.contains('sec-collapsed')); });
    let saved=null; try{ saved=localStorage.getItem(_secKey(sec)); }catch(e){}
    if(saved==='1') sec.classList.add('sec-collapsed');
  });
  document.querySelectorAll('.tab-content').forEach(tab=>{
    if(tab.querySelector(':scope > .sec-bar')||!tab.querySelector('.section > .sec-head')) return;
    const bar=document.createElement('div'); bar.className='sec-bar';
    bar.innerHTML='<button type="button" data-a="1">▸ 모두 접기</button><button type="button" data-a="0">▾ 모두 펼치기</button>';
    bar.addEventListener('click',e=>{ const b=e.target.closest('button'); if(!b) return;
      tab.querySelectorAll('.section').forEach(sec=>{ if(sec.querySelector(':scope > .sec-head')) _secSet(sec,b.dataset.a==='1'); }); });
    tab.insertBefore(bar,tab.firstChild);
  });
}
let _STRAT={}, _STRAT_AL={};
const _STRAT_SKIP='input,select,textarea,option,#strat-tipbox,#pbt-tipbox,.pbt-tip';
function _stratFind(el){
  // 짧은 글자 요소에서 알려진 전략 이름(영문 토큰)을 찾는다 — 표 칸·라벨·배지 어디든
  for(let k=0, x=el; k<2 && x && x!==document.body; k++, x=x.parentElement){
    if(x.closest&&x.closest(_STRAT_SKIP)) return null;
    const t=(x.textContent||'').trim(); if(!t||t.length>90) continue;
    const t2=t.replace(/^★\s*/,'');
    if(_STRAT_AL[t2]) return [x,_STRAT_AL[t2]];
    if(typeof _STRAT_KR==='object'){ for(const [k,v] of Object.entries(_STRAT_KR)){ if(v===t2&&_STRAT[k]) return [x,k]; } }
    const toks=t.match(/[A-Za-z][A-Za-z0-9_]{3,}/g)||[];
    for(const tk of toks){ if(_STRAT[tk]) return [x,tk]; }
  }
  return null;
}
function _stratTipInit(){
  fetch('/api/strategy_info').then(r=>r.json()).then(d=>{ _STRAT=(d&&d.info)||{}; _STRAT_AL=(d&&d.aliases)||{}; }).catch(()=>{});
  const box=document.createElement('div'); box.id='strat-tipbox';
  box.style.cssText='position:fixed;z-index:9998;display:none;max-width:420px;padding:10px 12px;background:#0b1220;border:1px solid #334155;border-radius:8px;color:#e2e8f0;font-size:12px;line-height:1.6;box-shadow:0 8px 22px rgba(0,0,0,.5);pointer-events:none';
  document.body.appendChild(box);
  let cur=null;
  const esc=v=>String(v==null?'':v).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
  const li=a=>(a||[]).map(x=>'<li>'+esc(x)+'</li>').join('');
  document.addEventListener('mouseover',e=>{
    if(!Object.keys(_STRAT).length) return;
    const hit=_stratFind(e.target); if(!hit){ return; }
    const [el,name]=hit; if(cur===el&&box.style.display==='block') return;
    cur=el; el.classList.add('strat-hot');
    const d=_STRAT[name]||{}, L=d.live, LS=d.lives||(L?[L]:[]), VU=(d.uses||[]).filter(u=>u.kind==='virtual');
    box.innerHTML=`<div style="font-weight:700;font-size:13px">${esc(d.title||name)}</div>
      <div style="color:#64748b">${esc(name)}${d.engine&&d.engine!==name?' · 백테스트 이름 '+esc(d.engine):''}</div>
      ${d.retired?`<div style="color:#fbbf24;margin-top:4px">⏹ ${esc(d.retired)}</div>`:''}
      ${d.idea?`<div style="margin-top:6px;color:#cbd5e1">💡 ${esc(d.idea)}</div>`:''}
      ${LS.length>1?`<div style="margin-top:6px;color:#fbbf24">⚠ 키움·KIS 두 계좌에서 모두 운용 — 같은 종목을 두 계좌가 동시에 삽니다</div>`:''}
      ${VU.length?`<div style="margin-top:6px;padding:4px 8px;background:rgba(56,189,248,.08);border-left:3px solid #38bdf8;border-radius:4px">
        🧪 <b>가상매매에서도 사용</b>: ${VU.map(u=>esc(u.label)+' '+esc(u.slots)+(typeof u.slots==='number'?'칸':'')+(u.pending?'(예약)':'')).join(' · ')} <span style="color:#64748b">(주문 없음)</span></div>`:''}
      ${L?LS.map(L=>`<div style="margin-top:6px;padding:5px 8px;background:rgba(251,191,36,.08);border-left:3px solid #fbbf24;border-radius:4px">
        <b>★ 지금 모의매매(${esc(L.account)}) · ${L.slots}슬롯</b><br><span style="color:#cbd5e1">사는 조건: ${esc(L.entry)}</span><br>
        <span style="color:#cbd5e1">파는 조건: ${esc(L.exit)}</span></div>`).join(''):
        `${(d.buy||[]).length?`<div style="margin-top:6px"><b style="color:#10b981">살 때</b><ul style="margin:2px 0 0 16px">${li(d.buy)}</ul></div>`:''}
         ${(d.sell||[]).length?`<div><b style="color:#f87171">팔 때</b><ul style="margin:2px 0 0 16px">${li(d.sell)}</ul></div>`:''}`}
      ${(d.caution||[]).length?`<div style="margin-top:4px;color:#fcd34d">⚠ ${esc(d.caution[0])}</div>`:''}`;
    box.style.display='block';
    const r=el.getBoundingClientRect();
    let x=Math.min(r.left, window.innerWidth-440), y=r.bottom+6;
    if(y+box.offsetHeight>window.innerHeight-6) y=Math.max(6, r.top-box.offsetHeight-6);
    box.style.left=Math.max(6,x)+'px'; box.style.top=y+'px';
  });
  document.addEventListener('mouseout',e=>{
    if(!cur) return;
    if(e.relatedTarget && cur.contains(e.relatedTarget)) return;
    if(!cur.contains(e.target)&&e.target!==cur) return;
    cur.classList.remove('strat-hot'); cur=null; box.style.display='none';
  });
}
window.addEventListener('load',()=>{ try{ _secInit(); }catch(e){} try{ _stratTipInit(); }catch(e){} try{ lcLoad(); }catch(e){} try{ vcLoad(); }catch(e){} });
window.addEventListener('load',()=>{
  load();
  initTableSort();
  refreshLogFiles();
  try{ loadAnalysisNotes(); }catch(e){}
  setInterval(()=>{ if(document.visibilityState==='visible') load(); }, 300_000);
});
</script>
</body>
</html>
"""


@app.route("/")
def index():
    from flask import Response
    return Response(HTML, mimetype="text/html; charset=utf-8")

if __name__ == "__main__":
    import threading, webbrowser
    url = f"http://localhost:{PORT}"
    print(f"[Dashboard] {url}")
    print("[Dashboard] Press Ctrl+C to stop")
    threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    app.run(host="0.0.0.0", port=PORT, debug=False, use_reloader=False)