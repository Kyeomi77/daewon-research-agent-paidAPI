# =====================================================================
# Open WebUI + Ollama + 논문/의약품 API 도구 설치·실행 스크립트 (Windows 11, PowerShell)
#   도구: ① ScienceDirect (Elsevier)   - 검색 + 구독 논문 본문 추출
#         ② SpringerLink (Springer)    - 검색 + 구독 논문 본문 추출
#         ③ Full-Text Analyzer         - 저장된 본문에서 실험방법·처방비율·표 검색 (로컬, 키 불필요)
#         ④ Cortellis (Clarivate)      - 의약품 파이프라인
#
# 사전 조건 : Python 3.11 설치(py -3.11 동작), Ollama for Windows 설치
# 파일 배치 : 이 스크립트와 같은 폴더에
#             sciencedirect_tool.py, springer_tool.py, fulltext_analyzer_tool.py, cortellis_tool.py, test_api.py
#
# 실행 예   :
#   powershell -ExecutionPolicy Bypass -File .\setup_windows.ps1
#   powershell -ExecutionPolicy Bypass -File .\setup_windows.ps1 -Model qwen2.5:14b
#   powershell -ExecutionPolicy Bypass -File .\setup_windows.ps1 -SetKeys -RunTests
#   powershell -ExecutionPolicy Bypass -File .\setup_windows.ps1 -SkipInstall      # 설치 끝난 뒤 실행만
#
# 옵션      :
#   -Model        내려받을 Ollama 모델 (기본 qwen2.5:7b, 본문 분석·도구 다수 사용 시 qwen2.5:14b 권장)
#   -SetKeys      API 키/계정/TDM 설정을 입력받아 사용자 환경 변수로 저장 (test_api.py 테스트용)
#   -RunTests     저장된 키가 있는 서비스만 골라 검색 + 본문 1편 다운로드 + 본문 분석 테스트
#   -SkipInstall  모델 다운로드·패키지 설치를 건너뛰고 바로 실행
#   -NoServe      설치·테스트만 하고 Open WebUI는 실행하지 않음
#   -Port         Open WebUI 포트 (기본 8080)
#
# 본문(구독 논문) 추출은 구독 기관 네트워크(IP) 또는 VPN에 연결된 상태에서 실행해야 합니다.
# =====================================================================

param(
    [string]$Model = "qwen2.5:7b",
    [switch]$SetKeys,
    [switch]$RunTests,
    [switch]$SkipInstall,
    [switch]$NoServe,
    [int]$Port = 8080
)

$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$WorkDir   = "$env:USERPROFILE\openwebui"
$ToolDir   = "$WorkDir\tools"
$DocDir    = [Environment]::GetFolderPath("MyDocuments")
$CacheDir  = Join-Path $DocDir "fulltext_cache"     # 도구 3개(①②③)가 함께 쓰는 본문 저장 폴더

$ToolFiles  = @("sciencedirect_tool.py", "springer_tool.py", "fulltext_analyzer_tool.py", "cortellis_tool.py", "test_api.py")
$ExportDirs = @("sciencedirect_exports", "springer_exports", "cortellis_exports", "fulltext_exports", "fulltext_cache")

function Step($msg)  { Write-Host "`n==> $msg" -ForegroundColor Cyan }
function Ok($msg)    { Write-Host "    [OK] $msg" -ForegroundColor Green }
function Warn($msg)  { Write-Host "    [주의] $msg" -ForegroundColor Yellow }

# ---------------------------------------------------------------- 0) 사전 점검
Step "사전 점검"
if (-not (Get-Command ollama -ErrorAction SilentlyContinue)) {
    throw "ollama 명령을 찾을 수 없습니다. https://ollama.com 에서 Windows용 Ollama를 설치하세요."
}
Ok ("Ollama: " + (ollama --version))
try { $pyver = & py -3.11 --version } catch { throw "Python 3.11이 없습니다. python.org에서 3.11.x를 설치하세요 (py -3.11 로 실행 가능해야 함)." }
Ok "Python: $pyver"

