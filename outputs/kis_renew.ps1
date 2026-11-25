# kis_renew.ps1 — KIS 모의계좌 재발급 원스톱 정리 (2026-11-25 신설)
#
# KIS 모의투자 계좌는 약 3개월마다 자동 종료된다. 재발급(새 계좌·새 앱키) 뒤 할 일을 한 번에 한다:
#   1) 새 계좌번호·앱키·시크릿 입력 (시크릿은 화면에 안 보이게 입력)
#   2) C:\fin\outputs\.env 와 C:\fin\Stock_AI_Project\.env 의 KIS_MOCK_* 3개만 교체 (백업 후)
#   3) 옛 토큰 캐시 삭제
#   4) 점검(verify_kis_account.py — 조회만, 주문 없음) → 실패하면 여기서 멈춤
#   5) 원장 비우기·자산추이 구분·개설일 기록(kis_account.py renew) — 새 계좌에 보유가 있으면 멈춤
#   6) 신규매수 정지 스위치 해제 여부 확인
#
# 실행: powershell -ExecutionPolicy Bypass -File C:\fin\outputs\kis_renew.ps1
# 키를 채팅이나 파일에 붙여넣지 말고 이 스크립트 입력창에만 넣으세요.

$ErrorActionPreference = "Stop"
$OUT = "C:\fin\outputs"
$PY  = Join-Path $OUT ".venv\Scripts\python.exe"
$ENVS = @("$OUT\.env", "C:\fin\Stock_AI_Project\.env")
$env:PYTHONIOENCODING = "utf-8"
function Say($m, $c = "Gray") { Write-Host $m -ForegroundColor $c }

Say "`n=== KIS 모의계좌 재발급 정리 ===" Cyan

# 1) 입력
$acct = (Read-Host "새 모의계좌 번호 (8자리, 예 50225154)").Trim() -replace "-", ""
$key  = (Read-Host "새 APP KEY").Trim()
$sec  = Read-Host "새 APP SECRET (입력해도 화면에 안 보입니다)" -AsSecureString
$secret = [Runtime.InteropServices.Marshal]::PtrToStringAuto(
            [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)).Trim()

if ($acct -notmatch '^\d{8}(\d{2})?$') { Say "[중단] 계좌번호는 숫자 8자리(또는 10자리)여야 합니다: $acct" Red; exit 2 }
if ($key.Length -ne 36)       { Say "[중단] APP KEY 길이가 $($key.Length)자 — 보통 36자입니다. 복사 누락 확인" Red; exit 2 }
if ($secret.Length -lt 100)   { Say "[중단] APP SECRET 길이가 $($secret.Length)자 — 보통 180자입니다. 복사 누락 확인" Red; exit 2 }

# 2) .env 교체 (다른 값·인코딩·줄바꿈은 그대로)
$new = @{ 'KIS_MOCK_APP_KEY' = $key; 'KIS_MOCK_APP_SECRET' = $secret; 'KIS_MOCK_ACCOUNT' = $acct }
$stamp = Get-Date -Format "yyyyMMdd_HHmm"
foreach ($f in $ENVS) {
    if (-not (Test-Path $f)) { Say "  (없음, 건너뜀) $f" DarkGray; continue }
    Copy-Item $f "$f.bak_$stamp" -Force
    $b = [IO.File]::ReadAllBytes($f)
    $bom = ($b.Length -ge 3 -and $b[0] -eq 0xEF -and $b[1] -eq 0xBB -and $b[2] -eq 0xBF)
    $t = [IO.File]::ReadAllText($f)
    foreach ($k in $new.Keys) {
        if ($t -notmatch "(?m)^\s*$k\s*=") { Say "[중단] $f 에 $k 줄이 없습니다" Red; exit 2 }
        $t = [regex]::Replace($t, "(?m)^(\s*$k\s*=).*?(\r?)$", { param($m) $m.Groups[1].Value + $new[$k] + $m.Groups[2].Value })
    }
    [IO.File]::WriteAllText($f, $t, (New-Object Text.UTF8Encoding($bom)))
    Say "  .env 교체: $f  (백업 .bak_$stamp)" Green
}
$secret = $null

# 3) 옛 토큰 캐시 삭제 (다음 실행 때 새 키로 자동 발급)
Remove-Item "$OUT\.kis_mock_token.json", "C:\fin\Stock_AI_Project\data\kis_token_mock.json" -ErrorAction SilentlyContinue
Say "  토큰 캐시 삭제" Green

# 4) 점검 (조회만)
Set-Location $OUT
$ErrorActionPreference = "Continue"
& $PY verify_kis_account.py
if ($LASTEXITCODE -ne 0) {
    Say "`n[중단] 점검 실패 — 위 [XX] 항목 확인. .env 는 .bak_$stamp 로 되돌릴 수 있습니다." Red
    exit 1
}

# 5) 원장·자산추이·개설일 정리
& $PY kis_account.py renew --account $acct
if ($LASTEXITCODE -ne 0) { Say "`n[중단] 정리 단계가 멈췄습니다 — 위 메시지 확인" Yellow; exit 1 }

# 6) 정지 스위치 해제
$ans = Read-Host "`n신규매수 정지 스위치를 해제할까요? (y/N)"
if ($ans -eq "y") {
    & $PY kill_switch.py release "KIS 모의 재발급 $acct — kis_renew.ps1 점검·정리 완료"
} else {
    Say "  정지 스위치는 그대로 둡니다 (해제: python kill_switch.py release `"메모`")" Yellow
}

Say "`n완료. 주문 가능 여부는 다음 거래일 08:50 장전 점검이 실제 주문으로 확인합니다." Cyan
Say "만료 예정 확인: $PY kis_account.py status" DarkGray