$missing = $ToolFiles | Where-Object { -not (Test-Path (Join-Path $ScriptDir $_)) }
if ($missing) { Warn ("스크립트 폴더에 없는 파일: " + ($missing -join ", ") + "  → 해당 도구는 복사되지 않습니다.") }

# ---------------------------------------------------------------- 1) 작업 폴더·도구 파일·저장 폴더
Step "작업 폴더 준비: $WorkDir"
New-Item -ItemType Directory -Force -Path $WorkDir, $ToolDir | Out-Null
foreach ($f in $ToolFiles) {
    $src = Join-Path $ScriptDir $f
    if (Test-Path $src) { Copy-Item $src -Destination $ToolDir -Force; Ok "복사: tools\$f" }
}
foreach ($d in $ExportDirs) {
    New-Item -ItemType Directory -Force -Path (Join-Path $DocDir $d) | Out-Null
}
Ok "결과 저장 폴더: $DocDir\{sciencedirect,springer,cortellis,fulltext}_exports"
Ok "본문 저장 폴더: $CacheDir  (구독 논문 본문이 저장됩니다. 외부 공유 금지)"
Set-Location $WorkDir

# ---------------------------------------------------------------- 2) 모델·가상환경·패키지
if (-not $SkipInstall) {
    Step "Ollama 모델 다운로드: $Model"
    ollama pull $Model
    Ok "모델 준비 완료 (ollama list 로 확인 가능)"

    if (-not (Test-Path ".venv")) {
        Step "Python 3.11 가상환경 생성"
        py -3.11 -m venv .venv
    }
}
if (-not (Test-Path ".venv\Scripts\Activate.ps1")) { throw "가상환경이 없습니다. -SkipInstall 없이 다시 실행하세요." }
& .\.venv\Scripts\Activate.ps1

if (-not $SkipInstall) {
    Step "open-webui, requests, beautifulsoup4 설치 (첫 설치는 수 분 걸립니다)"
    python -m pip install --upgrade pip
    pip install open-webui requests beautifulsoup4
    Ok "패키지 설치 완료 (beautifulsoup4: Springer 본문 HTML 해석용)"
}

# ---------------------------------------------------------------- 3) (선택) API 키·계정 저장
# test_api.py 테스트용입니다. Open WebUI 안에서는 각 도구의 Valves(톱니바퀴)에 따로 입력해야 합니다.
function Read-Plain([string]$prompt, [switch]$Secret) {
    if ($Secret) {
        $s = Read-Host $prompt -AsSecureString
        $b = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($s)
        try { return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($b) } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($b) }
    }
    return Read-Host $prompt
}
function Save-Env([string]$name, [string]$value) {
    if ([string]::IsNullOrWhiteSpace($value)) { return }
    [Environment]::SetEnvironmentVariable($name, $value.Trim(), "User")   # 다음 PowerShell 창부터 유지
    Set-Item -Path "Env:$name" -Value $value.Trim()                         # 현재 창에도 즉시 반영
    Ok "$name 저장"
}

if ($SetKeys) {
    Step "API 키·계정 입력 (없는 항목은 Enter로 건너뛰기)"
    Save-Env "ELSEVIER_API_KEY"     (Read-Plain "  ① ScienceDirect - Elsevier API Key" -Secret)
    Save-Env "ELSEVIER_INSTTOKEN"   (Read-Plain "  ① ScienceDirect - Insttoken (선택, 기관 밖에서 본문 받을 때)" -Secret)
    Save-Env "SPRINGER_API_KEY"     (Read-Plain "  ② SpringerLink - Springer Nature API Key" -Secret)
    Save-Env "SPRINGER_TDM_URL"     (Read-Plain "  ② SpringerLink - TDM Full Text API 주소 (선택, TDM 계약 시)")
    Save-Env "SPRINGER_TDM_API_KEY" (Read-Plain "  ② SpringerLink - TDM API Key (선택)" -Secret)
    Save-Env "TDM_CONTACT_EMAIL"    (Read-Plain "  ② SpringerLink - TDM 연락처 이메일 (선택, 요청 식별용)")
    Save-Env "CORTELLIS_USERNAME"   (Read-Plain "  ④ Cortellis - API 사용자 이름")
    Save-Env "CORTELLIS_PASSWORD"   (Read-Plain "  ④ Cortellis - API 비밀번호" -Secret)
    Warn "사용자 환경 변수는 이 PC 계정에 평문으로 저장됩니다. 공용 PC라면 테스트 후 지우세요:"
    Warn "  [Environment]::SetEnvironmentVariable('CORTELLIS_PASSWORD', `$null, 'User')"
}

# ---------------------------------------------------------------- 4) (선택) API·본문 테스트
if ($RunTests) {
    Step "API 연결·본문 추출 테스트 (키가 있는 서비스만, 본문은 구독 기관 네트워크에서만 성공)"
    Push-Location $ToolDir
    $env:FULLTEXT_DIR = $CacheDir
    $tested = 0
    if ($env:ELSEVIER_API_KEY) {
        Write-Host "`n--- ① ScienceDirect: 검색 + 본문 1편 ---" -ForegroundColor Magenta
        python test_api.py sciencedirect "lithium-ion battery thermal runaway" --count 3 --date 2023-2026 --fulltext 1
        $tested++
    } else { Warn "ELSEVIER_API_KEY 없음 → ScienceDirect 테스트 생략" }

    if ($env:SPRINGER_API_KEY) {
        Write-Host "`n--- ② SpringerLink: 검색 + 본문 1편 ---" -ForegroundColor Magenta
        python test_api.py springer "perovskite solar cell stability" --count 3 --fulltext 1
        $tested++
    } else { Warn "SPRINGER_API_KEY 없음 → SpringerLink 테스트 생략" }

    if ($tested -gt 0) {
        Write-Host "`n--- ③ Full-Text Analyzer: 저장된 본문 목록 + 비율·조건 추출 ---" -ForegroundColor Magenta
        python test_api.py analyze --list --ratios
    }

    if ($env:CORTELLIS_USERNAME -and $env:CORTELLIS_PASSWORD) {
        Write-Host "`n--- ④ Cortellis ---" -ForegroundColor Magenta
        python test_api.py cortellis "obesity" --phase C3 --count 3
        $tested++
    } else { Warn "CORTELLIS_USERNAME/PASSWORD 없음 → Cortellis 테스트 생략" }
    Pop-Location
    if ($tested -eq 0) { Warn "테스트할 키가 없습니다. -SetKeys 옵션으로 먼저 입력하세요." }
}

# ---------------------------------------------------------------- 5) 다음 할 일 안내
Step "Open WebUI에서 할 일 (최초 1회)"
Write-Host @"
    1. http://localhost:$Port 접속 → 관리자 계정 생성
    2. 작업 공간 > 도구 > + 에서 아래 파일 내용을 하나씩 붙여넣고 저장
         ScienceDirect Search  ← $ToolDir\sciencedirect_tool.py
         SpringerLink Search   ← $ToolDir\springer_tool.py
         Full-Text Analyzer    ← $ToolDir\fulltext_analyzer_tool.py
         Cortellis Drug Search ← $ToolDir\cortellis_tool.py
    3. 각 도구의 톱니바퀴(Valves)에 API 키/계정 입력
         FULLTEXT_DIR 은 ①②③ 모두 $CacheDir 로 동일하게 (기본값 그대로면 동일)
    4. 작업 공간 > 모델 > + 에서 $Model 기반 모델 생성
         - "논문 본문 분석" 모델: 도구 ①②③ 체크 / "파이프라인" 모델: 도구 ④ 체크
         - Function Calling = Native, 컨텍스트 길이(num_ctx) = 16384 이상
         - README.md의 시스템 프롬프트 붙여넣기
"@

# ---------------------------------------------------------------- 6) Open WebUI 실행
if ($NoServe) { Ok "설치 완료 (-NoServe: 실행 생략)"; return }

$env:DATA_DIR        = "$WorkDir\data"            # 계정·도구·채팅 기록 저장 위치
$env:OLLAMA_BASE_URL = "http://127.0.0.1:11434"
Step "Open WebUI 실행 → http://localhost:$Port   (종료: Ctrl+C)"
open-webui serve --port $Port
